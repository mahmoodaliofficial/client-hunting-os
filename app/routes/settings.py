from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)

from app.auth import login_required
from app.models import SenderAccount, db
from app.scheduler import get_scheduler_status, reschedule_jobs
from app.services.ab_optimizer import run_ab_optimization
from app.services.autopilot import expand_autopilot_targets_if_needed, run_autopilot_cycle
from app.services.email_sender import test_sender_connection
from app.services.settings_service import get_all_settings, get_setting, set_setting
from app.services.telegram_service import (
    send_daily_summary,
    send_ntfy_message,
    send_telegram_message,
    send_whatsapp_message,
)
from app.services.whatsapp_cloud import send_whatsapp_template

settings_bp = Blueprint("settings", __name__, url_prefix="/settings")

SETTING_KEYS = [
    "llm_provider",
    "gemini_api_key",
    "gemini_model",
    "openai_api_key",
    "openai_model",
    "sender_name",
    "sender_title",
    "user_skills",
    "user_offer",
    "portfolio_links",
    "cta_preference",
    "scraper_mode",
    "serper_api_key",
    "tavily_api_key",
    "brave_search_api_key",
    "outscraper_api_key",
    "google_cse_api_key",
    "google_cse_cx",
    "default_timezone",
    "telegram_bot_token",
    "telegram_chat_id",
    "whatsapp_phone",
    "whatsapp_api_key",
    "wa_cloud_phone_number_id",
    "wa_cloud_access_token",
    "wa_cloud_template_name",
    "wa_cloud_template_lang",
    "wa_cloud_webhook_verify_token",
    "wa_cloud_daily_limit",
    "ntfy_topic",
    "daily_report_hour",
    "imap_poll_minutes",
    "job_radar_poll_minutes",
    "job_radar_min_score",
    "job_radar_max_age_hours",
    "job_radar_feeds",
    "brevo_api_key",
    "brevo_webhook_secret",
    "autopilot_targets",
    "autopilot_min_queue",
    "autopilot_results_per_scrape",
    "job_radar_auto_apply_min_score",
    "booking_link",
    "reply_bcc_email",
    "lead_local_window_start",
    "lead_local_window_end",
    "lead_local_send_days",
    "ab_optimizer_min_sends",
]


@settings_bp.route("/")
@login_required
def index():
    settings = get_all_settings()
    senders = SenderAccount.query.order_by(SenderAccount.id.asc()).all()
    scheduler_jobs = get_scheduler_status()
    return render_template(
        "settings.html",
        settings=settings,
        senders=senders,
        scheduler_jobs=scheduler_jobs,
    )


@settings_bp.route("/save", methods=["POST"])
@login_required
def save():
    cooldown_resets = (
        ("serper_api_key", ("serper_credit_exhausted_until",)),
        ("tavily_api_key", ("tavily_exhausted_until", "tavily_next_allowed_at")),
        ("brave_search_api_key", ("brave_exhausted_until", "tavily_next_allowed_at")),
    )
    previous_keys = {k: (get_setting(k, "") or "").strip() for k, _ in cooldown_resets}
    for key in SETTING_KEYS:
        if key in request.form:
            set_setting(key, request.form.get(key, ""))
    for key, reset_targets in cooldown_resets:
        if key in request.form and request.form.get(key, "").strip() != previous_keys[key]:
            for target_key in reset_targets:
                set_setting(target_key, "")

    # Checkbox boolean settings
    set_setting(
        "skip_generic_prefixes",
        "true" if request.form.get("skip_generic_prefixes") == "1" else "false",
    )
    set_setting(
        "autopilot_enabled",
        "true" if request.form.get("autopilot_enabled") == "1" else "false",
    )
    set_setting(
        "job_radar_auto_apply_enabled",
        "true" if request.form.get("job_radar_auto_apply_enabled") == "1" else "false",
    )
    set_setting(
        "auto_send_booking_reply",
        "true" if request.form.get("auto_send_booking_reply") == "1" else "false",
    )
    set_setting(
        "wa_cloud_enabled",
        "true" if request.form.get("wa_cloud_enabled") == "1" else "false",
    )
    set_setting(
        "autopilot_auto_expand_targets",
        "true" if request.form.get("autopilot_auto_expand_targets") == "1" else "false",
    )
    db.session.commit()
    reschedule_jobs(current_app._get_current_object())
    flash("Settings saved and scheduler intervals updated.", "success")
    return redirect(url_for("settings.index"))


