"""
BudgetBy — Dashboard Search & URL Resolution Helpers
"""
import ipaddress
import re
import socket
from urllib.parse import parse_qs, urljoin, urlparse
from budgetby import config
from budgetby.utils import is_monetized_affiliate_url

KNOWN_PLATFORMS = {'amazon', 'flipkart', 'myntra', 'ajio', 'nykaa'}
ACCESSORY_WORDS = {
    'case', 'cover', 'glass', 'strap', 'cable', 'charger', 'adapter',
    'sleeve', 'bag', 'backpack', 'pouch', 'guard', 'protector', 'skin',
    'stand', 'mount', 'holder', 'cleaner', 'cooling pad', 'mouse pad'
}

def parse_search_query(raw_query: str) -> dict:
    """
    Parses natural language search queries:
    - Extracts platform names (e.g. 'puma shoes amazon' -> platform='amazon', keywords=['puma', 'shoes'])
    - Extracts price constraints (e.g. 'under 500', 'below 1000', '500 to 1000', 'above 1500')
    - Cleans noise words and extracts search tokens
    - Detects if user specifically intends to search for accessories
    """
    query = raw_query.strip().lower()
    target_platform = None
    max_price = None
    min_price = None

    # Normalize t-shirt variants
    query = re.sub(r'\bt[\s\-]+shirt\b', 'tshirt', query)

    # 1. Platform extraction
    for plat in KNOWN_PLATFORMS:
        pattern = rf'\b(?:on|from|in|at)?\s*{plat}\b'
        if re.search(pattern, query):
            target_platform = plat
            query = re.sub(pattern, ' ', query)
            break

    # 2. Price range: "500 to 1000", "between 500 and 1000"
    range_match = re.search(r'\b(?:between\s+)?(\d+)\s*(?:to|-|and)\s*(\d+)\b', query)
    if range_match:
        val1 = float(range_match.group(1))
        val2 = float(range_match.group(2))
        min_price = min(val1, val2)
        max_price = max(val1, val2)
        query = re.sub(r'\b(?:between\s+)?(\d+)\s*(?:to|-|and)\s*(\d+)\b', ' ', query)
    else:
        under_match = re.search(r'\b(?:under|below|less than|within|<=|<)\s*(?:rs\.?|inr|₹)?\s*(\d+)\b', query)
        if under_match:
            max_price = float(under_match.group(1))
            query = re.sub(r'\b(?:under|below|less than|within|<=|<)\s*(?:rs\.?|inr|₹)?\s*(\d+)\b', ' ', query)

        above_match = re.search(r'\b(?:above|over|more than|>=|>)\s*(?:rs\.?|inr|₹)?\s*(\d+)\b', query)
        if above_match:
            min_price = float(above_match.group(1))
            query = re.sub(r'\b(?:above|over|more than|>=|>)\s*(?:rs\.?|inr|₹)?\s*(\d+)\b', ' ', query)

    # 3. Clean tokens
    words = re.findall(r'\b[a-z0-9]{2,}\b', query)
    stop_words = {'for', 'with', 'and', 'the', 'best', 'good', 'cheap', 'buy', 'online', 'in', 'on', 'from', 'at', 'to', 'of', 'a', 'an', 'deal', 'deals', 'offer', 'offers', 'all', 'latest'}
    meaningful = [w for w in words if w not in stop_words]
    tokens = meaningful if meaningful else words

    is_accessory_query = any(w in raw_query.lower() for w in ACCESSORY_WORDS)

    return {
        'platform': target_platform,
        'max_price': max_price,
        'min_price': min_price,
        'tokens': tokens,
        'clean_query': " ".join(tokens),
        'is_accessory_query': is_accessory_query
    }

