import os
import threading
import uuid

from flask import (
    Blueprint,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    url_for,
)
from werkzeug.utils import secure_filename

from app.auth import login_required
from app.models import Lead, ScrapeJob, db
from app.services.csv_importer import (
    STANDARD_FIELDS,
    import_leads_from_file,
    inspect_upload,
)
from app.services.maps_scraper import launch_scrape_job_async
from app.services.settings_service import get_setting
from app.services.website_enricher import enrich_pending_leads_batch

scraper_bp = Blueprint("scraper", __name__, url_prefix="/scraper")


@scraper_bp.route("/")
@login_required
def index():
    jobs = ScrapeJob.query.order_by(ScrapeJob.created_at.desc()).limit(15).all()
    pending_enrich = Lead.query.filter_by(enrichment_status="pending").count()
    unverified_email = Lead.query.filter(
        Lead.email.isnot(None),
        Lead.email != "",
        Lead.verification_status == "unverified",
    ).count()
    default_mode = get_setting("scraper_mode", "playwright")
    return render_template(
        "scraper.html",
        jobs=jobs,
        pending_enrich=pending_enrich,
        unverified_email=unverified_email,
        default_mode=default_mode,
        upload_preview=None,
        standard_fields=STANDARD_FIELDS,
    )


@scraper_bp.route("/google-maps", methods=["POST"])
@login_required
def launch_google_maps():
    niche = request.form.get("niche", "").strip()
    location = request.form.get("location", "").strip()
    scraper_mode = request.form.get("scraper_mode", "playwright").strip().lower()
    try:
        max_results = max(1, min(int(request.form.get("max_results", 30)), 200))
    except ValueError:
        max_results = 30

    if not niche or not location:
        flash("Please provide both Niche/Keyword and Location.", "error")
        return redirect(url_for("scraper.index"))

    job = ScrapeJob(
        niche=niche,
        location=location,
        max_results=max_results,
        scraper_mode=scraper_mode,
        status="queued",
    )
    db.session.add(job)
    db.session.commit()

    app_obj = current_app._get_current_object()
    launch_scrape_job_async(app_obj, job.id)
    flash(
        f"Started Google Maps scrape #{job.id}: '{niche}' in '{location}' (max {max_results}).",
        "success",
    )
    return redirect(url_for("scraper.index"))


@scraper_bp.route("/jobs-partial")
@login_required
def jobs_partial():
    jobs = ScrapeJob.query.order_by(ScrapeJob.created_at.desc()).limit(15).all()
    return render_template("partials/scrape_jobs_table.html", jobs=jobs)


@scraper_bp.route("/enrich-all", methods=["POST"])
@login_required
def enrich_all():
    app_obj = current_app._get_current_object()
    if request.form.get("sync") == "1":
        res = enrich_pending_leads_batch(app_obj, limit=100)
        flash(
            f"Enrich & Verify complete: {res['enriched']} enriched, {res['failed']} failed/no website.",
            "success",
        )
    else:
        t = threading.Thread(
            target=enrich_pending_leads_batch,
            args=(app_obj, 100),
            name="enrich-batch",
            daemon=True,
        )
        t.start()
        flash(
            "Website Enricher & Email Verifier started in the background (up to 100 pending leads).",
            "success",
        )
    return redirect(url_for("scraper.index"))


@scraper_bp.route("/upload-preview", methods=["POST"])
@login_required
def upload_preview():
    file_obj = request.files.get("lead_file")
    if not file_obj or not file_obj.filename:
        flash("Select a .csv or .xlsx file first.", "error")
        return redirect(url_for("scraper.index"))

    original_name = secure_filename(file_obj.filename)
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in (".csv", ".xlsx", ".xlsm"):
        flash("Unsupported file type. Upload a .csv or .xlsx file.", "error")
        return redirect(url_for("scraper.index"))

    temp_filename = f"{uuid.uuid4().hex}_{original_name}"
    filepath = os.path.join(current_app.config["UPLOAD_FOLDER"], temp_filename)
    file_obj.save(filepath)

    try:
        preview = inspect_upload(filepath)
    except Exception as exc:
        if os.path.exists(filepath):
            os.remove(filepath)
        flash(f"Could not parse uploaded file: {exc}", "error")
        return redirect(url_for("scraper.index"))

    jobs = ScrapeJob.query.order_by(ScrapeJob.created_at.desc()).limit(15).all()
    pending_enrich = Lead.query.filter_by(enrichment_status="pending").count()
    unverified_email = Lead.query.filter(
        Lead.email.isnot(None),
        Lead.email != "",
        Lead.verification_status == "unverified",
    ).count()

    return render_template(
        "scraper.html",
        jobs=jobs,
        pending_enrich=pending_enrich,
        unverified_email=unverified_email,
        default_mode=get_setting("scraper_mode", "playwright"),
        upload_preview={
            "temp_filename": temp_filename,
            "original_name": original_name,
            **preview,
        },
        standard_fields=STANDARD_FIELDS,
    )


@scraper_bp.route("/upload-confirm", methods=["POST"])
@login_required
def upload_confirm():
    temp_filename = secure_filename(request.form.get("temp_filename", ""))
    if not temp_filename:
        flash("Upload session expired. Please upload the file again.", "error")
        return redirect(url_for("scraper.index"))

    filepath = os.path.join(current_app.config["UPLOAD_FOLDER"], temp_filename)
    if not os.path.exists(filepath):
        flash("Temporary uploaded file was not found. Please upload again.", "error")
        return redirect(url_for("scraper.index"))

    column_map = {
        field_key: request.form.get(f"map_{field_key}", "").strip()
        for field_key, _ in STANDARD_FIELDS
    }
    default_niche = request.form.get("default_niche", "").strip()
    default_location = request.form.get("default_location", "").strip()

    try:
        res = import_leads_from_file(
            filepath=filepath,
            column_map=column_map,
            default_niche=default_niche,
            default_location=default_location,
        )
        flash(
            f"Bulk Import: {res['imported']} imported, {res['duplicates']} duplicate(s) skipped, "
            f"{res['skipped']} invalid row(s) skipped.",
            "success",
        )
    except Exception as exc:
        flash(f"Import failed: {exc}", "error")
        return redirect(url_for("scraper.index"))

    return redirect(url_for("leads.index"))
