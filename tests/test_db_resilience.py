"""
Tests for Nano PostgreSQL resilience, pool auto-recovery, bounded Step C & cleanup SQL,
and dashboard stale-cache fallback during transient DB blips.
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import asyncpg
from fastapi.testclient import TestClient

from budgetby import broadcaster, database, fast_rechecker
from budgetby.dashboard.app import app, ram_cache
from budgetby.scheduler import cleanup


class TestDbResilience(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(app)
        ram_cache.clear()
        broadcaster._step_c_pool.clear()
        broadcaster._step_b_empty_until.clear()

    def tearDown(self):
        ram_cache.clear()

    def test_database_run_with_reconnect_recovers_from_connection_drop(self):
        """Transient asyncpg connection drop resets pool and succeeds on retry."""
        async def _scenario():
            orig_pool = database._pool
            orig_init = database._pool_initialized
            old_pool = MagicMock()
            old_pool._closed = False
            old_pool.fetch = AsyncMock(
                side_effect=asyncpg.ConnectionDoesNotExistError("connection lost")
            )
            old_pool.close = AsyncMock()

            new_pool = MagicMock()
            new_pool._closed = False
            new_pool.fetch = AsyncMock(return_value=[{"id": 42}])

            database._pool = old_pool
            database._pool_initialized = True

            async def _fake_init():
                database._pool = new_pool
                return new_pool

            try:
                with patch("budgetby.database.init_pool", side_effect=_fake_init), \
                     patch("asyncio.sleep", new_callable=AsyncMock):
                    rows = await database.fetch("SELECT 42 as id")
                self.assertEqual(rows, [{"id": 42}])
                old_pool.close.assert_awaited()
                new_pool.fetch.assert_awaited_once()
            finally:
                database._pool = orig_pool
                database._pool_initialized = orig_init

        asyncio.run(_scenario())

    def test_database_does_not_retry_non_transient_sql_errors(self):
        """Deterministic SQL syntax errors fail fast without pool reset or retries."""
        async def _scenario():
            orig_pool = database._pool
            orig_init = database._pool_initialized
            bad_pool = MagicMock()
            bad_pool._closed = False
            bad_pool.fetch = AsyncMock(
                side_effect=asyncpg.PostgresSyntaxError("syntax error near x")
            )
            database._pool = bad_pool
            try:
                with patch("budgetby.database.init_pool", new_callable=AsyncMock) as mock_init, \
                     self.assertRaises(asyncpg.PostgresSyntaxError):
                    await database.fetch("SELEC x")
                bad_pool.fetch.assert_awaited_once()
                mock_init.assert_not_awaited()
            finally:
                database._pool = orig_pool
                database._pool_initialized = orig_init

        asyncio.run(_scenario())

    def test_database_pool_kwargs_enforce_nano_protections(self):
        """init_pool enforces bounded command_timeout, idle recycle, and statement_cache_size=0."""
        async def _scenario():
            orig_pool = database._pool
            orig_init = database._pool_initialized
            database._pool = None
            created_pool = MagicMock()
            created_pool._closed = False
            try:
                with patch("asyncpg.create_pool", new_callable=AsyncMock, return_value=created_pool) as mock_create:
                    await database.init_pool()
                mock_create.assert_awaited_once()
                kwargs = mock_create.call_args.kwargs
                self.assertLessEqual(kwargs["command_timeout"], 30)
                self.assertEqual(kwargs["max_inactive_connection_lifetime"], 180.0)
                self.assertEqual(kwargs["statement_cache_size"], 0)
            finally:
                database._pool = orig_pool
                database._pool_initialized = orig_init

        asyncio.run(_scenario())

    def test_dashboard_serves_stale_cache_on_db_outage(self):
        """Expired-fresh/active-stale RAM cache prevents HTTP 500 or dummy fallback during DB blip."""
        import time

        async def _seed_stale():
            await ram_cache.set(
                "public_stats",
                {
                    "total_products": 166254,
                    "total_deals": 44207,
                    "active_deals": 44207,
                    "lifetime_deals": 44207,
                    "deals_today": 110,
                    "drops_today": 31000,
                    "by_platform": {"amazon": {"count": 40000, "max_discount": 80}},
                    "latest_timestamp": None,
                    "platforms": ["Amazon", "Flipkart", "Myntra", "Ajio", "Nykaa"],
                    "status": "live",
                },
                ttl=-1,
                stale_ttl=3600,
            )
            await ram_cache.set(
                "deal_detail:987654",
                {
                    "product": {"product_id": 987654, "title": "Cached Watch", "platform": "amazon"},
                    "price_history": [],
                    "history_count": 0,
                    "has_dense_history": False,
                    "is_brand_new": False,
                },
                ttl=-1,
                stale_ttl=3600,
            )

        asyncio.run(_seed_stale())

        # Warm real deals & drops cache keys via actual endpoints, then expire fresh_until only
        warm_deal_rows = [{
            "deal_id": 10, "product_id": 101, "title": "Cached Sony Headphones",
            "platform": "amazon", "category": "electronics", "product_url": "https://www.amazon.in/dp/B001",
            "affiliate_url": "https://www.amazon.in/dp/B001?tag=dealpulse21-21", "image_url": "https://img.example.com/1.jpg",
            "rating": 4.5, "review_count": 120, "current_price": 799.0, "mrp": 1999.0,
            "previous_price": 1499.0, "min_30d": 799.0, "all_time_low": 799.0,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "is_verified": True, "badge": "LOOT", "deal_score": 92.0,
            "deal_time": None, "relevance_score": 0,
        }]
        warm_drop_rows = [{
            "product_id": 202, "deal_id": 20, "title": "Cached Nike Shoes", "platform": "ajio",
            "category": "footwear", "current_price": 1499.0, "previous_price": 2499.0,
            "mrp": 3999.0, "drop_pct": 40.0, "drop_amount": 1000.0,
            "is_verified_deal": True, "badge": "HOT_DEAL",
            "image_url": "https://img.example.com/2.jpg", "product_url": "https://www.ajio.com/p/202",
            "affiliate_url": "https://ajiio.in/abc", "rating": 4.4, "review_count": 80,
            "last_price_change": None, "total_count": 1,
        }]
        with patch("budgetby.database.fetch", new_callable=AsyncMock, return_value=warm_deal_rows), \
             patch("budgetby.database.fetchval", new_callable=AsyncMock, return_value=1):
            self.assertEqual(self.client.get("/api/public/deals").status_code, 200)
        with patch("budgetby.database.fetch", new_callable=AsyncMock, return_value=warm_drop_rows), \
             patch("budgetby.database.fetchval", new_callable=AsyncMock, return_value=1):
            self.assertEqual(self.client.get("/api/public/price-drops").status_code, 200)

        now_m = time.monotonic()
        for k, (v, _, s_exp) in list(ram_cache._cache.items()):
            ram_cache._cache[k] = (v, now_m - 1.0, max(s_exp, now_m + 3600.0))

        with patch("budgetby.database.fetchrow", new_callable=AsyncMock, side_effect=ConnectionError("db restarting")), \
             patch("budgetby.database.fetch", new_callable=AsyncMock, side_effect=ConnectionError("db restarting")), \
             patch("budgetby.database.fetchval", new_callable=AsyncMock, side_effect=ConnectionError("db restarting")):
            r_stats = self.client.get("/api/public/stats")
            self.assertEqual(r_stats.status_code, 200)
            self.assertEqual(r_stats.json()["status"], "stale")
            self.assertEqual(r_stats.json()["total_products"], 166254)

            r_deals = self.client.get("/api/public/deals")
            self.assertEqual(r_deals.status_code, 200)
            self.assertEqual(r_deals.json()["deals"][0]["title"], "Cached Sony Headphones")

            r_drops = self.client.get("/api/public/price-drops")
            self.assertEqual(r_drops.status_code, 200)
            self.assertEqual(r_drops.json()["drops"][0]["title"], "Cached Nike Shoes")

            r_detail = self.client.get("/api/public/deal/987654")
            self.assertEqual(r_detail.status_code, 200)
            self.assertEqual(r_detail.json()["product"]["title"], "Cached Watch")

    def test_fast_rechecker_recovers_after_transient_pool_error(self):
        """fast_rechecker retries and resets DB pool cleanly on startup/query drops."""
        async def _scenario():
            fetch_calls = {"count": 0}

            async def _fake_fetch(query, *args):
                fetch_calls["count"] += 1
                if fetch_calls["count"] == 1:
                    raise asyncpg.ConnectionDoesNotExistError("supavisor dropped idle conn")
                return []

            with patch("budgetby.database.init_pool", new_callable=AsyncMock) as mock_init, \
                 patch("budgetby.database.close_pool", new_callable=AsyncMock) as mock_close, \
                 patch("budgetby.database.fetch", side_effect=_fake_fetch), \
                 patch("asyncio.sleep", new_callable=AsyncMock):
                stats = await fast_rechecker.run_store_recheck("nykaa", limit=2, concurrency=1)

            self.assertEqual(stats, {"checked": 0, "unchanged": 0, "updated": 0, "drops": 0, "blocked": 0})
            self.assertGreaterEqual(mock_init.await_count, 2)
            self.assertGreaterEqual(mock_close.await_count, 2)

        asyncio.run(_scenario())

    def test_broadcaster_step_c_uses_bounded_candidate_slice(self):
        """Step C uses a bounded LIMIT 1500 CTE slice instead of scanning the full store table."""
        async def _scenario():
            fake_cand = {
                "product_id": 555,
                "posted_price": 499.0,
                "posted_mrp": 999.0,
                "deal_score": 50.0,
                "badge": "HOT_DEAL",
                "title": "Sample Verified Jacket",
                "platform": "amazon",
                "product_url": "https://www.amazon.in/dp/B000TEST12",
                "affiliate_url": "https://www.amazon.in/dp/B000TEST12?tag=dealpulse21-21",
                "image_url": "https://img.example.com/p.jpg",
                "current_price": 499.0,
                "mrp": 999.0,
                "category": "fashion",
                "rating": 4.3,
                "all_time_low": 499.0,
                "min_30d": 499.0,
            }
            with patch("budgetby.database.fetchrow", new_callable=AsyncMock, return_value=None), \
                 patch("budgetby.database.fetch", new_callable=AsyncMock, return_value=[fake_cand]) as mock_fetch, \
                 patch("budgetby.broadcaster.is_on_cooldown", new_callable=AsyncMock, return_value=False), \
                 patch("budgetby.broadcaster._verify_step_c_candidate", new_callable=AsyncMock, return_value=True):
                cand = await broadcaster._fetch_deal_candidate_for_store("amazon", set(), skip_hunter=True)

            self.assertIsNotNone(cand)
            sql_text = mock_fetch.call_args.args[0]
            self.assertIn("WITH candidate_slice AS", sql_text)
            self.assertIn("LIMIT 1500 OFFSET", sql_text)

        asyncio.run(_scenario())

    def test_cleanup_uses_chunked_limits_and_survives_step_failure(self):
        """daily_cleanup isolates steps, chunks product/deal writes, and avoids VACUUM locks."""
        async def _scenario():
            executed_sql = []

            async def _fake_execute(query, *args):
                executed_sql.append(query)
                if len(executed_sql) == 1:
                    raise RuntimeError("transient statement cancel")
                return "UPDATE 0"

            with patch("budgetby.database.execute", side_effect=_fake_execute), \
                 patch("budgetby.database.compress_old_daily_prices", new_callable=AsyncMock), \
                 patch("budgetby.database.cleanup_old_daily_prices", new_callable=AsyncMock), \
                 patch("budgetby.database.sync_daily_price_baselines", new_callable=AsyncMock), \
                 patch("budgetby.database.finalize_expired_tracking", new_callable=AsyncMock), \
                 patch("budgetby.engine.cooldown.cleanup_expired_cooldowns", new_callable=AsyncMock), \
                 patch("budgetby.local_db.cleanup_old_mrp_history", new_callable=AsyncMock):
                await cleanup.daily_cleanup()

            self.assertGreaterEqual(len(executed_sql), 10)
            for sql in executed_sql:
                self.assertNotIn("VACUUM", sql.upper())
                if any(tbl in sql.upper() for tbl in ("PRODUCTS", "DEALS", "DAILY_PRICES", "INGESTED_CHANNEL_DEALS")):
                    if not sql.strip().upper().startswith("ANALYZE"):
                        self.assertIn("LIMIT ", sql.upper(), f"Unbounded cleanup query: {sql}")

        asyncio.run(_scenario())

    def test_broadcaster_logs_real_deal_id_to_deal_tracking(self):
        """broadcast_single_deal resolves RETURNING id so Step A/C deals log valid deal_tracking rows."""
        async def _scenario():
            fake_resp = MagicMock()
            fake_resp.status_code = 200
            fake_resp.json.return_value = {"ok": True, "result": {"message_id": 888999}}

            fake_session = MagicMock()
            fake_session.__aenter__ = AsyncMock(return_value=fake_session)
            fake_session.__aexit__ = AsyncMock(return_value=False)
            fake_session.post = AsyncMock(return_value=fake_resp)

            deal_row = {
                "deal_id": 0,
                "product_id": 777888,
                "posted_price": 499.0,
                "posted_mrp": 1299.0,
                "deal_score": 82.0,
                "badge": "HOT_DEAL",
                "title": "Tracked Test Sneaker",
                "platform": "amazon",
                "product_url": "https://www.amazon.in/dp/B000TRACK1",
                "affiliate_url": "https://www.amazon.in/dp/B000TRACK1?tag=dealpulse21-21",
                "image_url": "",
                "current_price": 499.0,
                "mrp": 1299.0,
                "category": "footwear",
                "rating": 4.4,
            }
            try:
                with patch("budgetby.broadcaster.config.TELEGRAM_BOT_TOKEN", "dummy-token"), \
                     patch("budgetby.broadcaster.config.TELEGRAM_CHANNEL_ID", "@deal_pulse_alerts"), \
                     patch("budgetby.broadcaster.AsyncSession", return_value=fake_session), \
                     patch("budgetby.broadcaster.is_on_cooldown", new_callable=AsyncMock, return_value=False), \
                     patch("budgetby.broadcaster.set_cooldown", new_callable=AsyncMock), \
                     patch("budgetby.broadcaster.get_or_create_affiliate_link", new_callable=AsyncMock, return_value="https://www.amazon.in/dp/B000TRACK1?tag=dealpulse21-21"), \
                     patch("budgetby.database.fetchval", new_callable=AsyncMock, return_value=9876) as mock_fetchval, \
                     patch("budgetby.database.execute", new_callable=AsyncMock), \
                     patch("budgetby.database.insert_deal_tracking", new_callable=AsyncMock) as mock_track:
                    ok = await broadcaster.broadcast_single_deal(deal_row)

                self.assertTrue(ok)
                self.assertIn("RETURNING id", mock_fetchval.call_args.args[0])
                mock_track.assert_awaited_once()
                self.assertEqual(mock_track.call_args.kwargs["deal_id"], 9876)
                self.assertEqual(mock_track.call_args.kwargs["product_id"], 777888)
                self.assertEqual(mock_track.call_args.kwargs["message_id"], 888999)
                self.assertEqual(mock_track.call_args.kwargs["channel_id"], "@deal_pulse_alerts")
            finally:
                broadcaster._last_posted_product_ids.discard(777888)

        asyncio.run(_scenario())

    def test_cooldown_enforces_72h_dedup_window(self):
        """Cooldown config and SQL deduplication enforce 72-hour non-repetition across IDs/SKUs/prefixes."""
        from budgetby import config
        from budgetby.engine import cooldown

        self.assertGreaterEqual(config.PRICE_DROP_COOLDOWN_HOURS, 72)

        async def _scenario():
            cooldown._cooldown_cache.clear()
            with patch("budgetby.database.fetchval", new_callable=AsyncMock, return_value=True) as mock_fv:
                res = await cooldown.is_on_cooldown(123456)
            self.assertTrue(res)
            sql = mock_fv.call_args.args[0]
            self.assertEqual(sql.count("INTERVAL '72 hours'"), 3)
            self.assertNotIn("INTERVAL '24 hours'", sql)

        asyncio.run(_scenario())

    def test_verify_step_c_retries_503_and_rejects_stale_waf_fallback(self):
        """Step C retries transient 503 to fetch true live price/MRP, and rejects >72h stale WAF fallbacks."""
        import datetime as _dt

        async def _scenario():
            # Case 1: first scrape returns 503, retry succeeds with real lower live MRP
            mock_scraper = MagicMock()
            mock_scraper._do_scrape_product = AsyncMock(side_effect=[
                {"error_code": 503},
                {"title": "Edifice Watch", "current_price": 12595.0, "mrp": 13995.0, "in_stock": True},
            ])
            cand1 = {
                "product_id": 21931,
                "product_url": "https://www.amazon.in/dp/B00TEST123",
                "affiliate_url": "https://www.amazon.in/dp/B00TEST123?tag=dealpulse21-21",
                "current_price": 12596.0,
                "mrp": 21640.0,
                "last_checked": _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=5),
            }
            with patch("budgetby.scrapers.amazon.AmazonScraper", return_value=mock_scraper), \
                 patch("budgetby.database.execute", new_callable=AsyncMock), \
                 patch("asyncio.sleep", new_callable=AsyncMock):
                ok1 = await broadcaster._verify_step_c_candidate(cand1, "amazon")

            self.assertTrue(ok1)
            self.assertTrue(cand1["_live_verified"])
            self.assertEqual(cand1["posted_price"], 12595.0)
            self.assertEqual(cand1["posted_mrp"], 13995.0)

            # Case 2: persistent WAF block with stale (>72h) last_checked must be rejected cleanly
            mock_waf = MagicMock()
            mock_waf._do_scrape_product = AsyncMock(return_value={"error_code": 503})
            cand2 = {
                "product_id": 99999,
                "product_url": "https://www.amazon.in/dp/B00TEST999",
                "affiliate_url": "https://www.amazon.in/dp/B00TEST999?tag=dealpulse21-21",
                "current_price": 999.0,
                "mrp": 2999.0,
                "last_checked": _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(hours=80),
            }
            with patch("budgetby.scrapers.amazon.AmazonScraper", return_value=mock_waf), \
                 patch("asyncio.sleep", new_callable=AsyncMock):
                ok2 = await broadcaster._verify_step_c_candidate(cand2, "amazon")

            self.assertFalse(ok2)

        asyncio.run(_scenario())

    def test_channel_affiliate_and_step_c_fresh_72h_priority(self):
        """Nykaa allows EarnKaro tracking links (not Cuelinks), while FK/Myntra/Ajio stay strict shortlinks, and Step C queries 72h-fresh candidates first."""
        ek_nykaa = "https://www.nykaa.com/p/123?affid=affgrowth&affExtParam1=ENKR99&affExtParam2=5549565"
        self.assertTrue(broadcaster._has_channel_affiliate("https://ekaro.in/enkr123", "nykaa"))
        self.assertTrue(broadcaster._has_channel_affiliate(ek_nykaa, "nykaa"))
        self.assertFalse(broadcaster._has_channel_affiliate("https://clnk.in/abc", "nykaa"))
        self.assertFalse(broadcaster._has_channel_affiliate("https://www.nykaa.com/p/123", "nykaa"))

        # Flipkart/Myntra/Ajio must remain strict shortlinks for Telegram channel posts
        self.assertFalse(broadcaster._has_channel_affiliate(
            "https://www.flipkart.com/p/1?affid=affgrowth&affExtParam2=5549565", "flipkart"
        ))
        self.assertTrue(broadcaster._has_channel_affiliate("https://fktr.in/abc123", "flipkart"))
        self.assertTrue(broadcaster._has_channel_affiliate("https://myntr.it/abc123", "myntra"))
        self.assertTrue(broadcaster._has_channel_affiliate("https://ajiio.in/abc123", "ajio"))
        self.assertTrue(broadcaster._has_channel_affiliate(
            "https://www.amazon.in/dp/B000TEST12?tag=dealpulse21-21", "amazon"
        ))

        # Step C candidate query must try 72h-fresh rows first before scanning broader pool
        async def _scenario():
            seen_sqls = []

            async def _fake_fetch(sql, *args):
                seen_sqls.append(sql)
                return []

            with patch("budgetby.database.fetchrow", new_callable=AsyncMock, return_value=None), \
                 patch("budgetby.database.fetch", side_effect=_fake_fetch):
                res = await broadcaster._fetch_deal_candidate_for_store("flipkart", set(), skip_hunter=True)

            self.assertIsNone(res)
            self.assertGreaterEqual(len(seen_sqls), 2)
            self.assertIn("p.last_checked >= NOW() - INTERVAL '72 hours'", seen_sqls[0])
            self.assertNotIn("p.last_checked >= NOW() - INTERVAL '72 hours'", seen_sqls[-1])

        asyncio.run(_scenario())

    def test_nykaa_discover_raw_decode_trailing_js(self):
        """nykaa_discover extracts real price and MRP from window.__PRELOADED_STATE__ even with trailing JS statements."""
        import json
        from budgetby.discovery import nykaa_discover

        payload = {
            "categoryListing": {
                "listingData": {
                    "products": [
                        {
                            "productId": "987654",
                            "slug": "bella-vita-perfume/p/987654",
                            "title": "Bella Vita Luxury Perfume",
                            "price": 299,
                            "mrp": 649,
                            "rating": 4.4,
                            "ratingCount": 120,
                            "imageUrl": "https://images-static.nykaa.com/media/catalog/product/tr:w-200/a.jpg",
                        }
                    ]
                }
            }
        }
        state_json = json.dumps(payload)
        fake_html = f"<script>window.__PRELOADED_STATE__ = {state_json};window.__OTHER_VAR__={{}};</script>"

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = fake_html

        mock_session = MagicMock()
        mock_session.get = AsyncMock(return_value=mock_resp)
        mock_cm = MagicMock()
        mock_cm.__aenter__ = AsyncMock(return_value=mock_session)
        mock_cm.__aexit__ = AsyncMock(return_value=False)

        async def _scenario():
            with patch("budgetby.discovery.nykaa_discover.AsyncSession", return_value=mock_cm), \
                 patch("asyncio.sleep", new_callable=AsyncMock):
                return await nykaa_discover.discover_category("fragrance/c/8446", pages=1, sort="discount")

        items = asyncio.run(_scenario())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["current_price"], 299.0)
        self.assertEqual(items[0]["mrp"], 649.0)
        self.assertEqual(items[0]["platform_id"], "987654")
        self.assertIn("affid=affgrowth", items[0]["affiliate_url"])


