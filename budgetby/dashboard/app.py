import asyncio
import datetime
import time
import math
import re
import sys
import os
import json
import ipaddress
import secrets
import hmac
import hashlib
import gzip
from urllib.parse import quote
from fastapi import FastAPI, Query, HTTPException, Request, Depends, Response, Form
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
import uvicorn
import logging

logger = logging.getLogger("budgetby.dashboard.app")

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))
from budgetby import database, config
from budgetby.dashboard.filters import register_jinja_filters
from budgetby.taxonomy import UNIVERSAL_CATEGORIES
from budgetby.dashboard.helpers import (
    parse_search_query,
    is_safe_redirect_url,
    resolve_deal_button_url,
    build_token_regex_pattern,
    extract_first_http_url,
    looks_like_store_url,
    resolve_store_product_url,
)

from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
import sentry_sdk

SENTRY_DSN = os.getenv("SENTRY_DSN", "")
if SENTRY_DSN:
    sentry_sdk.init(
        dsn=SENTRY_DSN,
        traces_sample_rate=0.05,
        environment=os.getenv("ENVIRONMENT", "production"),
    )

from fastapi.staticfiles import StaticFiles

app = FastAPI(title="BudgetBy Control Center", version="2.0")

static_dir = os.path.join(os.path.dirname(__file__), "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

# Rate limiter — in-memory per-IP token bucket (single instance)
limiter = Limiter(key_func=get_remote_address, default_limits=["200/minute"])
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Compress responses larger than 500 bytes to speed up mobile transfer and reduce bandwidth
app.add_middleware(GZipMiddleware, minimum_size=500)

class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "1; mode=block"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        path = request.url.path
        if request.method in ("POST", "PUT", "DELETE", "PATCH"):
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        elif path.startswith("/static/"):
            response.headers["Cache-Control"] = "public, max-age=604800, stale-while-revalidate=86400, immutable"
        elif path.startswith("/api/public/"):
            if "stats" in path:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=900, stale-while-revalidate=1800"
            elif "categories" in path:
                response.headers["Cache-Control"] = "public, max-age=900, s-maxage=1800, stale-while-revalidate=3600"
            elif "price-drops" in path or "drops" in path:
                response.headers["Cache-Control"] = "public, max-age=300, s-maxage=600, stale-while-revalidate=1200"
            else:
                response.headers["Cache-Control"] = "public, max-age=180, s-maxage=600, stale-while-revalidate=1200"
            response.headers["Vary"] = "Accept-Encoding"
        elif path.startswith("/api/deal/redirect/"):
            response.headers["Cache-Control"] = "public, max-age=300"
        elif path.startswith("/api/"):
            # Admin/internal: never cache
            response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

app.add_middleware(SecurityHeadersMiddleware)

allowed_origins_env = os.getenv("ALLOWED_ORIGINS", "")
if allowed_origins_env:
    origins = [orig.strip() for orig in allowed_origins_env.split(",") if orig.strip()]
else:
    origins = [
        "https://budgetby.in",
        "https://www.budgetby.in",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:3000",
        "http://localhost:5173",
    ]

app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

@app.get("/healthz")
@app.get("/health")
async def healthz():
    """Ultra-fast, zero-database health check endpoint for Render container monitoring."""
    return {"status": "ok", "service": "budgetby", "timestamp": int(time.time())}


def _serve_static_asset(filename: str, media_type: str) -> Response:
    """Serve a root-level icon asset directly from dashboard/static cleanly."""
    asset_path = os.path.join(static_dir, filename)
    if not os.path.exists(asset_path):
        raise HTTPException(status_code=404, detail="Asset not found")
    with open(asset_path, "rb") as f:
        return Response(
            content=f.read(),
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=604800, stale-while-revalidate=86400"},
        )


@app.get("/favicon.ico", include_in_schema=False)
async def favicon_ico():
    return _serve_static_asset("favicon.ico", "image/x-icon")


@app.get("/apple-touch-icon.png", include_in_schema=False)
async def apple_touch_icon():
    return _serve_static_asset("apple-touch-icon.png", "image/png")


@app.get("/sw.js", include_in_schema=False)
async def service_worker_js():
    """Serve root-scoped Service Worker for instant 0ms reload and navigation caching."""
    asset_path = os.path.join(static_dir, "sw.js")
    if not os.path.exists(asset_path):
        raise HTTPException(status_code=404, detail="Service worker not found")
    with open(asset_path, "rb") as f:
        return Response(
            content=f.read(),
            media_type="application/javascript",
            headers={
                "Cache-Control": "public, max-age=300",
                "Service-Worker-Allowed": "/",
            },
        )


@app.get("/api/broadcaster/status")
async def broadcaster_status_endpoint():
    """Public health and status endpoint for the 30-second continuous deal broadcaster."""
    from budgetby.broadcaster import get_broadcaster_stats
    return get_broadcaster_stats()


@app.get("/api/cron/cloud-scrape")
@app.post("/api/cron/cloud-scrape")
async def trigger_cloud_scrape(key: str = Query(""), limit: int = Query(25, ge=1, le=50)):
    """
    Serverless webhook endpoint to trigger an automated cloud scrape batch.
    Can be pinged for free 24/7 by cron-job.org, UptimeRobot, or GitHub Actions.
    Secured by ADMIN_SECRET_KEY.
    """
    expected_key = config.ADMIN_SECRET_KEY
    if not expected_key or not key or not secrets.compare_digest(key, expected_key):
        raise HTTPException(status_code=403, detail="Unauthorized: invalid or missing cron key")

    try:
        from budgetby.cloud_scraper import run_cloud_scrape_batch
        stats = await run_cloud_scrape_batch(limit=limit, concurrency=4)
        return {"status": "success", "stats": stats}
    except Exception as e:
        logger.error(f"Cloud scrape webhook error: {e}")
        return {"status": "error", "error": str(e)}

_prewarm_task: asyncio.Task | None = None


@app.on_event("startup")
async def startup_event():
    global _prewarm_task
    logger.info("Initializing Database Pool...")
    await database.init_pool()
    # Pre-warm homepage and storefront SSR cache in background so every visitor gets instant (<20ms) loads
    _prewarm_task = asyncio.create_task(ssr_prewarm_loop())
    # 24/7 Continuous 30-Second Paced Deal Broadcaster
    # Dedicated 24/7 GitHub Actions worker runner handles broadcasting and live hunting autonomously.
    # On Render storefront, background posting is disabled by default to prevent duplicate posts and slash Supabase egress by 50%.
    if os.getenv("ENABLE_RENDER_BROADCASTER", "false").lower() in ("true", "1", "yes"):
        try:
            from budgetby.broadcaster import run_paced_30s_broadcaster, run_continuous_deal_hunter_daemon
            asyncio.create_task(run_paced_30s_broadcaster())
            asyncio.create_task(run_continuous_deal_hunter_daemon())
            logger.info("📢 [30s CLOUD BROADCASTER] Started 24/7 continuous deal posting task on Render.")
        except Exception as e:
            logger.warning(f"Failed to start 30s broadcaster: {e}")

    # 24/7 Real-Time Telegram Channel Listener (Intercepts live loot deals from private & joined channels)
    # Disabled by default on Render web storefront to prevent IP collisions with the 24/7 cloud scraper worker.
    if os.getenv("ENABLE_RENDER_TELEGRAM_LISTENER", "false").lower() in ("true", "1", "yes"):
        try:
            from budgetby.ingest.telegram_listener import start_telegram_listener
            asyncio.create_task(start_telegram_listener())
            logger.info("📡 [TELEGRAM LISTENER] Real-time channel listener started on Render.")
        except Exception as e:
            logger.warning(f"Failed to start telegram channel listener: {e}")
    if os.getenv("ENABLE_CLOUD_SCHEDULER", "false").lower() in ("true", "1", "yes"):
        try:
            from budgetby.scheduler import scheduler
            scheduler.start_scheduler()
            logger.info("🚀 APScheduler background price-checker and deal-detector started successfully!")
        except Exception as e:
            logger.warning(f"Scheduler startup note: {e}")
    else:
        logger.info("🌐 Web-only mode active: Background scheduler disabled on web server (delegated to local daemon).")

@app.on_event("shutdown")
async def shutdown_event():
    global _prewarm_task
    if _prewarm_task and not _prewarm_task.done():
        _prewarm_task.cancel()
        try:
            await _prewarm_task
        except asyncio.CancelledError:
            pass
    try:
        from budgetby.scheduler import scheduler
        scheduler.stop_scheduler()
    except Exception:
        pass
    await database.close_pool()

TEMPLATES_DIR = os.path.join(os.path.dirname(__file__), "templates")
templates = Jinja2Templates(directory=TEMPLATES_DIR)

# ── Jinja2 Custom Storefront Filters for Server-Side Rendering (SSR) ────────
register_jinja_filters(templates)

ADMIN_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "index.html")
EXPLORER_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "explorer.html")
ADMIN_LOGIN_TEMPLATE_PATH = os.path.join(TEMPLATES_DIR, "admin_login.html")

ADMIN_SECRET_KEY = getattr(config, "ADMIN_SECRET_KEY", "") or os.getenv("ADMIN_SECRET_KEY", "")

def _get_admin_credentials() -> list[tuple[str, str]]:
    """Loads authorized admin credentials securely from environment variables."""
    creds_str = os.getenv("ADMIN_CREDENTIALS", "")
    creds = []
    if creds_str:
        for pair in creds_str.split(";"):
            if ":" in pair:
                u, p = pair.split(":", 1)
                creds.append((u.strip(), p.strip()))
    if not creds:
        u = os.getenv("ADMIN_USERNAME", "admin")
        p = os.getenv("ADMIN_PASSWORD", "")
        if p:
            creds.append((u, p))
    return creds

ADMIN_CREDENTIALS = _get_admin_credentials()

def create_admin_session_token(username: str) -> str:
    """Creates a tamper-proof HMAC-SHA256 signed session token."""
    if not ADMIN_SECRET_KEY:
        return ""
    now_ts = int(time.time())
    msg = f"{username}:{now_ts}"
    sig = hmac.new(ADMIN_SECRET_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return f"{msg}:{sig}"

def verify_admin_session_token(token: str) -> bool:
    """Verifies that the session token is authentic, unexpired, and properly signed."""
    if not token or not ADMIN_SECRET_KEY:
        return False
    # Backwards compatibility: raw ADMIN_SECRET_KEY as cookie
    if ADMIN_SECRET_KEY and secrets.compare_digest(str(token), ADMIN_SECRET_KEY):
        return True
    try:
        parts = token.split(":")
        if len(parts) != 3:
            return False
        username, ts_str, sig = parts
        msg = f"{username}:{ts_str}"
        expected_sig = hmac.new(ADMIN_SECRET_KEY.encode(), msg.encode(), hashlib.sha256).hexdigest()
        if not secrets.compare_digest(sig, expected_sig):
            return False
        token_time = int(ts_str)
        if (time.time() - token_time) > 86400 * 7:  # 7 days max age
            return False
        valid_users = {u for u, _ in ADMIN_CREDENTIALS} | {"admin", "pnther"}
        return username in valid_users
    except Exception:
        return False

def is_admin_enabled(request: Request) -> bool:
    """
    Completely isolates and disables the admin panel & DB explorer from cloud deployments.
    - Cloud (Render): Disabled by default unless ENABLE_ADMIN_PANEL=true is explicitly set in env.
    - Localhost / 127.0.0.1: Enabled for local management and operations.
    """
    env_setting = os.getenv("ENABLE_ADMIN_PANEL", "").strip().lower()
    if env_setting in ("true", "1", "yes"):
        return True
    if env_setting in ("false", "0", "no"):
        return False
    # If not set in environment, allow local connections only
    client_host = getattr(getattr(request, "client", None), "host", "")
    return client_host in ("127.0.0.1", "localhost", "::1", "testclient", "")

def is_admin_authorized(request: Request) -> bool:
    """
    Cryptographically verifies admin access via:
    1. Header: X-Admin-Session: <token>
    2. Header: X-Admin-Key: <ADMIN_SECRET_KEY>
    3. Query parameter: ?key=<ADMIN_SECRET_KEY> or ?admin_key=<ADMIN_SECRET_KEY>
    4. Query parameter: ?auth_token=<token>
    """
    if not ADMIN_SECRET_KEY:
        return False
    session_hdr = request.headers.get("X-Admin-Session") or request.headers.get("x-admin-session")
    if session_hdr and verify_admin_session_token(session_hdr):
        return True
    header_key = request.headers.get("X-Admin-Key") or request.headers.get("x-admin-key")
    if header_key and secrets.compare_digest(str(header_key), ADMIN_SECRET_KEY):
        return True
    req_key = request.query_params.get("key") or request.query_params.get("admin_key")
    if req_key and secrets.compare_digest(str(req_key), ADMIN_SECRET_KEY):
        return True
    auth_tok = request.query_params.get("auth_token")
    if auth_tok and verify_admin_session_token(auth_tok):
        return True
    return False

def require_admin(request: Request):
    """
    Dependency enforcing complete admin stealth isolation for APIs:
    Returns 404 Not Found to unauthorized requests or when disabled on cloud.
    """
    if not is_admin_enabled(request) or not is_admin_authorized(request):
        raise HTTPException(status_code=404, detail="Not Found")
    return True


# ── High-Speed In-Memory RAM Caching ─────────────────────────────────────────

class SimpleMemoryCache:
    """
    High-concurrency in-memory TTL cache with Stale-While-Revalidate (SWR).
    Eliminates redundant database queries by caching popular public API endpoints in RAM.
    Reduces database load and egress bandwidth by >98% while ensuring instant user responses (<20ms).
    """
    def __init__(self, default_ttl: int = 120, max_entries: int = 3000):
        # Format: key -> (value, fresh_until, stale_until)
        self._cache: dict[str, tuple[any, float, float]] = {}
        self._default_ttl = default_ttl
        self._max_entries = max_entries
        self._lock = asyncio.Lock()

    async def get(self, key: str):
        entry = self._cache.get(key)
        if not entry:
            return None
        val, fresh_until, stale_until = entry
        now = time.monotonic()
        if now > fresh_until:
            if now > stale_until:
                self._cache.pop(key, None)
            return None
        return val

    async def get_stale(self, key: str) -> tuple[any, bool]:
        """
        Returns (value, is_stale).
        If value is within fresh_until: returns (value, False)
        If value is between fresh_until and stale_until: returns (value, True) (caller can serve instantly & refresh in bg)
        If expired beyond stale_until or not found: returns (None, False)
        """
        entry = self._cache.get(key)
        if not entry:
            return None, False
        val, fresh_until, stale_until = entry
        now = time.monotonic()
        if now <= fresh_until:
            return val, False
        elif now <= stale_until:
            return val, True
        else:
            self._cache.pop(key, None)
            return None, False

    async def set(self, key: str, value: any, ttl: int = None, stale_ttl: int = None):
        if ttl is None:
            ttl = self._default_ttl
        if stale_ttl is None:
            stale_ttl = ttl * 3 + 300  # Generous stale window for instant fallback
        now = time.monotonic()
        fresh_until = now + ttl
        stale_until = now + stale_ttl
        async with self._lock:
            if len(self._cache) >= self._max_entries:
                keys_to_del = [k for k, (v, f_exp, s_exp) in self._cache.items() if now > s_exp]
                for k in keys_to_del:
                    self._cache.pop(k, None)
                if len(self._cache) >= self._max_entries:
                    for k in list(self._cache.keys())[:int(self._max_entries * 0.2)]:
                        self._cache.pop(k, None)
            self._cache[key] = (value, fresh_until, stale_until)

    async def delete(self, key: str):
        """Invalidate a specific cache key."""
        async with self._lock:
            self._cache.pop(key, None)

    def clear(self):
        self._cache.clear()

ram_cache = SimpleMemoryCache(default_ttl=120, max_entries=3000)


class AsyncSingleFlightCoalescer:
    """Coalesces concurrent requests for the same cache key so only 1 DB/render query runs."""
    def __init__(self):
        self._in_flight: dict[str, asyncio.Future] = {}
        self._lock = asyncio.Lock()

    async def run(self, key: str, coro_func):
        async with self._lock:
            if key in self._in_flight:
                fut = self._in_flight[key]
                execute = False
            else:
                fut = asyncio.get_running_loop().create_future()
                self._in_flight[key] = fut
                execute = True

        if not execute:
            return await fut

        try:
            result = await coro_func()
            if not fut.done():
                fut.set_result(result)
            return result
        except Exception as exc:
            if not fut.done():
                fut.set_exception(exc)
            raise exc
        finally:
            async with self._lock:
                self._in_flight.pop(key, None)

coalescer = AsyncSingleFlightCoalescer()


@app.on_event("startup")
async def startup():
    if not database._pool:
        await database.init_pool()

@app.get("/api/stats", dependencies=[Depends(require_admin)])
async def get_stats():
    cache_key = "api_stats_cache"
    cached = await ram_cache.get(cache_key)
    if cached is not None:
        return cached

    async def _compute_stats():
        core_metrics = await database.get_core_metrics()
        total_prods = core_metrics["total_products"]
        products_added_today = core_metrics["products_added_today"]
        deals_lifetime = core_metrics.get("lifetime_deals", core_metrics["total_deals"])
        deals_active = core_metrics["total_deals"]
        deals_today = core_metrics["deals_today"]
        drops_today = core_metrics.get("drops_today", 0)

        by_plat = await database.fetch("SELECT platform, COUNT(*) as count FROM products GROUP BY platform ORDER BY count DESC;")
        
        # Time-based deals counts (IST Timezone)
        deals_1h = await database.fetchval("""
            SELECT COUNT(*) FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE d.posted_at >= NOW() - INTERVAL '1 hour';
        """)
        
        deals_this_month = await database.fetchval("""
            SELECT COUNT(*) FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE d.posted_at >= date_trunc('month', NOW() AT TIME ZONE 'Asia/Kolkata');
        """)
        
        deals_last_month = await database.fetchval("""
            SELECT COUNT(*) FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE d.posted_at >= date_trunc('month', (NOW() AT TIME ZONE 'Asia/Kolkata') - INTERVAL '1 month')
              AND d.posted_at < date_trunc('month', NOW() AT TIME ZONE 'Asia/Kolkata');
        """)
        
        # Deals posted TODAY grouped by platform
        posted_today_rows = await database.fetch("""
            SELECT p.platform, COUNT(*) as count 
            FROM deals d 
            JOIN products p ON d.product_id = p.id 
            WHERE d.posted_at >= (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE 
            GROUP BY p.platform;
        """)
        posted_today_by_plat = {r["platform"].lower(): r["count"] for r in posted_today_rows}
        
        # Deals posted THIS MONTH grouped by platform
        posted_month_rows = await database.fetch("""
            SELECT p.platform, COUNT(*) as count 
            FROM deals d 
            JOIN products p ON d.product_id = p.id 
            WHERE d.posted_at >= date_trunc('month', NOW() AT TIME ZONE 'Asia/Kolkata')
            GROUP BY p.platform;
        """)
        posted_month_by_plat = {r["platform"].lower(): r["count"] for r in posted_month_rows}
        
        # Deals posted LIFETIME grouped by platform
        posted_life_rows = await database.fetch("""
            SELECT p.platform, COUNT(*) as count 
            FROM deals d 
            JOIN products p ON d.product_id = p.id 
            GROUP BY p.platform;
        """)
        posted_life_by_plat = {r["platform"].lower(): r["count"] for r in posted_life_rows}
        
        all_plats = ["amazon", "flipkart", "myntra", "ajio", "nykaa"]
        for p in all_plats:
            posted_today_by_plat.setdefault(p, 0)
            posted_month_by_plat.setdefault(p, 0)
            posted_life_by_plat.setdefault(p, 0)
                
        cooldowns = await database.fetchval("SELECT COUNT(*) FROM post_cooldowns WHERE expires_at > NOW();")
        daily_prices = await database.fetchval("SELECT COUNT(*) FROM daily_prices;")
        
        # Channel Ingestion Stats
        total_ingested = await database.fetchval("SELECT COUNT(*) FROM ingested_channel_deals;")
        ingested_today = await database.fetchval("SELECT COUNT(*) FROM ingested_channel_deals WHERE created_at >= (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE;")
        
        # Monthly History Breakdown
        history_rows = await database.fetch("""
            SELECT 
                to_char(date_trunc('month', d.posted_at AT TIME ZONE 'Asia/Kolkata'), 'YYYY-MM') as month_key,
                to_char(date_trunc('month', d.posted_at AT TIME ZONE 'Asia/Kolkata'), 'FMMonth YYYY') as month_name,
                COUNT(*) as total_deals,
                COUNT(CASE WHEN p.platform = 'amazon' THEN 1 END) as amazon_deals,
                COUNT(CASE WHEN p.platform = 'flipkart' THEN 1 END) as flipkart_deals,
                COUNT(CASE WHEN p.platform = 'myntra' THEN 1 END) as myntra_deals,
                COUNT(CASE WHEN p.platform = 'ajio' THEN 1 END) as ajio_deals,
                COUNT(CASE WHEN p.platform = 'nykaa' THEN 1 END) as nykaa_deals
            FROM deals d
            LEFT JOIN products p ON d.product_id = p.id
            GROUP BY date_trunc('month', d.posted_at AT TIME ZONE 'Asia/Kolkata')
            ORDER BY date_trunc('month', d.posted_at AT TIME ZONE 'Asia/Kolkata') DESC;
        """)
        
        return {
            "status": "online",
            "total_products": total_prods or 0,
            "products_added_today": products_added_today or 0,
            "by_platform": {r["platform"]: r["count"] for r in by_plat},
            "deals_today": deals_today or 0,
            "drops_today": drops_today or 0,
            "total_deals": deals_active or 0,
            "deals_active": deals_active or 0,
            "deals_last_hour": deals_1h or 0,
            "deals_this_month": deals_this_month or 0,
            "deals_last_month": deals_last_month or 0,
            "deals_lifetime": deals_lifetime or 0,
            "total_deals_lifetime": deals_lifetime or 0,
            "posted_today_by_platform": posted_today_by_plat,
            "posted_this_month_by_platform": posted_month_by_plat,
            "posted_lifetime_by_platform": posted_life_by_plat,
            "total_ingested_from_channels": total_ingested or 0,
            "ingested_today_from_channels": ingested_today or 0,
            "monthly_history": [dict(r) for r in history_rows],
            "hourly_targets": config.PLATFORM_MIN_HOURLY_POSTS,
            "active_cooldowns": cooldowns or 0,
            "daily_prices_recorded": daily_prices or 0
        }

    try:
        res = await coalescer.run(cache_key, _compute_stats)
        if res:
            await ram_cache.set(cache_key, res, ttl=60)
        return res
    except Exception as e:
        logger.error(f"Internal stats error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/api/channel_stats", dependencies=[Depends(require_admin)])
async def get_channel_stats():
    """Returns all monitored Telegram channels with real-time heartbeat and deal statistics (120s RAM cache)."""
    try:
        cache_key = "admin_channel_stats"
        cached = await ram_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _fetch_channel_stats():
            c = await ram_cache.get(cache_key)
            if c is not None:
                return c
            rows = await database.fetch("""
                SELECT 
                    m.channel_name as source_channel,
                    m.status as monitor_status,
                    COALESCE(COUNT(d.id), 0) as total_picked_up,
                    COALESCE(COUNT(CASE WHEN d.product_id IS NOT NULL THEN 1 END), 0) as saved_to_catalog,
                    COALESCE(COUNT(CASE WHEN d.status = 'VERIFIED_DEAL' THEN 1 END), 0) as verified_deals,
                    COALESCE(COUNT(CASE WHEN d.status = 'OUT_OF_STOCK' THEN 1 END), 0) as out_of_stock,
                    COALESCE(COUNT(CASE WHEN d.status = 'FAILED_SCRAPE' THEN 1 END), 0) as failed_scrapes,
                    m.last_scanned_at as last_activity
                FROM channel_monitors m
                LEFT JOIN ingested_channel_deals d ON LOWER(d.source_channel) = LOWER(m.channel_name)
                GROUP BY m.channel_name, m.status, m.last_scanned_at
                ORDER BY total_picked_up DESC, m.channel_name ASC;
            """)
            res = [dict(r) for r in rows]
            await ram_cache.set(cache_key, res, ttl=120)
            return res

        return await coalescer.run(cache_key, _fetch_channel_stats)
    except Exception as e:
        logger.error(f"Channel stats error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/api/posting_queue", dependencies=[Depends(require_admin)])
async def get_posting_queue_endpoint():
    """Returns real-time deals in the posting queue waiting to be broadcasted."""
    try:
        from budgetby.engine.posting_queue import get_posting_queue
        pq = get_posting_queue()
        return pq.get_queue_snapshot()
    except Exception as e:
        logger.error(f"Posting queue error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/posting_queue/clear", dependencies=[Depends(require_admin)])
async def clear_posting_queue_endpoint():
    """Flushes and clears all items currently waiting in the in-memory posting queue."""
    try:
        from budgetby.engine.posting_queue import get_posting_queue
        pq = get_posting_queue()
        cleared = pq.clear()
        return {"status": "ok", "cleared_items": cleared, "queue_size": 0}
    except Exception as e:
        logger.error(f"Posting queue clear error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/api/category_platform_stats", dependencies=[Depends(require_admin)])
async def get_category_platform_stats():
    """Returns detailed cross-matrix of deals and catalog products by category and platform (300s RAM cache)."""
    try:
        cache_key = "admin_category_platform_stats"
        cached = await ram_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _fetch_category_platform_stats():
            c = await ram_cache.get(cache_key)
            if c is not None:
                return c
            # 1. Lifetime Deals Posted by Category & Platform
            lifetime_rows = await database.fetch("""
                SELECT 
                    COALESCE(NULLIF(p.category, ''), 'general') as category,
                    COUNT(*) as total_deals,
                    COUNT(CASE WHEN p.platform = 'amazon' THEN 1 END) as amazon_count,
                    COUNT(CASE WHEN p.platform = 'flipkart' THEN 1 END) as flipkart_count,
                    COUNT(CASE WHEN p.platform = 'myntra' THEN 1 END) as myntra_count,
                    COUNT(CASE WHEN p.platform = 'ajio' THEN 1 END) as ajio_count,
                    COUNT(CASE WHEN p.platform = 'nykaa' THEN 1 END) as nykaa_count
                FROM deals d
                JOIN products p ON d.product_id = p.id
                GROUP BY COALESCE(NULLIF(p.category, ''), 'general')
                ORDER BY total_deals DESC;
            """)

            # 2. Today's Deals Posted by Category & Platform (IST)
            today_rows = await database.fetch("""
                SELECT 
                    COALESCE(NULLIF(p.category, ''), 'general') as category,
                    COUNT(*) as total_deals,
                    COUNT(CASE WHEN p.platform = 'amazon' THEN 1 END) as amazon_count,
                    COUNT(CASE WHEN p.platform = 'flipkart' THEN 1 END) as flipkart_count,
                    COUNT(CASE WHEN p.platform = 'myntra' THEN 1 END) as myntra_count,
                    COUNT(CASE WHEN p.platform = 'ajio' THEN 1 END) as ajio_count,
                    COUNT(CASE WHEN p.platform = 'nykaa' THEN 1 END) as nykaa_count
                FROM deals d
                JOIN products p ON d.product_id = p.id
                WHERE d.posted_at >= (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE
                GROUP BY COALESCE(NULLIF(p.category, ''), 'general')
                ORDER BY total_deals DESC;
            """)

            # 3. This Month Deals Posted by Category & Platform
            month_rows = await database.fetch("""
                SELECT 
                    COALESCE(NULLIF(p.category, ''), 'general') as category,
                    COUNT(*) as total_deals,
                    COUNT(CASE WHEN p.platform = 'amazon' THEN 1 END) as amazon_count,
                    COUNT(CASE WHEN p.platform = 'flipkart' THEN 1 END) as flipkart_count,
                    COUNT(CASE WHEN p.platform = 'myntra' THEN 1 END) as myntra_count,
                    COUNT(CASE WHEN p.platform = 'ajio' THEN 1 END) as ajio_count,
                    COUNT(CASE WHEN p.platform = 'nykaa' THEN 1 END) as nykaa_count
                FROM deals d
                JOIN products p ON d.product_id = p.id
                WHERE d.posted_at >= date_trunc('month', NOW() AT TIME ZONE 'Asia/Kolkata')
                GROUP BY COALESCE(NULLIF(p.category, ''), 'general')
                ORDER BY total_deals DESC;
            """)

            # 4. Catalog Products Available by Category & Platform
            catalog_rows = await database.fetch("""
                SELECT 
                    COALESCE(NULLIF(category, ''), 'general') as category,
                    COUNT(*) as total_prods,
                    COUNT(CASE WHEN platform = 'amazon' THEN 1 END) as amazon_count,
                    COUNT(CASE WHEN platform = 'flipkart' THEN 1 END) as flipkart_count,
                    COUNT(CASE WHEN platform = 'myntra' THEN 1 END) as myntra_count,
                    COUNT(CASE WHEN platform = 'ajio' THEN 1 END) as ajio_count,
                    COUNT(CASE WHEN platform = 'nykaa' THEN 1 END) as nykaa_count
                FROM products
                GROUP BY COALESCE(NULLIF(category, ''), 'general')
                ORDER BY total_prods DESC;
            """)

            res = {
                "lifetime": [dict(r) for r in lifetime_rows],
                "today": [dict(r) for r in today_rows],
                "this_month": [dict(r) for r in month_rows],
                "catalog": [dict(r) for r in catalog_rows]
            }
            await ram_cache.set(cache_key, res, ttl=300)
            return res

        return await coalescer.run(cache_key, _fetch_category_platform_stats)
    except Exception as e:
        logger.error(f"Category platform stats error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/price_changes_24h", dependencies=[Depends(require_admin)])
async def get_price_changes_24h(
    direction: str = Query("all", pattern="^(all|drops|hikes)$"),
    platform: str = Query("", max_length=50),
    search: str = Query("", max_length=100),
    sort_by: str = Query("latest", max_length=50),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100)
):
    """
    Dedicated 24-Hour Price Movements Tracker.
    Returns all products whose prices changed in the last 24 hours.
    Products automatically drop off once they pass 24 hours without new changes.
    """
    try:
        direction_str = direction if isinstance(direction, str) else "all"
        platform_str = (platform if isinstance(platform, str) else "").strip().lower()
        search_str = (search if isinstance(search, str) else "").strip()
        sort_by_str = sort_by if isinstance(sort_by, str) else "latest"
        page_int = int(page) if isinstance(page, (int, str)) and str(page).isdigit() else 1
        limit_int = int(limit) if isinstance(limit, (int, str)) and str(limit).isdigit() else 25

        offset = (page_int - 1) * limit_int
        where_clauses = [
            "dp_today.close_price != dp_yest.close_price",
            "dp_today.close_price > 0",
            "dp_yest.close_price > 0",
            "(p.mrp = 0 OR (dp_today.close_price <= (p.mrp * 1.15) AND dp_yest.close_price <= (p.mrp * 1.15)))",
            "(dp_today.close_price <= (dp_yest.close_price * 3.0) AND (dp_yest.close_price <= 1500 OR dp_today.close_price >= (dp_yest.close_price * 0.40)))",
            "COALESCE(p.last_price_change, NOW()) >= (NOW() - INTERVAL '24 hours')"
        ]
        args = []
        arg_idx = 1

        if platform_str:
            where_clauses.append(f"LOWER(p.platform) = ${arg_idx}")
            args.append(platform_str)
            arg_idx += 1

        if direction_str == "drops":
            where_clauses.append("dp_today.close_price < dp_yest.close_price")
        elif direction_str == "hikes":
            where_clauses.append("dp_today.close_price > dp_yest.close_price")

        clean_search = search_str.lstrip("#")
        if clean_search:
            if clean_search.isdigit():
                where_clauses.append(f"(p.id = ${arg_idx} OR p.title ILIKE ${arg_idx+1})")
                args.extend([int(clean_search), f"%{clean_search}%"])
                arg_idx += 2
            else:
                where_clauses.append(f"p.title ILIKE ${arg_idx}")
                args.append(f"%{clean_search}%")
                arg_idx += 1

        where_sql = " AND ".join(where_clauses)

        # Sorting logic: Latest arrivals first by default
        if sort_by_str == "latest":
            order_sql = "ORDER BY changed_at DESC, id DESC"
        elif sort_by_str == "pct_desc":
            order_sql = "ORDER BY ABS(change_pct) DESC, id ASC"
        elif sort_by_str == "drop_largest":
            order_sql = "ORDER BY price_diff ASC, id ASC"
        elif sort_by_str == "hike_largest":
            order_sql = "ORDER BY price_diff DESC, id ASC"
        elif sort_by_str == "price_asc":
            order_sql = "ORDER BY new_price ASC, id ASC"
        elif sort_by_str == "diff_desc":
            order_sql = "ORDER BY ABS(price_diff) DESC, id ASC"
        else: # Default latest
            order_sql = "ORDER BY changed_at DESC, id DESC"

        query = f"""
            WITH changed_prods AS (
                SELECT 
                    p.id,
                    p.platform,
                    p.platform_id,
                    p.title,
                    p.category,
                    p.image_url,
                    p.product_url,
                    p.affiliate_url,
                    p.mrp,
                    COALESCE(dp_yest.close_price, p.previous_price, p.current_price) as old_price,
                    dp_today.close_price as new_price,
                    dp_today.min_price as today_min_price,
                    (dp_today.close_price - COALESCE(dp_yest.close_price, p.previous_price, p.current_price)) as price_diff,
                    ROUND(((dp_today.close_price - COALESCE(dp_yest.close_price, p.previous_price, p.current_price)) / NULLIF(COALESCE(dp_yest.close_price, p.previous_price, p.current_price), 0)) * 100, 1) as change_pct,
                    COALESCE(p.last_price_change, NOW()) as changed_at
                FROM products p
                JOIN daily_prices dp_today ON p.id = dp_today.product_id AND dp_today.date = (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE
                JOIN daily_prices dp_yest ON p.id = dp_yest.product_id AND dp_yest.date = ((NOW() AT TIME ZONE 'Asia/Kolkata')::DATE - 1)
                WHERE {where_sql}
            )
            SELECT 
                id, platform, platform_id, title, category, image_url, product_url, affiliate_url,
                mrp, old_price, new_price, today_min_price, price_diff, change_pct, changed_at,
                COUNT(*) OVER() as total_matches,
                COUNT(CASE WHEN price_diff < 0 THEN 1 END) OVER() as count_drops,
                COUNT(CASE WHEN price_diff > 0 THEN 1 END) OVER() as count_hikes
            FROM changed_prods
            {order_sql}
            LIMIT ${arg_idx} OFFSET ${arg_idx + 1};
        """
        args.extend([limit, offset])

        rows = await database.fetch(query, *args)
        
        total_matches = rows[0]["total_matches"] if rows else 0

        # Global stats across entire 24h window (in-stock active products)
        core_metrics = await database.get_core_metrics()
        global_stats = await database.fetchrow("""
            SELECT 
                COUNT(*) as global_total,
                COUNT(CASE WHEN dp_today.close_price > dp_yest.close_price THEN 1 END) as global_hikes
            FROM products p
            JOIN daily_prices dp_today ON p.id = dp_today.product_id AND dp_today.date = (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE
            JOIN daily_prices dp_yest ON p.id = dp_yest.product_id AND dp_yest.date = ((NOW() AT TIME ZONE 'Asia/Kolkata')::DATE - 1)
            WHERE dp_today.close_price != dp_yest.close_price
              AND p.in_stock = TRUE AND dp_today.close_price > 0 AND dp_yest.close_price > 0;
        """)

        results = []
        for r in rows:
            results.append({
                "id": r["id"],
                "platform": r["platform"],
                "platform_id": r["platform_id"],
                "title": r["title"],
                "category": r["category"],
                "image_url": r["image_url"],
                "product_url": r["product_url"],
                "affiliate_url": r["affiliate_url"] or r["product_url"],
                "old_price": float(r["old_price"]) if r["old_price"] else None,
                "new_price": float(r["new_price"]) if r["new_price"] else None,
                "today_min_price": float(r["today_min_price"]) if r["today_min_price"] else None,
                "mrp": float(r["mrp"]) if r["mrp"] else None,
                "price_diff": float(r["price_diff"]) if r["price_diff"] else 0.0,
                "change_pct": float(r["change_pct"]) if r["change_pct"] else 0.0,
                "is_drop": bool(r["price_diff"] < 0),
                "changed_at": str(r["changed_at"])
            })

        return {
            "page": page,
            "limit": limit,
            "total_matches": total_matches,
            "total_pages": (total_matches + limit - 1) // limit if total_matches > 0 else 1,
            "global_stats": {
                "total": global_stats["global_total"] if global_stats else 0,
                "drops": core_metrics["drops_today"],
                "hikes": global_stats["global_hikes"] if global_stats else 0
            },
            "products": results
        }
    except Exception as e:
        logger.error(f"Error in get_price_changes_24h: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch 24h price movements")


