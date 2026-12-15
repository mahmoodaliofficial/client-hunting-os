from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.auth import login_required
from app.models import Campaign, EmailLog, Lead, ReplyLog, SequenceStep, db, utc_now
from app.services.campaign_engine import (
    approve_draft,
    create_default_steps,
    enroll_leads,
    generate_drafts_for_campaign,
    process_campaign_sending_tick,
    regenerate_draft,
    reject_draft,
    reset_failed_logs,
)
from app.services.settings_service import get_setting

campaigns_bp = Blueprint("campaigns", __name__, url_prefix="/campaigns")


def _campaign_metrics(campaign_id: int) -> dict:
    logs = EmailLog.query.filter_by(campaign_id=campaign_id).all()
    replies = ReplyLog.query.filter_by(campaign_id=campaign_id).all()

    sent_logs = [l for l in logs if l.status == "sent"]
    bounced_logs = [l for l in logs if l.status == "bounced"]
    queued_logs = [l for l in logs if l.status == "queued"]
    failed_logs = [l for l in logs if l.status == "failed"]
    pending_review = [
        l for l in logs if l.status == "draft" and l.draft_status == "pending_review"
    ]

    a_sent = sum(1 for l in sent_logs if l.step_number == 1 and l.ab_variant == "A")
    b_sent = sum(1 for l in sent_logs if l.step_number == 1 and l.ab_variant == "B")

    # Attribute replies back to Step 1 A/B variant
    lead_variant = {
        l.lead_id: l.ab_variant for l in logs if l.step_number == 1
    }
    a_replies = sum(1 for r in replies if lead_variant.get(r.lead_id) == "A")
    b_replies = sum(1 for r in replies if lead_variant.get(r.lead_id) == "B")

    total_attempted = len(sent_logs) + len(bounced_logs)
    bounce_rate = (len(bounced_logs) / total_attempted * 100.0) if total_attempted else 0.0

    return {
        "enrolled": len({l.lead_id for l in logs if l.status != "cancelled"}),
        "sent": len(sent_logs),
        "queued": len(queued_logs),
        "failed": len(failed_logs),
        "bounced": len(bounced_logs),
        "bounce_rate": round(bounce_rate, 1),
        "pending_review": len(pending_review),
        "replies": len(replies),
        "a_sent": a_sent,
        "b_sent": b_sent,
        "a_replies": a_replies,
        "b_replies": b_replies,
    }


@campaigns_bp.route("/")
@login_required
def index():
    campaigns = Campaign.query.order_by(Campaign.created_at.desc()).all()
    stats_map = {c.id: _campaign_metrics(c.id) for c in campaigns}
    default_tz = get_setting("default_timezone", "America/New_York")
    return render_template(
        "campaigns.html",
        campaigns=campaigns,
        stats_map=stats_map,
        default_tz=default_tz,
    )


@campaigns_bp.route("/create", methods=["POST"])
@login_required
def create():
    name = request.form.get("name", "").strip()
    if not name:
        flash("Campaign name is required.", "error")
        return redirect(url_for("campaigns.index"))

    campaign = Campaign(
        name=name[:200],
        description=request.form.get("description", "").strip(),
        auto_approve=request.form.get("auto_approve") == "1",
        plain_text_mode=request.form.get("plain_text_mode", "1") == "1",
        timezone=request.form.get("timezone") or get_setting("default_timezone", "America/New_York"),
        send_window_start=request.form.get("send_window_start", "09:00"),
        send_window_end=request.form.get("send_window_end", "17:00"),
        min_delay_seconds=max(5, request.form.get("min_delay_seconds", 60, type=int)),
        max_delay_seconds=max(10, request.form.get("max_delay_seconds", 240, type=int)),
        bounce_pause_threshold=float(request.form.get("bounce_pause_threshold", 5.0, type=float)),
        status="draft",
    )
    db.session.add(campaign)
    db.session.commit()
    create_default_steps(campaign)
    flash(f"Created campaign '{campaign.name}' with 3-step sequence.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>")
