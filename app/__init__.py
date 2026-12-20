import os
import sqlite3
from pathlib import Path

from flask import Flask
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from config import Config
from app.auth import is_authenticated
from app.models import EmailLog, JobRadarLead, ReplyLog, db
from app.services.settings_service import ensure_default_settings


@event.listens_for(Engine, "connect")
def _configure_sqlite_pragma(dbapi_connection, connection_record):
    if isinstance(dbapi_connection, sqlite3.Connection):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=30000;")
        cursor.execute("PRAGMA foreign_keys=ON;")
        cursor.close()


def _ensure_schema_migrations() -> None:
    """Idempotently add newly introduced columns to existing SQLite tables."""
    migrations: dict[str, list[tuple[str, str]]] = {
        "leads": [
            ("lead_timezone", "VARCHAR(64)"),
            ("tech_audit", "TEXT"),
            ("wa_status", "VARCHAR(30)"),
            ("wa_sent_at", "DATETIME"),
            ("wa_notified_at", "DATETIME"),
        ],
        "campaigns": [
            ("use_lead_timezone", "BOOLEAN NOT NULL DEFAULT 0"),
            ("winning_ab_variant", "VARCHAR(1)"),
            ("ab_winning_angle", "VARCHAR(300)"),
        ],
        "reply_logs": [
            ("ai_intent", "VARCHAR(40)"),
            ("ai_reply_draft", "TEXT"),
            ("ai_reply_sent", "BOOLEAN NOT NULL DEFAULT 0"),
            ("ooo_return_date", "VARCHAR(32)"),
        ],
        "job_radar_leads": [
            ("contact_email", "VARCHAR(255)"),
            ("auto_applied", "BOOLEAN NOT NULL DEFAULT 0"),
            ("auto_applied_at", "DATETIME"),
        ],
    }

    changed = False
    for table_name, columns in migrations.items():
        rows = db.session.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
        existing_cols = {row[1] for row in rows}
        for col_name, col_type in columns:
            if col_name not in existing_cols:
                db.session.execute(
                    text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_type}")
                )
                changed = True
    if changed:
        db.session.commit()


def create_app(config_override: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if config_override:
        app.config.update(config_override)

    Path(app.config["INSTANCE_DIR"]).mkdir(parents=True, exist_ok=True)
    Path(app.config["UPLOAD_FOLDER"]).mkdir(parents=True, exist_ok=True)

    db.init_app(app)

    from app.routes.campaigns import campaigns_bp
    from app.routes.dashboard import dashboard_bp
    from app.routes.job_radar import job_radar_bp
    from app.routes.leads import leads_bp
    from app.routes.replies import replies_bp
    from app.routes.scraper import scraper_bp
    from app.routes.settings import settings_bp
    from app.routes.webhooks import webhooks_bp

    app.register_blueprint(dashboard_bp)
    app.register_blueprint(scraper_bp)
    app.register_blueprint(leads_bp)
    app.register_blueprint(campaigns_bp)
    app.register_blueprint(job_radar_bp)
    app.register_blueprint(replies_bp)
    app.register_blueprint(settings_bp)
    app.register_blueprint(webhooks_bp)

    with app.app_context():
        db.create_all()
        _ensure_schema_migrations()
        ensure_default_settings(app.config.get("INITIAL_ENV_SETTINGS"))

    @app.context_processor
    def inject_nav_badges():
        if not is_authenticated():
            return {
                "nav_new_replies": 0,
                "nav_new_radar": 0,
                "nav_pending_drafts": 0,
            }
        try:
            return {
                "nav_new_replies": ReplyLog.query.filter_by(crm_status="New").count(),
                "nav_new_radar": JobRadarLead.query.filter_by(status="New").count(),
                "nav_pending_drafts": EmailLog.query.filter_by(
                    draft_status="pending_review", status="draft"
                ).count(),
            }
        except Exception:
            return {
                "nav_new_replies": 0,
                "nav_new_radar": 0,
                "nav_pending_drafts": 0,
            }

    should_start_scheduler = (
        app.config.get("ENABLE_SCHEDULER", False)
        and not app.config.get("TESTING", False)
        and (not app.debug or os.environ.get("WERKZEUG_RUN_MAIN") == "true")
    )
    if should_start_scheduler:
        from app.scheduler import init_scheduler

        init_scheduler(app)

    return app
