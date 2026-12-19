"""
BudgetBy — 24/7 Continuous Paced Deal Broadcaster & Dedicated Live Hunter Engine.
Guarantees:
1. Multi-Store Rotation Schedule:
   - 11-slot proportional rotation cycle:
     ['amazon', 'flipkart', 'myntra', 'amazon', 'ajio', 'flipkart', 'nykaa', 'amazon', 'myntra', 'flipkart', 'ajio']
   - If Amazon products arrive in bulk, they are queued into their platform queue and post only when Amazon's scheduled turn arrives.
   - Strict Anti-clustering: Never post the same store consecutively.
2. Fast Queue Drain:
   - In-memory priority queues per platform + global drain queue.
   - If total queue size reaches >= 10 products, automatically drains and broadcasts queued deals
     immediately without waiting for the 30s interval as soon as they are ready.
3. Dedup & Cooldown Enforcement (Exact Local 7-Day & 24h/3-Day Rules):
   - 7-Day strict duplicate protection against re-posting previously posted deals.
   - Cooldown guard across Product ID, Platform ID / ASIN, and normalized title / variant prefix.
   - Sets cooldown immediately upon successful Telegram post.
4. Continuous Deal Hunter:
   - Dedicated continuous background hunter task scanning 298 category feeds across all 5 stores.
   - Discovered deals are queued for their platform turn, expanding catalog and keeping pipeline stocked.
5. 100% Verified Affiliate Tracking:
   - Converted to official affiliate shortlinks (Amazon tag, EarnKaro fktr/ajiio/myntr, Cuelinks clnk.in).
"""
import asyncio
import io
import logging
import time
from datetime import datetime, timezone
from curl_cffi.requests import AsyncSession
import httpx
from PIL import Image

from budgetby import config, database
from budgetby.bot.templates import format_mega_deal, format_today_deal
from budgetby.cloud_scraper import (
    get_or_create_affiliate_link,
    is_bot_in_cooldown,
    is_strict_branded_shortlink,
    is_valid_affiliate_shortlink,
)
from budgetby.engine.cooldown import is_on_cooldown, set_cooldown


def _has_channel_affiliate(url: str, platform: str) -> bool:
    """Shortlinks required for AMZ/FK/MYN/AJIO; Nykaa prefers ekaro.in or EarnKaro tracked link (never clnk.in)."""
    if not url:
        return False
    plat = (platform or "").lower().strip()
    if is_strict_branded_shortlink(url, plat):
        return True
    if plat == "nykaa":
        return "clnk.in" not in url.lower() and is_valid_affiliate_shortlink(url, plat)
    return False

logger = logging.getLogger("budgetby.cloud_broadcaster")

# 11-slot proportional rotation cycle:
ROTATION_SEQUENCE = [
    "amazon", "flipkart", "myntra",
    "amazon", "ajio", "flipkart",
    "nykaa",
    "amazon", "myntra",
    "flipkart", "ajio"
]

_current_seq_idx = 0
_last_posted_platform: str | None = None
_last_posted_product_ids = set()
_broadcast_post_counter = 0
_step_b_empty_until: dict[str, float] = {}
_step_c_pool: dict[str, tuple[list[dict], float]] = {}
_STEP_B_EMPTY_TTL = 120.0
_STEP_C_POOL_TTL = 900.0

# Platform queues for surplus deals (e.g. when Amazon or other stores arrive faster than their turn)
_platform_queues = {
    "amazon": asyncio.Queue(maxsize=500),
    "flipkart": asyncio.Queue(maxsize=500),
    "myntra": asyncio.Queue(maxsize=500),
    "ajio": asyncio.Queue(maxsize=500),
    "nykaa": asyncio.Queue(maxsize=500),
}

broadcaster_stats = {
    "status": "starting",
    "total_posted": 0,
    "last_posted_platform": None,
    "last_posted_product_id": None,
    "last_posted_title": None,
    "last_posted_at": None,
    "queue_size": 0,
    "channel": getattr(config, "TELEGRAM_CHANNEL_ID", "@deal_pulse_alerts")
}

def get_total_queued_count() -> int:
    return sum(q.qsize() for q in _platform_queues.values())

def get_broadcaster_stats() -> dict:
    """Return live status of the broadcaster."""
    return {
        **broadcaster_stats,
        "history_size": len(_last_posted_product_ids),
        "last_posted_platform": _last_posted_platform,
        "queue_size": get_total_queued_count(),
        "platform_queues": {k: q.qsize() for k, q in _platform_queues.items()},
        "channel": getattr(config, "TELEGRAM_CHANNEL_ID", "@deal_pulse_alerts"),
        "now": datetime.now(timezone.utc).isoformat()
    }

