import email
import imaplib
import logging
import re
from datetime import timedelta
from email.policy import default as email_policy
from email.utils import parseaddr

import httpx
from bs4 import BeautifulSoup
from flask import current_app

from app.models import (
    Campaign,
    EmailLog,
    Lead,
    ReplyLog,
    SenderAccount,
    SuppressionList,
    db,
    utc_now,
)
from app.services.activity_service import log_activity
from app.services.campaign_engine import check_and_enforce_bounce_protection
from app.services.email_verifier import (
    FREE_WEBMAIL_DOMAINS,
    is_institutional_domain,
    is_non_client_email,
    is_placeholder_email,
    is_platform_giant_domain,
)
from app.services.reply_brain import (
    classify_and_draft_reply,
    reschedule_ooo_followup,
    send_ai_reply,
)
from app.services.settings_service import get_bool_setting, get_setting
from app.services.telegram_service import notify_email_reply
from app.services.utils import clean_whitespace, extract_email_domain

logger = logging.getLogger(__name__)

OPT_OUT_PHRASES = (
    "unsubscribe",
    "stop emailing",
    "stop messaging",
    "stop soliciting",
    "please stop",
    "remove me",
    "remove my email",
    "take me off",
    "not interested",
    "no longer interested",
    "opt out",
    "opt-out",
    "do not contact",
    "don't contact",
    "leave me alone",
)

BOUNCE_SENDERS = ("mailer-daemon", "postmaster", "mail-daemon", "noreply-dmarc")
BOUNCE_SUBJECT_HINTS = (
    "delivery status notification",
    "undeliverable",
    "mail delivery failed",
    "returned mail",
    "delivery failure",
    "failure notice",
    "undelivered mail",
    "550 ",
    "address not found",
)


def detect_opt_out(text: str) -> bool:
    lower = f" {(text or '').lower()} "
    if any(phrase in lower for phrase in OPT_OUT_PHRASES):
        return True
    # Standalone "stop" or "remove" line/sentence
    if re.search(r"^\s*(stop|remove|unsubscribe)\s*[.!]*\s*$", lower, re.M):
        return True
    return False


def add_to_suppression(
    value: str,
    entry_type: str = "email",
    reason: str = "",
    source: str = "auto_opt_out",
) -> None:
    clean = (value or "").strip().lower()
    if not clean:
        return
    existing = SuppressionList.query.filter_by(value=clean).first()
    if existing:
        return
    db.session.add(
        SuppressionList(
            value=clean[:255],
            entry_type=entry_type,
            reason=reason[:255],
            source=source[:50],
        )
    )


def cancel_pending_sequence(lead_id: int, reason: str = "stopped") -> int:
    pending = EmailLog.query.filter(
        EmailLog.lead_id == lead_id,
        EmailLog.status.in_(["draft", "queued"]),
    ).all()
    count = 0
    for log in pending:
        log.status = "cancelled"
        log.error_message = f"Sequence auto-stopped: {reason}"
        count += 1
    return count


def _find_matching_email_log(
    in_reply_to: str | None,
    references: str | None,
    from_email: str | None,
) -> tuple[EmailLog | None, Lead | None]:
    candidate_ids: list[str] = []
    for raw_hdr in (in_reply_to or "", references or ""):
        for token in raw_hdr.split():
            tok = token.strip()
            if tok:
                candidate_ids.append(tok)

    if candidate_ids:
        matched_log = (
            EmailLog.query.filter(
                (EmailLog.message_id.in_(candidate_ids))
                | (EmailLog.thread_message_id.in_(candidate_ids))
            )
            .order_by(EmailLog.sent_at.desc())
            .first()
        )
        if matched_log:
            return matched_log, matched_log.lead

    clean_from = (from_email or "").strip().lower()
    if clean_from:
        lead = Lead.query.filter(db.func.lower(Lead.email) == clean_from).first()
        if not lead:
            domain = extract_email_domain(clean_from)
            if (
                domain
                and domain not in FREE_WEBMAIL_DOMAINS
                and not is_platform_giant_domain(domain)
                and not is_institutional_domain(domain)
            ):
                lead = (
                    Lead.query.filter(db.func.lower(Lead.domain) == domain)
                    .order_by(
                        db.case(
                            (Lead.status.in_(["in_campaign", "replied"]), 0),
                            else_=1,
                        ),
                        Lead.updated_at.desc(),
                    )
                    .first()
                )
        if lead:
            last_log = (
                EmailLog.query.filter_by(lead_id=lead.id, status="sent")
                .order_by(EmailLog.sent_at.desc())
                .first()
            )
            return last_log, lead

    return None, None


