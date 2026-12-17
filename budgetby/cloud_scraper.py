"""
BudgetBy — Standalone Cloud Scraper Runner.
Runs 100% serverless/cloud-native (GitHub Actions, Render background, or Docker).
Zero dependency on local SQLite, zero dependency on local PC uptime.
"""

import sys
import os
import re
import time
import asyncio
import logging
import datetime
from typing import Dict, Any

from budgetby import config, database
from budgetby.scrapers.amazon import AmazonScraper
from budgetby.scrapers.flipkart import FlipkartScraper
from budgetby.scrapers.myntra import MyntraScraper
from budgetby.scrapers.ajio import AjioScraper
from budgetby.scrapers.nykaa import NykaaScraper
from budgetby.engine.deal_detector import detect_deal
from budgetby.engine.deal_scorer import score_deal
from budgetby.scheduler.priority import assign_priority
from budgetby.affiliate.amazon_links import extract_asin, build_affiliate_url
from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
from budgetby.affiliate.cuelinks_links import build_cuelinks_url
from budgetby.bot.templates import format_mega_deal, format_today_deal
from curl_cffi.requests import AsyncSession

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("budgetby.cloud_scraper")

scrapers = {
    "amazon": AmazonScraper(),
    "flipkart": FlipkartScraper(),
    "myntra": MyntraScraper(),
    "ajio": AjioScraper(),
    "nykaa": NykaaScraper(),
}

_STRICT_SHORTLINK_DOMAINS = {
    "amazon": ("dealpulse21-21", "amzn.to"),
    "flipkart": ("fktr.in", "ekaro.in"),
    "myntra": ("myntr.it", "ekaro.in"),
    "ajio": ("ajiio.in", "ekaro.in"),
    "nykaa": ("clnk.in", "ekaro.in"),
}


def is_strict_branded_shortlink(url: str, platform: str = "") -> bool:
    """Strict verification that URL uses an official branded shortlink (or Amazon tag), never raw/fallback redirectors."""
    if not url:
        return False
    u = url.lower().strip()
    plat = (platform or "").lower().strip()
    doms = _STRICT_SHORTLINK_DOMAINS.get(plat)
    if doms:
        return any(d in u for d in doms)
    return any(d in u for d in ("fktr.in", "myntr.it", "ajiio.in", "ekaro.in", "clnk.in", "amzn.to", "dealpulse21-21"))


def is_valid_affiliate_shortlink(url: str, platform: str = "") -> bool:
    """Verification that a URL is a monetized affiliate link (including direct Cuelinks/EarnKaro fallbacks)."""
    if not url:
        return False
    if is_strict_branded_shortlink(url, platform):
        return True
    u = url.lower().strip()
    plat = (platform or "").lower().strip()
    if plat in ("flipkart", "myntra", "ajio"):
        return ("affgrowth" in u and "5549565" in u)
    elif plat == "nykaa":
        return ("linksredirect.com" in u and "314807" in u) or ("affgrowth" in u and "5549565" in u)
    return any(domain in u for domain in ("fktr.in", "myntr.it", "ajiio.in", "clnk.in", "amzn.to", "dealpulse21-21", "linksredirect.com", "affgrowth"))


_telethon_client = None
_bot_conversation_lock = asyncio.Lock()
_current_runner_id = None
_heartbeat_task = None

async def _telethon_heartbeat_loop(runner_id: str):
    """Background task sending heartbeat to DB lease every 35s (safely within 60s expiry)."""
    try:
        while True:
            await asyncio.sleep(35)
            await database.heartbeat_telethon_lease(runner_id)
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.debug(f"Telethon heartbeat loop notice: {e}")

