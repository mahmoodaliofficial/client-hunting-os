import logging
import random
import threading
from datetime import timedelta

from sqlalchemy import case

from app.models import (
    Campaign,
    EmailLog,
    Lead,
    SenderAccount,
    SequenceStep,
    db,
    utc_now,
    utc_today,
)
from app.services.activity_service import log_activity
from app.services.email_sender import send_with_sender
from app.services.email_verifier import (
    is_non_client_email,
    is_placeholder_email,
    is_suppressed,
    sanitize_email_candidate,
    verify_and_update_lead,
)
from app.services.personalization import (
    generate_cold_email_draft,
    generate_followup_draft,
    render_step_template,
)
from app.services.settings_service import (
    get_all_settings,
    get_bool_setting,
    get_int_setting,
    get_setting,
)
from app.services.telegram_service import notify_system_warning
from app.services.utils import detect_timezone_from_location, is_within_send_window

logger = logging.getLogger(__name__)

_SEND_TICK_LOCK = threading.Lock()


def create_default_steps(campaign: Campaign) -> None:
    if campaign.steps:
        return
    defaults = [
        SequenceStep(
            campaign_id=campaign.id,
            step_number=1,
            name="Step 1: Initial Personalized Email",
            delay_days=0,
            use_ai_personalization=True,
            subject_template="quick idea for {{company_name}}",
            body_template=(
                "Hi {{first_name}},\n\n"
                "{{opening_line}}\n\n"
                "{{user_offer}}\n\n"
                "{{cta_preference}}\n\n"
                "Best,\n{{sender_name}}"
            ),
        ),
        SequenceStep(
            campaign_id=campaign.id,
            step_number=2,
            name="Step 2: Short Preview Follow-up",
            delay_days=2,
            use_ai_personalization=True,
            subject_template="Re: {{original_subject}}",
            body_template=(
                "Hi {{first_name}},\n\n"
                "Just bumping this in case it slipped past your inbox. "
                "Happy to put together a quick 2-minute breakdown tailored to {{company_name}} if helpful.\n\n"
                "Worth sending over?\n\n"
                "Best,\n{{sender_name}}"
            ),
        ),
        SequenceStep(
            campaign_id=campaign.id,
            step_number=3,
            name="Step 3: Polite Close-Loop Email",
            delay_days=5,
            use_ai_personalization=True,
            subject_template="Re: {{original_subject}}",
            body_template=(
                "Hi {{first_name}},\n\n"
                "I know running {{company_name}} keeps you busy, so I won't keep crowding your inbox. "
                "If upgrading your website, booking flow, or a custom build ever becomes a priority, feel free to reply anytime.\n\n"
                "Wishing you a strong month,\n{{sender_name}}"
            ),
        ),
    ]
    for step in defaults:
        db.session.add(step)
    db.session.commit()