def build_token_regex_pattern(token: str, for_postgres: bool = True) -> str:
    """
    Builds a POSIX regular expression pattern with word boundaries and plural/possessive support.
    e.g.:
      'hat' -> r'\yhat(s|es|\'?s)?\y'
      'led' -> r'\yled(s|es|\'?s)?\y'
      'tshirt' -> r'\y(t[\s\-]?shirts?|tees?)\y'
      'lower' -> r'\ylower(s|es|\'?s)?\y'
    """
    t = token.strip().lower()
    if not t:
        return ""
    b = r"\y" if for_postgres else r"\b"

    # Common e-commerce apparel & gadget synonyms
    synonyms = {
        "tshirt": f"{b}(t[\\s\\-]?shirts?|tees?){b}",
        "tshirts": f"{b}(t[\\s\\-]?shirts?|tees?){b}",
        "t-shirt": f"{b}(t[\\s\\-]?shirts?|tees?){b}",
        "tee": f"{b}(t[\\s\\-]?shirts?|tees?){b}",
        "earbud": f"{b}(earbuds?|tws|airbuds?|airdopes?){b}",
        "earbuds": f"{b}(earbuds?|tws|airbuds?|airdopes?){b}",
        "tws": f"{b}(earbuds?|tws|airbuds?|airdopes?){b}",
        "powerbank": f"{b}(power[\\s\\-]?banks?){b}",
        "smartwatch": f"{b}(smart[\\s\\-]?watch(es)?){b}",
        "men": f"{b}(men|man)(\'?s)?{b}",
        "mens": f"{b}(men|man)(\'?s)?{b}",
        "women": f"{b}(women|woman)(\'?s)?{b}",
        "womens": f"{b}(women|woman)(\'?s)?{b}",
    }
    if t in synonyms:
        return synonyms[t]

    # Handle plural roots (e.g. 'hats' -> 'hat', 'lowers' -> 'lower', 'boxes' -> 'box')
    if len(t) > 3 and t.endswith("ies"):
        base = t[:-3] + "y"
        esc = re.escape(base)
        return f"{b}({esc}|{re.escape(t)}){b}"
    elif len(t) > 4 and t.endswith("es") and not t.endswith("sses"):
        base = t[:-2]
        esc = re.escape(base)
        return f"{b}{esc}(es|s|'?s)?{b}"
    elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        base = t[:-1]
        esc = re.escape(base)
        return f"{b}{esc}(s|es|'?s)?{b}"
    else:
        esc = re.escape(t)
        return f"{b}{esc}(s|es|'?s)?{b}"

ALLOWED_REDIRECT_DOMAINS = (
    "amazon.in", "amazon.com", "amzn.to", "amzn.in",
    "flipkart.com", "dl.flipkart.com", "fktr.in",
    "myntra.com", "myntr.it",
    "ajio.com", "ajiio.in",
    "nykaa.com", "nykaa.ly", "clnk.in", "linksredirect.com", "ekaro.in"
)

def is_safe_redirect_url(url: str) -> bool:
    """Validates that destination URL belongs strictly to recognized merchant or affiliate domains."""
    if not url or not isinstance(url, str) or not url.startswith("http"):
        return False
    try:
        host = urlparse(url).netloc.lower().split(":")[0]
        if not host:
            return False
        return any(host == d or host.endswith("." + d) for d in ALLOWED_REDIRECT_DOMAINS)
    except Exception:
        return False