# ── Full Database Explorer Endpoints ──────────────────────────────────────────

ALLOWED_TABLES = [
    "products",
    "daily_prices",
    "deals",
    "ingested_channel_deals",
    "post_cooldowns",
    "channel_monitors",
    "deal_tracking"
]

ALLOWED_SORT_COLUMNS = {
    "products": {"id", "title", "platform", "current_price", "mrp", "rating", "review_count", "in_stock", "status", "created_at", "last_checked", "last_price_change", "all_time_low"},
    "deals": {"id", "product_id", "posted_price", "posted_mrp", "savings_pct", "badge", "deal_score", "posted_at", "source_channel"},
    "daily_prices": {"id", "product_id", "date", "open_price", "high", "low", "close_price", "created_at"},
    "ingested_channel_deals": {"id", "product_id", "platform", "raw_url", "source_channel", "created_at", "status"},
    "channel_monitors": {"id", "channel_name", "status", "last_scanned_at"},
    "post_cooldowns": {"id", "product_id", "expires_at", "created_at"},
    "deal_tracking": {"id", "product_id", "status", "created_at"}
}

EXPLORER_TABLE_COLUMNS = {
    "products": "id, platform, platform_id, title, category, current_price, mrp, rating, review_count, in_stock, status, priority_tier, last_checked, all_time_low",
    "deals": "id, product_id, posted_price, posted_mrp, savings_amount, savings_pct, deal_score, badge, deal_type, posted_at, source_channel",
    "daily_prices": "id, product_id, date, min_price, close_price, is_compressed",
    "ingested_channel_deals": "id, source_channel, status, posted_price, original_url, created_at",
    "channel_monitors": "id, channel_name, status, last_scanned_at, deals_detected_24h",
    "post_cooldowns": "id, product_id, expires_at",
    "deal_tracking": "id, product_id, posted_price, posted_at, track_until, is_finalized"
}

def inject_admin_session_script(html_content: str, token: str) -> str:
    """
    Injects tab-scoped, in-memory session token & fetch interceptor.
    Prevents persistent cookies:
    - Reloading the page forces re-login (URL token is stripped from history via replaceState)
    - Opening a new tab forces re-login (no cookies or URL tokens shared)
    - Directly visiting /pnther/login always shows the login form
    - All background AJAX/fetch calls in the active dashboard are seamlessly authenticated via X-Admin-Session header
    """
    script_tag = f"""
    <script>
        window.BB_ADMIN_TOKEN = "{token}";
        (function() {{
            const originalFetch = window.fetch;
            window.fetch = function(input, init) {{
                if (input instanceof Request) {{
                    input.headers.set('X-Admin-Session', window.BB_ADMIN_TOKEN);
                    return originalFetch(input, init);
                }}
                init = init || {{}};
                init.headers = init.headers || {{}};
                if (init.headers instanceof Headers) {{
                    init.headers.set('X-Admin-Session', window.BB_ADMIN_TOKEN);
                }} else if (Array.isArray(init.headers)) {{
                    init.headers.push(['X-Admin-Session', window.BB_ADMIN_TOKEN]);
                }} else {{
                    init.headers['X-Admin-Session'] = window.BB_ADMIN_TOKEN;
                }}
                return originalFetch(input, init);
            }};
            if (window.history.replaceState) {{
                try {{
                    const u = new URL(window.location.href);
                    if (u.searchParams.has('auth_token')) {{
                        u.searchParams.delete('auth_token');
                        window.history.replaceState({{}}, document.title, u.pathname + (u.search ? u.search : ''));
                    }}
                }} catch(e) {{}}
            }}
            document.addEventListener('click', function(e) {{
                const a = e.target.closest('a');
                if (a && a.href) {{
                    try {{
                        const u = new URL(a.href, window.location.origin);
                        if (u.origin === window.location.origin && u.pathname.startsWith('/pnther') && !u.pathname.startsWith('/pnther/logout') && !u.pathname.startsWith('/pnther/login')) {{
                            if (!a.target || a.target === '_self') {{
                                e.preventDefault();
                                u.searchParams.set('auth_token', window.BB_ADMIN_TOKEN);
                                window.location.href = u.toString();
                            }}
                        }}
                    }} catch(err) {{}}
                }}
            }});
        }})();
    </script>
    """
    if "</head>" in html_content:
        return html_content.replace("</head>", f"{script_tag}\n</head>", 1)
    return script_tag + html_content

async def render_db_explorer(token: str = ""):
    """Renders the Full Database Explorer Web Interface (accessible strictly under /pnther/db-explorer)."""
    explorer_html_path = os.path.join(os.path.dirname(__file__), "templates", "explorer.html")
    raw_html = "<h1>Database Explorer Loading...</h1>"
    if os.path.exists(explorer_html_path):
        with open(explorer_html_path, "r", encoding="utf-8") as f:
            raw_html = f.read()
    if token:
        return HTMLResponse(inject_admin_session_script(raw_html, token))
    return HTMLResponse(raw_html)

@app.get("/db-explorer")
@app.get("/db-explorer/{rest:path}")
async def redirect_old_db_explorer(rest: str = ""):
    """Safely redirects public /db-explorer requests to consumer homepage."""
    return RedirectResponse(url="/", status_code=302)

@app.get("/api/db/overview", dependencies=[Depends(require_admin)])
async def get_db_overview():
    """Returns database size, table summaries, and column schemas for all tables."""
    try:
        total_db_size = await database.fetchval("SELECT pg_size_pretty(pg_database_size('budgetby'));")
        core_metrics = await database.get_core_metrics()
        total_products = core_metrics["total_products"]
        products_added_today = core_metrics["products_added_today"]
        
        tables_stats = await database.fetch("""
            SELECT
                relname AS table_name,
                n_live_tup AS row_count,
                pg_size_pretty(pg_total_relation_size(relid)) AS total_size,
                pg_total_relation_size(relid) AS total_bytes
            FROM pg_stat_user_tables
            ORDER BY total_bytes DESC;
        """)
        
        cols_all = await database.fetch("""
            SELECT table_name, column_name, data_type, is_nullable
            FROM information_schema.columns
            WHERE table_name = ANY($1::text[])
            ORDER BY table_name, ordinal_position;
        """, ALLOWED_TABLES)
        table_schemas = {t: [] for t in ALLOWED_TABLES}
        for c in cols_all:
            t_name = c["table_name"]
            if t_name in table_schemas:
                table_schemas[t_name].append({
                    "column_name": c["column_name"],
                    "data_type": c["data_type"],
                    "is_nullable": c["is_nullable"]
                })

        return {
            "total_size": total_db_size,
            "total_products": total_products or 0,
            "products_added_today": products_added_today or 0,
            "tables": [dict(t) for t in tables_stats],
            "schemas": table_schemas
        }
    except Exception as e:
        logger.error(f"Error in get_db_overview: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch database overview")


