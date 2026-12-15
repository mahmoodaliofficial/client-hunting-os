from flask import Blueprint, flash, redirect, render_template, request, url_for

from app.auth import login_required
from app.models import ReplyLog, db
from app.services.imap_monitor import poll_all_imap_accounts
from app.services.reply_brain import send_ai_reply

replies_bp = Blueprint("replies", __name__, url_prefix="/replies")


@replies_bp.route("/")
@login_required
def index():
    crm_filter = request.args.get("crm_status", "All")
    q = request.args.get("q", "").strip()

    query = ReplyLog.query
    if crm_filter != "All":
        query = query.filter(ReplyLog.crm_status == crm_filter)
    if q:
        like_q = f"%{q}%"
        query = query.filter(
            (ReplyLog.from_email.ilike(like_q))
            | (ReplyLog.subject.ilike(like_q))
            | (ReplyLog.snippet.ilike(like_q))
        )

    replies = query.order_by(ReplyLog.received_at.desc()).limit(100).all()
    counts = {
        "All": ReplyLog.query.count(),
        "New": ReplyLog.query.filter_by(crm_status="New").count(),
        "Interested": ReplyLog.query.filter_by(crm_status="Interested").count(),
        "Call Booked": ReplyLog.query.filter_by(crm_status="Call Booked").count(),
        "Not Interested": ReplyLog.query.filter_by(crm_status="Not Interested").count(),
    }

    return render_template(
        "replies.html",
        replies=replies,
        crm_filter=crm_filter,
        q=q,
        counts=counts,
    )


@replies_bp.route("/<int:reply_id>/status", methods=["POST"])
@login_required
def update_crm_status(reply_id: int):
    reply = db.session.get(ReplyLog, reply_id)
    if not reply:
        flash("Reply not found.", "error")
        return redirect(url_for("replies.index"))

    new_status = request.form.get("crm_status", "New")
    if new_status in ("New", "Interested", "Call Booked", "Not Interested"):
        reply.crm_status = new_status
        db.session.commit()
        flash(f"Updated CRM tag to '{new_status}'.", "success")
    return redirect(url_for("replies.index"))


@replies_bp.route("/<int:reply_id>/send-reply", methods=["POST"])
@login_required
def send_reply(reply_id: int):
    reply = db.session.get(ReplyLog, reply_id)
    if not reply:
        flash("Reply not found.", "error")
        return redirect(url_for("replies.index"))

    mode = request.form.get("mode", "ai_draft")
    custom_body = request.form.get("reply_body", "")
    ok, msg = send_ai_reply(
        reply,
        mode=mode,
        custom_body=custom_body if mode != "booking_link" or custom_body.strip() else None,
    )
    flash(msg, "success" if ok else "error")
    return redirect(url_for("replies.index"))


@replies_bp.route("/sync", methods=["POST"])
@login_required
def sync_imap():
    res = poll_all_imap_accounts()
    if res["errors"]:
        flash(
            f"IMAP sync partial errors: {res['errors'][0]} "
            f"({res['replies']} replies, {res['bounces']} bounces).",
            "warning",
        )
    else:
        flash(
            f"Checked {res['accounts_checked']} IMAP account(s): "
            f"{res['replies']} new reply(ies), {res['bounces']} bounce(s).",
            "success",
        )
    return redirect(url_for("replies.index"))
