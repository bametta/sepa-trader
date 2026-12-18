import asyncio
import json
import logging
from datetime import datetime, timedelta

import pytz
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from sqlalchemy import text
from .database import SessionLocal, get_setting, set_setting
from .trader import run_monitor

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler(
    job_defaults={
        # Prevent overlap of the same job (already APScheduler default, set
        # explicitly so a future config change can't accidentally relax it).
        "max_instances": 1,
        # If the scheduler stalls or restarts, collapse all missed firings of
        # an every-minute job into one — don't let a backlog avalanche the
        # monitor or screener watchdogs.
        "coalesce": True,
        # Skip a missed job if it's >60s late by the time APScheduler gets to
        # it — a stale "monday open at 9:35" should not fire at 10:30.
        "misfire_grace_time": 60,
    }
)

_ET = pytz.timezone("America/New_York")


async def _run_monitor_for_mode(admin_uid: int | None, mode: str) -> None:
    """
    Runs the full monitor cycle (trailing stops → exit guard → slot fill) for
    one specific mode.  Uses an independent DB session so paper and live can
    run concurrently without sharing a connection.

    check_post_close and reconcile_db_vs_alpaca are offloaded to a thread-pool
    executor so they never block the asyncio event loop (each makes multiple
    Alpaca API calls that could take 30-60 s).  APScheduler's max_instances=1
    would otherwise see the watchdog still "running" on the next minute tick
    and skip it — causing the "monitor not running every minute" symptom.
    """
    from .position_manager import check_post_close, reconcile_db_vs_alpaca

    db = SessionLocal()
    try:
        result = await run_monitor(db, user_id=admin_uid, mode=mode)
    except Exception as exc:
        logger.error("Watchdog [%s]: monitor failed — %s", mode, exc, exc_info=True)
        return
    finally:
        db.close()

    if isinstance(result, dict) and result.get("status") == "error":
        logger.error("Watchdog [%s]: monitor error — %s", mode, result.get("error"))
        # Skip post-close and reconcile when the monitor itself errored
        # (bad credentials, network failure, etc.) to avoid cascading errors.
        return

    logger.info(
        "Watchdog [%s]: monitor done — portfolio=$%.0f positions=%d",
        mode,
        result.get("portfolio", 0) if isinstance(result, dict) else 0,
        result.get("positions", 0) if isinstance(result, dict) else 0,
    )

    loop = asyncio.get_event_loop()

    # check_post_close — own DB session, runs in thread pool
    def _post_close():
        _db = SessionLocal()
        try:
            check_post_close(_db, mode=mode)
        except Exception as exc:
            logger.error("Watchdog [%s]: check_post_close failed — %s", mode, exc)
        finally:
            _db.close()

    # reconcile_db_vs_alpaca — own DB session, runs in thread pool
    def _reconcile():
        _db = SessionLocal()
        try:
            reconcile_db_vs_alpaca(_db, mode=mode, user_id=admin_uid)
        except Exception as exc:
            logger.error("Watchdog [%s]: reconciliation failed — %s", mode, exc)
        finally:
            _db.close()

    await asyncio.gather(
        loop.run_in_executor(None, _post_close),
        loop.run_in_executor(None, _reconcile),
        return_exceptions=True,
    )


