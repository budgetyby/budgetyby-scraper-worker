"""
Affiliate Deal Converter Worker.
Systematically converts ALL active deals AND full-catalog products into real
Amazon (dealpulse21-21) and EarnKaro (fktr.in, myntr.it, ajiio.in, ekaro.in) / Cuelinks (clnk.in) tracking links.

Strict Safeguards:
1. Deterministic repair ensures zero products ever lack monetization (Amazon tag / affgrowth / linksredirect).
2. Strictly 1-by-1 sequential Telegram bot conversion (never batches multiple URLs).
3. Skips bots currently in cooldown so a paused Cuelinks campaign never stalls Flipkart/Myntra/Ajio.
4. Covers 3 priority tiers: recent deals -> all in-stock products -> full catalog backlog.
"""
import asyncio
import logging
import re
import time
from budgetby import config, database
from budgetby.cloud_scraper import (
    get_cloud_telethon_client,
    convert_via_cloud_telegram_bots,
    unwrap_merchant_url,
    is_strict_branded_shortlink,
    is_bot_in_cooldown,
    is_nykaa_conversion_paused,
)

logger = logging.getLogger("budgetby.affiliate.converter_worker")

CONVERTER_STATS = {
    "total_converted": 0,
    "last_product_id": None,
    "last_converted_url": None,
    "status": "idle",
}

_failed_backoff: dict[int, float] = {}
_LAST_FALLBACK_REPAIR_TS: float = 0.0

_SHORTLINK_CONDITION_SQL = """
(
    (LOWER({p}platform) = 'nykaa' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%clnk.in%' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
    (LOWER({p}platform) = 'flipkart' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%fktr.in%' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
    (LOWER({p}platform) = 'myntra' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%myntr.it%' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
    (LOWER({p}platform) = 'ajio' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%ajiio.in%' AND COALESCE({p}affiliate_url, '') NOT ILIKE '%ekaro.in%')
)
"""


def _needs_shortlink(plat: str, aff_url: str) -> bool:
    u = (aff_url or "").lower()
    if plat == "flipkart":
        return not ("fktr.in" in u or "ekaro.in" in u)
    if plat == "myntra":
        return not ("myntr.it" in u or "ekaro.in" in u)
    if plat == "ajio":
        return not ("ajiio.in" in u or "ekaro.in" in u)
    if plat == "nykaa":
        return not ("clnk.in" in u or "ekaro.in" in u)
    return False


def get_converter_status() -> dict:
    return dict(CONVERTER_STATS)


async def ensure_deterministic_affiliate_fallbacks(limit: int = 250) -> int:
    """
    Zero-bot deterministic repair: guarantees every product (Amazon + 4 non-Amazon stores)
    at least carries valid affiliate attribution immediately, never empty or raw URL.
    """
    rows = await database.fetch("""
        SELECT id, LOWER(platform) AS platform, product_url, affiliate_url
        FROM (
            SELECT id, platform, product_url, affiliate_url
            FROM products
            ORDER BY id DESC
            LIMIT 3000
        ) recent_products
        WHERE COALESCE(TRIM(affiliate_url), '') = ''
           OR affiliate_url = product_url
           OR (LOWER(platform) = 'amazon' AND COALESCE(affiliate_url, '') NOT ILIKE '%dealpulse21-21%' AND COALESCE(affiliate_url, '') NOT ILIKE '%amzn.to%')
           OR (LOWER(platform) IN ('flipkart', 'myntra', 'ajio') AND COALESCE(affiliate_url, '') !~* '(fktr\\.in|myntr\\.it|ajiio\\.in|ekaro\\.in|affgrowth)')
           OR (LOWER(platform) = 'nykaa' AND COALESCE(affiliate_url, '') !~* '(clnk\\.in|ekaro\\.in|linksredirect\\.com|affgrowth)')
        ORDER BY id DESC
        LIMIT $1;
    """, limit)

    repaired = 0
    for r in rows:
        pid = r["id"]
        plat = r["platform"] or ""
        p_url = r["product_url"] or ""
        new_aff = ""
        if plat == "amazon" and p_url:
            from budgetby.affiliate.amazon_links import extract_asin, build_affiliate_url
            asin = extract_asin(p_url)
            if asin:
                new_aff = build_affiliate_url(asin)
            else:
                tag = getattr(config, "AMAZON_ASSOCIATE_TAG", "dealpulse21-21")
                sep = "&" if "?" in p_url else "?"
                new_aff = f"{p_url}{sep}tag={tag}"
        elif plat in ("flipkart", "myntra", "ajio") and p_url:
            from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
            canon = unwrap_merchant_url(p_url, plat) or p_url
            new_aff = build_earnkaro_url_sync(canon)
        elif plat == "nykaa" and p_url:
            from budgetby.affiliate.cuelinks_links import build_cuelinks_url_sync
            canon = unwrap_merchant_url(p_url, plat) or p_url
            new_aff = build_cuelinks_url_sync(canon)

        if new_aff and new_aff != (r["affiliate_url"] or ""):
            await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", new_aff, pid)
            repaired += 1

    if repaired:
        logger.info(f"🔧 [AFFILIATE FALLBACK REPAIR] Assigned deterministic affiliate links to {repaired} products.")
    return repaired