def enroll_leads(campaign: Campaign, lead_ids: list[int]) -> dict:
    """
    Enroll eligible leads into Step 1 of the campaign.
    Prevents emailing invalid/suppressed leads or leads already active/replied/bounced.
    """
    if not lead_ids:
        return {"enrolled": 0, "skipped_invalid": 0, "skipped_active_or_stopped": 0}

    # Leads with pending/draft emails in ANY non-completed/non-cancelled state
    busy_lead_ids = {
        row[0]
        for row in db.session.query(EmailLog.lead_id)
        .filter(EmailLog.status.in_(["draft", "queued"]))
        .all()
    }
    already_in_campaign_ids = {
        row[0]
        for row in db.session.query(EmailLog.lead_id)
        .filter(
            EmailLog.campaign_id == campaign.id,
            EmailLog.status != "cancelled",
        )
        .all()
    }

    existing_count = EmailLog.query.filter_by(campaign_id=campaign.id, step_number=1).count()
    enrolled = 0
    skipped_invalid = 0
    skipped_busy = 0

    leads = Lead.query.filter(Lead.id.in_(lead_ids)).all()
    for lead in leads:
        if not lead.email:
            skipped_invalid += 1
            continue

        if lead.status in ("replied", "bounced", "unsubscribed"):
            skipped_busy += 1
            continue

        if lead.id in busy_lead_ids or lead.id in already_in_campaign_ids:
            skipped_busy += 1
            continue

        if is_suppressed(lead.email):
            lead.verification_status = "invalid"
            lead.verification_reason = "suppressed"
            skipped_invalid += 1
            continue

        if lead.verification_status == "unverified":
            verify_and_update_lead(lead)

        if lead.verification_status == "invalid":
            skipped_invalid += 1
            continue

        idx = existing_count + enrolled
        winner = (campaign.winning_ab_variant or "").upper()
        if winner in ("A", "B"):
            challenger = "B" if winner == "A" else "A"
            variant = challenger if (idx % 5 == 4) else winner
        else:
            variant = "A" if idx % 2 == 0 else "B"
        log = EmailLog(
            campaign_id=campaign.id,
            lead_id=lead.id,
            step_number=1,
            ab_variant=variant,
            draft_status="pending_review",
            status="draft",
        )
        db.session.add(log)
        lead.status = "in_campaign"
        enrolled += 1

    db.session.commit()
    if enrolled > 0:
        log_activity(
            "email",
            f"Enrolled {enrolled} verified lead(s) into campaign '{campaign.name}'.",
            "info",
        )
    return {
        "enrolled": enrolled,
        "skipped_invalid": skipped_invalid,
        "skipped_active_or_stopped": skipped_busy,
    }


def generate_drafts_for_campaign(
    campaign: Campaign, log_ids: list[int] | None = None
) -> dict:
    """Generate personalized AI Step-1 drafts for enrolled leads."""
    query = EmailLog.query.filter_by(campaign_id=campaign.id, step_number=1)
    if log_ids:
        query = query.filter(EmailLog.id.in_(log_ids))
    else:
        query = query.filter(
            EmailLog.status == "draft",
            (EmailLog.body.is_(None)) | (EmailLog.body == ""),
        )

    logs = query.all()
    generated = 0
    errors: list[str] = []

    for log in logs:
        if log.status in ("sent", "cancelled"):
            continue
        lead = log.lead
        if not lead:
            continue
        try:
            draft = generate_cold_email_draft(
                lead, winning_angle=campaign.ab_winning_angle
            )
            log.subject = draft["subject_a"]
            log.subject_b = draft["subject_b"]
            log.opening_line = draft["opening_line"]
            log.body = draft["email_body"]
            if campaign.auto_approve:
                log.draft_status = "approved"
                log.status = "queued"
                if not log.scheduled_for:
                    log.scheduled_for = utc_now()
            else:
                log.draft_status = "pending_review"
                log.status = "draft"
            db.session.commit()
            generated += 1
        except Exception as exc:
            db.session.rollback()
            errors.append(f"Lead {lead.business_name}: {exc}")

    if generated > 0:
        log_activity(
            "email",
            f"Generated {generated} AI personalized draft(s) for '{campaign.name}'.",
            "success",
        )
    return {"generated": generated, "errors": errors}


def approve_draft(log: EmailLog) -> None:
    if log.status in ("sent", "cancelled"):
        return
    log.draft_status = "approved"
    log.status = "queued"
    if not log.scheduled_for:
        log.scheduled_for = utc_now()
    db.session.commit()


def reject_draft(log: EmailLog) -> None:
    if log.status == "sent":
        return
    log.draft_status = "rejected"
    log.status = "cancelled"
    db.session.commit()


def regenerate_draft(log: EmailLog) -> dict:
    winning_angle = log.campaign.ab_winning_angle if log.campaign else None
    draft = generate_cold_email_draft(log.lead, winning_angle=winning_angle)
    log.subject = draft["subject_a"]
    log.subject_b = draft["subject_b"]
    log.opening_line = draft["opening_line"]
    log.body = draft["email_body"]
    if log.campaign and log.campaign.auto_approve:
        log.draft_status = "approved"
        log.status = "queued"
        log.scheduled_for = log.scheduled_for or utc_now()
    else:
        log.draft_status = "pending_review"
        log.status = "draft"
    db.session.commit()
    return draft