async def get_cloud_telethon_client():
    """
    Initializes a Telethon MTProto client with STRICT DISTRIBUTED LEASE PROTECTION.
    Guarantees:
    1. Zero IP Collision: Only ONE machine on Earth can connect at a time.
    2. Local Protection: Local commands never steal or kill the 24/7 cloud session.
    3. Auto-Healing: Expired leases (>60s) are automatically reclaimed.
    """
    global _telethon_client, _current_runner_id, _heartbeat_task
    if _telethon_client is not None:
        if _telethon_client.is_connected():
            return _telethon_client
        try:
            await _telethon_client.connect()
            if await _telethon_client.is_user_authorized():
                return _telethon_client
        except Exception as e:
            logger.debug(f"Telethon reconnect attempt note: {e}")
            _telethon_client = None

    # Local environment safeguard: protect 24/7 cloud worker from local collisions
    is_github_actions = bool(os.getenv("GITHUB_ACTIONS"))
    allow_local = os.getenv("ALLOW_LOCAL_TELETHON", "false").lower() in ("true", "1", "yes")
    if not is_github_actions and not allow_local:
        logger.info("🛡️ [TELETHON GUARD] Local environment detected. Telethon disabled locally to guarantee 0 IP collisions with 24/7 cloud runner. (ALLOW_LOCAL_TELETHON=true to override).")
        return None

    # Distributed DB Lease Acquisition: Strictly 1 machine on Earth at any time
    runner_id = os.getenv("GITHUB_RUN_ID") or f"runner_{os.getpid()}_{int(time.time())}"
    runner_type = "github_actions" if is_github_actions else "local"
    acquired = False
    for _ in range(5):
        acquired = await database.acquire_telethon_lease(runner_id=runner_id, runner_type=runner_type)
        if acquired:
            break
        await asyncio.sleep(3)

    if not acquired:
        current_lease = await database.get_telethon_lease()
        logger.warning(
            f"🔒 [TELETHON LEASE GUARD] Active lease is currently held by {current_lease.get('runner_id') if current_lease else 'another worker'}. "
            f"Aborting connection to prevent MTProto IP collision."
        )
        return None

    _current_runner_id = runner_id
    if _heartbeat_task is None or _heartbeat_task.done():
        _heartbeat_task = asyncio.create_task(_telethon_heartbeat_loop(runner_id))

    session_str = (getattr(config, "TELEGRAM_SESSION_STRING", "") or os.environ.get("TELEGRAM_SESSION_STRING", "")).strip()
    api_id = int(getattr(config, "TG_API_ID", 0) or os.getenv("TG_API_ID") or "0")
    api_hash = (getattr(config, "TG_API_HASH", "") or os.getenv("TG_API_HASH", "")).strip()
    if not api_id or not api_hash:
        logger.warning("TG_API_ID / TG_API_HASH not configured; Telethon disabled.")
        return None

    # Dynamic check: fetch latest valid session string from PostgreSQL system_settings if available
    try:
        row = await database.fetchrow("SELECT value FROM system_settings WHERE key = 'telegram_session_string';")
        if row and row.get("value") and row["value"].strip():
            session_str = row["value"].strip()
    except Exception:
        pass

    if not session_str:
        # Check if local session file exists
        if os.path.exists("telegram_user.session"):
            from telethon import TelegramClient
            _telethon_client = TelegramClient("telegram_user", int(api_id), str(api_hash))
            await _telethon_client.connect()
            if await _telethon_client.is_user_authorized():
                logger.info("Connected to Telethon MTProto via local session file.")
                return _telethon_client

    if session_str:
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            _telethon_client = TelegramClient(StringSession(session_str), int(api_id), str(api_hash))
            await _telethon_client.connect()
            if await _telethon_client.is_user_authorized():
                logger.info("Connected to Telethon MTProto via cloud TELEGRAM_SESSION_STRING (Lease Active).")
                return _telethon_client
            else:
                logger.warning("Cloud Telethon StringSession is not authorized.")
        except Exception as e:
            logger.warning(f"Failed to initialize cloud Telethon client: {e}")

    return None


async def close_cloud_telethon_client():
    """Cleanly disconnects the shared Telethon client to release MTProto session before shutdown/relay."""
    global _telethon_client, _current_runner_id, _heartbeat_task
    if _heartbeat_task and not _heartbeat_task.done():
        _heartbeat_task.cancel()
        _heartbeat_task = None

    if _telethon_client is not None:
        try:
            if _telethon_client.is_connected():
                await _telethon_client.disconnect()
                logger.info("Telethon client cleanly disconnected.")
        except Exception as e:
            logger.debug(f"Note during Telethon disconnect: {e}")
        _telethon_client = None

    if _current_runner_id:
        try:
            await database.release_telethon_lease(_current_runner_id)
            logger.info(f"Released Telethon lease for {_current_runner_id}.")
        except Exception as e:
            logger.debug(f"Note during lease release: {e}")
        _current_runner_id = None

    # Allow 5s for Telegram's DC to cleanly close TCP socket state
    await asyncio.sleep(5)


