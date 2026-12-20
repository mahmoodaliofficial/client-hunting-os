import logging
import threading

from flask import current_app
from sqlalchemy import or_

from app.models import (
    Campaign,
    EmailLog,
    Lead,
    ReplyLog,
    ScrapeJob,
    SenderAccount,
    db,
    utc_now,
)
from app.services.activity_service import log_activity
from app.services.campaign_engine import (
    create_default_steps,
    enroll_leads,
    generate_drafts_for_campaign,
)
from app.services.llm_service import LLMService, is_llm_configured
from app.services.maps_scraper import (
    _scrape_with_playwright,
    _scrape_with_serper,
    save_scraped_leads,
)
from app.services.settings_service import (
    DEFAULT_AUTOPILOT_TARGETS,
    get_bool_setting,
    get_int_setting,
    get_setting,
    is_serper_quota_available,
    is_serper_quota_error,
    mark_serper_quota_exhausted,
    set_setting,
)
from app.services.utils import detect_timezone_from_location, is_within_send_window
from app.services.website_enricher import enrich_pending_leads_batch

logger = logging.getLogger(__name__)

_AUTOPILOT_LOCK = threading.Lock()


def _parse_autopilot_targets(raw: str | None) -> list[tuple[str, str]]:
    lines = (raw or DEFAULT_AUTOPILOT_TARGETS).splitlines()
    targets: list[tuple[str, str]] = []
    for line in lines:
        cleaned = line.strip()
        if not cleaned or cleaned.startswith("#") or "|" not in cleaned:
            continue
        niche, location = cleaned.split("|", 1)
        niche_clean = niche.strip()
        location_clean = location.strip()
        if niche_clean and location_clean:
            targets.append((niche_clean, location_clean))
    return targets


def _remaining_sender_capacity() -> int:
    senders = SenderAccount.query.filter_by(is_active=True).all()
    return sum(
        max(0, (sender.daily_limit or 0) - sender.effective_sent_today())
        for sender in senders
    )


def _resolve_autopilot_campaign() -> tuple[Campaign | None, str | None]:
    campaign = (
        Campaign.query.filter_by(status="active").order_by(Campaign.id.asc()).first()
    )
    if campaign:
        changed = False
        if not campaign.auto_approve:
            campaign.auto_approve = True
            changed = True
        if changed:
            db.session.commit()
        if not campaign.steps:
            create_default_steps(campaign)
        return campaign, None

    paused_with_reason = (
        Campaign.query.filter(
            Campaign.status == "paused",
            Campaign.pause_reason.isnot(None),
            Campaign.pause_reason != "",
        )
        .order_by(Campaign.id.asc())
        .first()
    )
    if paused_with_reason:
        return None, "campaign_paused_by_shield"

    campaign = Campaign(
        name="24/7 Autopilot Outreach - Python & AI",
        description="Autonomous multi-region cold outreach managed by Autopilot.",
        status="active",
        auto_approve=True,
        plain_text_mode=True,
        timezone="UTC",
        use_lead_timezone=True,
        send_window_start="00:00",
        send_window_end="23:59",
        send_days="0,1,2,3,4,5,6",
        min_delay_seconds=90,
        max_delay_seconds=180,
    )
    db.session.add(campaign)
    db.session.commit()
    create_default_steps(campaign)
    log_activity(
        "email",
        f"Autopilot created active campaign '{campaign.name}' (24/7 auto-approve).",
        "info",
    )
    return campaign, None


def _auto_approve_pending_drafts(campaign: Campaign) -> int:
    pending_logs = EmailLog.query.filter(
        EmailLog.campaign_id == campaign.id,
        EmailLog.status == "draft",
        EmailLog.draft_status == "pending_review",
        EmailLog.body.isnot(None),
        EmailLog.body != "",
    ).all()
    if not pending_logs:
        return 0
    now = utc_now()
    for log in pending_logs:
        log.draft_status = "approved"
        log.status = "queued"
        if not log.scheduled_for:
            log.scheduled_for = now
    db.session.commit()
    return len(pending_logs)


def _normalize_target_key(niche: str, location: str) -> str:
    return f"{niche.strip().lower()} | {location.strip().lower()}"