def reset_failed_logs(campaign_id: int) -> int:
    failed_logs = EmailLog.query.filter_by(
        campaign_id=campaign_id, status="failed"
    ).all()
    count = 0
    now = utc_now()
    for log in failed_logs:
        if log.lead and log.lead.status in ("replied", "bounced", "unsubscribed"):
            continue
        log.status = "queued"
        log.error_message = None
        log.scheduled_for = now
        if log.draft_status not in ("approved", "not_needed"):
            log.draft_status = "approved"
        count += 1
    db.session.commit()
    return count


def check_and_enforce_bounce_protection(campaign_id: int) -> bool:
    """Pause campaign automatically if bounce rate exceeds configured threshold (default 5%)."""
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        return False

    sent_count = EmailLog.query.filter_by(campaign_id=campaign_id, status="sent").count()
    bounced_count = EmailLog.query.filter_by(
        campaign_id=campaign_id, status="bounced"
    ).count()
    total = sent_count + bounced_count
    if total == 0 or bounced_count == 0:
        return False

    bounce_rate = (bounced_count / total) * 100.0
    threshold = float(campaign.bounce_pause_threshold or 5.0)
    if bounce_rate > threshold:
        campaign.status = "paused"
        campaign.pause_reason = (
            f"Auto-paused: bounce rate {bounce_rate:.1f}% ({bounced_count}/{total}) "
            f"exceeded {threshold:.1f}% limit."
        )
        db.session.commit()
        log_activity("email", f"Campaign '{campaign.name}': {campaign.pause_reason}", "warning")
        notify_system_warning(
            f"Campaign Auto-Paused ({campaign.name})",
            campaign.pause_reason,
        )
        return True
    return False


def _reset_daily_sender_counters(now_date) -> None:
    senders = SenderAccount.query.all()
    changed = False
    for sender in senders:
        if sender.last_reset_date != now_date:
            sender.sent_today = 0
            sender.last_reset_date = now_date
            changed = True
    if changed:
        db.session.commit()


def _select_available_sender(now) -> SenderAccount | None:
    reserved = max(0, get_int_setting("job_radar_reserved_daily_sends", 15))
    if not get_bool_setting("job_radar_auto_apply_enabled", True):
        reserved = 0
    candidates = (
        SenderAccount.query.filter(
            SenderAccount.is_active.is_(True),
            SenderAccount.sent_today < SenderAccount.daily_limit,
            (SenderAccount.next_available_at.is_(None))
            | (SenderAccount.next_available_at <= now),
        )
        .order_by(SenderAccount.sent_today.asc(), SenderAccount.id.asc())
        .all()
    )
    for sender in candidates:
        effective_cap = (
            max(1, sender.daily_limit - reserved)
            if (reserved > 0 and sender.daily_limit > reserved)
            else sender.daily_limit
        )
        if (sender.sent_today or 0) < effective_cap:
            return sender
    return None


