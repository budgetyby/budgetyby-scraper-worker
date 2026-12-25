"""
BudgetBy — 24/7 Autonomous Continuous Cloud Worker Runner.
Designed to run inside GitHub Actions (Public Worker Repo = Unlimited 100% Free Runner Minutes).

Capabilities:
1. 30-Second Continuous Deal Broadcaster:
   - Posts next verified high-discount deal/price-drop to Telegram @deal_pulse_alerts every 30 seconds.
2. Continuous Price Checking & Scrape Loop:
   - Periodically rechecks existing database products for real price changes.
   - Discovers hot new deals from Amazon, Flipkart, Ajio, Myntra, Nykaa.
3. Keep-Alive Ping:
   - Pings Render web storefront (https://budgetyby.onrender.com/healthz) every 2 minutes so Render stays awake 24/7.
4. Auto-Chaining Self-Relay:
   - Before runner 6-hour limit expires, dispatches next GitHub Action run to ensure 24/7 perpetual uptime.
"""
import os
import re
import sys
import time
import signal
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from curl_cffi.requests import AsyncSession

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("budgetby.worker_runner")

async def keep_alive_loop(duration_secs: int):
    """Pings Render storefront every 120s to ensure Render never spins down."""
    url = "https://budgetyby.onrender.com/healthz"
    end_time = time.time() + duration_secs
    while time.time() < end_time:
        try:
            async with AsyncSession(timeout=10) as session:
                r = await session.get(url)
                logger.info(f"🌐 [KEEP-ALIVE] Render storefront pinged: {r.status_code}")
        except Exception as e:
            logger.debug(f"[KEEP-ALIVE] Notice: {e}")
        await asyncio.sleep(120)

async def periodic_scraper_loop(duration_secs: int):
    """Periodically rechecks prices of database products & searches for new deals."""
    from budgetby.cloud_scraper import run_cloud_scrape_batch
    end_time = time.time() + duration_secs
    # Run first scrape batch after 15 seconds warm-up
    await asyncio.sleep(15)

    while time.time() < end_time:
        try:
            logger.info("🔍 [SCRAPER LOOP] Starting cloud price verification batch (25 products)...")
            stats = await run_cloud_scrape_batch(limit=25, concurrency=5)
            logger.info(f"✅ [SCRAPER BATCH DONE] Scraped={stats.get('scraped')}, PriceDrops={stats.get('price_drops')}, Deals={stats.get('deals_found')}")
        except Exception as e:
            logger.error(f"❌ [SCRAPER BATCH ERROR] {e}")

        # Paced re-check interval: 600 seconds (10 minutes) to slash Supabase network egress
        await asyncio.sleep(600)

async def cloud_maintenance_loop(duration_secs: int):
    """
    Periodic Cloud Database Maintenance Loop:
    Guarantees perpetual 100% free-tier database compliance (<300 MB):
    1. Prunes price history older than 5 days.
    2. Deletes expired post cooldown records.
    3. Deletes ingested telegram channel records older than 14 days.
    4. Cleans expired deal tracking records.
    5. Runs VACUUM ANALYZE to compact disk blocks and update query planner stats.
    """
    from budgetby import database, config
    end_time = time.time() + duration_secs
    # Run first maintenance cycle 30 seconds after worker start
    await asyncio.sleep(30)

    while time.time() < end_time:
        try:
            logger.info("🧹 [DB MAINTENANCE] Starting autonomous cloud database cleanup...")
            pool = database.get_pool()
            if pool:
                async with pool.acquire() as conn:
                    # 1. Clean expired cooldowns
                    del_cd = await conn.execute("DELETE FROM post_cooldowns WHERE expires_at < NOW();")
                    logger.info(f"🧹 [DB MAINTENANCE] Expired cooldowns purged: {del_cd}")

                    # 2. Prune old daily prices (> 5 days)
                    del_dp = await conn.execute("""
                        DELETE FROM daily_prices
                        WHERE date < (NOW() AT TIME ZONE 'Asia/Kolkata')::DATE - ($1 * INTERVAL '1 day')
                    """, config.DAILY_PRICE_RETENTION_DAYS)
                    logger.info(f"🧹 [DB MAINTENANCE] Old daily prices purged: {del_dp}")

                    # 3. Prune old ingested channel deals (> 14 days)
                    del_icd = await conn.execute("DELETE FROM ingested_channel_deals WHERE created_at < NOW() - INTERVAL '14 days';")
                    logger.info(f"🧹 [DB MAINTENANCE] Old ingested channel deals purged: {del_icd}")

                    # 4. Finalize expired deal tracking
                    await database.finalize_expired_tracking()

                    # 5. VACUUM ANALYZE to reclaim disk space
                    await conn.execute("VACUUM ANALYZE daily_prices;")
                    await conn.execute("VACUUM ANALYZE post_cooldowns;")
                    await conn.execute("VACUUM ANALYZE ingested_channel_deals;")
                    logger.info("✅ [DB MAINTENANCE] Autonomous cloud database compaction complete!")
        except Exception as e:
            logger.warning(f"[DB MAINTENANCE] Notice: {e}")

        # Run maintenance every 4 hours (14400s)
        await asyncio.sleep(14400)

