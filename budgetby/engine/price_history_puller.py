"""
BudgetBy — Unified Multi-Store Real-Time Price History Puller
Covers: Amazon, Flipkart, Myntra, Ajio, Nykaa
Reliable, 100% Free, Zero Fake Data, Automated Seeding & Brand-New Product Detection.
"""

import asyncio
import datetime
import logging
import re
import time
import urllib.parse
from typing import Dict, Any, List, Optional
from curl_cffi.requests import AsyncSession

logger = logging.getLogger("budgetby.engine.price_history_puller")
_pricediff_cooldown_until: float = 0.0
_loop_sessions: Dict[int, AsyncSession] = {}


def _get_shared_session() -> AsyncSession:
    """Reuse a persistent curl_cffi AsyncSession per event loop to avoid repeated TLS handshakes."""
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    sess = _loop_sessions.get(loop_id)
    if sess is None:
        if len(_loop_sessions) > 4:
            _loop_sessions.clear()
        sess = AsyncSession(impersonate="chrome120")
        _loop_sessions[loop_id] = sess
    return sess

# Regex patterns for extracting canonical product identifiers
RE_AMAZON_ASIN = re.compile(r'/(?:dp|gp/product)/([A-Z0-9]{10})', re.IGNORECASE)
RE_FLIPKART_PID = re.compile(r'pid=([a-zA-Z0-9]+)', re.IGNORECASE)
RE_FLIPKART_FSN = re.compile(r'/p/([^/?]+)', re.IGNORECASE)
RE_MYNTRA_ID = re.compile(r'/(\d{5,12})(?:/buy|\?|$)', re.IGNORECASE)
RE_AJIO_CODE = re.compile(r'/p/(\d{10,15})', re.IGNORECASE)
RE_AJIO_SLUG_PID = re.compile(r'/p/(\d{7,12}_[a-z0-9]+)', re.IGNORECASE)
RE_AJIO_IMG_COLOR = re.compile(r'-(\d{7,10})-([a-z0-9]+)-', re.IGNORECASE)
RE_NYKAA_ID = re.compile(r'/p/(\d+)', re.IGNORECASE)

FLIPSHOPE_HEADERS = {
    "Origin": "https://flipshope.com",
    "Referer": "https://flipshope.com/price-history-tracker",
    "Accept": "application/json, text/plain, */*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
}
_AJIO_NON_COLOR_TOKENS = {"model", "outfit", "swatch", "product", "1117wx1400h", "473wx593h"}
_KEEPA_EMPTY_PNG_MAX_BYTES = 6500


def canonicalize_product_url(url: str, platform: str) -> str:
    """Extract clean canonical URL for product trackers."""
    if not url:
        return ""
    p = (platform or "").lower()
    
    if "amazon" in p or "amazon.in" in url:
        m = RE_AMAZON_ASIN.search(url)
        if m:
            return f"https://www.amazon.in/dp/{m.group(1)}"
    elif "flipkart" in p or "flipkart.com" in url:
        m_pid = RE_FLIPKART_PID.search(url)
        if m_pid:
            return f"https://www.flipkart.com/product/p/itm?pid={m_pid.group(1)}"
        m_fsn = RE_FLIPKART_FSN.search(url)
        if m_fsn:
            return f"https://www.flipkart.com/p/{m_fsn.group(1)}"
    elif "myntra" in p or "myntra.com" in url:
        m = RE_MYNTRA_ID.search(url)
        if m:
            return f"https://www.myntra.com/{m.group(1)}"
    elif "ajio" in p or "ajio.com" in url:
        m = RE_AJIO_CODE.search(url)
        if m:
            return f"https://www.ajio.com/p/{m.group(1)}"
            
    return url.split("?")[0] if "?" in url else url


