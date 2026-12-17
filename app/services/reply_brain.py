import logging
import re
from datetime import date, datetime, timedelta

from app.models import Campaign, EmailLog, Lead, ReplyLog, db, utc_now
from app.services.activity_service import log_activity
from app.services.email_sender import get_available_sender, send_with_sender
from app.services.llm_service import LLMService, is_llm_configured
from app.services.settings_service import get_all_settings, get_setting
from app.services.utils import clean_whitespace

logger = logging.getLogger(__name__)

VALID_INTENTS = (
    "Interested",
    "Pricing/Info Question",
    "Out of Office",
    "Wrong Person/Referral",
    "Not Interested",
)

OOO_HINTS = (
    "out of office",
    "automatic reply",
    "auto-reply",
    "autoreply",
    "away from the office",
    "on vacation",
    "on annual leave",
    "on paternity leave",
    "on maternity leave",
    "returning on",
    "returning to the office",
    "back in the office",
    "away until",
    "out until",
    "limited access to email",
)

REFERRAL_HINTS = (
    "wrong person",
    "not the right person",
    "better person to speak",
    "reach out to",
    "forward your email",
    "forwarded this to",
    "contact instead",
    "handles this",
)

PRICING_HINTS = (
    "pricing",
    "price",
    "cost",
    "rate",
    "how much",
    "budget",
    "more info",
    "more information",
    "details",
    "deck",
    "case study",
    "examples",
    "?",
)

MONTH_MAP = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


def _looks_like_ooo(text: str) -> bool:
    lower = (text or "").lower()
    return any(hint in lower for hint in OOO_HINTS)


def _infer_year(month: int, day: int, ref: date) -> date | None:
    try:
        candidate = date(ref.year, month, day)
    except ValueError:
        return None
    if (ref - candidate).days > 45:
        try:
            candidate = date(ref.year + 1, month, day)
        except ValueError:
            return None
    return candidate


def parse_ooo_return_date(text: str, ref_dt: datetime | None = None) -> str | None:
    """Extract an OOO return date from reply text and normalize as YYYY-MM-DD."""
    raw = text or ""
    ref = (ref_dt or utc_now()).date()

    # 1. ISO YYYY-MM-DD
    iso_m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", raw)
    if iso_m:
        try:
            d = date(int(iso_m.group(1)), int(iso_m.group(2)), int(iso_m.group(3)))
            return d.isoformat()
        except ValueError:
            pass

    # 2. Month Name DD(, YYYY)? e.g. "Dec 12", "December 12, 2026"
    m1 = re.search(
        r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(20\d{2}))?\b",
        raw,
        flags=re.I,
    )
    if m1:
        month = MONTH_MAP[m1.group(1).lower()]
        day = int(m1.group(2))
        if m1.group(3):
            try:
                return date(int(m1.group(3)), month, day).isoformat()
            except ValueError:
                pass
        inferred = _infer_year(month, day, ref)
        if inferred:
            return inferred.isoformat()

    # 3. DD Month Name (YYYY)? e.g. "12 Dec", "12 December 2026"
    m2 = re.search(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
        r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|"
        r"jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
        r"(?:,?\s*(20\d{2}))?\b",
        raw,
        flags=re.I,
    )
    if m2:
        day = int(m2.group(1))
        month = MONTH_MAP[m2.group(2).lower()]
        if m2.group(3):
            try:
                return date(int(m2.group(3)), month, day).isoformat()
            except ValueError:
                pass
        inferred = _infer_year(month, day, ref)
        if inferred:
            return inferred.isoformat()

    # 4. Numeric MM/DD(/YYYY)? or DD/MM/YYYY
    m3 = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b", raw)
    if m3:
        a, b = int(m3.group(1)), int(m3.group(2))
        year = int(m3.group(3)) if m3.group(3) else ref.year
        month, day = (b, a) if a > 12 else (a, b)
        try:
            return date(year, month, day).isoformat()
        except ValueError:
            pass

    return None


