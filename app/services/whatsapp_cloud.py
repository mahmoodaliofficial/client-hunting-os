from datetime import datetime, timedelta
import json
import logging
import re

import httpx

from app.models import EmailLog, Lead, ReplyLog, db, utc_now
from app.services.activity_service import log_activity
from app.services.settings_service import get_bool_setting, get_int_setting, get_setting, set_setting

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


def build_whatsapp_queue_items(include_history: bool = False) -> dict:
    """
    Evaluate Pakistani starter leads for WhatsApp outreach:
    - Phone-only / unemailable leads -> ready immediately ("no_email")
    - Emailed leads with 0 replies after wa_email_noreply_hours (or completed) -> ready ("email_no_reply")
    - Excludes any lead whose wa_status is sent/replied/skipped (permanently removed once clicked).
    """
    now = utc_now()
    noreply_hours = max(12, get_int_setting("wa_email_noreply_hours", 48))
    include_risky = get_bool_setting("autopilot_enroll_risky", False)
    pk_cities = (
        "pakistan", "lahore", "karachi", "islamabad", "rawalpindi",
        "sialkot", "faisalabad", "multan", "peshawar", "gujranwala", "hyderabad", "quetta",
    )

    max_reviews = max(50, get_int_setting("autopilot_max_review_count", 800))
    rows = (
        Lead.query.filter(Lead.phone.isnot(None), Lead.phone != "")
        .order_by(Lead.id.desc())
        .all()
    )

    replied_ids = {r[0] for r in db.session.query(ReplyLog.lead_id).filter(ReplyLog.lead_id.isnot(None)).all()}
    email_logs_by_lead: dict[int, list[EmailLog]] = {}
    for elog in EmailLog.query.all():
        email_logs_by_lead.setdefault(elog.lead_id, []).append(elog)

    pending_items: list[dict] = []
    history_items: list[dict] = []
    waiting_email_count = 0

    for lead in rows:
        loc_l = f"{lead.location or ''} {lead.address or ''}".lower()
        phone_raw = (lead.phone or "").strip()
        if not (any(c in loc_l for c in pk_cities) or phone_raw.startswith("+92") or phone_raw.startswith("923") or phone_raw.startswith("03")):
            continue
        if lead.review_count is not None and lead.review_count > max_reviews:
            continue
        digits = normalize_wa_number(phone_raw)
        if not digits:
            continue

        is_mobile = digits.startswith("923") and len(digits) == 12
        audit = lead.tech_audit_dict or {}
        is_slow = bool(audit.get("is_slow"))
        load_ms = audit.get("load_time_ms") or 0
        load_s = round(load_ms / 1000, 1) if load_ms else None
        has_site = bool((lead.website or "").strip())
        short_name = re.split(r"\s*[\|\-–—:]\s*", (lead.business_name or "Business").strip())[0].strip()[:48] or "Business"
        mode = _infer_demo_mode(lead.niche, lead.business_name)
        tag = f"Slow ({load_s}s)" if (is_slow and load_s) else ("No Website" if not has_site else (f"{load_s}s" if load_s else "Active Site"))
        city = (lead.location or "Pakistan").replace(", Pakistan", "").strip()

        def _make_item(reason_code: str, reason_label: str) -> dict:
            priority = 0 if (is_mobile and is_slow) else (1 if (is_mobile and not has_site) else (2 if is_mobile else 3))
            return {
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
                "reason": reason_code,
                "reason_label": reason_label,
                "reviews": lead.review_count,
                "is_slow": is_slow,
                "no_site": not has_site,
                "priority": priority,
                "wa_status": lead.wa_status or "queued",
                "wa_sent_at": lead.wa_sent_at.strftime("%d %b %I:%M %p") if lead.wa_sent_at else "",
                "msg1": _build_wa_msg1(short_name, lead.website, audit, mode),
            }

        if lead.wa_status in ("sent", "replied"):
            if include_history:
                history_items.append(_make_item("sent", "Sent on WhatsApp"))
            continue
        if lead.wa_status == "skipped":
            continue
        if lead.status in ("replied", "unsubscribed", "bounced") or lead.id in replied_ids:
            continue

        logs = email_logs_by_lead.get(lead.id, [])
        sent_logs = [lg for lg in logs if lg.status == "sent" and lg.sent_at]
        queued_logs = [lg for lg in logs if lg.status in ("queued", "draft")]

        reason_code = ""
        reason_label = ""
        if sent_logs:
            latest_sent = max(lg.sent_at for lg in sent_logs)
            if lead.status == "completed" or (latest_sent <= now - timedelta(hours=noreply_hours) and not queued_logs):
                reason_code = "email_no_reply"
                reason_label = "No Email Reply (48h+)"
            else:
                waiting_email_count += 1
                continue
        elif queued_logs:
            waiting_email_count += 1
            continue
        else:
            has_email = bool((lead.email or "").strip())
            v_stat = (lead.verification_status or "").lower()
            can_email = has_email and (v_stat == "valid" or (v_stat == "risky" and include_risky))
            if can_email:
                waiting_email_count += 1
                continue
            reason_code = "no_email"
            reason_label = "Phone Only / No Email" if not has_email else "Role/Risky Email Only"

        pending_items.append(_make_item(reason_code, reason_label))

    pending_items.sort(key=lambda x: (0 if x["reason"] == "no_email" else 1, x["priority"], -x["id"]))
    return {
        "pending": pending_items,
        "history": history_items,
        "waiting_email_count": waiting_email_count,
        "total_count": len(pending_items),
        "mobile_count": sum(1 for x in pending_items if x["is_mobile"]),
    }


