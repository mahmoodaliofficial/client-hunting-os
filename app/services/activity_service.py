from app.models import ActivityLog, db


def log_activity(category: str, message: str, level: str = "info") -> None:
    """Persist an operational event to the live dashboard activity log."""
    try:
        entry = ActivityLog(
            category=(category or "system")[:40],
            level=(level or "info")[:20],
            message=(message or "")[:500],
        )
        db.session.add(entry)
        db.session.commit()
    except Exception:
        db.session.rollback()