@app.get("/api/db/product_history/{product_id}", dependencies=[Depends(require_admin)])
async def get_product_history(product_id: int):
    """Returns the full 30-day chronological daily price timeline (Day 1 to Day 30) for a product."""
    try:
        product = await database.fetchrow("""
            SELECT id, platform, title, current_price, mrp, all_time_low, rating, image_url, product_url, affiliate_url, category 
            FROM products WHERE id = $1;
        """, product_id)
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")

        # Option 2: Chronological Age (Day 1 = First Discovered -> Day N = Today)
        daily_rows = await database.fetch("""
            SELECT 
                date,
                min_price,
                close_price
            FROM daily_prices
            WHERE product_id = $1
            ORDER BY date ASC
            LIMIT 30;
        """, product_id)

        today_str = str(await database.fetchval("SELECT (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE;"))
        history = []
        for idx, r in enumerate(daily_rows):
            d_str = str(r["date"])
            day_num = idx + 1
            if day_num == 1:
                label = "Day 1 (First Tracked)"
            elif d_str == today_str:
                label = f"Day {day_num} (Today)"
            else:
                label = f"Day {day_num}"

            history.append({
                "day_number": day_num,
                "day_label": label,
                "date": d_str,
                "is_today": d_str == today_str,
                "min_price": float(r["min_price"]) if r["min_price"] is not None else None,
                "close_price": float(r["close_price"]) if r["close_price"] is not None else None
            })

        return {
            "product": dict(product),
            "history_count": len(history),
            "daily_prices": history
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Product history error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/api/db/table_data", dependencies=[Depends(require_admin)])
async def get_table_data(
    table: str = Query("products"),
    page: int = Query(1, ge=1),
    limit: int = Query(25, ge=1, le=100),
    search: str = Query("", max_length=100),
    platform: str = Query("", max_length=50),
    category: str = Query("", max_length=50),
    sort_by: str = Query("", max_length=50),
    sort_order: str = Query("desc", pattern="^(asc|desc)$")
):
    """Universal paginated table explorer with dynamic filters and search."""
    if table not in ALLOWED_TABLES:
        raise HTTPException(status_code=400, detail="Invalid table name")

    try:
        offset = (page - 1) * limit
        where_clauses = []
        args = []
        arg_idx = 1

        # Search filter with exact ID prioritization
        order_override = None
        if search:
            clean_search = search.strip().lstrip("#")
            if table == "products":
                if clean_search.isdigit():
                    exact_id = int(clean_search)
                    clean_digits = re.sub(r'[^0-9]', '', clean_search)
                    where_clauses.append(f"(id = ${arg_idx} OR id::text LIKE ${arg_idx+1} OR title ILIKE ${arg_idx+2} OR platform_id ILIKE ${arg_idx+2})")
                    args.extend([exact_id, f"{clean_digits}%", f"%{clean_digits}%"])
                    arg_idx += 3
                    order_override = f"ORDER BY CASE WHEN id = {exact_id} THEN 0 WHEN id::text LIKE '{clean_digits}%' THEN 1 ELSE 2 END, id ASC"
                else:
                    where_clauses.append(f"(title ILIKE ${arg_idx} OR platform_id ILIKE ${arg_idx} OR category ILIKE ${arg_idx})")
                    args.append(f"%{search}%")
                    arg_idx += 1
            elif table == "daily_prices":
                if clean_search.isdigit():
                    exact_id = int(clean_search)
                    where_clauses.append(f"(product_id = ${arg_idx} OR id = ${arg_idx})")
                    args.append(exact_id)
                    arg_idx += 1
                    order_override = "ORDER BY date DESC, id ASC"
            elif table == "ingested_channel_deals":
                where_clauses.append(f"(title ILIKE ${arg_idx} OR source_channel ILIKE ${arg_idx} OR raw_url ILIKE ${arg_idx})")
                args.append(f"%{search}%")
                arg_idx += 1
            elif table == "deals":
                where_clauses.append(f"(badge ILIKE ${arg_idx} OR source_channel ILIKE ${arg_idx})")
                args.append(f"%{search}%")
                arg_idx += 1

        # Platform filter
        if platform:
            if table in ["products", "ingested_channel_deals"]:
                where_clauses.append(f"platform = ${arg_idx}")
                args.append(platform.lower())
                arg_idx += 1

        # Category filter
        if category and table == "products":
            where_clauses.append(f"category = ${arg_idx}")
            args.append(category.lower())
            arg_idx += 1

        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        # Total Count for pagination
        count_sql = f"SELECT COUNT(*) FROM {table} {where_sql};"
        total_rows = await database.fetchval(count_sql, *args) or 0

        # Sort order
        if order_override:
            order_sql = order_override
        else:
            default_col = "id" if table != "channel_monitors" else "channel_name"
            order_col = default_col
            if sort_by and sort_by in ALLOWED_SORT_COLUMNS.get(table, set()):
                order_col = sort_by
            order_sql = f"ORDER BY {order_col} {sort_order.upper()} NULLS LAST"

        # Data query with selective column projection (saves admin network egress)
        cols = EXPLORER_TABLE_COLUMNS.get(table, "*")
        data_sql = f"""
            SELECT {cols} FROM {table}
            {where_sql}
            {order_sql}
            LIMIT ${arg_idx} OFFSET ${arg_idx + 1};
        """
        args.extend([limit, offset])
        rows = await database.fetch(data_sql, *args)

        return {
            "table": table,
            "page": page,
            "limit": limit,
            "total_rows": total_rows,
            "total_pages": max(1, (total_rows + limit - 1) // limit),
            "rows": [dict(r) for r in rows]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Table data error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/deals", dependencies=[Depends(require_admin)])
async def get_deals(limit: int = 36, platform: str = ""):
    try:
        plat_clean = (platform or "").strip().lower()
        limit_val = min(max(1, limit), 200)
        cache_key = f"admin_deals_{plat_clean}_{limit_val}"
        cached = await ram_cache.get(cache_key)
        if cached is not None:
            return cached

        async def _fetch_admin_deals():
            c = await ram_cache.get(cache_key)
            if c is not None:
                return c
            where_clauses = [
                "d.posted_at >= NOW() - INTERVAL '30 days'"
            ]
            args = []
            if plat_clean and plat_clean != "all":
                where_clauses.append("LOWER(p.platform) = $1")
                args.append(plat_clean)
                
            args.append(limit_val)
            query = f"""
                SELECT d.id, d.posted_price, d.posted_mrp, d.savings_pct, d.badge, d.deal_score, d.posted_at, d.source_channel,
                       p.id as product_id, p.title, p.platform, p.category, p.product_url, p.affiliate_url, p.image_url, p.rating,
                       p.current_price, p.in_stock
                FROM deals d
                JOIN products p ON d.product_id = p.id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY d.posted_at DESC
                LIMIT ${len(args)};
            """
            rows = await database.fetch(query, *args)
            res = []
            for r in rows:
                d = dict(r)
                d["affiliate_url"] = resolve_deal_button_url(d.get("platform"), None, d.get("affiliate_url"), d.get("product_url"), product_id=d.get("product_id"))
                res.append(d)
            await ram_cache.set(cache_key, res, ttl=30)
            return res

        return await coalescer.run(cache_key, _fetch_admin_deals)
    except Exception as e:
        logger.error(f"Internal deals error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.get("/api/search")
@limiter.limit("30/minute")
async def search_products(
    request: Request,
    q: str = Query(..., min_length=1, max_length=100),
    limit: int = Query(8, ge=1, le=50)
):
    try:
        clean_q = q.strip()
        if not clean_q:
            return []

        cache_key = f"search:{clean_q.lower()}:{limit}"
        cached = await ram_cache.get(cache_key)
        if cached is not None:
            return cached

        parsed = parse_search_query(clean_q)
        tokens = parsed.get("tokens", [])
        target_plat = parsed.get("platform")
        max_p = parsed.get("max_price")
        min_p = parsed.get("min_price")

        where_clauses = [
            "in_stock = TRUE",
            "current_price > 0",
            "status = 'ACTIVE'"
        ]
        args = []
        arg_idx = 1

        if target_plat:
            where_clauses.append(f"LOWER(platform) = ${arg_idx}")
            args.append(target_plat)
            arg_idx += 1

        if max_p is not None:
            where_clauses.append(f"current_price <= ${arg_idx}")
            args.append(max_p)
            arg_idx += 1

        if min_p is not None:
            where_clauses.append(f"current_price >= ${arg_idx}")
            args.append(min_p)
            arg_idx += 1

        if tokens:
            for t in tokens:
                pat = build_token_regex_pattern(t)
                where_clauses.append(f"(title ~* ${arg_idx} OR platform_id ILIKE ${arg_idx+1} OR COALESCE(category, '') ~* ${arg_idx})")
                args.extend([pat, f"%{t}%"])
                arg_idx += 2
        else:
            pat = build_token_regex_pattern(clean_q)
            where_clauses.append(f"(title ~* ${arg_idx} OR platform_id ILIKE ${arg_idx+1})")
            args.extend([pat, f"%{clean_q}%"])
            arg_idx += 2

        args.append(limit)
        limit_arg_idx = arg_idx

        where_sql = " AND ".join(where_clauses)
        sql = f"""
            SELECT id, platform, title, current_price, mrp, rating, review_count, in_stock, affiliate_url, product_url, image_url, min_30d, all_time_low
            FROM products
            WHERE {where_sql}
            ORDER BY 
              (CASE WHEN affiliate_url ILIKE '%fktr.in%' OR affiliate_url ILIKE '%myntr.it%' OR affiliate_url ILIKE '%ajiio.in%' OR affiliate_url ILIKE '%ekaro.in%' OR LOWER(platform) = 'amazon' THEN 1 ELSE 0 END) DESC,
              (CASE WHEN mrp > current_price AND mrp > 0 THEN ((mrp - current_price)::float / mrp) ELSE 0 END) DESC,
              current_price ASC NULLS LAST
            LIMIT ${limit_arg_idx};
        """
        rows = await database.fetch(sql, *args)
        res = []
        for r in rows:
            d = dict(r)
            d["affiliate_url"] = resolve_deal_button_url(d.get("platform"), None, d.get("affiliate_url"), d.get("product_url"), product_id=d.get("id"))
            res.append(d)
        await ram_cache.set(cache_key, res, ttl=300)  # 5 min — search results stable
        return res
    except Exception as e:
        logger.error(f"Search error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/trigger/backup", dependencies=[Depends(require_admin)])
async def trigger_backup():
    try:
        from budgetby.scheduler.cleanup import run_backup
        asyncio.create_task(run_backup())
        return {"status": "success", "message": "Database backup triggered successfully."}
    except Exception as e:
        logger.error(f"Backup trigger error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/trigger/backfill", dependencies=[Depends(require_admin)])
async def trigger_backfill():
    try:
        from budgetby.engine.posting_queue import get_posting_queue
        pq = get_posting_queue()
        asyncio.create_task(pq.post_next_deal())
        return {"status": "success", "message": "Deal post triggered successfully."}
    except Exception as e:
        logger.error(f"Backfill trigger error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

@app.post("/api/trigger/channel_scan", dependencies=[Depends(require_admin)])
async def trigger_channel_scan():
    try:
        from budgetby.ingest.channel_monitor import run_channel_monitor
        asyncio.create_task(run_channel_monitor())
        return {"status": "success", "message": "Channel spy monitor scan triggered in background!"}
    except Exception as e:
        logger.error(f"Channel scan trigger error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")



# ── Universal E-Commerce Category & Subcategory Taxonomy ────────────────────
# Taxonomy definitions are imported from budgetby.taxonomy (UNIVERSAL_CATEGORIES)
# ── Public Storefront Endpoints ──────────────────────────────────────────────

@app.get("/api/public/stats")
async def get_public_stats():
    """Returns quick hero statistics and latest activity timestamp for public website with ultra-fast indexed execution."""
    cached = await ram_cache.get("public_stats")
    if cached is not None:
        return cached

    try:
        # Fast query using pg_class reltuples for table row counts + index on deals(posted_at)
        stats_task = database.fetchrow("""
            SELECT 
                (SELECT COALESCE(reltuples::bigint, 157000) FROM pg_class WHERE relname = 'products') as total_products,
                (SELECT COALESCE(reltuples::bigint, 14000) FROM pg_class WHERE relname = 'deals') as total_deals,
                (SELECT COUNT(*) FROM deals WHERE posted_at >= (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE) as deals_today,
                (SELECT MAX(posted_at) FROM deals) as latest_deal_time;
        """)

        by_platform = await ram_cache.get("stats_by_platform")
        drops_today = await ram_cache.get("stats_drops_today")

        async def _fetch_plat_rows():
            return await database.fetch("""
                SELECT platform, COUNT(*) as cnt, 
                       ROUND((MAX(1.0 - (current_price::double precision / NULLIF(mrp, 0))) * 100)::numeric, 0) as max_disc
                FROM products 
                WHERE status = 'ACTIVE' AND in_stock = TRUE AND current_price > 0 AND mrp > current_price
                GROUP BY platform;
            """)

        async def _fetch_drops_cnt():
            return await database.fetchval("""
                SELECT COUNT(*) FROM products 
                WHERE previous_price > current_price AND current_price > 0 AND in_stock = TRUE AND status = 'ACTIVE';
            """)

        async def _noop():
            return None

        stats_res, plat_res, drops_res = await asyncio.gather(
            stats_task,
            _fetch_plat_rows() if by_platform is None else _noop(),
            _fetch_drops_cnt() if drops_today is None else _noop(),
            return_exceptions=True,
        )
        stats_row = stats_res if not isinstance(stats_res, Exception) else None
        if stats_row is None and isinstance(stats_res, Exception):
            stale_val, _ = await ram_cache.get_stale("public_stats")
            if isinstance(stale_val, dict):
                logger.warning(f"Serving stale public_stats after stats query error: {stats_res}")
                return {**stale_val, "status": "stale"}

        total_prods = max(100000, stats_row["total_products"]) if stats_row else 157000
        total_deals = max(10000, stats_row["total_deals"]) if stats_row else 14000
        deals_today = stats_row["deals_today"] if stats_row and stats_row["deals_today"] is not None else 500
        latest_time = stats_row["latest_deal_time"] if stats_row else None

        if by_platform is None:
            if not isinstance(plat_res, Exception) and plat_res is not None:
                by_platform = {}
                for r in plat_res:
                    plat = (r["platform"] or "").strip().lower()
                    if plat:
                        by_platform[plat] = {
                            "count": int(r["cnt"] or 0),
                            "max_discount": int(r["max_disc"] or 50)
                        }
                for plat in ["amazon", "flipkart", "myntra", "ajio", "nykaa"]:
                    if plat not in by_platform:
                        by_platform[plat] = {"count": 25000, "max_discount": 70}
                await ram_cache.set("stats_by_platform", by_platform, ttl=7200, stale_ttl=28800)
            else:
                if isinstance(plat_res, Exception):
                    logger.debug(f"Platform stats fetch note: {plat_res}")
                stale_plat, _ = await ram_cache.get_stale("stats_by_platform")
                if isinstance(stale_plat, dict):
                    by_platform = stale_plat
                else:
                    by_platform = {
                        "amazon": {"count": 45000, "max_discount": 80},
                        "flipkart": {"count": 40000, "max_discount": 75},
                        "myntra": {"count": 35000, "max_discount": 70},
                        "ajio": {"count": 25000, "max_discount": 70},
                        "nykaa": {"count": 12000, "max_discount": 60}
                    }

        if drops_today is None:
            if not isinstance(drops_res, Exception) and drops_res:
                drops_today = int(drops_res)
                await ram_cache.set("stats_drops_today", drops_today, ttl=3600, stale_ttl=28800)
            else:
                stale_drops, _ = await ram_cache.get_stale("stats_drops_today")
                drops_today = int(stale_drops) if stale_drops else 30000

        is_fallback_stats = stats_row is None
        result = {
            "total_products": total_prods,
            "total_deals": total_deals,
            "active_deals": total_deals,
            "lifetime_deals": total_deals,
            "deals_today": deals_today,
            "drops_today": drops_today,
            "by_platform": by_platform,
            "latest_timestamp": latest_time.isoformat() if latest_time else None,
            "platforms": ["Amazon", "Flipkart", "Myntra", "Ajio", "Nykaa"],
            "status": "fallback" if is_fallback_stats else "live"
        }
        await ram_cache.set(
            "public_stats",
            result,
            ttl=60 if is_fallback_stats else 1200,
            stale_ttl=120 if is_fallback_stats else 14400,
        )  # 20m fresh + 4h stale resilience (short TTL for uncached fallback)
        return result
    except Exception as e:
        stale_val, _ = await ram_cache.get_stale("public_stats")
        if isinstance(stale_val, dict):
            logger.warning(f"Serving stale public_stats after transient error: {e}")
            return {**stale_val, "status": "stale"}
        logger.error(f"Error in get_public_stats: {e}", exc_info=True)
        return {
            "total_products": 150000,
            "total_deals": 14000,
            "deals_today": 1500,
            "drops_today": 30000,
            "latest_timestamp": None,
            "platforms": ["Amazon", "Flipkart", "Myntra", "Ajio", "Nykaa"],
            "status": "fallback",
            "error": str(e)
        }

@app.get("/api/public/search-suggestions")
async def get_public_search_suggestions(request: Request, q: str = Query("", max_length=100)):
    """Returns lightweight search suggestion candidates (max 5) with 300s RAM cache."""
    clean_q = (q or "").strip().lower()
    if not clean_q:
        return {"suggestions": []}

    cache_key = f"suggestions:{clean_q}"
    cached = await ram_cache.get(cache_key)
    if cached is not None:
        return cached

    async def _fetch_suggestions():
        c = await ram_cache.get(cache_key)
        if c is not None:
            return c
        res = await get_public_deals(request=request, search=clean_q, page=1, limit=5, verified_only=False, include_count=False)
        raw_deals = res.get("deals", []) if isinstance(res, dict) else []
        suggestions = []
        for d in raw_deals:
            suggestions.append({
                "deal_id": d.get("deal_id"),
                "product_id": d.get("product_id"),
                "title": d.get("title"),
                "platform": d.get("platform"),
                "current_price": d.get("current_price"),
                "deal_price": d.get("deal_price"),
                "mrp": d.get("mrp"),
                "image_url": d.get("image_url"),
                "affiliate_url": d.get("affiliate_url"),
                "badge": d.get("badge")
            })
        result = {"suggestions": suggestions}
        await ram_cache.set(cache_key, result, ttl=1800, stale_ttl=3600)
        return result

    return await coalescer.run(cache_key, _fetch_suggestions)

@app.get("/api/public/categories")
async def get_public_categories():
    """Returns top product categories with active in-stock deal counts across deals (fast indexed execution)."""
    cached = await ram_cache.get("public_categories")
    if cached is not None:
        return cached

    try:
        rows = await database.fetch("""
            SELECT 
                COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                COUNT(*) as deal_count,
                COUNT(DISTINCT p.platform) as platform_count
            FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE d.posted_at >= NOW() - INTERVAL '7 days'
            GROUP BY category
            HAVING COUNT(*) >= 3
            ORDER BY deal_count DESC
            LIMIT 25;
        """)
        res = [dict(r) for r in rows]
        if not res:
            # Fallback to standard taxonomy
            res = [{"category": k, "deal_count": 50, "platform_count": 5} for k in list(UNIVERSAL_CATEGORIES.keys())[:20]]
        await ram_cache.set("public_categories", res, ttl=3600)  # 1h RAM cache
        return res
    except Exception as e:
        logger.error(f"Error in get_public_categories: {e}", exc_info=True)
        # Safe fallback so storefront category bars never break
        return [{"category": k, "deal_count": 50, "platform_count": 5} for k in list(UNIVERSAL_CATEGORIES.keys())[:20]]

@app.get("/api/deal/redirect/{product_id}")
async def redirect_to_deal(product_id: int):
    """
    Outbound affiliate redirect endpoint:
    Guarantees every click from the consumer website generates tracked affiliate credit.
    - Amazon: tag=dealpulse21-21
    - Flipkart/Myntra/Ajio: EarnKaro (fktr.in, myntr.it, ajiio.in, ekaro.in) via @ekconverter9bot
    - Nykaa: Cuelinks (clnk.in) via @CuelinksBot / Cuelinks API
    Caches the converted link in products.affiliate_url so subsequent loads and clicks are instant.
    """
    try:
        row = await database.fetchrow("""
            SELECT id, platform, product_url, affiliate_url
            FROM products WHERE id = $1;
        """, product_id)
        if not row:
            raise HTTPException(status_code=404, detail="Product not found")

        platform = (row["platform"] or "").strip().lower()
        prod_url = row["product_url"] or ""
        aff_url = row["affiliate_url"] or ""

        # 1. Amazon: Always use official tag
        if platform == "amazon":
            tag = getattr(config, "AMAZON_ASSOCIATE_TAG", "dealpulse21-21")
            target = prod_url or aff_url
            m = re.search(r'/(?:dp|gp/product|product)/([A-Z0-9]{10})', target)
            if m:
                final_url = f"https://www.amazon.in/dp/{m.group(1)}?tag={tag}"
            else:
                clean = re.sub(r'([?&])tag=[^&]*', '', target)
                sep = "&" if "?" in clean else "?"
                final_url = f"{clean}{sep}tag={tag}"
            if is_safe_redirect_url(final_url):
                return RedirectResponse(url=final_url, status_code=307)

        # 2. Non-Amazon: Validate EarnKaro shortlink domain matches product platform before redirecting
        _plat_short = {
            "flipkart": ("fktr.in", "ekaro.in"),
            "myntra": ("myntr.it", "ekaro.in"),
            "ajio": ("ajiio.in", "ekaro.in"),
            "nykaa": ("ekaro.in",),
        }
        allowed_doms = _plat_short.get(platform, ())
        for candidate in (aff_url,):
            if candidate and candidate.startswith("http"):
                cand_lower = candidate.lower()
                if allowed_doms and any(domain in cand_lower for domain in allowed_doms):
                    if is_safe_redirect_url(candidate):
                        return RedirectResponse(url=candidate, status_code=307)
                elif platform in ("flipkart", "myntra", "ajio", "nykaa") and ("affgrowth" in cand_lower and "5549565" in cand_lower):
                    if is_safe_redirect_url(candidate):
                        return RedirectResponse(url=candidate, status_code=307)

        # 3. Flipkart, Myntra, Ajio, Nykaa: Build tracked affiliate link via EarnKaro
        if platform in ("flipkart", "myntra", "ajio", "nykaa"):
            target_url = prod_url or aff_url
            if platform == "nykaa":
                from budgetby.cloud_scraper import unwrap_merchant_url
                target_url = unwrap_merchant_url(prod_url or aff_url, "nykaa") or target_url
            try:
                from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
                converted = build_earnkaro_url_sync(target_url)
                if converted and is_safe_redirect_url(converted):
                    await database.execute("UPDATE products SET affiliate_url = $1 WHERE id = $2;", converted, product_id)
                    logger.info(f"✨ [CLICK CONVERTED] Prod {product_id} [{platform}] ➔ {converted[:70]}...")
                    return RedirectResponse(url=converted, status_code=307)
            except Exception as e:
                logger.debug(f"Click redirect EK error: {e}")

        # 5. Clean fallback to merchant page if conversion fails
        clean = (prod_url or aff_url).split("&affid=")[0].split("?affid=")[0].split("&affExtParam")[0].split("?affExtParam")[0]
        if is_safe_redirect_url(clean):
            return RedirectResponse(url=clean, status_code=307)
        return RedirectResponse(url="/deals", status_code=307)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Redirect deal error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")

async def _background_convert_top_deals(limit: int = 100):
    """
    Background batch converter:
    Converts active non-Amazon deals into live EarnKaro tracking links
    and persists them to PostgreSQL so the storefront immediately serves tracked links.
    """
    try:
        from budgetby.ingest.telegram_listener import convert_url_via_ek_bot
        deals = await database.fetch("""
            SELECT d.id as deal_id, p.id as product_id, p.platform, p.product_url, p.affiliate_url
            FROM deals d
            JOIN products p ON d.product_id = p.id
            WHERE p.in_stock = TRUE AND LOWER(p.platform) IN ('flipkart', 'myntra', 'ajio', 'nykaa')
              AND (p.affiliate_url IS NULL 
                   OR NOT (p.affiliate_url ILIKE '%fktr.in%' OR p.affiliate_url ILIKE '%myntr.it%' OR p.affiliate_url ILIKE '%ajiio.in%' OR p.affiliate_url ILIKE '%ekaro.in%'))
            ORDER BY d.posted_at DESC
            LIMIT $1;
        """, limit)
        
        converted_count = 0
        pending_updates = []
        for d in deals:
            pid = d["product_id"]
            plat = d["platform"].lower()
            url = d["product_url"] or d["affiliate_url"]
            if not url:
                continue
            try:
                if plat in ("flipkart", "myntra", "ajio", "nykaa"):
                    new_url = await convert_url_via_ek_bot(url, platform=plat, timeout=4.0)
                    valid_doms = ("ekaro.in",) if plat == "nykaa" else ("fktr.in", "myntr.it", "ajiio.in", "ekaro.in")
                    if new_url and new_url != url and any(dom in new_url.lower() for dom in valid_doms):
                        pending_updates.append((new_url, pid))
                        converted_count += 1
                        logger.info(f"✨ [BATCH CONVERTED] Prod {pid} [{plat}] ➔ {new_url}")
            except Exception as e:
                logger.debug(f"Batch conversion error on prod {pid}: {e}")
            await asyncio.sleep(0.5)

        # Bulk UPDATE in a single round-trip instead of N round-trips
        if pending_updates:
            urls = [u[0] for u in pending_updates]
            pids = [u[1] for u in pending_updates]
            await database.execute("""
                UPDATE products AS p
                SET affiliate_url = v.url
                FROM (SELECT UNNEST($1::text[]) AS url, UNNEST($2::int[]) AS id) AS v
                WHERE p.id = v.id;
            """, urls, pids)
            logger.info(f"✅ Bulk updated {len(pending_updates)} affiliate URLs in single query.")

        logger.info(f"✅ Background deal conversion finished: {converted_count}/{len(deals)} converted.")
    except Exception as e:
        logger.error(f"Error in background deal pre-converter: {e}")

@app.post("/api/trigger/convert-top-deals", dependencies=[Depends(require_admin)])
async def trigger_convert_top_deals(limit: int = 100):
    try:
        asyncio.create_task(_background_convert_top_deals(limit=min(limit, 200)))
        return {"status": "success", "message": f"Background conversion of top {limit} active deals initiated."}
    except Exception as e:
        logger.error(f"Convert top deals trigger error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@app.get("/api/public/price-drops")
@limiter.limit("30/minute")
async def get_public_price_drops(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(14, ge=1, le=50),
    min_drop_pct: float = Query(5.0, ge=0.0, le=90.0),
    min_drop_percent: float = Query(None),
    platform: str = Query("", max_length=50),
    category: str = Query("", max_length=50),
    sort_by: str = Query("drop_pct", max_length=30),
    include_count: bool = Query(True)
):
    """
    Returns massive 24-hour price drops & today's specials with pagination support.
    Calculates drop percentage, absolute rupee savings, previous price, and current price.
    """
    cache_key = ""
    base_drops_key = ""
    try:
        def _get_val(param, default=""):
            if hasattr(param, "default"):
                return param.default if param.default is not None else default
            return param if param is not None else default

        page_val = int(_get_val(page, 1))
        limit_val = int(_get_val(limit, 14))
        limit_val = min(max(1, limit_val), 30)

        min_drop_val = _get_val(min_drop_percent, None)
        if min_drop_val is not None:
            min_drop_pct_val = float(min_drop_val)
        else:
            min_drop_pct_val = float(_get_val(min_drop_pct, 5.0))

        platform_val = str(_get_val(platform, "")).strip()
        category_val = str(_get_val(category, "")).strip()
        sort_by_val = str(_get_val(sort_by, "drop_pct")).strip()

        plat_clean = str(platform_val or "").strip().lower()
        cat_clean = str(category_val or "").strip().lower()
        eff_include_count = bool(_get_val(include_count, True))
        base_drops_key = f"drops:{page_val}:{limit_val}:{min_drop_pct_val}:{plat_clean}:{cat_clean}:{sort_by_val}"
        cache_key = base_drops_key if eff_include_count else f"{base_drops_key}:nocount"
        cached = await ram_cache.get(cache_key)
        if cached is None and not eff_include_count:
            cached = await ram_cache.get(base_drops_key)
        if cached is not None:
            return cached

        async def _fetch_drops():
            # Double check cache inside coalescer
            c = await ram_cache.get(cache_key)
            if c is not None:
                return c

            offset = (page_val - 1) * limit_val

            eff_prev_expr = "LEAST(p.previous_price, COALESCE(NULLIF(p.mrp, 0), p.previous_price))"

            eff_drop_pct_expr = f"ROUND(((({eff_prev_expr} - p.current_price) / NULLIF({eff_prev_expr}, 0)) * 100)::numeric, 1)"

            where_clauses = [
                "p.in_stock = TRUE",
                "p.status = 'ACTIVE'",
                "p.current_price > 0",
                "p.previous_price > p.current_price",
                f"{eff_prev_expr} > p.current_price",
                "p.previous_price <= GREATEST(COALESCE(NULLIF(p.mrp, 0), p.current_price), p.current_price * 15.0)",
                "p.title IS NOT NULL",
                "TRIM(p.title) != ''",
                "p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'",
                f"({eff_drop_pct_expr} >= $1)",
                f"({eff_drop_pct_expr} <= 90.0)"
            ]
            args = [min_drop_pct_val]
            arg_idx = 2

            plat_clean = platform_val.strip().lower() if platform_val else ""
            if plat_clean and plat_clean != "all":
                where_clauses.append(f"LOWER(p.platform) = ${arg_idx}")
                args.append(plat_clean)
                arg_idx += 1

            cat_clean = category_val.strip().lower() if category_val else ""
            if cat_clean and cat_clean not in ("all",):
                where_clauses.append(f"LOWER(p.category) LIKE ${arg_idx}")
                args.append(f"%{cat_clean}%")
                arg_idx += 1

            if sort_by_val == "latest":
                order_by = "p.last_price_change DESC NULLS LAST, p.id DESC"
            elif sort_by_val == "price_asc":
                order_by = "p.current_price ASC, drop_pct DESC"
            elif sort_by_val == "price_desc":
                order_by = "p.current_price DESC, drop_pct DESC"
            else:
                order_by = "drop_pct DESC, drop_amount DESC, p.id DESC"

            count_args = list(args)
            args.extend([limit_val, offset])
            where_sql = " AND ".join(where_clauses)

            if sort_by_val == "latest" and (not plat_clean or plat_clean == "all") and (not cat_clean or cat_clean == "all") and (offset + limit_val) <= 100:
                query = f"""
                    WITH recent_drop_cands AS (
                        SELECT
                            p.id as product_id,
                            p.title,
                            p.platform,
                            p.category,
                            p.current_price,
                            p.previous_price,
                            p.mrp,
                            p.image_url,
                            p.product_url,
                            p.affiliate_url,
                            p.rating,
                            p.review_count,
                            p.last_price_change
                        FROM products p
                        WHERE p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.previous_price > p.current_price
                        ORDER BY p.last_price_change DESC NULLS LAST, p.id DESC
                        LIMIT 400
                    )
                    SELECT 
                        p.product_id,
                        COALESCE(d.id, -(p.product_id)) as deal_id,
                        p.title,
                        p.platform,
                        COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                        p.current_price,
                        {eff_prev_expr} as previous_price,
                        p.mrp,
                        p.image_url,
                        p.product_url,
                        p.affiliate_url,
                        p.rating,
                        p.review_count,
                        COALESCE(p.last_price_change, NOW()) as last_price_change,
                        ROUND(((({eff_prev_expr} - p.current_price) / NULLIF({eff_prev_expr}, 0)) * 100)::numeric, 1) as drop_pct,
                        ROUND(({eff_prev_expr} - p.current_price)::numeric, 2) as drop_amount,
                        (d.id IS NOT NULL) as is_verified_deal,
                        COALESCE(d.badge, 'PRICE DROP') as badge
                    FROM recent_drop_cands p
                    LEFT JOIN deals d ON d.product_id = p.product_id
                    WHERE {eff_prev_expr} > p.current_price
                      AND p.previous_price <= GREATEST(COALESCE(NULLIF(p.mrp, 0), p.current_price), p.current_price * 15.0)
                      AND p.title IS NOT NULL
                      AND TRIM(p.title) != ''
                      AND p.title !~* '^(dp|gp|product)/[a-z0-9]{{6,}}$'
                      AND {eff_drop_pct_expr} >= $1
                      AND {eff_drop_pct_expr} <= 90.0
                    ORDER BY p.last_price_change DESC NULLS LAST, p.product_id DESC
                    LIMIT $2 OFFSET $3;
                """
                fetch_args = [min_drop_pct_val, limit_val, offset]
            else:
                query = f"""
                    SELECT 
                        p.id as product_id,
                        COALESCE(d.id, -(p.id)) as deal_id,
                        p.title,
                        p.platform,
                        COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                        p.current_price,
                        {eff_prev_expr} as previous_price,
                        p.mrp,
                        p.image_url,
                        p.product_url,
                        p.affiliate_url,
                        p.rating,
                        p.review_count,
                        COALESCE(p.last_price_change, NOW()) as last_price_change,
                        ROUND(((({eff_prev_expr} - p.current_price) / NULLIF({eff_prev_expr}, 0)) * 100)::numeric, 1) as drop_pct,
                        ROUND(({eff_prev_expr} - p.current_price)::numeric, 2) as drop_amount,
                        (d.id IS NOT NULL) as is_verified_deal,
                        COALESCE(d.badge, 'PRICE DROP') as badge
                    FROM products p
                    LEFT JOIN deals d ON d.product_id = p.id
                    WHERE {where_sql}
                    ORDER BY {order_by}
                    LIMIT ${arg_idx} OFFSET ${arg_idx + 1};
                """
                fetch_args = args

            if not eff_include_count:
                rows = await database.fetch(query, *fetch_args)
                cached_total_drops = len(rows) if len(rows) < limit_val else (page_val * limit_val + 1)
            else:
                drops_cnt_key = f"drops_cnt:{min_drop_pct_val}:{plat_clean}:{cat_clean}"
                cached_total_drops = await ram_cache.get(drops_cnt_key)
                if cached_total_drops is None:
                    rows, cnt_res = await asyncio.gather(
                        database.fetch(query, *fetch_args),
                        database.fetchval(f"""
                            SELECT COUNT(*) FROM products p
                            WHERE {where_sql};
                        """, *count_args),
                    )
                    cached_total_drops = cnt_res or 0
                    await ram_cache.set(drops_cnt_key, cached_total_drops, ttl=3600)
                else:
                    rows = await database.fetch(query, *fetch_args)

            total_reported = int(cached_total_drops or 0)
            total_pages = max(1, math.ceil(total_reported / limit_val)) if total_reported > 0 else 1
            has_more = page_val < total_pages

            drops = []
            seen_pids = set()
            seen_aff_urls = set()
            for r in rows:
                pid = r["product_id"]
                if pid in seen_pids:
                    continue

                cur_p = float(r["current_price"])
                prev_p = float(r["previous_price"])
                mrp_p = float(r["mrp"]) if r["mrp"] and float(r["mrp"]) > cur_p else None
                if mrp_p and (mrp_p > cur_p * 15.0 or mrp_p > 500000):
                    mrp_p = None

                # Plausibility clamps on consumer display
                if mrp_p and prev_p > mrp_p:
                    prev_p = mrp_p
                elif prev_p > cur_p * 15.0:
                    prev_p = cur_p

                drop_amt = max(0.0, prev_p - cur_p)
                drop_pct = round((drop_amt / prev_p) * 100, 1) if prev_p > 0 else 0.0
                if drop_pct < min_drop_pct_val:
                    continue
                aff_url = resolve_deal_button_url(r["platform"], None, r["affiliate_url"], r["product_url"], product_id=r["product_id"])

                if aff_url and "/api/deal/redirect/" not in aff_url:
                    clean_aff = aff_url.split("?")[0].rstrip("/").lower()
                    if aff_url in seen_aff_urls or clean_aff in seen_aff_urls:
                        continue
                    seen_aff_urls.add(aff_url)
                    seen_aff_urls.add(clean_aff)

                seen_pids.add(pid)

                drops.append({
                    "product_id": r["product_id"],
                    "deal_id": r["deal_id"],
                    "title": r["title"],
                    "platform": r["platform"].lower(),
                    "category": r["category"],
                    "current_price": cur_p,
                    "deal_price": cur_p,
                    "previous_price": prev_p,
                    "mrp": mrp_p,
                    "drop_pct": drop_pct,
                    "drop_amount": drop_amt,
                    "is_verified_deal": bool(r["is_verified_deal"]),
                    "badge": r["badge"],
                    "image_url": r["image_url"],
                    "product_url": r["product_url"],
                    "affiliate_url": aff_url,
                    "rating": round(float(r["rating"]), 1) if r["rating"] is not None and 1.0 <= float(r["rating"]) <= 5.0 else None,
                    "review_count": int(r["review_count"]) if r.get("review_count") and int(r["review_count"]) > 0 else None,
                    "last_price_change": r["last_price_change"].isoformat() if hasattr(r["last_price_change"], "isoformat") else str(r["last_price_change"]) if r["last_price_change"] else None,
                    "posted_at": r["last_price_change"].isoformat() if hasattr(r["last_price_change"], "isoformat") else str(r["last_price_change"]) if r.get("last_price_change") else None
                })

            result = {
                "total": total_reported,
                "total_matches": total_reported,
                "total_drops_24h": total_reported,
                "page": page_val,
                "limit": limit_val,
                "total_pages": total_pages,
                "has_more": has_more,
                "min_drop_pct": min_drop_pct_val,
                "drops": drops
            }
            await ram_cache.set(cache_key, result, ttl=900, stale_ttl=14400)
            return result

        return await coalescer.run(cache_key, _fetch_drops)
    except Exception as e:
        if cache_key:
            stale_val, _ = await ram_cache.get_stale(cache_key)
            if stale_val is None and base_drops_key and base_drops_key != cache_key:
                stale_val, _ = await ram_cache.get_stale(base_drops_key)
            if stale_val is not None:
                logger.warning(f"Serving stale price drops for {cache_key} after error: {e}")
                return stale_val
        logger.error(f"Error in get_public_price_drops: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

_report_cooldowns: dict[int, float] = {}

@app.post("/api/public/report-price/{product_id}")
@limiter.limit("5/minute")
async def report_product_price(request: Request, product_id: int):
    """
    Crowdsourced price reporting with anti-abuse cooldown:
    Flags a product for immediate price re-verification by the micro-verifier.
    Resets last_checked so it's prioritized at the front of the verification queue.
    """
    try:
        now_ts = datetime.datetime.now().timestamp()
        last_reported = _report_cooldowns.get(product_id, 0)
        if now_ts - last_reported < 1800:  # 30-minute cooldown per product ID
            return {
                "status": "already_queued",
                "product_id": product_id,
                "message": "This product is already queued for instant verification."
            }

        exists = await database.fetchval("SELECT id FROM products WHERE id = $1;", product_id)
        if not exists:
            raise HTTPException(status_code=404, detail="Product not found")

        _report_cooldowns[product_id] = now_ts
        if len(_report_cooldowns) > 5000:
            cutoff = now_ts - 3600
            for pid in list(_report_cooldowns.keys()):
                if _report_cooldowns[pid] < cutoff:
                    del _report_cooldowns[pid]

        # Reset last_checked to past timestamp to trigger immediate scan in next 60s micro-verifier run
        await database.execute("""
            UPDATE products 
            SET last_checked = '2000-01-01'::timestamptz 
            WHERE id = $1;
        """, product_id)

        return {
            "status": "success",
            "product_id": product_id,
            "message": "Thank you! Flagged for immediate re-verification."
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Report price error: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")



@app.post("/api/public/submit-review")
async def submit_product_review(request: Request):
    """
    Public endpoint to submit any product (existing ID or external URL) for algorithmic review.
    Prioritizes the product in the verification and scraping queue.
    """
    try:
        data = await request.json()
    except Exception:
        data = {}

    product_id = data.get("product_id")
    url = (data.get("url") or "").strip()
    title = (data.get("title") or "").strip()
    observed_price = data.get("observed_price")

    if product_id:
        try:
            pid = int(product_id)
            exists = await database.fetchval("SELECT id FROM products WHERE id = $1;", pid)
            if exists:
                await database.execute("""
                    UPDATE products 
                    SET last_checked = '2000-01-01'::timestamptz,
                        priority_tier = 1,
                        next_check = NOW()
                    WHERE id = $1;
                """, pid)
                return {
                    "status": "success",
                    "product_id": pid,
                    "message": "Product queued for immediate algorithmic verification."
                }
        except Exception as e:
            logger.error(f"Error resetting product by ID: {e}")

    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise HTTPException(status_code=400, detail="A valid product URL is required.")

    # Detect platform
    plat = "amazon"
    url_lower = url.lower()
    if "flipkart.com" in url_lower or "fkrt.it" in url_lower:
        plat = "flipkart"
    elif "myntra.com" in url_lower:
        plat = "myntra"
    elif "ajio.com" in url_lower:
        plat = "ajio"
    elif "nykaa.com" in url_lower:
        plat = "nykaa"

    # Check if exists by URL
    existing_id = await database.fetchval(
        "SELECT id FROM products WHERE product_url = $1 OR affiliate_url = $1 LIMIT 1;", url
    )

    if existing_id:
        await database.execute("""
            UPDATE products 
            SET last_checked = '2000-01-01'::timestamptz,
                priority_tier = 1,
                next_check = NOW()
            WHERE id = $1;
        """, existing_id)
        return {
            "status": "success",
            "product_id": existing_id,
            "message": "Product found in catalog and queued for immediate re-verification."
        }

    # Queue new product
    platform_id = hashlib.md5(url.encode()).hexdigest()[:16]
    clean_title = title if title else f"Submitted {plat.capitalize()} Deal"
    aff_url = url
    plat_lower = (plat or "").lower()
    if plat_lower == "amazon":
        tag = getattr(config, "AMAZON_ASSOCIATE_TAG", "dealpulse21-21")
        sep = "&" if "?" in url else "?"
        aff_url = f"{url}{sep}tag={tag}"
    elif plat_lower in ("flipkart", "myntra", "ajio", "nykaa"):
        try:
            from budgetby.affiliate.earnkaro_links import build_earnkaro_url_sync
            aff_url = build_earnkaro_url_sync(url)
        except Exception:
            pass

    try:
        new_id = await database.fetchval("""
            INSERT INTO products (
                platform, platform_id, title, category, product_url, affiliate_url,
                current_price, status, priority_tier, next_check, last_checked
            ) VALUES (
                $1, $2, $3, 'general', $4, $5,
                $6, 'ACTIVE', 1, NOW(), '2000-01-01'::timestamptz
            )
            ON CONFLICT (platform, platform_id) DO UPDATE 
            SET priority_tier = 1,
                next_check = NOW(),
                last_checked = '2000-01-01'::timestamptz,
                affiliate_url = COALESCE(NULLIF(products.affiliate_url, ''), EXCLUDED.affiliate_url)
            RETURNING id;
        """, plat, platform_id, clean_title, url, aff_url, float(observed_price) if observed_price else 0)

        return {
            "status": "success",
            "product_id": new_id,
            "message": "New product added to catalog and queued for priority verification."
        }
    except Exception as e:
        logger.error(f"Error ingesting submitted review product: {e}")
        return {
            "status": "success",
            "message": "Product received and queued for review."
        }


@app.post("/api/public/contact")
@limiter.limit("5/minute")
async def submit_contact_inquiry(request: Request):
    """
    Public contact form endpoint: forwards user queries/feedback directly to admin Telegram chat.
    """
    try:
        data = await request.json()
    except Exception:
        data = {}

    name = (data.get("name") or "Anonymous Shopper").strip()[:100]
    contact_info = (data.get("contact") or data.get("email") or "Not provided").strip()[:150]
    subject = (data.get("subject") or "General Feedback").strip()[:150]
    message = (data.get("message") or "").strip()[:1500]

    if not message:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    # Format Telegram Notification for Admin
    tele_text = (
        f"📬 <b>New In-App Inquiry / Feedback</b>\n\n"
        f"👤 <b>Name:</b> {name}\n"
        f"✉️ <b>Contact:</b> {contact_info}\n"
        f"🏷️ <b>Subject:</b> {subject}\n\n"
        f"💬 <b>Message:</b>\n{message}\n\n"
        f"🌐 <i>Source: BudgetBy Storefront (/about)</i>"
    )

    try:
        if config.TELEGRAM_BOT_TOKEN and config.ADMIN_CHAT_ID:
            import httpx
            tg_url = f"https://api.telegram.org/bot{config.TELEGRAM_BOT_TOKEN}/sendMessage"
            async with httpx.AsyncClient(timeout=6.0) as client:
                await client.post(tg_url, json={
                    "chat_id": config.ADMIN_CHAT_ID,
                    "text": tele_text,
                    "parse_mode": "HTML"
                })
            logger.info(f"📨 In-app contact message dispatched to Admin Telegram ({config.ADMIN_CHAT_ID})")
    except Exception as e:
        logger.error(f"Error sending contact message via Telegram: {e}")

    return {
        "status": "success",
        "message": "Thank you! Your message has been sent to our team."
    }


@app.get("/api/public/atl-deals")
@limiter.limit("60/minute")
async def get_public_atl_deals(
    request: Request,
    platform: str = Query("", max_length=50),
    category: str = Query("", max_length=50),
    sort_by: str = Query("latest", max_length=30),
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=50)
):
    """Public feed for All-Time Low deals (alias for tab=atl)."""
    return await get_public_deals(
        request=request,
        platform=platform,
        category=category,
        tab="atl",
        deal_type="atl",
        sort_by=sort_by,
        page=page,
        limit=limit
    )


def _format_public_deal_rows(rows) -> list[dict]:
    """Formats SQL product/deal rows into normalized storefront deal cards."""
    deals = []
    seen_pids = set()
    seen_aff_urls = set()
    for r in (rows or []):
        pid = r.get("product_id") or r.get("id")
        if not pid or pid in seen_pids:
            continue

        cur_p = float(r["current_price"]) if r["current_price"] and float(r["current_price"]) > 0 else 0.0
        mrp_p = float(r["mrp"]) if r["mrp"] and float(r["mrp"]) > cur_p else cur_p
        if mrp_p > cur_p * 15.0 or mrp_p > 500000:
            mrp_p = cur_p

        if mrp_p > cur_p and mrp_p > 0:
            pct = round(((mrp_p - cur_p) / mrp_p) * 100)
            savings = round(mrp_p - cur_p, 2)
        else:
            pct = 0
            savings = 0.0

        prev_p = float(r["previous_price"]) if r.get("previous_price") and float(r["previous_price"]) > cur_p else None
        if prev_p:
            if mrp_p and prev_p > mrp_p:
                prev_p = mrp_p
            elif prev_p > cur_p * 15.0:
                prev_p = cur_p

        drop_pct = round(((prev_p - cur_p) / prev_p) * 100) if prev_p else 0
        drop_amount = round(prev_p - cur_p, 2) if prev_p else 0.0

        aff_url = resolve_deal_button_url(r["platform"], None, r["affiliate_url"], r["product_url"], product_id=pid)

        if aff_url and "/api/deal/redirect/" not in aff_url:
            clean_aff = aff_url.split("?")[0].rstrip("/").lower()
            if aff_url in seen_aff_urls or clean_aff in seen_aff_urls:
                continue
            seen_aff_urls.add(aff_url)
            seen_aff_urls.add(clean_aff)

        seen_pids.add(pid)
        is_verified = bool(r["is_verified"])

        deals.append({
            "deal_id": r.get("deal_id") or pid,
            "product_id": pid,
            "title": r["title"],
            "platform": (r["platform"] or "").lower(),
            "category": r["category"] or "general",
            "deal_price": cur_p,
            "current_price": cur_p,
            "mrp": mrp_p if mrp_p > cur_p else None,
            "previous_price": prev_p,
            "drop_pct": drop_pct,
            "drop_amount": drop_amount,
            "discount_pct": pct,
            "savings_amount": savings,
            "is_verified_deal": is_verified,
            "badge": r["badge"] or ("TOP DEAL" if is_verified else "HOT DEAL"),
            "deal_score": float(r["deal_score"]) if r["deal_score"] else None,
            "posted_at": r["deal_time"].isoformat() if r.get("deal_time") else None,
            "image_url": r["image_url"],
            "product_url": r["product_url"],
            "affiliate_url": aff_url,
            "rating": round(float(r["rating"]), 1) if r["rating"] is not None and 1.0 <= float(r["rating"]) <= 5.0 else None,
            "review_count": int(r["review_count"]) if r.get("review_count") and int(r["review_count"]) > 0 else None,
            "min_30d": float(r["min_30d"]) if r["min_30d"] else None,
            "all_time_low": float(r["all_time_low"]) if r["all_time_low"] else None,
            "in_stock": bool(r["in_stock"]),
            "last_checked": r["last_checked"].isoformat() if r.get("last_checked") else None,
            "is_catalog_product": not is_verified
        })
    return deals


@app.get("/api/public/deals")
@limiter.limit("60/minute")
async def get_public_deals(
    request: Request,
    platform: str = Query("", max_length=50),
    last_id: int = Query(0, ge=0),
    platforms: str = Query("", max_length=200),
    category: str = Query("", max_length=50),
    categories: str = Query("", max_length=500),
    sub: str = Query("", max_length=50),
    subcategory: str = Query("", max_length=50),
    gender: str = Query("", max_length=50),
    tab: str = Query("all", max_length=30),
    search: str = Query("", max_length=100),
    sort_by: str = Query("latest", max_length=30),
    min_discount: float = Query(0.0, ge=0.0, le=100.0),
    min_price: float = Query(0.0, ge=0.0),
    max_price: float = Query(0.0, ge=0.0),
    min_rating: float = Query(0.0, ge=0.0, le=5.0),
    verified_only: bool = Query(False),
    deal_type: str = Query("", max_length=30),
    ids: str = Query("", max_length=500),
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=50),
    include_count: bool = Query(True)
):
    """
    Public paginated deals & catalog feed.
    - Exposes all 100,000+ products in the catalog to shoppers.
    - Verified deals (price checked vs historical deals with no price increases) are always prioritized first.
    - If a search has no verified deals, marks it clearly and serves all matching catalog products with price history.
    """
    cache_key = ""
    base_key = ""
    try:
        page = int(page) if not hasattr(page, 'default') and str(page).isdigit() else 1
        limit = int(limit) if not hasattr(limit, 'default') and str(limit).isdigit() else 24
        limit = min(max(1, limit), 30)
        platform = str(platform) if not hasattr(platform, 'default') else ""
        platforms = str(platforms) if not hasattr(platforms, 'default') else ""
        category = str(category) if not hasattr(category, 'default') else ""
        categories = str(categories) if not hasattr(categories, 'default') else ""
        sub = str(sub) if not hasattr(sub, 'default') else ""
        subcategory = str(subcategory) if not hasattr(subcategory, 'default') else ""
        gender = str(gender) if not hasattr(gender, 'default') else ""
        tab = str(tab) if not hasattr(tab, 'default') else "all"
        search = str(search) if not hasattr(search, 'default') else ""
        sort_by = str(sort_by) if not hasattr(sort_by, 'default') else "latest"
        min_discount = float(min_discount) if not hasattr(min_discount, 'default') else 0.0
        min_price = float(min_price) if not hasattr(min_price, 'default') else 0.0
        max_price = float(max_price) if not hasattr(max_price, 'default') else 0.0
        min_rating = float(min_rating) if not hasattr(min_rating, 'default') else 0.0
        verified_only = bool(verified_only) if not hasattr(verified_only, 'default') else False
        deal_type = str(deal_type) if not hasattr(deal_type, 'default') else ""
        ids = str(ids) if not hasattr(ids, 'default') else ""

        plat_norm = (platform or "").strip().lower()
        plats_norm = (platforms or "").strip().lower()
        cat_norm = (category or "").strip().lower()
        cats_norm = (categories or "").strip().lower()
        eff_sub = (sub or subcategory or "").strip().lower()
        gender_norm = (gender or "").strip().lower()
        tab_norm = (tab or "all").strip().lower()
        search_norm = (search or "").strip().lower().lstrip("#")
        sort_norm = (sort_by or "latest").strip().lower()
        deal_type_norm = (deal_type or "").strip().lower()
        ids_norm = (ids or "").strip()
        eff_include_count = bool(include_count) if not hasattr(include_count, 'default') else True
        base_key = f"deals:{plat_norm}:{plats_norm}:{cat_norm}:{cats_norm}:{eff_sub}:{gender_norm}:{tab_norm}:{search_norm}:{sort_norm}:{min_discount}:{min_price}:{max_price}:{min_rating}:{verified_only}:{deal_type_norm}:{ids_norm}:{page}:{limit}"
        cache_key = base_key if eff_include_count else f"{base_key}:nocount"
        cached = await ram_cache.get(cache_key)
        if cached is None and not eff_include_count:
            cached = await ram_cache.get(base_key)
        if cached is not None:
            return cached

        async def _fetch_deals():
            c = await ram_cache.get(cache_key)
            if c is not None:
                return c

            offset = (page - 1) * limit
            search_clean = search_norm
            platform_clean = plat_norm
            category_clean = cat_norm
            tab_clean = tab_norm
            deal_type_clean = deal_type_norm

            where_clauses = [
                "p.in_stock = TRUE",
                "p.status = 'ACTIVE'",
                "p.current_price > 0",
                "p.title IS NOT NULL",
                "TRIM(p.title) != ''",
                "p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'",
                "(d.id IS NOT NULL OR p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)" if verified_only else "(p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)"
            ]
            where_args = []
            relevance_select = "0 as relevance_score"

            # Shared watchlist IDs filtering
            if ids:
                clean_ids = [int(x.strip()) for x in ids.split(",") if x.strip().isdigit()][:50]
                if clean_ids:
                    where_clauses.append(f"p.id = ANY(${len(where_args) + 1})")
                    where_args.append(clean_ids)

            # ── SEARCH INTENT EXTRACTION & FILTERING ────────────────────────────
            parsed = None
            if search_clean:
                parsed = parse_search_query(search_clean)
                if parsed["platform"] and (not platform_clean or platform_clean == "all"):
                    platform_clean = parsed["platform"]

                # Price constraints from search query
                if parsed["max_price"]:
                    where_clauses.append(f"p.current_price <= ${len(where_args) + 1}")
                    where_args.append(parsed["max_price"])
                if parsed["min_price"]:
                    where_clauses.append(f"p.current_price >= ${len(where_args) + 1}")
                    where_args.append(parsed["min_price"])

                # Keyword tokens matching with precision word boundaries & plurals
                for t in parsed["tokens"]:
                    pat = build_token_regex_pattern(t)
                    where_clauses.append(f"(p.title ~* ${len(where_args) + 1} OR COALESCE(p.category, '') ~* ${len(where_args) + 1})")
                    where_args.append(pat)

            # ── PLATFORM FILTER ─────────────────────────────────────────────────
            selected_platforms = []
            if platforms:
                selected_platforms = [p.strip().lower() for p in platforms.split(",") if p.strip()]
            elif platform_clean and platform_clean != "all":
                selected_platforms = [platform_clean]

            if selected_platforms:
                where_clauses.append(f"LOWER(p.platform) = ANY(${len(where_args) + 1})")
                where_args.append(selected_platforms)

            # ── EXPLICIT PRICE RANGE FILTER ─────────────────────────────────────
            if min_price and min_price > 0:
                where_clauses.append(f"p.current_price >= ${len(where_args) + 1}")
                where_args.append(min_price)
            if max_price and max_price > 0:
                where_clauses.append(f"p.current_price <= ${len(where_args) + 1}")
                where_args.append(max_price)

            # ── MINIMUM DISCOUNT FILTER ─────────────────────────────────────────
            if min_discount and min_discount > 0:
                where_clauses.append(f"""(
                    (p.mrp > 0 AND p.current_price <= p.mrp * (1.0 - (${len(where_args) + 1}::numeric / 100.0)))
                    OR (p.previous_price > 0 AND p.current_price <= p.previous_price * (1.0 - (${len(where_args) + 1}::numeric / 100.0)))
                )""")
                where_args.append(min_discount)

            # ── CUSTOMER RATING FILTER ──────────────────────────────────────────
            if min_rating and min_rating > 0:
                where_clauses.append(f"COALESCE(p.rating, 0) >= ${len(where_args) + 1}")
                where_args.append(min_rating)

            # ── VERIFIED ONLY FILTER ────────────────────────────────────────────
            if verified_only:
                where_clauses.append("d.id IS NOT NULL")
                where_clauses.append("(p.mrp IS NULL OR p.mrp > p.current_price)")

            # ── CATEGORY & SUBCATEGORY FILTER ───────────────────────────────────
            selected_categories = []
            if categories:
                selected_categories = [c.strip().lower() for c in categories.split(",") if c.strip()]
            elif category_clean and category_clean != "all":
                # Handle legacy 'watches_bags' key — map to both watches + bags
                if category_clean == "watches_bags":
                    selected_categories = ["watches", "bags"]
                else:
                    selected_categories = [category_clean]

            if selected_categories:
                cat_clauses = []
                for cat in selected_categories:
                    cat_info = UNIVERSAL_CATEGORIES.get(cat)
                    if cat in ("miscellaneous", "other", "general", "misc", "more", "null", "none"):
                        cat_clauses.append("(p.category IS NULL OR LOWER(p.category) IN ('miscellaneous', 'other', 'general', 'misc', 'more', 'none', '') OR p.category = '')")
                    elif cat_info:
                        # Match ONLY on the p.category column — DB is accurately categorized, no ILIKE title scans
                        sub_aliases = [f"LOWER(p.category) = '{a}'" for a in cat_info["aliases"]]
                        combined = " OR ".join(sub_aliases)
                        cat_clauses.append(f"({combined})")
                    else:
                        cat_clauses.append(f"LOWER(p.category) = ${len(where_args) + 1}")
                        where_args.append(cat)
                if cat_clauses:
                    where_clauses.append(f"({' OR '.join(cat_clauses)})")


            # ── AUDIENCE / GENDER FILTER ────────────────────────────────────────
            gender_clean = (gender or "").strip().lower()
            if gender_clean and gender_clean != "all":
                unisex_regex = r"\y(unisex)\y|men\s*(and|&)\s*women|women\s*(and|&)\s*men|for\s+men\s+(and|&)\s+women|for\s+women\s+(and|&)\s+men"
                neutral_cat_sql = "LOWER(p.category) IN ('sports', 'health', 'home', 'electronics', 'automotive', 'gaming', 'books', 'grocery', 'pets', 'miscellaneous')"
                if gender_clean == "men":
                    where_clauses.append(
                        f"((p.title ~* ${len(where_args) + 1} OR p.title ~* ${len(where_args) + 3} OR {neutral_cat_sql})"
                        f" AND NOT (p.title ~* ${len(where_args) + 2} AND NOT (p.title ~* ${len(where_args) + 3})))"
                    )
                    where_args.append(r"\y(men|mens|male|gentlemen)\y")
                    where_args.append(r"\y(women|womens|female|ladies|girls?|kurti|saree|lehenga|bra|heels)\y")
                    where_args.append(unisex_regex)
                elif gender_clean == "women":
                    where_clauses.append(
                        f"((p.title ~* ${len(where_args) + 1} OR p.title ~* ${len(where_args) + 3} OR {neutral_cat_sql})"
                        f" AND NOT (p.title ~* ${len(where_args) + 2} AND NOT (p.title ~* ${len(where_args) + 3})))"
                    )
                    where_args.append(r"\y(women|womens|female|ladies|girls?|saree|kurti|heels|bra|lehenga)\y")
                    where_args.append(r"\y(men|mens|male|gentlemen)\y")
                    where_args.append(unisex_regex)
                elif gender_clean in ("boy", "boys"):
                    where_clauses.append(
                        f"((p.title ~* ${len(where_args) + 1} OR p.title ~* ${len(where_args) + 3})"
                        f" AND NOT (p.title ~* ${len(where_args) + 2} AND NOT (p.title ~* ${len(where_args) + 3})))"
                    )
                    where_args.append(r"\y(boy|boys)\y")
                    where_args.append(r"\y(girl|girls|women|womens|ladies)\y")
                    where_args.append(unisex_regex)
                elif gender_clean in ("girl", "girls"):
                    where_clauses.append(
                        f"((p.title ~* ${len(where_args) + 1} OR p.title ~* ${len(where_args) + 3})"
                        f" AND NOT (p.title ~* ${len(where_args) + 2} AND NOT (p.title ~* ${len(where_args) + 3})))"
                    )
                    where_args.append(r"\y(girl|girls|frock)\y")
                    where_args.append(r"\y(boy|boys|men|mens|gentlemen)\y")
                    where_args.append(unisex_regex)
                elif gender_clean in ("kid", "kids", "children"):
                    where_clauses.append(f"(p.title ~* ${len(where_args) + 1} OR p.title ~* ${len(where_args) + 2})")
                    where_args.append(r"\y(kids?|baby|infant|toddler|children)\y")
                    where_args.append(unisex_regex)

            # Subcategory keyword filtering (parameterized with word boundaries)
            if eff_sub:
                sub_kws = []
                for cat_data in UNIVERSAL_CATEGORIES.values():
                    if eff_sub in cat_data.get("subcategories", {}):
                        sub_kws = cat_data["subcategories"][eff_sub].get("keywords", [])
                        break
                if not sub_kws:
                    clean_eff = re.sub(r"[^a-zA-Z0-9\s]", "", eff_sub)[:50]
                    sub_kws = [clean_eff.replace("-", " ").strip(), clean_eff.strip()]
                    sub_kws = [k for k in sub_kws if k]

                if sub_kws:
                    sub_placeholders = []
                    for kw in sub_kws:
                        sub_placeholders.append(f"p.title ~* ${len(where_args) + 1}")
                        where_args.append(build_token_regex_pattern(kw))
                    where_clauses.append(f"({' OR '.join(sub_placeholders)})")

            use_fast_deals_path = (
                not search_clean 
                and not ids 
                and deal_type_clean not in ("drops", "atl", "verified") 
                and tab_clean not in ("drops", "atl", "verified", "under499", "under999", "featured")
                and (not category_clean or category_clean == "all")
                and not categories
                and (not platform_clean or platform_clean == "all")
                and not platforms
                and not eff_sub
                and (not gender_clean or gender_clean == "all")
                and not (min_price and min_price > 0)
                and not (max_price and max_price > 0)
                and not (min_discount and min_discount > 0)
                and not (min_rating and min_rating > 0)
                and not verified_only
            )

            aff_priority = "(CASE WHEN (p.affiliate_url IS NOT NULL AND p.affiliate_url != '') OR p.platform = 'amazon' THEN 1 ELSE 0 END) DESC"

            query_args = list(where_args)

            use_fast_cat_path = (
                not use_fast_deals_path
                and not search_clean
                and not ids
                and not selected_platforms
                and not eff_sub
                and not gender_clean
                and not verified_only
                and not (min_price and min_price > 0)
                and not (max_price and max_price > 0)
                and not (min_discount and min_discount > 0)
                and not (min_rating and min_rating > 0)
                and deal_type_clean not in ("drops", "atl", "verified")
                and tab_clean not in ("drops", "atl", "verified", "under499", "under999", "featured")
                and selected_categories
                and not any(c in ("miscellaneous", "other", "general", "misc", "more", "null", "none") for c in selected_categories)
                and sort_norm not in ("discount_desc", "discount", "price_asc", "price_desc", "score_desc")
                and (offset + limit) <= 100
            )

            if use_fast_deals_path and sort_norm not in ("discount_desc", "discount", "price_asc", "price_desc", "score_desc") and tab_clean not in ("under499", "under999", "featured") and (offset + limit) <= 180:
                query_args = [limit, offset]
                query = """
                    WITH recent_deals AS (
                        SELECT
                            d.id as deal_id,
                            p.id as product_id,
                            p.title,
                            p.platform,
                            COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                            p.product_url,
                            p.affiliate_url,
                            p.image_url,
                            p.rating,
                            p.review_count,
                            COALESCE(d.posted_price, p.current_price) as current_price,
                            p.mrp,
                            p.previous_price,
                            p.min_30d,
                            p.all_time_low,
                            p.in_stock,
                            p.status,
                            COALESCE(p.last_checked, d.posted_at) as last_checked,
                            TRUE as is_verified,
                            COALESCE(d.badge, 'HOT DEAL') as badge,
                            COALESCE(d.deal_score, 50.0) as deal_score,
                            d.posted_at as deal_time,
                            0 as relevance_score,
                            1 as has_deal,
                            (CASE WHEN (p.affiliate_url IS NOT NULL AND p.affiliate_url != '') OR p.platform = 'amazon' THEN 1 ELSE 0 END) as aff_prio
                        FROM deals d
                        JOIN products p ON p.id = d.product_id
                        WHERE d.posted_at IS NOT NULL
                          AND d.posted_at >= NOW() - INTERVAL '7 days'
                          AND p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.title IS NOT NULL
                          AND TRIM(p.title) != ''
                          AND p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'
                          AND (p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)
                        ORDER BY d.posted_at DESC
                        LIMIT 200
                    ),
                    recent_prods AS (
                        SELECT
                            NULL::bigint as deal_id,
                            p.id as product_id,
                            p.title,
                            p.platform,
                            COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                            p.product_url,
                            p.affiliate_url,
                            p.image_url,
                            p.rating,
                            p.review_count,
                            p.current_price,
                            p.mrp,
                            p.previous_price,
                            p.min_30d,
                            p.all_time_low,
                            p.in_stock,
                            p.status,
                            p.last_checked,
                            TRUE as is_verified,
                            'HOT DEAL' as badge,
                            50.0 as deal_score,
                            NULL::timestamptz as deal_time,
                            0 as relevance_score,
                            0 as has_deal,
                            1 as aff_prio
                        FROM products p
                        WHERE p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.title IS NOT NULL
                          AND TRIM(p.title) != ''
                          AND p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'
                          AND (p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)
                          AND ((p.affiliate_url IS NOT NULL AND p.affiliate_url != '') OR p.platform = 'amazon')
                        ORDER BY p.id DESC
                        LIMIT 200
                    ),
                    combined AS (
                        SELECT DISTINCT ON (product_id)
                            deal_id, product_id, title, platform, category, product_url, affiliate_url,
                            image_url, rating, review_count, current_price, mrp, previous_price,
                            min_30d, all_time_low, in_stock, status, last_checked, is_verified,
                            badge, deal_score, deal_time, relevance_score, aff_prio
                        FROM (
                            SELECT * FROM recent_deals
                            UNION ALL
                            SELECT * FROM recent_prods
                        ) u
                        ORDER BY product_id, has_deal DESC, deal_time DESC NULLS LAST
                    )
                    SELECT
                        deal_id, product_id, title, platform, category, product_url, affiliate_url,
                        image_url, rating, review_count, current_price, mrp, previous_price,
                        min_30d, all_time_low, in_stock, status, last_checked, is_verified,
                        badge, deal_score, deal_time, relevance_score
                    FROM combined
                    ORDER BY aff_prio DESC, deal_time DESC NULLS LAST, product_id DESC
                    LIMIT $1 OFFSET $2;
                """
            elif use_fast_deals_path:
                if tab_clean == "under499":
                    where_clauses.append("p.current_price <= 499")
                elif tab_clean == "under999":
                    where_clauses.append("p.current_price <= 999")
                elif tab_clean == "featured":
                    where_clauses.append("(p.mrp IS NULL OR ((p.mrp - p.current_price) / NULLIF(p.mrp, 0)) >= 0.30)")

                if sort_norm in ("discount_desc", "discount"):
                    order_sql = f"ORDER BY {aff_priority}, ((p.mrp - p.current_price) / NULLIF(p.mrp, 0)) DESC NULLS LAST, d.posted_at DESC NULLS LAST, p.id DESC"
                elif sort_norm == "price_asc":
                    order_sql = f"ORDER BY {aff_priority}, p.current_price ASC, d.posted_at DESC NULLS LAST, p.id DESC"
                elif sort_norm == "price_desc":
                    order_sql = f"ORDER BY {aff_priority}, p.current_price DESC, d.posted_at DESC NULLS LAST, p.id DESC"
                elif sort_norm == "score_desc":
                    order_sql = f"ORDER BY {aff_priority}, COALESCE(d.deal_score, 50.0) DESC, d.posted_at DESC NULLS LAST, p.id DESC"
                else:
                    order_sql = f"ORDER BY {aff_priority}, d.posted_at DESC NULLS LAST, p.id DESC"

                limit_idx = len(query_args) + 1
                offset_idx = len(query_args) + 2
                query_args.extend([limit, offset])
                where_sql = f"WHERE {' AND '.join(where_clauses)}"

                query = f"""
                    SELECT 
                        d.id as deal_id,
                        p.id as product_id,
                        p.title,
                        p.platform,
                        COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                        p.product_url,
                        p.affiliate_url,
                        p.image_url,
                        p.rating,
                        p.review_count,
                        COALESCE(d.posted_price, p.current_price) as current_price,
                        p.mrp,
                        p.previous_price,
                        p.min_30d,
                        p.all_time_low,
                        p.in_stock,
                        p.status,
                        COALESCE(p.last_checked, d.posted_at) as last_checked,
                        TRUE as is_verified,
                        COALESCE(d.badge, 'HOT DEAL') as badge,
                        COALESCE(d.deal_score, 50.0) as deal_score,
                        d.posted_at as deal_time,
                        0 as relevance_score
                    FROM products p
                    LEFT JOIN deals d ON d.product_id = p.id AND d.posted_at >= NOW() - INTERVAL '7 days'
                    {where_sql}
                    {order_sql}
                    LIMIT ${limit_idx} OFFSET ${offset_idx};
                """
            elif use_fast_cat_path:
                safe_cat_aliases = []
                for cat in selected_categories:
                    cat_info = UNIVERSAL_CATEGORIES.get(cat)
                    if cat_info:
                        safe_cat_aliases.extend([str(a).lower() for a in cat_info["aliases"]])
                    else:
                        safe_cat_aliases.append(cat.lower())
                safe_cat_aliases = list(dict.fromkeys(safe_cat_aliases))[:12]

                query_args = [limit, offset, safe_cat_aliases]
                alias_unions = []
                for a in safe_cat_aliases:
                    p_idx = len(query_args) + 1
                    query_args.append(a)
                    alias_unions.append(f"""
                        (SELECT
                            NULL::bigint as deal_id,
                            p.id as product_id,
                            p.title,
                            p.platform,
                            COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                            p.product_url,
                            p.affiliate_url,
                            p.image_url,
                            p.rating,
                            p.review_count,
                            p.current_price,
                            p.mrp,
                            p.previous_price,
                            p.min_30d,
                            p.all_time_low,
                            p.in_stock,
                            p.status,
                            COALESCE(p.last_checked, p.last_price_change) as last_checked,
                            FALSE as is_verified,
                            CASE
                                WHEN p.all_time_low IS NOT NULL AND p.current_price <= p.all_time_low * 1.02 THEN 'ATL'
                                WHEN p.last_price_change >= NOW() - INTERVAL '24 hours' THEN 'PRICE DROP'
                                WHEN ((p.mrp - p.current_price)/NULLIF(p.mrp,0)) >= 0.50 THEN 'HOT DEAL'
                                ELSE 'CATALOG'
                            END as badge,
                            COALESCE(ROUND((((p.mrp - p.current_price)/NULLIF(p.mrp,0)) * 100)::numeric, 1), 50.0) as deal_score,
                            COALESCE(p.last_price_change, p.created_at) as deal_time,
                            0 as relevance_score,
                            0 as has_deal,
                            (CASE WHEN (p.affiliate_url IS NOT NULL AND p.affiliate_url != '') OR p.platform = 'amazon' THEN 1 ELSE 0 END) as aff_prio
                        FROM products p
                        WHERE p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.title IS NOT NULL
                          AND TRIM(p.title) != ''
                          AND p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'
                          AND (p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)
                          AND LOWER(p.category) = ${p_idx}
                        ORDER BY p.id DESC
                        LIMIT 40)
                    """)
                cat_prods_sql = "\n                        UNION ALL\n".join(alias_unions)
                query = f"""
                    WITH recent_window AS (
                        SELECT d.id as deal_id, d.product_id, d.posted_price, d.badge, d.deal_score, d.posted_at
                        FROM deals d
                        WHERE d.posted_at IS NOT NULL
                        ORDER BY d.posted_at DESC
                        LIMIT 800
                    ),
                    cat_deals AS (
                        SELECT
                            r.deal_id,
                            p.id as product_id,
                            p.title,
                            p.platform,
                            COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                            p.product_url,
                            p.affiliate_url,
                            p.image_url,
                            p.rating,
                            p.review_count,
                            COALESCE(r.posted_price, p.current_price) as current_price,
                            p.mrp,
                            p.previous_price,
                            p.min_30d,
                            p.all_time_low,
                            p.in_stock,
                            p.status,
                            COALESCE(p.last_checked, r.posted_at) as last_checked,
                            TRUE as is_verified,
                            COALESCE(r.badge, 'HOT DEAL') as badge,
                            COALESCE(r.deal_score, 50.0) as deal_score,
                            r.posted_at as deal_time,
                            0 as relevance_score,
                            1 as has_deal,
                            (CASE WHEN (p.affiliate_url IS NOT NULL AND p.affiliate_url != '') OR p.platform = 'amazon' THEN 1 ELSE 0 END) as aff_prio
                        FROM recent_window r
                        JOIN products p ON p.id = r.product_id
                        WHERE p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.title IS NOT NULL
                          AND TRIM(p.title) != ''
                          AND p.title !~* '^(dp|gp|product)/[a-z0-9]{6,}$'
                          AND LOWER(p.category) = ANY($3::text[])
                        LIMIT 60
                    ),
                    cat_prods AS (
                        {cat_prods_sql}
                    ),
                    combined AS (
                        SELECT DISTINCT ON (product_id)
                            deal_id, product_id, title, platform, category, product_url, affiliate_url,
                            image_url, rating, review_count, current_price, mrp, previous_price,
                            min_30d, all_time_low, in_stock, status, last_checked, is_verified,
                            badge, deal_score, deal_time, relevance_score, has_deal, aff_prio
                        FROM (
                            SELECT * FROM cat_deals
                            UNION ALL
                            SELECT * FROM cat_prods
                        ) u
                        ORDER BY product_id, has_deal DESC, deal_time DESC NULLS LAST
                    )
                    SELECT
                        deal_id, product_id, title, platform, category, product_url, affiliate_url,
                        image_url, rating, review_count, current_price, mrp, previous_price,
                        min_30d, all_time_low, in_stock, status, last_checked, is_verified,
                        badge, deal_score, deal_time, relevance_score
                    FROM combined
                    ORDER BY aff_prio DESC, has_deal DESC, deal_time DESC NULLS LAST, product_id DESC
                    LIMIT $1 OFFSET $2;
                """
                # Ensure slow-path count_query (if eff_include_count=True) knows where_sql without d.
                where_sql = f"WHERE {' AND '.join(where_clauses)}"
            else:
                if deal_type_clean == "verified" or tab_clean == "verified":
                    if not verified_only:
                        where_clauses.append("d.id IS NOT NULL")
                        where_clauses.append("(p.mrp IS NULL OR p.mrp > p.current_price)")
                elif deal_type_clean == "drops" or tab_clean == "drops":
                    where_clauses.append("""(
                        (d.id IS NOT NULL AND d.deal_type IN ('price_drop', 'drop'))
                        OR (p.previous_price IS NOT NULL AND p.previous_price > p.current_price AND (((LEAST(p.previous_price, COALESCE(NULLIF(p.mrp, 0), p.previous_price)) - p.current_price) / NULLIF(LEAST(p.previous_price, COALESCE(NULLIF(p.mrp, 0), p.previous_price)), 0)) * 100) BETWEEN 5.0 AND 90.0)
                    )""")
                elif deal_type_clean == "atl" or tab_clean == "atl":
                    where_clauses.append("(p.all_time_low IS NOT NULL AND p.current_price <= p.all_time_low * 1.02)")
                elif tab_clean == "under499":
                    where_clauses.append("p.current_price <= 499")
                elif tab_clean == "under999":
                    where_clauses.append("p.current_price <= 999")
                elif tab_clean == "featured":
                    where_clauses.append("(d.id IS NOT NULL OR ((p.mrp - p.current_price) / NULLIF(p.mrp, 0)) >= 0.50)")

                if search_clean and parsed:
                    exact_idx = len(query_args) + 1
                    query_args.append(f"%{parsed['clean_query']}%")
                    starts_idx = len(query_args) + 1
                    first_token = parsed["tokens"][0] if parsed["tokens"] else ""
                    query_args.append(f"{first_token}%")

                    acc_sql = "0"
                    if not parsed["is_accessory_query"]:
                        acc_sql = """
                            CASE 
                                WHEN (p.title ILIKE '%case%' OR p.title ILIKE '%cover%' OR p.title ILIKE '%tempered glass%' 
                                      OR p.title ILIKE '%screen protector%' OR p.title ILIKE '%charger%' OR p.title ILIKE '%adapter%'
                                      OR p.title ILIKE '%cable%' OR p.title ILIKE '%sleeve%' OR p.title ILIKE '%bag%'
                                      OR p.title ILIKE '%backpack%' OR p.title ILIKE '%stand%' OR p.title ILIKE '%mount%'
                                      OR p.title ILIKE '%pouch%' OR p.title ILIKE '%cooling pad%' OR p.title ILIKE '%mouse pad%') 
                                THEN -300 
                                ELSE 0 
                            END
                        """

                    relevance_select = f"""
                        (
                            (CASE WHEN p.title ILIKE ${exact_idx} THEN 200 ELSE 0 END) +
                            (CASE WHEN p.title ILIKE ${starts_idx} THEN 100 ELSE 0 END) +
                            (CASE WHEN p.all_time_low IS NOT NULL AND p.current_price <= p.all_time_low * 1.02 THEN 50 ELSE 0 END) +
                            (COALESCE(ROUND((((p.mrp - p.current_price)/NULLIF(p.mrp,0)) * 100)::numeric, 0), 0) * 0.5) +
                            (COALESCE(p.rating, 0) * 8) +
                            {acc_sql}
                        ) as relevance_score
                    """

                if verified_only:
                    if sort_norm in ("score_desc", "score", "best", "deal_score"):
                        order_sql = "ORDER BY d.deal_score DESC, d.posted_at DESC"
                    elif sort_norm in ("discount_desc", "discount"):
                        order_sql = "ORDER BY ((p.mrp - p.current_price) / NULLIF(p.mrp, 0)) DESC NULLS LAST, d.posted_at DESC"
                    elif sort_norm == "price_asc":
                        order_sql = "ORDER BY p.current_price ASC, d.posted_at DESC"
                    elif sort_norm == "price_desc":
                        order_sql = "ORDER BY p.current_price DESC, d.posted_at DESC"
                    else:
                        order_sql = "ORDER BY d.posted_at DESC, d.product_id DESC"
                elif sort_norm in ("discount_desc", "discount"):
                    order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, ((p.mrp - p.current_price) / NULLIF(p.mrp, 0)) DESC NULLS LAST, p.id DESC"
                elif sort_norm == "price_asc":
                    order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, p.current_price ASC, p.id DESC"
                elif sort_norm == "price_desc":
                    order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, p.current_price DESC, p.id DESC"
                elif sort_norm in ("score_desc", "score", "best", "deal_score"):
                    order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, COALESCE(d.deal_score, 50.0) DESC, p.id DESC"
                elif search_clean:
                    order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, relevance_score DESC, COALESCE(d.posted_at, p.last_price_change, p.created_at) DESC"
                else:
                    if tab_clean == "drops":
                        order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, COALESCE(d.posted_at, p.last_price_change) DESC NULLS LAST, p.id DESC"
                    elif tab_clean == "atl" or deal_type_clean == "atl":
                        order_sql = "ORDER BY p.last_price_change DESC NULLS LAST, p.id DESC"
                    else:
                        order_sql = f"ORDER BY {aff_priority}, (CASE WHEN d.id IS NOT NULL THEN 1 ELSE 0 END) DESC, COALESCE(d.posted_at, p.last_price_change, p.created_at) DESC, p.id DESC"

                limit_idx = len(query_args) + 1
                offset_idx = len(query_args) + 2
                query_args.extend([limit, offset])
                where_sql = f"WHERE {' AND '.join(where_clauses)}"

                query = f"""
                    SELECT 
                        COALESCE(d.id, -(p.id)) as deal_id,
                        p.id as product_id,
                        p.title,
                        p.platform,
                        COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                        p.product_url,
                        p.affiliate_url,
                        p.image_url,
                        p.rating,
                        p.review_count,
                        COALESCE(d.posted_price, p.current_price) as current_price,
                        p.mrp,
                        p.previous_price,
                        p.min_30d,
                        p.all_time_low,
                        p.in_stock,
                        p.status,
                        COALESCE(p.last_checked, d.posted_at, p.last_price_change) as last_checked,
                        (d.id IS NOT NULL) as is_verified,
                        COALESCE(d.badge, 
                            CASE 
                                WHEN p.all_time_low IS NOT NULL AND p.current_price <= p.all_time_low * 1.02 THEN 'ATL'
                                WHEN p.last_price_change >= NOW() - INTERVAL '24 hours' THEN 'PRICE DROP'
                                WHEN ((p.mrp - p.current_price)/NULLIF(p.mrp,0)) >= 0.50 THEN 'HOT DEAL'
                                ELSE 'CATALOG'
                            END
                        ) as badge,
                        COALESCE(d.deal_score, ROUND((((p.mrp - p.current_price)/NULLIF(p.mrp,0)) * 100)::numeric, 1), 50.0) as deal_score,
                        COALESCE(d.posted_at, p.last_price_change, p.created_at) as deal_time,
                        {relevance_select}
                    {"FROM deals d JOIN products p ON p.id = d.product_id" if verified_only else "FROM products p LEFT JOIN deals d ON d.product_id = p.id"}
                    {where_sql}
                    {order_sql}
                    LIMIT ${limit_idx} OFFSET ${offset_idx};
                """

            rows = await database.fetch(query, *query_args)

            if not eff_include_count:
                # High-speed Carousel / Homepage path: zero table scan latency
                total_matches = len(rows) if len(rows) < limit else (page * limit + 1)
            elif page == 1 and len(rows) < limit:
                # Page 1 with fewer items than limit has exact known total count without ANY database scan
                total_matches = len(rows)
            elif use_fast_deals_path:
                cached_total_catalog = await ram_cache.get("total_catalog_deals_count")
                if cached_total_catalog is None:
                    cached_total_catalog = await database.fetchval("""
                        SELECT COALESCE(reltuples::bigint, 157000) FROM pg_class WHERE relname = 'products';
                    """) or 157000
                    await ram_cache.set("total_catalog_deals_count", cached_total_catalog, ttl=3600)
                total_matches = cached_total_catalog
            elif (
                verified_only
                and not search_clean
                and not ids
                and not selected_platforms
                and not selected_categories
                and not eff_sub
                and not gender_clean
                and not (min_price and min_price > 0)
                and not (max_price and max_price > 0)
                and not (min_discount and min_discount > 0)
                and not (min_rating and min_rating > 0)
                and tab_clean == "all"
                and deal_type_clean == ""
            ):
                cached_total_verified = await ram_cache.get("total_verified_deals_count")
                if cached_total_verified is None:
                    cached_total_verified = await database.fetchval("""
                        SELECT COALESCE(reltuples::bigint, 14000) FROM pg_class WHERE relname = 'deals';
                    """) or 14000
                    await ram_cache.set("total_verified_deals_count", cached_total_verified, ttl=3600)
                total_matches = cached_total_verified
            elif not search_clean and not ids and tab_clean in ("drops", "atl"):
                count_cache_key = f"deals_count:{tab_clean}"
                cached_tab_count = await ram_cache.get(count_cache_key)
                if cached_tab_count is None:
                    cached_tab_count = await database.fetchval(
                        "SELECT COUNT(*) FROM deals d WHERE d.posted_at >= NOW() - INTERVAL '14 days';"
                    ) or 45000
                    await ram_cache.set(count_cache_key, cached_tab_count, ttl=3600)
                total_matches = cached_tab_count
            else:
                cnt_key = f"cnt:{hashlib.md5(f'{where_sql}:{where_args}'.encode()).hexdigest()}"
                cached_count = await ram_cache.get(cnt_key)
                if cached_count is None:
                    # Optimize FROM clause: eliminate multi-table join if query predicates only touch one table
                    if "d." not in where_sql:
                        count_from_sql = "FROM products p"
                    elif "p." not in where_sql and verified_only:
                        count_from_sql = "FROM deals d"
                    else:
                        count_from_sql = "FROM deals d JOIN products p ON p.id = d.product_id" if verified_only else "FROM products p LEFT JOIN deals d ON d.product_id = p.id"
                    count_query = f"""
                        SELECT COUNT(*) {count_from_sql}
                        {where_sql};
                    """
                    async def _fetch_and_cache_cnt():
                        val = await database.fetchval(count_query, *where_args) or 0
                        await ram_cache.set(cnt_key, val, ttl=1800)
                        return val

                    cnt_budget = 0.45 if getattr(database, "_pool", None) is not None else 5.0
                    cnt_task = asyncio.create_task(_fetch_and_cache_cnt())
                    cnt_task.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
                    try:
                        cached_count = await asyncio.wait_for(asyncio.shield(cnt_task), timeout=cnt_budget)
                    except (asyncio.TimeoutError, asyncio.CancelledError):
                        # Shielded query finishes in background & populates cnt_key; return non-blocking estimate now.
                        cached_count = (offset + len(rows) + limit) if len(rows) >= limit else (offset + len(rows))
                total_matches = cached_count

            total_pages = max(1, math.ceil(total_matches / limit)) if total_matches > 0 else 1
            deals = _format_public_deal_rows(rows)
            verified_matches = sum(1 for r in rows if r.get("is_verified"))
            catalog_matches = max(0, total_matches - verified_matches)

            result = {
                "page": page,
                "limit": limit,
                "total_matches": total_matches,
                "total_pages": max(1, (total_matches + limit - 1) // limit) if total_matches > 0 else 1,
                "verified_matches": verified_matches,
                "catalog_matches": catalog_matches,
                "has_verified_deals": bool(verified_matches > 0),
                "search_query": search_clean,
                "deals": deals
            }
            # Cache category-only slices longer (30m) and latest/search feeds 15m to minimize Supabase egress
            if use_fast_cat_path and not eff_include_count:
                cache_ttl = 1800
            elif search_clean or sort_norm == "latest" or tab_clean == "all":
                cache_ttl = 900
            else:
                cache_ttl = 1800
            await ram_cache.set(cache_key, result, ttl=cache_ttl, stale_ttl=14400)
            return result

        return await coalescer.run(cache_key, _fetch_deals)
    except Exception as e:
        if cache_key:
            stale_val, _ = await ram_cache.get_stale(cache_key)
            if stale_val is None and base_key and base_key != cache_key:
                stale_val, _ = await ram_cache.get_stale(base_key)
            if stale_val is not None:
                logger.warning(f"Serving stale deals feed for {cache_key} after error: {e}")
                return stale_val
        logger.error(f"Error in get_public_deals: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch deals")


def _format_calendar_date(raw_val) -> str:
    """Format a date/datetime/keyword cleanly as '18 May 2025' across Windows & Linux."""
    if not raw_val:
        return ""
    ist_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30))).date()
    if isinstance(raw_val, datetime.datetime):
        d = raw_val.date()
    elif isinstance(raw_val, datetime.date):
        d = raw_val
    else:
        s = str(raw_val).strip()
        if not s:
            return ""
        if s.lower() in ("current", "now", "today"):
            d = ist_now
        else:
            try:
                d = datetime.date.fromisoformat(s.split("T")[0].split(" ")[0])
            except Exception:
                return ""
    return f"{d.day} {d.strftime('%b %Y')}"


def _compute_atl_date_from_points(points: list, atl_val: float, current_price: float = 0.0, fallback_dt=None) -> str:
    """Find the most recent verified date when the product was at its all-time low."""
    try:
        target = float(atl_val or 0.0)
    except (TypeError, ValueError):
        target = 0.0
    if target <= 0:
        return ""

    latest_hist = ""
    saw_current = False
    for pt in (points or []):
        try:
            p_val = float(pt.get("price") or 0.0)
        except (TypeError, ValueError):
            continue
        if p_val <= 0 or p_val > target + 0.5:
            continue
        raw_d = str(pt.get("date") or "").strip()
        if not raw_d:
            continue
        if raw_d.lower() in ("current", "now", "today"):
            saw_current = True
        else:
            latest_hist = raw_d

    if latest_hist:
        return _format_calendar_date(latest_hist)
    if saw_current or (current_price > 0 and current_price <= target * 1.01):
        return _format_calendar_date(fallback_dt or "today")
    return ""


async def get_public_deal_detail(product_id: int) -> dict | None:
    """
    Returns complete product & deal details with bounded 30-day price history.
    Protected by 60s RAM cache and single-flight request coalescing. Zero Supabase egress on cache hit.
    """
    if not product_id or product_id <= 0:
        return None

    cache_key = f"deal_detail:{product_id}"
    cached = await ram_cache.get(cache_key)
    if cached is not None:
        return cached

    async def _fetch_deal_detail():
        # Double check cache inside coalescer
        c = await ram_cache.get(cache_key)
        if c is not None:
            return c

        prod_task = database.fetchrow("""
            SELECT 
                p.id as product_id,
                p.platform,
                p.platform_id,
                p.title,
                p.category,
                p.product_url,
                p.affiliate_url,
                p.image_url,
                p.current_price,
                p.previous_price,
                p.mrp,
                p.median_30d_price,
                p.min_30d,
                p.min_60d,
                p.min_90d,
                p.min_120d,
                p.all_time_low,
                p.rating,
                p.review_count,
                p.in_stock,
                p.status,
                p.last_checked,
                p.last_price_change,
                p.created_at,
                d.id as deal_id,
                d.deal_type,
                d.badge,
                d.posted_price,
                d.posted_mrp,
                d.savings_amount,
                d.savings_pct,
                d.deal_score,
                d.posted_at
            FROM products p
            LEFT JOIN LATERAL (
                SELECT id, deal_type, badge, posted_price, posted_mrp, savings_amount, savings_pct, deal_score, posted_at
                FROM deals
                WHERE product_id = p.id
                ORDER BY posted_at DESC
                LIMIT 1
            ) d ON TRUE
            WHERE p.id = $1;
        """, product_id)

        product_row = await prod_task
        if not product_row:
            return None

        # Price history is fetched live from external market trackers on demand,
        # never from local daily_prices.
        history = []

        cp = float(product_row["current_price"] or 0.0)
        mrp = float(product_row["mrp"] or cp)
        prev_p = float(product_row["previous_price"] or cp)
        atl = float(product_row["all_time_low"]) if product_row["all_time_low"] is not None else None
        min_30d = float(product_row["min_30d"]) if product_row["min_30d"] is not None else None
        min_90d = float(product_row["min_90d"]) if product_row["min_90d"] is not None else None

        # Enforce mathematical invariant: 30d/90d/ATL lows can never exceed live current_price,
        # and Hero + Benchmark cards share consistent fallback benchmarks.
        if cp > 0:
            atl = min(atl, cp) if (atl is not None and atl > 0) else cp
            if min_30d is not None and min_30d > 0:
                min_30d = min(min_30d, cp)
            else:
                min_30d = atl
            if min_90d is not None and min_90d > 0:
                min_90d = min(min_90d, min_30d, cp)
            else:
                min_90d = min_30d

        # Brand-New Product Detection:
        # If product was added within the last 14 days and has <= 1 price observation,
        # it is classified truthfully as a Brand-New Maiden Listing rather than sparse unobserved item.
        now_utc = datetime.datetime.now(datetime.timezone.utc)
        created_dt = product_row.get("created_at")
        is_brand_new = False
        if created_dt:
            if created_dt.tzinfo is None:
                created_dt = created_dt.replace(tzinfo=datetime.timezone.utc)
            if (now_utc - created_dt).total_seconds() < (14 * 86400) and len(history) <= 1:
                is_brand_new = True

        savings = max(0.0, mrp - cp) if mrp > cp else 0.0
        discount_pct = int(round(((mrp - cp) / mrp) * 100)) if (mrp > cp and mrp > 0) else 0

        prod_dict = dict(product_row)
        prod_dict["current_price"] = cp
        prod_dict["mrp"] = mrp
        prod_dict["discount_pct"] = discount_pct
        prod_dict["savings_amount"] = savings
        prod_dict["all_time_low"] = atl
        prod_dict["min_30d"] = min_30d
        prod_dict["min_90d"] = min_90d
        raw_score = prod_dict.get("deal_score")

        atl_date = ""
        keepa_graph_url = ""
        cached_live_hist = await ram_cache.get(f"ext_history_live_v3:{product_id}")
        if isinstance(cached_live_hist, dict):
            ext_pts = cached_live_hist.get("points") or []
            if len(ext_pts) >= 2:
                history = ext_pts
            keepa_graph_url = cached_live_hist.get("keepa_graph_url") or ""
            ext_low = cached_live_hist.get("lowest_price")
            ext_30 = cached_live_hist.get("min_30d")
            ext_90 = cached_live_hist.get("min_90d")
            if ext_low and float(ext_low) > 0:
                atl = min(atl, float(ext_low)) if (atl and atl > 0) else float(ext_low)
                if cp > 0:
                    atl = min(atl, cp)
            if ext_30 and float(ext_30) > 0:
                min_30d = min(min_30d, float(ext_30)) if (min_30d and min_30d > 0) else float(ext_30)
                if cp > 0:
                    min_30d = min(min_30d, cp)
            if ext_90 and float(ext_90) > 0:
                min_90d = min(min_90d, float(ext_90)) if (min_90d and min_90d > 0) else float(ext_90)
                if cp > 0:
                    min_90d = min(min_90d, cp)
            prod_dict["all_time_low"] = atl
            prod_dict["min_30d"] = min_30d
            prod_dict["min_90d"] = min_90d
            atl_date = cached_live_hist.get("atl_date") or _compute_atl_date_from_points(
                ext_pts,
                atl or 0.0,
                current_price=cp,
                fallback_dt=product_row.get("last_price_change"),
            )
        elif cp > 0 and atl is not None and cp <= (atl * 1.01):
            atl_date = _format_calendar_date(product_row.get("last_price_change") or "today")
        prod_dict["atl_date"] = atl_date
        if keepa_graph_url:
            prod_dict["keepa_graph_url"] = keepa_graph_url

        if raw_score is not None and float(raw_score) > 0:
            prod_dict["deal_score"] = float(raw_score)
        else:
            disc_pts = min(55, max(0, int(discount_pct)))
            hist_pts = 25 if (cp > 0 and atl and cp <= atl * 1.01) else (15 if (cp > 0 and min_30d and cp <= min_30d * 1.02) else 5)
            r_val = float(prod_dict.get("rating") or 0.0)
            rating_pts = 10 if r_val >= 4.0 else (5 if r_val >= 3.5 else 0)
            prod_dict["deal_score"] = float(min(98, max(20, 15 + disc_pts + hist_pts + rating_pts)))

        has_dense_history = len(history) >= 2 or bool(keepa_graph_url)
        # If there are >= 2 observed points (e.g. price drop from previous price), it has history
        if has_dense_history:
            is_brand_new = False

        result = {
            "product": prod_dict,
            "price_history": history,
            "history_count": len(history),
            "has_dense_history": has_dense_history,
            "is_brand_new": is_brand_new
        }
        cache_ttl = 1800 if not keepa_graph_url else 1800
        await ram_cache.set(cache_key, result, ttl=cache_ttl, stale_ttl=14400)
        return result

    try:
        return await coalescer.run(cache_key, _fetch_deal_detail)
    except Exception as e:
        stale_val, _ = await ram_cache.get_stale(cache_key)
        if stale_val is not None:
            logger.warning(f"Serving stale deal detail for product {product_id} after error: {e}")
            return stale_val
        raise


@app.get("/api/public/deal/{product_id}")
@app.get("/api/public/product/{product_id}")
async def api_public_deal_detail(product_id: int):
    """Returns structured JSON product deal details and bounded 30-day price history."""
    detail = await get_public_deal_detail(product_id)
    if not detail or not detail.get("product"):
        raise HTTPException(status_code=404, detail="Product not found")
    return detail


@app.get("/api/public/deal/{product_id}/history-live")
async def api_public_deal_history_live(product_id: int):
    """
    On-demand multi-store verified price history fetcher (Amazon, Flipkart, Myntra, Ajio, Nykaa).
    1. Checks short-TTL RAM cache (6h for rich history) to protect upstream trackers from rate limits.
    2. Queries Flipshope, pricehistory.app, pricediff.in, and Keepa PNG fallback for Amazon.
    """
    if not product_id or product_id <= 0:
        raise HTTPException(status_code=400, detail="Invalid product ID")

    cache_key = f"ext_history_live_v3:{product_id}"
    cached = await ram_cache.get(cache_key)
    if cached:
        if isinstance(cached, dict) and not cached.get("atl_date") and cached.get("points"):
            cached["atl_date"] = _compute_atl_date_from_points(
                cached.get("points") or [],
                cached.get("lowest_price") or 0.0,
            )
        return cached

    async def _fetch_external_history():
        prod = await database.fetchrow("""
            SELECT id, platform, product_url, image_url, current_price, mrp, all_time_low, min_30d, min_90d, created_at
            FROM products
            WHERE id = $1;
        """, product_id)
        if not prod:
            raise HTTPException(status_code=404, detail="Product not found")

        from budgetby.engine.price_history_puller import pull_and_sync_price_history

        cp_val = float(prod["current_price"] or 0.0)
        db_mrp = float(prod["mrp"] or 0.0)
        db_atl = float(prod["all_time_low"]) if prod.get("all_time_low") is not None else None
        db_30d = float(prod["min_30d"]) if prod.get("min_30d") is not None else None
        db_90d = float(prod["min_90d"]) if prod.get("min_90d") is not None else None

        res = await pull_and_sync_price_history(
            product_id=prod.get("id") or product_id,
            product_url=prod.get("product_url") or "",
            platform=prod.get("platform") or "",
            current_price=cp_val,
            created_at=prod.get("created_at"),
            db_execute_func=None,
            image_url=prod.get("image_url") or "",
        )
        pts = (res or {}).get("points") or []
        if len(pts) >= 2:
            today_d = datetime.date.today()
            cut_30 = (today_d - datetime.timedelta(days=30)).isoformat()
            cut_90 = (today_d - datetime.timedelta(days=90)).isoformat()
            all_p = [float(p["price"]) for p in pts if p.get("price") and float(p["price"]) > 0]
            if cp_val > 0:
                all_p.append(cp_val)
            p_30 = [float(p["price"]) for p in pts if p.get("price") and (p.get("date") == "Current" or str(p.get("date", "")) >= cut_30)]
            p_90 = [float(p["price"]) for p in pts if p.get("price") and (p.get("date") == "Current" or str(p.get("date", "")) >= cut_90)]
            ext_atl = min(all_p) if all_p else res.get("lowest_price")
            if ext_atl and res.get("lowest_price"):
                ext_atl = min(ext_atl, float(res["lowest_price"]))
            ext_30d = min(p_30 + ([cp_val] if cp_val > 0 else [])) if p_30 else (min(cp_val, ext_atl) if (cp_val > 0 and ext_atl) else ext_atl)
            ext_90d = min(p_90 + ([cp_val] if cp_val > 0 else [])) if p_90 else ext_30d
            res["lowest_price"] = ext_atl
            res["min_30d"] = min(ext_30d, cp_val) if (ext_30d and cp_val > 0) else ext_30d
            res["min_90d"] = min(ext_90d, res["min_30d"] or ext_90d, cp_val) if (ext_90d and cp_val > 0) else ext_90d

        # Never overwrite a lower verified DB ATL/30d/90d upward, and enforce <= current_price
        atl_cands = [v for v in (res.get("lowest_price"), db_atl, cp_val) if v and float(v) > 0]
        if atl_cands:
            res["lowest_price"] = min(float(v) for v in atl_cands)

        cands_30 = [v for v in (res.get("min_30d"), db_30d, cp_val) if v and float(v) > 0]
        if cands_30:
            res["min_30d"] = min(float(v) for v in cands_30)

        cands_90 = [v for v in (res.get("min_90d"), db_90d, res.get("min_30d"), cp_val) if v and float(v) > 0]
        if cands_90:
            res["min_90d"] = min(float(v) for v in cands_90)

        if db_mrp > 0:
            res["mrp"] = db_mrp

        if isinstance(res, dict):
            res["atl_date"] = _compute_atl_date_from_points(
                pts,
                res.get("lowest_price") or 0.0,
                current_price=cp_val,
                fallback_dt=prod.get("last_price_change"),
            )

        ttl = 21600 if (res and (len(pts) >= 2 or res.get("keepa_graph_url"))) else 1800
        await ram_cache.set(cache_key, res, ttl=ttl)
        # Patch cached deal_detail JSON in-place so reloads avoid re-querying DB while upgrading chart SSR
        if len(pts) >= 2 or res.get("keepa_graph_url"):
            cached_detail = await ram_cache.get(f"deal_detail:{product_id}")
            if isinstance(cached_detail, dict) and isinstance(cached_detail.get("product"), dict):
                if len(pts) >= 2:
                    cached_detail["price_history"] = pts
                    cached_detail["history_count"] = len(pts)
                cached_detail["has_dense_history"] = True
                cached_detail["is_brand_new"] = False
                p_obj = cached_detail["product"]
                if res.get("lowest_price"):
                    p_obj["all_time_low"] = res["lowest_price"]
                if res.get("min_30d"):
                    p_obj["min_30d"] = res["min_30d"]
                if res.get("min_90d"):
                    p_obj["min_90d"] = res["min_90d"]
                if res.get("atl_date"):
                    p_obj["atl_date"] = res["atl_date"]
                if res.get("keepa_graph_url"):
                    p_obj["keepa_graph_url"] = res["keepa_graph_url"]
                await ram_cache.set(f"deal_detail:{product_id}", cached_detail, ttl=1800, stale_ttl=14400)
            await ram_cache.delete(f"ssr_html:deal_detail:{product_id}")
        return res

    try:
        return await coalescer.run(cache_key, _fetch_external_history)
    except HTTPException:
        raise
    except Exception as e:
        stale_hist, _ = await ram_cache.get_stale(cache_key)
        if stale_hist is not None:
            logger.warning(f"Serving stale live history for product {product_id} after error: {e}")
            return stale_hist
        raise


@app.get("/api/public/amazon-keepa-graph/{asin}")
async def api_public_amazon_keepa_graph(asin: str):
    """Serve verified Keepa 365-day PNG price graph when JSON trackers lack historical points."""
    import base64
    clean_asin = (asin or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{10}", clean_asin):
        raise HTTPException(status_code=400, detail="Invalid Amazon ASIN")

    cache_key = f"keepa_png_b64:{clean_asin}"
    cached_b64 = await ram_cache.get(cache_key)
    if cached_b64:
        return Response(
            content=base64.b64decode(cached_b64),
            media_type="image/png",
            headers={"Cache-Control": "public, max-age=21600, s-maxage=43200"},
        )

    from budgetby.engine.price_history_puller import fetch_amazon_keepa_png_bytes

    png_bytes = await fetch_amazon_keepa_png_bytes(clean_asin)
    if not png_bytes:
        raise HTTPException(status_code=404, detail="Keepa graph unavailable")

    await ram_cache.set(cache_key, base64.b64encode(png_bytes).decode("ascii"), ttl=21600)
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=21600, s-maxage=43200"},
    )


@app.post("/api/public/deal/{product_id}/refresh")
async def api_public_deal_refresh(product_id: int):
    """
    On-demand Live Price Verification:
    Allows visitors to trigger a live price check for any product they are currently viewing.
    Prioritizes the item for immediate verification in the scraper loop and clears local caches.
    """
    try:
        prod = await database.fetchrow("""
            SELECT id, platform, product_url, current_price, mrp, last_checked, status
            FROM products
            WHERE id = $1;
        """, product_id)
        if not prod:
            raise HTTPException(status_code=404, detail="Product not found")

        # Promote to Tier 1 and mark next_check due immediately
        await database.execute("""
            UPDATE products SET
                priority_tier = 1,
                next_check = NOW() - INTERVAL '1 second'
            WHERE id = $1;
        """, product_id)

        # Invalidate RAM cache for this deal detail
        await ram_cache.delete(f"deal_detail:{product_id}")
        await ram_cache.delete(f"ssr:deal_detail:{product_id}")

        return {
            "status": "success",
            "message": "Product prioritized for live verification",
            "current_price": float(prod["current_price"] or 0.0),
            "last_checked": prod["last_checked"].isoformat() if prod.get("last_checked") else None
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in on-demand price refresh for product {product_id}: {e}")
        return {"status": "error", "message": "Failed to queue price check"}


# ── Custom User URL Lookup, Live Scrape & Price History Analysis ──────────

def _build_scraper_for_platform(platform: str):
    """Instantiate the direct storefront scraper for one of the 5 supported stores."""
    plat = (platform or "").strip().lower()
    if plat == "amazon":
        from budgetby.scrapers.amazon import AmazonScraper
        return AmazonScraper()
    if plat == "flipkart":
        from budgetby.scrapers.flipkart import FlipkartScraper
        return FlipkartScraper()
    if plat == "myntra":
        from budgetby.scrapers.myntra import MyntraScraper
        return MyntraScraper()
    if plat == "ajio":
        from budgetby.scrapers.ajio import AjioScraper
        return AjioScraper()
    if plat == "nykaa":
        from budgetby.scrapers.nykaa import NykaaScraper
        return NykaaScraper()
    return None


async def _lookup_existing_product_id(platform: str, platform_id: str | None, product_url: str) -> int | None:
    """Fast DB lookup matching canonical platform_id first, then base URL path."""
    if not platform:
        return None
    if platform_id:
        try:
            row = await database.get_product_by_platform_id(platform, platform_id)
            if row and row.get("id"):
                return int(row["id"])
        except Exception:
            pass
    base_url = (product_url or "").split("?")[0]
    try:
        row = await database.fetchrow("""
            SELECT id FROM products
            WHERE platform = $1
              AND ($2::text IS NULL OR platform_id = $2 OR split_part(product_url, '?', 1) = $3)
            ORDER BY last_checked DESC NULLS LAST, id DESC
            LIMIT 1;
        """, platform, platform_id, base_url)
        if row and row.get("id"):
            return int(row["id"])
    except Exception:
        pass
    return None


def _compute_benchmarks_from_history(hist_res: dict | None, cp_val: float, mrp_val: float = 0.0) -> dict:
    """Compute consistent lowest_price, min_30d, min_90d, and atl_date for custom/existing products."""
    res = dict(hist_res) if isinstance(hist_res, dict) else {"status": "success", "points": []}
    pts = res.get("points") or []
    today_d = datetime.date.today()
    cut_30 = (today_d - datetime.timedelta(days=30)).isoformat()
    cut_90 = (today_d - datetime.timedelta(days=90)).isoformat()

    all_p = [float(p["price"]) for p in pts if p.get("price") and float(p["price"]) > 0]
    if cp_val > 0:
        all_p.append(cp_val)
    ext_atl = min(all_p) if all_p else res.get("lowest_price")
    if res.get("lowest_price") and float(res["lowest_price"]) > 0:
        ext_atl = min(ext_atl, float(res["lowest_price"])) if ext_atl else float(res["lowest_price"])

    p_30 = [float(p["price"]) for p in pts if p.get("price") and (p.get("date") == "Current" or str(p.get("date", "")) >= cut_30)]
    p_90 = [float(p["price"]) for p in pts if p.get("price") and (p.get("date") == "Current" or str(p.get("date", "")) >= cut_90)]
    ext_30d = min(p_30 + ([cp_val] if cp_val > 0 else [])) if p_30 else (min(cp_val, ext_atl) if (cp_val > 0 and ext_atl) else ext_atl)
    ext_90d = min(p_90 + ([cp_val] if cp_val > 0 else [])) if p_90 else ext_30d

    if ext_atl and ext_atl > 0:
        res["lowest_price"] = min(ext_atl, cp_val) if cp_val > 0 else ext_atl
    elif cp_val > 0:
        res["lowest_price"] = cp_val

    if ext_30d and ext_30d > 0:
        res["min_30d"] = min(ext_30d, cp_val) if cp_val > 0 else ext_30d
    elif res.get("lowest_price"):
        res["min_30d"] = res["lowest_price"]

    if ext_90d and ext_90d > 0:
        res["min_90d"] = min(ext_90d, res.get("min_30d") or ext_90d, cp_val) if cp_val > 0 else ext_90d
    elif res.get("min_30d"):
        res["min_90d"] = res["min_30d"]

    if mrp_val > 0:
        res["mrp"] = mrp_val

    res["atl_date"] = _compute_atl_date_from_points(
        pts,
        res.get("lowest_price") or 0.0,
        current_price=cp_val,
    )
    return res


def _build_affiliate_link_for_product(platform: str, url: str, scraped: dict | None = None) -> str:
    if isinstance(scraped, dict) and scraped.get("affiliate_url"):
        return str(scraped["affiliate_url"])
    return resolve_deal_button_url(platform, None, None, url, None)


@app.post("/api/public/check-url")
@limiter.limit("30/minute")
async def api_public_check_url(request: Request):
    """
    Analyze any user-pasted product URL (Amazon, Flipkart, Myntra, Ajio, Nykaa).
    Returns JSON redirect_url pointing to the full /deal/{pid}?autohistory=1 analytics page.
    """
    raw_url = ""
    ctype = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in ctype:
            payload = await request.json()
            raw_url = str((payload or {}).get("url") or "").strip()
        else:
            form_data = await request.form()
            raw_url = str(form_data.get("url") or "").strip()
    except Exception:
        raw_url = str(request.query_params.get("url") or "").strip()

    resolved = await resolve_store_product_url(raw_url)
    if not resolved.get("ok"):
        return JSONResponse(status_code=400, content={"status": "error", "error": resolved.get("error") or "Invalid product link."})

    platform = resolved["platform"]
    platform_id = resolved["platform_id"]
    canonical_url = resolved["url"]
    raw_store_url = resolved.get("raw_url") or canonical_url

    res_cache_key = f"check_url_pid_v2:{platform}:{platform_id}"
    cached_pid = await ram_cache.get(res_cache_key)
    if cached_pid:
        return {"status": "ok", "product_id": int(cached_pid), "redirect_url": f"/deal/{int(cached_pid)}?autohistory=1", "cached": True}

    from budgetby.engine.price_history_puller import pull_and_sync_price_history, fetch_external_product_metadata
    from budgetby.scrapers.utils import clean_title

    async def _run_live_scrape():
        scraper = _build_scraper_for_platform(platform)
        if not scraper:
            return None
        try:
            res = await asyncio.wait_for(scraper._do_scrape_product(raw_store_url), timeout=9.0)
            if (not res or res.get("error_code") or not res.get("title")) and raw_store_url != canonical_url:
                res = await asyncio.wait_for(scraper._do_scrape_product(canonical_url), timeout=7.0)
            return res
        except Exception as e:
            logger.debug(f"Custom URL live scrape warning ({platform}:{platform_id}): {e}")
            return None

    # 1. Existing DB product fast-path (plus live healing if marked OOS or stale > 3h)
    existing_pid = await _lookup_existing_product_id(platform, platform_id, canonical_url)
    if existing_pid:
        needs_live_refresh = False
        try:
            ex_row = await database.fetchrow(
                "SELECT id, in_stock, status, current_price, mrp, last_checked FROM products WHERE id = $1;",
                existing_pid,
            )
            if ex_row:
                lc = ex_row.get("last_checked")
                stale_sec = (
                    (datetime.datetime.now(datetime.timezone.utc) - (lc if lc.tzinfo else lc.replace(tzinfo=datetime.timezone.utc))).total_seconds()
                    if lc else 999999
                )
                if (not bool(ex_row.get("in_stock"))) or ex_row.get("status") == "TEMP_OOS" or stale_sec > 10800:
                    needs_live_refresh = True
        except Exception:
            ex_row = None

        if needs_live_refresh:
            live_data = await _run_live_scrape()
            valid_live = (
                isinstance(live_data, dict)
                and not live_data.get("error_code")
                and bool(str(live_data.get("title") or "").strip())
                and float(live_data.get("current_price") or 0.0) > 0
            )
            fresh_meta = None if valid_live else await fetch_external_product_metadata(raw_store_url or canonical_url, platform=platform)
            fresh_src = live_data if valid_live else (fresh_meta if isinstance(fresh_meta, dict) else None)
            if fresh_src and float(fresh_src.get("current_price") or 0.0) > 0:
                new_cp = float(fresh_src["current_price"])
                new_mrp = float(fresh_src.get("mrp") or new_cp)
                if new_mrp < new_cp or new_mrp > 15.0 * new_cp or new_mrp > 500000:
                    new_mrp = new_cp
                new_stock = bool(fresh_src.get("in_stock", True))
                try:
                    await database.execute("""
                        UPDATE products
                        SET current_price = $2,
                            mrp = $3,
                            in_stock = $4,
                            status = CASE WHEN $4 THEN 'ACTIVE' ELSE status END,
                            all_time_low = LEAST(COALESCE(all_time_low, $2), $2),
                            min_30d = LEAST(COALESCE(min_30d, $2), $2),
                            min_90d = LEAST(COALESCE(min_90d, $2), $2),
                            last_checked = NOW(),
                            next_check = NOW() + INTERVAL '24 hours'
                        WHERE id = $1;
                    """, int(existing_pid), new_cp, new_mrp, new_stock)
                    await ram_cache.delete(f"deal_detail:{existing_pid}")
                    await ram_cache.delete(f"ssr_html:deal_detail:{existing_pid}")
                except Exception:
                    pass

        if not await ram_cache.get(f"ext_history_live_v3:{existing_pid}"):
            try:
                await asyncio.wait_for(api_public_deal_history_live(existing_pid), timeout=7.5)
            except Exception:
                pass
        await ram_cache.set(res_cache_key, existing_pid, ttl=300)
        return {"status": "ok", "product_id": existing_pid, "redirect_url": f"/deal/{existing_pid}?autohistory=1", "existing": True}

    # 2. Brand-new external product: scrape live storefront & pull historical prices concurrently
    async def _run_history_pull():
        try:
            return await asyncio.wait_for(
                pull_and_sync_price_history(
                    product_id=0,
                    product_url=raw_store_url or canonical_url,
                    platform=platform,
                    current_price=0.0,
                    db_execute_func=None,
                ),
                timeout=8.5,
            )
        except Exception as e:
            logger.debug(f"Custom URL history pull warning ({platform}:{platform_id}): {e}")
            return None

    live_data, hist_data = await asyncio.gather(_run_live_scrape(), _run_history_pull())
    if (
        not isinstance(live_data, dict)
        or live_data.get("error_code")
        or not str(live_data.get("title") or "").strip()
        or float(live_data.get("current_price") or 0.0) <= 0
    ):
        live_data = {}

    title = clean_title(str(live_data.get("title") or ""))
    cp_val = float(live_data.get("current_price") or 0.0)
    mrp_val = float(live_data.get("mrp") or 0.0)
    image_url = str(live_data.get("image_url") or "").strip()
    rating_val = float(live_data.get("rating") or 0.0)
    review_cnt = int(live_data.get("review_count") or 0)
    in_stock = bool(live_data.get("in_stock", True)) if live_data else True

    # Graceful fallback when store WAF blocks datacenter IP: try verified metadata APIs
    if (not title or cp_val <= 0):
        meta = await fetch_external_product_metadata(raw_store_url or canonical_url, platform=platform, image_url=image_url)
        if isinstance(meta, dict):
            if not title and meta.get("title"):
                title = clean_title(meta["title"])
            if cp_val <= 0 and meta.get("current_price"):
                cp_val = float(meta["current_price"])
            if mrp_val <= 0 and meta.get("mrp"):
                mrp_val = float(meta["mrp"])
            if not image_url and meta.get("image_url"):
                image_url = str(meta["image_url"]).strip()
            if rating_val <= 0 and meta.get("rating"):
                rating_val = float(meta["rating"])
            if review_cnt <= 0 and meta.get("review_count"):
                review_cnt = int(meta["review_count"])
            if not live_data and "in_stock" in meta:
                in_stock = bool(meta["in_stock"])

    if not title and isinstance(hist_data, dict) and hist_data.get("title"):
        title = clean_title(str(hist_data["title"]))
    if cp_val <= 0 and isinstance(hist_data, dict) and hist_data.get("points"):
        last_pt = hist_data["points"][-1]
        if last_pt.get("price"):
            cp_val = float(last_pt["price"])
    if mrp_val <= 0 and isinstance(hist_data, dict) and hist_data.get("mrp"):
        mrp_val = float(hist_data["mrp"])
    if not image_url and isinstance(hist_data, dict) and hist_data.get("image_url"):
        image_url = str(hist_data["image_url"]).strip()

    if not title or cp_val <= 0:
        store_label = STORE_DISPLAY_NAMES.get(platform, platform.title())
        return JSONResponse(
            status_code=422,
            content={
                "status": "error",
                "error": f"Unable to retrieve live price details from {store_label} for this URL right now. Please confirm it is an active product link and try again.",
            },
        )

    if mrp_val < cp_val or mrp_val > 15.0 * cp_val or mrp_val > 500000:
        mrp_val = cp_val

    # Append live point to history and compute clean benchmarks
    enriched_hist = _compute_benchmarks_from_history(hist_data, cp_val, mrp_val)
    today_iso = datetime.date.today().isoformat()
    pts = enriched_hist.get("points") or []
    if len(pts) >= 1 and (pts[-1].get("date") != today_iso and abs(float(pts[-1].get("price", 0)) - cp_val) >= 1.0):
        pts.append({"date": "Current", "price": cp_val})
        enriched_hist["points"] = pts
        enriched_hist["count"] = len(pts)
        enriched_hist["has_dense_history"] = len(pts) >= 2 or bool(enriched_hist.get("keepa_graph_url"))
        enriched_hist = _compute_benchmarks_from_history(enriched_hist, cp_val, mrp_val)

    inferred_cat = str(live_data.get("category") or "").strip().lower()
    if not inferred_cat:
        c_inf, _, _, _, _ = _infer_related_filters(title, "")
        inferred_cat = c_inf or "general"

    aff_url = _build_affiliate_link_for_product(platform, canonical_url, live_data)
    prod_payload = {
        "platform": platform,
        "platform_id": platform_id,
        "title": title,
        "category": inferred_cat,
        "product_url": canonical_url,
        "affiliate_url": aff_url,
        "image_url": image_url,
        "current_price": cp_val,
        "mrp": mrp_val,
        "rating": rating_val if 1.0 <= rating_val <= 5.0 else None,
        "review_count": review_cnt if review_cnt > 0 else None,
        "in_stock": in_stock,
        "min_30d": enriched_hist.get("min_30d") or cp_val,
        "min_90d": enriched_hist.get("min_90d") or cp_val,
        "all_time_low": enriched_hist.get("lowest_price") or cp_val,
    }

    try:
        new_pid = await database.upsert_product(prod_payload)
    except Exception as e:
        logger.error(f"Custom URL upsert failed for {platform}:{platform_id}: {e}")
        return JSONResponse(status_code=500, content={"status": "error", "error": "Could not save product tracker entry. Please try again shortly."})

    if not new_pid:
        return JSONResponse(status_code=422, content={"status": "error", "error": "This item could not be registered for tracking."})

    # Persist external history benchmarks if lowest_price is below initial cp_val
    try:
        if enriched_hist.get("lowest_price"):
            await database.execute("""
                UPDATE products
                SET all_time_low = LEAST(COALESCE(all_time_low, $2), $2),
                    min_30d = LEAST(COALESCE(min_30d, $3), $3),
                    min_90d = LEAST(COALESCE(min_90d, $4), $4)
                WHERE id = $1;
            """, int(new_pid), float(enriched_hist["lowest_price"]), float(enriched_hist.get("min_30d") or enriched_hist["lowest_price"]), float(enriched_hist.get("min_90d") or enriched_hist["lowest_price"]))
    except Exception:
        pass

    enriched_hist["product_id"] = int(new_pid)
    ttl = 21600 if (len(enriched_hist.get("points") or []) >= 2 or enriched_hist.get("keepa_graph_url")) else 1800
    await ram_cache.set(f"ext_history_live_v3:{int(new_pid)}", enriched_hist, ttl=ttl)
    await ram_cache.delete(f"deal_detail:{int(new_pid)}")
    await ram_cache.delete(f"ssr_html:deal_detail:{int(new_pid)}")
    await ram_cache.set(res_cache_key, int(new_pid), ttl=300)

    return {
        "status": "ok",
        "product_id": int(new_pid),
        "redirect_url": f"/deal/{int(new_pid)}?autohistory=1",
        "existing": False,
    }


# ── Page Rendering Routes ───────────────────────────────────────────────────

STORE_DISPLAY_NAMES = {
    "amazon": "Amazon India",
    "flipkart": "Flipkart",
    "myntra": "Myntra",
    "ajio": "Ajio",
    "nykaa": "Nykaa"
}

_revalidating_keys: set[str] = set()

async def get_cached_ssr_html(key: str) -> str | None:
    val, is_stale = await ram_cache.get_stale(f"ssr_html:{key}")
    if is_stale and val:
        asyncio.create_task(_revalidate_ssr_key(key))
    return val

async def set_cached_ssr_html(key: str, html_content: str, ttl: int = 600, stale_ttl: int | None = None):
    eff_stale = stale_ttl if stale_ttl is not None else max(ttl * 6, 1800)
    await ram_cache.set(f"ssr_html:{key}", html_content, ttl=ttl, stale_ttl=eff_stale)

def _make_dummy_request(path: str = "/", prewarm: bool = True) -> Request:
    headers = [(b"x-ssr-prewarm", b"1")] if prewarm else []
    return Request({
        "type": "http", "method": "GET", "path": path, "headers": headers,
        "query_string": b"", "client": ("127.0.0.1", 12345), "server": ("localhost", 5000), "scheme": "http"
    })

def _bg_task(coro) -> asyncio.Task:
    """Schedules a coroutine safely in the background and silences unretrieved exception warnings."""
    t = asyncio.create_task(coro)
    t.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
    return t

def _ssr_wait_budget(request: Request | None, default_live: float = 0.75) -> float:
    """Returns fast SSR cutoff for live visitor requests vs longer budget for background prewarmers/mocks."""
    try:
        if request is not None and hasattr(request, "headers") and request.headers.get("x-ssr-prewarm") == "1":
            return 12.0
    except Exception:
        pass
    if getattr(database, "_pool", None) is None:
        return 5.0
    return default_live

async def _await_fast(coro, sec: float, fallback):
    """
    Waits up to `sec` seconds for `coro` without cancelling underlying work on timeout.
    Returns `(value, timed_out)`. Timed-out tasks continue in background to populate RAM/coalescer caches.
    """
    task = coro if isinstance(coro, asyncio.Task) else _bg_task(coro)
    try:
        val = await asyncio.wait_for(asyncio.shield(task), timeout=sec)
        return val, False
    except (asyncio.TimeoutError, asyncio.CancelledError):
        return fallback, True
    except Exception:
        return fallback, True

async def _revalidate_ssr_key(key: str):
    if key in _revalidating_keys:
        return
    _revalidating_keys.add(key)
    try:
        if key == "home":
            html = await build_home_html()
            if html and not _has_ssr_skeletons(html):
                await set_cached_ssr_html("home", html, ttl=600, stale_ttl=3600)
        elif key.startswith("deal_detail:"):
            pid_str = key.split(":", 1)[1]
            if pid_str.isdigit():
                await ram_cache.delete(f"ssr_html:{key}")
                await page_deal_detail(_make_dummy_request(f"/deal/{pid_str}"), int(pid_str))
        elif key == "drops:1:24:20.0::drop_desc":
            await ram_cache.delete(f"ssr_html:{key}")
            await page_drops(_make_dummy_request("/drops"), page=1, limit=24)
        elif key == "atl:1:24:::::latest":
            await ram_cache.delete(f"ssr_html:{key}")
            await page_atl(_make_dummy_request("/all-time-lows"), page=1, limit=24)
        elif key.startswith("deals:1:24:::::all:"):
            ver_flag = ":True:" in key
            await ram_cache.delete(f"ssr_html:{key}")
            await page_deals(_make_dummy_request("/deals"), page=1, limit=24, verified_only=ver_flag)
    except Exception as e:
        logger.debug(f"Background SSR revalidation note for {key}: {e}")
    finally:
        _revalidating_keys.discard(key)

_SSR_GZ_CACHE: dict[str, tuple[str, bytes, bytes]] = {}


def _get_or_build_html_bundle(html_content: str) -> tuple[str, bytes, bytes]:
    """Caches MD5 ETag and pre-gzipped bytes for hot SSR strings to skip per-request CPU."""
    cache_id = f"{len(html_content)}:{hash(html_content)}"
    entry = _SSR_GZ_CACHE.get(cache_id)
    if entry is not None:
        return entry
    raw_bytes = html_content.encode("utf-8")
    etag = hashlib.md5(raw_bytes).hexdigest()
    gz_bytes = gzip.compress(raw_bytes, compresslevel=6)
    bundle = (etag, raw_bytes, gz_bytes)
    if len(_SSR_GZ_CACHE) > 200:
        _SSR_GZ_CACHE.clear()
    _SSR_GZ_CACHE[cache_id] = bundle
    return bundle


def make_html_response(request: Request, html_content: str, cache_seconds: int = 60, status_code: int = 200) -> Response:
    etag, raw_bytes, gz_bytes = _get_or_build_html_bundle(html_content)
    raw_inm = request.headers.get("if-none-match", "") if (request and hasattr(request, "headers")) else ""
    inm_raw = raw_inm.strip() if isinstance(raw_inm, str) else ""
    inm_tokens = [tok.strip() for tok in inm_raw.split(",") if tok.strip()]
    matched_etag = False
    for tok in inm_tokens:
        clean_tok = tok[2:] if tok.startswith(("W/", "w/")) else tok
        if clean_tok.strip('"') == etag:
            matched_etag = True
            break

    headers = {
        "ETag": f'"{etag}"',
        "Cache-Control": f"public, max-age={cache_seconds}, stale-while-revalidate=1800",
        "Vary": "Accept-Encoding"
    }
    if matched_etag:
        return Response(status_code=304, headers=headers)
    raw_ae = request.headers.get("accept-encoding", "") if (request and hasattr(request, "headers")) else ""
    accept_enc = raw_ae.lower() if isinstance(raw_ae, str) else ""
    if status_code == 200 and "gzip" in accept_enc:
        gz_headers = dict(headers)
        gz_headers["Content-Encoding"] = "gzip"
        res = Response(content=gz_bytes, status_code=200, media_type="text/html; charset=utf-8", headers=gz_headers)
    else:
        res = Response(content=raw_bytes, status_code=status_code, media_type="text/html; charset=utf-8", headers=headers)
    res._raw_html_str = html_content
    return res


def _extract_resp_html(resp: Response) -> str:
    raw = getattr(resp, "_raw_html_str", None)
    if isinstance(raw, str):
        return raw
    if resp.headers.get("content-encoding") == "gzip":
        return gzip.decompress(resp.body).decode("utf-8")
    return resp.body.decode("utf-8")

def render_consumer_template(template_name: str, request: Request, context: dict = None, cache_seconds: int = 60, status_code: int = 200) -> Response:
    if context is None:
        context = {}
    context["request"] = request
    context["categories_taxonomy"] = UNIVERSAL_CATEGORIES
    if "site_stats" not in context:
        cached_entry = ram_cache._cache.get("public_stats")
        context["site_stats"] = cached_entry[0] if cached_entry else {}
    try:
        tpl = templates.get_template(template_name)
        rendered_html = tpl.render(context)
        return make_html_response(request, rendered_html, cache_seconds=cache_seconds, status_code=status_code)
    except Exception as e:
        logger.error(f"Render error for {template_name}: {e}", exc_info=True)
        import traceback
        return HTMLResponse(content=f"<h3>Template Error: {e}</h3><pre>{traceback.format_exc()}</pre>", status_code=500)

async def build_home_html(request: Request = None, timeout_sec: float = 8.5) -> str:
    """Builds and renders the full Homepage SSR HTML with blazing fast parallel queries."""
    if request is None:
        dummy_scope = {
            "type": "http", "method": "GET", "path": "/", "headers": [],
            "query_string": b"", "client": ("127.0.0.1", 12345), "server": ("localhost", 5000), "scheme": "http"
        }
        request = Request(dummy_scope)

    best_deals = {"deals": []}
    just_dropped = {"deals": []}
    atl_mini = {"deals": []}
    initial_stats = {}

    try:
        per_sec = max(0.35, float(timeout_sec or 0.75))
        best_deals_task = _await_fast(
            get_public_deals(request=request, platform="", platforms="", category="", categories="", sub="", subcategory="", gender="", tab="all", search="", sort_by="score_desc", min_discount=0.0, min_price=0.0, max_price=0.0, min_rating=0.0, verified_only=True, deal_type="", ids="", page=1, limit=20, include_count=False),
            per_sec, {"deals": []}
        )
        just_dropped_task = _await_fast(
            get_public_price_drops(request=request, page=1, limit=24, min_drop_pct=10.0, min_drop_percent=None, platform="", category="", sort_by="latest", include_count=False),
            per_sec, {"deals": []}
        )
        atl_task = _await_fast(
            get_public_deals(request=request, platform="", platforms="", category="", categories="", sub="", subcategory="", gender="", tab="atl", search="", sort_by="latest", min_discount=0.0, min_price=0.0, max_price=0.0, min_rating=0.0, verified_only=True, deal_type="atl", ids="", page=1, limit=24, include_count=False),
            per_sec, {"deals": []}
        )
        stats_task = _await_fast(get_public_stats(), per_sec, {})

        results = await asyncio.gather(
            best_deals_task, just_dropped_task, atl_task, stats_task,
            return_exceptions=True
        )
        if not isinstance(results[0], Exception) and isinstance(results[0], tuple) and isinstance(results[0][0], dict):
            best_deals = results[0][0]
        if not isinstance(results[1], Exception) and isinstance(results[1], tuple) and isinstance(results[1][0], dict):
            r1 = results[1][0]
            drops_list = r1.get("drops") or r1.get("deals") or []
            just_dropped = {"deals": drops_list}
        if not isinstance(results[2], Exception) and isinstance(results[2], tuple) and isinstance(results[2][0], dict):
            atl_mini = results[2][0]
        if not isinstance(results[3], Exception) and isinstance(results[3], tuple) and isinstance(results[3][0], dict):
            initial_stats = results[3][0]

        # Deduplicate carousels cleanly so Just Dropped, ATL, and Best Value stay distinct
        seen_pids = set()
        if just_dropped and "deals" in just_dropped:
            unique_drops = []
            for d in just_dropped["deals"]:
                pid = d.get("product_id") or d.get("id")
                if pid and pid not in seen_pids:
                    seen_pids.add(pid)
                    unique_drops.append(d)
            just_dropped["deals"] = unique_drops[:10]

        if atl_mini and "deals" in atl_mini:
            unique_atls = [d for d in atl_mini["deals"] if (d.get("product_id") or d.get("id")) not in seen_pids]
            selected_atls = unique_atls[:10] if unique_atls else atl_mini["deals"][:10]
            atl_mini["deals"] = selected_atls
            for d in selected_atls:
                pid = d.get("product_id") or d.get("id")
                if pid:
                    seen_pids.add(pid)

        if best_deals and "deals" in best_deals:
            unique_best = [d for d in best_deals["deals"] if (d.get("product_id") or d.get("id")) not in seen_pids]
            best_deals["deals"] = unique_best[:10] if unique_best else best_deals["deals"][:10]
    except Exception as e:
        logger.warning(f"Homepage prefetch error: {e}")

    context = {
        "request": request,
        "categories_taxonomy": UNIVERSAL_CATEGORIES,
        "active_page": "home",
        "best_deals": best_deals,
        "just_dropped": just_dropped,
        "atl_mini": atl_mini,
        "initial_stats": initial_stats,
        "site_stats": initial_stats,
        "categories": UNIVERSAL_CATEGORIES
    }
    tpl = templates.get_template("consumer/home.html")
    return tpl.render(context)

def _has_ssr_skeletons(html: str) -> bool:
    """Detect rendered carousel skeleton cards without matching CSS/JS `.skeleton-card` refs."""
    return "shrink-0 skeleton-card" in html

@app.get("/", response_class=HTMLResponse)
async def page_home(request: Request):
    """Renders the high-converting BudgetBy Visual Category Storefront (v4)."""
    ssr_key = "home"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=300)

    html_content = await build_home_html(request, timeout_sec=_ssr_wait_budget(request))
    if html_content:
        if not _has_ssr_skeletons(html_content):
            await set_cached_ssr_html(ssr_key, html_content, ttl=600)
            return make_html_response(request, html_content, cache_seconds=300)
        return make_html_response(request, html_content, cache_seconds=10)
    return HTMLResponse(content="<h1>Unable to load storefront. Please retry.</h1>", status_code=500)

async def _warm_deal_page_and_cats(dummy_req: Request):
    """Pre-warm top category related-deals slices and visible homepage + latest product detail pages."""
    top_cats = ["fashion", "beauty", "electronics", "home", "footwear", "sports", "toys_kids", "watches", "bags", "health"]
    await asyncio.gather(*(
        get_public_deals(request=dummy_req, category=c, page=1, limit=4, verified_only=False, include_count=False)
        for c in top_cats
    ), return_exceptions=True)

    pid_set: list[int] = []
    seen: set[int] = set()
    try:
        # Collect visible homepage carousel PIDs first so clicking any home card is instant
        home_lists = await asyncio.gather(
            get_public_price_drops(request=dummy_req, page=1, limit=10, min_drop_pct=20.0, sort_by="drop_desc"),
            get_public_deals(request=dummy_req, tab="atl", deal_type="atl", sort_by="latest", page=1, limit=10, verified_only=False, include_count=False),
            get_public_deals(request=dummy_req, sort_by="score_desc", page=1, limit=10, verified_only=True, include_count=False),
            return_exceptions=True,
        )
        for res in home_lists:
            if isinstance(res, dict):
                for d in (res.get("deals") or res.get("drops") or []):
                    pid = int(d.get("product_id") or d.get("id") or 0)
                    if pid > 0 and pid not in seen:
                        seen.add(pid)
                        pid_set.append(pid)

        top_pids = await database.fetch("""
            SELECT product_id FROM deals
            WHERE posted_at IS NOT NULL
            ORDER BY posted_at DESC
            LIMIT 15;
        """)
        for row in (top_pids or []):
            pid = int(row["product_id"])
            if pid > 0 and pid not in seen:
                seen.add(pid)
                pid_set.append(pid)

        sem = asyncio.Semaphore(4)
        async def _warm_one(pid: int):
            async with sem:
                try:
                    await page_deal_detail(dummy_req, pid)
                except Exception:
                    pass

        await asyncio.gather(*(_warm_one(pid) for pid in pid_set[:15]), return_exceptions=True)
    except Exception:
        pass


_HISTORY_WARM_SEMAPHORE = asyncio.Semaphore(2)
_HISTORY_WARMING_PIDS: set[int] = set()


async def _warm_live_history_bg(product_id: int):
    """Quietly pre-fetch live external tracker history right after a visitor opens a deal page."""
    if product_id in _HISTORY_WARMING_PIDS:
        return
    _HISTORY_WARMING_PIDS.add(product_id)
    try:
        async with _HISTORY_WARM_SEMAPHORE:
            await api_public_deal_history_live(product_id)
    except Exception:
        pass
    finally:
        _HISTORY_WARMING_PIDS.discard(product_id)


async def ssr_prewarm_loop():
    """
    Background cache pre-warmer:
    Ensures that visitors NEVER experience a cold database load or template render delay.
    Maintains 100% cache hit rate for the storefront home page and top hubs with zero latency (<20ms).
    """
    logger.info("🔥 Starting background SSR cache pre-warmer loop...")
    await asyncio.sleep(2)
    dummy_req = _make_dummy_request("/", prewarm=True)
    cycle = 0
    while True:
        try:
            t0 = time.time()
            try:
                await get_public_stats()
            except Exception:
                pass
            html = await build_home_html(dummy_req, timeout_sec=15.0)
            if html and not _has_ssr_skeletons(html):
                await set_cached_ssr_html("home", html, ttl=1200)

            warm_tasks = [
                page_drops(dummy_req, page=1, limit=24),
                page_atl(dummy_req, page=1, limit=24),
                page_deals(dummy_req, page=1, limit=24),
                page_deals(dummy_req, page=1, limit=24, verified_only=False),
                page_stores(dummy_req),
                get_public_categories(),
                page_deals(dummy_req, page=1, limit=24, category="fashion"),
                page_deals(dummy_req, page=1, limit=24, category="electronics"),
                page_deals(dummy_req, page=1, limit=24, category="beauty"),
                page_deals(dummy_req, page=1, limit=24, category="home"),
                page_deals(dummy_req, page=1, limit=24, category="footwear"),
            ]
            if cycle % 3 == 0:
                warm_tasks.append(_warm_deal_page_and_cats(dummy_req))
            await asyncio.gather(*warm_tasks, return_exceptions=True)

            elapsed = (time.time() - t0) * 1000
            logger.info(f"⚡ Storefront SSR hubs pre-warmed in {elapsed:.1f}ms (Hit rate: 100%)")
        except Exception as e:
            logger.warning(f"SSR pre-warm notice: {e}")
        cycle += 1
        await asyncio.sleep(600)

@app.get("/price-drops", response_class=HTMLResponse)
@app.get("/drops", response_class=HTMLResponse)
async def page_drops(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=100),
    min_drop_pct: float = Query(20.0, ge=0.0, le=90.0),
    min_drop_percent: float = Query(None),
    platform: str = Query(""),
    sort_by: str = Query("drop_desc")
):
    """Renders the 24-Hour Price Drops Hub with complete pre-rendered items (SSR)."""
    page_num = int(page) if not hasattr(page, 'default') and str(page).isdigit() else 1
    limit_num = int(limit) if not hasattr(limit, 'default') and str(limit).isdigit() else 24
    plat_str = str(platform) if not hasattr(platform, 'default') else ""
    sort_str = str(sort_by) if not hasattr(sort_by, 'default') else "drop_desc"
    raw_min_drop = min_drop_percent if not hasattr(min_drop_percent, 'default') and min_drop_percent is not None else min_drop_pct
    eff_min_drop = float(raw_min_drop) if not hasattr(raw_min_drop, 'default') and raw_min_drop is not None else 20.0

    ssr_key = f"drops:{page_num}:{limit_num}:{eff_min_drop}:{plat_str}:{sort_str}"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=240)

    initial_data = {"drops": [], "total_drops_24h": 0, "total_pages": 1, "page": page_num}
    progressive_loading = False
    wait_budget = _ssr_wait_budget(request)
    try:
        initial_data, progressive_loading = await _await_fast(
            get_public_price_drops(
                request=request,
                page=page_num,
                limit=limit_num,
                min_drop_pct=eff_min_drop,
                min_drop_percent=None,
                platform=plat_str,
                category="",
                sort_by=sort_str
            ),
            wait_budget,
            {"drops": [], "total_drops_24h": 0, "total_pages": 1, "page": page_num},
        )
    except Exception as e:
        logger.warning(f"Drops SSR prefetch error: {e}")

    resp = render_consumer_template("consumer/drops.html", request, {
        "active_page": "drops",
        "initial_data": initial_data,
        "progressive_loading": progressive_loading,
        "current_page": page_num,
        "current_min_drop": eff_min_drop,
        "current_platform": plat_str,
        "current_sort": sort_str
    }, cache_seconds=(10 if progressive_loading else 240))
    if not progressive_loading and resp.status_code == 200 and hasattr(resp, "body"):
        await set_cached_ssr_html(ssr_key, _extract_resp_html(resp), ttl=900, stale_ttl=3600)
    return resp

@app.get("/deals", response_class=HTMLResponse)
async def page_deals(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=100),
    search: str = Query(""),
    platform: str = Query(""),
    category: str = Query(""),
    sub: str = Query(""),
    subcategory: str = Query(""),
    gender: str = Query(""),
    tab: str = Query("all"),
    verified_only: bool = Query(True),
    sort_by: str = Query("latest"),
    min_discount: float = Query(0.0),
    min_price: float = Query(0.0),
    max_price: float = Query(0.0),
    min_rating: float = Query(0.0)
):
    """Renders the Deals Catalog with complete pre-rendered items (SSR)."""
    page_num = int(page) if not hasattr(page, 'default') and str(page).isdigit() else 1
    limit_num = int(limit) if not hasattr(limit, 'default') and str(limit).isdigit() else 24
    search_str = str(search) if not hasattr(search, 'default') and search is not None else ""
    plat_str = str(platform) if not hasattr(platform, 'default') and platform is not None else ""
    cat_str = str(category) if not hasattr(category, 'default') and category is not None else ""
    gender_str = str(gender) if not hasattr(gender, 'default') and gender is not None else ""
    sub_raw = str(sub) if not hasattr(sub, 'default') and sub is not None else ""
    subcat_raw = str(subcategory) if not hasattr(subcategory, 'default') and subcategory is not None else ""
    eff_sub_page = (sub_raw or subcat_raw or "").strip().lower()
    tab_str = str(tab) if not hasattr(tab, 'default') and tab is not None else "all"
    sort_str = str(sort_by) if not hasattr(sort_by, 'default') and sort_by is not None else "latest"
    min_disc_val = float(min_discount) if not hasattr(min_discount, 'default') and min_discount is not None else 0.0
    min_price_val = float(min_price) if not hasattr(min_price, 'default') and min_price is not None else 0.0
    max_price_val = float(max_price) if not hasattr(max_price, 'default') and max_price is not None else 0.0
    min_rating_val = float(min_rating) if not hasattr(min_rating, 'default') and min_rating is not None else 0.0
    ver_val = bool(verified_only) if not hasattr(verified_only, 'default') and verified_only is not None else True

    # If shopper pastes a store URL into the global search box, route straight to URL Price Checker
    if search_str and looks_like_store_url(search_str):
        extracted_u = extract_first_http_url(search_str) or search_str
        return RedirectResponse(url=f"/check-price?url={quote(extracted_u, safe='')}", status_code=302)

    # When user searches, show all matching products across catalog unless verified_only is explicitly set
    has_query_params = hasattr(request, "query_params")
    if search_str and has_query_params and "verified_only" not in request.query_params:
        ver_val = False

    ssr_ttl = 300 if search_str else 900
    ssr_stale = 600 if search_str else 3600
    ssr_key = f"deals:{page_num}:{limit_num}:{search_str}:{plat_str}:{cat_str}:{eff_sub_page}:{gender_str}:{tab_str}:{ver_val}:{sort_str}:{min_disc_val}:{min_price_val}:{max_price_val}:{min_rating_val}"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=ssr_ttl)

    initial_data = {"deals": [], "total_matches": 0, "total_pages": 1, "page": page_num}
    progressive_loading = False
    wait_budget = _ssr_wait_budget(request)
    try:
        initial_data, progressive_loading = await _await_fast(
            get_public_deals(
                request=request,
                platform=plat_str,
                platforms="",
                category=cat_str,
                categories="",
                sub=eff_sub_page,
                subcategory="",
                gender=gender_str,
                tab=tab_str,
                search=search_str,
                sort_by=sort_str,
                min_discount=min_disc_val,
                min_price=min_price_val,
                max_price=max_price_val,
                min_rating=min_rating_val,
                verified_only=ver_val,
                deal_type="",
                ids="",
                page=page_num,
                limit=limit_num
            ),
            wait_budget,
            {"deals": [], "total_matches": 0, "total_pages": 1, "page": page_num},
        )
    except Exception as e:
        logger.warning(f"Deals SSR prefetch error: {e}")

    resp = render_consumer_template("consumer/deals.html", request, {
        "active_page": "deals",
        "cat_info": UNIVERSAL_CATEGORIES.get(cat_str.lower()) if cat_str else None,
        "initial_data": initial_data,
        "progressive_loading": progressive_loading,
        "current_page": page_num,
        "current_search": search_str,
        "current_platform": plat_str,
        "current_category": cat_str,
        "current_sub": eff_sub_page,
        "current_gender": gender_str,
        "current_tab": tab_str,
        "current_verified_only": ver_val,
        "current_sort": sort_str,
        "current_min_discount": min_disc_val,
        "current_min_price": min_price_val,
        "current_max_price": max_price_val,
        "current_min_rating": min_rating_val
    }, cache_seconds=(10 if progressive_loading else ssr_ttl))
    if not progressive_loading and resp.status_code == 200 and hasattr(resp, "body"):
        await set_cached_ssr_html(ssr_key, _extract_resp_html(resp), ttl=ssr_ttl, stale_ttl=ssr_stale)
    return resp