def handle_detected_reply(
    from_email: str,
    subject: str,
    body: str,
    message_id: str | None = None,
    in_reply_to: str | None = None,
    references: str | None = None,
    sender_account_id: int | None = None,
    received_at=None,
) -> ReplyLog | None:
    clean_from = (from_email or "").strip().lower()
    if not clean_from:
        return None
    if is_non_client_email(clean_from)[0] or is_placeholder_email(clean_from):
        return None

    if message_id:
        dup = ReplyLog.query.filter_by(message_id=message_id).first()
        if dup:
            return None

    email_log, lead = _find_matching_email_log(in_reply_to, references, clean_from)
    if not lead and not email_log:
        # Ignore unrelated inbox chatter unless it matches a known lead or outreach thread
        return None

    is_opt_out = detect_opt_out(f"{subject}\n{body}")
    snippet = clean_whitespace(body)[:400]

    reply = ReplyLog(
        lead_id=lead.id if lead else None,
        campaign_id=email_log.campaign_id if email_log else None,
        email_log_id=email_log.id if email_log else None,
        sender_account_id=sender_account_id,
        from_email=clean_from,
        subject=(subject or "")[:500],
        snippet=snippet,
        full_body=(body or "")[:15000],
        message_id=(message_id or "")[:255] or None,
        in_reply_to=(in_reply_to or "")[:255] or None,
        is_opt_out=is_opt_out,
        crm_status="Not Interested" if is_opt_out else "New",
        received_at=received_at or utc_now(),
    )

    brain = classify_and_draft_reply(reply, lead)
    ai_intent = "Not Interested" if is_opt_out else brain["intent"]
    reply.ai_intent = ai_intent
    reply.ai_reply_draft = brain.get("suggested_reply") or None
    reply.ooo_return_date = brain.get("ooo_return_date")
    db.session.add(reply)

    cancelled_count = 0
    if is_opt_out or ai_intent == "Not Interested":
        reply.crm_status = "Not Interested"
        if lead:
            cancelled_count = cancel_pending_sequence(
                lead.id, reason="opt_out" if is_opt_out else "not_interested_reply"
            )
            if is_opt_out:
                lead.status = "unsubscribed"
                add_to_suppression(
                    clean_from,
                    entry_type="email",
                    reason="Auto opt-out reply detected",
                    source="auto_opt_out",
                )
                if lead.email and lead.email.strip().lower() != clean_from:
                    add_to_suppression(
                        lead.email,
                        entry_type="email",
                        reason="Auto opt-out reply detected (same company)",
                        source="auto_opt_out",
                    )
                domain = extract_email_domain(clean_from)
                if domain and domain not in FREE_WEBMAIL_DOMAINS:
                    add_to_suppression(
                        domain,
                        entry_type="domain",
                        reason="Company opt-out reply detected",
                        source="auto_opt_out",
                    )
                    for peer in Lead.query.filter(
                        db.func.lower(Lead.domain) == domain,
                        Lead.id != lead.id,
                    ).all():
                        cancelled_count += cancel_pending_sequence(
                            peer.id, reason="domain_opt_out"
                        )
                        if peer.status in ("new", "in_campaign"):
                            peer.status = "unsubscribed"
            else:
                lead.status = "replied"
        db.session.commit()
    elif ai_intent == "Out of Office":
        db.session.commit()
        if lead:
            reschedule_ooo_followup(lead, email_log, reply.ooo_return_date)
    else:
        if ai_intent == "Interested":
            reply.crm_status = "Interested"
        if lead:
            cancelled_count = cancel_pending_sequence(
                lead.id, reason="reply_received"
            )
            lead.status = "replied"
        db.session.commit()

    campaign_name = ""
    if email_log and email_log.campaign_id:
        camp = db.session.get(Campaign, email_log.campaign_id)
        campaign_name = camp.name if camp else ""

    if (
        ai_intent in ("Interested", "Pricing/Info Question")
        and not is_opt_out
        and get_bool_setting("auto_send_booking_reply", False)
        and reply.ai_reply_draft
    ):
        send_ai_reply(reply, mode="ai_draft")

    log_activity(
        "reply",
        f"{'Opt-out' if is_opt_out else ai_intent} reply from {clean_from} "
        f"(cancelled {cancelled_count} queued follow-ups).",
        "warning" if is_opt_out else "success",
    )
    notify_email_reply(lead, campaign_name, reply)
    return reply


