"""
Affiliate Deal Converter Worker.
Systematically converts all active verified deals and catalog products into real
EarnKaro (fktr.in, myntr.it, ajiio.in, ekaro.in) and Cuelinks (clnk.in) tracking links.

Strict Safeguards:
1. Strictly 1-by-1 sequential conversion (never batches multiple URLs to Telegram).
2. Strict platform domain validation (Flipkart -> fktr.in, Myntra -> myntr.it, Ajio -> ajiio.in, Nykaa -> clnk.in).
3. Dedicated asyncio lock eliminates any concurrency cross-contamination.
4. Database updates are parameterized strictly by product ID and platform.
"""
import asyncio
import logging
import re
import time
from budgetby import database
from budgetby.cloud_scraper import (
    get_cloud_telethon_client,
    convert_via_cloud_telegram_bots,
    unwrap_merchant_url,
    is_strict_branded_shortlink,
)

logger = logging.getLogger("budgetby.affiliate.converter_worker")

CONVERTER_STATS = {
    "total_converted": 0,
    "last_product_id": None,
    "last_converted_url": None,
    "status": "idle"
}

_failed_backoff: dict[int, float] = {}


def _needs_shortlink(plat: str, aff_url: str) -> bool:
    u = (aff_url or "").lower()
    if plat == "flipkart":
        return not ("fktr.in" in u or "ekaro.in" in u)
    if plat == "myntra":
        return not ("myntr.it" in u or "ekaro.in" in u)
    if plat == "ajio":
        return not ("ajiio.in" in u or "ekaro.in" in u)
    if plat == "nykaa":
        # Convert both raw URLs AND fallback linksredirect.com URLs into real clnk.in shortlinks!
        return "clnk.in" not in u
    return False


def get_converter_status() -> dict:
    return dict(CONVERTER_STATS)

async def run_affiliate_converter_worker():
    """
    Continuous background loop that ensures all deals AND catalog products
    have real, verified affiliate shortlinks from Telegram (@ekconverter9bot & @cuelinks_bot).
    """
    logger.info("🚀 Starting 1-by-1 Safe Affiliate Deal Converter Worker...")
    
    while True:
        try:
            client = await get_cloud_telethon_client()
            if not client:
                CONVERTER_STATS["status"] = "waiting_telegram_connection"
                await asyncio.sleep(15)
                continue

            now_ts = time.time()
            # Prune expired in-memory backoffs
            for k in [k for k, exp in _failed_backoff.items() if exp <= now_ts]:
                del _failed_backoff[k]

            CONVERTER_STATS["status"] = "scanning_deals"
            backoff_ids = [int(k) for k in _failed_backoff.keys()]

            # 1. Prioritize recent deals needing shortlinks, then backfill active catalog products (Nykaa/Flipkart/Myntra/Ajio)
            deals_rows = await database.fetch("""
                SELECT d.product_id, p.platform, p.product_url, p.affiliate_url, p.title, d.posted_at
                FROM deals d
                JOIN products p ON d.product_id = p.id
                WHERE d.posted_at >= NOW() - INTERVAL '7 days'
                  AND p.in_stock = TRUE 
                  AND p.status = 'ACTIVE'
                  AND p.current_price > 0
                  AND LOWER(p.platform) IN ('nykaa', 'flipkart', 'myntra', 'ajio')
                  AND NOT (d.product_id = ANY($1::bigint[]))
                  AND (
                      (LOWER(p.platform) = 'nykaa' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%clnk.in%') OR
                      (LOWER(p.platform) = 'flipkart' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%fktr.in%' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
                      (LOWER(p.platform) = 'myntra' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%myntr.it%' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
                      (LOWER(p.platform) = 'ajio' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%ajiio.in%' AND COALESCE(p.affiliate_url, '') NOT ILIKE '%ekaro.in%')
                  )
                ORDER BY d.posted_at DESC
                LIMIT 15;
            """, backoff_ids)

            deals = [
                dict(r) for r in deals_rows
                if r["product_id"] not in _failed_backoff and _needs_shortlink((r["platform"] or "").strip().lower(), r["affiliate_url"])
            ]

            if not deals:
                # Backfill active catalog backlog (Nykaa linksredirect + remaining non-shortlink catalog items)
                catalog_rows = await database.fetch("""
                    SELECT id AS product_id, platform, product_url, affiliate_url, title
                    FROM products
                    WHERE in_stock = TRUE
                      AND status = 'ACTIVE'
                      AND current_price > 0
                      AND LOWER(platform) IN ('nykaa', 'flipkart', 'myntra', 'ajio')
                      AND NOT (id = ANY($1::bigint[]))
                      AND (
                          (LOWER(platform) = 'nykaa' AND COALESCE(affiliate_url, '') NOT ILIKE '%clnk.in%') OR
                          (LOWER(platform) = 'flipkart' AND COALESCE(affiliate_url, '') NOT ILIKE '%fktr.in%' AND COALESCE(affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
                          (LOWER(platform) = 'myntra' AND COALESCE(affiliate_url, '') NOT ILIKE '%myntr.it%' AND COALESCE(affiliate_url, '') NOT ILIKE '%ekaro.in%') OR
                          (LOWER(platform) = 'ajio' AND COALESCE(affiliate_url, '') NOT ILIKE '%ajiio.in%' AND COALESCE(affiliate_url, '') NOT ILIKE '%ekaro.in%')
                      )
                    LIMIT 15;
                """, backoff_ids)
                deals = [
                    dict(r) for r in catalog_rows
                    if r["product_id"] not in _failed_backoff and _needs_shortlink((r["platform"] or "").strip().lower(), r["affiliate_url"])
                ]

            if not deals:
                CONVERTER_STATS["status"] = "all_deals_converted"
                await asyncio.sleep(600)
                continue

            CONVERTER_STATS["status"] = f"converting_{len(deals)}_items"

            # 3. Process each deal strictly 1-by-1 sequentially
            for d in deals:
                pid = d["product_id"]
                plat = (d["platform"] or "").strip().lower()
                prod_url = d["product_url"] or ""
                aff_url = d["affiliate_url"] or ""
                target_url = unwrap_merchant_url(prod_url or aff_url, plat) or prod_url or aff_url

                if not target_url:
                    continue

                new_aff_url = await convert_via_cloud_telegram_bots(target_url, plat)

                # Strict Verification: Guarantee that link genuinely belongs to this product's platform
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
                    # 1-hour in-memory backoff so failed items don't stall conversion loop
                    _failed_backoff[pid] = time.time() + 3600
                    if new_aff_url:
                        logger.warning(f"⚠️ [AFFILIATE MISMATCH DISCARDED] Prod {pid} [{plat}] got unexpected link {new_aff_url} — left unchanged.")
                    else:
                        logger.debug(f"Conversion skipped/unchanged for Prod {pid} [{plat}]")

                # Deliberate polite delay between conversions (extra headroom for @cuelinks_bot):
                await asyncio.sleep(3.5 if plat == "nykaa" else 1.8)

            # Rest between conversion batches to save DB egress and Telegram bandwidth
            await asyncio.sleep(180)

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
                await asyncio.sleep(60)