def resolve_deal_button_url(
    platform: str, 
    tg_raw_url: str | None, 
    affiliate_url: str | None, 
    product_url: str | None, 
    product_id: int | None = None
) -> str:
    """
    Guarantees all consumer storefront deals route shoppers through verified affiliate links:
    1. Amazon: Always attach the official associate tag.
    2. Non-Amazon (Flipkart, Myntra, Ajio, Nykaa):
       - If already converted to EarnKaro or Cuelinks, return that link.
       - If not yet converted and product_id is available, route through /api/deal/redirect/{product_id}.
       - Fallback: clean direct merchant URL.
    """
    plat = (platform or "").strip().lower()

    # 1. Amazon: Always use official associate tag
    if plat == "amazon":
        tag = getattr(config, "AMAZON_ASSOCIATE_TAG", "dealpulse21-21")
        target = product_url or affiliate_url or tg_raw_url or ""
        m = re.search(r'/(?:dp|gp/product|product)/([A-Z0-9]{10})', target)
        if m:
            return f"https://www.amazon.in/dp/{m.group(1)}?tag={tag}"
        if target:
            clean = re.sub(r'([?&])tag=[^&]*', '', target)
            sep = "&" if "?" in clean else "?"
            return f"{clean}{sep}tag={tag}"
        return target

    # 2. Non-Amazon: Strictly validate EarnKaro shortlink belongs to the item's platform
    _plat_domains = {
        "flipkart": ("fktr.in", "ekaro.in"),
        "myntra": ("myntr.it", "ekaro.in"),
        "ajio": ("ajiio.in", "ekaro.in"),
        "nykaa": ("ekaro.in",),
    }
    allowed_short = _plat_domains.get(plat, ("fktr.in", "myntr.it", "ajiio.in", "ekaro.in"))
    for candidate in (affiliate_url, tg_raw_url):
        if candidate and candidate.startswith("http"):
            c_low = candidate.lower()
            if any(dom in c_low for dom in allowed_short):
                return candidate

    # 3. If product_id is known, route through redirect endpoint so shoppers never see raw merchant domains
    if product_id:
        return f"/api/deal/redirect/{product_id}"

    # 4. Fallback: Always synthesize official EarnKaro affiliate link; NEVER return raw unmonetized link
    target = product_url or affiliate_url or ""
    if plat in ("flipkart", "myntra", "ajio", "nykaa"):
        from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
        return build_earnkaro_url_sync(target)
    return target


# ── Custom User URL Validation, Resolution & Canonical Extraction ───────────

STORE_HOST_TO_PLATFORM = {
    "amazon.in": "amazon",
    "flipkart.com": "flipkart",
    "myntra.com": "myntra",
    "ajio.com": "ajio",
    "nykaa.com": "nykaa",
}

SHORTLINK_HOST_SUFFIXES = (
    "amzn.in",
    "amzn.to",
    "dl.flipkart.com",
    "fktr.in",
    "myntr.it",
    "ajiio.in",
    "nykaa.page.link",
    "nykaa.ly",
    "clnk.in",
    "ekaro.in",
    "linksredirect.com",
)

_RAW_URL_REGEX = re.compile(r'https?://[^\s<>"\'\u200b]+', re.IGNORECASE)
_BARE_STORE_URL_REGEX = re.compile(
    r'\b((?:www\.|dl\.)?(?:amazon\.in|flipkart\.com|myntra\.com|ajio\.com|nykaa\.com|amzn\.in|amzn\.to|fktr\.in|myntr\.it|ajiio\.in|nykaa\.page\.link|nykaa\.ly|clnk\.in|ekaro\.in)/\S+)',
    re.IGNORECASE,
)


def extract_first_http_url(raw_text: str) -> str:
    """Extract the first store URL from user paste (supports share-sheet text or bare domains)."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    m = _RAW_URL_REGEX.search(text)
    if m:
        return m.group(0).rstrip(".,);!?")
    m_bare = _BARE_STORE_URL_REGEX.search(text)
    if m_bare:
        return "https://" + m_bare.group(1).rstrip(".,);!?")
    return text


def _is_forbidden_ip_or_local_host(host: str) -> bool:
    """Reject loopback, link-local, metadata, private IPs, and localhost hostnames."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return True
    if h in ("localhost", "localhost.localdomain") or h.endswith((".local", ".internal", ".localhost")):
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified or True
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(h, None)
        for info in infos:
            addr = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(addr.split("%")[0])
                if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified:
                    return True
            except ValueError:
                continue
    except OSError:
        # Offline or mock unit test hostnames that aren't IP literals remain allowed if allowlisted.
        pass
    return False


