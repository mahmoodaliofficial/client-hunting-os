import atexit
import logging

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.services.settings_service import get_int_setting, get_setting
from app.services.utils import safe_zoneinfo

logger = logging.getLogger(__name__)

_scheduler: BackgroundScheduler | None = None
_flask_app = None


def job_campaign_send_tick() -> None:
    if _flask_app is None:
        return
    from app.services.campaign_engine import process_campaign_sending_tick

    with _flask_app.app_context():
        try:
            process_campaign_sending_tick()
        except Exception as exc:
            logger.exception("Scheduled campaign send tick failed: %s", exc)


def job_imap_reply_monitor() -> None:
    if _flask_app is None:
        return
    from app.services.imap_monitor import poll_all_imap_accounts

    with _flask_app.app_context():
        try:
            poll_all_imap_accounts()
        except Exception as exc:
            logger.exception("Scheduled IMAP reply monitor failed: %s", exc)


def job_radar_poll() -> None:
    if _flask_app is None:
        return
    from app.services.job_radar import run_job_radar_scan

    with _flask_app.app_context():
        try:
            run_job_radar_scan()
        except Exception as exc:
            logger.exception("Scheduled Job Radar scan failed: %s", exc)


def job_autopilot_pipeline() -> None:
    if _flask_app is None:
        return
    from app.services.autopilot import run_autopilot_cycle

    try:
        run_autopilot_cycle(_flask_app)
    except Exception as exc:
        logger.exception("Scheduled Autopilot pipeline failed: %s", exc)


def job_telegram_bot_poll() -> None:
    if _flask_app is None:
        return
    from app.services.telegram_bot import poll_telegram_updates

    with _flask_app.app_context():
        try:
            poll_telegram_updates()
        except Exception as exc:
            logger.exception("Scheduled Telegram Bot poll failed: %s", exc)


def job_ab_optimizer() -> None:
    if _flask_app is None:
        return
    from app.services.ab_optimizer import run_ab_optimization

    with _flask_app.app_context():
        try:
            run_ab_optimization()
        except Exception as exc:
            logger.exception("Scheduled A/B optimizer failed: %s", exc)


def job_daily_telegram_report() -> None:
    if _flask_app is None:
        return
    from app.services.telegram_service import send_daily_summary

    with _flask_app.app_context():
        try:
            send_daily_summary()
        except Exception as exc:
            logger.exception("Scheduled daily Telegram report failed: %s", exc)


def job_pk_whatsapp_sync() -> None:
    if _flask_app is None:
        return
    from app.services.whatsapp_cloud import run_pk_starter_pipeline

    try:
        run_pk_starter_pipeline(_flask_app)
    except Exception as exc:
        logger.exception("Scheduled PK starter WhatsApp sync failed: %s", exc)


def register_scheduled_jobs(app) -> None:
    if _scheduler is None:
        return
    with app.app_context():
        imap_minutes = max(1, get_int_setting("imap_poll_minutes", 5))
        radar_minutes = max(5, get_int_setting("job_radar_poll_minutes", 30))
        daily_hour = max(0, min(23, get_int_setting("daily_report_hour", 18)))
        tz = safe_zoneinfo(get_setting("default_timezone", "America/New_York"))

    _scheduler.add_job(
        func=job_campaign_send_tick,
        trigger=IntervalTrigger(seconds=60),
        id="campaign_send_tick",
        name="Cold Email Sending Tick",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=120,
    )
    _scheduler.add_job(
        func=job_imap_reply_monitor,
        trigger=IntervalTrigger(minutes=imap_minutes),
        id="imap_reply_monitor",
        name="IMAP Reply & Bounce Monitor",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    _scheduler.add_job(
        func=job_radar_poll,
        trigger=IntervalTrigger(minutes=radar_minutes),
        id="job_radar_poll",
        name="LinkedIn & Freelance Job Radar",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    _scheduler.add_job(
        func=job_autopilot_pipeline,
        trigger=IntervalTrigger(minutes=15),
        id="autopilot_pipeline",
        name="Autonomous Cold Email Autopilot",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    _scheduler.add_job(
        func=job_pk_whatsapp_sync,
        trigger=IntervalTrigger(minutes=30),
        id="pk_whatsapp_sync",
        name="PK Starter Maps & WhatsApp Queue Sync",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    _scheduler.add_job(
        func=job_daily_telegram_report,
        trigger=CronTrigger(hour=daily_hour, minute=0, timezone=tz),
        id="daily_telegram_report",
        name="Daily Telegram KPI Report",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=1800,
    )
    _scheduler.add_job(
        func=job_telegram_bot_poll,
        trigger=IntervalTrigger(seconds=20),
        id="telegram_bot_poll",
        name="Telegram 2-Way Control Poller",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=60,
    )
    _scheduler.add_job(
        func=job_ab_optimizer,
        trigger=IntervalTrigger(hours=24),
        id="ab_optimizer_weekly",
        name="Self-Optimizing A/B Engine",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=3600,
    )


def init_scheduler(app) -> BackgroundScheduler | None:
    global _scheduler, _flask_app
    _flask_app = app

    if _scheduler is not None and _scheduler.running:
        register_scheduled_jobs(app)
        return _scheduler

    executors = {"default": ThreadPoolExecutor(max_workers=4)}

    _scheduler = BackgroundScheduler(
        executors=executors,
        timezone=safe_zoneinfo(app.config.get("DEFAULT_TIMEZONE", "UTC")),
    )
    _scheduler.start()
    register_scheduled_jobs(app)
    atexit.register(shutdown_scheduler)
    logger.info("APScheduler started with MemoryJobStore (zero SQLite lock contention).")
    return _scheduler


def is_scheduler_running() -> bool:
    return bool(_scheduler is not None and _scheduler.running)


def reschedule_jobs(app) -> None:
    if _scheduler is not None and _scheduler.running:
        register_scheduled_jobs(app)


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            if _scheduler.running:
                _scheduler.shutdown(wait=False)
        except Exception:
            pass
        _scheduler = None


def get_scheduler_status() -> list[dict]:
    if _scheduler is None or not _scheduler.running:
        return []
    jobs = []
    for j in _scheduler.get_jobs():
        jobs.append(
            {
                "id": j.id,
                "name": j.name,
                "next_run": j.next_run_time.strftime("%Y-%m-%d %H:%M:%S %Z")
                if j.next_run_time
                else "Paused",
            }
        )
    return jobs