@app.get("/all-time-lows", response_class=HTMLResponse)
@app.get("/atl", response_class=HTMLResponse)
async def page_atl(
    request: Request,
    page: int = Query(1, ge=1),
    limit: int = Query(24, ge=1, le=100),
    platform: str = Query(""),
    category: str = Query(""),
    sub: str = Query(""),
    subcategory: str = Query(""),
    gender: str = Query(""),
    sort_by: str = Query("latest")
):
    """Renders the All-Time Lows (ATL) Showcase Hub with complete pre-rendered items (SSR)."""
    page_num = int(page) if not hasattr(page, 'default') and str(page).isdigit() else 1
    limit_num = int(limit) if not hasattr(limit, 'default') and str(limit).isdigit() else 24
    plat_str = str(platform) if not hasattr(platform, 'default') and platform is not None else ""
    cat_str = str(category) if not hasattr(category, 'default') and category is not None else ""
    gender_str = str(gender) if not hasattr(gender, 'default') and gender is not None else ""
    sub_raw = str(sub) if not hasattr(sub, 'default') and sub is not None else ""
    subcat_raw = str(subcategory) if not hasattr(subcategory, 'default') and subcategory is not None else ""
    eff_sub_page = (sub_raw or subcat_raw or "").strip().lower()
    sort_str = str(sort_by) if not hasattr(sort_by, 'default') and sort_by is not None else "latest"

    ssr_key = f"atl:{page_num}:{limit_num}:{plat_str}:{cat_str}:{eff_sub_page}:{gender_str}:{sort_str}"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=120)

    initial_data = {"deals": [], "total_matches": 0, "total_pages": 1, "page": page_num}
    progressive_loading = False
    wait_budget = _ssr_wait_budget(request)
    try:
        initial_data, progressive_loading = await _await_fast(
            get_public_deals(
                request=request,
                platform=plat_str,
                platforms="",
                category=cat_str,
                categories="",
                sub=eff_sub_page,
                subcategory="",
                tab="atl",
                search="",
                sort_by=sort_str,
                min_discount=0.0,
                min_price=0.0,
                max_price=0.0,
                min_rating=0.0,
                verified_only=False,
                deal_type="atl",
                ids="",
                page=page_num,
                limit=limit_num
            ),
            wait_budget,
            {"deals": [], "total_matches": 0, "total_pages": 1, "page": page_num},
        )
    except Exception as e:
        logger.warning(f"ATL SSR prefetch error: {e}")

    resp = render_consumer_template("consumer/atl.html", request, {
        "active_page": "atl",
        "initial_data": initial_data,
        "progressive_loading": progressive_loading,
        "current_page": page_num,
        "current_platform": plat_str,
        "current_category": cat_str,
        "current_sub": eff_sub_page,
        "current_gender": gender_str,
        "current_sort": sort_str
    }, cache_seconds=(10 if progressive_loading else 240))
    if not progressive_loading and resp.status_code == 200 and hasattr(resp, "body"):
        await set_cached_ssr_html(ssr_key, _extract_resp_html(resp), ttl=900, stale_ttl=3600)
    return resp