def _match_store_platform(host: str) -> str | None:
    h = (host or "").strip().lower().rstrip(".")
    for domain, plat in STORE_HOST_TO_PLATFORM.items():
        if h == domain or h.endswith("." + domain):
            return plat
    return None


def _is_shortlink_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    return any(h == d or h.endswith("." + d) for d in SHORTLINK_HOST_SUFFIXES)


def is_public_http_url(url: str) -> bool:
    """Validate scheme, absence of embedded credentials, and non-private target host."""
    if not url or not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False
        host = (parsed.hostname or "").lower()
        return not _is_forbidden_ip_or_local_host(host)
    except Exception:
        return False


def is_supported_store_input_url(url: str) -> bool:
    """Strict allowlist check: accepts only supported Indian stores or known shortlinks."""
    if not is_public_http_url(url):
        return False
    host = (urlparse(url).hostname or "").lower()
    return (_match_store_platform(host) is not None) or _is_shortlink_host(host)


def looks_like_store_url(raw_text: str) -> bool:
    """Detect whether navbar search input is a product URL (or URL embedded in share text)."""
    text = (raw_text or "").strip()
    if not text:
        return False
    if _RAW_URL_REGEX.search(text):
        return True
    if " " not in text and _BARE_STORE_URL_REGEX.search(text):
        return True
    return False


def detect_platform_and_id(url: str) -> tuple[str | None, str | None, str]:
    """
    Extract canonical (platform, platform_id, canonical_url) for supported store URLs.
    Returns (None, None, url) when host is not one of the 5 stores.
    """
    if not url:
        return (None, None, "")
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    plat = _match_store_platform(host)
    if not plat:
        return (None, None, url)

    if plat == "amazon":
        m = re.search(r'/(?:dp|gp/product|gp/aw/d|product)/([A-Z0-9]{10})', url, re.IGNORECASE)
        if m:
            asin = m.group(1).upper()
            return ("amazon", asin, f"https://www.amazon.in/dp/{asin}")
        return ("amazon", None, url.split("?")[0])

    if plat == "flipkart":
        qs = parse_qs(parsed.query or "")
        pid_vals = qs.get("pid") or qs.get("PID")
        pid = pid_vals[0].strip() if pid_vals and pid_vals[0].strip() else None
        if pid:
            clean_path = (parsed.path or "/product/p/itm").rstrip("/")
            if not clean_path or clean_path == "/":
                clean_path = "/product/p/itm"
            return ("flipkart", pid, f"https://www.flipkart.com{clean_path}?pid={pid}")
        m_fsn = re.search(r'/p/([^/?#]+)', parsed.path or "", re.IGNORECASE)
        fsn = m_fsn.group(1).strip() if m_fsn else None
        return ("flipkart", fsn, f"https://www.flipkart.com{parsed.path}" if parsed.path else url.split("?")[0])

    if plat == "myntra":
        m = re.search(r'/(\d{5,12})(?:/buy|/|\?|$)', url, re.IGNORECASE)
        pid = m.group(1) if m else None
        return ("myntra", pid, url.split("?")[0])

    if plat == "ajio":
        m = re.search(r'/p/([A-Za-z0-9_]+)', url, re.IGNORECASE)
        code = m.group(1) if m else None
        canon = f"https://www.ajio.com/p/{code}" if code else url.split("?")[0]
        return ("ajio", code, canon)

    if plat == "nykaa":
        m = re.search(r'/p/(\d+)', url, re.IGNORECASE)
        pid = m.group(1) if m else None
        return ("nykaa", pid, url.split("?")[0])

    return (None, None, url)