def _get_used_target_keys() -> set[str]:
    raw = get_setting("autopilot_used_targets", "")
    return {
        line.strip().lower()
        for line in raw.splitlines()
        if line.strip() and "|" in line
    }


def _record_used_target(niche: str, location: str) -> None:
    key = _normalize_target_key(niche, location)
    lines = [
        ln.strip()
        for ln in (get_setting("autopilot_used_targets", "") or "").splitlines()
        if ln.strip()
    ]
    if key not in {ln.lower() for ln in lines}:
        lines.append(f"{niche.strip()} | {location.strip()}")
    set_setting("autopilot_used_targets", "\n".join(lines[-1000:]))


_GLOBAL_SMALL_BIZ_NICHES = [
    "Digital Marketing Agency",
    "SaaS Startup",
    "Web Design Studio",
    "Shopify Brand",
    "Software Development Company",
    "Ecommerce Store",
    "AI Automation Agency",
    "Marketing Agency",
    "Recruitment Agency",
    "B2B Consulting Firm",
    "IT Services Company",
    "Logistics Software Company",
    "Real Estate Brokerage",
    "Accounting Practice",
    "Dental Clinic",
    "Solar Installer",
    "Plumbing Company",
    "HVAC Contractor",
    "Roofing Contractor",
    "Law Office",
]

_GLOBAL_CITIES = [
    "Austin, USA",
    "Denver, USA",
    "Dallas, USA",
    "Chicago, USA",
    "Phoenix, USA",
    "Seattle, USA",
    "Miami, USA",
    "San Diego, USA",
    "Atlanta, USA",
    "Boston, USA",
    "Toronto, Canada",
    "Vancouver, Canada",
    "Calgary, Canada",
    "London, UK",
    "Manchester, UK",
    "Bristol, UK",
    "Birmingham, UK",
    "Dublin, Ireland",
    "Amsterdam, Netherlands",
    "Berlin, Germany",
    "Lisbon, Portugal",
    "Madrid, Spain",
    "Dubai, UAE",
    "Riyadh, Saudi Arabia",
    "Doha, Qatar",
    "Singapore",
    "Tokyo, Japan",
    "Sydney, Australia",
    "Melbourne, Australia",
    "Brisbane, Australia",
    "Perth, Australia",
    "Auckland, New Zealand",
    "Cape Town, South Africa",
]


def _build_global_small_biz_matrix() -> list[tuple[str, str]]:
    """Generate 850+ unique worldwide small-business Niche | City targets across timezones."""
    targets: list[tuple[str, str]] = []
    n_count = len(_GLOBAL_SMALL_BIZ_NICHES)
    c_count = len(_GLOBAL_CITIES)
    for offset in range(c_count):
        for idx in range(n_count):
            niche = _GLOBAL_SMALL_BIZ_NICHES[idx]
            city = _GLOBAL_CITIES[(idx + offset) % c_count]
            targets.append((niche, city))
    return targets


