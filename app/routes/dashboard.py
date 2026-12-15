from datetime import timedelta

from flask import (
    Blueprint,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.auth import is_authenticated, login_required, verify_credentials
from app.models import (
    ActivityLog,
    Campaign,
    EmailLog,
    JobRadarLead,
    Lead,
    ReplyLog,
    SenderAccount,
    db,
    utc_now,
    utc_today,
)
from app.scheduler import get_scheduler_status, is_scheduler_running
from app.services.activity_service import log_activity
from app.services.campaign_engine import process_campaign_sending_tick
from app.services.imap_monitor import poll_all_imap_accounts
from app.services.job_radar import run_job_radar_scan
from app.services.settings_service import (
    get_bool_setting,
    get_setting,
    is_serper_quota_available,
    set_setting,
)

dashboard_bp = Blueprint("dashboard", __name__)


def _safe_next_url(candidate: str | None) -> str:
    if candidate and candidate.startswith("/") and not candidate.startswith("//"):
        return candidate
    return url_for("dashboard.overview")


@dashboard_bp.route("/health")
def health():
    return jsonify({"status": "ok", "scheduler_running": is_scheduler_running()}), 200


@dashboard_bp.route("/login", methods=["GET", "POST"])
def login():
    if is_authenticated():
        return redirect(url_for("dashboard.overview"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        next_url = _safe_next_url(request.form.get("next") or request.args.get("next"))
        if verify_credentials(username, password):
            session["authenticated"] = True
            session["username"] = username
            session.permanent = True
            flash("Signed in successfully.", "success")
            return redirect(next_url)
        flash("Invalid username or password.", "error")

    return render_template("login.html", next_url=request.args.get("next", ""))


@dashboard_bp.route("/logout")
def logout():
    session.clear()
    flash("Signed out.", "info")
    return redirect(url_for("dashboard.login"))


@dashboard_bp.route("/")
@login_required
def overview():
    today_start = utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
    today_date = utc_today()

    total_leads = Lead.query.count()
    verified_leads = Lead.query.filter_by(verification_status="valid").count()

    active_senders = SenderAccount.query.filter_by(is_active=True).all()
    sent_today = sum(
        (s.sent_today or 0) if s.last_reset_date == today_date else 0
        for s in active_senders
    )
    daily_limit_total = sum(s.daily_limit or 0 for s in active_senders)

    total_sent = EmailLog.query.filter_by(status="sent").count()
    total_replies = ReplyLog.query.count()
    reply_rate = (total_replies / total_sent * 100.0) if total_sent > 0 else 0.0

    radar_today = JobRadarLead.query.filter(
        JobRadarLead.discovered_at >= today_start,
        JobRadarLead.status != "Filtered",
    ).count()

    active_campaigns = Campaign.query.filter_by(status="active").count()
    pending_drafts = EmailLog.query.filter_by(
        draft_status="pending_review", status="draft"
    ).count()
    bounced_count = EmailLog.query.filter_by(status="bounced").count()

    recent_activity = (
        ActivityLog.query.order_by(ActivityLog.created_at.desc()).limit(20).all()
    )
    recent_radar = (
        JobRadarLead.query.filter(JobRadarLead.status != "Filtered")
        .order_by(JobRadarLead.discovered_at.desc())
        .limit(5)
        .all()
    )
    scheduler_jobs = get_scheduler_status()
    autopilot_enabled = get_bool_setting("autopilot_enabled", False)
    queued_count = EmailLog.query.filter_by(status="queued").count()

    deliverability_alerts: list[dict] = []
    if active_senders and not any(s.imap_host for s in active_senders):
        deliverability_alerts.append(
            {
                "level": "warning",
                "title": "Reply Detection Disconnected (IMAP Not Set)",
                "message": "Your Gmail/mailbox App Password is not saved yet, so client replies sitting in your inbox cannot trigger AI Reply Brain or phone notifications.",
            }
        )
    if any(
        (s.provider or "").lower() == "brevo" and (s.email or "").lower().endswith("@gmail.com")
        for s in active_senders
    ):
        deliverability_alerts.append(
            {
                "level": "warning",
                "title": "Improve Primary Inbox Placement",
                "message": "Cold emails sent from a free @gmail.com via Brevo risk Spam/Promotions filtering. Use Gmail SMTP (with App Password) or a custom domain for higher reply rates.",
            }
        )
    if (get_setting("serper_api_key") or "").strip() and not is_serper_quota_available():
        deliverability_alerts.append(
            {
                "level": "info",
                "title": "Free Scraper Backup Active",
                "message": "Serper search credits ran out — Autopilot is automatically using free Playwright Google Maps + HackerNews/Remote Job Radar.",
            }
        )

    return render_template(
        "overview.html",
        kpis={
            "total_leads": total_leads,
            "verified_leads": verified_leads,
            "sent_today": sent_today,
            "daily_limit_total": daily_limit_total,
            "total_sent": total_sent,
            "total_replies": total_replies,
            "reply_rate": round(reply_rate, 1),
            "radar_today": radar_today,
            "active_campaigns": active_campaigns,
            "pending_drafts": pending_drafts,
            "bounced_count": bounced_count,
            "active_senders": len(active_senders),
            "queued_count": queued_count,
        },
        autopilot_enabled=autopilot_enabled,
        scheduler_running=is_scheduler_running(),
        deliverability_alerts=deliverability_alerts,
        recent_activity=recent_activity,
        recent_radar=recent_radar,
        scheduler_jobs=scheduler_jobs,
    )


@dashboard_bp.route("/api/toggle-autopilot", methods=["POST"])
@login_required
def toggle_autopilot():
    current = get_bool_setting("autopilot_enabled", False)
    new_state = not current
    set_setting("autopilot_enabled", "true" if new_state else "false")

    if new_state:
        resumed = 0
        for camp in Campaign.query.filter_by(status="paused").all():
            if camp.pause_reason and "bounce" in camp.pause_reason.lower():
                continue
            camp.status = "active"
            camp.pause_reason = None
            resumed += 1
        db.session.commit()
        log_activity("system", f"Autopilot turned ON from Home ({resumed} campaign(s) resumed).", "success")
        flash("Autopilot is now ON — outreach & project discovery are running 24/7.", "success")
    else:
        active_camps = Campaign.query.filter_by(status="active").all()
        for camp in active_camps:
            camp.status = "paused"
            camp.pause_reason = "Paused by user from Home dashboard."
        db.session.commit()
        log_activity("system", f"Autopilot paused from Home ({len(active_camps)} campaign(s) paused).", "warning")
        flash("Autopilot is now PAUSED.", "warning")

    return redirect(url_for("dashboard.overview"))


@dashboard_bp.route("/api/quick-sync-imap", methods=["POST"])
@login_required
def quick_sync_imap():
    res = poll_all_imap_accounts()
    flash(
        f"IMAP Sync: checked {res['accounts_checked']} inbox(es) — "
        f"{res['replies']} reply(ies), {res['bounces']} bounce(s).",
        "success" if not res["errors"] else "warning",
    )
    return redirect(_safe_next_url(request.referrer))


@dashboard_bp.route("/api/quick-radar-scan", methods=["POST"])
@login_required
def quick_radar_scan():
    res = run_job_radar_scan()
    flash(
        f"Job Radar Scan: evaluated {res['checked']} post(s) — "
        f"{res['new_matches']} hot match(es), {res['filtered_out']} filtered.",
        "success" if res["new_matches"] > 0 else "info",
    )
    return redirect(_safe_next_url(request.referrer))


@dashboard_bp.route("/api/quick-send-tick", methods=["POST"])
@login_required
def quick_send_tick():
    res = process_campaign_sending_tick()
    flash(
        f"Sending Tick: {res['sent']} email(s) sent, {res['failed']} failed.",
        "success" if res["sent"] > 0 else "info",
    )
    return redirect(_safe_next_url(request.referrer))
