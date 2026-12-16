"""
BudgetBy — Test Suite: Custom User Product URL Price Checker (/check-price & /api/public/check-url)
"""

import asyncio
import datetime
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
from starlette.testclient import TestClient

from budgetby.dashboard.app import app, ram_cache, get_public_deal_detail
from budgetby.dashboard.helpers import (
    detect_platform_and_id,
    extract_first_http_url,
    is_supported_store_input_url,
    looks_like_store_url,
    resolve_store_product_url,
)


class TestCustomUrlTracker(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        ram_cache.clear()
        self.client = TestClient(app)

    def test_01_ssrf_and_domain_allowlist(self):
        """Strictly blocks local/private IPs, metadata hosts, and untrusted domains."""
        blocked = [
            "http://127.0.0.1:8000/admin",
            "http://localhost:5000/dp/B08XYZ1234",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/dp/B08XYZ1234",
            "http://[::1]/dp/B08XYZ1234",
            "file:///etc/passwd",
            "https://evil-tracker.example/dp/B08XYZ1234",
            "https://user:secret@www.amazon.in/dp/B08XYZ1234",
        ]
        for u in blocked:
            self.assertFalse(is_supported_store_input_url(u), f"Should reject unsafe URL: {u}")

        allowed = [
            "https://www.amazon.in/dp/B08N5WRWNW?th=1",
            "https://amzn.in/d/abc1234",
            "https://amzn.to/3xyz",
            "https://www.flipkart.com/apple-iphone/p/itm123?pid=MOBABC123",
            "https://fktr.in/abc",
            "https://www.myntra.com/shirts/roadster/shirt/1234567/buy",
            "https://myntr.it/abc",
            "https://www.ajio.com/nike-shoes/p/469123456_black",
            "https://ajiio.in/abc",
            "https://www.nykaa.com/maybelline-kajal/p/12345",
            "https://clnk.in/abc",
        ]
        for u in allowed:
            self.assertTrue(is_supported_store_input_url(u), f"Should allow store URL: {u}")

    def test_02_platform_id_extraction_and_share_text(self):
        """Extracts clean canonical platform + ID across all 5 stores and WhatsApp/App share messages."""
        shared = "Check out this deal! https://www.amazon.in/dp/b08n5wrwnw?ref=cm_sw_r_cp"
        ext = extract_first_http_url(shared)
        self.assertTrue(ext.startswith("https://www.amazon.in/dp/b08n5wrwnw"))
        self.assertTrue(looks_like_store_url(shared))
        self.assertEqual(
            detect_platform_and_id(ext),
            ("amazon", "B08N5WRWNW", "https://www.amazon.in/dp/B08N5WRWNW"),
        )

        self.assertEqual(
            detect_platform_and_id("https://www.flipkart.com/some-shoe/p/itm999?pid=SHOE123456&lid=LST")[0:2],
            ("flipkart", "SHOE123456"),
        )
        self.assertEqual(
            detect_platform_and_id("https://www.myntra.com/tshirts/puma/puma-tshirt/24567890/buy")[0:2],
            ("myntra", "24567890"),
        )
        self.assertEqual(
            detect_platform_and_id("https://www.ajio.com/sneakers/p/469123456_white")[0:2],
            ("ajio", "469123456_white"),
        )
        self.assertEqual(
            detect_platform_and_id("https://www.nykaa.com/facewash/p/98765?productId=98765")[0:2],
            ("nykaa", "98765"),
        )

    def test_03_pages_and_search_url_redirect(self):
        """Render /check-price & /track cleanly and redirect URL pastes in navbar search."""
        for route in ("/check-price", "/track"):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Check Price History of Any Product Link", resp.text)
            self.assertIn("Check Link", resp.text)

        r_redir = self.client.get(
            "/deals?search=https%3A%2F%2Fwww.amazon.in%2Fdp%2FB08N5WRWNW",
            follow_redirects=False,
        )
        self.assertEqual(r_redir.status_code, 302)
        loc = r_redir.headers.get("location", "")
        self.assertTrue(loc.startswith("/check-price?url="), f"Unexpected redirect: {loc}")

    def test_04_check_url_rejects_ssrf_and_unsupported_domains(self):
        """API rejects SSRF payloads and non-store URLs immediately with 400."""
        for bad_url in (
            "http://127.0.0.1:8000/pnther",
            "http://169.254.169.254/latest/meta-data/",
            "https://random-blog.example/product/123",
        ):
            r = self.client.post("/api/public/check-url", json={"url": bad_url})
            self.assertEqual(r.status_code, 400, f"Expected 400 for {bad_url}, got {r.status_code}")
            data = r.json()
            self.assertEqual(data["status"], "error")

    async def test_05_check_url_existing_product_fast_path(self):
        """Existing DB product returns immediate redirect without redundant live storefront scraping."""
        fresh_row = {
            "id": 4242,
            "in_stock": True,
            "status": "ACTIVE",
            "current_price": 799.0,
            "mrp": 1299.0,
            "last_checked": datetime.datetime.now(datetime.timezone.utc),
        }
        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=4242)), \
             patch("budgetby.dashboard.app.database.fetchrow", new=AsyncMock(return_value=fresh_row)), \
             patch("budgetby.dashboard.app.api_public_deal_history_live", new=AsyncMock(return_value={"status": "success", "points": [{"date": "2026-12-01", "price": 799}]})), \
             patch("budgetby.dashboard.app._build_scraper_for_platform") as mock_scraper_factory:
            r = self.client.post("/api/public/check-url", json={"url": "https://www.amazon.in/dp/B08N5WRWNW"})
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertEqual(data["status"], "ok")
            self.assertEqual(data["product_id"], 4242)
            self.assertEqual(data["redirect_url"], "/deal/4242?autohistory=1")
            mock_scraper_factory.assert_not_called()

    async def test_06_check_url_new_product_scrape_history_upsert_and_detail_hydration(self):
        """Brand-new store URL scrapes live price, pulls history, upserts DB, prewarms cache & benchmarks."""
        mock_scraper = MagicMock()
        mock_scraper._do_scrape_product = AsyncMock(return_value={
            "title": "Sony WH-1000XM5 Wireless Headphones",
            "current_price": 24990.0,
            "mrp": 34990.0,
            "rating": 4.6,
            "review_count": 3210,
            "in_stock": True,
            "image_url": "https://m.media-amazon.com/images/I/sony.jpg",
            "category": "electronics",
        })

        fake_hist = {
            "status": "success",
            "points": [
                {"date": "2026-10-15", "price": 26990.0},
                {"date": "2026-11-20", "price": 23990.0},
                {"date": "2026-12-10", "price": 25990.0},
            ],
            "lowest_price": 23990.0,
            "mrp": 34990.0,
            "has_dense_history": True,
            "source": "pricehistory_app",
        }

        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=None)), \
             patch("budgetby.dashboard.app._build_scraper_for_platform", return_value=mock_scraper), \
             patch("budgetby.engine.price_history_puller.pull_and_sync_price_history", new=AsyncMock(return_value=fake_hist)), \
             patch("budgetby.dashboard.app.database.upsert_product", new=AsyncMock(return_value=9911)) as mock_upsert, \
             patch("budgetby.dashboard.app.database.execute", new=AsyncMock(return_value="UPDATE 1")):
            r = self.client.post("/api/public/check-url", json={"url": "https://www.amazon.in/dp/B09XS7JWHH?tag=other-21"})
            self.assertEqual(r.status_code, 200)
            payload = r.json()
            self.assertEqual(payload["product_id"], 9911)
            self.assertEqual(payload["redirect_url"], "/deal/9911?autohistory=1")
            mock_upsert.assert_called_once()
            upserted_dict = mock_upsert.call_args[0][0]
            self.assertEqual(upserted_dict["platform"], "amazon")
            self.assertEqual(upserted_dict["platform_id"], "B09XS7JWHH")
            self.assertEqual(upserted_dict["all_time_low"], 23990.0)

            cached_hist = await ram_cache.get("ext_history_live_v3:9911")
            self.assertIsNotNone(cached_hist)
            self.assertEqual(cached_hist["lowest_price"], 23990.0)
            self.assertEqual(cached_hist["atl_date"], "20 Nov 2026")

            # Verify get_public_deal_detail folds cached_hist benchmarks & ATL date
            fake_db_row = {
                "product_id": 9911,
                "platform": "amazon",
                "platform_id": "B09XS7JWHH",
                "title": "Sony WH-1000XM5 Wireless Headphones",
                "category": "electronics",
                "product_url": "https://www.amazon.in/dp/B09XS7JWHH",
                "affiliate_url": "https://www.amazon.in/dp/B09XS7JWHH?tag=dealpulse21-21",
                "image_url": "https://m.media-amazon.com/images/I/sony.jpg",
                "current_price": 24990.0,
                "previous_price": 25990.0,
                "mrp": 34990.0,
                "median_30d_price": None,
                "min_30d": 24990.0,
                "min_60d": None,
                "min_90d": None,
                "min_120d": None,
                "all_time_low": 24990.0,
                "rating": 4.6,
                "review_count": 3210,
                "in_stock": True,
                "status": "ACTIVE",
                "last_checked": datetime.datetime.now(datetime.timezone.utc),
                "last_price_change": None,
                "created_at": datetime.datetime.now(datetime.timezone.utc),
                "deal_id": None,
                "deal_type": None,
                "badge": None,
                "posted_price": None,
                "posted_mrp": None,
                "savings_amount": None,
                "savings_pct": None,
                "deal_score": None,
                "posted_at": None,
            }
            with patch("budgetby.dashboard.app.database.fetchrow", new=AsyncMock(return_value=fake_db_row)):
                detail = await get_public_deal_detail(9911)
                self.assertEqual(detail["product"]["all_time_low"], 23990.0)
                self.assertEqual(detail["product"]["atl_date"], "20 Nov 2026")
                self.assertGreater(detail["product"]["deal_score"], 0)

    def test_07_waf_fallback_uses_verified_external_metadata(self):
        """If store scraper gets 403 WAF, verified metadata APIs keep the tracker functional."""
        mock_scraper = MagicMock()
        mock_scraper._do_scrape_product = AsyncMock(return_value={"error_code": 403})

        fake_meta = {
            "title": "Nykaa Matte To Last Lipstick",
            "current_price": 479.0,
            "mrp": 599.0,
            "image_url": "https://images-static.nykaa.com/lip.jpg",
            "rating": 4.4,
            "source": "flipshope_meta",
        }
        fake_hist = {
            "status": "success",
            "points": [{"date": "2026-11-01", "price": 449.0}, {"date": "2026-12-01", "price": 520.0}],
            "lowest_price": 449.0,
            "source": "flipshope",
        }

        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=None)), \
             patch("budgetby.dashboard.app._build_scraper_for_platform", return_value=mock_scraper), \
             patch("budgetby.engine.price_history_puller.pull_and_sync_price_history", new=AsyncMock(return_value=fake_hist)), \
             patch("budgetby.engine.price_history_puller.fetch_external_product_metadata", new=AsyncMock(return_value=fake_meta)), \
             patch("budgetby.dashboard.app.database.upsert_product", new=AsyncMock(return_value=7788)), \
             patch("budgetby.dashboard.app.database.execute", new=AsyncMock(return_value="UPDATE 1")):
            r = self.client.post("/api/public/check-url", json={"url": "https://www.nykaa.com/matte-lipstick/p/456789"})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json()["redirect_url"], "/deal/7788?autohistory=1")

    def test_08_honest_422_when_store_and_metadata_fail(self):
        """Returns 422 cleanly when neither store scraper nor metadata APIs can read product details."""
        mock_scraper = MagicMock()
        mock_scraper._do_scrape_product = AsyncMock(return_value={"error_code": 403})

        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=None)), \
             patch("budgetby.dashboard.app._build_scraper_for_platform", return_value=mock_scraper), \
             patch("budgetby.engine.price_history_puller.pull_and_sync_price_history", new=AsyncMock(return_value={"status": "success", "points": []})), \
             patch("budgetby.engine.price_history_puller.fetch_external_product_metadata", new=AsyncMock(return_value=None)):
            r = self.client.post("/api/public/check-url", json={"url": "https://www.myntra.com/shirts/roadster/1234567/buy"})
            self.assertEqual(r.status_code, 422)
            self.assertEqual(r.json()["status"], "error")

    def test_09_incomplete_failed_scrape_never_poisons_in_stock(self):
        """Even if a direct store scrape returns empty title/price with in_stock=False, metadata fallback sets in_stock=True."""
        mock_scraper = MagicMock()
        mock_scraper._do_scrape_product = AsyncMock(return_value={
            "title": "",
            "current_price": 0.0,
            "mrp": 0.0,
            "in_stock": False,
        })
        fake_meta = {
            "title": "Little's Soft Cleansing Baby Wipes (320 Wipes)",
            "current_price": 265.0,
            "mrp": 760.0,
            "image_url": "https://rukmini1.flixcart.com/wipes.png",
            "rating": 4.4,
            "review_count": 486783,
            "in_stock": True,
            "source": "flipshope_meta",
        }
        fake_hist = {
            "status": "success",
            "points": [{"date": "2026-10-11", "price": 198.0}, {"date": "2026-12-16", "price": 265.0}],
            "lowest_price": 198.0,
            "source": "flipshope",
        }
        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=None)), \
             patch("budgetby.dashboard.app._build_scraper_for_platform", return_value=mock_scraper), \
             patch("budgetby.engine.price_history_puller.pull_and_sync_price_history", new=AsyncMock(return_value=fake_hist)), \
             patch("budgetby.engine.price_history_puller.fetch_external_product_metadata", new=AsyncMock(return_value=fake_meta)), \
             patch("budgetby.dashboard.app.database.upsert_product", new=AsyncMock(return_value=7336969)) as mock_upsert, \
             patch("budgetby.dashboard.app.database.execute", new=AsyncMock(return_value="UPDATE 1")):
            r = self.client.post("/api/public/check-url", json={"url": "https://www.flipkart.com/little-s-baby-wipes/p/itm23?pid=WIPFR9MUGSUXFRFF"})
            self.assertEqual(r.status_code, 200)
            upserted = mock_upsert.call_args[0][0]
            self.assertTrue(upserted["in_stock"])
            self.assertEqual(upserted["current_price"], 265.0)

    async def test_10_flipkart_scraper_ignores_script_oos_and_flags_blocked_html(self):
        """FlipkartScraper rejects blocked 403/short HTML with error_code and ignores JS bundle OOS strings."""
        from budgetby.scrapers.flipkart import FlipkartScraper

        class _FakeResp:
            def __init__(self, status_code, text):
                self.status_code = status_code
                self.text = text

        class _FakeSession:
            def __init__(self, resp):
                self._resp = resp
            async def __aenter__(self):
                return self
            async def __aexit__(self, *args):
                return False
            async def get(self, url, **kwargs):
                return self._resp

        with patch("budgetby.scrapers.flipkart.AsyncSession", return_value=_FakeSession(_FakeResp(403, "Forbidden"))):
            res_403 = await FlipkartScraper()._do_scrape_product("https://www.flipkart.com/p/itm?pid=WIPFR9MUGSUXFRFF")
            self.assertEqual(res_403, {"error_code": 403})

        in_stock_html = (
            "<html><head><script type='application/ld+json'>"
            '{"@type":"Product","name":"Little\'s Baby Wipes","offers":{"price":"265","availability":"https://schema.org/InStock"}}'
            "</script></head><body>"
            "<script>var msgs=['Notify Me','Currently unavailable','Sold Out'];</script>"
            '<div class="yRaY8j">₹760</div>'
            '<button productActionButtonType="CART_ADD">Add to cart</button>'
            + (" " * 5500)
            + "</body></html>"
        )
        with patch("budgetby.scrapers.flipkart.AsyncSession", return_value=_FakeSession(_FakeResp(200, in_stock_html))):
            res_ok = await FlipkartScraper()._do_scrape_product("https://www.flipkart.com/p/itm?pid=WIPFR9MUGSUXFRFF")
            self.assertTrue(res_ok["in_stock"])
            self.assertEqual(res_ok["current_price"], 265.0)
            self.assertEqual(res_ok["mrp"], 760.0)

    def test_11_existing_oos_product_heals_live_on_check_url(self):
        """Existing DB record marked out of stock gets refreshed & restored to IN STOCK when re-checked."""
        fake_row = {
            "id": 7336969,
            "in_stock": False,
            "status": "ACTIVE",
            "current_price": 265.0,
            "mrp": 760.0,
            "last_checked": datetime.datetime.now(datetime.timezone.utc),
        }
        mock_scraper = MagicMock()
        mock_scraper._do_scrape_product = AsyncMock(return_value={
            "title": "Little's Soft Cleansing Baby Wipes",
            "current_price": 265.0,
            "mrp": 760.0,
            "in_stock": True,
        })
        with patch("budgetby.dashboard.app._lookup_existing_product_id", new=AsyncMock(return_value=7336969)), \
             patch("budgetby.dashboard.app.database.fetchrow", new=AsyncMock(return_value=fake_row)), \
             patch("budgetby.dashboard.app._build_scraper_for_platform", return_value=mock_scraper), \
             patch("budgetby.dashboard.app.database.execute", new=AsyncMock(return_value="UPDATE 1")) as mock_exec, \
             patch("budgetby.dashboard.app.api_public_deal_history_live", new=AsyncMock(return_value={"status": "success", "points": []})):
            r = self.client.post("/api/public/check-url", json={"url": "https://www.flipkart.com/little-s-baby-wipes/p/itm23?pid=WIPFR9MUGSUXFRFF"})
            self.assertEqual(r.status_code, 200)
            mock_exec.assert_called()
            exec_args = mock_exec.call_args[0]
            self.assertEqual(exec_args[1], 7336969)
            self.assertTrue(exec_args[4])  # new_stock == True