async def fetch_from_pricediff(session: AsyncSession, url: str) -> Optional[Dict[str, Any]]:
    """
    Fetch price history and metadata from pricediff.in (Free multi-store tracker).
    Supports: Amazon, Flipkart, Myntra, Ajio.
    Honors 429 cooldowns cleanly without hammering; retries once only on 5xx/timeout.
    """
    global _pricediff_cooldown_until
    if time.monotonic() < _pricediff_cooldown_until:
        return None

    api_url = f"https://pricediff.in/api/products/lookup/?url={urllib.parse.quote(url)}"
    headers = {
        "Referer": "https://pricediff.in/",
        "Origin": "https://pricediff.in",
        "Accept": "application/json, text/plain, */*",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    for attempt in range(2):
        try:
            r = await session.get(api_url, headers=headers, timeout=5.5)
            if r.status_code == 200:
                data = r.json()
                prod = data.get("product") or {}
                history_raw = data.get("price_history") or []

                clean_history = []
                for item in history_raw:
                    try:
                        price_val = float(item.get("price", 0))
                        checked_at = item.get("checked_at", "")
                        if price_val > 0 and checked_at:
                            date_str = str(checked_at).split("T")[0].split()[0]
                            clean_history.append({"date": date_str, "price": price_val})
                    except Exception:
                        continue

                # Deduplicate by date (keep minimum price for each day)
                day_map = {}
                for pt in clean_history:
                    d = pt["date"]
                    if d not in day_map or pt["price"] < day_map[d]["price"]:
                        day_map[d] = pt
                sorted_history = sorted(day_map.values(), key=lambda x: x["date"])

                lowest = float(prod.get("lowest_price")) if prod.get("lowest_price") else None
                mrp = float(prod.get("mrp")) if prod.get("mrp") else None
                ext_price = float(prod.get("price") or 0) or None
                ext_title = str(prod.get("name") or prod.get("title") or "").strip()
                ext_img = str(prod.get("image") or prod.get("img") or "").strip()

                return {
                    "source": "pricediff",
                    "points": sorted_history,
                    "lowest_price": lowest,
                    "mrp": mrp,
                    "title": ext_title,
                    "image_url": ext_img,
                    "current_price": ext_price,
                    "is_brand_new": len(sorted_history) <= 1
                }
            if r.status_code == 429:
                m_wait = re.search(r'(\d+)\s*seconds?', r.text or "", re.IGNORECASE)
                wait_s = min(600, max(30, int(m_wait.group(1)) if m_wait else 180))
                _pricediff_cooldown_until = time.monotonic() + wait_s
                logger.warning(f"pricediff.in throttled (429); cooling down for {wait_s}s")
                return None
            if r.status_code in (502, 503, 504) and attempt == 0:
                await asyncio.sleep(0.4)
                continue
            return None
        except Exception as e:
            logger.debug(f"pricediff lookup failed for {url} (attempt {attempt + 1}): {e}")
            if attempt == 0:
                await asyncio.sleep(0.35)
                continue
    return None


async def resolve_flipkart_pid_url(session: AsyncSession, raw_url: str, clean_url: str) -> str:
    """Resolve missing Flipkart ?pid= from /p/<fsn> product page for reliable pricehistory.app lookup."""
    if not clean_url or "pid=" in clean_url.lower():
        return clean_url
    m_fsn = RE_FLIPKART_FSN.search(raw_url or clean_url)
    fsn = m_fsn.group(1) if m_fsn else None
    target = (raw_url or clean_url).split("?")[0]
    try:
        r = await session.get(target, timeout=4.5, allow_redirects=True)
        if r.status_code == 200 and r.text:
            if fsn:
                m_exact = re.search(rf'{re.escape(fsn)}\?pid=([A-Z0-9]{{10,20}})', r.text, re.IGNORECASE)
                if m_exact:
                    return f"https://www.flipkart.com/product/p/itm?pid={m_exact.group(1)}"
            m_prod = re.search(r'"productId":"([A-Z0-9]{10,20})"', r.text)
            if m_prod:
                return f"https://www.flipkart.com/product/p/itm?pid={m_prod.group(1)}"
    except Exception as e:
        logger.debug(f"Flipkart PID resolution failed for {target}: {e}")
    return clean_url


async def fetch_from_pricehistory_app(session: AsyncSession, url: str) -> Optional[Dict[str, Any]]:
    """
    Fetch deep multi-year price history from pricehistory.app.
    Supports: Amazon India and Flipkart.
    """
    try:
        r1 = await session.post("https://pricehistory.app/api/search", json={"url": url}, timeout=4.5)
        if r1.status_code == 200:
            d1 = r1.json()
            # Explicit signal for brand new / unindexed product
            if d1.get("status") is False and "Product Added to Track" in d1.get("message", ""):
                return {
                    "source": "pricehistory_app",
                    "points": [],
                    "is_brand_new": True,
                    "message": d1.get("message")
                }
            
            if d1.get("status") and d1.get("code"):
                code = d1["code"]
                p_url = f"https://pricehistory.app/p/{code}"
                pr = await session.get(p_url, timeout=4.5)
                
                m_token = re.search(r'FetchHeaders\.append\(["\']token["\'],\s*["\']([^"\']+)["\']\)', pr.text)
                m_page = re.search(r'FetchHeaders\.append\(["\']page["\'],\s*["\']([^"\']+)["\']\)', pr.text)
                
                if m_token and m_page:
                    page_id = m_page.group(1)
                    token = m_token.group(1)
                    
                    r3 = await session.post(
                        f"https://pricehistory.app/api/price/{page_id}",
                        headers={
                            "Content-Type": "application/json",
                            "page": page_id,
                            "token": token,
                            "Referer": p_url,
                            "Origin": "https://pricehistory.app"
                        },
                        timeout=4.5
                    )
                    if r3.status_code == 200:
                        data = r3.json()
                        raw_pts = data.get("History", {}).get("Price", [])
                        
                        clean_history = []
                        for pt in raw_pts:
                            try:
                                p_val = float(pt.get("y", 0))
                                x_dt = pt.get("x", "")
                                if p_val > 0 and x_dt:
                                    date_str = str(x_dt).split("T")[0].split()[0]
                                    clean_history.append({"date": date_str, "price": p_val})
                            except Exception:
                                continue
                                
                        day_map = {}
                        for pt in clean_history:
                            d = pt["date"]
                            if d not in day_map or pt["price"] < day_map[d]["price"]:
                                day_map[d] = pt
                        sorted_history = sorted(day_map.values(), key=lambda x: x["date"])
                        
                        min_p = float(data.get("Price", {}).get("MinPrice") or 0) or None
                        mrp = float(data.get("Price", {}).get("MRP") or 0) or None
                        
                        return {
                            "source": "pricehistory_app",
                            "points": sorted_history,
                            "lowest_price": min_p,
                            "mrp": mrp,
                            "is_brand_new": len(sorted_history) <= 1
                        }
    except Exception as e:
        logger.debug(f"pricehistory.app fetch failed for {url}: {e}")
    return None


def _extract_ajio_color_pid(img_url: str) -> Optional[str]:
    """Derive Flipshope Ajio '<base9>_<color>' PID from an Ajio CDN asset filename."""
    if not img_url:
        return None
    for m in RE_AJIO_IMG_COLOR.finditer(img_url):
        color = m.group(2).lower()
        if color not in _AJIO_NON_COLOR_TOKENS and not color.endswith(("wx1400h", "wx593h")):
            return f"{m.group(1)}_{color}"
    return None


async def _resolve_flipshope_sid_pid(
    session: AsyncSession,
    url: str,
    platform: str,
    image_url: str = "",
) -> Optional[tuple]:
    """Resolve (sid, pid) tuple for Flipshope without unnecessary roundtrips."""
    plat = (platform or "").lower()
    if "amazon" in plat or "amazon.in" in url:
        m = RE_AMAZON_ASIN.search(url)
        if m:
            return (2, m.group(1).upper())
    elif "flipkart" in plat or "flipkart.com" in url:
        m = RE_FLIPKART_PID.search(url)
        if m:
            return (1, m.group(1))
    elif "myntra" in plat or "myntra.com" in url:
        m = RE_MYNTRA_ID.search(url)
        if m:
            return (7, m.group(1))
    elif "nykaa" in plat or "nykaa.com" in url:
        m = RE_NYKAA_ID.search(url)
        if m:
            return (8, m.group(1))
    elif "ajio" in plat or "ajio.com" in url:
        m_slug = RE_AJIO_SLUG_PID.search(url)
        if m_slug:
            return (9, m_slug.group(1).lower())
        derived = _extract_ajio_color_pid(image_url)
        if derived:
            return (9, derived)
        m_code = RE_AJIO_CODE.search(url)
        if m_code:
            try:
                r_det = await session.post(
                    "https://flipshope.com/api/prices/getproductdetails",
                    json={"sid": 9, "pid": m_code.group(1)},
                    headers=FLIPSHOPE_HEADERS,
                    timeout=5.0,
                )
                if r_det.status_code == 200:
                    det_img = ((r_det.json().get("data") or {}).get("imgurl")) or ""
                    derived = _extract_ajio_color_pid(det_img)
                    if derived:
                        return (9, derived)
            except Exception as e:
                logger.debug(f"Ajio getproductdetails slug resolution failed: {e}")

    # Fallback: Flipshope URL resolver endpoint
    try:
        r_sid = await session.post(
            "https://flipshope.com/api/prices/getsidpid",
            json={"link": url},
            headers=FLIPSHOPE_HEADERS,
            timeout=5.0,
        )
        if r_sid.status_code == 200:
            items = r_sid.json().get("data") or []
            if isinstance(items, list) and items and items[0].get("sid") and items[0].get("pid"):
                return (items[0]["sid"], items[0]["pid"])
    except Exception as e:
        logger.debug(f"Flipshope getsidpid failed for {url}: {e}")
    return None


async def fetch_from_flipshope(
    session: AsyncSession,
    url: str,
    platform: str = "",
    image_url: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Fetch multi-month/multi-year price history from Flipshope across all 5 stores
    (Amazon sid=2, Flipkart sid=1, Myntra sid=7, Nykaa sid=8, Ajio sid=9).
    """
    try:
        sid_pid = await _resolve_flipshope_sid_pid(session, url, platform, image_url=image_url)
        if not sid_pid:
            return None
        sid, pid = sid_pid

        r = await session.post(
            "https://flipshope.com/api/prices/getproductweb",
            json={"sid": sid, "pid": pid},
            headers=FLIPSHOPE_HEADERS,
            timeout=6.0,
        )
        if r.status_code != 200:
            return None

        payload = r.json()
        gd = payload.get("graphData") or []
        raw_pts = gd[0].get("graph_data", []) if isinstance(gd, list) and gd and isinstance(gd[0], dict) else []
        if not raw_pts:
            return None

        day_map: Dict[str, Dict[str, Any]] = {}
        for pt in raw_pts:
            try:
                p_val = float(pt.get("min_price") or pt.get("max_price") or 0)
                t_raw = pt.get("time") or ""
                if 0 < p_val < 10_000_000 and t_raw:
                    date_str = str(t_raw).split("T")[0].split()[0]
                    if date_str not in day_map or p_val < day_map[date_str]["price"]:
                        day_map[date_str] = {"date": date_str, "price": p_val}
            except Exception:
                continue

        if not day_map:
            return None

        sorted_history = sorted(day_map.values(), key=lambda x: x["date"])
        lowest = min(pt["price"] for pt in sorted_history)

        return {
            "source": "flipshope",
            "points": sorted_history,
            "lowest_price": lowest,
            "mrp": None,
            "is_brand_new": len(sorted_history) <= 1,
        }
    except Exception as e:
        logger.debug(f"Flipshope fetch failed for {url}: {e}")
    return None


async def fetch_amazon_keepa_png_bytes(asin: str, session: Optional[AsyncSession] = None) -> Optional[bytes]:
    """
    Fetch Keepa's public verified 365-day India price graph PNG for an Amazon ASIN.
    Returns None if Keepa only returns its empty placeholder image (<= 6500 bytes).
    """
    clean_asin = (asin or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}", clean_asin):
        return None
    keepa_url = (
        f"https://graph.keepa.com/pricehistory.png"
        f"?asin={clean_asin}&domain=10&range=365&salesrank=0&amazon=1&new=1&used=0"
    )
    try:
        if session is not None:
            r = await session.get(keepa_url, timeout=5.5)
        else:
            async with AsyncSession(impersonate="chrome120") as own_session:
                r = await own_session.get(keepa_url, timeout=5.5)
        ctype = (r.headers.get("content-type") or "").lower()
        if r.status_code == 200 and "image/png" in ctype and len(r.content) > _KEEPA_EMPTY_PNG_MAX_BYTES:
            return r.content
    except Exception as e:
        logger.debug(f"Keepa PNG fetch failed for {clean_asin}: {e}")
    return None


async def fetch_external_product_metadata(
    url: str,
    platform: str = "",
    image_url: str = "",
) -> Optional[Dict[str, Any]]:
    """
    Fallback product metadata lookup via Flipshope/pricediff when direct store scraping
    hits WAF/403 from datacenter IPs. Never fabricates data.
    """
    if not url:
        return None
    try:
        session = _get_shared_session()
        sid_pid = await _resolve_flipshope_sid_pid(session, url, platform, image_url=image_url)
        if sid_pid:
            sid, pid = sid_pid
            try:
                r = await session.post(
                    "https://flipshope.com/api/prices/getproductdetails",
                    json={"sid": sid, "pid": pid},
                    headers=FLIPSHOPE_HEADERS,
                    timeout=5.0,
                )
                if r.status_code == 200:
                    data = (r.json() or {}).get("data") or {}
                    title = str(data.get("title") or data.get("name") or "").strip()
                    cp = float(data.get("price") or data.get("saleprice") or data.get("current_price") or 0)
                    mrp = float(data.get("mrp") or data.get("actual_price") or cp or 0)
                    img = str(data.get("imgurl") or data.get("image") or "").strip()
                    rating = float(data.get("rating") or 0)
                    rc_val = int(data.get("rating_count") or data.get("review_count") or 0)
                    stock_raw = data.get("stock")
                    in_stock_val = bool(int(stock_raw)) if stock_raw is not None else True
                    if title and cp > 0:
                        if mrp < cp or mrp > 15.0 * cp or mrp > 500000:
                            mrp = cp
                        return {
                            "title": title,
                            "current_price": cp,
                            "mrp": mrp,
                            "image_url": img,
                            "rating": rating if 1.0 <= rating <= 5.0 else 0.0,
                            "review_count": rc_val if rc_val > 0 else 0,
                            "in_stock": in_stock_val,
                            "source": "flipshope_meta",
                        }
            except Exception as e:
                logger.debug(f"Flipshope metadata fetch failed for {url}: {e}")

        diff_res = await fetch_from_pricediff(session, canonicalize_product_url(url, platform) or url)
        if isinstance(diff_res, dict) and diff_res.get("title"):
            pts = diff_res.get("points") or []
            cp = float(diff_res.get("current_price") or (pts[-1]["price"] if pts else 0) or 0)
            mrp = float(diff_res.get("mrp") or cp or 0)
            if cp > 0:
                if mrp < cp or mrp > 15.0 * cp or mrp > 500000:
                    mrp = cp
                return {
                    "title": diff_res["title"],
                    "current_price": cp,
                    "mrp": mrp,
                    "image_url": diff_res.get("image_url") or "",
                    "rating": 0.0,
                    "review_count": 0,
                    "in_stock": True,
                    "source": "pricediff_meta",
                }
    except Exception as e:
        logger.debug(f"External product metadata lookup failed for {url}: {e}")
    return None


def _pick_richest_result(*candidates: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Select the candidate tracker payload with the most distinct daily points."""
    best: Optional[Dict[str, Any]] = None
    best_count = -1
    for cand in candidates:
        if not cand:
            continue
        pts = cand.get("points") or []
        cnt = len(pts)
        if cnt > best_count:
            best = cand
            best_count = cnt
        elif cnt == 0 and best is None:
            best = cand
    return best


async def pull_and_sync_price_history(
    product_id: int,
    product_url: str,
    platform: str,
    current_price: float,
    created_at: Optional[datetime.datetime] = None,
    db_execute_func = None,
    image_url: str = "",
) -> Dict[str, Any]:
    """
    Unified multi-store price history orchestrator across Amazon, Flipkart, Myntra, Ajio, Nykaa:
    1. Queries free public trackers (pricehistory.app, Flipshope, pricediff.in) concurrently where appropriate.
    2. Falls back to Keepa verified 365-day PNG for Amazon SKUs lacking >= 2 JSON points.
    3. Detects brand-new products truthfully without synthetic data.
    4. Optionally seeds dense history into Supabase `daily_prices` if db_execute_func is provided.
    """
    clean_url = canonicalize_product_url(product_url, platform)
    plat = (platform or "").lower()

    # 1. Check if product is brand new based on creation date & catalog status
    now = datetime.datetime.now(datetime.timezone.utc)
    is_recent_creation = False
    if created_at:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=datetime.timezone.utc)
        is_recent_creation = (now - created_at).total_seconds() < (14 * 86400)  # within 14 days

    result_points: List[Dict[str, Any]] = []
    lowest_observed: Optional[float] = None
    mrp_observed: Optional[float] = None
    is_brand_new: bool = False
    source_used: str = "local"
    keepa_graph_url: Optional[str] = None
    best_title: str = ""
    best_image: str = ""

    if clean_url:
        try:
            session = _get_shared_session()
            best: Optional[Dict[str, Any]] = None

            if "amazon" in plat or "flipkart" in plat:
                lookup_url = clean_url
                if "flipkart" in plat and "pid=" not in lookup_url.lower():
                    lookup_url = await resolve_flipkart_pid_url(session, product_url, lookup_url)

                ph_res, fs_res = await asyncio.gather(
                    fetch_from_pricehistory_app(session, lookup_url),
                    fetch_from_flipshope(session, lookup_url, plat, image_url=image_url),
                    return_exceptions=True,
                )
                ph_res = ph_res if isinstance(ph_res, dict) else None
                fs_res = fs_res if isinstance(fs_res, dict) else None
                best = _pick_richest_result(ph_res, fs_res)

                if not best or len(best.get("points", [])) <= 1:
                    diff_res = await fetch_from_pricediff(session, lookup_url)
                    best = _pick_richest_result(best, diff_res)

                if "amazon" in plat and len((best or {}).get("points", [])) <= 1:
                    m_asin = RE_AMAZON_ASIN.search(lookup_url)
                    if m_asin:
                        png_bytes = await fetch_amazon_keepa_png_bytes(m_asin.group(1), session=session)
                        if png_bytes:
                            keepa_graph_url = f"/api/public/amazon-keepa-graph/{m_asin.group(1).upper()}"
                            source_used = "keepa"

            elif "myntra" in plat or "ajio" in plat:
                fs_res = await fetch_from_flipshope(session, product_url or clean_url, plat, image_url=image_url)
                best = fs_res
                if not best or len(best.get("points", [])) <= 1:
                    diff_res = await fetch_from_pricediff(session, clean_url)
                    best = _pick_richest_result(best, diff_res)

            elif "nykaa" in plat:
                best = await fetch_from_flipshope(session, product_url or clean_url, plat, image_url=image_url)

            if best:
                result_points = best.get("points", [])
                lowest_observed = best.get("lowest_price")
                mrp_observed = best.get("mrp")
                best_title = best.get("title") or ""
                best_image = best.get("image_url") or ""
                if not keepa_graph_url:
                    source_used = best.get("source", "external")
                if best.get("is_brand_new") and is_recent_creation:
                    is_brand_new = True
        except Exception as e:
            _loop_sessions.pop(id(asyncio.get_running_loop()), None)
            logger.warning(f"Error fetching external price history for product {product_id}: {e}")

    # Append today's verified live price if external tracker returned >= 1 point
    # and the latest point is from an earlier date or differs from live price.
    today_str = datetime.date.today().isoformat()
    if len(result_points) >= 1 and current_price > 0:
        last_pt = result_points[-1]
        if last_pt.get("date") != today_str or abs(float(last_pt.get("price", 0)) - current_price) >= 1.0:
            result_points.append({"date": "Current", "price": current_price})

    if current_price > 0:
        if lowest_observed and lowest_observed > 0:
            lowest_observed = min(float(lowest_observed), current_price)
        elif result_points:
            lowest_observed = current_price

    # Fallback brand new check: If no historical records exist and product was added within 14 days
    has_chart = len(result_points) >= 2 or bool(keepa_graph_url)
    if not has_chart and is_recent_creation:
        is_brand_new = True

    # 2. Asynchronously seed retrieved points into Supabase `daily_prices` so future loads are instant
    if len(result_points) >= 2 and db_execute_func and product_id > 0:
        asyncio.create_task(
            _seed_daily_prices(product_id, result_points, lowest_observed, current_price, db_execute_func)
        )

    return {
        "status": "success",
        "product_id": product_id,
        "points": result_points,
        "count": len(result_points),
        "has_dense_history": has_chart,
        "is_brand_new": is_brand_new and not has_chart,
        "lowest_price": lowest_observed,
        "mrp": mrp_observed,
        "title": best_title,
        "image_url": best_image,
        "keepa_graph_url": keepa_graph_url,
        "source": source_used,
    }


async def _seed_daily_prices(
    product_id: int,
    points: List[Dict[str, Any]],
    lowest_observed: Optional[float],
    current_price: float,
    db_execute_func
):
    """Background task to seed historical points into daily_prices and update products statistics."""
    try:
        from budgetby import database
        
        # Batch insert recent observations in one roundtrip using executemany (up to 180 points)
        recent_points = points[-180:]
        records = []
        for pt in recent_points:
            d_str = pt["date"]
            p_val = pt["price"]
            try:
                d_obj = datetime.date.fromisoformat(d_str.split()[0].split("T")[0])
                records.append((product_id, d_obj, p_val, p_val))
            except Exception:
                continue

        if records:
            pool = database.get_pool()
            async with pool.acquire() as conn:
                await conn.executemany("""
                    INSERT INTO daily_prices (product_id, date, min_price, close_price)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (product_id, date) DO UPDATE
                    SET min_price = LEAST(daily_prices.min_price, EXCLUDED.min_price),
                        close_price = EXCLUDED.close_price;
                """, records)

        # Calculate lowest price across all points
        all_prices = [p["price"] for p in points if p.get("price")]
        if current_price:
            all_prices.append(current_price)
        calc_atl = min(all_prices) if all_prices else current_price
        
        # Calculate 30-day lowest
        cutoff_30d = (datetime.date.today() - datetime.timedelta(days=30)).isoformat()
        prices_30d = [p["price"] for p in points if p.get("date", "") >= cutoff_30d]
        if current_price:
            prices_30d.append(current_price)
        calc_30d = min(prices_30d) if prices_30d else calc_atl

        await database.execute("""
            UPDATE products
            SET all_time_low = LEAST(COALESCE(all_time_low, $2), $2),
                min_30d = LEAST(COALESCE(min_30d, $3), $3)
            WHERE id = $1;
        """, product_id, calc_atl, calc_30d)

        # Invalidate RAM cache
        try:
            from budgetby.dashboard.app import ram_cache
            await ram_cache.delete(f"deal_detail:{product_id}")
            await ram_cache.delete(f"ssr_html:deal_detail:{product_id}")
            await ram_cache.delete(f"ssr:deal_detail:{product_id}")
        except Exception as e:
            logger.debug(f"Cache invalidation note: {e}")
        logger.info(f"Successfully seeded {len(recent_points)} history points for product {product_id}")
    except Exception as e:
        logger.error(f"Error seeding daily_prices for product {product_id}: {e}")