async def self_relay_trigger():
    """Triggers the next GitHub Action workflow run before the current one terminates."""
    gh_token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_PAT")
    repo = os.getenv("GITHUB_REPOSITORY", "budgetyby/budgetyby-scraper-worker")
    if not gh_token:
        logger.warning("No GITHUB_TOKEN available for self-relay trigger; relying on cron.")
        return False

    logger.info(f"🔄 [AUTO-RELAY] Dispatching next GitHub Actions workflow run for {repo}...")
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {gh_token}",
        "User-Agent": "BudgetBy-Worker"
    }
    url = f"https://api.github.com/repos/{repo}/actions/workflows/cloud_scraper.yml/dispatches"
    for attempt in range(3):
        try:
            async with AsyncSession(timeout=15) as session:
                resp = await session.post(url, headers=headers, json={"ref": "main"})
                if resp.status_code in (201, 204):
                    logger.info("🎉 [AUTO-RELAY] Next 24/7 worker workflow dispatched successfully!")
                    return True
                else:
                    logger.warning(f"[AUTO-RELAY] Dispatch attempt {attempt+1} returned {resp.status_code}: {resp.text}")
        except Exception as e:
            logger.error(f"[AUTO-RELAY] Attempt {attempt+1} error dispatching next run: {e}")
        await asyncio.sleep(10)
    return False

_SCHEDULE_CACHE = {"ts": 0.0, "utc_hms": [(5, 30), (11, 30)]}

async def _fetch_daily_schedule_utc_list(session, target_repo: str, headers: dict) -> list[tuple[int, int]]:
    """Reads cron 'MM H1,H2 * * *' from daily_commercial.yml so schedule edits apply live without restarting worker."""
    now_ts = time.time()
    if now_ts - _SCHEDULE_CACHE["ts"] < 300:
        return _SCHEDULE_CACHE["utc_hms"]
    try:
        raw_headers = dict(headers)
        raw_headers["Accept"] = "application/vnd.github.raw"
        url = f"https://api.github.com/repos/{target_repo}/contents/.github/workflows/daily_commercial.yml?ref=main"
        resp = await session.get(url, headers=raw_headers)
        if resp.status_code == 200:
            m = re.search(r"cron:\s*['\"](\d+)\s+([\d,]+)\s+\*\s+\*\s+\*['\"]", resp.text)
            if m:
                cron_min = int(m.group(1))
                parsed = [(int(h), cron_min) for h in m.group(2).split(",") if h.strip().isdigit()]
                if parsed and parsed != _SCHEDULE_CACHE["utc_hms"]:
                    logger.info(f"🗓️ [SCHEDULER] Synced live Reel crons from daily_commercial.yml: {parsed} UTC")
                if parsed:
                    _SCHEDULE_CACHE["utc_hms"] = parsed
    except Exception as e:
        logger.debug(f"[SCHEDULER] Could not refresh live cron: {e}")
    _SCHEDULE_CACHE["ts"] = now_ts
    return _SCHEDULE_CACHE["utc_hms"]