async def queue_deal_for_platform(platform: str, deal_data: dict) -> bool:
    """Pushes an incoming deal into the designated platform queue for its scheduled turn."""
    plat = (platform or "amazon").lower()
    if plat not in _platform_queues:
        plat = "amazon"
    q = _platform_queues[plat]
    pid = deal_data.get("product_id")
    if pid and await is_on_cooldown(pid):
        logger.debug(f"Deal #{pid} ({plat}) is on cooldown. Not queueing.")
        return False
    try:
        q.put_nowait(deal_data)
        _step_b_empty_until.pop(plat, None)
        broadcaster_stats["queue_size"] = get_total_queued_count()
        logger.info(f"📥 Queued deal #{pid} for [{plat.upper()}] (Platform queue size: {q.qsize()}, Total: {broadcaster_stats['queue_size']})")
        return True
    except asyncio.QueueFull:
        logger.warning(f"Platform queue for {plat} is full.")
        return False

async def _verify_step_c_candidate(cand: dict, store: str) -> bool:
    """Re-verify a catalog candidate's live price, MRP, and stock before broadcasting to Telegram/Deals."""
    pid = cand.get("product_id")
    url = str(cand.get("product_url") or "").strip()
    if not url:
        return True
    try:
        from budgetby.scrapers.amazon import AmazonScraper
        from budgetby.scrapers.flipkart import FlipkartScraper
        from budgetby.scrapers.myntra import MyntraScraper
        from budgetby.scrapers.ajio import AjioScraper
        from budgetby.scrapers.nykaa import NykaaScraper
        scr_cls = {
            "amazon": AmazonScraper, "flipkart": FlipkartScraper,
            "myntra": MyntraScraper, "ajio": AjioScraper, "nykaa": NykaaScraper,
        }.get(store)
        if not scr_cls:
            return True

        live = None
        for attempt in range(2):
            try:
                live = await asyncio.wait_for(scr_cls()._do_scrape_product(url), timeout=9)
            except Exception:
                live = None
            is_waf = (
                not live
                or live.get("error_code") in (403, 429, 503)
                or (not (live.get("title") or "").strip() and float(live.get("current_price") or 0.0) <= 0)
            )
            if not is_waf:
                break
            if attempt == 0:
                await asyncio.sleep(0.8)

        if not live or live.get("error_code") in (403, 429, 503):
            # Datacenter WAF/rate-limit (common on Flipkart/Myntra): allow if DB row was verified within <= 72h;
            # never post unverified stale DB prices/MRPs when store scrape is blocked.
            lc_dt = cand.get("last_checked")
            is_fresh_db = False
            if isinstance(lc_dt, datetime):
                if lc_dt.tzinfo is None:
                    lc_dt = lc_dt.replace(tzinfo=timezone.utc)
                is_fresh_db = (datetime.now(timezone.utc) - lc_dt).total_seconds() <= 259200
            old_p = float(cand.get("current_price") or 0.0)
            old_m = float(cand.get("mrp") or 0.0)
            min_sav = float(getattr(config, "MIN_DEAL_SAVINGS_INR", 30.0))
            min_disc = float(getattr(config, "MIN_DEAL_DISCOUNT_PCT", 10.0)) / 100.0
            aff_u = str(cand.get("affiliate_url") or "")
            if (
                is_fresh_db
                and old_p > 0
                and old_m > old_p
                and old_m <= (15.0 * old_p)
                and (old_m - old_p) >= min_sav
                and ((old_m - old_p) / old_m) >= min_disc
                and _has_channel_affiliate(aff_u, store)
            ):
                cand["_live_verified"] = False
                logger.debug(f"🛡️ [STEP C WAF FALLBACK] Allowing recently-checked {store} deal #{pid} (datacenter scrape blocked).")
                return True
            logger.info(f"🛡️ [STEP C GUARD] Skipped #{pid} ({store}): live check blocked and DB snapshot stale.")
            return False

        live_p = float(live.get("current_price") or 0.0)
        live_m = float(live.get("mrp") or live_p)
        if not bool(live.get("in_stock", True)) or live_p <= 0:
            # Guard: if scraper returned empty title + 0 price, treat as WAF block, not OOS
            if not (live.get("title") or "").strip() and live_p <= 0:
                lc_dt = cand.get("last_checked")
                is_fresh_db = False
                if isinstance(lc_dt, datetime):
                    if lc_dt.tzinfo is None:
                        lc_dt = lc_dt.replace(tzinfo=timezone.utc)
                    is_fresh_db = (datetime.now(timezone.utc) - lc_dt).total_seconds() <= 259200
                old_p = float(cand.get("current_price") or 0.0)
                old_m = float(cand.get("mrp") or 0.0)
                cand["_live_verified"] = False
                return is_fresh_db and old_p > 0 and old_m > old_p and _has_channel_affiliate(str(cand.get("affiliate_url") or ""), store)
            if pid:
                await database.execute("UPDATE products SET in_stock = FALSE, last_checked = NOW() WHERE id = $1;", pid)
            return False

        if live_m < live_p or live_m > 15.0 * live_p or live_m > 500000:
            live_m = live_p

        old_p = float(cand.get("current_price") or 0.0)
        old_m = float(cand.get("mrp") or 0.0)
        if pid and (abs(live_p - old_p) >= 1.0 or abs(live_m - old_m) >= 1.0):
            await database.execute(
                "UPDATE products SET current_price = $1, mrp = $2, in_stock = TRUE, last_checked = NOW() WHERE id = $3;",
                live_p, live_m, pid,
            )

        min_sav = float(getattr(config, "MIN_DEAL_SAVINGS_INR", 30.0))
        min_disc = float(getattr(config, "MIN_DEAL_DISCOUNT_PCT", 10.0)) / 100.0
        if live_m <= live_p or (live_m - live_p) < min_sav or ((live_m - live_p) / live_m) < min_disc:
            logger.info(f"🛡️ [STEP C GUARD] Skipped #{pid} ({store}): live ₹{live_p} / MRP ₹{live_m} has no valid discount.")
            return False

        cand["_live_verified"] = True
        cand["current_price"] = live_p
        cand["posted_price"] = live_p
        cand["mrp"] = live_m
        cand["posted_mrp"] = live_m
        cand["deal_score"] = round(((live_m - live_p) / live_m) * 100.0, 1)
        return True
    except Exception as ve:
        logger.debug(f"Step C live check notice for #{pid}: {ve}")
        return False