_bot_cooldowns: dict[str, float] = {}
_bot_last_sent: dict[str, float] = {}
_nykaa_ek_cooldown_until: float = 0.0
_BOT_RATELIMIT_MARKERS = ("too many", "rate limit", "limit reached", "slow down", "try again later", "please wait", "flood")
_BOT_ERROR_MARKERS = ("invalid", "not supported", "unable to", "could not", "cannot convert", "sorry", "failed", "error", "paused", "currently paused", "not eligible", "no retailer")


def is_bot_in_cooldown(bot_name: str) -> float:
    """Return remaining cooldown seconds for a Telegram conversion bot (0.0 if ready)."""
    return max(0.0, _bot_cooldowns.get(bot_name, 0.0) - time.time())


def is_nykaa_conversion_paused() -> bool:
    """Return True when both Cuelinks and EarnKaro Nykaa conversions are in backoff."""
    now = time.time()
    return (now < _bot_cooldowns.get("cuelinks_bot", 0.0)) and (now < _nykaa_ek_cooldown_until)


def unwrap_merchant_url(url: str, platform: str = "") -> str:
    """Decode any linksredirect.com wrapper, canonicalize Shopsy/dl.flipkart/myntra, and strip affiliate params."""
    import urllib.parse
    if not url:
        return ""
    cur = url.strip()
    for _ in range(2):
        parsed = urllib.parse.urlparse(cur)
        host = (parsed.netloc or "").lower()
        if "linksredirect.com" in host:
            qs = urllib.parse.parse_qs(parsed.query)
            inner = (qs.get("url") or qs.get("u") or [None])[0]
            if inner:
                cur = urllib.parse.unquote(inner).strip()
                continue
        break
    plat = (platform or "").lower().strip()
    if plat == "flipkart":
        m_pid = re.search(r'[?&]pid=([A-Z0-9]{10,22})', cur, re.IGNORECASE)
        if m_pid and ("shopsy.in" in cur.lower() or "dl.flipkart.com" in cur.lower()):
            return f"https://www.flipkart.com/product/p/itm?pid={m_pid.group(1).upper()}"
    if plat == "myntra" and cur.lower().startswith("https://myntra.com/"):
        cur = "https://www.myntra.com/" + cur[len("https://myntra.com/"):]
    if plat == "nykaa":
        clean_base = cur.split("?")[0].strip()
        return clean_base if "nykaa.com" in clean_base.lower() else ""
    try:
        from budgetby.affiliate.cuelinks_links import clean_product_url
        return clean_product_url(cur)
    except Exception:
        return cur.split("&affid=")[0].split("?affid=")[0].split("&affExtParam")[0].split("?affExtParam")[0].strip()


def _extract_bot_urls(resp) -> list[str]:
    """Collect URLs from message text, hyperlink entities, and inline URL buttons."""
    found = []
    if not resp:
        return found
    txt = getattr(resp, "text", None) or getattr(resp, "raw_text", None) or ""
    if txt:
        found.extend(re.findall(r'https?://[^\s\)\>\]"\']+', txt))
    for ent in (getattr(resp, "entities", None) or []):
        eu = getattr(ent, "url", None)
        if eu and isinstance(eu, str) and eu.startswith("http"):
            found.append(eu)
    for row in (getattr(resp, "buttons", None) or []):
        for btn in row:
            bu = getattr(btn, "url", None)
            if bu and isinstance(bu, str) and bu.startswith("http"):
                found.append(bu)
    return [u.strip().rstrip(".,;!?") for u in found]