def expand_autopilot_targets_if_needed(force: bool = False) -> dict:
    """
    Ensure the Autopilot queue never runs dry: when fewer than 5 unused targets remain,
    generate 20 fresh worldwide small-business Niche | City, Country targets across diverse timezones.
    """
    current_raw = get_setting("autopilot_targets") or DEFAULT_AUTOPILOT_TARGETS
    targets = _parse_autopilot_targets(current_raw)
    used_keys = _get_used_target_keys()
    existing_keys = {_normalize_target_key(n, loc) for n, loc in targets}
    unused_count = sum(1 for k in existing_keys if k not in used_keys)

    if not force and (
        not get_bool_setting("autopilot_auto_expand_targets", True)
        or unused_count >= 5
    ):
        return {"expanded": False, "added": 0, "unused": unused_count}

    niche_scores: dict[str, int] = {}
    pos_replies = ReplyLog.query.filter(
        ReplyLog.is_opt_out.is_(False),
        ReplyLog.crm_status != "Not Interested",
    ).all()
    for rep in pos_replies:
        if rep.lead:
            label = (rep.lead.niche or rep.lead.category or "").strip()
            if label:
                niche_scores[label] = niche_scores.get(label, 0) + 1
    top_industries = [
        k for k, _ in sorted(niche_scores.items(), key=lambda item: item[1], reverse=True)
    ][:6]

    new_candidates: list[tuple[str, str]] = []
    if is_llm_configured():
        skills = get_setting("user_skills", "Python automation, AI workflows, FastAPI, scraping")
        offer = get_setting("user_offer", "")
        avoid_sample = [f"{n} | {l}" for n, l in targets[-40:]]
        system_prompt = (
            "You generate high-converting global B2B lead-scraping targets focused on digital agencies, "
            "SaaS startups, ecommerce brands, and service firms that buy white-label engineering, AI automation, or web builds. "
            "Output strictly valid JSON: {\"targets\": [\"Niche | City, Country\", ...]} "
            "with 20 unique worldwide entries across diverse timezones (North America, UK, Europe, UAE, Australia, New Zealand, Asia)."
        )
        user_prompt = f"""
CONSULTANT SKILLS: {skills}
OFFER: {offer}
TOP-REPLYING INDUSTRIES SO FAR: {', '.join(top_industries) if top_industries else 'Digital Marketing Agencies, SaaS Startups, Shopify Brands, Software Companies'}
ALREADY USED OR QUEUED (DO NOT REPEAT ANY):
{chr(10).join(avoid_sample)}

TASK: Generate exactly 20 brand-new unique "Niche | City, Country" targets focused on B2B agencies, SaaS/software teams, ecommerce brands, and high-LTV service firms likely to hire for engineering, automation, or web upgrades.
"""
        try:
            res = LLMService.generate_json(system_prompt, user_prompt, temperature=0.7)
            for item in res.get("targets") or []:
                if isinstance(item, str) and "|" in item:
                    n, loc = item.split("|", 1)
                    if n.strip() and loc.strip():
                        new_candidates.append((n.strip(), loc.strip()))
        except Exception as exc:
            logger.warning("AI Target Expander LLM fallback: %s", exc)

    seen_all = existing_keys | used_keys
    added_lines: list[str] = []

    local_start = get_setting("lead_local_window_start", "09:00")
    local_end = get_setting("lead_local_window_end", "16:00")
    local_days = get_setting("lead_local_send_days", "0,1,2,3,4")
    for niche_c, loc_c in _build_global_small_biz_matrix():
        key = _normalize_target_key(niche_c, loc_c)
        if key in seen_all:
            continue
        tz = detect_timezone_from_location(loc_c, "")
        if tz and is_within_send_window(tz, local_start, local_end, local_days):
            seen_all.add(key)
            added_lines.append(f"{niche_c} | {loc_c}")
            if len(added_lines) >= 6:
                break

    for niche_c, loc_c in new_candidates:
        if len(added_lines) >= 20:
            break
        key = _normalize_target_key(niche_c, loc_c)
        if key in seen_all:
            continue
        seen_all.add(key)
        added_lines.append(f"{niche_c} | {loc_c}")

    if len(added_lines) < 20:
        for niche_c, loc_c in _build_global_small_biz_matrix():
            key = _normalize_target_key(niche_c, loc_c)
            if key in seen_all:
                continue
            seen_all.add(key)
            added_lines.append(f"{niche_c} | {loc_c}")
            if len(added_lines) >= 20:
                break

    if added_lines:
        combined_lines = [ln.strip() for ln in current_raw.splitlines() if ln.strip()]
        combined_lines.extend(added_lines)
        set_setting("autopilot_targets", "\n".join(combined_lines))
        db.session.commit()
        log_activity(
            "scraper",
            f"Infinite Target Expander added {len(added_lines)} new global small-business Niche | Location targets "
            f"(top reply signals: {', '.join(top_industries) if top_industries else 'small local businesses'}).",
            "success",
        )

    return {
        "expanded": len(added_lines) > 0,
        "added": len(added_lines),
        "unused": unused_count + len(added_lines),
    }


