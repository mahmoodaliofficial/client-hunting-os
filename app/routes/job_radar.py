from flask import (
    Blueprint,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from app.auth import login_required
from app.models import EmailLog, JobRadarLead, WatchlistKeyword, db
from app.services.job_radar import auto_apply_job_radar_lead, run_job_radar_scan
from app.services.personalization import score_and_draft_job_radar
from app.services.settings_service import get_bool_setting, set_setting

job_radar_bp = Blueprint("job_radar", __name__, url_prefix="/job-radar")


@job_radar_bp.route("/")
@login_required
def index():
    counts = {
        "New": JobRadarLead.query.filter_by(status="New").count(),
        "Saved": JobRadarLead.query.filter_by(status="Saved").count(),
        "Applied": JobRadarLead.query.filter_by(status="Applied").count(),
        "Ignored": JobRadarLead.query.filter_by(status="Ignored").count(),
        "Filtered": JobRadarLead.query.filter_by(status="Filtered").count(),
    }
    default_status = "Applied" if counts["Applied"] > 0 else "New"
    status_filter = request.args.get("status", default_status)
    q = request.args.get("q", "").strip()

    query = JobRadarLead.query
    if status_filter == "All":
        query = query.filter(JobRadarLead.status != "Filtered")
    elif status_filter:
        query = query.filter(JobRadarLead.status == status_filter)

    if q:
        like_q = f"%{q}%"
        query = query.filter(
            (JobRadarLead.title.ilike(like_q))
            | (JobRadarLead.snippet.ilike(like_q))
            | (JobRadarLead.matched_keyword.ilike(like_q))
            | (JobRadarLead.source.ilike(like_q))
        )

    posts = query.order_by(JobRadarLead.discovered_at.desc()).limit(80).all()
    watchlists = WatchlistKeyword.query.order_by(WatchlistKeyword.created_at.desc()).all()

    return render_template(
        "job_radar.html",
        posts=posts,
        watchlists=watchlists,
        status_filter=status_filter,
        q=q,
        counts=counts,
        notify_manual_matches=get_bool_setting("job_radar_notify_manual_matches", False),
        auto_applied_total=JobRadarLead.query.filter_by(auto_applied=True).count(),
        campaign_emails_sent=EmailLog.query.filter_by(status="sent").count(),
    )


@job_radar_bp.route("/toggle-manual-alerts", methods=["POST"])
@login_required
def toggle_manual_alerts():
    current = get_bool_setting("job_radar_notify_manual_matches", False)
    set_setting("job_radar_notify_manual_matches", "false" if current else "true")
    db.session.commit()
    flash(
        "Hands-Free Mode ON: you will now ONLY be notified when the bot auto-applies by email or a client replies."
        if current
        else "Manual alerts enabled: you will also be notified when high-score posts have no email address.",
        "info",
    )
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/scan", methods=["POST"])
@login_required
def trigger_scan():
    res = run_job_radar_scan()
    if res["errors"]:
        flash(
            f"Scan finished with warnings: {res['new_matches']} match(es), error: {res['errors'][0]}",
            "warning",
        )
    else:
        flash(
            f"Job Radar scan complete: {res['checked']} evaluated, "
            f"{res['new_matches']} hot match(es), {res['filtered_out']} filtered.",
            "success" if res["new_matches"] > 0 else "info",
        )
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/<int:lead_id>/status", methods=["POST"])
@login_required
def update_status(lead_id: int):
    lead = db.session.get(JobRadarLead, lead_id)
    if not lead:
        if request.is_json:
            return jsonify({"error": "Not found"}), 404
        flash("Job post not found.", "error")
        return redirect(url_for("job_radar.index"))

    new_status = (
        (request.json.get("status") if request.is_json else None)
        or request.form.get("status")
        or "New"
    )
    if new_status in ("New", "Applied", "Saved", "Ignored", "Filtered"):
        lead.status = new_status
        db.session.commit()

    if request.is_json:
        return jsonify({"ok": True, "status": lead.status})
    flash(f"Marked '{lead.title[:45]}...' as {lead.status}.", "info")
    return redirect(url_for("job_radar.index", status=request.args.get("current_status", "New")))


@job_radar_bp.route("/<int:lead_id>/regenerate", methods=["POST"])
@login_required
def regenerate_pitch(lead_id: int):
    lead = db.session.get(JobRadarLead, lead_id)
    if not lead:
        flash("Job post not found.", "error")
        return redirect(url_for("job_radar.index"))
    try:
        res = score_and_draft_job_radar(
            {
                "source": lead.source,
                "matched_keyword": lead.matched_keyword,
                "title": lead.title,
                "author": lead.author,
                "url": lead.url,
                "snippet": lead.snippet,
            }
        )
        lead.relevance_score = res["relevance_score"]
        lead.ai_reasoning = res["reasoning"]
        lead.ai_draft = res["ai_draft"]
        db.session.commit()
        flash("Regenerated AI proposal draft.", "success")
    except Exception as exc:
        flash(f"AI regeneration failed: {exc}", "error")
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/<int:lead_id>/send-now", methods=["POST"])
@login_required
def send_pitch_now(lead_id: int):
    lead = db.session.get(JobRadarLead, lead_id)
    if not lead:
        flash("Job post not found.", "error")
        return redirect(url_for("job_radar.index"))
    ok, msg = auto_apply_job_radar_lead(lead, force=True)
    flash(msg, "success" if ok else "error")
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/watchlists/add", methods=["POST"])
@login_required
def add_watchlist():
    keyword = request.form.get("keyword", "").strip()
    negative_keywords = request.form.get("negative_keywords", "").strip()
    sources = request.form.getlist("sources")
    if not keyword:
        flash("Keyword is required.", "error")
        return redirect(url_for("job_radar.index"))

    wl = WatchlistKeyword(
        keyword=keyword[:200],
        negative_keywords=negative_keywords[:500],
        sources=",".join(sources) if sources else "linkedin,reddit,feeds,social",
        is_active=True,
    )
    db.session.add(wl)
    db.session.commit()
    flash(f"Added Job Radar keyword '{wl.keyword}'.", "success")
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/watchlists/<int:wl_id>/toggle", methods=["POST"])
@login_required
def toggle_watchlist(wl_id: int):
    wl = db.session.get(WatchlistKeyword, wl_id)
    if wl:
        wl.is_active = not wl.is_active
        db.session.commit()
    return redirect(url_for("job_radar.index"))


@job_radar_bp.route("/watchlists/<int:wl_id>/delete", methods=["POST"])
@login_required
def delete_watchlist(wl_id: int):
    wl = db.session.get(WatchlistKeyword, wl_id)
    if wl:
        db.session.delete(wl)
        db.session.commit()
        flash(f"Deleted keyword '{wl.keyword}'.", "info")
    return redirect(url_for("job_radar.index"))
