"""
BudgetBy — Test Suite: Full-Catalog Affiliate Assignment, URL Normalization & Converter Resilience
"""

import time
import unittest
from unittest.mock import AsyncMock, patch

from budgetby.cloud_scraper import (
    unwrap_merchant_url,
    is_nykaa_conversion_paused,
)
import budgetby.cloud_scraper as cs
from budgetby.affiliate.converter_worker import (
    ensure_deterministic_affiliate_fallbacks,
    fetch_next_shortlink_batch,
    _active_convertible_platforms,
)


class TestAffiliateCoverageAndConverter(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        cs._bot_cooldowns.clear()
        cs._nykaa_ek_cooldown_until = 0.0

    def test_01_unwrap_canonicalizes_shopsy_dl_flipkart_myntra_and_nykaa(self):
        """Canonicalizes Shopsy/dl.flipkart PIDs, bare myntra.com, and strips tracking params before bot conversion."""
        shopsy = "https://www.shopsy.in/bottle/p/itm28708?pid=XOSH9FGUREGCJCZ8&affid=affgrowth"
        self.assertEqual(
            unwrap_merchant_url(shopsy, "flipkart"),
            "https://www.flipkart.com/product/p/itm?pid=XOSH9FGUREGCJCZ8",
        )

        dl_fk = "https://dl.flipkart.com/dl/shoes/p/itm123?pid=SFFABC123456&affExtParam1=ENKR1"
        self.assertEqual(
            unwrap_merchant_url(dl_fk, "flipkart"),
            "https://www.flipkart.com/product/p/itm?pid=SFFABC123456",
        )

        bare_myn = "https://myntra.com/shirts/roadster/123456/buy?affid=affgrowth"
        self.assertEqual(
            unwrap_merchant_url(bare_myn, "myntra"),
            "https://www.myntra.com/shirts/roadster/123456/buy",
        )

        lr_nyk = "https://linksredirect.com/?cid=314807&url=https%3A%2F%2Fwww.nykaa.com%2Flakme%2Fp%2F294157%3Fpps%3D3"
        self.assertEqual(
            unwrap_merchant_url(lr_nyk, "nykaa"),
            "https://www.nykaa.com/lakme/p/294157",
        )

    def test_02_cooldown_filter_isolates_paused_nykaa_from_other_stores(self):
        """Paused Cuelinks + Nykaa EarnKaro backoff excludes Nykaa without stalling Flipkart, Myntra, Ajio."""
        self.assertEqual(sorted(_active_convertible_platforms()), ["ajio", "flipkart", "myntra", "nykaa"])

        cs._bot_cooldowns["cuelinks_bot"] = time.time() + 600
        cs._nykaa_ek_cooldown_until = time.time() + 600
        self.assertTrue(is_nykaa_conversion_paused())
        self.assertEqual(sorted(_active_convertible_platforms()), ["ajio", "flipkart", "myntra"])

    async def test_03_ensure_deterministic_fallbacks_repairs_all_stores(self):
        """Repairs unmonetized or empty affiliate_url rows deterministically across all 5 stores."""
        rows = [
            {"id": 1, "platform": "amazon", "product_url": "https://www.amazon.in/dp/B08XYZ1234", "affiliate_url": ""},
            {"id": 2, "platform": "flipkart", "product_url": "https://www.flipkart.com/p/itm?pid=MOBABC", "affiliate_url": "https://www.flipkart.com/p/itm?pid=MOBABC"},
            {"id": 3, "platform": "myntra", "product_url": "https://www.myntra.com/12345/buy", "affiliate_url": ""},
            {"id": 4, "platform": "ajio", "product_url": "https://www.ajio.com/p/469123", "affiliate_url": ""},
            {"id": 5, "platform": "nykaa", "product_url": "https://www.nykaa.com/item/p/999", "affiliate_url": ""},
        ]
        with patch("budgetby.affiliate.converter_worker.database.fetch", new=AsyncMock(return_value=rows)), \
             patch("budgetby.affiliate.converter_worker.database.execute", new=AsyncMock(return_value="UPDATE 1")) as mock_exec:
            fixed = await ensure_deterministic_affiliate_fallbacks(limit=50)
            self.assertEqual(fixed, 5)
            self.assertEqual(mock_exec.call_count, 5)
            assigned = {c.args[2]: c.args[1] for c in mock_exec.call_args_list}
            self.assertIn("tag=dealpulse21-21", assigned[1])
            self.assertIn("affid=affgrowth", assigned[2])
            self.assertIn("affid=affgrowth", assigned[3])
            self.assertIn("affid=affgrowth", assigned[4])
            self.assertIn("linksredirect.com/?cid=", assigned[5])

    async def test_04_fetch_next_shortlink_batch_falls_through_to_backlog(self):
        """Advances past empty recent deals & in-stock items straight into full historical backlog."""
        backlog = [
            {
                "product_id": 888,
                "platform": "myntra",
                "product_url": "https://www.myntra.com/12345/buy",
                "affiliate_url": "https://www.myntra.com/12345/buy?affid=affgrowth&affExtParam1=ENKR1&affExtParam2=5549565",
                "title": "Roadster Shirt",
            }
        ]
        mock_fetch = AsyncMock(side_effect=[[], [], backlog])
        with patch("budgetby.affiliate.converter_worker.database.fetch", new=mock_fetch):
            items = await fetch_next_shortlink_batch([], batch_size=25)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["product_id"], 888)
            self.assertEqual(mock_fetch.call_count, 3)

    async def test_05_upsert_product_never_preserves_empty_affiliate_url(self):
        """Existing DB row with empty affiliate_url receives generated fallback monetization on upsert."""
        from budgetby import database
        existing_row = {"id": 505, "current_price": 499.0, "mrp": 999.0, "all_time_low": 499.0}
        with patch("budgetby.database.fetchrow", new=AsyncMock(return_value=existing_row)), \
             patch("budgetby.database.execute", new=AsyncMock(return_value="UPDATE 1")) as mock_exec, \
             patch("budgetby.database.upsert_daily_price", new=AsyncMock()), \
             patch("budgetby.database.local_db.update_product_locally"):
            pid = await database.upsert_product({
                "platform": "flipkart",
                "platform_id": "MOBXYZ999",
                "title": "Test Sneaker",
                "product_url": "https://www.flipkart.com/product/p/itm?pid=MOBXYZ999",
                "affiliate_url": "",
                "current_price": 499.0,
                "mrp": 999.0,
            })
            self.assertEqual(pid, 505)
            aff_arg = mock_exec.call_args[0][7]
            self.assertIn("affid=affgrowth", aff_arg)
            sql_text = mock_exec.call_args[0][0]
            self.assertIn("NULLIF(products.affiliate_url, '')", sql_text)