async def _convert_single_bot_attempt(
    client,
    target_bot: str,
    send_url: str,
    valid_domains: tuple[str, ...],
    plat: str,
) -> str | None:
    """Runs one serialized Telethon bot conversion attempt under _bot_conversation_lock."""
    if time.time() < _bot_cooldowns.get(target_bot, 0.0):
        return None

    async with _bot_conversation_lock:
        now_ts = time.time()
        if now_ts < _bot_cooldowns.get(target_bot, 0.0):
            return None
        min_gap = 3.5 if target_bot == "cuelinks_bot" else 1.5
        since_last = now_ts - _bot_last_sent.get(target_bot, 0.0)
        if since_last < min_gap:
            await asyncio.sleep(min_gap - since_last)

        try:
            async with client.conversation(target_bot, timeout=18) as conv:
                _bot_last_sent[target_bot] = time.time()
                sent_msg = await conv.send_message(send_url)
                loop_start = asyncio.get_event_loop().time()
                last_resp = None
                while (asyncio.get_event_loop().time() - loop_start) < 18:
                    rem_time = max(0.5, 18 - (asyncio.get_event_loop().time() - loop_start))
                    try:
                        resp = await conv.get_response(timeout=min(rem_time, 6.0))
                    except (asyncio.TimeoutError, TimeoutError):
                        if last_resp and getattr(last_resp, "id", None):
                            try:
                                edited = await client.get_messages(sent_msg.chat_id, ids=last_resp.id)
                                urls = _extract_bot_urls(edited)
                                matched = [u for u in urls if any(d in u.lower() for d in valid_domains)]
                                if matched:
                                    return matched[0]
                            except Exception:
                                pass
                        break
                    if not resp or getattr(resp, "id", 0) < getattr(sent_msg, "id", 0):
                        continue
                    last_resp = resp
                    urls = _extract_bot_urls(resp)
                    matched = [u for u in urls if any(d in u.lower() for d in valid_domains)]
                    if matched:
                        return matched[0]

                    await asyncio.sleep(1.5)
                    edited = None
                    try:
                        edited = await client.get_messages(sent_msg.chat_id, ids=resp.id)
                        urls_ed = _extract_bot_urls(edited)
                        matched_ed = [u for u in urls_ed if any(d in u.lower() for d in valid_domains)]
                        if matched_ed:
                            return matched_ed[0]
                    except Exception:
                        pass

                    txt_low = ((getattr(edited or resp, "text", None) or getattr(edited or resp, "raw_text", None) or "").lower())
                    if any(m in txt_low for m in _BOT_RATELIMIT_MARKERS):
                        _bot_cooldowns[target_bot] = time.time() + 45.0
                        logger.warning(f"⏳ [@{target_bot}] Rate limit detected ({txt_low[:80]}); cooling down 45s.")
                        return None
                    if any(m in txt_low for m in _BOT_ERROR_MARKERS) and not any(w in txt_low for w in ("processing", "converting", "generating", "please wait", "fetching")):
                        if "paused" in txt_low:
                            _bot_cooldowns[target_bot] = time.time() + 900.0
                            logger.warning(f"⏸️ [@{target_bot}] Campaign paused on Cuelinks ({txt_low[:90]}); cooling down 15m.")
                        else:
                            logger.warning(f"⚠️ [@{target_bot}] Rejected URL {send_url[:70]}: {txt_low[:100]}")
                        return None
        except Exception as e:
            err_s = str(e)
            fw = re.search(r'wait of (\d+) seconds', err_s.lower())
            if fw:
                wait_sec = int(fw.group(1)) + 5
                _bot_cooldowns[target_bot] = time.time() + wait_sec
                logger.warning(f"⏳ [@{target_bot}] Telegram FloodWait {wait_sec}s applied.")
            else:
                logger.debug(f"Cloud Telegram bot link conversion error ({plat} via @{target_bot}): {e}")
    return None