def sync_pk_whatsapp_queue(send_ntfy: bool = True) -> dict:
    """Promote eligible Pakistani starter leads into WhatsApp Queue and push 1 ntfy alert for newly added leads."""
    from app.services.telegram_service import send_ntfy_message

    res = build_whatsapp_queue_items(include_history=False)
    pending = res["pending"]
    if not pending:
        return {"ready": 0, "newly_notified": 0, "waiting_email": res["waiting_email_count"]}

    now = utc_now()
    pending_ids = [item["id"] for item in pending]
    leads_map = {l.id: l for l in Lead.query.filter(Lead.id.in_(pending_ids)).all()}
    newly_added: list[dict] = []
    for item in pending:
        lead = leads_map.get(item["id"])
        if lead and lead.wa_notified_at is None:
            lead.wa_status = "queued"
            lead.wa_notified_at = now
            newly_added.append(item)
    if newly_added:
        db.session.commit()

    ntfy_sent = False
    if newly_added and send_ntfy and get_setting("ntfy_topic").strip():
        preview_lines = [
            f"- {x['name']} ({x['city']}) [{x['reason_label']}]"
            for x in newly_added[:5]
        ]
        if len(newly_added) > 5:
            preview_lines.append(f"+ {len(newly_added) - 5} more waiting...")
        title = (
            f"PK WhatsApp Lead: {newly_added[0]['name']}"
            if len(newly_added) == 1
            else f"{len(newly_added)} New PK Starter WhatsApp Leads"
        )
        body = "\n".join(preview_lines) + f"\nTotal waiting: {len(pending)} — Tap to open & send"
        queue_url = get_setting("wa_queue_public_url", "http://157.151.220.228:8050/leads/whatsapp-queue").strip()
        ok, _ = send_ntfy_message(
            title=title,
            body=body,
            priority="high",
            tags="iphone,speech_balloon",
            click_url=queue_url or None,
        )
        ntfy_sent = ok
        log_activity(
            "whatsapp",
            f"Added {len(newly_added)} PK starter lead(s) to Mobile WhatsApp Queue (ntfy={'sent' if ok else 'skipped'}).",
            "success" if ok else "info",
        )

    return {
        "ready": len(pending),
        "newly_notified": len(newly_added),
        "ntfy_sent": ntfy_sent,
        "waiting_email": res["waiting_email_count"],
    }


