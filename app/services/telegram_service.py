import html
import logging
import re
from datetime import timedelta

import httpx

from app.models import EmailLog, JobRadarLead, Lead, ReplyLog, ScrapeJob, utc_now
from app.services.activity_service import log_activity
from app.services.settings_service import get_setting

logger = logging.getLogger(__name__)


def _chunk_text(text: str, limit: int = 3900) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        split_at = remaining.rfind("\n", 0, limit)
        if split_at <= 0:
            split_at = limit
        chunks.append(remaining[:split_at])
        remaining = remaining[split_at:].lstrip("\n")
    return chunks


def send_telegram_message(
    text: str,
    parse_mode: str = "HTML",
    disable_web_page_preview: bool = True,
    reply_markup: dict | None = None,
) -> tuple[bool, str]:
    token = get_setting("telegram_bot_token").strip()
    chat_id = get_setting("telegram_chat_id").strip()
    if not token or not chat_id:
        return False, "Telegram bot token or chat ID is not configured."

    endpoint = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        with httpx.Client(timeout=15.0) as client:
            chunks = _chunk_text(text)
            for idx, chunk in enumerate(chunks):
                payload: dict = {
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": parse_mode,
                    "disable_web_page_preview": disable_web_page_preview,
                }
                if reply_markup and idx == len(chunks) - 1:
                    payload["reply_markup"] = reply_markup
                resp = client.post(endpoint, json=payload)
                if resp.status_code >= 400:
                    return False, f"Telegram API HTTP {resp.status_code}: {resp.text[:250]}"
                data = resp.json()
                if not data.get("ok"):
                    return False, f"Telegram API error: {data.get('description', 'unknown')}"
        return True, "Sent"
    except Exception as exc:
        logger.warning("Telegram delivery failed: %s", exc)
        return False, str(exc)


def answer_callback_query(callback_query_id: str, text: str = "") -> bool:
    token = get_setting("telegram_bot_token").strip()
    if not token or not callback_query_id:
        return False
    endpoint = f"https://api.telegram.org/bot{token}/answerCallbackQuery"
    try:
        with httpx.Client(timeout=10.0) as client:
            resp = client.post(
                endpoint,
                json={"callback_query_id": callback_query_id, "text": (text or "")[:180]},
            )
            return resp.status_code < 400
    except Exception as exc:
        logger.debug("answerCallbackQuery failed: %s", exc)
        return False


def send_whatsapp_message(text: str) -> tuple[bool, str]:
    """Send a WhatsApp message via CallMeBot API."""
    raw_phone = get_setting("whatsapp_phone").strip()
    api_key = get_setting("whatsapp_api_key").strip()
    phone = re.sub(r"\D", "", raw_phone)
    if not phone or not api_key:
        return False, "WhatsApp phone number or CallMeBot API key is not configured."

    endpoint = "https://api.callmebot.com/whatsapp.php"
    try:
        with httpx.Client(timeout=20.0) as client:
            for chunk in _chunk_text(text, limit=1200):
                resp = client.get(
                    endpoint,
                    params={"phone": phone, "text": chunk, "apikey": api_key},
                )
                body = (resp.text or "").strip()
                body_lower = body.lower()
                if resp.status_code >= 400:
                    return False, f"CallMeBot HTTP {resp.status_code}: {body[:200]}"
                if any(
                    err in body_lower
                    for err in ("apikey is invalid", "error:", "not allowed", "phone is not")
                ):
                    return False, f"CallMeBot error: {body[:200]}"
        return True, "Sent"
    except Exception as exc:
        logger.warning("WhatsApp CallMeBot delivery failed: %s", exc)
        return False, str(exc)