async def _fetch_deal_candidate_for_store(store: str, exclude_ids: set, skip_hunter: bool = False) -> dict | None:
    """
    Fetch unposted deal candidate strictly for the specified store following local deduplication & cooldown rules.
    Guarantees strict platform quota per rotation cycle.
    """
    global _broadcast_post_counter
    store = store.lower()

    # Priority 1: Check in-memory platform queue (burst deals queued from Telegram listener or hunter)
    q = _platform_queues.get(store)
    if q and not q.empty():
        while not q.empty():
            try:
                candidate = q.get_nowait()
                pid = candidate.get("product_id")
                if pid and pid not in exclude_ids and not await is_on_cooldown(pid):
                    return candidate
            except asyncio.QueueEmpty:
                break

    exclude_clause = ""
    if exclude_ids:
        recent_list = [int(i) for i in list(exclude_ids)[-250:] if str(i).isdigit()]
        if recent_list:
            exclude_clause = f"AND d.product_id NOT IN ({','.join(str(i) for i in recent_list)})"

    # Enforce 90% Flash Hunter vs 10% Database ratio (skipped on fast retries)
    prefer_hunter = (not skip_hunter) and (_broadcast_post_counter % 10 != 0)

    if prefer_hunter:
        # Step A: Live Flash Hunter - Discover fresh high-discount loot on the fly!
        try:
            from budgetby.engine.live_hunter import hunt_live_store_deal
            hunt_deal = await asyncio.wait_for(hunt_live_store_deal(store), timeout=15)
            if hunt_deal and hunt_deal.get("product"):
                hp = hunt_deal["product"]
                pid = hp.get("id")
                if pid and pid not in exclude_ids and not await is_on_cooldown(pid):
                    return {
                        "deal_id": 0,
                        "product_id": pid,
                        "posted_price": hp.get("current_price"),
                        "posted_mrp": hp.get("mrp"),
                        "deal_score": hunt_deal.get("score", 85.0),
                        "badge": hunt_deal.get("badge", "HOT_DEAL"),
                        "posted_at": None,
                        "title": hp.get("title"),
                        "platform": store,
                        "product_url": hp.get("product_url"),
                        "affiliate_url": hp.get("affiliate_url"),
                        "image_url": hp.get("image_url"),
                        "current_price": hp.get("current_price"),
                        "mrp": hp.get("mrp"),
                        "category": hp.get("category"),
                        "rating": hp.get("rating")
                    }
        except Exception as he:
            logger.debug(f"Live hunt candidate note for {store}: {he}")

    # Step B: Fresh unposted deals in database (posted_at IS NULL) — skip polling DB while empty cache is warm
    now_mono = time.monotonic()
    row = None
    if now_mono >= _step_b_empty_until.get(store, 0.0):
        row = await database.fetchrow(f"""
            SELECT d.id as deal_id, d.product_id, d.posted_price, d.posted_mrp, 
                   d.deal_score, d.badge, d.posted_at,
                   p.title, p.platform, p.product_url, p.affiliate_url, p.image_url, 
                   p.current_price, p.mrp, p.category, p.rating
            FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE p.in_stock = TRUE AND p.status = 'ACTIVE'
              AND d.posted_at IS NULL
              AND p.platform = '{store}'
              AND LENGTH(TRIM(COALESCE(p.title, ''))) > 8
              AND LOWER(TRIM(p.title)) <> 'product'
              AND p.title !~* '^(dp|gp|product)/[a-z0-9]{{6,}}$'
              {exclude_clause}
            ORDER BY (
                CASE
                    WHEN LOWER(p.platform) = 'amazon' AND (p.affiliate_url ILIKE '%dealpulse21-21%' OR p.affiliate_url ILIKE '%amzn.to%') THEN 1
                    WHEN LOWER(p.platform) = 'flipkart' AND (p.affiliate_url ILIKE '%fktr.in%' OR p.affiliate_url ILIKE '%ekaro.in%') THEN 1
                    WHEN LOWER(p.platform) = 'myntra' AND (p.affiliate_url ILIKE '%myntr.it%' OR p.affiliate_url ILIKE '%ekaro.in%') THEN 1
                    WHEN LOWER(p.platform) = 'ajio' AND (p.affiliate_url ILIKE '%ajiio.in%' OR p.affiliate_url ILIKE '%ekaro.in%') THEN 1
                    WHEN LOWER(p.platform) = 'nykaa' AND (p.affiliate_url ILIKE '%clnk.in%' OR p.affiliate_url ILIKE '%ekaro.in%') THEN 1
                    ELSE 0
                END
            ) DESC, d.id DESC
            LIMIT 1;
        """)
        if row:
            pid = row["product_id"]
            if not await is_on_cooldown(pid):
                return dict(row)
        else:
            _step_b_empty_until[store] = now_mono + _STEP_B_EMPTY_TTL

    # If prefer_hunter was False (1 in 10 count), try Live Flash Hunter now as fallback
    if not skip_hunter and not prefer_hunter:
        try:
            from budgetby.engine.live_hunter import hunt_live_store_deal
            hunt_deal = await asyncio.wait_for(hunt_live_store_deal(store), timeout=15)
            if hunt_deal and hunt_deal.get("product"):
                hp = hunt_deal["product"]
                pid = hp.get("id")
                if pid and pid not in exclude_ids and not await is_on_cooldown(pid):
                    return {
                        "deal_id": 0,
                        "product_id": pid,
                        "posted_price": hp.get("current_price"),
                        "posted_mrp": hp.get("mrp"),
                        "deal_score": hunt_deal.get("score", 85.0),
                        "badge": hunt_deal.get("badge", "HOT_DEAL"),
                        "posted_at": None,
                        "title": hp.get("title"),
                        "platform": store,
                        "product_url": hp.get("product_url"),
                        "affiliate_url": hp.get("affiliate_url"),
                        "image_url": hp.get("image_url"),
                        "current_price": hp.get("current_price"),
                        "mrp": hp.get("mrp"),
                        "category": hp.get("category"),
                        "rating": hp.get("rating")
                    }
        except Exception as he:
            logger.debug(f"Live hunt candidate note for {store}: {he}")

    # Step C: High-performance indexed catalog scan with 15-min per-store candidate RAM pool (cuts DB egress by >90%)
    try:
        cached_entry = _step_c_pool.get(store)
        now_c = time.monotonic()
        if cached_entry and now_c < cached_entry[1]:
            pool_list = cached_entry[0]
            checks = 0
            while pool_list and checks < 4:
                cand = pool_list.pop(0)
                pid = cand.get("product_id")
                if pid and pid not in exclude_ids and not await is_on_cooldown(pid):
                    checks += 1
                    if await _verify_step_c_candidate(cand, store):
                        cand["deal_id"] = 0
                        return cand

        exclude_arr = [int(i) for i in list(exclude_ids)[-300:] if str(i).isdigit()]
        min_savings_inr = float(getattr(config, "MIN_DEAL_SAVINGS_INR", 30.0))
        import time as _t
        fresh_offset = ((int(_t.time()) // 900) * 100) % 300
        broad_offset = ((int(_t.time()) // 900) * 500) % 3000
        slice_plans = []
        if fresh_offset > 0:
            slice_plans.append((True, fresh_offset))
        slice_plans.append((True, 0))
        if broad_offset > 0:
            slice_plans.append((False, broad_offset))
        slice_plans.append((False, 0))

        for only_fresh, slice_offset in slice_plans:
            fresh_filter = "AND p.last_checked >= NOW() - INTERVAL '72 hours'" if only_fresh else ""
            candidates = await database.fetch(f"""
                WITH candidate_slice AS (
                    SELECT p.id, p.title, p.platform, p.product_url, p.affiliate_url, p.image_url,
                           p.current_price, p.mrp, p.category, p.rating, p.all_time_low, p.min_30d, p.last_checked
                    FROM products p
                    WHERE p.status = 'ACTIVE' AND p.in_stock = TRUE AND p.platform = $1
                      {fresh_filter}
                    LIMIT 1500 OFFSET $5
                )
                SELECT p.id as product_id, p.current_price as posted_price, p.mrp as posted_mrp,
                       ROUND((((p.mrp - p.current_price)/NULLIF(p.mrp,0)) * 100)::numeric, 1) as deal_score,
                       'HOT_DEAL' as badge, NOW() as posted_at,
                       p.title, p.platform, p.product_url, p.affiliate_url, p.image_url,
                       p.current_price, p.mrp, p.category, p.rating,
                       p.all_time_low, p.min_30d, p.last_checked
                FROM candidate_slice p
                WHERE p.current_price > 0 AND p.mrp > p.current_price
                  AND ((p.mrp - p.current_price) / p.mrp) >= $2
                  AND (p.mrp - p.current_price) >= $4
                  AND LENGTH(TRIM(COALESCE(p.title, ''))) > 8
                  AND LOWER(TRIM(p.title)) <> 'product'
                  AND p.title !~* '^(dp|gp|product)/[a-z0-9]{{6,}}$'
                  AND (
                      ($1 = 'amazon' AND (p.affiliate_url ILIKE '%dealpulse21-21%' OR p.affiliate_url ILIKE '%amzn.to%')) OR
                      ($1 = 'flipkart' AND (p.affiliate_url ILIKE '%fktr.in%' OR p.affiliate_url ILIKE '%ekaro.in%')) OR
                      ($1 = 'myntra' AND (p.affiliate_url ILIKE '%myntr.it%' OR p.affiliate_url ILIKE '%ekaro.in%')) OR
                      ($1 = 'ajio' AND (p.affiliate_url ILIKE '%ajiio.in%' OR p.affiliate_url ILIKE '%ekaro.in%')) OR
                      ($1 = 'nykaa' AND (p.affiliate_url ILIKE '%ekaro.in%' OR (p.affiliate_url ILIKE '%affid=affgrowth%' AND p.affiliate_url ILIKE '%5549565%')))
                  )
                  AND NOT (p.id = ANY($3::bigint[]))
                  AND NOT EXISTS (
                      SELECT 1 FROM deals d
                      WHERE d.product_id = p.id
                        AND d.posted_at >= NOW() - INTERVAL '7 days'
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM post_cooldowns c
                      WHERE c.product_id = p.id
                        AND c.expires_at > NOW()
                  )
                ORDER BY
                    CASE WHEN p.last_checked >= NOW() - INTERVAL '24 hours' THEN 0 ELSE 1 END,
                    CASE
                        WHEN ((p.mrp - p.current_price) / p.mrp) >= 0.25 THEN 0
                        WHEN ((p.mrp - p.current_price) / p.mrp) >= 0.15 THEN 1
                        ELSE 2
                    END
                LIMIT 25;
            """, store, 0.08, exclude_arr, min_savings_inr, slice_offset)

            if candidates:
                _brand_doms = {
                    "amazon": ("dealpulse21-21", "amzn.to"),
                    "flipkart": ("fktr.in", "ekaro.in"),
                    "myntra": ("myntr.it", "ekaro.in"),
                    "ajio": ("ajiio.in", "ekaro.in"),
                    "nykaa": ("ekaro.in",),
                }.get(store, ())
                sorted_candidates = sorted(
                    candidates,
                    key=lambda x: (
                        1 if any(d in str(x.get("affiliate_url") or "").lower() for d in _brand_doms) else 0,
                        1 if float(x["current_price"] or 0) <= float(x.get("min_30d") or x.get("all_time_low") or x["current_price"] or 0) else 0,
                        float(x["deal_score"] or 0)
                    ),
                    reverse=True
                )
                pool_dicts = [dict(r) for r in sorted_candidates]
                _step_c_pool[store] = (pool_dicts, time.monotonic() + _STEP_C_POOL_TTL)
                checks = 0
                while pool_dicts and checks < 6:
                    cand = pool_dicts.pop(0)
                    pid = cand.get("product_id")
                    if pid and pid not in exclude_ids and not await is_on_cooldown(pid):
                        checks += 1
                        if await _verify_step_c_candidate(cand, store):
                            cand["deal_id"] = 0
                            return cand
    except Exception as c_err:
        logger.warning(f"Error fetching Step C candidates for {store}: {c_err}")

    return None

async def broadcast_single_deal(deal_row: dict) -> bool:
    """
    Converts affiliate link, posts formatted deal to Telegram, updates website database,
    and applies strict cooldown to guarantee zero duplicates.
    """
    global _last_posted_platform, _last_posted_product_ids
    bot_token = getattr(config, "TELEGRAM_BOT_TOKEN", "").strip()
    if not bot_token:
        logger.warning("TELEGRAM_BOT_TOKEN is not configured; cannot broadcast.")
        return False
    channel_id = getattr(config, "TELEGRAM_CHANNEL_ID", "").strip() or "@deal_pulse_alerts"

    pid = deal_row["product_id"]
    if not pid or await is_on_cooldown(pid):
        logger.info(f"🛡️ #{pid} on cooldown at broadcast time. Skipping.")
        return False

    _last_posted_product_ids.add(pid)
    if len(_last_posted_product_ids) > 600:
        first_val = next(iter(_last_posted_product_ids))
        _last_posted_product_ids.remove(first_val)

    prod_dict = dict(deal_row)
    prod_dict["id"] = pid
    platform = (prod_dict.get("platform") or "amazon").lower()

    # 100% STRICT AFFILIATE SHORTLINK ENFORCEMENT FOR TELEGRAM CHANNEL:
    # Amazon uses dealpulse21-21/amzn.to; FK/MYN/AJIO require fktr.in/myntr.it/ajiio.in/ekaro.in;
    # Nykaa prefers ekaro.in shortlink first and falls back to official EarnKaro Profit Link params (never clnk.in).
    aff_url = await get_or_create_affiliate_link(prod_dict, force_fresh=False, allow_fallback=False, allow_bot=True)
    if (not aff_url or not _has_channel_affiliate(aff_url, platform)) and platform == "nykaa":
        aff_url = await get_or_create_affiliate_link(prod_dict, force_fresh=False, allow_fallback=True, allow_bot=False)
    if not aff_url or not _has_channel_affiliate(aff_url, platform):
        logger.warning(
            f"⚠️ [AFFILIATE GUARD] Product {pid} ({platform}) lacks branded shortlink (bot skipped/throttled). "
            f"Skipping channel post to avoid raw/fallback link and falling back to pre-converted catalog deal."
        )
        return False

    prod_dict["affiliate_url"] = aff_url

    # Format message
    score = float(deal_row.get("deal_score") or 50.0)
    badge = deal_row.get("badge") or "HOT_DEAL"
    deal_info = {
        "deal_score": score,
        "badge": badge,
        "posted_price": float(deal_row.get("posted_price") or prod_dict.get("current_price") or 0),
        "posted_mrp": float(deal_row.get("posted_mrp") or prod_dict.get("mrp") or 0)
    }

    if score >= 70 or badge in ("ATL", "LOOT"):
        caption = format_mega_deal(prod_dict, deal_info)
    else:
        caption = format_today_deal(prod_dict, deal_info)

    image_url = prod_dict.get("image_url")
    if image_url and "myntassets.com" in image_url:
        image_url = image_url.replace("($height)", "720").replace("($qualityPercentage)", "90").replace("($width)", "540").replace("http://", "https://")
    api_base = f"https://api.telegram.org/bot{bot_token}"

    posted = False
    message_id = None

    # Attempt 1: Fetch and convert photo to clean JPEG (handles AVIF/WebP formats that Telegram rejects)
    if image_url and image_url.startswith("http"):
        try:
            async with AsyncSession(impersonate="chrome124", timeout=8) as dl_sess:
                r_img = await dl_sess.get(image_url)
            if r_img.status_code == 200 and len(r_img.content) > 1000:
                im = Image.open(io.BytesIO(r_img.content)).convert("RGB")
                buf = io.BytesIO()
                im.save(buf, format="JPEG", quality=88)
                buf.seek(0)
                async with httpx.AsyncClient(timeout=15) as tg_client:
                    files = {"photo": ("product.jpg", buf.getvalue(), "image/jpeg")}
                    data = {"chat_id": channel_id, "caption": caption, "parse_mode": "HTML"}
                    tg_resp = await tg_client.post(f"{api_base}/sendPhoto", data=data, files=files)
                    if tg_resp.status_code == 200:
                        posted = True
                        try:
                            message_id = tg_resp.json().get("result", {}).get("message_id")
                        except Exception:
                            pass
        except Exception as img_err:
            logger.debug(f"Photo upload fallback: {img_err}")

    # Attempt 2: Fallback to direct URL sendPhoto
    if not posted and image_url and image_url.startswith("http"):
        try:
            async with AsyncSession(timeout=10) as session:
                resp = await session.post(f"{api_base}/sendPhoto", json={
                    "chat_id": channel_id,
                    "photo": image_url,
                    "caption": caption,
                    "parse_mode": "HTML"
                })
                if resp.status_code == 200:
                    posted = True
                    try:
                        message_id = resp.json().get("result", {}).get("message_id")
                    except Exception:
                        pass
        except Exception as p_err:
            logger.debug(f"Direct sendPhoto fallback: {p_err}")

    # Attempt 3: Fallback to sendMessage
    if not posted:
        try:
            async with AsyncSession(timeout=10) as session:
                resp = await session.post(f"{api_base}/sendMessage", json={
                    "chat_id": channel_id,
                    "text": caption,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": False
                })
                if resp.status_code == 200:
                    posted = True
                    try:
                        message_id = resp.json().get("result", {}).get("message_id")
                    except Exception:
                        pass
        except Exception as m_err:
            logger.warning(f"Telegram sendMessage fallback error: {m_err}")

    if posted:
        global _broadcast_post_counter
        _broadcast_post_counter += 1
        _last_posted_platform = platform
        broadcaster_stats["total_posted"] += 1
        broadcaster_stats["last_posted_platform"] = _last_posted_platform
        broadcaster_stats["last_posted_product_id"] = pid
        broadcaster_stats["last_posted_title"] = prod_dict.get("title", "")[:50]
        broadcaster_stats["last_posted_at"] = datetime.now(timezone.utc).isoformat()
        logger.info(f"🚀 [POSTED #{broadcaster_stats['total_posted']}] Deal {pid} [{_last_posted_platform.upper()}]: {prod_dict.get('title', '')[:30]} → {channel_id}")

        # Set strict 72h anti-spam cooldown (product ID, SKU/ASIN, and title/variant prefix)
        await set_cooldown(pid, getattr(config, "PRICE_DROP_COOLDOWN_HOURS", 72))

        # Synchronize deal & product tables with current timestamp for website storefront
        posted_price = float(deal_row.get("posted_price") or prod_dict.get("current_price") or 0)
        posted_mrp = float(deal_row.get("posted_mrp") or prod_dict.get("mrp") or posted_price)
        savings = max(0.0, posted_mrp - posted_price)
        savings_pct = (savings / posted_mrp * 100) if posted_mrp > 0 else 0.0

        posted_deal_id = None
        try:
            posted_deal_id = await database.fetchval("""
                INSERT INTO deals (
                    product_id, deal_type, posted_price, posted_mrp,
                    savings_amount, savings_pct, deal_score, badge,
                    source_channel, posted_at
                ) VALUES (
                    $1, 'price_drop', $2, $3, $4, $5, $6, $7, 'cloud_broadcaster', NOW()
                )
                ON CONFLICT (product_id) DO UPDATE SET
                    posted_price = EXCLUDED.posted_price,
                    posted_mrp = EXCLUDED.posted_mrp,
                    savings_amount = EXCLUDED.savings_amount,
                    savings_pct = EXCLUDED.savings_pct,
                    deal_score = EXCLUDED.deal_score,
                    badge = EXCLUDED.badge,
                    deal_type = 'price_drop',
                    source_channel = EXCLUDED.source_channel,
                    posted_at = NOW()
                RETURNING id;
            """, pid, posted_price, posted_mrp, savings, savings_pct, score, badge)

            await database.execute("""
                UPDATE products
                SET all_time_low = LEAST(COALESCE(NULLIF(all_time_low, 0), current_price), current_price),
                    min_30d = LEAST(COALESCE(NULLIF(min_30d, 0), current_price), current_price),
                    min_90d = LEAST(COALESCE(NULLIF(min_90d, 0), current_price), current_price),
                    last_price_change = NOW(),
                    last_checked = CASE WHEN $3 THEN NOW() ELSE last_checked END,
                    affiliate_url = COALESCE($2, affiliate_url)
                WHERE id = $1;
            """, pid, aff_url, bool(deal_row.get("_live_verified", True)))

            # Invalidate home SSR cache so deal appears in Just Dropped immediately without wiping query caches
            try:
                from budgetby.dashboard.app import ram_cache
                await ram_cache.delete("ssr_html:home")
            except Exception:
                pass
        except Exception as db_sync_err:
            logger.warning(f"Error synchronizing deal/product table: {db_sync_err}")

        if message_id:
            try:
                effective_deal_id = int(posted_deal_id or deal_row.get("deal_id") or 0)
                if effective_deal_id > 0:
                    await database.insert_deal_tracking(
                        deal_id=effective_deal_id,
                        product_id=pid,
                        message_id=message_id,
                        channel_id=channel_id,
                        caption=caption,
                        price=posted_price
                    )
            except Exception as tr_err:
                logger.warning(f"Tracking insert notice for product {pid}: {tr_err}")

        return True

    return False

async def drain_all_queues_immediately():
    """
    Fast queue drain: when total queued items reach >= 10,
    drains queued products strictly preserving the exact 11-slot rotation cycle:
    Amazon: 3, Flipkart: 3, Ajio: 2, Myntra: 2, Nykaa: 1.
    Strictly forbids consecutive posts from the same platform.
    """
    total_q = get_total_queued_count()
    if total_q < 10:
        return
    logger.info(f"⚡ [QUEUE BURST DRAIN] Total queued deals ({total_q}) >= 10! Draining queued products in exact rotation order...")

    global _current_seq_idx, _last_posted_platform
    # Iterate through the rotation cycle to maintain balanced quotas
    for _ in range(len(ROTATION_SEQUENCE)):
        plat = ROTATION_SEQUENCE[_current_seq_idx % len(ROTATION_SEQUENCE)]
        if plat == _last_posted_platform:
            _current_seq_idx += 1
            plat = ROTATION_SEQUENCE[_current_seq_idx % len(ROTATION_SEQUENCE)]

        q = _platform_queues.get(plat)
        if q and not q.empty():
            try:
                candidate = q.get_nowait()
                pid = candidate.get("product_id")
                if pid and not await is_on_cooldown(pid):
                    success = await broadcast_single_deal(candidate)
                    if success:
                        _current_seq_idx += 1
                        await asyncio.sleep(2.0)  # Paced 2s delay between burst posts
            except Exception as de:
                logger.warning(f"Burst drain error on {plat}: {de}")

    broadcaster_stats["queue_size"] = get_total_queued_count()

async def _sync_rotation_state_from_db():
    """Initialize _last_posted_platform and _current_seq_idx from latest posted deal in DB."""
    global _current_seq_idx, _last_posted_platform
    try:
        row = await database.fetchrow("""
            SELECT p.platform
            FROM deals d
            JOIN products p ON p.id = d.product_id
            WHERE d.posted_at IS NOT NULL
            ORDER BY d.posted_at DESC
            LIMIT 1;
        """)
        if row and row.get("platform"):
            last_plat = str(row["platform"]).lower().strip()
            _last_posted_platform = last_plat
            for idx, plat in enumerate(ROTATION_SEQUENCE):
                if plat == last_plat:
                    _current_seq_idx = (idx + 1) % len(ROTATION_SEQUENCE)
                    break
            logger.info(f"🔄 [ROTATION SYNC] Resumed after [{last_plat.upper()}] -> next slot #{_current_seq_idx} ({ROTATION_SEQUENCE[_current_seq_idx].upper()})")
    except Exception as e:
        logger.debug(f"Rotation DB sync note: {e}")


async def run_paced_30s_broadcaster():
    """
    Continuous 30-second loop posting deals to Telegram & ensuring live website deals.
    Respects rotation sequence, handles surplus queueing, and triggers burst drain when queue >= 10.
    """
    logger.info("⚡ [30s CLOUD BROADCASTER] Initializing continuous 30-second deal poster...")
    broadcaster_stats["status"] = "running"
    global _current_seq_idx, _last_posted_platform
    await asyncio.sleep(5)
    if database._pool is None:
        await database.init_pool()
    await _sync_rotation_state_from_db()

    while True:
        cycle_start = time.monotonic()
        try:
            if database._pool is None:
                await database.init_pool()

            # Determine target store from the scheduled sequence
            target_plat = ROTATION_SEQUENCE[_current_seq_idx % len(ROTATION_SEQUENCE)]

            # Strict Anti-clustering rule: never post the same store twice in a row
            for _ in range(len(ROTATION_SEQUENCE)):
                if target_plat != _last_posted_platform:
                    break
                _current_seq_idx += 1
                target_plat = ROTATION_SEQUENCE[_current_seq_idx % len(ROTATION_SEQUENCE)]

            # 1. Fetch next candidate deal strictly prioritizing target store
            # When @ekconverter9bot is cooling down for shortlink stores, skip directly to pre-converted Step C catalog
            skip_h = target_plat in ("flipkart", "myntra", "ajio") and is_bot_in_cooldown("ekconverter9bot") > 0
            attempt_excludes = set(_last_posted_product_ids)
            deal_row = await _fetch_deal_candidate_for_store(target_plat, attempt_excludes, skip_hunter=skip_h)
            posted_ok = False

            if deal_row:
                posted_ok = await broadcast_single_deal(deal_row)
                if not posted_ok:
                    if deal_row.get("product_id"):
                        attempt_excludes.add(deal_row["product_id"])
                    # Fast retries from DB catalog (skip_hunter=True avoids 15s hunter timeout)
                    for retry_attempt in range(2):
                        logger.info(f"Target platform [{target_plat.upper()}] attempt {retry_attempt+1} failed; retrying alternate candidate for {target_plat.upper()}...")
                        deal_row_retry = await _fetch_deal_candidate_for_store(target_plat, attempt_excludes, skip_hunter=True)
                        if deal_row_retry:
                            posted_ok = await broadcast_single_deal(deal_row_retry)
                            if posted_ok:
                                break
                            if deal_row_retry.get("product_id"):
                                attempt_excludes.add(deal_row_retry["product_id"])

            if not posted_ok and not deal_row:
                logger.warning(f"No candidates currently available for target platform [{target_plat.upper()}] this cycle.")

            # Always advance sequence index so scheduled rotation progresses strictly in ratio
            _current_seq_idx += 1

        except Exception as e:
            logger.error(f"Error in run_paced_30s_broadcaster loop: {e}")

        broadcaster_stats["queue_size"] = get_total_queued_count()
        # Maintain strict 30-second cadence (subtracting cycle execution time)
        cycle_elapsed = time.monotonic() - cycle_start
        await asyncio.sleep(max(5.0, 30.0 - cycle_elapsed))

async def run_continuous_deal_hunter_daemon():
    """
    Dedicated Continuous Deal Hunter:
    Constantly scans 298 category feeds across all 5 stores round-robin.
    Whenever a fresh high-discount deal is discovered, queues it for its platform turn!
    """
    logger.info("🎯 [CONTINUOUS DEAL HUNTER] Starting 24/7 background deal finder across all 5 platforms...")
    await asyncio.sleep(10)  # Brief startup delay
    from budgetby.engine.live_hunter import hunt_live_store_deal

    hunt_stores = ["amazon", "flipkart", "myntra", "ajio", "nykaa"]
    hunt_idx = 0

    while True:
        cycle_start = time.monotonic()
        try:
            if database._pool is None:
                await database.init_pool()

            store = hunt_stores[hunt_idx % len(hunt_stores)]
            hunt_idx += 1

            # Only hunt if that platform's queue has < 5 deals (avoids unnecessary database round-trips)
            q = _platform_queues.get(store)
            if q and q.qsize() < 5:
                hunt_deal = await hunt_live_store_deal(store)
                if hunt_deal and hunt_deal.get("product"):
                    hp = hunt_deal["product"]
                    pid = hp.get("id")
                    if pid and pid not in _last_posted_product_ids and not await is_on_cooldown(pid):
                        deal_payload = {
                            "deal_id": 0,
                            "product_id": pid,
                            "posted_price": hp.get("current_price"),
                            "posted_mrp": hp.get("mrp"),
                            "deal_score": hunt_deal.get("score", 85.0),
                            "badge": hunt_deal.get("badge", "HOT_DEAL"),
                            "posted_at": None,
                            "title": hp.get("title"),
                            "platform": store,
                            "product_url": hp.get("product_url"),
                            "affiliate_url": hp.get("affiliate_url"),
                            "image_url": hp.get("image_url"),
                            "current_price": hp.get("current_price"),
                            "mrp": hp.get("mrp"),
                            "category": hp.get("category"),
                            "rating": hp.get("rating")
                        }
                        await queue_deal_for_platform(store, deal_payload)

            # Paced sleep between category scans (45s reduces DB roundtrips by 73% while keeping queues stocked)
            await asyncio.sleep(45)

        except Exception as e:
            logger.error(f"Continuous hunter loop error: {e}")
            await asyncio.sleep(15)
