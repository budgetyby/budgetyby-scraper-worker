"""
BudgetBy — Minimal-Egress Parallel Store Price Rechecker.
Designed to run as a 5-way store-sharded GitHub Actions matrix (amazon, flipkart, myntra, ajio, nykaa)
with zero Telethon dependency and near-zero Supabase egress:
1. Selects only the minimal columns needed (id, product_url, current_price, mrp, in_stock, all_time_low, min_30d, min_90d).
2. Batches all unchanged products into a single `UPDATE ... WHERE id = ANY($1::bigint[])` (0 returned rows).
3. Batches all WAF/rate-limited products into a single 6h backoff `UPDATE ... WHERE id = ANY($1::bigint[])`
   and aborts early if a store returns consecutive blocks.
4. Updates price/stock changes with `database.execute` (no `RETURNING *`) and promotes genuine price drops into `deals`.
"""
import argparse
import asyncio
import logging
import os
import time
from typing import Any

from budgetby import config, database
from budgetby.scrapers.ajio import AjioScraper
from budgetby.scrapers.amazon import AmazonScraper
from budgetby.scrapers.flipkart import FlipkartScraper
from budgetby.scrapers.myntra import MyntraScraper
from budgetby.scrapers.nykaa import NykaaScraper

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("budgetby.fast_rechecker")

SCRAPER_MAP = {
    "amazon": AmazonScraper,
    "flipkart": FlipkartScraper,
    "myntra": MyntraScraper,
    "ajio": AjioScraper,
    "nykaa": NykaaScraper,
}