def _queue_next_sequence_step(campaign: Campaign, completed_log: EmailLog, sent_at) -> None:
    next_step = SequenceStep.query.filter_by(
        campaign_id=campaign.id, step_number=completed_log.step_number + 1
    ).first()
    if not next_step:
        # Check if lead finished entire sequence without reply
        lead = completed_log.lead
        if lead and lead.status == "in_campaign":
            lead.status = "completed"
        return

    existing_next = EmailLog.query.filter_by(
        campaign_id=campaign.id,
        lead_id=completed_log.lead_id,
        step_number=next_step.step_number,
    ).first()
    if existing_next:
        return

    step1_log = (
        completed_log
        if completed_log.step_number == 1
        else EmailLog.query.filter_by(
            campaign_id=campaign.id, lead_id=completed_log.lead_id, step_number=1
        ).first()
    )

    settings_dict = get_all_settings()
    tpl_body = next_step.body_template or ""
    use_dynamic_followup = bool(next_step.use_ai_personalization) or (
        next_step.step_number in (2, 3)
        and tpl_body.startswith(
            (
                "Hi {{first_name}},\n\nJust bumping",
                "Hi {{first_name}},\n\nI haven't heard back",
            )
        )
    )
    if use_dynamic_followup:
        subject, body = generate_followup_draft(
            completed_log.lead,
            next_step.step_number,
            step1_log=step1_log,
            settings_dict=settings_dict,
        )
    else:
        subject = render_step_template(
            next_step.subject_template, completed_log.lead, step1_log, settings_dict
        )
        body = render_step_template(
            next_step.body_template, completed_log.lead, step1_log, settings_dict
        )

    delay_days = max(1, int(next_step.delay_days or 2))
    follow_log = EmailLog(
        campaign_id=campaign.id,
        lead_id=completed_log.lead_id,
        step_number=next_step.step_number,
        ab_variant=completed_log.ab_variant,
        subject=subject,
        body=body,
        draft_status="not_needed",
        status="queued",
        thread_message_id=(
            completed_log.thread_message_id or completed_log.message_id
        ),
        scheduled_for=sent_at + timedelta(days=delay_days),
    )
    db.session.add(follow_log)