def handle_detected_bounce(
    recipient_email: str | None,
    in_reply_to: str | None = None,
    references: str | None = None,
    reason: str = "hard_bounce",
    source: str = "imap_dsn",
) -> bool:
    email_log, lead = _find_matching_email_log(in_reply_to, references, recipient_email)
    if not email_log and not lead:
        return False

    already_bounced = (
        (email_log is None or email_log.status == "bounced")
        and (lead is None or lead.status == "bounced")
    )
    if already_bounced:
        return False

    affected_campaign_ids: set[int] = set()
    if email_log:
        email_log.status = "bounced"
        email_log.error_message = reason[:500]
        if email_log.campaign_id:
            affected_campaign_ids.add(email_log.campaign_id)

    if lead:
        lead.status = "bounced"
        lead.verification_status = "invalid"
        lead.verification_reason = "bounced"
        cancel_pending_sequence(lead.id, reason="bounced")
        if lead.email:
            add_to_suppression(
                lead.email,
                entry_type="email",
                reason=f"Bounced ({reason[:120]})",
                source=source,
            )

    db.session.commit()
    for cid in affected_campaign_ids:
        check_and_enforce_bounce_protection(cid)

    target = recipient_email or (lead.email if lead else "unknown")
    log_activity("reply", f"Bounce detected for {target} ({source}).", "warning")
    return True


def _extract_email_body(msg) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    if msg.is_multipart():
        for part in msg.walk():
            ctype = (part.get_content_type() or "").lower()
            disp = str(part.get("Content-Disposition") or "").lower()
            if "attachment" in disp:
                continue
            try:
                content = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True)
                content = payload.decode("utf-8", errors="replace") if payload else ""
            if not isinstance(content, str):
                continue
            if ctype == "text/plain":
                plain_parts.append(content)
            elif ctype == "text/html":
                html_parts.append(content)
    else:
        try:
            content = msg.get_content()
        except Exception:
            payload = msg.get_payload(decode=True)
            content = payload.decode("utf-8", errors="replace") if payload else ""
        if isinstance(content, str):
            if (msg.get_content_type() or "").lower() == "text/html":
                html_parts.append(content)
            else:
                plain_parts.append(content)

    if plain_parts:
        return "\n".join(plain_parts).strip()
    if html_parts:
        soup = BeautifulSoup("\n".join(html_parts), "html.parser")
        return soup.get_text("\n", strip=True)
    return ""


def _extract_bounced_recipient(msg, body: str) -> str | None:
    # Check standard DSN Final-Recipient / Original-Recipient
    for part in msg.walk():
        for hdr in ("Final-Recipient", "Original-Recipient", "X-Failed-Recipients"):
            val = part.get(hdr)
            if val:
                m = re.search(r"([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})", str(val))
                if m:
                    return m.group(1).lower()

    # Fallback regex inside DSN text
    for pattern in (
        r"(?:Final-Recipient|Original-Recipient|Failed recipient|could not be delivered to)[:\s;rfc822]*([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})",
        r"<([a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,})>.*?(?:550|undeliverable|unknown|rejected|failed)",
    ):
        m = re.search(pattern, body or "", flags=re.I | re.S)
        if m:
            return m.group(1).lower()
    return None