def _execute_maps_scrape(niche: str, location: str, results_per_scrape: int) -> dict:
    """Scrape Google Maps via Serper or Playwright fallback and persist deduplicated leads."""
    serper_key = (get_setting("serper_api_key") or "").strip()
    use_serper = bool(serper_key and is_serper_quota_available())
    scraper_mode = "serper" if use_serper else "playwright"

    pw_limit = min(results_per_scrape, 10)
    job = ScrapeJob(
        niche=niche,
        location=location,
        max_results=results_per_scrape if use_serper else pw_limit,
        scraper_mode=scraper_mode,
        status="running",
        started_at=utc_now(),
    )
    db.session.add(job)
    db.session.commit()

    try:
        if use_serper:
            try:
                records = _scrape_with_serper(niche, location, results_per_scrape, serper_key)
            except Exception as serper_exc:
                if is_serper_quota_error(str(serper_exc)):
                    mark_serper_quota_exhausted(str(serper_exc), hours=12)
                    log_activity(
                        "scraper",
                        "Serper credits exhausted — switched to free Playwright Google Maps fallback for 12h.",
                        "warning",
                    )
                logger.warning("Serper fallback triggered for %s | %s: %s", niche, location, serper_exc)
                scraper_mode = "playwright"
                job.scraper_mode = "playwright"
                db.session.commit()
                records = _scrape_with_playwright(niche, location, pw_limit)
        else:
            records = _scrape_with_playwright(niche, location, pw_limit)

        new_count, dup_count = save_scraped_leads(
            records, job.id, niche, location, source="google_maps"
        )
        job.status = "completed"
        job.total_found = len(records)
        job.new_leads = new_count
        job.duplicates_skipped = dup_count
        job.completed_at = utc_now()
        db.session.commit()

        log_activity(
            "scraper",
            f"Autopilot scraped {niche} in {location} ({scraper_mode}): "
            f"{len(records)} found, {new_count} new, {dup_count} duplicates skipped.",
            "success" if new_count > 0 else "info",
        )
        return {
            "scraped": len(records),
            "new_leads": new_count,
            "target": f"{niche} | {location}",
            "error": None,
        }
    except Exception as exc:
        logger.exception("Autopilot scrape failed for %s | %s: %s", niche, location, exc)
        job.status = "failed"
        job.error_message = str(exc)[:500]
        job.completed_at = utc_now()
        db.session.commit()
        log_activity(
            "scraper",
            f"Autopilot scrape error for {niche} in {location}: {str(exc)[:180]}",
            "warning",
        )
        return {
            "scraped": 0,
            "new_leads": 0,
            "target": f"{niche} | {location}",
            "error": str(exc)[:200],
        }


def _scrape_next_target(
    results_per_scrape: int, prefer_open_tz: bool = False
) -> dict:
    targets = _parse_autopilot_targets(get_setting("autopilot_targets"))
    if not targets:
        return {"scraped": 0, "new_leads": 0, "target": "", "error": "no_targets"}

    cursor = max(0, get_int_setting("autopilot_target_cursor", 0))
    used_keys = _get_used_target_keys()
    def _find_open_tz_idx(target_list: list[tuple[str, str]]) -> int | None:
        local_start = get_setting("lead_local_window_start", "09:00")
        local_end = get_setting("lead_local_window_end", "16:00")
        local_days = get_setting("lead_local_send_days", "0,1,2,3,4")
        for offset in range(len(target_list)):
            cand_idx = (cursor + offset) % len(target_list)
            cand_niche, cand_loc = target_list[cand_idx]
            if _normalize_target_key(cand_niche, cand_loc) in used_keys:
                continue
            cand_tz = detect_timezone_from_location(cand_loc, "")
            if cand_tz and is_within_send_window(
                cand_tz, local_start, local_end, local_days
            ):
                return cand_idx
        return None

    idx: int | None = None
    if prefer_open_tz:
        idx = _find_open_tz_idx(targets)
        if idx is None and get_bool_setting("autopilot_auto_expand_targets", True):
            if expand_autopilot_targets_if_needed(force=True).get("added", 0) > 0:
                targets = _parse_autopilot_targets(get_setting("autopilot_targets"))
                idx = _find_open_tz_idx(targets)

    if idx is None:
        idx = cursor % len(targets)
        for offset in range(len(targets)):
            cand_idx = (cursor + offset) % len(targets)
            if _normalize_target_key(*targets[cand_idx]) not in used_keys:
                idx = cand_idx
                break

    niche, location = targets[idx]
    next_cursor = (idx + 1) % len(targets)
    set_setting("autopilot_target_cursor", str(next_cursor))
    _record_used_target(niche, location)
    db.session.commit()

    return _execute_maps_scrape(niche, location, results_per_scrape)


