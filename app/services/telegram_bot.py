import logging
import threading

import httpx

from app.models import (
    Campaign,
    EmailLog,
    JobRadarLead,
    ReplyLog,
    SenderAccount,
    db,
)
from app.services.activity_service import log_activity
from app.services.imap_monitor import cancel_pending_sequence
from app.services.job_radar import auto_apply_job_radar_lead
from app.services.reply_brain import send_ai_reply
from app.services.settings_service import (
    get_bool_setting,
    get_int_setting,
    get_setting,
    set_setting,
)
from app.services.telegram_service import answer_callback_query, send_telegram_message

logger = logging.getLogger(__name__)

_TELEGRAM_POLL_LOCK = threading.Lock()


def _authorized_chat(chat_id: str | int | None) -> bool:
    configured = get_setting("telegram_chat_id").strip()
    if not configured or chat_id is None:
        return False
    return str(chat_id).strip() == configured


def _handle_callback(callback: dict) -> dict:
    cb_id = str(callback.get("id") or "")
    msg = callback.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id")
    if not _authorized_chat(chat_id):
        return {"ok": False, "reason": "unauthorized_chat"}

    data = (callback.get("data") or "").strip()
    reply_text = "Unknown command."

    if data.startswith("reply_send:") or data.startswith("reply_book:"):
        action, raw_id = data.split(":", 1)
        reply = db.session.get(ReplyLog, int(raw_id)) if raw_id.isdigit() else None
        if not reply:
            reply_text = "Reply not found."
        else:
            mode = "booking_link" if action == "reply_book" else "ai_draft"
            ok, info = send_ai_reply(reply, mode=mode)
            reply_text = f"{'✅' if ok else '⚠️'} {info}"

    elif data.startswith("reply_ni:"):
        raw_id = data.split(":", 1)[1]
        reply = db.session.get(ReplyLog, int(raw_id)) if raw_id.isdigit() else None
        if not reply:
            reply_text = "Reply not found."
        else:
            reply.crm_status = "Not Interested"
            if reply.lead:
                cancel_pending_sequence(reply.lead.id, reason="marked_not_interested_telegram")
                reply.lead.status = "unsubscribed"
            db.session.commit()
            log_activity("reply", f"Marked {reply.from_email} Not Interested via Telegram.", "info")
            reply_text = f"❌ Marked {reply.from_email} as Not Interested."

    elif data.startswith("radar_send:"):
        raw_id = data.split(":", 1)[1]
        job = db.session.get(JobRadarLead, int(raw_id)) if raw_id.isdigit() else None
        if not job:
            reply_text = "Job Radar post not found."
        else:
            ok, info = auto_apply_job_radar_lead(job, force=True)
            reply_text = f"{'🚀' if ok else '⚠️'} {info}"

    elif data.startswith("radar_applied:"):
        raw_id = data.split(":", 1)[1]
        job = db.session.get(JobRadarLead, int(raw_id)) if raw_id.isdigit() else None
        if not job:
            reply_text = "Job post not found."
        else:
            job.status = "Applied"
            db.session.commit()
            reply_text = f"✅ Marked Job #{job.id} as Applied."

    elif data.startswith("radar_ignore:"):
        raw_id = data.split(":", 1)[1]
        job = db.session.get(JobRadarLead, int(raw_id)) if raw_id.isdigit() else None
        if not job:
            reply_text = "Job post not found."
        else:
            job.status = "Ignored"
            db.session.commit()
            reply_text = f"🗑️ Ignored Job #{job.id}."

    elif data == "autopilot_pause":
        set_setting("autopilot_enabled", "false")
        active_camps = Campaign.query.filter_by(status="active").all()
        for camp in active_camps:
            camp.status = "paused"
            camp.pause_reason = "Paused via Telegram Bot control."
        db.session.commit()
        log_activity("system", "Autopilot paused via Telegram inline button.", "warning")
        reply_text = f"⏸️ Autopilot paused ({len(active_camps)} campaign(s) paused)."

    elif data == "autopilot_resume":
        set_setting("autopilot_enabled", "true")
        paused_camps = Campaign.query.filter_by(status="paused").all()
        resumed = 0
        for camp in paused_camps:
            if camp.pause_reason and "bounce" in camp.pause_reason.lower():
                continue
            camp.status = "active"
            camp.pause_reason = None
            resumed += 1
        db.session.commit()
        log_activity("system", "Autopilot resumed via Telegram Bot control.", "success")
        reply_text = f"▶️ Autopilot resumed ({resumed} campaign(s) active)."

    answer_callback_query(cb_id, reply_text)
    send_telegram_message(reply_text)
    return {"ok": True, "action": data, "message": reply_text}