async def _monitor_watchdog():
    """
    Runs every minute.  Fires the monitor for BOTH paper AND live modes when:
      1. monitor_enabled == "true"
      2. It's a weekday between 9:00–16:00 ET
      3. At least monitor_interval_minutes have elapsed since the last run

    Paper and live monitors run concurrently so a live account NEVER misses a
    trade because the operator is viewing/testing the paper account at the time.

    Each mode's auto_execute is controlled independently:
      • paper_auto_execute (default true)
      • live_auto_execute  (default false — must be explicitly enabled)
    """
    db = SessionLocal()
    admin_uid = None
    try:
        admin_row = db.execute(
            text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_uid = admin_row[0] if admin_row else None

        from .database import get_all_user_settings as _gaus
        merged = _gaus(db, admin_uid) if admin_uid else {}

        if merged.get("monitor_enabled", "true") != "true":
            logger.debug("Watchdog: monitor_enabled=false — skipping.")
            return

        now_et = datetime.now(_ET)

        if now_et.weekday() > 4:
            logger.debug("Watchdog: weekend — skipping.")
            return
        # Market opens at 9:30 ET — don't fire before then.
        # Firing at 9:00 would burn monitor_last_run on a closed market,
        # delaying the first real cycle to 9:30 and wasting the Apex sync.
        market_open_et = now_et.hour > 9 or (now_et.hour == 9 and now_et.minute >= 30)
        if not (market_open_et and now_et.hour < 16):
            logger.debug("Watchdog: outside trading hours (%s ET) — skipping.", now_et.strftime("%H:%M"))
            return

        # Pre-market OCO refresh fires at 9:28 and calls _ensure_exit_orders
        # sequentially for every position — it can take 4-6 minutes to finish.
        # If the watchdog fires at 9:30 while the refresh is still running, both
        # call _ensure_exit_orders concurrently → OCO cancel/replace race that
        # leaves positions with wrong targets for one or two cycles.
        # Block the watchdog for the 9:28–9:37 window so the refresh can
        # complete cleanly before the regular monitor cycle starts.
        if now_et.hour == 9 and 28 <= now_et.minute <= 37:
            logger.debug(
                "Watchdog: pre-market refresh window (9:28–9:37 ET) — deferring to avoid OCO race."
            )
            return

        interval = int(merged.get("monitor_interval_minutes", "30") or "30")

        last_run_str = get_setting(db, "monitor_last_run", "")
        elapsed_min  = 9999.0
        if last_run_str:
            try:
                last_run = datetime.fromisoformat(last_run_str)
                if last_run.tzinfo is None:
                    last_run = _ET.localize(last_run)
                elapsed_min = (now_et - last_run).total_seconds() / 60
                if elapsed_min < interval:
                    logger.debug(
                        "Watchdog: elapsed=%.1fm < interval=%dm — skipping (both modes).",
                        elapsed_min, interval,
                    )
                    return
            except (ValueError, TypeError):
                pass

        logger.info(
            "Watchdog: FIRING monitor for both modes [interval=%dm elapsed=%.1fm]",
            interval, elapsed_min,
        )

        # Mark run NOW so concurrent ticks don't double-fire
        set_setting(db, "monitor_last_run", now_et.isoformat())
        db.commit()

    finally:
        db.close()

    # Run paper and live monitors in parallel — independent DB sessions
    await asyncio.gather(
        _run_monitor_for_mode(admin_uid, "paper"),
        _run_monitor_for_mode(admin_uid, "live"),
        return_exceptions=True,
    )


async def _premarket_exit_refresh():
    """
    Fires at 9:28 ET Mon–Fri.
    Refreshes all OCO exit orders for both paper and live before the market
    opens. This ensures OCO targets reflect the current plan (T2, not T1)
    so the software-managed T1 partial exit can work correctly on the open.
    Without this, an OCO placed before the T2-targeting code change fires at
    T1 price the instant the market opens — selling the full position before
    the first monitor cycle has a chance to replace it.
    """
    db = SessionLocal()
    try:
        admin_row = db.execute(
            text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        if not admin_row:
            return
        admin_uid = admin_row[0]
    finally:
        db.close()

    for mode in ("paper", "live"):
        db = SessionLocal()
        try:
            from . import alpaca_client as alp
            from .trader import _ensure_exit_orders
            from .database import get_all_user_settings as _gaus, get_user_setting as _gus

            merged = _gaus(db, admin_uid)
            # Only refresh if auto_execute is on for this mode
            auto_key = "live_auto_execute" if mode == "live" else "paper_auto_execute"
            default  = "false" if mode == "live" else "true"   # live is opt-in; paper is opt-out
            if merged.get(auto_key, default) != "true":
                continue

            # Guard: skip live refresh when no live credentials are configured.
            # Avoids a noisy ERROR on every pre-market refresh for users who
            # only run paper mode — the 401 from Alpaca is not an error, just
            # "not set up yet".
            if mode == "live":
                live_key = _gus(db, "alpaca_live_key", "", admin_uid)
                if not live_key:
                    logger.debug(
                        "Pre-market OCO refresh [live]: no live API key configured — skipping"
                    )
                    continue

            positions    = alp.get_positions_for_user(db, admin_uid, mode)
            open_orders  = alp.get_open_orders_by_symbol_for_user(db, admin_uid, mode)

            if not positions:
                continue

            logger.info(
                "Pre-market OCO refresh [%s]: checking %d position(s)",
                mode, len(positions),
            )
            _ensure_exit_orders(db, positions, open_orders, mode, user_id=admin_uid)
            logger.info("Pre-market OCO refresh [%s]: done", mode)

        except Exception as exc:
            exc_str = str(exc).lower()
            if "unauthorized" in exc_str or '"401"' in exc_str or "401" in exc_str:
                logger.warning(
                    "Pre-market OCO refresh [%s]: Alpaca API returned unauthorized — "
                    "verify API key and secret in Settings → Alpaca", mode,
                )
            else:
                logger.error("Pre-market OCO refresh [%s] failed: %s", mode, exc)
        finally:
            db.close()


async def _monday_open_job():
    """
    Fires once on Monday at 9:35 ET.
    Fills position slots from the weekly plan for BOTH paper and live modes.
    Each mode reads its own auto_execute flag so live is skip-safe by default.
    """
    for mode in ("paper", "live"):
        db = SessionLocal()
        try:
            from .position_manager import run_monday_open
            run_monday_open(db, mode=mode)
        except Exception as exc:
            logger.error("Monday open [%s] failed: %s", mode, exc)
            try:
                from . import telegram_alerts as tg
                tg.alert_system_error_sync(f"Monday open [{mode}]", exc)
            except Exception:
                pass
        finally:
            db.close()


def _check_schedule_slots(db, prefix: str, now_et) -> str | None:
    """
    Check whether either schedule slot (primary or secondary) matches now_et.
    Returns the run_key (YYYY-MM-DD HH:MM) if a slot fires and hasn't run yet,
    or None if nothing should run.

    Primary slot  : {prefix}_schedule_days  + {prefix}_schedule_times
    Secondary slot: {prefix}_schedule_days_2 + {prefix}_schedule_times_2

    Both slots share the same last-run key ({prefix}_last_auto_run) so a run
    from either slot blocks the other for the same minute.
    """
    current_hm  = now_et.strftime("%H:%M")
    current_day = now_et.weekday()
    run_key     = now_et.strftime("%Y-%m-%d %H:%M")

    last_run_key = f"{prefix}_last_auto_run"
    if get_setting(db, last_run_key, "") == run_key:
        return None  # already fired this minute

    def _slot_matches(days_key: str, times_key: str, days_legacy_key: str | None, times_legacy_key: str | None) -> bool:
        days_raw = get_setting(db, days_key, "").strip()
        if days_raw:
            try:
                days = {int(d.strip()) for d in days_raw.split(",") if d.strip().isdigit()}
            except ValueError:
                return False
        elif days_legacy_key:
            try:
                days = {int(get_setting(db, days_legacy_key, "-1"))}
            except ValueError:
                return False
        else:
            return False

        if current_day not in days:
            return False

        times_raw = get_setting(db, times_key, "").strip()
        if times_raw:
            times = {t.strip() for t in times_raw.split(",") if t.strip()}
        elif times_legacy_key:
            t = get_setting(db, times_legacy_key, "").strip()
            times = {t} if t else set()
        else:
            return False

        return current_hm in times

    slot1 = _slot_matches(
        f"{prefix}_schedule_days",   f"{prefix}_schedule_times",
        f"{prefix}_schedule_day" if prefix == "screener" else None,
        f"{prefix}_schedule_time" if prefix == "screener" else None,
    )
    slot2 = _slot_matches(
        f"{prefix}_schedule_days_2", f"{prefix}_schedule_times_2",
        None, None,
    )

    if slot1 or slot2:
        return run_key
    return None


async def _screener_watchdog():
    """
    Runs every minute. Fires the Minervini screener when either schedule
    slot matches (primary or secondary). Supports two independent day+time
    pairs — e.g. weekdays at 16:30 and Sunday at 20:00.
    Tracks last run per minute to prevent double-firing.
    """
    db = SessionLocal()
    run_key = None
    try:
        if get_setting(db, "screener_auto_run", "true") != "true":
            return

        now_et  = datetime.now(_ET)
        run_key = _check_schedule_slots(db, "screener", now_et)
        if not run_key:
            return

        set_setting(db, "screener_last_auto_run", run_key)
        set_setting(db, "screener_status", "running")
        set_setting(db, "screener_error",  "")
        db.commit()

    finally:
        db.close()

    db2 = SessionLocal()
    try:
        from .screener import run_screener
        from sqlalchemy import text as _text
        admin_row = db2.execute(
            _text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_id = admin_row[0] if admin_row else None

        logger.info("Scheduled screener starting (%s ET)...", run_key)
        plan = run_screener(db2, user_id=admin_id)
        set_setting(db2, "screener_status", "done")
        set_setting(db2, "screener_count",  str(len(plan)))
        logger.info("Scheduled screener done. %d stocks selected.", len(plan))
    except Exception as exc:
        logger.error("Scheduled screener failed: %s", exc)
        db3 = SessionLocal()
        try:
            set_setting(db3, "screener_status", "error")
            set_setting(db3, "screener_error",  str(exc)[:500])
        finally:
            db3.close()
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("Minervini screener (scheduled)", exc)
        except Exception:
            pass
    finally:
        db2.close()


async def _pb_screener_watchdog():
    """
    Fires every minute. Runs the Pullback screener when either schedule slot
    matches (primary or secondary). Supports two independent day+time pairs.
    """
    db = SessionLocal()
    run_key = None
    try:
        if get_setting(db, "pb_screener_auto_run", "true") != "true":
            return

        now_et  = datetime.now(_ET)
        run_key = _check_schedule_slots(db, "pb_screener", now_et)
        if not run_key:
            return

        set_setting(db, "pb_screener_last_auto_run", run_key)
        set_setting(db, "screener_status", "running")
        set_setting(db, "screener_error",  "")
        db.commit()

    finally:
        db.close()

    db2 = SessionLocal()
    try:
        from .pullback_screener import run_pullback_screener
        from sqlalchemy import text as _text
        admin_row = db2.execute(
            _text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_id = admin_row[0] if admin_row else None

        logger.info("Scheduled pullback screener starting (%s ET)…", run_key)
        plan = run_pullback_screener(db2, user_id=admin_id)
        set_setting(db2, "screener_status", "done")
        set_setting(db2, "screener_count",  str(len(plan)))
        logger.info("Scheduled pullback screener done. %d stocks selected.", len(plan))
    except Exception as exc:
        logger.error("Scheduled pullback screener failed: %s", exc)
        db3 = SessionLocal()
        try:
            set_setting(db3, "screener_status", "error")
            set_setting(db3, "screener_error",  str(exc)[:500])
        finally:
            db3.close()
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("Pullback screener (scheduled)", exc)
        except Exception:
            pass
    finally:
        db2.close()


async def _rs_screener_watchdog():
    """
    Fires every minute. Runs the RS Momentum screener when either schedule slot
    matches (primary or secondary). Supports two independent day+time pairs.
    """
    db = SessionLocal()
    run_key = None
    try:
        if get_setting(db, "rs_screener_auto_run", "true") != "true":
            return

        now_et  = datetime.now(_ET)
        run_key = _check_schedule_slots(db, "rs_screener", now_et)
        if not run_key:
            return

        set_setting(db, "rs_screener_last_auto_run", run_key)
        set_setting(db, "screener_status", "running")
        set_setting(db, "screener_error",  "")
        db.commit()

    finally:
        db.close()

    db2 = SessionLocal()
    try:
        from .rs_screener import run_rs_screener
        from sqlalchemy import text as _text
        admin_row = db2.execute(
            _text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_id = admin_row[0] if admin_row else None

        logger.info("Scheduled RS Momentum screener starting (%s ET)…", run_key)
        plan = run_rs_screener(db2, user_id=admin_id)
        set_setting(db2, "screener_status", "done")
        set_setting(db2, "screener_count",  str(len(plan)))
        logger.info("Scheduled RS Momentum screener done. %d stocks selected.", len(plan))
    except Exception as exc:
        logger.error("Scheduled RS Momentum screener failed: %s", exc)
        db3 = SessionLocal()
        try:
            set_setting(db3, "screener_status", "error")
            set_setting(db3, "screener_error",  str(exc)[:500])
        finally:
            db3.close()
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("RS Momentum screener (scheduled)", exc)
        except Exception:
            pass
    finally:
        db2.close()


async def _combined_screener_watchdog():
    """
    Fires every minute. Runs all three screeners (Minervini + Pullback + RS)
    in a single TV API call when either schedule slot matches.
    Configured via combined_screener_schedule_days/times (slots 1 & 2).
    This is the recommended primary weekly plan generator.
    """
    db = SessionLocal()
    run_key = None
    try:
        if get_setting(db, "combined_screener_auto_run", "true") != "true":
            return

        now_et  = datetime.now(_ET)
        run_key = _check_schedule_slots(db, "combined_screener", now_et)
        if not run_key:
            return

        set_setting(db, "combined_screener_last_auto_run", run_key)
        set_setting(db, "screener_status", "running")
        set_setting(db, "screener_error",  "")
        db.commit()

    finally:
        db.close()

    db2 = SessionLocal()
    try:
        from .screener import run_both_screeners
        from sqlalchemy import text as _text
        admin_row = db2.execute(
            _text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_id = admin_row[0] if admin_row else None

        logger.info("Scheduled combined screener starting (%s ET)…", run_key)
        results = run_both_screeners(db2, user_id=admin_id)
        set_setting(db2, "screener_status", "done")
        set_setting(db2, "screener_count",  str(len(results)))
        logger.info("Scheduled combined screener done. %d stocks selected.", len(results))
    except Exception as exc:
        logger.error("Scheduled combined screener failed: %s", exc)
        db3 = SessionLocal()
        try:
            set_setting(db3, "screener_status", "error")
            set_setting(db3, "screener_error",  str(exc)[:500])
        finally:
            db3.close()
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("Combined screener (scheduled)", exc)
        except Exception:
            pass
    finally:
        db2.close()


async def _run_screener_for_mode(uid: int, mode: str) -> int:
    """
    Runs all three screeners (Minervini + Pullback + RS) for one mode and
    saves picks to weekly_plan.  Returns the number of picks saved.
    Uses an independent DB session.
    """
    from .screener import run_both_screeners
    from .database import set_user_setting as _sus, get_all_user_settings as _gaus

    db = SessionLocal()
    try:
        results = run_both_screeners(db, mode=mode, user_id=uid)
        _sus(db, f"screener_last_run_{mode}", datetime.now(_ET).isoformat(), uid)
        logger.info(
            "Market-close screener [%s]: %d stocks selected.", mode, len(results)
        )
        return len(results)
    except Exception as exc:
        logger.error("Market-close screener [%s] failed: %s", mode, exc)
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync(f"Market-close screener [{mode}]", exc)
        except Exception:
            pass
        return 0
    finally:
        db.close()


async def _market_close_screener():
    """
    Fires Mon–Fri at 4:05 PM ET.

    Runs all three screeners for BOTH paper AND live modes so picks are ready
    for whichever mode the monitor fires next.  Live screener failure is
    non-fatal — paper picks are always saved even if live credentials are missing.
    """
    db = SessionLocal()
    uid = None
    try:
        from sqlalchemy import text as _text
        admin_row = db.execute(
            _text("SELECT id FROM users WHERE role = 'admin' ORDER BY id LIMIT 1")
        ).fetchone()
        if not admin_row:
            return
        uid = admin_row[0]

        from .database import set_user_setting as _sus
        _sus(db, "screener_status", "running", uid)
        _sus(db, "screener_error",  "",         uid)
        db.commit()
        logger.info("Market-close screener starting (paper + live)…")
    finally:
        db.close()

    # Run paper and live screeners concurrently
    results = await asyncio.gather(
        _run_screener_for_mode(uid, "paper"),
        _run_screener_for_mode(uid, "live"),
        return_exceptions=True,
    )

    paper_count = results[0] if isinstance(results[0], int) else 0
    live_count  = results[1] if isinstance(results[1], int) else 0

    db2 = SessionLocal()
    try:
        from .database import set_user_setting as _sus
        total = paper_count + live_count
        _sus(db2, "screener_status", "done",      uid)
        _sus(db2, "screener_count",  str(total),   uid)
        logger.info(
            "Market-close screener done. paper=%d live=%d picks.",
            paper_count, live_count,
        )
    except Exception as exc:
        logger.error("Market-close screener status update failed: %s", exc)
    finally:
        db2.close()


def _check_circuit_breaker(vix_threshold: float, spy_drawdown_threshold: float) -> tuple[bool, str]:
    """
    Returns (triggered, reason) if VIX or SPY drawdown breach their thresholds.
    Uses the same yf_client as the strategy — no extra dependencies.
    """
    try:
        from .strategies.yf_client import fetch_history
        import pandas as pd

        # ── VIX check ────────────────────────────────────────────────────────
        vix_df = fetch_history("^VIX", period_days=5)
        if not vix_df.empty:
            vix_now = float(vix_df["Close"].iloc[-1])
            if vix_now >= vix_threshold:
                return True, f"VIX {vix_now:.1f} ≥ threshold {vix_threshold:.0f}"

        # ── SPY drawdown from 20-day high ────────────────────────────────────
        spy_df = fetch_history("SPY", period_days=30)
        if not spy_df.empty and len(spy_df) >= 5:
            high_20d   = float(spy_df["Close"].tail(20).max())
            spy_now    = float(spy_df["Close"].iloc[-1])
            drawdown   = (high_20d - spy_now) / high_20d * 100
            if drawdown >= spy_drawdown_threshold:
                return True, f"SPY {drawdown:.1f}% below 20-day high (threshold {spy_drawdown_threshold:.0f}%)"

    except Exception as exc:
        logger.warning("circuit breaker check failed: %s", exc)

    return False, ""


def _ira_rebalance_user(uid: int) -> None:
    from . import ira_manager
    from .database import set_user_setting
    db = SessionLocal()
    try:
        res = ira_manager.run_rebalance(db, uid, execute=True)
        set_user_setting(db, "ira_last_run", datetime.now(_ET).strftime("%Y-%m-%d"), uid)
        logger.info("IRA rebalance uid=%s executed=%s trades=%d",
                    uid, res.get("executed"), len(res.get("plan", [])))
    except Exception as exc:
        logger.error("IRA rebalance uid=%s failed: %s", uid, exc)
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("IRA rebalance", exc)
        except Exception:
            pass
    finally:
        db.close()


def _ira_contribution_reminders() -> None:
    """Monthly: for users who intend to max the IRA every year, report room left and pace."""
    from . import ira_contributions
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM user_settings WHERE key = 'ira_contribute_max' AND value = 'true'"
        )).fetchall()]
        for uid in uids:
            try:
                msg = ira_contributions.reminder_text(ira_contributions.summary(db, uid, today), today)
                if msg:
                    tg.send_sync(msg, level="INFO")
            except Exception as exc:
                logger.error("IRA contribution reminder uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _ira_contribution_reminder_job():
    await asyncio.get_running_loop().run_in_executor(None, _ira_contribution_reminders)


def _ira_deadline_nudges() -> None:
    """Daily: on the fixed year-end / April dates, nudge users who intend to max the IRA and still have room."""
    from . import ira_contributions
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    if (today.month, today.day) not in {(12, 15), (12, 18), (12, 22), (12, 29), (4, 1)}:
        return
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM user_settings WHERE key = 'ira_contribute_max' AND value = 'true'"
        )).fetchall()]
        for uid in uids:
            try:
                msg = ira_contributions.deadline_nudge(ira_contributions.summary(db, uid, today), today)
                if msg:
                    tg.send_sync(msg, level="INFO")
            except Exception as exc:
                logger.error("IRA deadline nudge uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _ira_deadline_nudge_job():
    await asyncio.get_running_loop().run_in_executor(None, _ira_deadline_nudges)


def _contribution_payday_reminders() -> None:
    """Daily: on a payday that carries a Roth IRA catch-up deposit, send the amounts (once; skips other days)."""
    from . import contribution_plan
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM user_settings WHERE key = :k"), {"k": contribution_plan.SETTING_KEY}).fetchall()]
        for uid in uids:
            try:
                msg = contribution_plan.payday_reminder(contribution_plan.get_plan(db, uid, today, include_today=True), today)
                if msg:
                    tg.send_sync(msg, level="INFO")
            except Exception as exc:
                logger.error("contribution payday reminder uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _contribution_payday_reminder_job():
    await asyncio.get_running_loop().run_in_executor(None, _contribution_payday_reminders)


def _date_reminders() -> None:
    """Daily: send each user's one-off reminders that are dated today."""
    from . import date_reminders
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM user_settings WHERE key = :k"), {"k": date_reminders.SETTING_KEY}).fetchall()]
        for uid in uids:
            try:
                for msg in date_reminders.due_today(date_reminders.load(db, uid), today):
                    tg.send_sync("Reminder: " + msg, level="INFO")
            except Exception as exc:
                logger.error("date reminders uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _date_reminder_job():
    await asyncio.get_running_loop().run_in_executor(None, _date_reminders)


def _savings_update_reminders() -> None:
    """Quarterly: ask users who track savings accounts by hand to refresh them."""
    from . import savings
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM savings_accounts WHERE is_active")).fetchall()]
        for uid in uids:
            try:
                msg = savings.update_reminder(savings.load_accounts(db, uid), today)
                if msg:
                    tg.send_sync(msg, level="INFO")
            except Exception as exc:
                logger.error("Savings update reminder uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _savings_update_reminder_job():
    await asyncio.get_running_loop().run_in_executor(None, _savings_update_reminders)


def _savings_month_end_reminders() -> None:
    """Weekdays: on the last business day of the month, tell users how much cash is waiting to be invested."""
    from . import savings
    from . import telegram_alerts as tg
    today = datetime.now(_ET).date()
    if not savings.is_last_business_day(today):
        return
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM savings_accounts WHERE is_active")).fetchall()]
        for uid in uids:
            try:
                msg = savings.month_end_reminder(savings.load_accounts(db, uid), today)
                if msg:
                    tg.send_sync(msg, level="INFO")
            except Exception as exc:
                logger.error("Savings month-end reminder uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _savings_month_end_job():
    await asyncio.get_running_loop().run_in_executor(None, _savings_month_end_reminders)


def _savings_dip_alerts() -> None:
    """Weekdays after the close: nudge when a tech fund you hold or target is 10%+ below its 52-week high and the
    trade helper would allow buying it. Message only; nothing is traded."""
    from datetime import date
    from . import ira_data, savings, savings_service, savings_trades
    from . import telegram_alerts as tg
    from .database import get_user_setting, set_user_setting
    today = datetime.now(_ET).date()
    db = SessionLocal()
    try:
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM savings_accounts WHERE is_active")).fetchall()]
        for uid in uids:
            try:
                summary = savings_service.get_state(db, uid, record=False)
                syms = {h["symbol"].upper() for a in summary["accounts"] for h in a["holdings"]
                        if h.get("symbol") and h["symbol"].upper() in savings.TECH_THEME}
                try:
                    tgt = savings_service.saved_target_model(db, uid)
                    syms |= {s for s in (savings_trades.parse_target_model(tgt) if tgt else {})
                             if s in savings.TECH_THEME}
                except ValueError:
                    pass
                if not syms:
                    continue
                dips = {s: st["pct_off_52w_high"] for s, st in ira_data.market_stats(sorted(syms)).items()
                        if st and not st.get("stale") and st.get("pct_off_52w_high") is not None}
                cash = sum(h["value"] for a in summary["accounts"] if not a.get("read_only")
                           for h in a["holdings"] if h.get("asset_class") == "cash")
                cash_hers = sum(h["value"] for a in summary["accounts"] if not a.get("read_only")
                                and a.get("owner") == "spouse" for h in a["holdings"]
                                if h.get("asset_class") == "cash")
                last = {}
                for s in dips:
                    raw = get_user_setting(db, f"savings_dip_alert_{s}", "", uid)
                    try:
                        last[s] = date.fromisoformat(raw) if raw else None
                    except ValueError:
                        last[s] = None
                msg, mentioned = savings.dip_alert_text(dips, summary["by_theme"]["tech_pct"], cash, today, last,
                                                        cash_hers=cash_hers)
                if msg:
                    tg.send_sync(msg, level="INFO")
                    for s in mentioned:
                        set_user_setting(db, f"savings_dip_alert_{s}", today.isoformat(), uid)
                    db.commit()
            except Exception as exc:
                logger.error("Savings dip alert uid=%s failed: %s", uid, exc)
    finally:
        db.close()


async def _savings_dip_alert_job():
    await asyncio.get_running_loop().run_in_executor(None, _savings_dip_alerts)


def _coverage_watch() -> None:
    """Alert once per broker entry the bot's trade log has no record of (see coverage_watch.py)."""
    from . import coverage_watch
    from . import telegram_alerts as tg
    db = SessionLocal()
    try:
        coverage_watch.run_watch(db, tg.send_sync)
    except Exception as exc:
        logger.error("coverage watch failed: %s", exc)
    finally:
        db.close()


def _retirement_digest() -> None:
    """Morning check-in covering every retirement account (see retirement_digest.py). Message only."""
    from . import retirement_digest
    from . import telegram_alerts as tg
    db = SessionLocal()
    try:
        retirement_digest.run_digest(db, tg.send_sync, datetime.now(_ET).date())
    except Exception as exc:
        logger.error("retirement digest failed: %s", exc)
    finally:
        db.close()


async def _retirement_digest_job():
    await asyncio.get_running_loop().run_in_executor(None, _retirement_digest)


async def _coverage_watch_job():
    await asyncio.get_running_loop().run_in_executor(None, _coverage_watch)


def _sync_broker_fills() -> None:
    """Copy new broker fills into broker_fills (idempotent). Read-only toward the broker."""
    from . import fills_sync
    db = SessionLocal()
    try:
        fills_sync.sync_all(db)
    except Exception as exc:
        logger.error("fills sync failed: %s", exc)
    finally:
        db.close()


async def _fills_sync_job():
    await asyncio.get_running_loop().run_in_executor(None, _sync_broker_fills)


async def _ira_watchdog():
    """
    Weekdays 10:30 AM ET. For each user with ira_enabled = "buy_only" or "true", runs the IRA
    rebalance once on their configured weekday (default Friday), at most once per day. "buy_only" may only
    invest new settled cash (sells are held back and reported); "true" is full auto (buys and sells).
    Blocking Alpaca/AI work is offloaded to the thread pool.
    """
    now_et = datetime.now(_ET)
    today  = now_et.strftime("%Y-%m-%d")
    db = SessionLocal()
    try:
        from .database import get_user_setting
        uids = [r[0] for r in db.execute(text(
            "SELECT DISTINCT user_id FROM user_settings WHERE key = 'ira_enabled' AND value IN ('true', 'buy_only')"
        )).fetchall()]
        due = []
        for uid in uids:
            try:
                day = int(get_user_setting(db, "ira_rebalance_day", "4", uid) or "4")
            except ValueError:
                day = 4
            if now_et.weekday() != day:
                continue
            if get_user_setting(db, "ira_last_run", "", uid) == today:
                continue
            due.append(uid)
    finally:
        db.close()
    if not due:
        return
    loop = asyncio.get_running_loop()
    await asyncio.gather(*(loop.run_in_executor(None, _ira_rebalance_user, uid) for uid in due))


async def _dm_watchdog():
    """
    Runs daily at 4:30 PM ET on weekdays.
    For each user with DM is_active=true, fires an evaluation when either:

    A) Scheduled frequency elapsed:
       - monthly  : on/after eval_day each month  (default)
       - biweekly : every 14 days
       - weekly   : every 7 days

    B) Circuit breaker triggered (any day, regardless of frequency):
       - VIX closes at or above vix_threshold  (default 30)
       - SPY drops dm_spy_drawdown% below its 20-day high  (default 10%)
       Circuit breaker fires at most once per calendar day to avoid spam.
    """
    now_et   = datetime.now(_ET)
    today    = now_et.strftime("%Y-%m-%d")

    # Holiday + half-day guard. The DM rotation submits MOC orders, which
    # Alpaca rejects after the per-day MOC cutoff (~10 min before the close).
    # On a half-day the market closes at 13:00 ET, so this 15:30 ET fire is
    # already past the cutoff and submitting would silently fail. Use
    # Alpaca's clock as the source of truth — handles holidays, half-days,
    # and DST in one shot.
    try:
        from . import alpaca_client as alp
        clock = alp.get_clock("paper")
        if not clock.is_open:
            logger.info("DM watchdog: market closed (holiday?) — skipping.")
            return
        next_close = clock.next_close
        if next_close is not None:
            # next_close is a datetime; compute remaining minutes
            try:
                remaining_min = (next_close - datetime.now(next_close.tzinfo)).total_seconds() / 60
            except Exception:
                remaining_min = None
            if remaining_min is not None and remaining_min < 20:
                logger.info(
                    "DM watchdog: only %.1f min until close (likely half-day) "
                    "— past MOC cutoff, skipping.", remaining_min,
                )
                return
    except Exception as exc:
        logger.warning(
            "DM watchdog: market-clock check failed (%s) — skipping to be safe.", exc,
        )
        return

    db = SessionLocal()
    try:
        from sqlalchemy import text as _text
        from .database import get_user_setting, set_user_setting

        # Per-mode rows: each (user, mode) is evaluated independently using
        # that mode's own settings JSONB. Settings used to live in
        # user_settings (one shared copy across modes) — now they're scoped
        # to each row's `settings` field.
        rows = db.execute(_text("""
            SELECT sc.user_id, sc.trading_mode, sc.auto_execute, sc.settings
            FROM strategy_config sc
            WHERE sc.strategy_name = 'dual_momentum'
              AND sc.is_active = true
        """)).fetchall()

        if not rows:
            return

        for user_id, row_mode, auto_execute, settings_json in rows:
            cfg = settings_json if isinstance(settings_json, dict) else (json.loads(settings_json or "{}"))
            try:
                eval_day      = max(1,   min(28,  int(cfg.get("eval_day", 1) or 1)))
                frequency     = cfg.get("eval_frequency", "monthly")
                vix_threshold = max(15,  min(80,  float(cfg.get("vix_threshold", 30) or 30)))
                spy_drawdown  = max(3,   min(30,  float(cfg.get("spy_drawdown_threshold", 10) or 10)))
            except (ValueError, TypeError):
                eval_day, frequency, vix_threshold, spy_drawdown = 1, "monthly", 30.0, 10.0

            # Last-eval markers are per-(user, mode) so paper and live track
            # independently (paper can re-eval without affecting live).
            last_eval_date = get_user_setting(db, f"dm_last_eval_date_{row_mode}", "", user_id)

            # ── A: Scheduled frequency ────────────────────────────────────────
            scheduled = False
            if frequency == "weekly":
                if last_eval_date:
                    try:
                        from datetime import date
                        days_ago = (now_et.date() - date.fromisoformat(last_eval_date)).days
                        scheduled = days_ago >= 7
                    except ValueError:
                        scheduled = True
                else:
                    scheduled = True
            elif frequency == "biweekly":
                if last_eval_date:
                    try:
                        from datetime import date
                        days_ago = (now_et.date() - date.fromisoformat(last_eval_date)).days
                        scheduled = days_ago >= 14
                    except ValueError:
                        scheduled = True
                else:
                    scheduled = True
            else:  # monthly
                last_month = get_user_setting(db, f"dm_last_eval_month_{row_mode}", "", user_id)
                this_month = now_et.strftime("%Y-%m")
                scheduled  = (last_month != this_month) and (now_et.day >= eval_day)

            # ── B: Circuit breaker ────────────────────────────────────────────
            cb_triggered, cb_reason = False, ""
            if not scheduled and last_eval_date != today:
                cb_triggered, cb_reason = _check_circuit_breaker(vix_threshold, spy_drawdown)

            if not scheduled and not cb_triggered:
                continue

            reason = cb_reason if cb_triggered else f"{frequency} schedule"

            # Use the row's own trading_mode — paper rows eval against paper
            # account, live rows against live, regardless of UI's current view.
            mode = row_mode

            # Bug #6: check dedicated keys BEFORE running evaluation
            from .routes.strategies import _dm_has_dedicated_keys
            if not _dm_has_dedicated_keys(db, user_id, mode):
                logger.warning(
                    "DM watchdog: skipping eval for user %d — no dedicated Alpaca keys for mode=%s",
                    user_id, mode,
                )
                continue

            if cb_triggered:
                logger.warning("DM circuit breaker triggered for user %d: %s", user_id, cb_reason)
                # Bug #3: notify via Telegram on circuit breaker
                try:
                    from . import telegram_alerts as tg
                    await tg.send(
                        f"*DM Circuit Breaker*\n{cb_reason}\n"
                        f"Triggering out-of-schedule evaluation for user {user_id}.",
                        level="URGENT",
                    )
                except Exception as tg_exc:
                    logger.warning("DM circuit breaker Telegram notify failed: %s", tg_exc)
            else:
                logger.info("DM eval triggered for user %d: %s", user_id, reason)

            # Mark run dates before executing to prevent duplicates
            set_user_setting(db, "dm_last_eval_date",  today,                    user_id)
            set_user_setting(db, "dm_last_eval_month", now_et.strftime("%Y-%m"), user_id)
            db.commit()

            try:
                from .strategies.dual_momentum import evaluate as dm_evaluate
                from .strategies.market_env    import assess    as env_assess
                from .strategies.ai_strategist import decide    as ai_decide
                from .routes.strategies        import _save_signal, _execute_signal_bg, STRATEGY_DM

                signal      = dm_evaluate()
                market_env  = env_assess()

                # Fetch portfolio for AI context (best-effort — empty dict if unavailable)
                portfolio: dict = {}
                try:
                    from .routes.strategies import _resolve_strategy_alpaca_client
                    is_admin_row = db.execute(
                        text("SELECT role FROM users WHERE id = :id"), {"id": user_id}
                    ).scalar()
                    client = _resolve_strategy_alpaca_client(
                        db, user_id, STRATEGY_DM, mode, is_admin_row == "admin"
                    )
                    from .utils import sf as _sf
                    for p in client.get_all_positions():
                        portfolio[p.symbol] = {
                            "qty":           _sf(p.qty, 0.0),
                            "unrealized_pl": _sf(p.unrealized_pl, 0.0),
                        }
                except Exception as pf_exc:
                    logger.warning("DM watchdog: portfolio fetch failed: %s", pf_exc)

                ai_decision = ai_decide(
                    db=db,
                    market_env=market_env,
                    strategy_signals=[{
                        "strategy_name":      STRATEGY_DM,
                        "recommended_symbol": signal["recommended_symbol"],
                        "action":             "BUY",
                        "reasoning":          signal["reasoning"],
                    }],
                    portfolio=portfolio,
                    user_id=user_id,
                )

                signal["trigger"] = reason
                _save_signal(db, user_id, STRATEGY_DM, signal, ai_decision, mode)

                # Cache the recommended symbol so the pre-trade gate can veto
                # new equity entries without a live network call (fail-open if
                # DM has never run or DB write fails).
                try:
                    from .database import set_setting as _set_global
                    _set_global(db, "dm_recommended_symbol", signal.get("recommended_symbol", ""))
                    db.commit()
                except Exception as _dm_cache_exc:
                    db.rollback()
                    logger.debug("DM eval: failed to cache dm_recommended_symbol: %s", _dm_cache_exc)

                logger.info("DM eval complete: user %d → %s [%s] (trigger: %s)",
                            user_id, ai_decision.get("decision"),
                            signal.get("recommended_symbol"), reason)

                if auto_execute and ai_decision.get("decision") == "EXECUTE":
                    _execute_signal_bg(user_id, STRATEGY_DM, signal["recommended_symbol"], mode)

            except Exception as exc:
                logger.error("DM eval failed for user %d: %s", user_id, exc)

    finally:
        db.close()


async def _pead_screener_watchdog():
    """
    Fires every minute. Runs the PEAD screener when the configured schedule
    slot matches. Schedule is controlled via pead_screener_schedule_days/times
    settings (default Mon–Fri at 17:00 ET, shortly after market close).
    """
    db = SessionLocal()
    run_key = None
    admin_uid = None
    try:
        # Resolve admin user first so we can read user-scoped settings
        admin_row = db.execute(
            text("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1")
        ).fetchone()
        admin_uid = admin_row[0] if admin_row else None

        # Check both the master enable toggle (pead_screener_enabled) and the
        # auto-run schedule toggle (pead_screener_auto_run) — both must be true.
        # Use user-scoped settings so the toggle in SettingsPanel is respected.
        # Logic matches _load_pead_settings: disabled only when explicitly set to
        # "false" or "0"; default "true" (unset) means enabled.
        from .database import get_user_setting as _gus
        if _gus(db, "pead_screener_enabled",  "true", admin_uid) in ("false", "0"):
            return
        if _gus(db, "pead_screener_auto_run", "true", admin_uid) in ("false", "0"):
            return

        now_et  = datetime.now(_ET)
        run_key = _check_schedule_slots(db, "pead_screener", now_et)
        if not run_key:
            return

        set_setting(db, "pead_screener_last_auto_run", run_key)
        set_setting(db, "screener_status", "running")
        set_setting(db, "screener_phase",  "PEAD: scanning for gaps…")
        set_setting(db, "screener_error",  "")
        db.commit()

    finally:
        db.close()

    if not run_key:
        return

    if admin_uid is None:
        logger.warning("PEAD screener: no admin user found — skipping.")
        return

    db2 = SessionLocal()
    try:
        from .pead_screener import scan_pead_opportunities
        from .database import get_user_setting

        total_picks = 0
        had_error   = False
        for mode in ("paper", "live"):
            try:
                if mode == "live":
                    live_key = get_user_setting(db2, "alpaca_live_key", "", admin_uid)
                    if not live_key:
                        continue

                logger.info("Scheduled PEAD screener starting [%s] (%s ET)…", mode, run_key)
                picks = scan_pead_opportunities(db2, mode, user_id=admin_uid)
                logger.info("Scheduled PEAD screener [%s]: %d picks saved.", mode, len(picks))
                total_picks += len(picks)

                if picks:
                    try:
                        from . import telegram_alerts as tg
                        tg.send_sync(
                            f"*PEAD Screener* [{mode.upper()}] — {len(picks)} setup(s) found\n\n"
                            + "\n".join(
                                f"• *{p['symbol']}*  gap +{p['gap_pct']*100:.1f}%  "
                                f"vol {p['volume_ratio']:.1f}×  "
                                f"R:R {p['rr']:.1f}×  stop ${p['stop_price']:.2f}"
                                for p in picks
                            ),
                            level="INFO",
                        )
                    except Exception:
                        pass

            except Exception as exc:
                had_error = True
                logger.error("Scheduled PEAD screener [%s] failed: %s", mode, exc)

        final_status = "error" if had_error and total_picks == 0 else "done"
        set_setting(db2, "screener_status", final_status)
        set_setting(db2, "screener_phase",  f"PEAD done — {total_picks} setup(s) found.")
        db2.commit()

    except Exception as exc:
        logger.error("Scheduled PEAD screener failed: %s", exc)
        try:
            set_setting(db2, "screener_status", "error")
            set_setting(db2, "screener_error",  str(exc)[:500])
            db2.commit()
        except Exception:
            pass
        try:
            from . import telegram_alerts as tg
            tg.alert_system_error_sync("PEAD screener (scheduled)", exc)
        except Exception:
            pass
    finally:
        db2.close()


def start_scheduler():
    # Watchdog fires every minute — interval is controlled by monitor_interval_minutes setting
    scheduler.add_job(
        _monitor_watchdog,
        CronTrigger(minute="*"),
        id="sepa_monitor",
        replace_existing=True,
    )

    # Mon–Fri 9:28 AM ET — refresh all OCO exit orders before the market opens.
    # Ensures OCO targets reflect the current plan (T2, not T1) so the
    # software-managed T1 partial exit works correctly from the first tick.
    scheduler.add_job(
        _premarket_exit_refresh,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=28, timezone="America/New_York"),
        id="premarket_exit_refresh",
        replace_existing=True,
    )

    # Monday 9:35 AM ET — fill position slots from the weekly plan
    scheduler.add_job(
        _monday_open_job,
        CronTrigger(day_of_week="mon", hour=9, minute=35, timezone="America/New_York"),
        id="monday_open",
        replace_existing=True,
    )

    # Watchdog checks every minute whether it's time to run the Minervini screener
    # (uses screener_schedule_days/times settings)
    scheduler.add_job(
        _screener_watchdog,
        CronTrigger(minute="*"),
        id="screener_watchdog",
        replace_existing=True,
    )

    # Watchdog checks every minute whether it's time to run the Pullback screener
    # (uses pb_screener_schedule_days/times settings)
    scheduler.add_job(
        _pb_screener_watchdog,
        CronTrigger(minute="*"),
        id="pb_screener_watchdog",
        replace_existing=True,
    )

    # Watchdog checks every minute whether it's time to run the RS Momentum screener
    # (uses rs_screener_schedule_days/times settings)
    scheduler.add_job(
        _rs_screener_watchdog,
        CronTrigger(minute="*"),
        id="rs_screener_watchdog",
        replace_existing=True,
    )

    # Watchdog for the combined screener (all 3 strategies, single TV call)
    # (uses combined_screener_schedule_days/times settings)
    scheduler.add_job(
        _combined_screener_watchdog,
        CronTrigger(minute="*"),
        id="combined_screener_watchdog",
        replace_existing=True,
    )

    # Market close: run both screeners (Minervini + Pullback) at 4:05 PM ET Mon–Fri
    scheduler.add_job(
        _market_close_screener,
        CronTrigger(
            day_of_week="mon-fri",
            hour=16,
            minute=5,
            timezone="America/New_York",
        ),
        id="market_close_screener",
        replace_existing=True,
    )

    # DM watchdog — fires daily at 3:30 PM ET on weekdays.
    # 3:30 PM ET gives ~20 min for AI analysis + execution before Alpaca's
    # 3:50 PM ET MOC cutoff, so rotation orders fill at the official close
    # instead of leaking into the next-day open with overnight gap risk.
    scheduler.add_job(
        _dm_watchdog,
        CronTrigger(day_of_week="mon-fri", hour=15, minute=30, timezone="America/New_York"),
        id="dm_watchdog",
        replace_existing=True,
    )

    # IRA Portfolio Manager — weekdays 10:30 AM ET (after the open settles);
    # the job itself only acts on each user's configured rebalance weekday.
    scheduler.add_job(
        _ira_watchdog,
        CronTrigger(day_of_week="mon-fri", hour=10, minute=30, timezone="America/New_York"),
        id="ira_watchdog",
        replace_existing=True,
    )

    # IRA contribution check-in: 1st of every month, 9:00 AM ET (only for users with ira_contribute_max on).
    scheduler.add_job(
        _ira_contribution_reminder_job,
        CronTrigger(day=1, hour=9, minute=0, timezone="America/New_York"),
        id="ira_contribution_reminder",
        replace_existing=True,
    )

    # IRA deadline nudges: daily 9:10 AM ET; the job itself only acts on Dec 15/18/22/29 and Apr 1.
    scheduler.add_job(
        _ira_deadline_nudge_job,
        CronTrigger(hour=9, minute=10, timezone="America/New_York"),
        id="ira_deadline_nudge",
        replace_existing=True,
    )

    # Payday reminder for the Roth IRA catch-up deposits: daily 9:20 AM ET, acts only on paydays with an amount due.
    scheduler.add_job(
        _contribution_payday_reminder_job,
        CronTrigger(hour=9, minute=20, timezone="America/New_York"),
        id="contribution_payday_reminder",
        replace_existing=True,
    )

    # One-off dated reminders (user setting `date_reminders`): daily 9:25 AM ET.
    scheduler.add_job(
        _date_reminder_job,
        CronTrigger(hour=9, minute=25, timezone="America/New_York"),
        id="date_reminders",
        replace_existing=True,
    )

    # Savings tracker check-in: Jan/Apr/Jul/Oct 1st, 9:15 AM ET.
    scheduler.add_job(
        _savings_update_reminder_job,
        CronTrigger(month="1,4,7,10", day=1, hour=9, minute=15, timezone="America/New_York"),
        id="savings_update_reminder",
        replace_existing=True,
    )

    # Month-end buy day reminder: weekdays 9:20 AM ET (the job itself only acts on the last business day).
    scheduler.add_job(
        _savings_month_end_job,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=20, timezone="America/New_York"),
        id="savings_month_end_reminder",
        replace_existing=True,
    )

    # Retirement check-in: weekdays 9:45 AM ET (after the open, so a Preview is possible the same minute). The user's
    # setting 'retirement_digest' (off / daily / weekly) decides whether it actually sends. Message only.
    scheduler.add_job(
        _retirement_digest_job,
        CronTrigger(day_of_week="mon-fri", hour=9, minute=45, timezone="America/New_York"),
        id="retirement_digest",
        replace_existing=True,
    )

    # Log-gap watch: weekdays 5:15 PM ET (after the fills sync). One message per broker entry the bot's own trade
    # log has no record of, so a silent bookkeeping failure cannot go unnoticed again. Message only.
    scheduler.add_job(
        _coverage_watch_job,
        CronTrigger(day_of_week="mon-fri", hour=17, minute=15, timezone="America/New_York"),
        id="coverage_watch",
        replace_existing=True,
    )

    # Dip watch: weekdays 4:30 PM ET, after the close. Message only.
    scheduler.add_job(
        _savings_dip_alert_job,
        CronTrigger(day_of_week="mon-fri", hour=16, minute=30, timezone="America/New_York"),
        id="savings_dip_alert",
        replace_existing=True,
    )

    # Broker fills ledger: every 15 minutes, and once shortly after startup, copy new fills from Alpaca into
    # broker_fills so the trade history never depends on the bot's own bookkeeping (see fills_sync.py).
    scheduler.add_job(
        _fills_sync_job,
        CronTrigger(minute="*/15"),
        id="fills_sync",
        replace_existing=True,
    )
    scheduler.add_job(
        _fills_sync_job,
        "date",
        run_date=datetime.now(pytz.utc) + timedelta(seconds=45),
        id="fills_sync_startup",
        replace_existing=True,
    )

    # PEAD screener watchdog — fires every minute, schedule controlled by
    # pead_screener_schedule_days / pead_screener_schedule_times settings.
    # Default: Mon–Fri at 17:00 ET (shortly after market close).
    scheduler.add_job(
        _pead_screener_watchdog,
        CronTrigger(minute="*"),
        id="pead_screener_watchdog",
        replace_existing=True,
    )

    scheduler.start()


def stop_scheduler():
    scheduler.shutdown(wait=False)