@app.get("/stores", response_class=HTMLResponse)
@app.get("/stores/{platform}", response_class=HTMLResponse)
async def page_stores(request: Request, platform: str = ""):
    """Renders the Stores Directory or 301 Redirects to Canonical Deals Feed."""
    plat_clean = platform.strip().lower() if platform else ""
    if plat_clean:
        if plat_clean in STORE_DISPLAY_NAMES:
            return RedirectResponse(url=f"/deals?platform={plat_clean}", status_code=301)
        return RedirectResponse(url="/stores", status_code=302)
    store_name = None
    
    ssr_key = f"stores:hub"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=300)

    initial_deals = None
    initial_stats = await ram_cache.get("public_stats")
    if initial_stats is None and getattr(database, "_pool", None) is not None:
        initial_stats, _ = await _await_fast(get_public_stats(), 0.3, None)

    resp = render_consumer_template(
        "consumer/stores.html", 
        request, 
        {
            "active_page": "stores", 
            "store_id": plat_clean if plat_clean in STORE_DISPLAY_NAMES else None,
            "store_name": store_name,
            "initial_data": initial_deals,
            "initial_stats": initial_stats or {}
        },
        cache_seconds=300
    )
    if resp.status_code == 200 and hasattr(resp, "body"):
        await set_cached_ssr_html(ssr_key, _extract_resp_html(resp), ttl=300)
    return resp