def _ensure_booking_link_in_reply(text: str, booking_link: str) -> str:
    clean_link = (booking_link or "").strip()
    clean_text = (text or "").strip()
    if not clean_link or not clean_text or clean_link in clean_text:
        return clean_text
    return f"{clean_text}\n\nYou can pick a convenient time here: {clean_link}"


def _fallback_classify_and_draft(
    text: str, reply_log: ReplyLog, lead: Lead | None, settings: dict
) -> dict:
    contact = lead.display_contact_name if lead else "there"
    sender_name = settings.get("sender_name") or "Alex"
    booking_link = (settings.get("booking_link") or "").strip()
    offer = settings.get("user_offer") or "custom automation workflows"

    if reply_log.is_opt_out:
        return {
            "intent": "Not Interested",
            "ooo_return_date": None,
            "referral_email": None,
            "suggested_reply": "",
        }

    if _looks_like_ooo(text):
        return {
            "intent": "Out of Office",
            "ooo_return_date": parse_ooo_return_date(text),
            "referral_email": None,
            "suggested_reply": "",
        }

    lower = text.lower()
    if any(h in lower for h in REFERRAL_HINTS):
        return {
            "intent": "Wrong Person/Referral",
            "ooo_return_date": None,
            "referral_email": None,
            "suggested_reply": (
                f"Hi {contact},\n\n"
                "Thanks so much for pointing me in the right direction—really appreciate it!\n\n"
                f"Best,\n{sender_name}"
            ),
        }

    if any(h in lower for h in PRICING_HINTS):
        draft = (
            f"Hi {contact},\n\n"
            f"Happy to share specifics—{offer} Typically I scope an initial workflow in a quick 10-minute chat so numbers fit your exact setup."
        )
        draft = _ensure_booking_link_in_reply(draft, booking_link)
        draft += f"\n\nBest,\n{sender_name}"
        return {
            "intent": "Pricing/Info Question",
            "ooo_return_date": None,
            "referral_email": None,
            "suggested_reply": draft,
        }

    draft = (
        f"Hi {contact},\n\n"
        "Great to hear from you! Would love to walk through a quick breakdown for your team this week."
    )
    draft = _ensure_booking_link_in_reply(draft, booking_link)
    draft += f"\n\nBest,\n{sender_name}"
    return {
        "intent": "Interested",
        "ooo_return_date": None,
        "referral_email": None,
        "suggested_reply": draft,
    }


