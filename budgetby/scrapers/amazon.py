"""
BudgetBy — Amazon Scraper
"""
import re
from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession
try:
    from selectolax.lexbor import LexborHTMLParser as HTMLParser
except ImportError:
    from selectolax.parser import HTMLParser
from budgetby.scrapers.base import BaseScraper
from budgetby.scrapers.utils import get_random_ua, extract_price, clean_title
from budgetby import config

AMAZON_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-IN,en-GB;q=0.9,en-US;q=0.8,en;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "DNT": "1",
    "Upgrade-Insecure-Requests": "1",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

_EXCLUDED_ANCESTOR_RE = re.compile(
    r"carousel|sims-|p13n-sc|comparison|sp_detail|bundle|similarities|priceperunit|ppu-",
    re.IGNORECASE,
)
_UNIT_PRICE_TEXT_RE = re.compile(
    r"(?:/\s*(?:\d+(?:\.\d+)?\s*)?(?:ml|g|gm|kg|l|ltr|count|pcs?|units?|items?|oz|sheets?|wipes?|tabs?|caps?|pack)\b|per\s+(?:ml|g|gm|kg|l|100|count|unit))",
    re.IGNORECASE,
)


def _is_unit_price_context(node) -> bool:
    """Return True if node sits inside a unit-price container like '(₹55.56 / 100 g)'."""
    cur = node
    for _ in range(4):
        if cur is None:
            break
        txt = cur.text(strip=True) or ""
        if txt and _UNIT_PRICE_TEXT_RE.search(txt):
            return True
        cur = getattr(cur, "parent", None)
    return False


def _in_non_buybox_widget(node) -> bool:
    """Return True if node sits inside a recommendation carousel, ad, bundle, or unit-price badge."""
    cur = node
    for _ in range(10):
        if cur is None:
            break
        attrs = getattr(cur, "attributes", None) or {}
        marker = f"{attrs.get('id', '')} {attrs.get('class', '')}"
        if marker.strip() and _EXCLUDED_ANCESTOR_RE.search(marker):
            return True
        cur = getattr(cur, "parent", None)
    return False


def _extract_price_node(node) -> float:
    """Extract numeric rupee amount from a price node (preferring .a-offscreen or whole+fraction)."""
    if node is None or _in_non_buybox_widget(node):
        return 0.0
    off = node.css_first("span.a-offscreen")
    if off and off.text(strip=True):
        val = extract_price(off.text(strip=True))
        if val > 0:
            return val
    whole = node.css_first("span.a-price-whole")
    if whole and whole.text(strip=True):
        w_txt = re.sub(r"[^\d]", "", whole.text(strip=True))
        frac = node.css_first("span.a-price-fraction")
        f_txt = re.sub(r"[^\d]", "", frac.text(strip=True)) if frac else ""
        if w_txt:
            val = extract_price(f"{w_txt}.{f_txt}" if f_txt else w_txt)
            if val > 0:
                return val
    return extract_price(node.text(strip=True))