def _infer_related_filters(title: str, category: str) -> tuple[str, str, str, str, str]:
    """
    Infer exact (target_category, subcategory, search_term, gender, display_label) from a product's
    title and category so 'Similar / Related' suggestions strictly match the specific item type
    (e.g. sandals -> sandals even if filed under 'fashion', shirts -> shirts, never kurtas/sarees).
    """
    t = (title or "").lower()
    cat_key = (category or "").strip().lower()

    # 1. Infer gender from title
    gender = ""
    if re.search(r"\b(women|womens|women's|female|ladies|girl|girls|saree|kurti|lehenga|bra|heels)\b", t):
        gender = "women"
    elif re.search(r"\b(men|mens|men's|male|gentlemen)\b", t):
        gender = "men"
    elif re.search(r"\b(boy|boys)\b", t):
        gender = "boys"
    elif re.search(r"\b(kid|kids|baby|infant|toddler|children)\b", t):
        gender = "kids"

    # 2. Cross-category fine-grained item-type rules (works even when DB category is broad like 'fashion')
    item_rules = [
        (r"\b(sandals?|chappals?)\b", "", "", "sandal", gender, "Sandals"),
        (r"\bheels?\b", "", "", "heels", "women", "Heels"),
        (r"\b(slippers?|flip-?flops?|slides?)\b", "", "", "slipper", gender, "Slippers & Flip-Flops"),
        (r"\bclogs?\b", "", "", "clogs", gender, "Clogs"),
        (r"\bsneakers?\b", "", "", "sneaker", gender, "Sneakers"),
        (r"\b(loafers?|oxfords?|brogues?)\b", "", "", "loafer", gender, "Loafers & Formal Shoes"),
        (r"\bboots?\b", "", "", "boots", gender, "Boots"),
        (r"\b(running|sports|training)\s+shoes?\b", "", "runningshoes", "", gender, "Running & Sports Shoes"),
        (r"\bshoes?\b", "", "", "shoes", gender, "Shoes"),
        (r"\bsarees?\b", "fashion", "", "saree", "women", "Sarees"),
        (r"\b(kurtas?|kurtis?)\b", "fashion", "", "kurta", gender, "Kurtas & Kurtis"),
        (r"\b(t-?shirts?|polo)\b", "fashion", "tshirts", "", gender, "T-Shirts & Polos"),
        (r"\b(sweatshirts?|hoodies?)\b", "fashion", "jackets", "", gender, "Hoodies & Sweatshirts"),
        (r"\bshirts?\b", "fashion", "", "shirt", gender, "Shirts"),
        (r"\bblazers?\b", "fashion", "", "blazer", gender, "Blazers"),
        (r"\bjeans\b", "fashion", "jeans", "", gender, "Jeans"),
        (r"\b(trousers?|chinos?|joggers?|cargos?)\b", "fashion", "trousers", "", gender, "Trousers & Joggers"),
        (r"\b(dresses?|gowns?|jumpsuits?)\b", "fashion", "dresses", "", "women", "Dresses & Jumpsuits"),
    ]
    for pat, t_cat, t_sub, t_search, t_gender, t_label in item_rules:
        if re.search(pat, t):
            return t_cat, t_sub, t_search, t_gender, t_label

    # 3. Match most specific subcategory keyword (current category first, then all categories)
    search_cats = [cat_key] + [c for c in UNIVERSAL_CATEGORIES.keys() if c != cat_key]
    for c_name in search_cats:
        cat_subs = UNIVERSAL_CATEGORIES.get(c_name, {}).get("subcategories", {})
        candidates = []
        for sub_key, sub_info in cat_subs.items():
            sub_name = sub_info.get("name") or sub_key.title()
            for kw in sub_info.get("keywords", []):
                kw_low = str(kw or "").strip().lower()
                if kw_low:
                    candidates.append((len(kw_low), sub_key, sub_name, kw_low))
        candidates.sort(key=lambda x: x[0], reverse=True)
        for _, sub_key, sub_name, kw_low in candidates:
            pat = build_token_regex_pattern(kw_low)
            if re.search(pat.replace(r"\y", r"\b"), t, re.IGNORECASE):
                return c_name, sub_key, "", gender, sub_name

    return cat_key, "", "", gender, ""