async def convert_via_cloud_telegram_bots(url: str, platform: str) -> str | None:
    """
    Uses EarnKaro (@ekconverter9bot) and Cuelinks (@cuelinks_bot) Telegram conversion bots.
    For Nykaa: tries @cuelinks_bot (clnk.in) first and automatically fails over to
    @ekconverter9bot (ekaro.in) whenever Cuelinks is paused, cooling down, or rejects.
    """
    plat = (platform or "").lower().strip()
    valid_domains = _STRICT_SHORTLINK_DOMAINS.get(plat, ())
    if not valid_domains or plat == "amazon":
        return None
    if is_strict_branded_shortlink(url, plat):
        return url

    send_url = unwrap_merchant_url(url, plat)
    if not send_url or not send_url.startswith("http"):
        return None

    client = await get_cloud_telethon_client()
    if not client:
        return None

    if plat == "nykaa":
        global _nykaa_ek_cooldown_until
        cl_link = await _convert_single_bot_attempt(client, "cuelinks_bot", send_url, ("clnk.in",), plat)
        if cl_link:
            return cl_link
        if time.time() < _nykaa_ek_cooldown_until:
            return None
        # Cuelinks unavailable or campaign paused -> automatic failover to EarnKaro
        ek_link = await _convert_single_bot_attempt(client, "ekconverter9bot", send_url, ("ekaro.in",), plat)
        if ek_link:
            logger.info(f"🔁 [NYKAA -> EARNKARO FAILOVER] {send_url[:50]}... ➔ {ek_link}")
            return ek_link
        # Avoid hammering @ekconverter9bot on every queued Nykaa SKU if EarnKaro also rejected Nykaa
        if time.time() >= _bot_cooldowns.get("ekconverter9bot", 0.0):
            _nykaa_ek_cooldown_until = time.time() + 1800.0
            logger.info("⏸️ [NYKAA -> EARNKARO] EarnKaro also did not return ekaro.in for Nykaa; backing off Nykaa failover 30m.")
        return None

    return await _convert_single_bot_attempt(client, "ekconverter9bot", send_url, valid_domains, plat)


async def get_or_create_affiliate_link(
    prod: dict,
    force_fresh: bool = False,
    allow_fallback: bool = True,
    allow_bot: bool = True,
) -> str | None:
    """
    Ensure product has a valid, monetized tracking link for cloud posting and clickouts.
    When force_fresh is True, requests a live conversion from @ekconverter9bot or @cuelinks_bot.
    When allow_fallback is False (strict Telegram channel mode), returns ONLY verified shortlinks/Amazon tags
    while still persisting fallback tracking in DB if none existed yet.
    """
    platform = (prod.get("platform") or "").lower().strip()
    prod_url = prod.get("product_url") or ""
    aff_url = prod.get("affiliate_url") or ""
    pid = prod.get("id") or prod.get("product_id")

    if platform == "amazon":
        asin = extract_asin(prod_url) or extract_asin(aff_url)
        if asin:
            aff_link = build_affiliate_url(asin)
            if aff_link and pid and aff_link != aff_url:
                try:
                    await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", aff_link, pid)
                except Exception:
                    pass
            return aff_link
        tag = getattr(config, "AMAZON_ASSOCIATE_TAG", "dealpulse21-21")
        target = prod_url or aff_url
        if target:
            sep = "&" if "?" in target else "?"
            return f"{target}{sep}tag={tag}"
        return None

    elif platform in ("flipkart", "myntra", "ajio"):
        if not force_fresh and is_strict_branded_shortlink(aff_url, platform):
            return aff_url
        target_url = prod_url or aff_url
        if not target_url:
            return None
        if allow_bot:
            bot_link = await convert_via_cloud_telegram_bots(target_url, platform)
            if bot_link and is_strict_branded_shortlink(bot_link, platform):
                if pid:
                    try:
                        await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", bot_link, pid)
                    except Exception:
                        pass
                return bot_link
        if not force_fresh and is_strict_branded_shortlink(aff_url, platform):
            return aff_url
        try:
            from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
            direct_link = build_earnkaro_url_sync(target_url)
            if direct_link:
                if pid and not is_strict_branded_shortlink(aff_url, platform):
                    try:
                        await database.execute(
                            "UPDATE products SET affiliate_url = $1 WHERE id = $2 "
                            "AND COALESCE(affiliate_url, '') !~* '(fktr\\.in|myntr\\.it|ajiio\\.in|ekaro\\.in)';",
                            direct_link, pid
                        )
                    except Exception:
                        pass
                return direct_link if allow_fallback else None
        except Exception as ee:
            logger.debug(f"Direct EarnKaro build note: {ee}")
        return None

    elif platform == "nykaa":
        cuelinks_paused = time.time() < _bot_cooldowns.get("cuelinks_bot", 0.0)
        if not force_fresh and is_strict_branded_shortlink(aff_url, "nykaa"):
            # If Cuelinks is known paused and item only has an old clnk.in, refresh via EarnKaro when allow_bot is True
            if not (cuelinks_paused and allow_bot and "ekaro.in" not in aff_url.lower()):
                return aff_url
        target_url = unwrap_merchant_url(prod_url, "nykaa") or prod_url or aff_url
        if not target_url:
            return None
        if allow_bot:
            bot_link = await convert_via_cloud_telegram_bots(target_url, platform)
            if bot_link and is_strict_branded_shortlink(bot_link, "nykaa"):
                if pid:
                    try:
                        await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", bot_link, pid)
                    except Exception:
                        pass
                return bot_link
        if not force_fresh and is_strict_branded_shortlink(aff_url, "nykaa"):
            return aff_url
        try:
            cuelinks_paused = time.time() < _bot_cooldowns.get("cuelinks_bot", 0.0)
            if cuelinks_paused:
                direct_nykaa = build_earnkaro_url_sync(prod_url or target_url)
            else:
                from budgetby.affiliate.cuelinks_links import build_cuelinks_url_sync
                direct_nykaa = build_cuelinks_url_sync(prod_url or target_url)
            if direct_nykaa:
                if pid and not is_strict_branded_shortlink(aff_url, "nykaa"):
                    try:
                        await database.execute(
                            "UPDATE products SET affiliate_url = $1 WHERE id = $2 "
                            "AND COALESCE(affiliate_url, '') NOT ILIKE '%clnk.in%' "
                            "AND COALESCE(affiliate_url, '') NOT ILIKE '%ekaro.in%';",
                            direct_nykaa, pid
                        )
                    except Exception:
                        pass
                return direct_nykaa if allow_fallback else None
        except Exception as ce:
            logger.debug(f"Direct Nykaa affiliate build note: {ce}")
        return None

    return None


