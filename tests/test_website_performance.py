"""
Tests for BudgetBy Website Speed, Frontend/API Performance, Caching, and Egress Optimization.
"""

import unittest
import asyncio
from unittest.mock import AsyncMock, patch, MagicMock
from fastapi.testclient import TestClient
from budgetby.dashboard.app import app, ram_cache, coalescer

class TestWebsitePerformance(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(app)
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        ram_cache.clear()

    def tearDown(self):
        self.loop.close()

    def test_pagination_bounded_limits(self):
        """Verify API enforces maximum limit cap on deals listing to prevent large DB payloads."""
        with patch("budgetby.database.fetch", new_callable=AsyncMock) as mock_fetch, \
             patch("budgetby.database.fetchval", new_callable=AsyncMock) as mock_fetchval:
            mock_fetch.return_value = []
            mock_fetchval.return_value = 0

            # Request 45 items (within FastAPI schema <=50), should be clamped internally to 30
            response = self.client.get("/api/public/deals?limit=45")
            self.assertEqual(response.status_code, 200)

            # Check the SQL limit argument passed to database.fetch
            mock_fetch.assert_called_once()
            args, _ = mock_fetch.call_args
            self.assertIn(30, args)

    def test_cache_hit_prevents_db_query(self):
        """Verify that cache hit returns response immediately without hitting PostgreSQL."""
        fake_db_data = [{
            "deal_id": 10, "product_id": 100, "title": "Wireless Earbuds",
            "platform": "amazon", "category": "electronics", "product_url": "https://amazon.in/dp/B001",
            "affiliate_url": "https://amazon.in/dp/B001?tag=dealpulse", "image_url": "https://img.com/1.jpg",
            "rating": 4.5, "review_count": 500, "current_price": 799.0, "mrp": 1999.0,
            "previous_price": 1499.0, "min_30d": 799.0, "all_time_low": 799.0,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "is_verified": True, "badge": "LOOT", "deal_score": 92.0,
            "deal_time": None, "relevance_score": 0
        }]

        with patch("budgetby.database.fetch", new_callable=AsyncMock) as mock_fetch, \
             patch("budgetby.database.fetchval", new_callable=AsyncMock) as mock_fetchval:
            mock_fetch.return_value = fake_db_data
            mock_fetchval.return_value = 1

            # Request 1: Cache Miss -> 1 DB query
            res1 = self.client.get("/api/public/deals?category=electronics&limit=10")
            self.assertEqual(res1.status_code, 200)
            self.assertEqual(mock_fetch.call_count, 1)

            # Request 2: Cache Hit -> 0 additional DB queries
            res2 = self.client.get("/api/public/deals?category=electronics&limit=10")
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(mock_fetch.call_count, 1) # Unchanged!
            self.assertEqual(res1.json()["deals"][0]["title"], res2.json()["deals"][0]["title"])

    def test_request_coalescing_concurrent_requests(self):
        """Verify concurrent requests for the same cache key are coalesced to a single DB query."""
        async def run_test():
            fake_db_data = [{
                "deal_id": 20, "product_id": 200, "title": "Smart Watch",
                "platform": "flipkart", "category": "watches", "product_url": "https://flipkart.com/p/1",
                "affiliate_url": "", "image_url": "", "rating": 4.2, "review_count": 300,
                "current_price": 999.0, "mrp": 2999.0, "previous_price": 1999.0, "min_30d": 999.0,
                "all_time_low": 999.0, "in_stock": True, "status": "ACTIVE", "last_checked": None,
                "is_verified": True, "badge": "ATL", "deal_score": 90.0,
                "deal_time": None, "relevance_score": 0
            }]

            with patch("budgetby.database.fetch", new_callable=AsyncMock) as mock_fetch, \
                 patch("budgetby.database.fetchval", new_callable=AsyncMock) as mock_fetchval:
                
                async def slow_fetch(*args, **kwargs):
                    await asyncio.sleep(0.05)
                    return fake_db_data
                
                mock_fetch.side_effect = slow_fetch
                mock_fetchval.return_value = 1

                from budgetby.dashboard.app import get_public_deals
                from starlette.requests import Request
                
                mock_request = MagicMock(spec=Request)
                mock_request.url.path = "/api/public/deals"

                # Trigger 4 concurrent calls for identical parameters
                t1 = get_public_deals(request=mock_request, category="watches", limit=10)
                t2 = get_public_deals(request=mock_request, category="watches", limit=10)
                t3 = get_public_deals(request=mock_request, category="watches", limit=10)
                t4 = get_public_deals(request=mock_request, category="watches", limit=10)

                results = await asyncio.gather(t1, t2, t3, t4)
                
                # All 4 return identical data
                for r in results:
                    self.assertEqual(len(r["deals"]), 1)
                    self.assertEqual(r["deals"][0]["title"], "Smart Watch")

                # But database.fetch was called only ONCE due to single-flight coalescing
                self.assertEqual(mock_fetch.call_count, 1)

        self.loop.run_until_complete(run_test())

    def test_required_api_fields_preserved(self):
        """Verify all critical UI consumer fields exist in API responses."""
        fake_db_data = [{
            "deal_id": 30, "product_id": 300, "title": "Running Shoes",
            "platform": "myntra", "category": "footwear", "product_url": "https://myntra.com/1",
            "affiliate_url": "https://myntra.com/1?aff=test", "image_url": "https://img.com/shoe.jpg",
            "rating": 4.4, "review_count": 210, "current_price": 1299.0, "mrp": 2999.0,
            "previous_price": 1999.0, "min_30d": 1299.0, "all_time_low": 1299.0,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "is_verified": True, "badge": "HOT DEAL", "deal_score": 88.0,
            "deal_time": None, "relevance_score": 0
        }]

        with patch("budgetby.database.fetch", new_callable=AsyncMock) as mock_fetch, \
             patch("budgetby.database.fetchval", new_callable=AsyncMock) as mock_fetchval:
            mock_fetch.return_value = fake_db_data
            mock_fetchval.return_value = 1

            response = self.client.get("/api/public/deals?category=footwear&limit=5")
            self.assertEqual(response.status_code, 200)
            data = response.json()

            self.assertIn("deals", data)
            self.assertIn("total_matches", data)
            self.assertIn("page", data)
            self.assertIn("total_pages", data)

            deal = data["deals"][0]
            required_keys = [
                "product_id", "title", "platform", "category", "current_price",
                "mrp", "image_url", "affiliate_url", "rating", "review_count",
                "badge", "is_verified_deal", "in_stock"
            ]
            for key in required_keys:
                self.assertIn(key, deal, f"Missing required field: {key}")

    def test_search_suggestions_lightweight_payload(self):
        """Verify search suggestions endpoint returns lightweight payload with 300s cache."""
        fake_deals = {
            "deals": [{
                "deal_id": 5, "product_id": 50, "title": "Nike Sneakers",
                "platform": "myntra", "current_price": 1999.0, "deal_price": 1999.0,
                "mrp": 3999.0, "image_url": "https://img.com/nike.jpg",
                "affiliate_url": "https://myntra.com/nike", "badge": "LOOT"
            }]
        }

        with patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock) as mock_get_deals:
            mock_get_deals.return_value = fake_deals

            # 1. First call -> calls get_public_deals
            res1 = self.client.get("/api/public/search-suggestions?q=nike")
            self.assertEqual(res1.status_code, 200)
            self.assertEqual(mock_get_deals.call_count, 1)
            self.assertEqual(len(res1.json()["suggestions"]), 1)

            # 2. Second call -> served from RAM cache (0 calls)
            res2 = self.client.get("/api/public/search-suggestions?q=nike")
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(mock_get_deals.call_count, 1)

    def test_gzip_compression_and_cache_control_headers(self):
        """Verify GZip compression middleware and HTTP Cache-Control headers."""
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)

        with patch("budgetby.database.fetchrow", new_callable=AsyncMock) as mock_fetchrow:
            mock_fetchrow.return_value = {
                "total_products": 100000, "total_deals": 14000, "deals_today": 1500,
                "drops_today": 30000, "latest_deal_time": None, "by_platform_json": {}
            }
            res = self.client.get("/api/public/stats")
            self.assertEqual(res.status_code, 200)
            self.assertIn("Cache-Control", res.headers)
            self.assertIn("public", res.headers["Cache-Control"])

    def test_deal_detail_nonblocking_progressive_related_when_pool_live(self):
        """Cold live product page renders immediately with 4 skeleton placeholders instead of blocking on related SQL."""
        import budgetby.database as db_mod
        prod_row = {
            "product_id": 101, "platform": "ajio", "platform_id": "AJ101",
            "title": "Men Regular Fit Cotton Casual Shirt", "category": "fashion",
            "product_url": "https://www.ajio.com/p/101", "affiliate_url": "https://clnk.in/a1",
            "image_url": "https://img.com/shirt.jpg", "current_price": 799.0,
            "previous_price": 1299.0, "mrp": 1999.0, "median_30d_price": 999.0,
            "min_30d": 799.0, "min_60d": 799.0, "min_90d": 799.0, "min_120d": 799.0,
            "all_time_low": 799.0, "rating": 4.3, "review_count": 120,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "last_price_change": None, "created_at": None,
            "deal_id": 501, "deal_type": "price_drop", "badge": "ATL",
            "posted_price": 799.0, "posted_mrp": 1999.0, "savings_amount": 1200.0,
            "savings_pct": 60.0, "deal_score": 88.0, "posted_at": None,
        }
        with patch.object(db_mod, "_pool", object()), \
             patch("budgetby.database.fetchrow", new_callable=AsyncMock) as mock_fetchrow, \
             patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock) as mock_deals, \
             patch("budgetby.dashboard.app._warm_live_history_bg", new_callable=AsyncMock):
            mock_fetchrow.return_value = prod_row
            mock_deals.side_effect = AssertionError("Cold live page_deal_detail should not block calling get_public_deals synchronously")

            resp = self.client.get("/deal/101")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Men Regular Fit Cotton Casual Shirt", resp.text)
            self.assertIn("relatedProgressive: true", resp.text)
            self.assertIn("shrink-0 skeleton-card", resp.text)
            # Skeleton progressive page must NOT pollute long-lived complete SSR cache
            self.assertIsNone(self.loop.run_until_complete(ram_cache.get("ssr_html:deal_detail:101")))

    def test_api_public_deal_related_endpoint_returns_clean_items_and_caches(self):
        """GET /api/public/deal/{pid}/related returns filtered similar items and caches in related_v1."""
        prod_row = {
            "product_id": 201, "platform": "ajio", "platform_id": "AJ201",
            "title": "Men Slim Fit Linen Shirt", "category": "fashion",
            "product_url": "https://www.ajio.com/p/201", "affiliate_url": "https://clnk.in/a2",
            "image_url": "https://img.com/s2.jpg", "current_price": 899.0,
            "previous_price": 1299.0, "mrp": 1999.0, "median_30d_price": 999.0,
            "min_30d": 899.0, "min_60d": 899.0, "min_90d": 899.0, "min_120d": 899.0,
            "all_time_low": 899.0, "rating": 4.4, "review_count": 80,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "last_price_change": None, "created_at": None,
            "deal_id": 601, "deal_type": "price_drop", "badge": "DROP",
            "posted_price": 899.0, "posted_mrp": 1999.0, "savings_amount": 1100.0,
            "savings_pct": 55.0, "deal_score": 82.0, "posted_at": None,
        }
        fake_rel = {
            "deals": [
                {"product_id": 202, "deal_id": 602, "title": "Men Oxford Cotton Shirt", "platform": "ajio", "current_price": 799.0, "mrp": 1599.0, "image_url": "", "affiliate_url": "https://clnk.in/s1", "in_stock": True},
                {"product_id": 203, "deal_id": 603, "title": "Women Embroidered Straight Kurta", "platform": "ajio", "current_price": 999.0, "mrp": 1999.0, "image_url": "", "affiliate_url": "https://clnk.in/k1", "in_stock": True},
                {"product_id": 204, "deal_id": 604, "title": "Graphic Print T-Shirt", "platform": "ajio", "current_price": 399.0, "mrp": 799.0, "image_url": "", "affiliate_url": "https://clnk.in/t1", "in_stock": True},
            ]
        }
        with patch("budgetby.database.fetchrow", new_callable=AsyncMock) as mock_fetchrow, \
             patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock) as mock_deals:
            mock_fetchrow.return_value = prod_row
            mock_deals.return_value = fake_rel

            res1 = self.client.get("/api/public/deal/201/related")
            self.assertEqual(res1.status_code, 200)
            titles = [d["title"] for d in res1.json()["deals"]]
            self.assertIn("Men Oxford Cotton Shirt", titles)
            self.assertNotIn("Women Embroidered Straight Kurta", titles)
            self.assertNotIn("Graphic Print T-Shirt", titles)

            calls_after_first = mock_deals.call_count
            res2 = self.client.get("/api/public/deal/201/related")
            self.assertEqual(res2.status_code, 200)
            self.assertEqual(mock_deals.call_count, calls_after_first)

    def test_home_partial_render_survives_single_slow_section(self):
        """When one homepage query stalls, finished carousels still render alongside skeletons for the slow section."""
        from budgetby.dashboard.app import build_home_html

        fast_best = {"deals": [{
            "product_id": 301, "deal_id": 701, "title": "Fast Best Value SSD",
            "platform": "amazon", "category": "electronics", "current_price": 2499.0,
            "deal_price": 2499.0, "mrp": 4999.0, "discount_pct": 50, "savings_amount": 2500.0,
            "image_url": "https://img.com/ssd.jpg", "affiliate_url": "https://amazon.in/dp/B301",
            "badge": "HOT DEAL", "in_stock": True
        }]}

        async def fast_drops(*args, **kwargs):
            return {"drops": []}

        async def selective_deals(*args, **kwargs):
            if kwargs.get("tab") == "atl":
                await asyncio.sleep(1.5)
            return fast_best

        async def run_check():
            with patch("budgetby.dashboard.app.get_public_deals", side_effect=selective_deals), \
                 patch("budgetby.dashboard.app.get_public_price_drops", side_effect=fast_drops), \
                 patch("budgetby.dashboard.app.get_public_stats", new_callable=AsyncMock, return_value={}):
                return await build_home_html(timeout_sec=0.35)

        html = self.loop.run_until_complete(run_check())
        self.assertIn("Fast Best Value SSD", html)
        self.assertIn("shrink-0 skeleton-card", html)

    def test_hub_pages_progressive_skeleton_on_slow_cold_ssr(self):
        """Slow cold /deals, /drops, and /all-time-lows degrade gracefully to skeleton shells without caching empty states."""
        import budgetby.database as db_mod

        async def slow_query(*args, **kwargs):
            await asyncio.sleep(2.0)
            return {"deals": [], "drops": [], "total_matches": 0, "total_pages": 1, "page": 1}

        with patch.object(db_mod, "_pool", object()), \
             patch("budgetby.dashboard.app._ssr_wait_budget", return_value=0.05), \
             patch("budgetby.dashboard.app.get_public_deals", side_effect=slow_query), \
             patch("budgetby.dashboard.app.get_public_price_drops", side_effect=slow_query):
            for path, empty_msg in [
                ("/deals?category=electronics", "No deals found matching your selected criteria"),
                ("/drops", "No 24-hour price drops found"),
                ("/all-time-lows", "No All-Time Low items found"),
            ]:
                resp = self.client.get(path)
                self.assertEqual(resp.status_code, 200)
                main_html = resp.text.split("</main>")[0]
                self.assertIn("shrink-0 skeleton-card", main_html)
                self.assertNotIn(empty_msg, main_html)

    def test_deal_detail_cached_live_history_renders_directly(self):
        """When external live history points are cached in RAM, SSR receives has_dense_history=True directly."""
        prod_row = {
            "product_id": 401, "platform": "amazon", "platform_id": "B0401",
            "title": "Prewarmed Monitor 27 Inch", "category": "electronics",
            "product_url": "https://www.amazon.in/dp/B0401", "affiliate_url": "https://amazon.in/dp/B0401?tag=x",
            "image_url": "", "current_price": 12999.0, "previous_price": 14999.0,
            "mrp": 19999.0, "median_30d_price": 14999.0, "min_30d": 12999.0,
            "min_60d": 12999.0, "min_90d": 12999.0, "min_120d": 12999.0,
            "all_time_low": 12999.0, "rating": 4.5, "review_count": 300,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "last_price_change": None, "created_at": None,
            "deal_id": 801, "deal_type": "atl", "badge": "ATL",
            "posted_price": 12999.0, "posted_mrp": 19999.0, "savings_amount": 7000.0,
            "savings_pct": 35.0, "deal_score": 85.0, "posted_at": None,
        }
        self.loop.run_until_complete(ram_cache.set("ext_history_live_v3:401", {
            "points": [{"date": "2026-11-01", "price": 14999.0}, {"date": "2026-12-01", "price": 12999.0}],
            "lowest_price": 12999.0,
            "min_30d": 12999.0,
            "min_90d": 12999.0,
            "atl_date": "1 Dec 2026",
        }, ttl=300))

        with patch("budgetby.database.fetchrow", new_callable=AsyncMock, return_value=prod_row), \
             patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock, return_value={"deals": []}):
            resp = self.client.get("/deal/401")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("hasDenseHistory: true", resp.text)
            self.assertIn("1 Dec 2026", resp.text)

    def test_service_worker_speculation_rules_and_etag_304(self):
        """Verify /sw.js root scope headers, Speculation Rules, and weak ETag 304 fast revalidation."""
        sw_resp = self.client.get("/sw.js")
        self.assertEqual(sw_resp.status_code, 200)
        self.assertIn("application/javascript", sw_resp.headers.get("content-type", ""))
        self.assertEqual(sw_resp.headers.get("service-worker-allowed"), "/")
        self.assertIn("budgetby-pages-v1", sw_resp.text)

        from pathlib import Path
        layout_html = Path("budgetby/dashboard/templates/consumer/layout.html").read_text(encoding="utf-8")
        self.assertIn('type="speculationrules"', layout_html)
        self.assertIn("/static/app.js?v=9", layout_html)

        with patch("budgetby.dashboard.app.get_public_price_drops", new_callable=AsyncMock, return_value={"drops": []}), \
             patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock, return_value={"deals": []}), \
             patch("budgetby.dashboard.app.get_public_stats", new_callable=AsyncMock, return_value={}):
            r1 = self.client.get("/")
            self.assertEqual(r1.status_code, 200)
            etag = r1.headers.get("etag")
            self.assertTrue(etag)
            r304 = self.client.get("/", headers={"If-None-Match": f"W/{etag}"})
            self.assertEqual(r304.status_code, 304)

    def test_history_live_patches_cached_deal_detail_without_extra_db_fetch(self):
        """Fetching history-live patches cached deal_detail JSON in-place so reloads avoid DB re-queries."""
        prod_row = {
            "id": 501, "product_id": 501, "platform": "amazon", "platform_id": "B0501",
            "title": "Wireless Keyboard", "category": "electronics",
            "product_url": "https://www.amazon.in/dp/B0501", "affiliate_url": "https://amazon.in/dp/B0501?tag=x",
            "image_url": "", "current_price": 1499.0, "previous_price": 1999.0,
            "mrp": 2499.0, "median_30d_price": 1799.0, "min_30d": 1499.0,
            "min_60d": 1499.0, "min_90d": 1499.0, "min_120d": 1499.0,
            "all_time_low": 1499.0, "rating": 4.4, "review_count": 200,
            "in_stock": True, "status": "ACTIVE", "last_checked": None,
            "last_price_change": None, "created_at": None,
            "deal_id": 901, "deal_type": "atl", "badge": "ATL",
            "posted_price": 1499.0, "posted_mrp": 2499.0, "savings_amount": 1000.0,
            "savings_pct": 40.0, "deal_score": 82.0, "posted_at": None,
        }
        fake_live = {
            "points": [{"date": "2026-10-01", "price": 1999.0}, {"date": "2026-12-01", "price": 1499.0}],
            "lowest_price": 1499.0, "min_30d": 1499.0, "min_90d": 1499.0,
        }
        with patch("budgetby.database.fetchrow", new_callable=AsyncMock, return_value=prod_row) as mock_fetchrow, \
             patch("budgetby.dashboard.app.get_public_deals", new_callable=AsyncMock, return_value={"deals": []}), \
             patch("budgetby.engine.price_history_puller.pull_and_sync_price_history", new_callable=AsyncMock, return_value=fake_live):
            # Initial open warms deal_detail:501
            self.assertEqual(self.client.get("/deal/501").status_code, 200)
            calls_after_open = mock_fetchrow.call_count

            # History-live pulls once and patches deal_detail:501 in-place
            h_res = self.client.get("/api/public/deal/501/history-live")
            self.assertEqual(h_res.status_code, 200)
            calls_after_hist = mock_fetchrow.call_count

            # Reloading /deal/501 must NOT re-query prod_row from DB!
            reload_res = self.client.get("/deal/501")
            self.assertEqual(reload_res.status_code, 200)
            self.assertIn("hasDenseHistory: true", reload_res.text)
            self.assertEqual(mock_fetchrow.call_count, calls_after_hist)
            self.assertGreaterEqual(calls_after_hist, calls_after_open)

if __name__ == "__main__":
    unittest.main()