async def _is_setup_only_failure(session, headers: dict, run: dict) -> bool:
    """
    Return True ONLY when a workflow run failed inside early runner/dependency setup (step <= 4).
    Prevents retry storms when Instagram auth, account lockouts, or Veo generation fail in Step 5+.
    """
    jobs_url = run.get("jobs_url")
    if not jobs_url:
        return False
    try:
        rj = await session.get(jobs_url, headers=headers)
        if rj.status_code != 200:
            return False
        jobs = rj.json().get("jobs") or []
        saw_failed_step = False
        for job in jobs:
            for step in job.get("steps") or []:
                if step.get("conclusion") != "failure":
                    continue
                saw_failed_step = True
                step_num = int(step.get("number") or 0)
                step_name = (step.get("name") or "").lower()
                if step_num >= 5 or any(
                    tok in step_name
                    for tok in ("5.", "6.", "curate", "commercial", "publish", "preflight", "instagram", "gemini")
                ):
                    return False
        return saw_failed_step
    except Exception:
        return False


async def _should_retry_slot_failure(session, headers: dict, slot_runs: list, max_elapsed_sec: int = 180) -> bool:
    """Allow at most 1 automatic recovery dispatch when the single slot run died in early setup."""
    if len(slot_runs) != 1:
        return False
    run = slot_runs[0]
    if run.get("conclusion") != "failure" or not run.get("updated_at") or not run.get("created_at"):
        return False
    elapsed = (
        datetime.fromisoformat(run["updated_at"].replace("Z", "+00:00"))
        - datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
    ).total_seconds()
    if elapsed >= max_elapsed_sec:
        return False
    return await _is_setup_only_failure(session, headers, run)