def classify_and_draft_reply(reply_log: ReplyLog, lead: Lead | None) -> dict:
    """
    Classify an inbound cold-email reply into a structured intent and generate a tailored
    follow-up reply (or OOO return date) using Gemini/OpenAI with deterministic fallback.
    """
    settings = get_all_settings()
    full_text = f"{reply_log.subject or ''}\n{reply_log.full_body or reply_log.snippet or ''}".strip()
    if reply_log.is_opt_out:
        return {
            "intent": "Not Interested",
            "ooo_return_date": None,
            "referral_email": None,
            "suggested_reply": "",
        }

    fallback = _fallback_classify_and_draft(full_text, reply_log, lead, settings)
    if not is_llm_configured():
        return fallback

    sender_name = settings.get("sender_name") or "Alex"
    booking_link = (settings.get("booking_link") or "").strip()
    user_offer = settings.get("user_offer") or ""
    company = lead.business_name if lead else reply_log.from_email
    contact = lead.display_contact_name if lead else "there"

    system_prompt = (
        "You classify B2B cold-email replies and write concise, warm replies under 75 words. "
        "Return strictly valid JSON with keys: intent, ooo_return_date, referral_email, suggested_reply. "
        "Allowed values for intent: Interested, Pricing/Info Question, Out of Office, Wrong Person/Referral, Not Interested. "
        "For ooo_return_date, return YYYY-MM-DD if Out of Office mentions a date, otherwise null."
    )

    user_prompt = f"""
CURRENT UTC DATE: {utc_now().strftime('%Y-%m-%d')}
SENDER: {sender_name} | OFFER: {user_offer}
BOOKING LINK: {booking_link or 'None configured'}
PROSPECT: {contact} at {company} ({reply_log.from_email})
REPLY SUBJECT: {reply_log.subject or ''}
REPLY TEXT:
{(reply_log.full_body or reply_log.snippet or '')[:2000]}

RULES:
- If Out of Office / automatic reply -> intent="Out of Office", extract ooo_return_date (YYYY-MM-DD) if present, suggested_reply="".
- If Interested -> intent="Interested", write a warm 2-3 sentence reply; include BOOKING LINK if configured.
- If asking about pricing, timeline, examples -> intent="Pricing/Info Question", answer concisely and include BOOKING LINK if configured.
- If Wrong Person / referral -> intent="Wrong Person/Referral", extract referral_email if present, write a polite thank-you note.
- If Not Interested / unsubscribe -> intent="Not Interested", suggested_reply="".
"""
    try:
        res = LLMService.generate_json(system_prompt, user_prompt, temperature=0.3)
    except Exception as exc:
        logger.warning("Reply Brain LLM fallback triggered: %s", exc)
        return fallback

    intent = (res.get("intent") or "").strip()
    if intent not in VALID_INTENTS:
        intent = fallback["intent"]

    ooo_date = res.get("ooo_return_date")
    if isinstance(ooo_date, str):
        ooo_date = ooo_date.strip()
        if not re.match(r"^20\d{2}-\d{2}-\d{2}$", ooo_date):
            ooo_date = parse_ooo_return_date(ooo_date) or None
    else:
        ooo_date = None

    if intent == "Out of Office" and not ooo_date:
        ooo_date = parse_ooo_return_date(full_text)

    suggested = (res.get("suggested_reply") or "").strip()
    if intent == "Out of Office" or intent == "Not Interested":
        suggested = ""
    elif not suggested:
        suggested = fallback["suggested_reply"]
    elif intent in ("Interested", "Pricing/Info Question"):
        suggested = _ensure_booking_link_in_reply(suggested, booking_link)

    return {
        "intent": intent,
        "ooo_return_date": ooo_date,
        "referral_email": (res.get("referral_email") or "").strip() or None,
        "suggested_reply": suggested,
    }


def reschedule_ooo_followup(
    lead: Lead, email_log: EmailLog | None, return_date_str: str | None
) -> datetime:
    """Reschedule a lead's next follow-up 2 days after their OOO return date."""
    now = utc_now()
    today = now.date()
    parsed_date: date | None = None
    if return_date_str:
        try:
            parsed_date = datetime.strptime(return_date_str.strip(), "%Y-%m-%d").date()
        except ValueError:
            parsed_date = None

    if parsed_date:
        resume_date = parsed_date + timedelta(days=2)
        if resume_date <= today:
            resume_date = today + timedelta(days=3)
    else:
        resume_date = today + timedelta(days=7)

    target_dt = datetime(resume_date.year, resume_date.month, resume_date.day, 9, 30, 0)
    lead.status = "in_campaign"

    pending = (
        EmailLog.query.filter(
            EmailLog.lead_id == lead.id,
            EmailLog.status.in_(["queued", "draft"]),
        )
        .order_by(EmailLog.step_number.asc(), EmailLog.id.asc())
        .first()
    )
    if pending:
        pending.status = "queued"
        if pending.draft_status not in ("approved", "not_needed"):
            pending.draft_status = "approved"
        pending.scheduled_for = target_dt
        pending.error_message = f"OOO auto-rescheduled to {resume_date.isoformat()}"
    else:
        campaign = (
            db.session.get(Campaign, email_log.campaign_id)
            if email_log and email_log.campaign_id
            else Campaign.query.filter_by(status="active").order_by(Campaign.id.asc()).first()
        )
        if campaign:
            sender_name = get_setting("sender_name") or "Alex"
            orig_subject = (
                email_log.active_subject()
                if email_log and email_log.active_subject()
                else f"quick question for {lead.business_name}"
            )
            subject = orig_subject if orig_subject.lower().startswith("re:") else f"Re: {orig_subject}"
            follow = EmailLog(
                campaign_id=campaign.id,
                lead_id=lead.id,
                step_number=min(3, (email_log.step_number + 1) if email_log else 2),
                ab_variant=email_log.ab_variant if email_log else "A",
                subject=subject[:500],
                body=(
                    f"Hi {lead.display_contact_name},\n\n"
                    f"Hope you had a great break! Following up now that you're back in the office—"
                    f"open to a quick 10-minute chat this week?\n\n"
                    f"Best,\n{sender_name}"
                ),
                draft_status="approved",
                status="queued",
                thread_message_id=(
                    (email_log.thread_message_id or email_log.message_id)
                    if email_log
                    else None
                ),
                scheduled_for=target_dt,
            )
            db.session.add(follow)

    db.session.commit()
    log_activity(
        "reply",
        f"OOO reply from {lead.email}: auto-rescheduled follow-up to {target_dt.strftime('%Y-%m-%d %H:%M UTC')}.",
        "info",
    )
    return target_dt