@settings_bp.route("/senders/add", methods=["POST"])
@login_required
def add_sender():
    email = request.form.get("email", "").strip().lower()
    name = request.form.get("name", "").strip()
    provider = request.form.get("provider", "smtp").strip().lower()
    if not email or not name:
        flash("Sender name and email address are required.", "error")
        return redirect(url_for("settings.index"))

    if SenderAccount.query.filter_by(email=email).first():
        flash(f"Sender account '{email}' already exists.", "error")
        return redirect(url_for("settings.index"))

    sender = SenderAccount(
        name=name[:120],
        email=email[:255],
        provider=provider if provider in ("smtp", "brevo") else "smtp",
        is_active=True,
        daily_limit=max(1, request.form.get("daily_limit", 20, type=int)),
        brevo_api_key=request.form.get("brevo_api_key", "").strip() or None,
        smtp_host=request.form.get("smtp_host", "").strip() or None,
        smtp_port=request.form.get("smtp_port", 587, type=int),
        smtp_username=request.form.get("smtp_username", "").strip() or None,
        smtp_password=request.form.get("smtp_password", "").strip() or None,
        smtp_use_tls=request.form.get("smtp_use_tls") == "1",
        smtp_use_ssl=request.form.get("smtp_use_ssl") == "1",
        imap_host=request.form.get("imap_host", "").strip() or None,
        imap_port=request.form.get("imap_port", 993, type=int),
        imap_username=request.form.get("imap_username", "").strip() or None,
        imap_password=request.form.get("imap_password", "").strip() or None,
        imap_use_ssl=request.form.get("imap_use_ssl", "1") == "1",
    )
    db.session.add(sender)
    db.session.commit()
    flash(f"Added sender account '{sender.email}'.", "success")
    return redirect(url_for("settings.index"))


@settings_bp.route("/senders/<int:sender_id>/update", methods=["POST"])
@login_required
def update_sender(sender_id: int):
    sender = db.session.get(SenderAccount, sender_id)
    if not sender:
        flash("Sender account not found.", "error")
        return redirect(url_for("settings.index"))

    sender.name = request.form.get("name", sender.name).strip()[:120]
    provider = request.form.get("provider", sender.provider).strip().lower()
    if provider in ("smtp", "brevo"):
        sender.provider = provider
    sender.daily_limit = max(1, request.form.get("daily_limit", sender.daily_limit, type=int))
    sender.smtp_host = request.form.get("smtp_host", "").strip() or None
    sender.smtp_port = request.form.get("smtp_port", 587, type=int)
    sender.smtp_username = request.form.get("smtp_username", "").strip() or None
    sender.smtp_use_tls = request.form.get("smtp_use_tls") == "1"
    sender.smtp_use_ssl = request.form.get("smtp_use_ssl") == "1"
    new_smtp_pw = request.form.get("smtp_password", "").strip()
    if new_smtp_pw:
        sender.smtp_password = new_smtp_pw

    new_brevo_key = request.form.get("brevo_api_key", "").strip()
    if new_brevo_key:
        sender.brevo_api_key = new_brevo_key

    sender.imap_host = request.form.get("imap_host", "").strip() or None
    sender.imap_port = request.form.get("imap_port", 993, type=int)
    sender.imap_username = request.form.get("imap_username", "").strip() or None
    sender.imap_use_ssl = request.form.get("imap_use_ssl") == "1"
    new_imap_pw = request.form.get("imap_password", "").strip()
    if new_imap_pw:
        sender.imap_password = new_imap_pw

    db.session.commit()
    flash(f"Updated sender '{sender.email}'.", "success")
    return redirect(url_for("settings.index"))


@settings_bp.route("/senders/<int:sender_id>/toggle", methods=["POST"])
@login_required
def toggle_sender(sender_id: int):
    sender = db.session.get(SenderAccount, sender_id)
    if sender:
        sender.is_active = not sender.is_active
        db.session.commit()
        flash(
            f"Sender '{sender.email}' is now {'ACTIVE' if sender.is_active else 'PAUSED'}.",
            "info",
        )
    return redirect(url_for("settings.index"))


@settings_bp.route("/senders/<int:sender_id>/test", methods=["POST"])
@login_required
def test_sender(sender_id: int):
    sender = db.session.get(SenderAccount, sender_id)
    if not sender:
        flash("Sender not found.", "error")
        return redirect(url_for("settings.index"))
    ok, msg = test_sender_connection(sender)
    flash(f"{sender.email}: {msg}", "success" if ok else "error")
    return redirect(url_for("settings.index"))


@settings_bp.route("/senders/<int:sender_id>/delete", methods=["POST"])
@login_required
def delete_sender(sender_id: int):
    sender = db.session.get(SenderAccount, sender_id)
    if sender:
        db.session.delete(sender)
        db.session.commit()
        flash(f"Deleted sender '{sender.email}'.", "info")
    return redirect(url_for("settings.index"))


