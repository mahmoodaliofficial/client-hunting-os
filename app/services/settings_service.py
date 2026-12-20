from datetime import datetime, timedelta
from flask import current_app
from app.models import AppSetting, db, utc_now

DEFAULT_JOB_RADAR_FEEDS = "\n".join(
    [
        "https://www.reddit.com/r/forhire/new.json?limit=25",
        "https://www.reddit.com/r/freelance_forhire/new.json?limit=25",
        "https://www.reddit.com/r/slavelabour/new.json?limit=25",
        "https://www.reddit.com/r/DoneDirtCheap/new.json?limit=25",
        "https://hn.algolia.com/api/v1/search_by_date?tags=comment&query=%22SEEKING+FREELANCER%22&hitsPerPage=30",
        "https://www.freelancer.com/api/projects/0.1/projects/active/?query=website%20OR%20python%20OR%20shopify%20OR%20app%20OR%20ai&limit=25&full_description=true&job_details=true",
        "https://www.freelancer.com/rss.xml",
        "https://mastodon.social/api/v1/timelines/tag/freelance?limit=20",
        "https://mastodon.social/api/v1/timelines/tag/hiring?limit=20",
        "https://api.github.com/search/issues?q=is:issue+is:open+%22freelance%22+OR+%22bounty%22&sort=updated&per_page=20",
        "https://dev.to/api/articles?tag=hiring&per_page=20",
        "https://remoteok.com/api",
        "https://weworkremotely.com/remote-jobs.rss",
        "https://remotive.com/api/remote-jobs?limit=30",
        "https://himalayas.app/jobs/api?limit=30",
        "https://jobicy.com/api/v2/remote-jobs?count=30",
    ]
)

DEFAULT_AUTOPILOT_TARGETS = "\n".join(
    [
        "Plumbing Company | Austin, USA",
        "Roofing Contractor | Denver, USA",
        "Dental Clinic | Manchester, UK",
        "Auto Repair Shop | Toronto, Canada",
        "Shopify Brand | London, UK",
        "Landscaping Company | Melbourne, Australia",
        "HVAC Contractor | Dallas, USA",
        "Cleaning Service | London, UK",
        "Hair Salon | Dublin, Ireland",
        "Marketing Agency | Toronto, Canada",
        "Physiotherapy Clinic | Auckland, New Zealand",
        "Local Restaurant | Chicago, USA",
        "Veterinary Clinic | Vancouver, Canada",
        "Interior Design Studio | Dubai, UAE",
        "Web Design Studio | Sydney, Australia",
        "Fitness Studio | Sydney, Australia",
        "Moving Company | Phoenix, USA",
        "Catering Service | Bristol, UK",
        "Electrical Contractor | Seattle, USA",
        "SaaS Startup | Berlin, Germany",
        "Pet Grooming | Calgary, Canada",
        "Chiropractor | Brisbane, Australia",
        "Construction Contractor | Birmingham, UK",
        "Car Detailing | Miami, USA",
        "Ecommerce Store | Amsterdam, Netherlands",
        "Bakery | Amsterdam, Netherlands",
        "Boutique Hotel | Lisbon, Portugal",
        "Accounting Practice | Singapore",
        "Real Estate Agency | Cape Town, South Africa",
        "Solar Installer | San Diego, USA",
    ]
)

DEFAULTS: dict[str, str] = {
    "llm_provider": "gemini",
    "gemini_api_key": "",
    "gemini_model": "gemini-3.5-flash-lite",
    "openai_api_key": "",
    "openai_model": "gpt-4o-mini",
    "sender_name": "Alex",
    "sender_title": "Automation & Full-Stack Engineer",
    "user_skills": "Python automation, web scraping, AI workflows, Flask, Next.js, API integrations",
    "user_offer": "I build custom Python automation pipelines, lead/data scrapers, and AI workflows that save agencies and founders 15+ hours a week.",
    "portfolio_links": "https://github.com/your-handle",
    "cta_preference": "Open to a quick 10-minute chat this week if automating this is on your radar?",
    "scraper_mode": "playwright",
    "serper_api_key": "",
    "serper_credit_exhausted_until": "",
    "tavily_api_key": "",
    "tavily_exhausted_until": "",
    "tavily_next_allowed_at": "",
    "brave_search_api_key": "",
    "brave_exhausted_until": "",
    "outscraper_api_key": "",
    "google_cse_api_key": "",
    "google_cse_cx": "",
    "skip_generic_prefixes": "true",
    "default_timezone": "America/New_York",
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "whatsapp_phone": "",
    "whatsapp_api_key": "",
    "wa_cloud_enabled": "false",
    "wa_cloud_phone_number_id": "",
    "wa_cloud_access_token": "",
    "wa_cloud_template_name": "pk_intro_permission",
    "wa_cloud_template_lang": "en",
    "wa_cloud_webhook_verify_token": "",
    "wa_cloud_daily_limit": "15",
    "wa_email_noreply_hours": "48",
    "wa_queue_public_url": "http://157.151.220.228:8050/leads/whatsapp-queue",
    "pk_starter_autopilot_enabled": "true",
    "pk_starter_last_scrape_at": "",
    "ntfy_topic": "",
    "daily_report_hour": "18",
    "imap_poll_minutes": "5",
    "job_radar_poll_minutes": "30",
    "job_radar_min_score": "7",
    "job_radar_max_age_hours": "3",
    "job_radar_feeds": DEFAULT_JOB_RADAR_FEEDS,
    "brevo_api_key": "",
    "brevo_webhook_secret": "",
    "autopilot_enabled": "false",
    "autopilot_targets": DEFAULT_AUTOPILOT_TARGETS,
    "autopilot_target_cursor": "0",
    "autopilot_min_queue": "25",
    "autopilot_results_per_scrape": "40",
    "autopilot_enroll_risky": "true",
    "job_radar_auto_apply_enabled": "true",
    "job_radar_auto_apply_min_score": "7",
    "job_radar_reserved_daily_sends": "15",
    "job_radar_notify_manual_matches": "false",
    "job_radar_notify_vip_manual_dm": "false",
    "job_radar_vip_min_score": "8",
    "job_radar_skip_github_auto_apply": "false",
    "booking_link": "",
    "auto_send_booking_reply": "false",
    "reply_bcc_email": "",
    "autopilot_auto_expand_targets": "true",
    "autopilot_used_targets": "",
    "lead_local_window_start": "09:00",
    "lead_local_window_end": "16:00",
    "lead_local_send_days": "0,1,2,3,4",
    "ab_optimizer_min_sends": "200",
    "telegram_last_update_id": "0",
}