@login_required
def detail(campaign_id: int):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    if not campaign.steps:
        create_default_steps(campaign)

    metrics = _campaign_metrics(campaign.id)
    draft_queue = (
        EmailLog.query.filter_by(campaign_id=campaign.id, step_number=1)
        .filter(EmailLog.status.in_(["draft", "queued"]))
        .order_by(EmailLog.id.asc())
        .all()
    )
    email_logs = (
        EmailLog.query.filter_by(campaign_id=campaign.id)
        .order_by(EmailLog.updated_at.desc())
        .limit(100)
        .all()
    )

    # Eligible leads not yet enrolled in active/draft sequences
    busy_ids = {
        r[0]
        for r in db.session.query(EmailLog.lead_id)
        .filter(EmailLog.status.in_(["draft", "queued"]))
        .all()
    }
    enrolled_here_ids = {
        r[0]
        for r in db.session.query(EmailLog.lead_id)
        .filter(EmailLog.campaign_id == campaign.id, EmailLog.status != "cancelled")
        .all()
    }
    exclude_ids = busy_ids | enrolled_here_ids
    eligible_q = Lead.query.filter(
        Lead.email.isnot(None),
        Lead.email != "",
        Lead.verification_status.in_(["valid", "risky", "unverified"]),
        Lead.status.in_(["new", "completed"]),
    )
    if exclude_ids:
        eligible_q = eligible_q.filter(~Lead.id.in_(exclude_ids))
    eligible_leads = eligible_q.order_by(Lead.created_at.desc()).limit(100).all()

    return render_template(
        "campaign_detail.html",
        campaign=campaign,
        metrics=metrics,
        draft_queue=draft_queue,
        email_logs=email_logs,
        eligible_leads=eligible_leads,
    )


@campaigns_bp.route("/<int:campaign_id>/update", methods=["POST"])
@login_required
def update(campaign_id: int):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    campaign.name = request.form.get("name", campaign.name).strip()[:200]
    campaign.description = request.form.get("description", "").strip()
    campaign.auto_approve = request.form.get("auto_approve") == "1"
    campaign.plain_text_mode = request.form.get("plain_text_mode") == "1"
    campaign.use_lead_timezone = request.form.get("use_lead_timezone") == "1"
    campaign.timezone = request.form.get("timezone", campaign.timezone).strip()
    campaign.send_window_start = request.form.get("send_window_start", "09:00").strip()
    campaign.send_window_end = request.form.get("send_window_end", "17:00").strip()
    selected_days = request.form.getlist("send_days")
    if selected_days:
        campaign.send_days = ",".join(selected_days)
    campaign.min_delay_seconds = max(5, request.form.get("min_delay_seconds", 60, type=int))
    campaign.max_delay_seconds = max(
        campaign.min_delay_seconds,
        request.form.get("max_delay_seconds", 240, type=int),
    )
    campaign.bounce_pause_threshold = float(
        request.form.get("bounce_pause_threshold", 5.0, type=float)
    )
    db.session.commit()
    flash("Campaign settings saved.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>/steps", methods=["POST"])
@login_required
def save_steps(campaign_id: int):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    for step in campaign.steps:
        n = step.step_number
        step.name = request.form.get(f"step_{n}_name", step.name).strip()[:120]
        step.delay_days = max(0, request.form.get(f"step_{n}_delay", step.delay_days, type=int))
        step.subject_template = request.form.get(
            f"step_{n}_subject", step.subject_template
        ).strip()
        step.body_template = request.form.get(
            f"step_{n}_body", step.body_template
        ).strip()
    db.session.commit()
    flash("3-step sequence updated.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>/enroll", methods=["POST"])