@settings_bp.route("/telegram/test", methods=["POST"])
@login_required
def test_telegram():
    ok, info = send_telegram_message(
        "✅ <b>AI Client-Hunting OS</b>\nTelegram bot connection verified successfully!"
    )
    flash(
        "Telegram test alert sent!" if ok else f"Telegram test failed: {info}",
        "success" if ok else "error",
    )
    return redirect(url_for("settings.index"))


@settings_bp.route("/whatsapp/test", methods=["POST"])
@login_required
def test_whatsapp():
    ok, info = send_whatsapp_message(
        "✅ *AI Client-Hunting OS*\nWhatsApp (CallMeBot) alerts are live and connected!"
    )
    flash(
        "WhatsApp test alert sent!" if ok else f"WhatsApp test failed: {info}",
        "success" if ok else "error",
    )
    return redirect(url_for("settings.index"))


@settings_bp.route("/ntfy/test", methods=["POST"])
@login_required
def test_ntfy():
    ok, info = send_ntfy_message(
        title="AI Client-Hunting OS Connected",
        body="Instant phone alerts via ntfy.sh are live! Job Radar matches & cold email replies will land here.",
        priority="high",
        tags="rocket",
    )
    flash(
        "Phone alert sent via ntfy.sh!" if ok else f"ntfy.sh test failed: {info}",
        "success" if ok else "error",
    )
    return redirect(url_for("settings.index"))


@settings_bp.route("/telegram/daily-summary", methods=["POST"])
@login_required
def trigger_daily_summary():
    ok, info = send_daily_summary()
    flash(
        f"Daily summary report sent ({info})." if ok else f"Failed: {info}",
        "success" if ok else "error",
    )
    return redirect(url_for("settings.index"))


@settings_bp.route("/autopilot/run", methods=["POST"])
@login_required
def run_autopilot_now():
    res = run_autopilot_cycle(current_app._get_current_object())
    skipped = res.get("skipped")
    if skipped == "autopilot_disabled":
        flash(
            "Autopilot is currently OFF. Enable '24/7 Full Autopilot Mode' and save settings first.",
            "warning",
        )
    elif skipped:
        flash(f"Autopilot skipped: {skipped}.", "info")
    else:
        flash(
            f"Autopilot cycle complete: +{res.get('new_leads', 0)} leads scraped, "
            f"{res.get('enrolled', 0)} enrolled, {res.get('drafted', 0)} drafted, "
            f"{res.get('queued_step1', 0)} queued.",
            "success",
        )
    return redirect(url_for("settings.index"))


@settings_bp.route("/autopilot/expand-targets", methods=["POST"])
@login_required
def expand_targets_now():
    res = expand_autopilot_targets_if_needed(force=True)
    flash(
        f"AI Target Expander added {res.get('added', 0)} fresh Niche | City target(s).",
        "success" if res.get("added", 0) > 0 else "info",
    )
    return redirect(url_for("settings.index"))


@settings_bp.route("/ab-optimizer/run", methods=["POST"])
@login_required
def run_ab_optimizer_now():
    res = run_ab_optimization()
    updated = [r for r in res.get("results", []) if r.get("updated")]
    if updated:
        flash(
            f"A/B Optimizer updated {len(updated)} campaign(s) (Winner: Variant {updated[0].get('winner')}).",
            "success",
        )
    else:
        flash("A/B Optimizer ran: need more sent/replied volume to declare a winner.", "info")
    return redirect(url_for("settings.index"))


@settings_bp.route("/test-wa-cloud", methods=["POST"])
@login_required
def test_wa_cloud():
    test_phone = (request.form.get("test_wa_phone") or get_setting("whatsapp_phone") or "").strip()
    if not test_phone:
        flash("Enter a destination phone number (e.g. 923XXXXXXXXX) for the WhatsApp test.", "error")
        return redirect(url_for("settings.index"))
    tpl = (request.form.get("test_wa_template") or "hello_world").strip()
    lang = "en_US" if tpl == "hello_world" else (get_setting("wa_cloud_template_lang") or "en")
    ok, msg = send_whatsapp_template(
        to_phone=test_phone,
        template_name=tpl,
        language_code=lang,
        bypass_enabled_flag=True,
    )
    if ok:
        flash(f"WhatsApp Cloud API test sent! Message ID: {msg}", "success")
    else:
        flash(f"WhatsApp Cloud API test failed: {msg}", "error")
    return redirect(url_for("settings.index"))