def poll_imap_account(sender: SenderAccount) -> dict:
    if not sender.imap_host or not sender.imap_password:
        return {"replies": 0, "bounces": 0, "skipped": True}

    imap_user = (sender.imap_username or sender.email or "").strip()
    own_sender_emails = {
        s.email.strip().lower() for s in SenderAccount.query.all() if s.email
    }
    since_dt = (sender.last_imap_check_at or utc_now()) - timedelta(days=2)
    since_str = since_dt.strftime("%d-%b-%Y")

    replies_found = 0
    bounces_found = 0

    conn = None
    try:
        if sender.imap_use_ssl:
            conn = imaplib.IMAP4_SSL(sender.imap_host, int(sender.imap_port or 993))
        else:
            conn = imaplib.IMAP4(sender.imap_host, int(sender.imap_port or 143))
            conn.starttls()

        conn.login(imap_user, sender.imap_password)
        conn.select("INBOX", readonly=True)

        typ, data = conn.search(None, f'(SINCE "{since_str}")')
        if typ == "OK" and data and data[0]:
            msg_nums = data[0].split()[-100:]  # cap per poll for low RAM
            for num in msg_nums:
                ftyp, msg_data = conn.fetch(num, "(RFC822)")
                if ftyp != "OK" or not msg_data:
                    continue
                raw_bytes = None
                for item in msg_data:
                    if isinstance(item, tuple) and len(item) >= 2:
                        raw_bytes = item[1]
                        break
                if not raw_bytes:
                    continue

                msg = email.message_from_bytes(raw_bytes, policy=email_policy)
                _, from_addr = parseaddr(str(msg.get("From") or ""))
                from_addr = from_addr.strip().lower()
                if (
                    not from_addr
                    or from_addr == sender.email.lower()
                    or from_addr in own_sender_emails
                ):
                    continue

                subject = str(msg.get("Subject") or "")
                message_id = str(msg.get("Message-ID") or "").strip()
                in_reply_to = str(msg.get("In-Reply-To") or "").strip()
                references = str(msg.get("References") or "").strip()
                body = _extract_email_body(msg)

                is_bounce = any(b in from_addr for b in BOUNCE_SENDERS) or any(
                    h in subject.lower() for h in BOUNCE_SUBJECT_HINTS
                )

                if is_bounce:
                    failed_rcpt = _extract_bounced_recipient(msg, body)
                    if handle_detected_bounce(
                        recipient_email=failed_rcpt,
                        in_reply_to=in_reply_to,
                        references=references,
                        reason=subject or "IMAP DSN Bounce",
                        source="imap_dsn",
                    ):
                        bounces_found += 1
                else:
                    reply = handle_detected_reply(
                        from_email=from_addr,
                        subject=subject,
                        body=body,
                        message_id=message_id,
                        in_reply_to=in_reply_to,
                        references=references,
                        sender_account_id=sender.id,
                    )
                    if reply:
                        replies_found += 1

        sender.last_imap_check_at = utc_now()
        db.session.commit()
    finally:
        if conn is not None:
            try:
                conn.logout()
            except Exception:
                pass

    return {"replies": replies_found, "bounces": bounces_found, "skipped": False}


def sync_brevo_bounce_events() -> int:
    """Sync hard/soft bounces and unsubscribes ONLY for our known outreach leads/logs."""
    try:
        if current_app.config.get("TESTING", False):
            return 0
    except RuntimeError:
        pass

    sender_brevo = (
        SenderAccount.query.filter(
            SenderAccount.is_active.is_(True),
            SenderAccount.brevo_api_key.isnot(None),
            SenderAccount.brevo_api_key != "",
        ).first()
    )
    api_key = (
        (sender_brevo.brevo_api_key or "").strip() if sender_brevo else ""
    ) or get_setting("brevo_api_key").strip()
    if not api_key:
        return 0

    processed = 0
    try:
        with httpx.Client(timeout=12.0) as client:
            resp = client.get(
                "https://api.brevo.com/v3/smtp/statistics/events",
                headers={"api-key": api_key, "Accept": "application/json"},
                params={"limit": 50, "days": 3},
            )
            if resp.status_code >= 400:
                return 0
            events = resp.json().get("events") or []
    except Exception:
        return 0

    for ev in events:
        if not isinstance(ev, dict):
            continue
        ev_type = (ev.get("event") or "").strip().lower()
        target_email = (ev.get("email") or "").strip().lower()
        msg_id = (ev.get("message-id") or ev.get("messageId") or "").strip()
        if not target_email and not msg_id:
            continue

        matched_log, matched_lead = _find_matching_email_log(msg_id, None, target_email)
        if not matched_log and not matched_lead:
            continue  # Ignore external apps sharing the same Brevo account

        if ev_type in ("hardbounce", "hard_bounce", "blocked", "invalid"):
            if matched_lead and matched_lead.status == "bounced":
                continue
            if handle_detected_bounce(
                recipient_email=target_email,
                in_reply_to=msg_id,
                reason=f"Brevo API {ev_type}: {ev.get('reason', '')}",
                source="brevo_sync",
            ):
                processed += 1
        elif ev_type == "unsubscribed" and matched_lead:
            if matched_lead.status == "unsubscribed":
                continue
            if target_email:
                add_to_suppression(
                    target_email,
                    entry_type="email",
                    reason="Brevo API unsubscribe event",
                    source="brevo_sync",
                )
            matched_lead.status = "unsubscribed"
            cancel_pending_sequence(matched_lead.id, reason="brevo_unsubscribe")
            db.session.commit()
            processed += 1

    return processed


