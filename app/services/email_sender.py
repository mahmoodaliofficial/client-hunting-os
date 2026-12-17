import html
import logging
import smtplib
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

import httpx

from app.models import SenderAccount, db, utc_today
from app.services.settings_service import get_setting
from app.services.utils import extract_email_domain

logger = logging.getLogger(__name__)


def build_message_id(sender_email: str) -> str:
    domain = extract_email_domain(sender_email) or "localhost"
    return make_msgid(domain=domain)


def _body_to_simple_html(plain_body: str) -> str:
    escaped = html.escape(plain_body or "")
    paragraphs = [
        f"<p>{p.replace(chr(10), '<br>')}</p>"
        for p in escaped.split("\n\n")
        if p.strip()
    ]
    return "\n".join(paragraphs) if paragraphs else f"<p>{escaped}</p>"


def send_email_via_brevo(
    sender: SenderAccount,
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    plain_text_mode: bool = True,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
    bcc: str | None = None,
) -> tuple[bool, str, str | None, bool]:
    """
    Send via Brevo Transactional Email API v3.
    Returns (success, message_id, error_message, is_hard_bounce).
    """
    api_key = (sender.brevo_api_key or "").strip() or get_setting("brevo_api_key").strip()
    if not api_key:
        return False, "", "Brevo API key is missing.", False

    msg_id = message_id or build_message_id(sender.email)
    headers = {"Message-ID": msg_id}
    if in_reply_to:
        headers["In-Reply-To"] = in_reply_to
        headers["References"] = references or in_reply_to

    payload: dict = {
        "sender": {"name": sender.name or sender.email, "email": sender.email},
        "to": [{"email": to_email, "name": to_name or to_email}],
        "subject": subject,
        "textContent": body,
        "headers": headers,
    }
    clean_bcc = (bcc or "").strip()
    if clean_bcc and clean_bcc.lower() not in {
        (to_email or "").strip().lower(),
        (sender.email or "").strip().lower(),
    }:
        payload["bcc"] = [{"email": clean_bcc}]
    if not plain_text_mode:
        payload["htmlContent"] = _body_to_simple_html(body)

    try:
        with httpx.Client(timeout=20.0) as client:
            resp = client.post(
                "https://api.brevo.com/v3/smtp/email",
                headers={
                    "api-key": api_key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=payload,
            )
        if resp.status_code in (200, 201, 202):
            data = resp.json() if resp.text else {}
            returned_id = data.get("messageId") or msg_id
            return True, returned_id, None, False

        err_txt = f"Brevo HTTP {resp.status_code}: {resp.text[:250]}"
        is_bounce = resp.status_code == 400 and "invalid" in resp.text.lower()
        return False, msg_id, err_txt, is_bounce
    except Exception as exc:
        return False, msg_id, str(exc)[:300], False


def send_email_via_smtp(
    sender: SenderAccount,
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    plain_text_mode: bool = True,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
    bcc: str | None = None,
) -> tuple[bool, str, str | None, bool]:
    """
    Send via Custom SMTP with STARTTLS or SSL.
    Returns (success, message_id, error_message, is_hard_bounce).
    """
    if not sender.smtp_host:
        return False, "", "SMTP host is not configured.", False

    msg_id = message_id or build_message_id(sender.email)
    msg = EmailMessage()
    msg["From"] = formataddr((sender.name or "", sender.email))
    msg["To"] = formataddr((to_name or "", to_email)) if to_name else to_email
    clean_bcc = (bcc or "").strip()
    if clean_bcc and clean_bcc.lower() not in {
        (to_email or "").strip().lower(),
        (sender.email or "").strip().lower(),
    }:
        msg["Bcc"] = clean_bcc
    msg["Subject"] = subject
    msg["Date"] = formatdate(localtime=False)
    msg["Message-ID"] = msg_id
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = references or in_reply_to

    msg.set_content(body or "", subtype="plain", charset="utf-8")
    if not plain_text_mode:
        msg.add_alternative(_body_to_simple_html(body or ""), subtype="html")

    smtp_user = (sender.smtp_username or sender.email or "").strip()
    smtp_pass = sender.smtp_password or ""

    try:
        if sender.smtp_use_ssl:
            with smtplib.SMTP_SSL(sender.smtp_host, int(sender.smtp_port or 465), timeout=20) as server:
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        else:
            with smtplib.SMTP(sender.smtp_host, int(sender.smtp_port or 587), timeout=20) as server:
                server.ehlo()
                if sender.smtp_use_tls:
                    server.starttls()
                    server.ehlo()
                if smtp_user and smtp_pass:
                    server.login(smtp_user, smtp_pass)
                server.send_message(msg)
        return True, msg_id, None, False
    except smtplib.SMTPRecipientsRefused as exc:
        return False, msg_id, f"Recipient refused: {exc}", True
    except smtplib.SMTPDataError as exc:
        code = getattr(exc, "smtp_code", 0)
        is_hard_bounce = str(code).startswith("5")
        return False, msg_id, f"SMTP data error {code}: {exc.smtp_error}", is_hard_bounce
    except Exception as exc:
        return False, msg_id, str(exc)[:300], False


def send_with_sender(
    sender: SenderAccount,
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    plain_text_mode: bool = True,
    in_reply_to: str | None = None,
    references: str | None = None,
    message_id: str | None = None,
    bcc: str | None = None,
) -> tuple[bool, str, str | None, bool]:
    if (sender.provider or "smtp").lower() == "brevo":
        return send_email_via_brevo(
            sender=sender,
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            body=body,
            plain_text_mode=plain_text_mode,
            in_reply_to=in_reply_to,
            references=references,
            message_id=message_id,
            bcc=bcc,
        )
    return send_email_via_smtp(
        sender=sender,
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        body=body,
        plain_text_mode=plain_text_mode,
        in_reply_to=in_reply_to,
        references=references,
        message_id=message_id,
        bcc=bcc,
    )


def test_sender_connection(sender: SenderAccount) -> tuple[bool, str]:
    provider = (sender.provider or "smtp").lower()
    notes: list[str] = []

    if provider == "brevo":
        api_key = (sender.brevo_api_key or "").strip() or get_setting("brevo_api_key").strip()
        if not api_key:
            return False, "Brevo API key is missing."
        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(
                    "https://api.brevo.com/v3/account",
                    headers={"api-key": api_key, "Accept": "application/json"},
                )
            if resp.status_code >= 400:
                return False, f"Brevo auth failed (HTTP {resp.status_code})."
            acct_email = resp.json().get("email", "")
            notes.append(f"Brevo API OK ({acct_email})")
        except Exception as exc:
            return False, f"Brevo connection error: {exc}"
    else:
        if not sender.smtp_host:
            return False, "SMTP host is missing."
        smtp_user = (sender.smtp_username or sender.email or "").strip()
        smtp_pass = sender.smtp_password or ""
        try:
            if sender.smtp_use_ssl:
                with smtplib.SMTP_SSL(sender.smtp_host, int(sender.smtp_port or 465), timeout=15) as server:
                    if smtp_user and smtp_pass:
                        server.login(smtp_user, smtp_pass)
            else:
                with smtplib.SMTP(sender.smtp_host, int(sender.smtp_port or 587), timeout=15) as server:
                    server.ehlo()
                    if sender.smtp_use_tls:
                        server.starttls()
                        server.ehlo()
                    if smtp_user and smtp_pass:
                        server.login(smtp_user, smtp_pass)
            notes.append("SMTP auth OK")
        except Exception as exc:
            return False, f"SMTP error: {exc}"

    # Optionally verify IMAP if configured
    if sender.imap_host:
        import imaplib

        imap_user = (sender.imap_username or sender.email or "").strip()
        imap_pass = sender.imap_password or ""
        try:
            if sender.imap_use_ssl:
                with imaplib.IMAP4_SSL(sender.imap_host, int(sender.imap_port or 993)) as imap:
                    imap.login(imap_user, imap_pass)
            else:
                with imaplib.IMAP4(sender.imap_host, int(sender.imap_port or 143)) as imap:
                    imap.starttls()
                    imap.login(imap_user, imap_pass)
            notes.append("IMAP auth OK")
        except Exception as exc:
            return False, f"{' | '.join(notes)} | IMAP error: {exc}"

    return True, " | ".join(notes)


def get_available_sender(preferred_sender_id: int | None = None) -> SenderAccount | None:
    """Return an active SenderAccount with remaining daily quota, resetting stale day counters."""
    today = utc_today()
    senders = SenderAccount.query.filter_by(is_active=True).order_by(SenderAccount.id.asc()).all()
    changed = False
    for sender in senders:
        if sender.last_reset_date != today:
            sender.sent_today = 0
            sender.last_reset_date = today
            changed = True
    if changed:
        db.session.commit()

    if preferred_sender_id:
        for sender in senders:
            if sender.id == preferred_sender_id and sender.effective_sent_today() < (sender.daily_limit or 0):
                return sender

    for sender in senders:
        if sender.effective_sent_today() < (sender.daily_limit or 0):
            return sender
    return None
