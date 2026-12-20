from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, url_for

from app.auth import login_required
from app.models import Campaign, Lead, SuppressionList, db, utc_now
from app.services.activity_service import log_activity
from app.services.campaign_engine import enroll_leads
from app.services.email_verifier import verify_and_update_lead
from app.services.imap_monitor import add_to_suppression, cancel_pending_sequence
from app.services.utils import normalize_domain, normalize_url
from app.services.website_enricher import enrich_lead
from app.services.whatsapp_cloud import build_whatsapp_queue_items, run_pk_starter_pipeline

leads_bp = Blueprint("leads", __name__, url_prefix="/leads")


@leads_bp.route("/")
@login_required
def index():
    tab = request.args.get("tab", "leads")
    q = request.args.get("q", "").strip()
    verification = request.args.get("verification", "all")
    status_filter = request.args.get("status", "all")
    niche_filter = request.args.get("niche", "all")
    page = max(1, request.args.get("page", 1, type=int))
    per_page = 30

    query = Lead.query
    if q:
        like_q = f"%{q}%"
        query = query.filter(
            (Lead.business_name.ilike(like_q))
            | (Lead.email.ilike(like_q))
            | (Lead.domain.ilike(like_q))
            | (Lead.niche.ilike(like_q))
            | (Lead.location.ilike(like_q))
        )
    if verification != "all":
        query = query.filter(Lead.verification_status == verification)
    if status_filter != "all":
        query = query.filter(Lead.status == status_filter)
    if niche_filter != "all":
        query = query.filter(Lead.niche == niche_filter)

    pagination = query.order_by(Lead.created_at.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    niches = [
        n[0]
        for n in db.session.query(Lead.niche)
        .filter(Lead.niche.isnot(None), Lead.niche != "")
        .distinct()
        .order_by(Lead.niche.asc())
        .all()
    ]
    campaigns = Campaign.query.order_by(Campaign.created_at.desc()).all()
    suppressions = SuppressionList.query.order_by(
        SuppressionList.created_at.desc()
    ).all()

    counts = {
        "total": Lead.query.count(),
        "valid": Lead.query.filter_by(verification_status="valid").count(),
        "risky": Lead.query.filter_by(verification_status="risky").count(),
        "invalid": Lead.query.filter_by(verification_status="invalid").count(),
        "suppressed": len(suppressions),
    }

    return render_template(
        "leads.html",
        tab=tab,
        leads=pagination.items,
        pagination=pagination,
        q=q,
        verification=verification,
        status_filter=status_filter,
        niche_filter=niche_filter,
        niches=niches,
        campaigns=campaigns,
        suppressions=suppressions,
        counts=counts,
    )


@leads_bp.route("/whatsapp-queue")
@login_required
def whatsapp_queue():
    data = build_whatsapp_queue_items(include_history=True)
    return render_template(
        "whatsapp_queue.html",
        items=data["pending"],
        history_items=data["history"],
        waiting_email_count=data["waiting_email_count"],
        total_count=data["total_count"],
        mobile_count=data["mobile_count"],
    )


@leads_bp.route("/<int:lead_id>/wa-action", methods=["POST"])
@login_required
def whatsapp_action(lead_id: int):
    lead = db.session.get(Lead, lead_id)
    if not lead:
        return jsonify({"ok": False, "error": "Lead not found"}), 404
    payload = request.get_json(silent=True) or {}
    action = (payload.get("action") or request.form.get("action") or "").strip().lower()
    if action not in ("sent", "replied", "skipped", "queued"):
        return jsonify({"ok": False, "error": "Invalid action"}), 400
    lead.wa_status = action
    if action in ("sent", "replied"):
        lead.wa_sent_at = utc_now()
    db.session.commit()
    log_activity("whatsapp", f"Marked PK lead '{lead.business_name}' WhatsApp status: {action}.", "info")
    return jsonify({"ok": True, "id": lead.id, "wa_status": action})


@leads_bp.route("/whatsapp-queue/scan", methods=["POST"])
@login_required
def whatsapp_queue_scan():
    res = run_pk_starter_pipeline(current_app._get_current_object(), force_scrape=True)
    flash(
        f"PK Starter Maps scan ({res.get('target', 'PK')}): +{res.get('new_leads', 0)} scraped, "
        f"{res.get('enrolled_email', 0)} enrolled for email first, {res.get('newly_notified', 0)} added to WhatsApp Queue.",
        "success",
    )
    return redirect(url_for("leads.whatsapp_queue"))


@leads_bp.route("/bulk-enroll", methods=["POST"])
@login_required
def bulk_enroll():
    campaign_id = request.form.get("campaign_id", type=int)
    campaign = db.session.get(Campaign, campaign_id) if campaign_id else None
    if not campaign:
        flash("Please choose a valid campaign to enroll leads into.", "error")
        return redirect(url_for("leads.index"))

    lead_ids = [int(x) for x in request.form.getlist("lead_ids") if x.isdigit()]
    if not lead_ids and request.form.get("enroll_all_valid") == "1":
        lead_ids = [
            row[0]
            for row in db.session.query(Lead.id)
            .filter(
                Lead.verification_status == "valid",
                Lead.status.in_(["new", "completed"]),
            )
            .all()
        ]

    res = enroll_leads(campaign, lead_ids)
    flash(
        f"Enrolled {res['enrolled']} lead(s) into '{campaign.name}'. "
        f"Skipped invalid/suppressed: {res['skipped_invalid']}, active/replied: {res['skipped_active_or_stopped']}.",
        "success" if res["enrolled"] > 0 else "info",
    )
    return redirect(url_for("campaigns.detail", campaign_id=campaign.id))


@leads_bp.route("/<int:lead_id>/update", methods=["POST"])
@login_required
def update_lead(lead_id: int):
    lead = db.session.get(Lead, lead_id)
    if not lead:
        flash("Lead not found.", "error")
        return redirect(url_for("leads.index"))

    old_email = (lead.email or "").lower()
    lead.business_name = request.form.get("business_name", lead.business_name).strip()[:255]
    lead.first_name = request.form.get("first_name", "").strip()[:120] or None
    lead.last_name = request.form.get("last_name", "").strip()[:120] or None
    new_email = request.form.get("email", "").strip().lower()[:255] or None
    lead.email = new_email
    raw_web = request.form.get("website", "").strip()
    lead.website = normalize_url(raw_web)[:500] if raw_web else None
    lead.domain = normalize_domain(lead.website or lead.email)[:255] or None
    lead.niche = request.form.get("niche", "").strip()[:200] or None
    lead.location = request.form.get("location", "").strip()[:200] or None

    if new_email != old_email:
        verify_and_update_lead(lead)

    db.session.commit()
    flash(f"Updated lead '{lead.business_name}'.", "success")
    return redirect(url_for("leads.index"))


@leads_bp.route("/<int:lead_id>/enrich", methods=["POST"])
@login_required
def enrich_single(lead_id: int):
    lead = db.session.get(Lead, lead_id)
    if not lead:
        flash("Lead not found.", "error")
        return redirect(url_for("leads.index"))
    ok = enrich_lead(lead)
    db.session.commit()
    flash(
        f"Enriched '{lead.business_name}' ({lead.enrichment_status}).",
        "success" if ok else "warning",
    )
    return redirect(url_for("leads.index"))


@leads_bp.route("/<int:lead_id>/verify", methods=["POST"])
@login_required
def verify_single(lead_id: int):
    lead = db.session.get(Lead, lead_id)
    if not lead:
        flash("Lead not found.", "error")
        return redirect(url_for("leads.index"))
    status, reason = verify_and_update_lead(lead)
    db.session.commit()
    flash(f"Verified {lead.email or lead.business_name}: {status} ({reason}).", "info")
    return redirect(url_for("leads.index"))


@leads_bp.route("/<int:lead_id>/delete", methods=["POST"])
@login_required
def delete_lead(lead_id: int):
    lead = db.session.get(Lead, lead_id)
    if lead:
        db.session.delete(lead)
        db.session.commit()
        flash("Lead deleted.", "info")
    return redirect(url_for("leads.index"))


@leads_bp.route("/suppression/add", methods=["POST"])
@login_required
def suppression_add():
    raw_val = request.form.get("value", "").strip().lower()
    reason = request.form.get("reason", "Manual blacklist").strip()
    if not raw_val:
        flash("Enter an email address or domain to blacklist.", "error")
        return redirect(url_for("leads.index", tab="suppression"))

    entry_type = "email" if "@" in raw_val else "domain"
    clean_val = raw_val if entry_type == "email" else normalize_domain(raw_val)
    add_to_suppression(clean_val, entry_type=entry_type, reason=reason, source="manual")

    # Stop any matching active leads
    if entry_type == "email":
        matched = Lead.query.filter(db.func.lower(Lead.email) == clean_val).all()
    else:
        matched = Lead.query.filter(db.func.lower(Lead.domain) == clean_val).all()
    for lead in matched:
        lead.status = "unsubscribed"
        lead.verification_status = "invalid"
        lead.verification_reason = "suppressed"
        cancel_pending_sequence(lead.id, reason="manual_suppression")

    db.session.commit()
    flash(f"Added '{clean_val}' ({entry_type}) to Global Suppression List.", "success")
    return redirect(url_for("leads.index", tab="suppression"))


@leads_bp.route("/suppression/<int:entry_id>/delete", methods=["POST"])
@login_required
def suppression_delete(entry_id: int):
    entry = db.session.get(SuppressionList, entry_id)
    if entry:
        db.session.delete(entry)
        db.session.commit()
        flash(f"Removed '{entry.value}' from Suppression List.", "info")
    return redirect(url_for("leads.index", tab="suppression"))