def poll_all_imap_accounts() -> dict:
    accounts = SenderAccount.query.filter(
        SenderAccount.is_active.is_(True),
        SenderAccount.imap_host.isnot(None),
        SenderAccount.imap_host != "",
    ).all()
    total_replies = 0
    total_bounces = 0
    errors: list[str] = []

    for acct in accounts:
        try:
            res = poll_imap_account(acct)
            total_replies += res["replies"]
            total_bounces += res["bounces"]
        except Exception as exc:
            logger.warning("IMAP poll error for %s: %s", acct.email, exc)
            errors.append(f"{acct.email}: {exc}")

    try:
        total_bounces += sync_brevo_bounce_events()
    except Exception as exc:
        logger.debug("Brevo event sync skipped: %s", exc)

    return {
        "accounts_checked": len(accounts),
        "replies": total_replies,
        "bounces": total_bounces,
        "errors": errors,
    }


def process_brevo_webhook(payload: dict | list) -> dict:
    """Process Brevo transactional/inbound webhook events for bounces, opt-outs, and replies."""
    events = payload if isinstance(payload, list) else [payload]
    processed = 0

    for ev in events:
        if not isinstance(ev, dict):
            continue
        event_type = (ev.get("event") or ev.get("type") or "").strip().lower()
        target_email = (ev.get("email") or ev.get("recipient") or "").strip().lower()
        msg_id = (ev.get("message-id") or ev.get("messageId") or "").strip()

        if event_type in (
            "hard_bounce",
            "soft_bounce",
            "blocked",
            "invalid_email",
            "error",
            "spam",
            "complaint",
        ):
            handle_detected_bounce(
                recipient_email=target_email,
                in_reply_to=msg_id,
                reason=f"Brevo {event_type}: {ev.get('reason', '')}",
                source="brevo_webhook",
            )
            processed += 1
        elif event_type in ("unsubscribed", "unsubscribe"):
            if target_email:
                add_to_suppression(
                    target_email,
                    entry_type="email",
                    reason="Brevo unsubscribe event",
                    source="brevo_webhook",
                )
                lead = Lead.query.filter(db.func.lower(Lead.email) == target_email).first()
                if lead:
                    lead.status = "unsubscribed"
                    cancel_pending_sequence(lead.id, reason="brevo_unsubscribe")
                db.session.commit()
                processed += 1
        elif event_type in ("reply", "inbound"):
            sender_info = ev.get("Sender") or {}
            from_addr = (
                ev.get("from")
                or (sender_info.get("Address") if isinstance(sender_info, dict) else "")
                or target_email
            )
            subj = ev.get("Subject") or ev.get("subject") or ""
            body = ev.get("RawTextBody") or ev.get("text") or ev.get("body") or ""
            in_reply_to = ev.get("InReplyTo") or ev.get("in_reply_to") or msg_id
            handle_detected_reply(
                from_email=from_addr,
                subject=subj,
                body=body,
                message_id=ev.get("MessageId") or ev.get("message_id"),
                in_reply_to=in_reply_to,
            )
            processed += 1

    return {"processed": processed}