async def commercial_dispatch_tick():
    """
    Runs inside the 24/7 cloud worker to bypass GitHub Actions' free-tier cron delays:
    1. Dynamically syncs cron from daily_commercial.yml and dispatches within a 25m window after scheduled IST time.
    2. Every ~90 minutes (outside [slot-20m, slot+30m]), dispatches cloud_session_keeper.yml so cookies stay active.
    """
    pat = os.getenv("COMMERCIAL_DISPATCH_PAT") or os.getenv("GH_PAT")
    if not pat:
        return
    target_repo = os.getenv("COMMERCIAL_REPO", "budgetyby/budgetyby")
    ist = timezone(timedelta(hours=5, minutes=30))
    now_ist = datetime.now(ist)
    now_utc = datetime.now(timezone.utc)
    headers = {
        "Accept": "application/vnd.github.v3+json",
        "Authorization": f"Bearer {pat}",
        "User-Agent": "BudgetBy-Cloud-Dispatcher",
    }
    try:
        async with AsyncSession(timeout=15) as session:
            cron_hms = await _fetch_daily_schedule_utc_list(session, target_repo, headers)
            candidate_slots = []
            for cron_hour, cron_min in cron_hms:
                ist_total_mins = (cron_hour * 60 + cron_min + 330) % 1440
                base_slot_ist = now_ist.replace(hour=ist_total_mins // 60, minute=ist_total_mins % 60, second=0, microsecond=0)
                candidate_slots.extend([base_slot_ist - timedelta(days=1), base_slot_ist, base_slot_ist + timedelta(days=1)])

            dc_url = f"https://api.github.com/repos/{target_repo}/actions/workflows/daily_commercial.yml/runs?per_page=8"
            r_dc = await session.get(dc_url, headers=headers)
            dc_runs = r_dc.json().get("workflow_runs", []) if r_dc.status_code == 200 else []
            dc_busy = any(run.get("status") in ("in_progress", "queued") for run in dc_runs)

            # 1. Exact Daily Commercial Trigger Window (1.5..45 min after each scheduled IST slot: 11 AM & 5 PM)
            if not dc_busy:
                for slot in candidate_slots:
                    diff_mins = (now_ist - slot).total_seconds() / 60.0
                    if 1.5 <= diff_mins <= 45.0:
                        window_start_ist = slot - timedelta(minutes=10)
                        slot_runs = [
                            run for run in dc_runs
                            if datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(ist) >= window_start_ist
                            and "check_auth_only: true" not in (run.get("display_title") or "")
                        ]
                        has_active_or_ok = any(
                            run.get("status") in ("in_progress", "queued") or run.get("conclusion") == "success"
                            for run in slot_runs
                        )
                        # Allow at most 1 automatic recovery dispatch if the only run died in runner/dependency setup (step <= 4)
                        can_retry_preflight = await _should_retry_slot_failure(session, headers, slot_runs, max_elapsed_sec=180)
                        if (not slot_runs or can_retry_preflight) and not has_active_or_ok:
                            disp_url = f"https://api.github.com/repos/{target_repo}/actions/workflows/daily_commercial.yml/dispatches"
                            dr = await session.post(disp_url, headers=headers, json={"ref": "main", "inputs": {"check_auth_only": "false"}})
                            logger.info(f"🎬 [CLOUD SCHEDULER] Dispatched daily_commercial.yml for {slot.strftime('%H:%M IST')} slot at {now_ist.strftime('%H:%M IST')}: status={dr.status_code}")
                            return

            # 2. Exact 6-Hour Top-10 Deals Carousel Trigger (1 AM, 7 AM, 1 PM, 7 PM IST)
            carousel_slots = []
            for day_off in (-1, 0, 1):
                base_day = (now_ist + timedelta(days=day_off)).replace(hour=0, minute=0, second=0, microsecond=0)
                for h_ist in (1, 7, 13, 19):
                    carousel_slots.append(base_day.replace(hour=h_ist))

            ec_url = f"https://api.github.com/repos/{target_repo}/actions/workflows/evening_deals_carousel.yml/runs?per_page=8"
            r_ec = await session.get(ec_url, headers=headers)
            ec_runs = r_ec.json().get("workflow_runs", []) if r_ec.status_code == 200 else []
            ec_busy = any(run.get("status") in ("in_progress", "queued") for run in ec_runs)

            if not ec_busy:
                for cslot in carousel_slots:
                    cdiff_mins = (now_ist - cslot).total_seconds() / 60.0
                    # Wait 1.5 mins for native GitHub cron, then auto-dispatch if missed (up to 150m catchup window)
                    if 1.5 <= cdiff_mins <= 150.0:
                        cwin_start = cslot - timedelta(minutes=15)
                        slot_ec_runs = [
                            run for run in ec_runs
                            if datetime.fromisoformat(run["created_at"].replace("Z", "+00:00")).astimezone(ist) >= cwin_start
                            and "dry_run_ig" not in (run.get("display_title") or "")
                            and "render_only" not in (run.get("display_title") or "")
                        ]
                        has_ec_active_or_ok = any(
                            run.get("status") in ("in_progress", "queued") or run.get("conclusion") == "success"
                            for run in slot_ec_runs
                        )
                        can_retry_ec_preflight = await _should_retry_slot_failure(session, headers, slot_ec_runs, max_elapsed_sec=120)
                        if (not slot_ec_runs or can_retry_ec_preflight) and not has_ec_active_or_ok:
                            disp_ec = f"https://api.github.com/repos/{target_repo}/actions/workflows/evening_deals_carousel.yml/dispatches"
                            er = await session.post(disp_ec, headers=headers, json={"ref": "main", "inputs": {"mode": "publish"}})
                            logger.info(f"🖼️ [CLOUD SCHEDULER] Dispatched evening_deals_carousel.yml for {cslot.strftime('%H:%M IST')} slot at {now_ist.strftime('%H:%M IST')}: status={er.status_code}")
                            return

            # 3. 90-Min Keepalive Trigger (avoid colliding with daily commercial or 6h carousel windows)
            in_quiet_window = any(-20.0 <= (now_ist - slot).total_seconds() / 60.0 <= 30.0 for slot in candidate_slots) or any(
                -15.0 <= (now_ist - cslot).total_seconds() / 60.0 <= 25.0 for cslot in carousel_slots
            )
            if not in_quiet_window:
                sk_url = f"https://api.github.com/repos/{target_repo}/actions/workflows/cloud_session_keeper.yml/runs?per_page=5"
                r_sk = await session.get(sk_url, headers=headers)
                sk_runs = r_sk.json().get("workflow_runs", []) if r_sk.status_code == 200 else []

                # Rate-limit & failure backoff guard
                if sk_runs:
                    if sk_runs[0].get("status") in ("in_progress", "queued"):
                        return
                    latest_any_sk = datetime.fromisoformat(sk_runs[0]["created_at"].replace("Z", "+00:00"))
                    backoff_secs = 7200 if sk_runs[0].get("conclusion") == "failure" else 1800
                    if (now_utc - latest_any_sk).total_seconds() < backoff_secs:
                        return

                latest_ok_ts = None
                for run in (sk_runs + dc_runs[:3]):
                    if run.get("status") in ("in_progress", "queued") or run.get("conclusion") == "success":
                        ts = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
                        if latest_ok_ts is None or ts > latest_ok_ts:
                            latest_ok_ts = ts
                age_secs = (now_utc - latest_ok_ts).total_seconds() if latest_ok_ts else 999999
                if age_secs >= 5400:  # >= 90 minutes (safely inside Google 1PSIDTS lifetime)
                    disp_sk = f"https://api.github.com/repos/{target_repo}/actions/workflows/cloud_session_keeper.yml/dispatches"
                    sr = await session.post(disp_sk, headers=headers, json={"ref": "main"})
                    logger.info(f"🔐 [90M KEEPALIVE] Dispatched cloud_session_keeper.yml (last ok {int(age_secs/60)}m ago): status={sr.status_code}")
    except Exception as e:
        logger.debug(f"[CLOUD DISPATCHER] Notice: {e}")

async def commercial_dispatch_loop(duration_secs: int):
    """Checks every 60s whether daily commercial or 90m session keepalive needs dispatch."""
    end_time = time.time() + duration_secs
    while time.time() < end_time:
        await commercial_dispatch_tick()
        await asyncio.sleep(60)

async def broadcaster_stall_watchdog():
    """Monitors broadcaster activity. If no deal is posted for 15+ minutes, logs alert."""
    from budgetby.broadcaster import broadcaster_stats, get_broadcaster_stats
    last_count = -1
    stall_minutes = 0
    while True:
        await asyncio.sleep(60)
        curr = broadcaster_stats.get("total_posted", 0)
        if curr == last_count:
            stall_minutes += 1
            if stall_minutes in (15, 20, 30):
                logger.warning(f"⚠️ [BROADCASTER WATCHDOG] No deals posted for {stall_minutes} minutes! Status: {get_broadcaster_stats()}")
        else:
            last_count = curr
            stall_minutes = 0

async def main():
    import argparse
    parser = argparse.ArgumentParser(description="BudgetBy 24/7 Cloud Worker")
    parser.add_argument("--duration-minutes", type=int, default=330, help="Run duration in minutes (default: 330 = 5.5 hours)")
    args = parser.parse_args()

    duration_secs = args.duration_minutes * 60
    logger.info(f"🚀 Starting BudgetBy 24/7 Cloud Worker (Duration: {args.duration_minutes} minutes)...")

    # Check 10:15 AM IST video / 90m keepalive dispatch even before RUNNER GUARD exits on watchdog runs
    await commercial_dispatch_tick()

    # Initialize shared database connection pool with retry/backoff for transient DB restarts
    from budgetby import database
    init_backoffs = (10, 20, 30, 45)
    for attempt in range(len(init_backoffs) + 1):
        try:
            await database.init_pool()
            break
        except Exception as db_err:
            if attempt >= len(init_backoffs):
                raise
            delay_s = init_backoffs[attempt]
            logger.warning(
                f"⏳ [DB STARTUP] init_pool attempt {attempt + 1}/{len(init_backoffs) + 1} failed "
                f"({type(db_err).__name__}: {db_err}); retrying in {delay_s}s..."
            )
            await asyncio.sleep(delay_s)

    # Distributed Lease Check on startup:
    # If another runner is already actively heartbeating, exit immediately to save runner minutes and prevent IP collision.
    # Ignore and clear leases belonging to runs explicitly preempted by push/workflow_dispatch.
    is_github_actions = bool(os.getenv("GITHUB_ACTIONS"))
    preempted_raw = os.getenv("PREEMPTED_OLD_RUNNER_IDS", "")
    preempted_ids = {p.strip() for p in preempted_raw.split(",") if p.strip()}
    is_preempting_event = os.getenv("GITHUB_EVENT_NAME", "") in ("push", "workflow_dispatch")
    runner_id = os.getenv("GITHUB_RUN_ID") or f"runner_{os.getpid()}_{int(time.time())}"
    lease = None
    try:
        lease = await database.get_telethon_lease()
    except Exception as lease_err:
        logger.warning(f"⚠️ [RUNNER GUARD] Transient error reading lease: {lease_err}; proceeding carefully.")
    lease_holder = str(lease.get("runner_id") or "") if lease else ""
    if lease_holder and lease_holder != str(runner_id):
        if lease_holder in preempted_ids or is_preempting_event:
            logger.info(f"🔓 [RUNNER GUARD] Clearing lease from preempted runner #{lease_holder}...")
            try:
                await database.release_telethon_lease(lease_holder)
            except Exception:
                pass
        else:
            last_hb = lease.get("last_heartbeat")
            if last_hb:
                elapsed = (datetime.now(timezone.utc) - last_hb).total_seconds()
                if elapsed < 90:
                    logger.info(f"🔒 [RUNNER GUARD] Runner #{lease_holder} is actively healthy (heartbeat {elapsed:.0f}s ago). Exiting watchdog runner gracefully.")
                    await database.close_pool()
                    return

    # Start the 30-second broadcaster
    from budgetby.broadcaster import run_paced_30s_broadcaster, run_continuous_deal_hunter_daemon
    broadcaster_task = asyncio.create_task(run_paced_30s_broadcaster())

    # Start the continuous deal hunter daemon across all 298 category feeds
    hunter_task = asyncio.create_task(run_continuous_deal_hunter_daemon())

    # Start Render keep-alive
    keepalive_task = asyncio.create_task(keep_alive_loop(duration_secs))

    # Start Scraper Loop
    scraper_task = asyncio.create_task(periodic_scraper_loop(duration_secs))

    # Start Autonomous Cloud Database Maintenance loop (perpetual free-tier protection)
    maintenance_task = asyncio.create_task(cloud_maintenance_loop(duration_secs))

    # Start Continuous Affiliate Shortlink Converter Worker (1-by-1 safe conversion of raw deals)
    from budgetby.affiliate.converter_worker import run_affiliate_converter_worker
    converter_task = asyncio.create_task(run_affiliate_converter_worker())

    # Start Broadcaster Stall Watchdog
    watchdog_task = asyncio.create_task(broadcaster_stall_watchdog())

    # Start 10:15 AM IST Exact Commercial Dispatcher & 90m Cookie Keepalive Loop
    commercial_task = asyncio.create_task(commercial_dispatch_loop(duration_secs))

    # Register signal handlers for clean cloud cancellation (SIGTERM/SIGINT)
    shutdown_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    def _sig_handler():
        logger.info("🛑 [SIGNAL] Intercepted termination signal. Initiating graceful shutdown and Telethon release...")
        shutdown_event.set()

    if sys.platform != "win32":
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _sig_handler)
            except Exception:
                pass

    # Wait until duration is almost reached (reserve 5 mins for clean relay)
    sleep_time = max(10, duration_secs - 300)
    logger.info(f"⏳ Main worker active. Self-relay scheduled in {sleep_time/60:.1f} minutes.")
    try:
        await asyncio.wait_for(shutdown_event.wait(), timeout=sleep_time)
        logger.info("Shutdown event triggered before relay timer.")
    except asyncio.TimeoutError:
        logger.info(f"Worker run duration limit ({args.duration_minutes}m) reached. Initiating clean handoff...")

    # Clean shutdown before next worker spins up to guarantee ZERO MTProto session IP collision
    logger.info("Cleaning up active worker tasks and disconnecting Telethon...")
    for t in [broadcaster_task, hunter_task, keepalive_task, scraper_task, maintenance_task, converter_task, watchdog_task, commercial_task]:
        t.cancel()

    try:
        from budgetby.cloud_scraper import close_cloud_telethon_client
        await close_cloud_telethon_client()
    except Exception as e:
        logger.debug(f"Telethon cleanup note: {e}")

    try:
        await database.close_pool()
    except Exception as e:
        logger.debug(f"Database cleanup note: {e}")

    # Trigger relay for perpetual execution only if not cancelled by external SIGTERM
    if not shutdown_event.is_set():
        relay_ok = await self_relay_trigger()
        if relay_ok:
            logger.info("Worker loop finished gracefully. Handed off to next worker.")
        else:
            logger.warning("Relay trigger did not confirm; scheduled cron watchdog will resume shortly.")
    else:
        logger.info("Worker stopped cleanly on external termination signal.")

if __name__ == "__main__":
    asyncio.run(main())