def send_ai_reply(
    reply_log: ReplyLog,
    mode: str = "ai_draft",
    custom_body: str | None = None,
) -> tuple[bool, str]:
    """Send an AI-drafted or booking-link threaded email reply to an inbound lead."""
    booking_link = get_setting("booking_link").strip()
    sender_name = get_setting("sender_name") or "Alex"
    contact = reply_log.lead.display_contact_name if reply_log.lead else "there"

    if custom_body and custom_body.strip():
        body = custom_body.strip()
    elif mode == "booking_link":
        if not booking_link and not (reply_log.ai_reply_draft or "").strip():
            return False, "Set your Calendly / Cal.com Booking Link in Settings first."
        if booking_link:
            body = (
                f"Hi {contact},\n\n"
                f"Great connecting! You can book a quick 15-minute call directly at a time that works best for you:\n"
                f"{booking_link}\n\n"
                f"Looking forward to speaking,\n{sender_name}"
            )
        else:
            body = (reply_log.ai_reply_draft or "").strip()
    else:
        body = (reply_log.ai_reply_draft or "").strip()
        if not body:
            fallback = classify_and_draft_reply(reply_log, reply_log.lead)
            body = (fallback.get("suggested_reply") or "").strip()

    if not body:
        return False, "No reply text available to send."

    sender = get_available_sender(preferred_sender_id=reply_log.sender_account_id)
    if not sender:
        return False, "No active sender account with remaining daily capacity."

    orig_subj = (reply_log.subject or "Following up").strip()
    subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
    thread_id = reply_log.message_id or None
    reply_bcc = (get_setting("reply_bcc_email") or "").strip() or None

    send_kwargs = dict(
        sender=sender,
        to_email=reply_log.from_email,
        to_name=reply_log.lead.display_contact_name if reply_log.lead else "",
        subject=subject[:180],
        body=body,
        plain_text_mode=True,
        in_reply_to=thread_id,
        references=thread_id,
    )
    if reply_bcc:
        send_kwargs["bcc"] = reply_bcc
    ok, _msg_id, err, _ = send_with_sender(**send_kwargs)
    if not ok:
        log_activity(
            "reply",
            f"Failed sending AI reply to {reply_log.from_email}: {err}",
            "error",
        )
        return False, err or "Email delivery failed."

    reply_log.ai_reply_sent = True
    reply_log.ai_reply_draft = body
    if mode == "booking_link" or (booking_link and booking_link in body):
        reply_log.crm_status = "Call Booked"
    elif reply_log.crm_status == "New":
        reply_log.crm_status = "Interested"
    sender.sent_today = (sender.sent_today or 0) + 1
    db.session.commit()

    log_activity(
        "reply",
        f"Sent AI reply ({mode}) to {reply_log.from_email} via {sender.email}.",
        "success",
    )
    return True, f"Sent reply to {reply_log.from_email} via {sender.email}."