async def resolve_store_product_url(raw_input: str) -> dict:
    """
    SSRF-safe store URL validator and shortlink resolver.
    1. Rejects non-HTTP, private/loopback/metadata IPs, and unsupported domains before any request.
    2. Safely expands store/affiliate shortlinks hop-by-hop with pre-flight SSRF validation.
    3. Extracts canonical platform, platform_id, and clean merchant URL.
    """
    extracted = extract_first_http_url(raw_input)
    if not extracted or not extracted.startswith(("http://", "https://")):
        return {
            "ok": False,
            "error": "Please paste a valid product link starting with https:// from Amazon, Flipkart, Myntra, Ajio, or Nykaa.",
        }

    if not is_supported_store_input_url(extracted):
        return {
            "ok": False,
            "error": "Only product links from Amazon.in, Flipkart, Myntra, Ajio, Nykaa (or their shortlinks like amzn.in, fktr.in, myntr.it, ajiio.in, clnk.in) are supported.",
        }

    current_url = extracted
    host = (urlparse(current_url).hostname or "").lower()
    plat, pid, canonical = detect_platform_and_id(current_url)

    needs_expand = (
        _is_shortlink_host(host)
        or plat is None
        or not pid
        or (plat == "flipkart" and "pid=" not in current_url.lower())
    )

    if needs_expand:
        try:
            from curl_cffi.requests import AsyncSession
            async with AsyncSession(impersonate="chrome120", timeout=8.0) as session:
                for _ in range(7):
                    if not is_public_http_url(current_url):
                        return {"ok": False, "error": "Blocked unsafe redirect destination."}
                    r = await session.get(current_url, allow_redirects=False)
                    if r.status_code in (301, 302, 303, 307, 308):
                        loc = r.headers.get("location") or r.headers.get("Location") or ""
                        if not loc:
                            break
                        next_url = urljoin(current_url, loc.strip())
                        if not is_public_http_url(next_url):
                            return {"ok": False, "error": "Blocked unsafe redirect target."}
                        current_url = next_url
                        next_host = (urlparse(current_url).hostname or "").lower()
                        if _match_store_platform(next_host):
                            # Check one more hop only if Flipkart link still lacks pid= or Amazon short path
                            p2, id2, _ = detect_platform_and_id(current_url)
                            if p2 and id2 and not (p2 == "flipkart" and "pid=" not in current_url.lower()):
                                break
                        continue
                    # Follow JS/meta refresh on amzn/fktr interstitials if no HTTP 3xx header
                    if r.status_code == 200 and r.text and _is_shortlink_host((urlparse(current_url).hostname or "").lower()):
                        m_refresh = re.search(
                            r'(?:http-equiv=["\']refresh["\'][^>]+url=|window\.location(?:\.href)?\s*=\s*["\'])(https?://[^"\'\s>]+)',
                            r.text,
                            re.IGNORECASE,
                        )
                        if m_refresh and is_public_http_url(m_refresh.group(1)):
                            current_url = m_refresh.group(1)
                            continue
                    break

                # For Flipkart /p/<fsn> URLs still missing ?pid=, resolve PID via HTML/puller helper
                p_chk, _, canon_chk = detect_platform_and_id(current_url)
                if p_chk == "flipkart" and "pid=" not in current_url.lower():
                    from budgetby.engine.price_history_puller import resolve_flipkart_pid_url
                    resolved_fk = await resolve_flipkart_pid_url(session, current_url, canon_chk)
                    if resolved_fk and "pid=" in resolved_fk.lower():
                        current_url = resolved_fk
        except Exception:
            # Keep current_url cleanly so direct scrape/lookup still works if reachable
            pass

    final_host = (urlparse(current_url).hostname or "").lower()
    if not is_public_http_url(current_url) or _match_store_platform(final_host) is None:
        return {
            "ok": False,
            "error": "Could not resolve that link to an Amazon, Flipkart, Myntra, Ajio, or Nykaa product page.",
        }

    plat, pid, canonical = detect_platform_and_id(current_url)
    if not plat or not pid:
        return {
            "ok": False,
            "error": f"That looks like a {final_host} page, not a specific product page. Please paste a direct product URL (e.g. with /dp/, /p/, or product ID).",
        }

    return {
        "ok": True,
        "platform": plat,
        "platform_id": pid,
        "url": canonical or current_url,
        "raw_url": current_url,
    }
