"""
BudgetBy — Flipkart Scraper
"""
import re
import json
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
try:
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
except ImportError:
    from selectolax.parser import HTMLParser
from budgetby.scrapers.base import BaseScraper
from budgetby.scrapers.utils import extract_price, clean_title
from budgetby import config

class FlipkartScraper(BaseScraper):
    async def _do_scrape_product(self, url: str) -> dict:
        async with AsyncSession(impersonate="chrome124", curl_options={CurlOpt.IPRESOLVE: 1}, timeout=config.SCRAPER_TIMEOUT) as client:
            r = await client.get(url, allow_redirects=True)

        html_raw = r.text or ""
        if r.status_code != 200 or len(html_raw) < 5000:
            return {"error_code": r.status_code if r.status_code != 200 else 503}

        html_low = html_raw.lower()
        if any(sig in html_low for sig in ("recaptcha", "are you human", "pardon our interruption", "enable javascript and cookies")):
            return {"error_code": 403}

        tree = HTMLParser(html_raw)
        title = ""
        price = 0.0
        mrp = 0.0
        rating = 0.0
        review_count = 0
        image_url = ""
        in_stock = True
        ld_in_stock = None

        # 1. Primary Strategy: application/ld+json (Flipkart official structured schema)
        for script in tree.css("script[type='application/ld+json']"):
            txt = script.text() or ""
            try:
                data = json.loads(txt)
                if isinstance(data, list):
                    data = data[0]
                if data.get("@type") == "Product" or "offers" in data:
                    t_val = data.get("name")
                    if t_val:
                        title = clean_title(t_val)
                    
                    # Extract Offers Price & Availability
                    offers = data.get("offers")
                    offer_obj = offers[0] if isinstance(offers, list) and offers else (offers if isinstance(offers, dict) else {})
                    if offer_obj:
                        price = float(offer_obj.get("price") or 0)
                        avail_str = str(offer_obj.get("availability", ""))
                        if "OutOfStock" in avail_str:
                            ld_in_stock = False
                            in_stock = False
                        elif "InStock" in avail_str:
                            ld_in_stock = True

                    # Extract Ratings & Reviews
                    agg = data.get("aggregateRating", {})
                    if isinstance(agg, dict):
                        rating = float(agg.get("ratingValue") or 0)
                        review_count = int(agg.get("ratingCount") or agg.get("reviewCount") or 0)

                    # Extract Image
                    imgs = data.get("image")
                    if isinstance(imgs, list) and imgs:
                        image_url = imgs[0]
                    elif isinstance(imgs, str):
                        image_url = imgs
                    break
            except Exception:
                pass
                
        # 2. Fallback Title
        if not title:
            brand_node = tree.css_first("div._2WkVRV, span.mEh187, span.G6XhRU, div[class*='brand'], span[class*='brand']")
            brand = brand_node.text(strip=True) if brand_node else ""
            t_node = tree.css_first("h1.VU-Tz5, span.VU-Tz5, .VU-Tz5, .B_NuCI, h1._6EBuvT, h1[class*='title'], span[class*='title'], [data-testid='product-title'], h1")
            desc = t_node.text(strip=True) if t_node else ""
            if brand and desc and not desc.lower().startswith(brand.lower()):
                title = f"{brand} {desc}"
            elif desc:
                title = desc
            elif brand:
                title = brand
            title = clean_title(title)
                
        # 3. Embedded Flipkart State JSON ("finalPrice":257,"mrp":999) — immune to obfuscated CSS classes
        if not mrp or not price:
            fp_m = re.search(r'"finalPrice"\s*:\s*"?(\d+(?:\.\d+)?)"?\s*,\s*"mrp"\s*:\s*"?(\d+(?:\.\d+)?)"?', r.text or "")
            if fp_m:
                fp_val = float(fp_m.group(1))
                mrp_val = float(fp_m.group(2))
                if not price and fp_val > 0:
                    price = fp_val
                if not mrp and mrp_val >= (price or fp_val) and mrp_val <= 15.0 * (price or fp_val):
                    mrp = mrp_val

        # 3b. Fallback Price via modern CSS selectors (scoped to main price classes, avoid page-wide generic '[class*=price]')
        if not price:
            for p_sel in [".Nx9bqj.CxhGGd", "._30jeq3._16Jk6d", ".css-g5y9jx", "div.v1zwn20", ".v1zwn21m.v1zwn20", "[class*='Nx9bqj']"]:
                p_node = tree.css_first(p_sel)
                if p_node and extract_price(p_node.text()) > 0:
                    price = extract_price(p_node.text())
                    break

        # 4. Accurate Hero Strike-Through MRP Extraction (avoid generic '[class*=strike]' escaping to carousel cards)
        if price > 0:
            for m_sel in [
                "div.yRaY8j.A6rEoz", "div.v1zwn21n.v1zwn21", "div._3I9_wc._2p6lqe",
                "div.Nx9bqj ~ div.yRaY8j", "div._25b18c div._3I9_wc",
                "div.OmE16y div.yRaY8j", "._3I9_wc", ".yRaY8j"
            ]:
                m_node = tree.css_first(m_sel)
                if m_node and extract_price(m_node.text()) > 0:
                    cand = extract_price(m_node.text())
                    if cand > price:
                        if cand > 15.0 * price or cand > 500000:
                            cand = price
                        mrp = cand
                        break

        # Final MRP fallback & bounds check
        if not mrp or mrp < price:
            mrp = price
        elif mrp > 15.0 * price or mrp > 500000:
            mrp = price
            
        # 4. Fallback Rating & Review count
        if not rating:
            for r_sel in [".XQDdHH", "div._3LWZlK", "[class*='XQDdHH']", "[class*='rating']"]:
                r_node = tree.css_first(r_sel)
                if r_node and extract_price(r_node.text()) > 0:
                    rating = extract_price(r_node.text())
                    break
            
        if not review_count:
            rc_node = tree.css_first(".Wphh3N, [class*='Wphh3N']")
            if rc_node:
                rc_match = re.search(r'([\d,]+)\s*Reviews', rc_node.text())
                if rc_match:
                    review_count = int(extract_price(rc_match.group(1)))
                
        # 5. Fallback Image
        if not image_url:
            img_node = tree.css_first(".v2VVsD .jBwCF_, ._396cs4._2amPTt, img.DByuf4, img._0DkuPH, img[class*='DByuf4'], img[class*='product-image'], img[loading='eager'], ._2r_T1I img")
            if img_node:
                image_url = img_node.attributes.get("src", "") or img_node.attributes.get("data-src", "")
            
        # 6. Out of Stock & Placeholder Anomaly Guard (Flipkart ₹24 / ₹32 placeholder anomaly)
        out_node = tree.css_first(".Z8NC81, div._16FRp0, ._16FRp0, button._2KpZ6l._2U9uOA._3v1-ww")
        has_buy_cta = bool(
            tree.css_first("[productActionButtonType='CART_ADD']")
            or any(
                any(tok in (b.text() or "").lower() for tok in ("add to cart", "buy now", "go to cart"))
                for b in tree.css("button")
            )
        )
        has_notify_btn = any("notify me" in (b.text() or "").lower() for b in tree.css("button"))

        # Strip script/style blocks before checking visible OOS strings so JS bundles never trigger false OOS
        tree.strip_tags(["script", "style", "noscript"])
        visible_text_lower = (tree.body.text(deep=True) if tree.body else "").lower()
        explicit_oos_dom = bool(out_node or has_notify_btn or ld_in_stock is False)
        is_oos_text = (not has_buy_cta and ld_in_stock is not True) and any(
            s in visible_text_lower
            for s in ("currently out of stock", "item is out of stock", "temporarily out of stock")
        )

        # Detect bogus ₹24 price (shipping/placeholder charge scraped when OOS)
        is_cheap_item = any(k in title.lower() for k in ["sticker", "pen", "pencil", "eraser", "pouch", "cover", "card", "badge"])
        if price > 0 and ((price <= 50 and not is_cheap_item) or price == 24 or mrp == 32):
            in_stock = False
            price = 0.0
        elif explicit_oos_dom or is_oos_text:
            in_stock = False
        elif price <= 0 or not title:
            # Unparsed/blocked Flipkart page without explicit OOS evidence must signal scraper block, not OOS
            return {"error_code": 503}
            
        return {
            "title": title,
            "current_price": price,
            "mrp": mrp,
            "rating": rating,
            "review_count": review_count,
            "in_stock": in_stock,
            "image_url": image_url,
            "brand": "",
            "category": "",
            "is_renewed": False
        }

    async def _do_scrape_listing(self, url: str) -> list[dict]:
        async with AsyncSession(impersonate="chrome124", curl_options={CurlOpt.IPRESOLVE: 1}, timeout=config.SCRAPER_TIMEOUT) as client:
            r = await client.get(url, follow_redirects=True)
            
        tree = HTMLParser(r.text)
        products = []
        seen = set()
        
        for a in tree.css("a.VJA3rP, a.CGtC98, a._1fQZEK, a._2rpwqI"):
            href = a.attributes.get("href", "")
            match = re.search(r'pid=([A-Z0-9]+)', href)
            if match:
                pid = match.group(1)
                if pid not in seen:
                    seen.add(pid)
                    p_url = f"https://www.flipkart.com{href}"
                    title_node = a.css_first(".wjcEIp, .s1Q9rs, ._4rR01T")
                    title = clean_title(title_node.text()) if title_node else ""
                    products.append({
                        "platform_id": pid,
                        "product_url": p_url,
                        "title": title
                    })
        return products