@login_required
def enroll(campaign_id: int):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    lead_ids = [int(x) for x in request.form.getlist("lead_ids") if x.isdigit()]
    res = enroll_leads(campaign, lead_ids)
    msg = (
        f"Enrolled {res['enrolled']} lead(s). "
        f"Skipped invalid/suppressed: {res['skipped_invalid']}, already active/stopped: {res['skipped_active_or_stopped']}."
    )
    if request.form.get("generate_now") == "1" and res["enrolled"] > 0:
        gen_res = generate_drafts_for_campaign(campaign)
        msg += f" Generated {gen_res['generated']} AI draft(s)."
        if gen_res["errors"]:
            flash(f"Some AI drafts failed: {gen_res['errors'][0]}", "warning")
    flash(msg, "success" if res["enrolled"] > 0 else "info")
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>/generate-drafts", methods=["POST"])
@login_required
def generate_drafts(campaign_id: int):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    res = generate_drafts_for_campaign(campaign)
    if res["errors"]:
        flash(
            f"Generated {res['generated']} draft(s), {len(res['errors'])} error(s): {res['errors'][0]}",
            "warning",
        )
    else:
        flash(f"Generated {res['generated']} AI personalized draft(s).", "success")
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>/action/<action>", methods=["POST"])
@login_required
def campaign_action(campaign_id: int, action: str):
    campaign = db.session.get(Campaign, campaign_id)
    if not campaign:
        flash("Campaign not found.", "error")
        return redirect(url_for("campaigns.index"))

    if action in ("start", "resume"):
        campaign.status = "active"
        campaign.pause_reason = None
        db.session.commit()
        flash(f"Campaign '{campaign.name}' is now ACTIVE.", "success")
    elif action == "pause":
        campaign.status = "paused"
        campaign.pause_reason = "Paused manually by user."
        db.session.commit()
        flash(f"Campaign '{campaign.name}' paused.", "info")
    elif action == "reset_failed":
        cnt = reset_failed_logs(campaign.id)
        flash(f"Re-queued {cnt} failed email(s).", "success" if cnt > 0 else "info")
    elif action == "send_tick_now":
        res = process_campaign_sending_tick()
        flash(
            f"Manual sending tick complete: {res['sent']} sent, {res['failed']} failed.",
            "success" if res["sent"] > 0 else "info",
        )
    else:
        flash("Unknown campaign action.", "error")

    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@campaigns_bp.route("/<int:campaign_id>/approve-all", methods=["POST"])
@login_required
def approve_all(campaign_id: int):
    logs = EmailLog.query.filter_by(
        campaign_id=campaign_id,
        step_number=1,
        draft_status="pending_review",
        status="draft",
    ).all()
    count = 0
    now = utc_now()
    for log in logs:
        if log.subject and log.body:
            log.draft_status = "approved"
            log.status = "queued"
            log.scheduled_for = log.scheduled_for or now
            count += 1
    db.session.commit()
    flash(f"Approved & queued {count} draft(s).", "success" if count > 0 else "info")
    return redirect(url_for("campaigns.detail", campaign_id=campaign_id))


@campaigns_bp.route("/draft/<int:log_id>/approve", methods=["POST"])
@login_required
def draft_approve(log_id: int):
    log = db.session.get(EmailLog, log_id)
    if not log:
        flash("Draft not found.", "error")
        return redirect(url_for("campaigns.index"))
    approve_draft(log)
    flash(f"Approved & queued draft for {log.lead.email}.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=log.campaign_id))


@campaigns_bp.route("/draft/<int:log_id>/edit", methods=["POST"])
@login_required
def draft_edit(log_id: int):
    log = db.session.get(EmailLog, log_id)
    if not log:
        flash("Draft not found.", "error")
        return redirect(url_for("campaigns.index"))
    log.subject = request.form.get("subject", "").strip()
    log.subject_b = request.form.get("subject_b", "").strip()
    log.body = request.form.get("body", "").strip()
    if request.form.get("approve_after") == "1" and log.status != "sent":
        log.draft_status = "approved"
        log.status = "queued"
        log.scheduled_for = log.scheduled_for or utc_now()
    db.session.commit()
    flash("Draft updated.", "success")
    return redirect(url_for("campaigns.detail", campaign_id=log.campaign_id))


@campaigns_bp.route("/draft/<int:log_id>/regenerate", methods=["POST"])
@login_required
def draft_regenerate(log_id: int):
    log = db.session.get(EmailLog, log_id)
    if not log:
        flash("Draft not found.", "error")
        return redirect(url_for("campaigns.index"))
    try:
        regenerate_draft(log)
        flash(f"Regenerated AI draft for {log.lead.business_name}.", "success")
    except Exception as exc:
        flash(f"Regeneration failed: {exc}", "error")
    return redirect(url_for("campaigns.detail", campaign_id=log.campaign_id))


@campaigns_bp.route("/draft/<int:log_id>/reject", methods=["POST"])
@login_required
def draft_reject(log_id: int):
    log = db.session.get(EmailLog, log_id)
    if not log:
        flash("Draft not found.", "error")
        return redirect(url_for("campaigns.index"))
    reject_draft(log)
    flash("Draft rejected & cancelled.", "info")
    return redirect(url_for("campaigns.detail", campaign_id=log.campaign_id))