async def post_deal_to_telegram(product: dict, deal_result: dict) -> bool:
    """Posts a hot deal directly to Telegram channel via Bot API (zero local session needed)."""
    bot_token = getattr(config, "TELEGRAM_BOT_TOKEN", "").strip()
    channel_id = getattr(config, "TELEGRAM_CHANNEL_ID", "@deal_pulse_alerts").strip()

    if not bot_token or not channel_id:
        logger.warning("Telegram bot_token or channel_id not configured; skipping Telegram broadcast.")
        return False

    try:
        score = deal_result.get("deal_score", 0)
        badge = deal_result.get("badge", "")

        # Format message
        if score >= 75 or badge == "ATL":
            caption = format_mega_deal(product, deal_result)
        else:
            caption = format_today_deal(product, deal_result)

        image_url = product.get("image_url")
        api_base = f"https://api.telegram.org/bot{bot_token}"

        async with AsyncSession(timeout=10) as session:
            if image_url and image_url.startswith("http"):
                payload = {
                    "chat_id": channel_id,
                    "photo": image_url,
                    "caption": caption,
                    "parse_mode": "HTML"
                }
                resp = await session.post(f"{api_base}/sendPhoto", json=payload)
                if resp.status_code == 200:
                    logger.info(f"📢 [TELEGRAM POSTED] Deal for product {product.get('id')} to {channel_id}")
                    return True
                else:
                    # Fallback to text message if image fails to load in Telegram
                    logger.debug(f"sendPhoto failed ({resp.status_code}), falling back to sendMessage")

            payload = {
                "chat_id": channel_id,
                "text": caption,
                "parse_mode": "HTML",
                "disable_web_page_preview": False
            }
            resp = await session.post(f"{api_base}/sendMessage", json=payload)
            if resp.status_code == 200:
                logger.info(f"📢 [TELEGRAM POSTED] Deal for product {product.get('id')} to {channel_id}")
                return True
            else:
                logger.warning(f"Telegram sendMessage failed: {resp.status_code} - {resp.text[:100]}")
                return False
    except Exception as e:
        logger.warning(f"Failed to post deal to Telegram: {e}")
        return False


