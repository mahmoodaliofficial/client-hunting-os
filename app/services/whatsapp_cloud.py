import logging
import re

import httpx

from app.services.activity_service import log_activity
from app.services.settings_service import get_bool_setting, get_int_setting, get_setting

logger = logging.getLogger(__name__)

GRAPH_API_VERSION = "v21.0"


def normalize_wa_number(raw: str | None) -> str:
    """Normalize a phone number to Meta E.164 digits without '+' (e.g. 923001234567)."""
    digits = re.sub(r"\D+", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("03") and len(digits) == 11:
        digits = "92" + digits[1:]
    if len(digits) < 10 or len(digits) > 15:
        return ""
    return digits


def is_wa_cloud_configured() -> bool:
    return bool(
        get_setting("wa_cloud_phone_number_id").strip()
        and get_setting("wa_cloud_access_token").strip()
    )


def send_whatsapp_template(
    to_phone: str,
    template_name: str | None = None,
    language_code: str | None = None,
    body_params: list[str] | None = None,
    *,
    bypass_enabled_flag: bool = False,
) -> tuple[bool, str]:
    """
    Send an approved Meta WhatsApp Business Cloud API template message.
    Business-initiated outreach MUST use a Meta-approved template.
    """
    if not bypass_enabled_flag and not get_bool_setting("wa_cloud_enabled", False):
        return False, "Meta WhatsApp Cloud API is disabled in Settings."

    phone_id = get_setting("wa_cloud_phone_number_id").strip()
    token = get_setting("wa_cloud_access_token").strip()
    if not phone_id or not token:
        return False, "Missing WhatsApp Phone Number ID or Access Token."

    to_digits = normalize_wa_number(to_phone)
    if not to_digits:
        return False, f"Invalid recipient phone number: {to_phone!r}"

    tpl_name = (template_name or get_setting("wa_cloud_template_name") or "hello_world").strip()
    tpl_lang = (language_code or get_setting("wa_cloud_template_lang") or "en_US").strip()

    template_obj: dict = {
        "name": tpl_name,
        "language": {"code": tpl_lang},
    }
    if body_params:
        template_obj["components"] = [
            {
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)[:1024]} for p in body_params],
            }
        ]

    payload = {
        "messaging_product": "whatsapp",
        "to": to_digits,
        "type": "template",
        "template": template_obj,
    }
    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{phone_id}/messages"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            err_msg = (resp.text or f"HTTP {resp.status_code}")[:300]
            log_activity("whatsapp", f"Cloud API template send failed ({to_digits}): {err_msg}", "error")
            return False, err_msg
        data = resp.json() if resp.content else {}
        msg_id = ((data.get("messages") or [{}])[0]).get("id") or ""
        log_activity("whatsapp", f"Sent WA template '{tpl_name}' to {to_digits} (id={msg_id}).", "success")
        return True, msg_id
    except Exception as exc:
        log_activity("whatsapp", f"Cloud API exception ({to_digits}): {exc}", "error")
        return False, str(exc)


def send_whatsapp_text(to_phone: str, text: str) -> tuple[bool, str]:
    """Send a free-form WhatsApp reply (valid inside Meta's 24-hour user-reply window)."""
    phone_id = get_setting("wa_cloud_phone_number_id").strip()
    token = get_setting("wa_cloud_access_token").strip()
    if not phone_id or not token:
        return False, "Missing WhatsApp Phone Number ID or Access Token."

    to_digits = normalize_wa_number(to_phone)
    if not to_digits:
        return False, f"Invalid recipient phone number: {to_phone!r}"
    body = (text or "").strip()
    if not body:
        return False, "Message body is empty."

    url = f"https://graph.facebook.com/{GRAPH_API_VERSION}/{phone_id}/messages"
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    payload = {
        "messaging_product": "whatsapp",
        "to": to_digits,
        "type": "text",
        "text": {"preview_url": True, "body": body[:4096]},
    }
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, headers=headers, json=payload)
        if resp.status_code >= 400:
            return False, (resp.text or f"HTTP {resp.status_code}")[:300]
        data = resp.json() if resp.content else {}
        msg_id = ((data.get("messages") or [{}])[0]).get("id") or ""
        log_activity("whatsapp", f"Sent WA reply to {to_digits} (id={msg_id}).", "success")
        return True, msg_id
    except Exception as exc:
        return False, str(exc)


def handle_whatsapp_webhook(payload: dict) -> dict:
    """Process incoming Meta WhatsApp Cloud API webhook notifications."""
    received = 0
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            val = change.get("value") or {}
            contacts = {
                c.get("wa_id"): ((c.get("profile") or {}).get("name") or "")
                for c in (val.get("contacts") or [])
            }
            for msg in val.get("messages") or []:
                sender_wa = msg.get("from") or ""
                sender_name = contacts.get(sender_wa) or sender_wa
                msg_type = msg.get("type") or "unknown"
                if msg_type == "text":
                    body = ((msg.get("text") or {}).get("body") or "").strip()
                elif msg_type == "button":
                    body = ((msg.get("button") or {}).get("text") or "").strip()
                else:
                    body = f"[{msg_type} message]"
                log_activity(
                    "whatsapp",
                    f"Incoming WA reply from {sender_name} ({sender_wa}): {body[:220]}",
                    "success",
                )
                received += 1
    return {"processed": received}


def get_wa_cloud_daily_limit() -> int:
    return max(1, min(100, get_int_setting("wa_cloud_daily_limit", 15)))