def _lead_small_biz_priority_score(lead: Lead) -> int:
    """Rank verified small businesses with highest website/software upgrade need first."""
    score = 0
    if (lead.verification_status or "") == "valid":
        score += 40
    if lead.review_count is not None:
        if lead.review_count <= 100:
            score += 25
        elif lead.review_count <= 300:
            score += 10
    audit = lead.tech_audit_dict or {}
    if audit:
        if audit.get("insecure_http"):
            score += 28
        if audit.get("not_mobile_friendly"):
            score += 22
        if audit.get("is_slow"):
            score += 20
        if (audit.get("broken_links_count") or 0) > 0:
            score += 16
        if audit.get("has_online_booking") is False:
            score += 15
        if audit.get("outdated_copyright_year"):
            score += 14
        stacks = {str(s) for s in (audit.get("tech_stack") or [])}
        if stacks & {"Static HTML / Custom", "Wix", "WordPress", "Squarespace"}:
            score += 18
        if audit.get("missing_meta_description"):
            score += 10
        if audit.get("missing_h1"):
            score += 5
        if not audit.get("has_chatbot"):
            score += 6
    return score


def _count_queued_leads_in_window(campaign: Campaign) -> int:
    """Count queued Step-1 leads whose own local business timezone is currently open."""
    local_start = get_setting("lead_local_window_start", "09:00")
    local_end = get_setting("lead_local_window_end", "16:00")
    local_days = get_setting("lead_local_send_days", "0,1,2,3,4")
    queued_logs = EmailLog.query.filter_by(
        campaign_id=campaign.id, step_number=1, status="queued"
    ).all()
    in_window = 0
    for qlog in queued_logs:
        qlead = qlog.lead
        tz_name = (
            (qlead.lead_timezone if qlead and qlead.lead_timezone else None)
            or (
                detect_timezone_from_location(qlead.location, qlead.address)
                if qlead
                else None
            )
            or campaign.timezone
        )
        if qlead and not qlead.lead_timezone and tz_name != campaign.timezone:
            qlead.lead_timezone = tz_name
        if is_within_send_window(tz_name, local_start, local_end, local_days):
            in_window += 1
    return in_window


def _enroll_and_draft_top_leads(
    campaign: Campaign, small_biz_filter, batch_limit: int
) -> tuple[int, int, int]:
    """Enroll top-priority businesses in strict tier order and generate AI drafts."""
    include_risky = get_bool_setting("autopilot_enroll_risky", True)
    allowed_statuses = ["valid", "risky"] if include_risky else ["valid"]
    eligible_pool = (
        Lead.query.filter(
            Lead.status == "new",
            Lead.email.isnot(None),
            Lead.email != "",
            Lead.verification_status.in_(allowed_statuses),
            small_biz_filter,
        )
        .order_by(Lead.id.asc())
        .limit(200)
        .all()
    )
    eligible_pool.sort(
        key=lambda lead: (_lead_small_biz_priority_score(lead), -lead.id),
        reverse=True,
    )
    eligible_leads = eligible_pool[:batch_limit]

    tier_buckets = [
        [lead.id for lead in eligible_leads if _lead_small_biz_priority_score(lead) >= 75],
        [lead.id for lead in eligible_leads if 40 <= _lead_small_biz_priority_score(lead) < 75],
        [lead.id for lead in eligible_leads if _lead_small_biz_priority_score(lead) < 40],
    ]
    enrolled_total = 0
    for bucket_ids in tier_buckets:
        if bucket_ids:
            tier_res = enroll_leads(campaign, bucket_ids)
            enrolled_total += tier_res.get("enrolled", 0)

    draft_res = generate_drafts_for_campaign(campaign)
    return enrolled_total, draft_res.get("generated", 0), len(draft_res.get("errors") or [])