def ensure_default_settings(initial_env: dict[str, str] | None = None) -> None:
    """Seed missing settings rows once without overwriting user-saved values."""
    env_map = initial_env or {}
    existing = {row.key: row for row in AppSetting.query.all()}
    changed = False
    for key, default_val in DEFAULTS.items():
        env_val = env_map.get(key, "")
        target_val = env_val if env_val else default_val
        if key not in existing:
            db.session.add(AppSetting(key=key, value=target_val))
            changed = True
        elif not (existing[key].value or "").strip() and env_val:
            existing[key].value = env_val
            changed = True
    if changed:
        db.session.commit()


def get_setting(key: str, default: str | None = None) -> str:
    row = AppSetting.query.filter_by(key=key).first()
    if row is not None and row.value is not None and row.value != "":
        return row.value
    try:
        env_defaults = current_app.config.get("INITIAL_ENV_SETTINGS", {})
        if key in env_defaults and env_defaults[key]:
            return env_defaults[key]
    except RuntimeError:
        pass
    if default is not None:
        return default
    return DEFAULTS.get(key, "")


def get_bool_setting(key: str, default: bool = False) -> bool:
    raw = get_setting(key, "true" if default else "false").strip().lower()
    return raw in ("1", "true", "yes", "on")


def get_int_setting(key: str, default: int = 0) -> int:
    raw = get_setting(key, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        return default


def set_setting(key: str, value: str | None) -> AppSetting:
    row = AppSetting.query.filter_by(key=key).first()
    clean_val = "" if value is None else str(value).strip()
    if row is None:
        row = AppSetting(key=key, value=clean_val)
        db.session.add(row)
    else:
        row.value = clean_val
    return row


def get_all_settings() -> dict[str, str]:
    merged = dict(DEFAULTS)
    try:
        env_defaults = current_app.config.get("INITIAL_ENV_SETTINGS", {})
        for k, v in env_defaults.items():
            if v:
                merged[k] = v
    except RuntimeError:
        pass
    for row in AppSetting.query.all():
        if row.value is not None and row.value != "":
            merged[row.key] = row.value
        elif row.key not in merged:
            merged[row.key] = ""
    return merged


def _is_past_timestamp(setting_key: str) -> bool:
    raw = (get_setting(setting_key) or "").strip()
    if not raw:
        return True
    try:
        return utc_now() >= datetime.fromisoformat(raw)
    except Exception:
        return True


def _is_search_quota_available(api_key_setting: str, cooldown_setting: str) -> bool:
    if not (get_setting(api_key_setting) or "").strip():
        return False
    return _is_past_timestamp(cooldown_setting)


def _mark_search_quota_exhausted(cooldown_setting: str, hours: int = 12) -> None:
    until_dt = utc_now() + timedelta(hours=max(1, hours))
    set_setting(cooldown_setting, until_dt.isoformat())
    db.session.commit()


def is_serper_quota_error(err_text: str | None) -> bool:
    lower = (err_text or "").lower()
    return any(
        tok in lower
        for tok in (
            "not enough credits",
            "insufficient credits",
            "credit",
            "quota",
            "http 402",
            "http 400",
            "http 429",
        )
    )


def is_serper_quota_available() -> bool:
    return _is_search_quota_available("serper_api_key", "serper_credit_exhausted_until")


def mark_serper_quota_exhausted(reason: str = "", hours: int = 12) -> None:
    _mark_search_quota_exhausted("serper_credit_exhausted_until", hours=hours)


def is_tavily_quota_available() -> bool:
    return _is_search_quota_available("tavily_api_key", "tavily_exhausted_until")


def mark_tavily_quota_exhausted(hours: int = 24) -> None:
    _mark_search_quota_exhausted("tavily_exhausted_until", hours=hours)


def is_brave_quota_available() -> bool:
    return _is_search_quota_available("brave_search_api_key", "brave_exhausted_until")


def mark_brave_quota_exhausted(hours: int = 24) -> None:
    _mark_search_quota_exhausted("brave_exhausted_until", hours=hours)


def is_search_batch_due(next_setting: str = "tavily_next_allowed_at") -> bool:
    return _is_past_timestamp(next_setting)


def mark_search_batch_ran(next_setting: str = "tavily_next_allowed_at", minutes: int = 90) -> None:
    next_dt = utc_now() + timedelta(minutes=max(5, minutes))
    set_setting(next_setting, next_dt.isoformat())
    db.session.commit()