class AmazonScraper(BaseScraper):
    async def _do_scrape_product(self, url: str) -> dict:
        asin_match = re.search(r'/dp/([A-Z0-9]{10})', url)
        if not asin_match:
            asin_match = re.search(r'/product/([A-Z0-9]{10})', url)
            
        affiliate_url = f"{url}?tag={config.AMAZON_ASSOCIATE_TAG}"
        
        async with AsyncSession(impersonate="chrome124", curl_options={CurlOpt.IPRESOLVE: 1}, headers=AMAZON_HEADERS, timeout=config.SCRAPER_TIMEOUT) as s:
            r = await s.get(url)

        if r.status_code != 200 or len(r.text) < 15000 or "validateCaptcha" in r.text or "Type the characters you see in this image" in r.text:
            return {"error_code": r.status_code if r.status_code != 200 else 503}

        tree = HTMLParser(r.text)
        
        title_node = tree.css_first("#productTitle")
        title = clean_title(title_node.text()) if title_node else ""
        if not title:
            return {"error_code": 503}

        buybox = (
            tree.css_first("#corePriceDisplay_desktop_feature_div")
            or tree.css_first("#corePrice_feature_div")
            or tree.css_first("#apex_desktop")
            or tree.css_first("#apex_desktop_qualifiedBuybox")
            or tree.css_first("#desktop_buybox")
            or tree.css_first("#buybox")
        )

        # Price: Strictly scoped to unique priceblock IDs or active buybox containers (NEVER page carousels)
        price = 0.0
        for sel in ["#priceblock_dealprice", "#priceblock_ourprice", "#priceblock_saleprice"]:
            node = tree.css_first(sel)
            cand = _extract_price_node(node)
            if cand > 0:
                price = cand
                break

        if price <= 0 and buybox is not None:
            for sel in [
                "span.priceToPay",
                "span.apexPriceToPay",
                "span.a-price:not(.a-text-price):not(.apex-priceperunit-value)",
            ]:
                for node in buybox.css(sel):
                    cand = _extract_price_node(node)
                    if cand > 0:
                        price = cand
                        break
                if price > 0:
                    break

        # MRP (Strike-through list price): Strictly scoped to real basisPrice/strike MRP (NEVER per-100g unit-price or carousel)
        mrp = 0.0
        if buybox is not None and price > 0:
            for sel in [
                "span.basisPrice span.a-offscreen",
                "span.apex-basisprice-value span.a-offscreen",
                "span.a-price.a-text-price[data-a-strike='true'] span.a-offscreen",
                "span[data-a-strike='true']:not(.apex-priceperunit-value) span.a-offscreen",
                "span[data-a-strike='true']:not(.apex-priceperunit-value)",
            ]:
                for node in buybox.css(sel):
                    if _in_non_buybox_widget(node) or _is_unit_price_context(node):
                        continue
                    mrp_cand = extract_price(node.text())
                    if mrp_cand > price:
                        if mrp_cand > 15.0 * price or mrp_cand > 500000:
                            mrp_cand = price
                        mrp = mrp_cand
                        break
                if mrp > price:
                    break

        if mrp <= 0 and price > 0:
            for sel in [
                ".priceBlockStrikePriceString",
                "#priceblock_saleprice_lbl + span",
                "td.a-span12.a-color-secondary.a-size-base span.a-price.a-text-price[data-a-strike='true'] span.a-offscreen",
            ]:
                node = tree.css_first(sel)
                if node and not _in_non_buybox_widget(node) and not _is_unit_price_context(node):
                    mrp_cand = extract_price(node.text())
                    if mrp_cand > price:
                        mrp = price if (mrp_cand > 15.0 * price or mrp_cand > 500000) else mrp_cand
                        break

        if not mrp or mrp < (price or 0):
            mrp = price
        elif price and (mrp > 15.0 * price or mrp > 500000):
            mrp = price
            
        # Rating & Review Count (Strictly inside true product review container)
        rating = 0.0
        review_count = 0
        
        acr = tree.css_first("#averageCustomerReviews, #acrPopover, #acrCustomerReviewLink")
        if acr:
            r_node = acr.css_first("span.a-icon-alt, i.a-icon-star span.a-icon-alt, span.a-size-base.a-color-base")
            if r_node:
                r_match = re.search(r'([\d.]+)', r_node.text(strip=True))
                if r_match:
                    try:
                        rating = float(r_match.group(1))
                    except Exception:
                        pass
            rc_node = acr.css_first("#acrCustomerReviewText, span[data-hook='total-review-count']")
            if rc_node:
                rc_match = re.search(r'([\d,]+)', rc_node.text(strip=True))
                if rc_match:
                    try:
                        review_count = int(rc_match.group(1).replace(',', ''))
                    except Exception:
                        pass
        else:
            # Check bottom review summary
            r_bottom = tree.css_first("span[data-hook='rating-out-of-text']")
            if r_bottom:
                r_match = re.search(r'([\d.]+)', r_bottom.text(strip=True))
                if r_match:
                    try:
                        rating = float(r_match.group(1))
                    except Exception:
                        pass
            
        # Image
        img_node = tree.css_first("#landingImage") or tree.css_first("#imgBlkFront")
        image_url = img_node.attributes.get("src") if img_node else ""
        
        # In stock: Check availability block, outOfStock block, and price validity
        in_stock = True
        avail_node = tree.css_first("#availability, #outOfStock, #buybox, #deliveryBlockMessage")
        avail_text = avail_node.text().lower() if avail_node else ""
        if any(msg in avail_text for msg in [
            "currently unavailable",
            "we don't know when or if this item will be back in stock",
            "temporarily out of stock",
            "out of stock",
            "item is unavailable"
        ]):
            in_stock = False
        elif tree.css_first("#outOfStock"):
            in_stock = False
        elif price <= 0:
            in_stock = False
        
        # Renewed (check title/byline only, never entire page HTML footer/ads)
        t_low = title.lower()
        is_renewed = any(k in t_low for k in ("(renewed)", "refurbished", "reconditioned")) or t_low.startswith("renewed ")
        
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
            "is_renewed": is_renewed,
            "affiliate_url": affiliate_url
        }

    async def _do_scrape_listing(self, url: str) -> list[dict]:
        async with AsyncSession(impersonate="chrome", headers={"User-Agent": get_random_ua()}) as s:
            r = await s.get(url, timeout=config.SCRAPER_TIMEOUT)
            
        tree = HTMLParser(r.text)
        products = []
        seen = set()
        
        for a in tree.css("a"):
            href = a.attributes.get("href", "")
            if not href:
                continue
            match = re.search(r'/dp/([A-Z0-9]{10})', href)
            if match:
                asin = match.group(1)
                if asin not in seen:
                    seen.add(asin)
                    p_url = f"https://www.amazon.in/dp/{asin}"
                    title = clean_title(a.text())
                    products.append({
                        "platform_id": asin,
                        "product_url": p_url,
                        "title": title
                    })
        return products