def process_campaign_sending_tick(now_override=None) -> dict:
    """
    Process one scheduled tick across active campaigns:
    - Enforces timezone business-hours window
    - Enforces per-sender daily warmup limit & randomized throttle delay
    - Skips suppressed/replied/bounced/invalid leads
    - Rotates across available active sender accounts
    - Automatically queues Step 2 & Step 3 follow-ups
    """
    if not _SEND_TICK_LOCK.acquire(blocking=False):
        return {"sent": 0, "skipped": 0, "reason": "lock_busy"}

    sent_count = 0
    failed_count = 0
    try:
        now = now_override or utc_now()
        _reset_daily_sender_counters(now.date() if now_override else utc_today())

        active_campaigns = Campaign.query.filter_by(status="active").all()
        local_start = get_setting("lead_local_window_start", "09:00")
        local_end = get_setting("lead_local_window_end", "16:00")
        local_days = get_setting("lead_local_send_days", "0,1,2,3,4")

        for campaign in active_campaigns:
            due_log = None
            if campaign.use_lead_timezone:
                due_candidates = (
                    EmailLog.query.filter(
                        EmailLog.campaign_id == campaign.id,
                        EmailLog.status == "queued",
                        EmailLog.draft_status.in_(["approved", "not_needed"]),
                        (EmailLog.scheduled_for.is_(None))
                        | (EmailLog.scheduled_for <= now),
                    )
                    .order_by(
                        case((EmailLog.step_number == 3, 1), else_=0),
                        EmailLog.scheduled_for.asc(),
                        EmailLog.id.asc(),
                    )
                    .limit(150)
                    .all()
                )
                for cand in due_candidates:
                    cand_lead = cand.lead
                    tz_name = (
                        (
                            cand_lead.lead_timezone
                            if cand_lead and cand_lead.lead_timezone
                            else None
                        )
                        or (
                            detect_timezone_from_location(
                                cand_lead.location, cand_lead.address
                            )
                            if cand_lead
                            else None
                        )
                        or campaign.timezone
                    )
                    if cand_lead and not cand_lead.lead_timezone and tz_name != campaign.timezone:
                        cand_lead.lead_timezone = tz_name
                    if is_within_send_window(
                        tz_name, local_start, local_end, local_days, now_utc=now
                    ):
                        due_log = cand
                        break
            else:
                if not is_within_send_window(
                    campaign.timezone,
                    campaign.send_window_start,
                    campaign.send_window_end,
                    campaign.send_days,
                    now_utc=now,
                ):
                    continue

                due_log = (
                    EmailLog.query.filter(
                        EmailLog.campaign_id == campaign.id,
                        EmailLog.status == "queued",
                        EmailLog.draft_status.in_(["approved", "not_needed"]),
                        (EmailLog.scheduled_for.is_(None))
                        | (EmailLog.scheduled_for <= now),
                    )
                    .order_by(
                        case((EmailLog.step_number == 3, 1), else_=0),
                        EmailLog.scheduled_for.asc(),
                        EmailLog.id.asc(),
                    )
                    .first()
                )
            if not due_log:
                # If no pending drafts/queued items remain, leave campaign active or check completion
                continue

            lead = due_log.lead
            raw_email = (lead.email or "").strip().lower() if (lead and lead.email) else ""
            dirty_unclean = bool(raw_email and sanitize_email_candidate(raw_email) != raw_email)
            if (
                not lead
                or not lead.email
                or dirty_unclean
                or lead.status in ("replied", "bounced", "unsubscribed")
                or lead.verification_status == "invalid"
                or is_suppressed(lead.email)
                or is_placeholder_email(lead.email)
                or is_non_client_email(lead.email)[0]
            ):
                if lead and lead.email and (
                    dirty_unclean
                    or is_placeholder_email(lead.email)
                    or is_non_client_email(lead.email)[0]
                ):
                    lead.verification_status = "invalid"
                    lead.verification_reason = "send_time_shield"
                due_log.status = "cancelled"
                due_log.error_message = "Lead ineligible or suppressed at send time."
                db.session.commit()
                continue

            sender = _select_available_sender(now)
            if not sender:
                continue

            subject = due_log.active_subject()
            body = due_log.body or ""
            if not subject or not body:
                due_log.status = "failed"
                due_log.error_message = "Missing email subject or body."
                db.session.commit()
                failed_count += 1
                continue

            in_reply_to = due_log.thread_message_id if due_log.step_number > 1 else None
            ok, msg_id, err, is_hard_bounce = send_with_sender(
                sender=sender,
                to_email=lead.email,
                to_name=lead.display_contact_name,
                subject=subject,
                body=body,
                plain_text_mode=campaign.plain_text_mode,
                in_reply_to=in_reply_to,
                references=in_reply_to,
            )

            if ok:
                due_log.status = "sent"
                due_log.sent_at = now
                due_log.message_id = msg_id
                due_log.sender_account_id = sender.id
                due_log.error_message = None

                sender.sent_today = (sender.sent_today or 0) + 1
                min_d = max(1, int(campaign.min_delay_seconds or 60))
                max_d = max(min_d, int(campaign.max_delay_seconds or 240))
                delay_sec = random.randint(min_d, max_d)
                sender.next_available_at = now + timedelta(seconds=delay_sec)

                _queue_next_sequence_step(campaign, due_log, now)
                db.session.commit()
                sent_count += 1
                log_activity(
                    "email",
                    f"Sent Step {due_log.step_number} ({due_log.ab_variant}) to {lead.email} via {sender.email}.",
                    "success",
                )
            else:
                if is_hard_bounce:
                    due_log.status = "bounced"
                    due_log.error_message = err
                    lead.status = "bounced"
                    # Cancel any other pending steps for bounced lead
                    EmailLog.query.filter(
                        EmailLog.lead_id == lead.id,
                        EmailLog.id != due_log.id,
                        EmailLog.status.in_(["draft", "queued"]),
                    ).update({"status": "cancelled"}, synchronize_session=False)
                    db.session.commit()
                    check_and_enforce_bounce_protection(campaign.id)
                else:
                    due_log.status = "failed"
                    due_log.error_message = err
                    db.session.commit()
                failed_count += 1
                log_activity(
                    "email",
                    f"Failed sending Step {due_log.step_number} to {lead.email}: {err}",
                    "error",
                )
    finally:
        _SEND_TICK_LOCK.release()

    return {"sent": sent_count, "failed": failed_count}