def send_ntfy_message(
    title: str,
    body: str,
    priority: str = "default",
    tags: str = "bell",
    click_url: str | None = None,
) -> tuple[bool, str]:
    """Send an instant push notification via ntfy.sh."""
    raw_topic = get_setting("ntfy_topic").strip()
    topic = (
        raw_topic.removeprefix("https://ntfy.sh/")
        .removeprefix("http://ntfy.sh/")
        .strip()
        .strip("/")
    )
    if not topic:
        return False, "ntfy.sh topic is not configured."

    ascii_title = (title or "Client-Hunting OS").encode("ascii", "ignore").decode("ascii").strip()
    if not ascii_title:
        ascii_title = "Client-Hunting OS"

    headers = {
        "Title": ascii_title[:180],
        "Priority": priority,
        "Tags": tags,
        "Content-Type": "text/plain; charset=utf-8",
    }
    if click_url and click_url.startswith(("http://", "https://")):
        headers["Click"] = click_url

    endpoint = f"https://ntfy.sh/{topic}"
    try:
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(
                endpoint,
                content=(body or "").encode("utf-8"),
                headers=headers,
            )
            if resp.status_code >= 400:
                return False, f"ntfy.sh HTTP {resp.status_code}: {resp.text[:200]}"
        return True, "Sent"
    except Exception as exc:
        logger.warning("ntfy.sh delivery failed: %s", exc)
        return False, str(exc)


def notify_job_radar_match(job_lead: JobRadarLead) -> bool:
    source = html.escape(job_lead.source or "Feed")
    title = html.escape((job_lead.title or "")[:180])
    snippet = html.escape((job_lead.snippet or "")[:360])
    kw = html.escape(job_lead.matched_keyword or "")
    url = html.escape(job_lead.url or "")
    draft = html.escape(job_lead.ai_draft or "")

    post_email = (getattr(job_lead, "contact_email", None) or "").strip()
    if not post_email:
        found_emails = re.findall(
            r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,10}\b",
            f"{job_lead.title or ''} {job_lead.snippet or ''}",
        )
        post_email = found_emails[0] if found_emails else ""

    phone_match = re.search(
        r"\+\d[\d\s\-()]{7,18}\d",
        f"{job_lead.title or ''} {job_lead.snippet or ''}",
    )
    post_phone = phone_match.group(0).strip() if phone_match else ""

    is_auto_applied = bool(getattr(job_lead, "auto_applied", False))
    auto_badge = (
        "⚡ <b>AUTO-APPLIED AUTOMATICALLY (No Action Needed)</b>\n"
        if is_auto_applied
        else "🔥 <b>VIP FAST DM LEAD (Reply Now via DM / WhatsApp / Post)</b>\n"
    )

    tg_msg = (
        f"🎯 <b>Hot Job Radar Match ({job_lead.relevance_score}/10)</b>\n"
        f"{auto_badge}"
        f"<b>Source:</b> {source} | <b>Keyword:</b> <code>{kw}</code>\n"
        f"<b>Post:</b> {title}\n"
    )
    if post_email:
        email_label = "Auto-Sent To" if is_auto_applied else "Email in post"
        tg_msg += f"<b>{email_label}:</b> <code>{html.escape(post_email)}</code>\n"
    if post_phone:
        tg_msg += f"<b>WhatsApp/Phone:</b> <code>{html.escape(post_phone)}</code>\n"
    if snippet:
        tg_msg += f"<b>Snippet:</b> {snippet}\n"
    tg_msg += f"<b>Link:</b> {url}\n\n"
    if draft:
        draft_label = "Sent Pitch" if is_auto_applied else "Copy-Ready AI Pitch"
        tg_msg += f"<b>{draft_label}:</b>\n<pre>{draft}</pre>"

    radar_buttons: list[list[dict]] = []
    if job_lead.id is not None and not is_auto_applied:
        row1: list[dict] = []
        if post_email:
            row1.append({"text": "🚀 Send Pitch Now", "callback_data": f"radar_send:{job_lead.id}"})
        row1.append({"text": "✅ Mark Applied", "callback_data": f"radar_applied:{job_lead.id}"})
        radar_buttons.append(row1)
        radar_buttons.append([
            {"text": "🗑️ Ignore", "callback_data": f"radar_ignore:{job_lead.id}"},
            {"text": "⏸️ Pause Autopilot", "callback_data": "autopilot_pause"},
        ])

    wa_msg = (
        f"🎯 *Hot Job Radar Match ({job_lead.relevance_score}/10)*\n"
        f"{'⚡ *AUTO-APPLIED VIA EMAIL*' + chr(10) if getattr(job_lead, 'auto_applied', False) else ''}"
        f"*Source:* {job_lead.source or 'Feed'} | *Keyword:* {job_lead.matched_keyword or ''}\n"
        f"*Post:* {(job_lead.title or '')[:180]}\n"
    )
    if post_email:
        wa_msg += f"*Email in post:* {post_email}\n"
    if post_phone:
        wa_msg += f"*WhatsApp/Phone:* {post_phone}\n"
    if job_lead.snippet:
        wa_msg += f"*Snippet:* {(job_lead.snippet or '')[:300]}\n"
    wa_msg += f"*Link:* {job_lead.url or ''}\n\n"
    if job_lead.ai_draft:
        wa_msg += f"*Copy-Ready AI Pitch:*\n{job_lead.ai_draft}"

    ntfy_title = (
        f"AUTO-APPLIED ({job_lead.relevance_score}/10) - {job_lead.source or 'Radar'}"
        if getattr(job_lead, "auto_applied", False)
        else f"VIP FAST DM ({job_lead.relevance_score}/10) - {job_lead.source or 'Radar'}"
    )
    ntfy_lines = [
        f"Keyword: {job_lead.matched_keyword or ''}",
        f"Post: {(job_lead.title or '')[:180]}",
    ]
    if getattr(job_lead, "auto_applied", False) and post_email:
        ntfy_lines.append(f"Status: AUTO-APPLIED to {post_email}")
    elif post_email:
        ntfy_lines.append(f"Email in post: {post_email}")
    if post_phone:
        ntfy_lines.append(f"WhatsApp/Phone: {post_phone}")
    ntfy_lines.extend(
        [
            f"Link: {job_lead.url or ''}",
            "",
            job_lead.ai_draft or "(No draft)",
        ]
    )
    ntfy_body = "\n".join(ntfy_lines)

    ok_tg, _ = send_telegram_message(
        tg_msg,
        reply_markup={"inline_keyboard": radar_buttons} if radar_buttons else None,
    )
    ok_wa, _ = send_whatsapp_message(wa_msg)
    ok_ntfy, _ = send_ntfy_message(
        ntfy_title,
        ntfy_body,
        priority="high",
        tags="dart",
        click_url=job_lead.url,
    )
    return ok_tg or ok_wa or ok_ntfy