def _active_convertible_platforms() -> list[str]:
    """Exclude platforms whose conversion bot is currently in cooldown."""
    ek_cd = is_bot_in_cooldown("ekconverter9bot")
    nykaa_paused = is_nykaa_conversion_paused()
    plats = []
    if ek_cd <= 0:
        plats.extend(["flipkart", "myntra", "ajio"])
    if not nykaa_paused:
        plats.append("nykaa")
    return plats


async def fetch_next_shortlink_batch(backoff_ids: list[int], batch_size: int = 25) -> list[dict]:
    """
    Fetch next conversion batch across 3 priority tiers:
    1) Deals posted/created in last 14 days lacking branded shortlinks
    2) In-stock catalog products (including any recovered TEMP_OOS items)
    3) Remaining full catalog backlog so all historical items get shortlinks too
    """
    allowed_plats = _active_convertible_platforms()
    if not allowed_plats:
        return []

    cond_d = _SHORTLINK_CONDITION_SQL.format(p="p.")
    deals_rows = await database.fetch(f"""
        SELECT DISTINCT ON (d.product_id)
               d.product_id, p.platform, p.product_url, p.affiliate_url, p.title, d.posted_at
        FROM (
            SELECT product_id, posted_at
            FROM deals
            ORDER BY id DESC
            LIMIT 2500
        ) d
        JOIN products p ON d.product_id = p.id
        WHERE d.posted_at >= NOW() - INTERVAL '14 days'
          AND p.current_price > 0
          AND LOWER(p.platform) = ANY($2::text[])
          AND NOT (d.product_id = ANY($1::bigint[]))
          AND {cond_d}
        ORDER BY d.product_id, d.posted_at DESC
        LIMIT $3;
    """, backoff_ids, allowed_plats, batch_size)

    items = [
        dict(r) for r in deals_rows
        if r["product_id"] not in _failed_backoff and _needs_shortlink((r["platform"] or "").strip().lower(), r["affiliate_url"])
    ]
    if items:
        return items

    cond_p = _SHORTLINK_CONDITION_SQL.format(p="")
    instock_rows = await database.fetch(f"""
        SELECT id AS product_id, platform, product_url, affiliate_url, title
        FROM (
            SELECT id, platform, product_url, affiliate_url, title
            FROM products
            WHERE in_stock = TRUE
              AND status = 'ACTIVE'
              AND current_price > 0
            ORDER BY id DESC
            LIMIT 3000
        ) sub
        WHERE LOWER(platform) = ANY($2::text[])
          AND NOT (id = ANY($1::bigint[]))
          AND {cond_p}
        ORDER BY id DESC
        LIMIT $3;
    """, backoff_ids, allowed_plats, batch_size)

    items = [
        dict(r) for r in instock_rows
        if r["product_id"] not in _failed_backoff and _needs_shortlink((r["platform"] or "").strip().lower(), r["affiliate_url"])
    ]
    if items:
        return items

    # Tier 3: Rotating bounded catalog backlog (never runs unindexed full-table sorts on Nano Postgres)
    backlog_offset = ((int(time.time()) // 1800) * 1500) % 15000
    backlog_rows = await database.fetch(f"""
        SELECT id AS product_id, platform, product_url, affiliate_url, title
        FROM (
            SELECT id, platform, product_url, affiliate_url, title
            FROM products
            ORDER BY id DESC
            LIMIT 2500 OFFSET {backlog_offset}
        ) sub
        WHERE LOWER(platform) = ANY($2::text[])
          AND NOT (id = ANY($1::bigint[]))
          AND {cond_p}
        ORDER BY id DESC
        LIMIT $3;
    """, backoff_ids, allowed_plats, batch_size)

    return [
        dict(r) for r in backlog_rows
        if r["product_id"] not in _failed_backoff and _needs_shortlink((r["platform"] or "").strip().lower(), r["affiliate_url"])
    ]


async def run_affiliate_converter_worker():
    """
    Continuous background loop that ensures ALL products across deals, active stock,
    and historical catalog have valid affiliate links and branded shortlinks.
    """
    global _LAST_FALLBACK_REPAIR_TS
    logger.info("🚀 Starting 1-by-1 Full-Catalog Affiliate Converter Worker...")

    while True:
        try:
            now_ts = time.time()
            if now_ts - _LAST_FALLBACK_REPAIR_TS >= 900:
                await ensure_deterministic_affiliate_fallbacks(limit=250)
                _LAST_FALLBACK_REPAIR_TS = time.time()

            client = await get_cloud_telethon_client()
            if not client:
                CONVERTER_STATS["status"] = "waiting_telegram_connection"
                await asyncio.sleep(15)
                continue

            # Prune expired in-memory backoffs
            for k in [k for k, exp in _failed_backoff.items() if exp <= now_ts]:
                del _failed_backoff[k]

            if not _active_convertible_platforms():
                CONVERTER_STATS["status"] = "bots_cooling_down"
                await asyncio.sleep(45)
                continue

            CONVERTER_STATS["status"] = "scanning_catalog"
            backoff_ids = [int(k) for k in _failed_backoff.keys()]
            deals = await fetch_next_shortlink_batch(backoff_ids, batch_size=25)

            if not deals:
                CONVERTER_STATS["status"] = "all_products_converted"
                await asyncio.sleep(600)
                continue

            CONVERTER_STATS["status"] = f"converting_{len(deals)}_items"

            for d in deals:
                pid = d["product_id"]
                plat = (d["platform"] or "").strip().lower()
                prod_url = d["product_url"] or ""
                aff_url = d["affiliate_url"] or ""
                target_url = unwrap_merchant_url(prod_url or aff_url, plat) or prod_url or aff_url

                if not target_url:
                    _failed_backoff[pid] = time.time() + 21600
                    continue

                new_aff_url = await convert_via_cloud_telegram_bots(target_url, plat)

                is_valid = bool(
                    new_aff_url
                    and new_aff_url != target_url
                    and is_strict_branded_shortlink(new_aff_url, plat)
                )

                if is_valid:
                    await database.execute("""
                        UPDATE products
                        SET affiliate_url = $1, last_checked = NOW()
                        WHERE id = $2 AND LOWER(platform) = $3;
                    """, new_aff_url, pid, plat)

                    CONVERTER_STATS["total_converted"] += 1
                    CONVERTER_STATS["last_product_id"] = pid
                    CONVERTER_STATS["last_converted_url"] = new_aff_url
                    logger.info(f"🎯 [AFFILIATE LINK ASSIGNED] Prod {pid} [{plat.upper()}] ➔ {new_aff_url}")
                else:
                    # 6-hour backoff so failing/paused URLs never stall remaining backlog
                    _failed_backoff[pid] = time.time() + 21600
                    if new_aff_url:
                        logger.warning(f"⚠️ [AFFILIATE MISMATCH DISCARDED] Prod {pid} [{plat}] got unexpected link {new_aff_url} — left unchanged.")
                    else:
                        logger.debug(f"Conversion skipped/unchanged for Prod {pid} [{plat}]")

                await asyncio.sleep(3.2 if plat == "nykaa" else 1.6)

            await asyncio.sleep(12)

        except asyncio.CancelledError:
            logger.info("Affiliate converter worker cancelled.")
            break
        except Exception as e:
            err_msg = str(e)
            if "flood" in err_msg.lower():
                m = re.search(r'wait of (\d+) seconds', err_msg.lower())
                wait_sec = int(m.group(1)) if m else 60
                logger.warning(f"Telegram FloodWait hit in converter: backing off for {wait_sec + 5}s...")
                await asyncio.sleep(wait_sec + 5)
            else:
                logger.error(f"Error in affiliate converter worker: {e}")
                await asyncio.sleep(45)
