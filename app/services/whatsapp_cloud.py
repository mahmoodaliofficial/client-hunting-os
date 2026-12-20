import json
import logging
import re

import httpx

from app.models import Lead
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


def _infer_demo_mode(niche: str | None, name: str | None) -> str:
    txt = f"{niche or ''} {name or ''}".lower()
    if any(k in txt for k in ("clinic", "dental", "aesthetic", "derma", "skin", "hospital", "med")):
        return "clinic"
    if any(k in txt for k in ("study", "education", "overseas", "immigration", "visa", "abroad")):
        return "study"
    if any(k in txt for k in ("estate", "property", "developer", "builder", "dha", "bahria")):
        return "realestate"
    if any(k in txt for k in ("surgical", "export", "textile", "leather", "sport", "manufactur")):
        return "export"
    return "clinic"


def _build_wa_msg1(name: str, website: str | None, audit: dict, mode: str) -> str:
    load_ms = audit.get("load_time_ms") or 0
    is_slow = bool(audit.get("is_slow"))
    has_site = bool((website or "").strip())

    if mode == "clinic":
        if is_slow and load_ms >= 3000:
            sec = round(load_ms / 1000, 1)
            return (
                f"Assalam-o-Alaikum, kya yeh {name} management/owner ka number hai? "
                f"Abhi aapki website mobile par check ki — khulne mein {sec} seconds le rahi hai, jis se ads se aane wale patients wait kiye bina back kar dete hain. "
                f"Maine {name} ke naam se ek 45-second ka interactive AI WhatsApp booking demo banaya hai. Agar aap allow karein to link yahan share kar doon?"
            )
        if not has_site:
            return (
                f"Assalam-o-Alaikum, kya yeh {name} management/owner ka number hai? "
                f"Google Maps par dekha aapki fast mobile booking website abhi active nahi hai — raat ko ya busy hours mein aane wale patients miss ho jate hain. "
                f"Maine {name} ke naam se ek 45-second ka AI WhatsApp booking demo banaya hai. Kya main link share kar doon?"
            )
        return (
            f"Assalam-o-Alaikum, kya yeh {name} management ka number hai? "
            f"Aapki website dekh kar ek idea aaya: agar Instagram/Google ads se aane wale patients ko 24/7 AI WhatsApp slot booking mile to missed inquiries kaafi kam ho jati hain. "
            f"Maine {name} ke naam se 45-second ka live demo tayar kiya hai — bhej doon?"
        )

    if mode == "study":
        return (
            f"Assalam-o-Alaikum, kya main {name} ke Branch Manager ya Director se baat kar sakta hoon? "
            f"Notice kiya website par automated student counseling qualifier/booking nahi hai — counselors ka kaafi time basic eligibility aur fee sawalon mein lag jata hai. "
            f"Maine {name} ke naam se AI Student Qualifier + Instant Slot Booking demo banaya hai. Kya 45-second ka link bhej doon?"
        )

    if mode == "realestate":
        return (
            f"Assalam-o-Alaikum, kya yeh {name} management/sales director ka number hai? "
            f"Property ads se aane wale inquiries mein se serious cash buyers filter karne ke liye maine {name} ke naam se ek 45-second ka AI WhatsApp Buyer Qualifier demo banaya hai. "
            f"Agar aap 1 minute nikal sakein to link share kar doon?"
        )

    if is_slow and load_ms >= 3000:
        sec = round(load_ms / 1000, 1)
        return (
            f"Assalam-o-Alaikum, kya yeh {name} ke Export Manager / Director sahib ka number hai? "
            f"Aapki website mobile par check ki — catalog acha hai, lekin {sec} seconds load le rahi hai aur US/EU buyers ke liye instant bulk RFQ flow nahi hai. "
            f"Maine {name} ke naam se ek 3-click B2B Instant RFQ demo banaya hai. Link share kar doon?"
        )
    return (
        f"Assalam-o-Alaikum, kya yeh {name} ke Export Manager / Director sahib ka number hai? "
        f"US/EU buyers Pakistan office hours ke baad visit karein to instant bulk RFQ na hone par exit kar jate hain. "
        f"Maine {name} ke naam se ek 3-click B2B Catalog + Instant RFQ demo tayar kiya hai — link bhej doon?"
    )


def build_whatsapp_queue_items() -> list[dict]:
    """Return sorted Pakistani leads with normalized WhatsApp numbers and pre-filled messages."""
    pk_cities = ("pakistan", "lahore", "karachi", "islamabad", "rawalpindi", "sialkot", "faisalabad", "multan", "peshawar")
    rows = (
        Lead.query.filter(Lead.phone.isnot(None), Lead.phone != "", ~Lead.status.in_(["unsubscribed", "bounced"]))
        .order_by(Lead.id.desc())
        .all()
    )
    items: list[dict] = []
    for lead in rows:
        loc_l = (lead.location or "").lower()
        phone_raw = (lead.phone or "").strip()
        if not (any(c in loc_l for c in pk_cities) or phone_raw.startswith("+92") or phone_raw.startswith("923") or phone_raw.startswith("03")):
            continue
        digits = normalize_wa_number(phone_raw)
        if not digits:
            continue
        is_mobile = digits.startswith("923") and len(digits) == 12
        audit = {}
        if lead.tech_audit:
            try:
                audit = json.loads(lead.tech_audit)
            except Exception:
                audit = {}
        is_slow = bool(audit.get("is_slow"))
        load_ms = audit.get("load_time_ms") or 0
        load_s = round(load_ms / 1000, 1) if load_ms else None
        has_site = bool((lead.website or "").strip())
        short_name = re.split(r"\s*[\|\-–—:]\s*", (lead.business_name or "Business").strip())[0].strip()[:48] or "Business"
        mode = _infer_demo_mode(lead.niche, lead.business_name)
        tag = f"Slow ({load_s}s)" if (is_slow and load_s) else ("No Website" if not has_site else (f"{load_s}s" if load_s else "Active Site"))
        priority = 0 if (is_mobile and is_slow) else (1 if (is_mobile and not has_site) else (2 if is_mobile else 3))
        city = (lead.location or "Pakistan").replace(", Pakistan", "").strip()
        items.append(
            {
                "id": lead.id,
                "name": short_name,
                "niche": lead.niche or mode.title(),
                "city": city,
                "phone": phone_raw,
                "wa_digits": digits,
                "is_mobile": is_mobile,
                "email": lead.email or "",
                "mode": mode,
                "tag": tag,
                "is_slow": is_slow,
                "no_site": not has_site,
                "priority": priority,
                "emailed": lead.status == "in_campaign",
                "msg1": _build_wa_msg1(short_name, lead.website, audit, mode),
            }
        )
    items.sort(key=lambda x: (x["priority"], 0 if not x["emailed"] else 1, -x["id"]))
    return items