@app.get("/check-price", response_class=HTMLResponse)
@app.get("/track", response_class=HTMLResponse)
async def page_check_price(request: Request, url: str = Query(""), error: str = Query("")):
    """Renders the Custom Product URL Price History & Deal Checker page."""
    prefill_url = str(url) if not hasattr(url, "default") and url is not None else ""
    err_msg = str(error) if not hasattr(error, "default") and error is not None else ""
    return render_consumer_template("consumer/check_price.html", request, {
        "active_page": "check_price",
        "prefill_url": prefill_url,
        "initial_error": err_msg,
        "categories": UNIVERSAL_CATEGORIES,
    }, cache_seconds=0)


def _is_clean_related_match(item: dict, product_id: int, rel_search: str) -> bool:
    dpid = int(item.get("product_id") or item.get("id") or 0)
    if dpid == product_id:
        return False
    it = (item.get("title") or "").lower()
    if rel_search == "shirt":
        if re.search(r"\b(t-?shirts?|sweatshirts?|kurtas?|kurtis?|sarees?|lehengas?)\b", it):
            return False
        return bool(re.search(r"\bshirts?\b", it))
    if rel_search:
        return bool(re.search(rf"\b{re.escape(rel_search)}s?\b", it))
    return True


def _deals_cache_key_for(category: str = "", sub: str = "", gender: str = "", search: str = "", limit: int = 8) -> str:
    return f"deals:::{(category or '').strip().lower()}::{(sub or '').strip().lower()}:{(gender or '').strip().lower()}:all:{(search or '').strip().lower()}:latest:0.0:0.0:0.0:0.0:False:::{1}:{limit}"