def notify_email_reply(lead: Lead | None, campaign_name: str, reply_log: ReplyLog) -> bool:
    raw_lead_name = (
        f"{lead.first_name or ''} ({lead.business_name})".strip()
        if lead
        else reply_log.from_email
    )
    lead_name = html.escape(raw_lead_name)
    camp = html.escape(campaign_name or "Outreach Campaign")
    from_addr = html.escape(reply_log.from_email or "")
    subject = html.escape((reply_log.subject or "(no subject)")[:150])
    snippet = html.escape((reply_log.snippet or "")[:400])
    badge = "🛑 OPT-OUT DETECTED" if reply_log.is_opt_out else "📩 Cold Email Reply Received"
    ai_intent = getattr(reply_log, "ai_intent", None) or ""
    ooo_date = getattr(reply_log, "ooo_return_date", None) or ""
    ai_draft = getattr(reply_log, "ai_reply_draft", None) or ""

    tg_msg = (
        f"<b>{badge}</b>\n"
        f"<b>Lead:</b> {lead_name}\n"
        f"<b>From:</b> <code>{from_addr}</code>\n"
        f"<b>Campaign:</b> {camp}\n"
        f"<b>Subject:</b> {subject}\n"
    )
    if ai_intent:
        tg_msg += f"<b>AI Intent:</b> <code>{html.escape(ai_intent)}</code>"
        if ooo_date:
            tg_msg += f" (Back: {html.escape(ooo_date)} -> Auto-Rescheduled)"
        tg_msg += "\n"
    tg_msg += f"\n<b>Snippet:</b>\n{snippet}"
    if ai_draft:
        tg_msg += f"\n\n<b>AI Suggested Reply:</b>\n<pre>{html.escape(ai_draft[:500])}</pre>"

    reply_markup = None
    if reply_log.id is not None and not reply_log.is_opt_out:
        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "✅ Send AI Reply", "callback_data": f"reply_send:{reply_log.id}"},
                    {"text": "📅 Send Calendly Link", "callback_data": f"reply_book:{reply_log.id}"},
                ],
                [
                    {"text": "❌ Not Interested", "callback_data": f"reply_ni:{reply_log.id}"},
                    {"text": "⏸️ Pause Autopilot", "callback_data": "autopilot_pause"},
                ],
            ]
        }

    wa_msg = (
        f"*{badge}*\n"
        f"*Lead:* {raw_lead_name}\n"
        f"*From:* {reply_log.from_email or ''}\n"
        f"*Campaign:* {campaign_name or 'Outreach Campaign'}\n"
        f"*Subject:* {(reply_log.subject or '(no subject)')[:150]}\n"
        f"{f'*AI Intent:* {ai_intent}' + chr(10) if ai_intent else ''}\n"
        f"*Snippet:*\n{(reply_log.snippet or '')[:400]}"
    )
    ntfy_title = "Opt-Out Reply Detected" if reply_log.is_opt_out else f"Email Reply ({ai_intent or 'New'}): {raw_lead_name}"
    ntfy_body = (
        f"From: {reply_log.from_email or ''}\n"
        f"Campaign: {campaign_name or 'Outreach Campaign'}\n"
        f"Subject: {(reply_log.subject or '(no subject)')[:150]}\n"
        f"{f'AI Intent: {ai_intent}' + chr(10) if ai_intent else ''}\n"
        f"{(reply_log.snippet or '')[:400]}"
    )
    ok_tg, _ = send_telegram_message(tg_msg, reply_markup=reply_markup)
    ok_wa, _ = send_whatsapp_message(wa_msg)
    ok_ntfy, _ = send_ntfy_message(
        ntfy_title,
        ntfy_body,
        priority="high" if not reply_log.is_opt_out else "default",
        tags="octagonal_sign" if reply_log.is_opt_out else "envelope_with_arrow",
    )
    return ok_tg or ok_wa or ok_ntfy