def _handle_text_command(message: dict) -> dict:
    chat_id = (message.get("chat") or {}).get("id")
    if not _authorized_chat(chat_id):
        return {"ok": False, "reason": "unauthorized_chat"}

    text = (message.get("text") or "").strip().lower()
    if text.startswith("/status"):
        auto_on = get_bool_setting("autopilot_enabled", False)
        senders = SenderAccount.query.filter_by(is_active=True).all()
        sent_today = sum(s.effective_sent_today() for s in senders)
        daily_cap = sum((s.daily_limit or 0) for s in senders)
        queued = EmailLog.query.filter_by(status="queued").count()
        new_replies = ReplyLog.query.filter_by(crm_status="New").count()
        msg = (
            f"🤖 <b>Autopilot Status:</b> {'ON' if auto_on else 'OFF'}\n"
            f"• <b>Sent Today:</b> {sent_today} / {daily_cap}\n"
            f"• <b>Queued Emails:</b> {queued}\n"
            f"• <b>New Replies:</b> {new_replies}"
        )
        send_telegram_message(msg)
        return {"ok": True, "command": "/status"}

    if text.startswith("/pause"):
        set_setting("autopilot_enabled", "false")
        for camp in Campaign.query.filter_by(status="active").all():
            camp.status = "paused"
            camp.pause_reason = "Paused via Telegram /pause command."
        db.session.commit()
        log_activity("system", "Autopilot paused via Telegram /pause command.", "warning")
        send_telegram_message("⏸️ Autopilot and active campaigns paused.")
        return {"ok": True, "command": "/pause"}

    if text.startswith("/resume"):
        set_setting("autopilot_enabled", "true")
        resumed = 0
        for camp in Campaign.query.filter_by(status="paused").all():
            if camp.pause_reason and "bounce" in camp.pause_reason.lower():
                continue
            camp.status = "active"
            camp.pause_reason = None
            resumed += 1
        db.session.commit()
        log_activity("system", "Autopilot resumed via Telegram /resume command.", "success")
        send_telegram_message(f"▶️ Autopilot resumed ({resumed} campaign(s) active).")
        return {"ok": True, "command": "/resume"}

    return {"ok": True, "ignored": True}


def handle_telegram_update(update: dict) -> dict:
    """Process one Telegram Bot webhook or getUpdates payload."""
    if not isinstance(update, dict):
        return {"ok": False, "reason": "invalid_update"}
    if "callback_query" in update:
        return _handle_callback(update["callback_query"])
    if "message" in update:
        return _handle_text_command(update["message"])
    return {"ok": True, "ignored": True}


def poll_telegram_updates() -> dict:
    """Poll Telegram Bot API getUpdates periodically for 2-way inline actions and commands."""
    token = get_setting("telegram_bot_token").strip()
    chat_id = get_setting("telegram_chat_id").strip()
    if not token or not chat_id:
        return {"skipped": "telegram_not_configured", "processed": 0}

    if not _TELEGRAM_POLL_LOCK.acquire(blocking=False):
        return {"skipped": "already_running", "processed": 0}

    processed = 0
    try:
        last_id = get_int_setting("telegram_last_update_id", 0)
        offset = last_id + 1 if last_id > 0 else 0
        endpoint = f"https://api.telegram.org/bot{token}/getUpdates"
        params = {"timeout": 0, "limit": 20}
        if offset > 0:
            params["offset"] = offset

        with httpx.Client(timeout=10.0) as client:
            resp = client.get(endpoint, params=params)
        if resp.status_code >= 400:
            return {"processed": 0, "error": f"HTTP {resp.status_code}"}
        payload = resp.json()
        if not payload.get("ok"):
            return {"processed": 0, "error": payload.get("description", "api_error")}

        max_id = last_id
        for update in payload.get("result") or []:
            uid = int(update.get("update_id") or 0)
            if uid > max_id:
                max_id = uid
            handle_telegram_update(update)
            processed += 1

        if max_id > last_id:
            set_setting("telegram_last_update_id", str(max_id))
            db.session.commit()
    except Exception as exc:
        logger.debug("Telegram polling error: %s", exc)
        return {"processed": processed, "error": str(exc)}
    finally:
        _TELEGRAM_POLL_LOCK.release()

    return {"processed": processed}