async def run_cloud_scrape_batch(limit: int = 30, concurrency: int = 5) -> Dict[str, Any]:
    """
    Fetches products due for check directly from Supabase,
    scrapes them concurrently, updates prices, records deals, and reschedules next_check.
    """
    start_time = datetime.datetime.now()
    pool = await database.init_pool()
    
    # 1. Fetch products due for check directly from Supabase
    products = await database.get_products_due_for_check(limit=limit)
    if not products:
        logger.info("✅ Zero products currently due for check in Supabase.")
        return {"checked": 0, "deals": 0, "price_changes": 0, "errors": 0}

    logger.info(f"🚀 [CLOUD SCRAPER] Starting cloud scrape for {len(products)} products due for check...")
    
    semaphore = asyncio.Semaphore(concurrency)
    stats = {
        "checked": 0,
        "price_changes": 0,
        "deals_created": 0,
        "atls": 0,
        "errors": 0
    }

    async def process_one(prod):
        platform = (prod.get("platform") or "").lower()
        url = prod.get("product_url")
        pid = prod.get("id")
        current_p = float(prod["current_price"]) if prod["current_price"] is not None else None

        scraper = scrapers.get(platform)
        if not scraper or not url:
            return

        async with semaphore:
            try:
                data = await scraper.scrape_product(url)
                if not data or data.get("error_code") in (503, 429):
                    logger.warning(f"⚠️ [{platform.upper()}] Block/Captcha for product {pid}. Delaying next check.")
                    await database.execute("""
                        UPDATE products SET next_check = NOW() + INTERVAL '4 hours' WHERE id = $1
                    """, pid)
                    stats["errors"] += 1
                    return

                new_p = float(data.get("current_price") or 0.0)
                in_stock = bool(data.get("in_stock", True))
                scraped_mrp = float(data.get("mrp") or 0.0)
                if new_p > 0 and scraped_mrp > 0:
                    mrp_val = scraped_mrp if scraped_mrp >= new_p else new_p
                else:
                    mrp_val = float(prod.get("mrp") or (new_p if new_p > 0 else 0.0))

                if new_p <= 0 or not in_stock:
                    new_status = 'TEMP_OOS'
                    new_p = current_p or 0.0
                else:
                    new_status = 'ACTIVE'

                # Calculate new priority
                temp_prod = dict(prod)
                temp_prod["previous_price"] = current_p
                temp_prod["current_price"] = new_p
                temp_prod["mrp"] = mrp_val
                temp_prod["status"] = new_status
                temp_prod["last_price_change"] = datetime.datetime.now(datetime.timezone.utc) if (current_p and new_p != current_p) else None
                new_priority = assign_priority(temp_prod)
                interval_secs = config.PRIORITY_INTERVALS.get(new_priority, 48 * 3600)

                # Check if price changed
                price_changed = current_p is not None and new_p > 0 and new_p != current_p
                if price_changed:
                    stats["price_changes"] += 1

                # Update product in Supabase (sync live MRP down too so old fake MRPs never lock permanently)
                await database.execute("""
                    UPDATE products SET
                        previous_price = CASE
                            WHEN $2 > 0 AND $2 != current_price AND current_price IS NOT NULL
                             AND current_price <= GREATEST(NULLIF($3, 0), $2) * 3.0
                            THEN current_price
                            WHEN $2 > 0 AND previous_price IS NOT NULL
                             AND previous_price > GREATEST(NULLIF($3, 0), $2) * 3.0
                            THEN NULL
                            ELSE previous_price
                        END,
                        current_price = CASE WHEN $2 > 0 THEN $2 ELSE current_price END,
                        mrp = CASE
                            WHEN $2 > 0 AND $3 >= $2 THEN $3
                            WHEN $2 > 0 AND mrp < $2 THEN $2
                            ELSE mrp
                        END,
                        in_stock = $4,
                        status = $5,
                        priority_tier = $6,
                        all_time_low = CASE 
                            WHEN $2 > 0 AND (all_time_low IS NULL OR $2 < all_time_low) THEN $2 
                            ELSE all_time_low 
                        END,
                        last_price_change = CASE WHEN $2 > 0 AND $2 != current_price THEN NOW() ELSE last_price_change END,
                        last_checked = NOW(),
                        next_check = NOW() + make_interval(secs => $7)
                    WHERE id = $1;
                """, pid, new_p, mrp_val, in_stock, new_status, new_priority, interval_secs)

                # Update daily_prices snapshot for today
                if new_p > 0:
                    await database.upsert_daily_price(pid, new_p)

                # Affiliate link generation (never hammer Telegram conversion bots inside concurrent scrape batch)
                aff_link = await get_or_create_affiliate_link(temp_prod, allow_fallback=True, allow_bot=False)
                if aff_link and aff_link != prod.get("affiliate_url"):
                    if is_strict_branded_shortlink(aff_link, platform) or not is_strict_branded_shortlink(prod.get("affiliate_url") or "", platform):
                        temp_prod["affiliate_url"] = aff_link
                        await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", aff_link, pid)

                # Deal detection
                if new_status == 'ACTIVE' and new_p > 0:
                    deal = await detect_deal(temp_prod, new_p)
                    if deal:
                        score = score_deal(temp_prod, deal)
                        badge = deal.get("badge", "PRICE_DROP")
                        stats["deals_created"] += 1
                        if badge == "ATL":
                            stats["atls"] += 1
                        logger.info(f"🎯 [DEAL DETECTED] Product {pid}: {prod.get('title', '')[:35]} | ₹{new_p} (was ₹{current_p}) | {badge} | Score: {score}")

                        # Forward price drop to broadcaster platform queue to wait for its turn in the scheduled cycle
                        # Do NOT insert into deals table with posted_at=NOW() here; only broadcaster posts deals!
                        try:
                            from budgetby.broadcaster import queue_deal_for_platform
                            await queue_deal_for_platform(platform, {
                                "deal_id": 0,
                                "product_id": pid,
                                "posted_price": new_p,
                                "posted_mrp": mrp_val,
                                "deal_score": score,
                                "badge": badge,
                                "posted_at": None,
                                "title": prod.get("title", ""),
                                "platform": platform,
                                "product_url": prod.get("product_url", ""),
                                "affiliate_url": temp_prod.get("affiliate_url", ""),
                                "image_url": prod.get("image_url", ""),
                                "current_price": new_p,
                                "mrp": mrp_val,
                                "category": prod.get("category", ""),
                                "rating": prod.get("rating", 4.2)
                            })
                        except Exception as q_err:
                            logger.debug(f"Queue price drop note: {q_err}")

                stats["checked"] += 1
                logger.info(f"✓ Checked {platform.title()} product {pid}: ₹{new_p} (priority P{new_priority})")

            except Exception as e:
                logger.warning(f"Error checking product {pid} on {platform}: {e}")
                stats["errors"] += 1
                await database.execute("""
                    UPDATE products SET next_check = NOW() + INTERVAL '6 hours' WHERE id = $1
                """, pid)

    tasks = [process_one(p) for p in products]
    await asyncio.gather(*tasks, return_exceptions=True)

    elapsed = (datetime.datetime.now() - start_time).total_seconds()
    logger.info(
        f"🏁 [CLOUD SCRAPER COMPLETE] Checked: {stats['checked']} | "
        f"Price Changes: {stats['price_changes']} | Deals: {stats['deals_created']} | "
        f"Errors: {stats['errors']} | Time: {elapsed:.1f}s"
    )
    return stats


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="BudgetBy Cloud Scraper Runner")
    parser.add_argument("--limit", type=int, default=25, help="Number of products to check in this batch")
    parser.add_argument("--concurrency", type=int, default=5, help="Concurrent workers")
    args = parser.parse_args()

    asyncio.run(run_cloud_scrape_batch(limit=args.limit, concurrency=args.concurrency))