def notify_system_warning(title: str, details: str) -> bool:
    tg_msg = (
        f"⚠️ <b>System Warning: {html.escape(title)}</b>\n"
        f"{html.escape(details[:1000])}"
    )
    wa_msg = f"⚠️ *System Warning: {title}*\n{details[:900]}"
    ok_tg, _ = send_telegram_message(tg_msg)
    ok_wa, _ = send_whatsapp_message(wa_msg)
    ok_ntfy, _ = send_ntfy_message(
        f"System Warning: {title}", details[:900], priority="high", tags="warning"
    )
    return ok_tg or ok_wa or ok_ntfy


def notify_scrape_completed(job: ScrapeJob) -> bool:
    tg_msg = (
        f"🗺️ <b>Google Maps Scrape Complete</b>\n"
        f"<b>Query:</b> {html.escape(job.niche)} in {html.escape(job.location)}\n"
        f"<b>Found:</b> {job.total_found} | <b>New Leads:</b> {job.new_leads} | "
        f"<b>Duplicates Skipped:</b> {job.duplicates_skipped}"
    )
    wa_msg = (
        f"🗺️ *Google Maps Scrape Complete*\n"
        f"*Query:* {job.niche} in {job.location}\n"
        f"*Found:* {job.total_found} | *New Leads:* {job.new_leads} | "
        f"*Duplicates Skipped:* {job.duplicates_skipped}"
    )
    ntfy_body = (
        f"Query: {job.niche} in {job.location}\n"
        f"Found: {job.total_found} | New Leads: {job.new_leads} | "
        f"Duplicates Skipped: {job.duplicates_skipped}"
    )
    ok_tg, _ = send_telegram_message(tg_msg)
    ok_wa, _ = send_whatsapp_message(wa_msg)
    ok_ntfy, _ = send_ntfy_message(
        "Google Maps Scrape Complete", ntfy_body, priority="default", tags="world_map"
    )
    return ok_tg or ok_wa or ok_ntfy