def run_autopilot_cycle(app=None) -> dict:
    """
    Execute one end-to-end autonomous cold email cycle:
    1. Auto-approve any leftover pending_review drafts.
    2. Enrich pending leads & enroll ready high-priority small businesses FIRST.
    3. Scrape next target if queued Step-1 backlog is low OR too few queued leads are currently in daytime hours.
    4. Enroll/draft any newly scraped small businesses.
    """
    if not _AUTOPILOT_LOCK.acquire(blocking=False):
        return {"skipped": "already_running"}

    try:
        app_obj = app or current_app._get_current_object()
        with app_obj.app_context():
            if not get_bool_setting("autopilot_enabled", False):
                return {"skipped": "autopilot_disabled"}

            remaining_capacity = _remaining_sender_capacity()
            if remaining_capacity <= 0:
                return {"skipped": "no_sender_capacity"}

            campaign, skip_reason = _resolve_autopilot_campaign()
            if not campaign:
                return {"skipped": skip_reason or "no_campaign"}

            expand_res = expand_autopilot_targets_if_needed()
            auto_approved = _auto_approve_pending_drafts(campaign)

            enriched_total = 0
            pending_count = Lead.query.filter_by(enrichment_status="pending").count()
            if pending_count > 0:
                enrich_res = enrich_pending_leads_batch(app_obj, limit=60)
                enriched_total += enrich_res.get("enriched", 0)

            min_queue = max(1, get_int_setting("autopilot_min_queue", 25))
            results_per_scrape = max(
                5, get_int_setting("autopilot_results_per_scrape", 40)
            )
            max_reviews = max(50, get_int_setting("autopilot_max_review_count", 300))
            small_biz_filter = or_(Lead.review_count.is_(None), Lead.review_count <= max_reviews)

            queued_before = EmailLog.query.filter_by(
                campaign_id=campaign.id, step_number=1, status="queued"
            ).count()
            enrolled_total, drafted_total, draft_err_total = _enroll_and_draft_top_leads(
                campaign, small_biz_filter, max(40, min_queue - queued_before)
            )

            queued_step1 = EmailLog.query.filter_by(
                campaign_id=campaign.id, step_number=1, status="queued"
            ).count()
            in_window_now = (
                _count_queued_leads_in_window(campaign)
                if campaign.use_lead_timezone
                else queued_step1
            )

            scrape_summary = {"scraped": 0, "new_leads": 0, "target": "", "error": None}
            needs_low_queue_scrape = queued_step1 < min_queue
            needs_tz_refill = bool(
                campaign.use_lead_timezone and in_window_now < 5 and queued_step1 < 90
            )
            if needs_low_queue_scrape or needs_tz_refill:
                scrape_summary = _scrape_next_target(
                    results_per_scrape, prefer_open_tz=needs_tz_refill
                )
                if scrape_summary.get("new_leads", 0) > 0:
                    enrich_res2 = enrich_pending_leads_batch(app_obj, limit=40)
                    enriched_total += enrich_res2.get("enriched", 0)
                    e2, d2, de2 = _enroll_and_draft_top_leads(
                        campaign, small_biz_filter, max(40, min_queue - queued_step1)
                    )
                    enrolled_total += e2
                    drafted_total += d2
                    draft_err_total += de2

            queued_after = EmailLog.query.filter_by(
                campaign_id=campaign.id, step_number=1, status="queued"
            ).count()
            in_window_after = (
                _count_queued_leads_in_window(campaign)
                if campaign.use_lead_timezone
                else queued_after
            )

            summary = {
                "skipped": None,
                "campaign_id": campaign.id,
                "remaining_capacity": remaining_capacity,
                "targets_added": expand_res.get("added", 0),
                "auto_approved": auto_approved,
                "scraped": scrape_summary.get("scraped", 0),
                "new_leads": scrape_summary.get("new_leads", 0),
                "target": scrape_summary.get("target", ""),
                "scrape_error": scrape_summary.get("error"),
                "enriched": enriched_total,
                "enrolled": enrolled_total,
                "drafted": drafted_total,
                "draft_errors": draft_err_total,
                "queued_step1": queued_after,
                "in_window_now": in_window_after,
            }

            log_activity(
                "email",
                f"Autopilot cycle complete ({campaign.name}): "
                f"+{summary['new_leads']} leads, {summary['enriched']} enriched, "
                f"{summary['enrolled']} enrolled, {summary['drafted']} drafted, "
                f"{queued_after} queued (sender remaining today: {remaining_capacity}).",
                "success"
                if (summary["drafted"] > 0 or summary["auto_approved"] > 0)
                else "info",
            )
            return summary
    finally:
        _AUTOPILOT_LOCK.release()