async def run_store_recheck(
    platform: str,
    limit: int = 2500,
    concurrency: int = 4,
    chunk_size: int = 100,
) -> dict[str, int]:
    """Recheck up to `limit` due products for a single `platform` with batched minimal-egress SQL."""
    plat = (platform or "").strip().lower()
    scraper_cls = SCRAPER_MAP.get(plat)
    if not scraper_cls:
        raise ValueError(f"Unsupported platform: {platform}")

    os.environ.setdefault("DB_POOL_MIN", "1")
    os.environ.setdefault("DB_POOL_MAX", "1")
    stats = {"checked": 0, "unchanged": 0, "updated": 0, "drops": 0, "blocked": 0}

    for attempt, delay_s in enumerate((5, 10, 20, None), start=1):
        try:
            await database.init_pool()
            break
        except Exception as err:
            if delay_s is None:
                raise
            logger.warning(
                f"[{plat.upper()}] DB init_pool failed on attempt {attempt}/4 "
                f"({type(err).__name__}: {err}); retrying in {delay_s}s..."
            )
            await asyncio.sleep(delay_s)

    async def _db_retry(fn, query: str, *args):
        delays = (3, 8, 15, None)
        for attempt, delay_s in enumerate(delays, start=1):
            try:
                return await fn(query, *args)
            except Exception as err:
                if delay_s is None:
                    raise
                logger.warning(
                    f"[{plat.upper()}] DB error on attempt {attempt}/{len(delays)} "
                    f"({type(err).__name__}); resetting pool and retrying in {delay_s}s..."
                )
                try:
                    await database.close_pool()
                except Exception:
                    pass
                await asyncio.sleep(delay_s)
                try:
                    await database.init_pool()
                except Exception:
                    pass
        return []

    scraper = None
    try:
        rows = []
        seen_ids: set[int] = set()
        slice_size = min(max(int(limit) * 4, 1200), 3000)
        # Rotate catalog offset each 2h window across platforms without full-table sorts
        slot_offset = ((int(time.time()) // 7200) * 1500) % 9000

        # 1. Priority pass: recent live deals for this platform (uses deals_pkey + products_pkey)
        deal_rows = await _db_retry(
            database.fetch,
            """
            SELECT p.id, p.product_url, p.current_price, p.mrp, p.in_stock,
                   p.all_time_low, p.min_30d, p.min_90d
            FROM (
                SELECT product_id, id AS did
                FROM deals
                ORDER BY id DESC
                LIMIT 1200
            ) d
            JOIN products p ON p.id = d.product_id
            WHERE p.platform = $1
              AND p.status = 'ACTIVE'
              AND (p.next_check IS NULL OR p.next_check <= NOW())
            ORDER BY d.did DESC
            LIMIT $2;
            """,
            plat,
            int(limit),
        )
        for dr in deal_rows:
            pid = int(dr["id"])
            if pid not in seen_ids:
                seen_ids.add(pid)
                rows.append(dr)

        # 2. Catalog pass: bounded slice via idx_products_status_stock_platform
        if len(rows) < int(limit):
            for offset_try in (slot_offset, 0):
                if len(rows) >= int(limit):
                    break
                extra = await _db_retry(
                    database.fetch,
                    """
                    SELECT id, product_url, current_price, mrp, in_stock,
                           all_time_low, min_30d, min_90d
                    FROM (
                        SELECT id, product_url, current_price, mrp, in_stock,
                               all_time_low, min_30d, min_90d, next_check, last_checked
                        FROM products
                        WHERE status = 'ACTIVE'
                          AND in_stock = true
                          AND platform = $1
                        LIMIT $3 OFFSET $4
                    ) sub
                    WHERE next_check IS NULL OR next_check <= NOW()
                    ORDER BY last_checked ASC NULLS FIRST, id DESC
                    LIMIT $2;
                    """,
                    plat,
                    int(limit) - len(rows),
                    slice_size,
                    offset_try,
                )
                for er in extra:
                    pid = int(er["id"])
                    if pid not in seen_ids:
                        seen_ids.add(pid)
                        rows.append(er)
                if offset_try == 0:
                    break
        if not rows:
            logger.info(f"[{plat.upper()}] No products currently due for check.")
            return stats

        logger.info(f"⚡ [{plat.upper()}] Rechecking {len(rows)} due products (concurrency={concurrency})...")
        scraper = scraper_cls()
        sem = asyncio.Semaphore(max(1, int(concurrency)))
        consecutive_blocks = 0
        abort_early = False

        for start in range(0, len(rows), chunk_size):
            if abort_early:
                break
            batch = rows[start : start + chunk_size]
            unchanged_ids: list[int] = []
            blocked_ids: list[int] = []
            oos_ids: list[int] = []
            changed_updates: list[dict[str, Any]] = []

            async def _check_one(row):
                nonlocal consecutive_blocks, abort_early
                if abort_early:
                    return
                pid = int(row["id"])
                url = str(row["product_url"] or "").strip()
                if not url:
                    return
                async with sem:
                    if abort_early:
                        return
                    try:
                        data = await asyncio.wait_for(scraper._do_scrape_product(url), timeout=12)
                    except Exception:
                        data = None

                if not data or data.get("error_code") in (403, 429, 503):
                    blocked_ids.append(pid)
                    stats["blocked"] += 1
                    consecutive_blocks += 1
                    if consecutive_blocks >= 15:
                        logger.warning(f"🛑 [{plat.upper()}] Hit {consecutive_blocks} consecutive WAF/rate blocks; stopping early cleanly.")
                        abort_early = True
                    return

                consecutive_blocks = 0
                stats["checked"] += 1

                new_p = float(data.get("current_price") or 0.0)
                new_m = float(data.get("mrp") or new_p)
                new_stock = bool(data.get("in_stock", True))

                if not new_stock or new_p <= 0:
                    # Guard: never mark a product out-of-stock if the scraper returned an empty/unparsed shell
                    if not (data.get("title") or "").strip() and new_p <= 0:
                        blocked_ids.append(pid)
                        stats["blocked"] += 1
                        return
                    if bool(row["in_stock"]):
                        oos_ids.append(pid)
                        stats["updated"] += 1
                    else:
                        unchanged_ids.append(pid)
                        stats["unchanged"] += 1
                    return

                if new_m < new_p or new_m > 15.0 * new_p or new_m > 500000:
                    new_m = new_p

                old_p = float(row["current_price"] or 0.0)
                old_m = float(row["mrp"] or 0.0)
                old_stock = bool(row["in_stock"])

                if abs(new_p - old_p) < 1.0 and abs(new_m - old_m) < 1.0 and old_stock:
                    unchanged_ids.append(pid)
                    stats["unchanged"] += 1
                    return

                changed_updates.append(
                    {
                        "id": pid,
                        "old_p": old_p,
                        "new_p": new_p,
                        "new_m": new_m,
                        "atl": float(row["all_time_low"] or new_p),
                        "min_30d": float(row["min_30d"] or new_p),
                        "min_90d": float(row["min_90d"] or new_p),
                    }
                )

            await asyncio.gather(*(_check_one(r) for r in batch), return_exceptions=True)

            # 1. Single bulk UPDATE for all unchanged products (zero egress)
            if unchanged_ids:
                await _db_retry(
                    database.execute,
                    """
                    UPDATE products
                    SET in_stock = TRUE,
                        status = 'ACTIVE',
                        last_checked = NOW(),
                        next_check = NOW() + INTERVAL '12 hours'
                    WHERE id = ANY($1::bigint[]);
                    """,
                    unchanged_ids,
                )

            # 2. Single bulk UPDATE for WAF/blocked products (6h backoff)
            if blocked_ids:
                await _db_retry(
                    database.execute,
                    """
                    UPDATE products
                    SET next_check = NOW() + INTERVAL '6 hours'
                    WHERE id = ANY($1::bigint[]);
                    """,
                    blocked_ids,
                )

            # 3. Single bulk UPDATE for newly out-of-stock products (48h backoff)
            if oos_ids:
                await _db_retry(
                    database.execute,
                    """
                    UPDATE products
                    SET in_stock = FALSE,
                        status = 'TEMP_OOS',
                        last_checked = NOW(),
                        next_check = NOW() + INTERVAL '48 hours'
                    WHERE id = ANY($1::bigint[]);
                    """,
                    oos_ids,
                )

            # 4. Individual updates only for products whose price/MRP actually changed
            min_sav = float(getattr(config, "MIN_DEAL_SAVINGS_INR", 30.0))
            min_disc = float(getattr(config, "MIN_DEAL_DISCOUNT_PCT", 10.0)) / 100.0
            for item in changed_updates:
                pid = item["id"]
                new_p = item["new_p"]
                new_m = item["new_m"]
                old_p = item["old_p"]
                atl = min(item["atl"], new_p) if item["atl"] > 0 else new_p
                m30 = min(item["min_30d"], new_p) if item["min_30d"] > 0 else new_p
                m90 = min(item["min_90d"], new_p) if item["min_90d"] > 0 else new_p
                dropped = old_p > 0 and new_p < old_p and (old_p - new_p) >= 10.0

                await _db_retry(
                    database.execute,
                    """
                    UPDATE products
                    SET previous_price = CASE WHEN current_price <> $2 THEN current_price ELSE previous_price END,
                        current_price = $2,
                        mrp = $3,
                        in_stock = TRUE,
                        status = 'ACTIVE',
                        all_time_low = $4,
                        min_30d = $5,
                        min_90d = $6,
                        last_price_change = CASE WHEN current_price <> $2 THEN NOW() ELSE last_price_change END,
                        last_checked = NOW(),
                        next_check = NOW() + INTERVAL '6 hours'
                    WHERE id = $1;
                    """,
                    pid,
                    new_p,
                    new_m,
                    atl,
                    m30,
                    m90,
                )
                stats["updated"] += 1

                if dropped and new_m > new_p and (new_m - new_p) >= min_sav and ((new_m - new_p) / new_m) >= min_disc:
                    savings = new_m - new_p
                    savings_pct = (savings / new_m) * 100.0
                    badge = "ATL" if new_p <= atl * 1.01 else "PRICE DROP"
                    await _db_retry(
                        database.execute,
                        """
                        INSERT INTO deals (
                            product_id, deal_type, posted_price, posted_mrp,
                            savings_amount, savings_pct, deal_score, badge,
                            source_channel, posted_at
                        ) VALUES (
                            $1, 'price_drop', $2, $3, $4, $5, $6, $7, 'fast_rechecker', NOW()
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
                            posted_at = NOW();
                        """,
                        pid,
                        new_p,
                        new_m,
                        savings,
                        savings_pct,
                        round(savings_pct, 1),
                        badge,
                    )
                    stats["drops"] += 1

        logger.info(f"✅ [{plat.upper()}] Recheck finished: {stats}")
        return stats
    finally:
        if scraper is not None:
            for close_name in ("close", "aclose"):
                close_fn = getattr(scraper, close_name, None)
                if callable(close_fn):
                    try:
                        res = close_fn()
                        if asyncio.iscoroutine(res):
                            await res
                    except Exception:
                        pass
                    break
        try:
            await database.close_pool()
        except Exception:
            pass


def main():
    parser = argparse.ArgumentParser(description="BudgetBy Minimal-Egress Store Price Rechecker")
    parser.add_argument("--platform", required=True, choices=list(SCRAPER_MAP.keys()))
    parser.add_argument("--limit", type=int, default=2500)
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    t0 = time.monotonic()
    asyncio.run(run_store_recheck(args.platform, limit=args.limit, concurrency=args.concurrency))
    logger.info(f"⏱️ [{args.platform.upper()}] Completed in {time.monotonic() - t0:.1f}s")


if __name__ == "__main__":
    main()