_PK_STARTER_TARGETS: list[tuple[str, str]] = [
    ("beauty salon", "DHA Lahore, Pakistan"),
    ("dental clinic", "Johar Town Lahore, Pakistan"),
    ("skin clinic", "Gulberg Lahore, Pakistan"),
    ("boutique store", "Clifton Karachi, Pakistan"),
    ("home bakery", "Gulshan-e-Iqbal Karachi, Pakistan"),
    ("physiotherapy clinic", "F-10 Islamabad, Pakistan"),
    ("study abroad consultant", "F-8 Islamabad, Pakistan"),
    ("gym fitness studio", "Bahria Town Rawalpindi, Pakistan"),
    ("car detailing", "PECHS Karachi, Pakistan"),
    ("optician eye clinic", "Model Town Lahore, Pakistan"),
    ("travel agency", "Gulberg Lahore, Pakistan"),
    ("sportswear manufacturer", "Sialkot, Pakistan"),
    ("surgical instruments", "Sialkot, Pakistan"),
    ("leather goods", "Sialkot, Pakistan"),
    ("textile exporter", "Faisalabad, Pakistan"),
    ("coaching academy", "G-11 Islamabad, Pakistan"),
    ("interior designer", "DHA Karachi, Pakistan"),
    ("furniture showroom", "Gulberg Lahore, Pakistan"),
    ("aesthetic clinic", "Multan Cantt, Pakistan"),
    ("real estate dealer", "Bahria Town Lahore, Pakistan"),
]


def run_pk_starter_pipeline(app=None, force_scrape: bool = False) -> dict:
    """Scrape Pakistani starter businesses from Google Maps, try email first, escalate unemailable/no-reply to WhatsApp + ntfy."""
    from flask import current_app
    from app.services.autopilot import _enroll_and_draft_top_leads, _execute_maps_scrape, _resolve_autopilot_campaign
    from app.services.website_enricher import enrich_pending_leads_batch
    from sqlalchemy import or_

    app_obj = app or current_app._get_current_object()
    with app_obj.app_context():
        sync_res = sync_pk_whatsapp_queue(send_ntfy=True)
        if not force_scrape and not get_bool_setting("pk_starter_autopilot_enabled", True):
            return {"scraped": 0, **sync_res}

        now = utc_now()
        last_raw = get_setting("pk_starter_last_scrape_at", "").strip()
        due = force_scrape
        if not due and sync_res["ready"] < 30:
            if not last_raw:
                due = True
            else:
                try:
                    last_dt = datetime.fromisoformat(last_raw)
                    due = (now - last_dt) >= timedelta(hours=3)
                except ValueError:
                    due = True

        if not due:
            return {"scraped": 0, "skipped": "cooldown_or_queue_full", **sync_res}

        cursor = max(0, get_int_setting("pk_starter_cursor", 0)) % len(_PK_STARTER_TARGETS)
        niche, location = _PK_STARTER_TARGETS[cursor]
        set_setting("pk_starter_cursor", str((cursor + 1) % len(_PK_STARTER_TARGETS)))
        set_setting("pk_starter_last_scrape_at", now.isoformat())
        db.session.commit()

        scrape_res = _execute_maps_scrape(niche, location, results_per_scrape=12)
        enriched = 0
        enrolled = 0
        if scrape_res.get("new_leads", 0) > 0:
            e_res = enrich_pending_leads_batch(app_obj, limit=25)
            enriched = e_res.get("enriched", 0)
            campaign, _ = _resolve_autopilot_campaign()
            if campaign:
                max_rev = max(50, get_int_setting("autopilot_max_review_count", 800))
                starter_filter = or_(Lead.review_count.is_(None), Lead.review_count <= max_rev)
                enrolled, _, _ = _enroll_and_draft_top_leads(campaign, starter_filter, batch_limit=20)

        sync_after = sync_pk_whatsapp_queue(send_ntfy=True)
        return {
            "target": f"{niche} | {location}",
            "scraped": scrape_res.get("scraped", 0),
            "new_leads": scrape_res.get("new_leads", 0),
            "enriched": enriched,
            "enrolled_email": enrolled,
            **sync_after,
        }