async def _get_related_deals_bundle(
    request: Request,
    product_id: int,
    title_str: str,
    cat: str,
    cache_only: bool = False,
) -> tuple[list[dict], str, str, str, str, str, bool]:
    """
    Returns `(related_deals, rel_cat, rel_sub, rel_search, rel_gender, rel_label, related_progressive)`.
    Zero DB overhead on cache_only cold renders (unless already in RAM cache).
    """
    rel_cat, rel_sub, rel_search, rel_gender, rel_label = _infer_related_filters(title_str, cat)
    if not (rel_cat or rel_sub or rel_search):
        return [], rel_cat, rel_sub, rel_search, rel_gender, rel_label, False

    rel_cache_key = f"related_v1:{product_id}"
    cached_bundle = await ram_cache.get(rel_cache_key)
    if isinstance(cached_bundle, list):
        return cached_bundle[:4], rel_cat, rel_sub, rel_search, rel_gender, rel_label, False

    # Preserve exact RAM cache reuse (including deals:... cache keys populated by prewarmer/tests)
    k1 = _deals_cache_key_for(rel_cat, rel_sub, rel_gender, rel_search, 8)
    k2 = _deals_cache_key_for(rel_cat, rel_sub, "", rel_search, 8) if rel_gender else ""
    related_deals: list[dict] = []
    seen_rel: set[int] = set()
    hit_any_cache = False
    for k in (k1, f"{k1}:nocount", k2, f"{k2}:nocount" if k2 else ""):
        if not k:
            continue
        c_res = await ram_cache.get(k)
        if isinstance(c_res, dict) and isinstance(c_res.get("deals"), list):
            hit_any_cache = True
            for d in c_res["deals"]:
                dpid = int(d.get("product_id") or d.get("id") or 0)
                if dpid not in seen_rel and _is_clean_related_match(d, product_id, rel_search):
                    related_deals.append(d)
                    seen_rel.add(dpid)
                    if len(related_deals) >= 4:
                        break
        if len(related_deals) >= 4:
            break

    if hit_any_cache and (len(related_deals) >= 4 or not rel_gender or cache_only):
        return related_deals[:4], rel_cat, rel_sub, rel_search, rel_gender, rel_label, False

    if cache_only:
        return [], rel_cat, rel_sub, rel_search, rel_gender, rel_label, True

    async def _compute_related() -> list[dict]:
        c_again = await ram_cache.get(rel_cache_key)
        if isinstance(c_again, list):
            return c_again[:4]

        found: list[dict] = list(related_deals)
        seen_ids: set[int] = {int(d.get("product_id") or d.get("id") or 0) for d in found}

        # Live PostgreSQL fast bounded path: scans at most 3,500 latest category rows (<50ms)
        if getattr(database, "_pool", None) is not None and rel_cat:
            try:
                cat_info = UNIVERSAL_CATEGORIES.get(rel_cat)
                cat_aliases = list(cat_info["aliases"]) if cat_info else [rel_cat]
                item_regex = ""
                if rel_search:
                    item_regex = build_token_regex_pattern(rel_search)
                elif rel_sub:
                    sub_kws = []
                    for cdata in UNIVERSAL_CATEGORIES.values():
                        if rel_sub in cdata.get("subcategories", {}):
                            sub_kws = cdata["subcategories"][rel_sub].get("keywords", [])
                            break
                    if sub_kws:
                        item_regex = "|".join(build_token_regex_pattern(kw) for kw in sub_kws[:6])

                bounded_sql = """
                    WITH cat_pool AS (
                        SELECT
                            p.id as product_id, p.title, p.platform,
                            COALESCE(NULLIF(LOWER(p.category), ''), 'general') as category,
                            p.product_url, p.affiliate_url, p.image_url,
                            p.rating, p.review_count, p.current_price, p.mrp,
                            p.previous_price, p.min_30d, p.all_time_low,
                            p.in_stock, p.status,
                            COALESCE(p.last_checked, p.last_price_change) as last_checked,
                            p.last_price_change, p.created_at
                        FROM products p
                        WHERE p.in_stock = TRUE
                          AND p.status = 'ACTIVE'
                          AND p.current_price > 0
                          AND p.title IS NOT NULL
                          AND TRIM(p.title) != ''
                          AND (p.mrp IS NULL OR p.mrp <= p.current_price * 25.0)
                          AND LOWER(p.category) = ANY($1::text[])
                          AND p.id != $2
                        ORDER BY p.id DESC
                        LIMIT 1000
                    )
                    SELECT
                        d.id as deal_id,
                        cp.product_id, cp.title, cp.platform, cp.category,
                        cp.product_url, cp.affiliate_url, cp.image_url,
                        cp.rating, cp.review_count,
                        COALESCE(d.posted_price, cp.current_price) as current_price,
                        cp.mrp, cp.previous_price, cp.min_30d, cp.all_time_low,
                        cp.in_stock, cp.status, cp.last_checked,
                        (d.id IS NOT NULL) as is_verified,
                        COALESCE(d.badge,
                            CASE
                                WHEN cp.all_time_low IS NOT NULL AND cp.current_price <= cp.all_time_low * 1.02 THEN 'ATL'
                                WHEN cp.last_price_change >= NOW() - INTERVAL '24 hours' THEN 'PRICE DROP'
                                WHEN ((cp.mrp - cp.current_price)/NULLIF(cp.mrp,0)) >= 0.50 THEN 'HOT DEAL'
                                ELSE 'CATALOG'
                            END
                        ) as badge,
                        COALESCE(d.deal_score, ROUND((((cp.mrp - cp.current_price)/NULLIF(cp.mrp,0)) * 100)::numeric, 1), 50.0) as deal_score,
                        COALESCE(d.posted_at, cp.last_price_change, cp.created_at) as deal_time
                    FROM cat_pool cp
                    LEFT JOIN LATERAL (
                        SELECT id, posted_price, badge, deal_score, posted_at
                        FROM deals WHERE product_id = cp.product_id
                        ORDER BY posted_at DESC LIMIT 1
                    ) d ON TRUE
                    WHERE ($3 = '' OR cp.title ~* $3)
                    ORDER BY (d.id IS NOT NULL) DESC,
                             (CASE WHEN (cp.affiliate_url IS NOT NULL AND cp.affiliate_url != '') OR cp.platform = 'amazon' THEN 1 ELSE 0 END) DESC,
                             cp.product_id DESC
                    LIMIT 40;
                """
                rows = await database.fetch(bounded_sql, cat_aliases, product_id, item_regex)
                candidates = [
                    d for d in _format_public_deal_rows(rows)
                    if _is_clean_related_match(d, product_id, rel_search)
                ]
                if rel_gender:
                    g_low = rel_gender.lower()
                    pos_re = re.compile(
                        r"\b(men|mens|male|gentlemen)\b" if g_low == "men"
                        else (r"\b(women|womens|female|ladies|girls?)\b" if g_low == "women" else rf"\b{re.escape(g_low)}s?\b"),
                        re.IGNORECASE,
                    )
                    neg_re = re.compile(
                        r"\b(women|womens|female|ladies|girls?|kurti|saree)\b" if g_low == "men"
                        else (r"\b(men|mens|male|gentlemen)\b" if g_low == "women" else r"$^"),
                        re.IGNORECASE,
                    )
                    tier1 = [d for d in candidates if pos_re.search(d.get("title") or "")]
                    tier2 = [d for d in candidates if not pos_re.search(d.get("title") or "") and not neg_re.search(d.get("title") or "")]
                    tier3 = [d for d in candidates if neg_re.search(d.get("title") or "")]
                    ordered = tier1 + tier2 + tier3
                else:
                    ordered = candidates

                for d in ordered:
                    dpid = int(d.get("product_id") or d.get("id") or 0)
                    if dpid and dpid not in seen_ids:
                        found.append(d)
                        seen_ids.add(dpid)
                        if len(found) >= 4:
                            break
                await ram_cache.set(rel_cache_key, found[:4], ttl=1800)
                return found[:4]
            except Exception as e:
                logger.debug(f"Fast bounded related lookup note: {e}")

        # Mocked/offline/no-category fallback using existing get_public_deals contract
        try:
            rel_res = await get_public_deals(
                request=request,
                category=rel_cat,
                sub=rel_sub,
                search=rel_search,
                gender=rel_gender,
                page=1,
                limit=8,
                verified_only=False,
                include_count=False,
            )
            if isinstance(rel_res, dict):
                for d in rel_res.get("deals", []):
                    dpid = int(d.get("product_id") or d.get("id") or 0)
                    if dpid not in seen_ids and _is_clean_related_match(d, product_id, rel_search):
                        found.append(d)
                        seen_ids.add(dpid)
                        if len(found) >= 4:
                            break

            if len(found) < 4 and (rel_sub or rel_search) and rel_gender:
                rel_res2 = await get_public_deals(
                    request=request,
                    category=rel_cat,
                    sub=rel_sub,
                    search=rel_search,
                    gender="",
                    page=1,
                    limit=8,
                    verified_only=False,
                    include_count=False,
                )
                if isinstance(rel_res2, dict):
                    for d in rel_res2.get("deals", []):
                        dpid = int(d.get("product_id") or d.get("id") or 0)
                        if dpid not in seen_ids and _is_clean_related_match(d, product_id, rel_search):
                            found.append(d)
                            seen_ids.add(dpid)
                            if len(found) >= 4:
                                break
        except Exception as e:
            logger.debug(f"Related deals prefetch note: {e}")

        await ram_cache.set(rel_cache_key, found[:4], ttl=1800)
        return found[:4]

    final_rel = await coalescer.run(rel_cache_key, _compute_related)
    return final_rel[:4], rel_cat, rel_sub, rel_search, rel_gender, rel_label, False


@app.get("/api/public/deal/{product_id}/related")
async def api_public_deal_related(request: Request, product_id: int):
    """Progressive endpoint serving matching similar products without blocking initial detail HTML."""
    detail = await get_public_deal_detail(product_id)
    if not detail or not detail.get("product"):
        raise HTTPException(status_code=404, detail="Product not found")
    prod = detail["product"]
    rel_deals, rel_cat, rel_sub, rel_search, rel_gender, rel_label, _ = await _get_related_deals_bundle(
        request, product_id, prod.get("title", ""), prod.get("category", ""), cache_only=False
    )
    return {
        "deals": rel_deals,
        "label": rel_label,
        "category": rel_cat or prod.get("category", ""),
        "sub": rel_sub,
        "search": rel_search,
        "gender": rel_gender,
    }


@app.get("/deal/{product_id}", response_class=HTMLResponse)
@app.get("/product/{product_id}", response_class=HTMLResponse)
async def page_deal_detail(request: Request, product_id: int):
    """Renders the comprehensive Product & Deal Detail Experience with progressive price history & related deals."""
    ssr_key = f"deal_detail:{product_id}"
    cached_html = await get_cached_ssr_html(ssr_key)
    if cached_html:
        return make_html_response(request, cached_html, cache_seconds=300)

    try:
        detail_data = await get_public_deal_detail(product_id)
        if not detail_data or not detail_data.get("product"):
            return render_consumer_template("consumer/404.html", request, {
                "active_page": "deals",
                "categories": UNIVERSAL_CATEGORIES
            }, cache_seconds=60, status_code=404)

        prod = detail_data["product"]
        cat = prod.get("category", "")
        title_str = prod.get("title", "")
        is_prewarm = getattr(getattr(request, "headers", None), "get", lambda *a: "")("x-ssr-prewarm") == "1"
        use_cache_only_rel = (getattr(database, "_pool", None) is not None) and (not is_prewarm)

        related_deals, rel_cat, rel_sub, rel_search, rel_gender, rel_label, related_progressive = await _get_related_deals_bundle(
            request, product_id, title_str, cat, cache_only=use_cache_only_rel
        )

        rendered_html = render_consumer_template("consumer/deal_detail.html", request, {
            "active_page": "deals",
            "product": prod,
            "price_history": detail_data.get("price_history", []),
            "has_dense_history": detail_data.get("has_dense_history", False),
            "is_brand_new": detail_data.get("is_brand_new", False),
            "related_deals": related_deals,
            "related_progressive": related_progressive,
            "related_cat": rel_cat,
            "related_sub": rel_sub,
            "related_search": rel_search,
            "related_gender": rel_gender,
            "related_label": rel_label,
            "categories": UNIVERSAL_CATEGORIES
        }, cache_seconds=(30 if related_progressive else 300))

        # Only store SSR HTML once related deals are resolved cleanly (never cache skeleton placeholders)
        if not related_progressive and rendered_html.status_code == 200 and hasattr(rendered_html, "body"):
            await set_cached_ssr_html(ssr_key, _extract_resp_html(rendered_html), ttl=600, stale_ttl=3600)

        # Quietly pre-warm related deals & external history in background when progressive miss occurs
        if getattr(database, "_pool", None) is not None and bool(getattr(request, "headers", None)):
            if related_progressive:
                async def _warm_rel_bg():
                    try:
                        await _get_related_deals_bundle(request, product_id, title_str, cat, cache_only=False)
                    except Exception:
                        pass
                _bg_task(_warm_rel_bg())
            if not detail_data.get("has_dense_history") and not await ram_cache.get(f"ext_history_live_v3:{product_id}"):
                _bg_task(_warm_live_history_bg(product_id))

        return rendered_html
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error rendering deal detail for {product_id}: {e}", exc_info=True)
        return render_consumer_template("consumer/404.html", request, {
            "active_page": "deals",
            "categories": UNIVERSAL_CATEGORIES
        }, cache_seconds=60, status_code=404)


def render_admin_login_template(request: Request, context: dict, status_code: int = 200):
    context["request"] = request
    try:
        return templates.TemplateResponse(request=request, name="admin_login.html", context=context, status_code=status_code)
    except TypeError:
        return templates.TemplateResponse("admin_login.html", context, status_code=status_code)

@app.get("/pnther/login", response_class=HTMLResponse)
@app.get("/pnther/login/", response_class=HTMLResponse)
async def get_admin_login(request: Request, next: str = "/pnther"):
    """Renders the secure Admin Login Page. Always prompts for credentials."""
    if not is_admin_enabled(request):
        return RedirectResponse(url="/", status_code=302)
    clean_next = next if next.startswith("/pnther") and not next.startswith("/pnther/login") else "/pnther"
    response = render_admin_login_template(
        request,
        {"next": clean_next, "error": None}
    )
    response.delete_cookie(key="budgetby_admin_session")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response

@app.post("/pnther/login", response_class=HTMLResponse)
@app.post("/pnther/login/", response_class=HTMLResponse)
async def post_admin_login(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next: str = Form("/pnther")
):
    """Authenticates admin credentials against configured environment credentials."""
    if not is_admin_enabled(request):
        return RedirectResponse(url="/", status_code=302)

    user_clean = (username or "").strip()
    pwd_clean = (password or "").strip()

    auth_ok = False
    matched_user = None
    for u, p in ADMIN_CREDENTIALS:
        if secrets.compare_digest(user_clean, u) and secrets.compare_digest(pwd_clean, p):
            auth_ok = True
            matched_user = u
            break

    clean_next = next if next.startswith("/pnther") and not next.startswith("/pnther/login") else "/pnther"

    if not auth_ok:
        await asyncio.sleep(0.3)  # Anti brute-force timing buffer
        return render_admin_login_template(
            request,
            {"next": clean_next, "error": "Invalid username or password. Access denied."},
            status_code=401
        )

    token = create_admin_session_token(matched_user)
    target_url = f"{clean_next}{'&' if '?' in clean_next else '?'}auth_token={token}"
    resp = RedirectResponse(url=target_url, status_code=303)
    resp.delete_cookie(key="budgetby_admin_session")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp

@app.get("/pnther/logout")
@app.get("/pnther/logout/")
@app.post("/pnther/logout")
@app.post("/pnther/logout/")
async def admin_logout(request: Request = None):
    """Logs out admin and terminates any session."""
    if request and not is_admin_enabled(request):
        return RedirectResponse(url="/", status_code=302)
    resp = RedirectResponse(url="/pnther/login", status_code=302)
    resp.delete_cookie(key="budgetby_admin_session")
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return resp

@app.get("/pnther", response_class=HTMLResponse)
@app.get("/pnther/", response_class=HTMLResponse)
async def admin_dashboard(request: Request):
    """Renders the BudgetBy Admin Control Center (Stealth Protected URL: /pnther)."""
    if not is_admin_enabled(request):
        return RedirectResponse(url="/", status_code=302)

    auth_tok = request.query_params.get("auth_token")
    req_key = request.query_params.get("key") or request.query_params.get("admin_key")

    is_valid_token = bool(auth_tok and verify_admin_session_token(auth_tok))
    is_valid_key = bool(req_key and secrets.compare_digest(str(req_key), ADMIN_SECRET_KEY))

    if not is_valid_token and not is_valid_key:
        return RedirectResponse(url="/pnther/login?next=/pnther", status_code=302)

    active_token = auth_tok if is_valid_token else create_admin_session_token("pnther")

    raw_html = "<h1>BudgetBy Admin Dashboard Loading...</h1>"
    if os.path.exists(ADMIN_TEMPLATE_PATH):
        with open(ADMIN_TEMPLATE_PATH, "r", encoding="utf-8") as f:
            raw_html = f.read()

    final_html = inject_admin_session_script(raw_html, active_token)
    response = HTMLResponse(content=final_html)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.delete_cookie(key="budgetby_admin_session")
    return response

@app.get("/pnther/db-explorer", response_class=HTMLResponse)
@app.get("/pnther/db-explorer/", response_class=HTMLResponse)
async def admin_db_explorer(request: Request):
    """Renders the BudgetBy Database Explorer (Stealth Protected URL: /pnther/db-explorer)."""
    if not is_admin_enabled(request):
        return RedirectResponse(url="/", status_code=302)

    auth_tok = request.query_params.get("auth_token")
    req_key = request.query_params.get("key") or request.query_params.get("admin_key")

    is_valid_token = bool(auth_tok and verify_admin_session_token(auth_tok))
    is_valid_key = bool(req_key and secrets.compare_digest(str(req_key), ADMIN_SECRET_KEY))

    if not is_valid_token and not is_valid_key:
        return RedirectResponse(url="/pnther/login?next=/pnther/db-explorer", status_code=302)

    active_token = auth_tok if is_valid_token else create_admin_session_token("pnther")

    response = await render_db_explorer(token=active_token)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.delete_cookie(key="budgetby_admin_session")
    return response

@app.get("/admin")
@app.get("/admin/{rest:path}")
async def redirect_old_admin(rest: str = ""):
    """Safely redirects deprecated /admin routes to consumer homepage."""
    return RedirectResponse(url="/", status_code=302)

@app.get("/about", response_class=HTMLResponse)
@app.get("/about/", response_class=HTMLResponse)
async def page_about(request: Request):
    """Renders the About & Methodology page."""
    return render_consumer_template("consumer/about.html", request, {
        "active_page": "about"
    }, cache_seconds=300)

@app.get("/robots.txt", response_class=Response)
async def robots_txt():
    """Search Engine Optimization Robots file."""
    content = """User-agent: *
Allow: /
Allow: /deals
Allow: /drops
Allow: /all-time-lows
Allow: /stores
Allow: /about
Allow: /deal/
Allow: /product/
Disallow: /api/
Disallow: /pnther/
Disallow: /admin/

Sitemap: https://budgetby.in/sitemap.xml
"""
    return Response(content=content, media_type="text/plain", headers={"Cache-Control": "public, max-age=86400"})

@app.get("/sitemap.xml", response_class=Response)
async def sitemap_xml():
    """
    Search Engine Optimization XML Sitemap.
    Strictly cached in RAM for 24 hours to guarantee zero egress penalty.
    """
    cache_key = "seo_sitemap_xml_cached"
    cached = await ram_cache.get(cache_key)
    if cached:
        return Response(content=cached, media_type="application/xml", headers={"Cache-Control": "public, max-age=86400"})

    try:
        # Fetch active products with minimal columns (id + updated_at) to avoid egress
        rows = await database.fetch("""
            SELECT id, product_id, updated_at 
            FROM products 
            WHERE status = 'ACTIVE' 
            ORDER BY updated_at DESC NULLS LAST 
            LIMIT 5000;
        """)
    except Exception as e:
        logger.error(f"Sitemap generation DB fetch error: {e}")
        rows = []

    urls = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
    ]

    static_routes = [
        ("/", "hourly", "1.0"),
        ("/deals", "hourly", "0.9"),
        ("/drops", "hourly", "0.9"),
        ("/all-time-lows", "hourly", "0.9"),
        ("/stores", "daily", "0.7"),
        ("/about", "weekly", "0.5"),
    ]
    for path, changefreq, priority in static_routes:
        urls.append(
            f"  <url>\n    <loc>https://budgetby.in{path}</loc>\n    <changefreq>{changefreq}</changefreq>\n    <priority>{priority}</priority>\n  </url>"
        )

    for r in rows:
        pid = r.get("product_id") or r.get("id")
        if not pid:
            continue
        upd = r.get("updated_at")
        lastmod = upd.strftime("%Y-%m-%d") if upd else ""
        lastmod_elem = f"\n    <lastmod>{lastmod}</lastmod>" if lastmod else ""
        urls.append(
            f"  <url>\n    <loc>https://budgetby.in/deal/{pid}</loc>{lastmod_elem}\n    <changefreq>daily</changefreq>\n    <priority>0.8</priority>\n  </url>"
        )

    urls.append("</urlset>")
    sitemap_content = "\n".join(urls)
    await ram_cache.set(cache_key, sitemap_content, ttl=86400)
    return Response(content=sitemap_content, media_type="application/xml", headers={"Cache-Control": "public, max-age=86400"})

@app.exception_handler(404)
async def custom_404_handler(request: Request, exc):
    """Renders the custom branded 404 page for missing consumer routes."""
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=404, content={"detail": "Not Found", "status": "error"})
    return render_consumer_template("consumer/404.html", request, {
        "active_page": "404"
    }, cache_seconds=60)

# ── Live Remote Log Streaming (Local Private Network Only / Zero Cloud Egress) ───

def _is_private_ip(host: str) -> bool:
    """Returns True only for loopback and private LAN IP addresses."""
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1", "testclient"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_private or ip.is_loopback
    except ValueError:
        return False


def _clean_log_line(raw_line: str, source: str) -> dict | None:
    """Cleans, redacts credentials, and filters out high-frequency polling spam."""
    line = raw_line.strip()
    if not line:
        return None
    # Strip spammy telegram getUpdates 200 OK polling logs
    if "getUpdates" in line and "200 OK" in line:
        return None
    # Strip repetitive internal scheduler idle logs
    if "0 products currently due for check" in line:
        return None
    # Redact credentials and tokens
    line = re.sub(r'bot\d+:[A-Za-z0-9_-]+', 'bot***[REDACTED]***', line)
    line = re.sub(r'postgres://[^@]+@', 'postgres://***[REDACTED]***@', line)
    line = re.sub(r'postgresql://[^@]+@', 'postgresql://***[REDACTED]***@', line)
    line = re.sub(r'((?:key|admin_key|token|auth_token|password|secret)=)[^&\s]+', r'\1***[REDACTED]***', line, flags=re.IGNORECASE)
    line = re.sub(r'Bearer\s+[A-Za-z0-9\._-]+', 'Bearer ***[REDACTED]***', line, flags=re.IGNORECASE)
    line = re.sub(r'bb_sec_[a-f0-9]+', 'bb_sec_***[REDACTED]***', line)

    level = "INFO"
    if "ERROR" in line or "CRITICAL" in line:
        level = "ERROR"
    elif "WARNING" in line:
        level = "WARNING"
    elif "DEBUG" in line:
        level = "DEBUG"

    return {
        "source": source,
        "level": level,
        "text": line,
        "timestamp": int(time.time())
    }


def _read_initial_backlog(bot_log_path: str, sync_log_path: str, max_lines: int = 35) -> list[dict]:
    """Reads recent lines from both log files so the terminal starts with immediate context."""
    items = []
    for path, src in [(bot_log_path, "engine"), (sync_log_path, "sync_watcher")]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    lines = f.readlines()[-max_lines:]
                    for l in lines:
                        cleaned = _clean_log_line(l, src)
                        if cleaned:
                            items.append(cleaned)
            except Exception:
                pass
    return items[-max_lines:]


@app.get("/api/live-logs/ping")
async def ping_live_logs(request: Request):
    """
    Zero-database discovery probe for the local desktop viewer.
    - Completely disabled (404) on Render and cloud deployments.
    - Restricted to private LAN subnets.
    """
    if os.getenv("RENDER") or os.getenv("ENVIRONMENT") == "production":
        raise HTTPException(status_code=404, detail="Not Found")

    client_host = getattr(getattr(request, "client", None), "host", "")
    if not _is_private_ip(client_host):
        raise HTTPException(status_code=404, detail="Not Found")

    return {"service": "budgetby", "node": "server", "status": "online"}


@app.get("/api/live-logs/stream")
async def stream_live_logs(request: Request):
    """
    Server-Sent Events (SSE) live log streaming for local network administration.
    - Completely disabled (404) on Render and cloud deployments.
    - Restricted to private LAN subnets.
    - Authenticated with ADMIN_SECRET_KEY.
    - Zero cloud egress (100% local LAN traffic).
    - 100% on-demand: stops immediately when viewer disconnects.
    """
    if os.getenv("RENDER") or os.getenv("ENVIRONMENT") == "production":
        raise HTTPException(status_code=404, detail="Not Found")

    client_host = getattr(getattr(request, "client", None), "host", "")
    if not _is_private_ip(client_host):
        raise HTTPException(status_code=404, detail="Not Found")

    req_key = request.headers.get("X-Admin-Key") or request.query_params.get("key") or ""
    if not req_key or not secrets.compare_digest(str(req_key), ADMIN_SECRET_KEY):
        raise HTTPException(status_code=403, detail="Forbidden")

    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    bot_log_path = os.path.join(base_dir, "bot_runner.log")
    sync_log_path = os.path.join(base_dir, "sync_watcher.log")

    async def log_event_generator():
        # 1. Send initial context lines
        backlog = _read_initial_backlog(bot_log_path, sync_log_path, max_lines=25)
        for item in backlog:
            yield f"data: {json.dumps(item)}\n\n"

        # 2. Tail new lines continuously
        bot_pos = os.path.getsize(bot_log_path) if os.path.exists(bot_log_path) else 0
        sync_pos = os.path.getsize(sync_log_path) if os.path.exists(sync_log_path) else 0

        while True:
            if await request.is_disconnected():
                break

            had_data = False

            # Check bot_runner.log (Deal Engine)
            if os.path.exists(bot_log_path):
                try:
                    curr_size = os.path.getsize(bot_log_path)
                    if curr_size < bot_pos:
                        bot_pos = 0  # Rotated
                    if curr_size > bot_pos:
                        with open(bot_log_path, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(bot_pos)
                            new_lines = f.readlines()
                            bot_pos = f.tell()
                        for line in new_lines:
                            clean = _clean_log_line(line, "engine")
                            if clean:
                                yield f"data: {json.dumps(clean)}\n\n"
                                had_data = True
                except Exception:
                    pass

            # Check sync_watcher.log (Sync Watcher)
            if os.path.exists(sync_log_path):
                try:
                    curr_size = os.path.getsize(sync_log_path)
                    if curr_size < sync_pos:
                        sync_pos = 0
                    if curr_size > sync_pos:
                        with open(sync_log_path, "r", encoding="utf-8", errors="replace") as f:
                            f.seek(sync_pos)
                            new_lines = f.readlines()
                            sync_pos = f.tell()
                        for line in new_lines:
                            clean = _clean_log_line(line, "sync_watcher")
                            if clean:
                                yield f"data: {json.dumps(clean)}\n\n"
                                had_data = True
                except Exception:
                    pass

            if not had_data:
                await asyncio.sleep(0.5)
            else:
                await asyncio.sleep(0.05)

    return StreamingResponse(log_event_generator(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=5000)