def send_daily_summary() -> tuple[bool, str]:
    since = utc_now() - timedelta(hours=24)
    leads_24h = Lead.query.filter(Lead.created_at >= since).count()
    verified_24h = Lead.query.filter(
        Lead.verified_at.isnot(None),
        Lead.verified_at >= since,
        Lead.verification_status == "valid",
    ).count()
    sent_24h = EmailLog.query.filter(
        EmailLog.status == "sent", EmailLog.sent_at.isnot(None), EmailLog.sent_at >= since
    ).count()
    replies_24h = ReplyLog.query.filter(ReplyLog.created_at >= since).count()
    bounces_24h = EmailLog.query.filter(
        EmailLog.status == "bounced", EmailLog.updated_at >= since
    ).count()
    radar_24h = JobRadarLead.query.filter(
        JobRadarLead.discovered_at >= since,
        JobRadarLead.status != "Filtered",
    ).count()

    tg_msg = (
        "📊 <b>Daily Client-Hunting OS Report (Last 24h)</b>\n\n"
        f"• <b>Leads Scraped/Imported:</b> {leads_24h}\n"
        f"• <b>Verified Valid Emails:</b> {verified_24h}\n"
        f"• <b>Emails Sent:</b> {sent_24h}\n"
        f"• <b>Replies Received:</b> {replies_24h}\n"
        f"• <b>Bounces:</b> {bounces_24h}\n"
        f"• <b>Job Radar Matches:</b> {radar_24h}"
    )
    wa_msg = (
        "📊 *Daily Client-Hunting OS Report (Last 24h)*\n\n"
        f"• *Leads Scraped/Imported:* {leads_24h}\n"
        f"• *Verified Valid Emails:* {verified_24h}\n"
        f"• *Emails Sent:* {sent_24h}\n"
        f"• *Replies Received:* {replies_24h}\n"
        f"• *Bounces:* {bounces_24h}\n"
        f"• *Job Radar Matches:* {radar_24h}"
    )
    ntfy_body = (
        f"Leads Scraped/Imported: {leads_24h}\n"
        f"Verified Valid Emails: {verified_24h}\n"
        f"Emails Sent: {sent_24h}\n"
        f"Replies Received: {replies_24h}\n"
        f"Bounces: {bounces_24h}\n"
        f"Job Radar Matches: {radar_24h}"
    )
    ok_tg, info_tg = send_telegram_message(tg_msg)
    ok_wa, info_wa = send_whatsapp_message(wa_msg)
    ok_ntfy, info_ntfy = send_ntfy_message(
        "Daily Client-Hunting OS Report (24h)",
        ntfy_body,
        priority="default",
        tags="bar_chart",
    )
    if ok_tg or ok_wa or ok_ntfy:
        channels = " + ".join(
            ch
            for ch, flag in (("Telegram", ok_tg), ("WhatsApp", ok_wa), ("ntfy.sh", ok_ntfy))
            if flag
        )
        log_activity("system", f"Sent daily summary report to {channels}.", "info")
        return True, f"Sent via {channels}"
    return False, f"Telegram: {info_tg} | WhatsApp: {info_wa} | ntfy: {info_ntfy}"
