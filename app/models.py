import json
from datetime import date, datetime, timezone
from flask_sqlalchemy import SQLAlchemy

db = SQLAlchemy()


def utc_now() -> datetime:
    """Return current UTC timestamp as naive datetime for consistent SQLite/PostgreSQL storage."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


class SenderAccount(db.Model):
    __tablename__ = "sender_accounts"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(255), nullable=False, unique=True, index=True)
    provider = db.Column(db.String(20), nullable=False, default="smtp")  # smtp | brevo
    is_active = db.Column(db.Boolean, nullable=False, default=True)

    daily_limit = db.Column(db.Integer, nullable=False, default=20)
    sent_today = db.Column(db.Integer, nullable=False, default=0)
    last_reset_date = db.Column(db.Date, nullable=False, default=utc_today)
    next_available_at = db.Column(db.DateTime, nullable=True)

    # Brevo
    brevo_api_key = db.Column(db.String(255), nullable=True)

    # SMTP
    smtp_host = db.Column(db.String(255), nullable=True)
    smtp_port = db.Column(db.Integer, nullable=False, default=587)
    smtp_username = db.Column(db.String(255), nullable=True)
    smtp_password = db.Column(db.String(255), nullable=True)
    smtp_use_tls = db.Column(db.Boolean, nullable=False, default=True)
    smtp_use_ssl = db.Column(db.Boolean, nullable=False, default=False)

    # IMAP (Reply & Bounce Monitor)
    imap_host = db.Column(db.String(255), nullable=True)
    imap_port = db.Column(db.Integer, nullable=False, default=993)
    imap_username = db.Column(db.String(255), nullable=True)
    imap_password = db.Column(db.String(255), nullable=True)
    imap_use_ssl = db.Column(db.Boolean, nullable=False, default=True)
    last_imap_check_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    email_logs = db.relationship("EmailLog", back_populates="sender_account")

    def effective_sent_today(self) -> int:
        if self.last_reset_date != utc_today():
            return 0
        return self.sent_today or 0


class ScrapeJob(db.Model):
    __tablename__ = "scrape_jobs"

    id = db.Column(db.Integer, primary_key=True)
    niche = db.Column(db.String(200), nullable=False)
    location = db.Column(db.String(200), nullable=False)
    max_results = db.Column(db.Integer, nullable=False, default=30)
    scraper_mode = db.Column(db.String(30), nullable=False, default="playwright")
    status = db.Column(db.String(30), nullable=False, default="queued", index=True)
    total_found = db.Column(db.Integer, nullable=False, default=0)
    new_leads = db.Column(db.Integer, nullable=False, default=0)
    duplicates_skipped = db.Column(db.Integer, nullable=False, default=0)
    error_message = db.Column(db.Text, nullable=True)
    started_at = db.Column(db.DateTime, nullable=True)
    completed_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    leads = db.relationship("Lead", back_populates="scrape_job")


class Lead(db.Model):
    __tablename__ = "leads"

    id = db.Column(db.Integer, primary_key=True)
    scrape_job_id = db.Column(
        db.Integer, db.ForeignKey("scrape_jobs.id", ondelete="SET NULL"), nullable=True
    )
    source = db.Column(db.String(50), nullable=False, default="google_maps")

    business_name = db.Column(db.String(255), nullable=False, index=True)
    first_name = db.Column(db.String(120), nullable=True)
    last_name = db.Column(db.String(120), nullable=True)
    email = db.Column(db.String(255), nullable=True, index=True)
    phone = db.Column(db.String(80), nullable=True)
    website = db.Column(db.String(500), nullable=True)
    domain = db.Column(db.String(255), nullable=True, index=True)

    category = db.Column(db.String(200), nullable=True)
    niche = db.Column(db.String(200), nullable=True, index=True)
    location = db.Column(db.String(200), nullable=True)
    address = db.Column(db.String(500), nullable=True)
    rating = db.Column(db.Float, nullable=True)
    review_count = db.Column(db.Integer, nullable=True)
    google_maps_url = db.Column(db.String(1000), nullable=True)

    # Website enrichment fields
    enrichment_status = db.Column(
        db.String(30), nullable=False, default="pending", index=True
    )
    page_title = db.Column(db.String(500), nullable=True)
    meta_description = db.Column(db.Text, nullable=True)
    website_context = db.Column(db.Text, nullable=True)
    tech_audit = db.Column(db.Text, nullable=True)  # JSON object string
    social_links = db.Column(db.Text, nullable=True)  # JSON object string
    enriched_at = db.Column(db.DateTime, nullable=True)

    # Local timezone auto-detected from location/address
    lead_timezone = db.Column(db.String(64), nullable=True, index=True)

    # Verification shield fields
    verification_status = db.Column(
        db.String(30), nullable=False, default="unverified", index=True
    )
    verification_reason = db.Column(db.String(255), nullable=True)
    verified_at = db.Column(db.DateTime, nullable=True)

    # Lifecycle status: new | in_campaign | replied | bounced | unsubscribed | completed
    status = db.Column(db.String(30), nullable=False, default="new", index=True)

    # WhatsApp fallback outreach tracking
    wa_status = db.Column(db.String(30), nullable=True, index=True)  # queued | sent | replied | skipped
    wa_sent_at = db.Column(db.DateTime, nullable=True)
    wa_notified_at = db.Column(db.DateTime, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    scrape_job = db.relationship("ScrapeJob", back_populates="leads")
    email_logs = db.relationship(
        "EmailLog", back_populates="lead", cascade="all, delete-orphan"
    )
    replies = db.relationship("ReplyLog", back_populates="lead")

    @property
    def social_links_dict(self) -> dict:
        if not self.social_links:
            return {}
        try:
            data = json.loads(self.social_links)
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    @property
    def tech_audit_dict(self) -> dict:
        if not self.tech_audit:
            return {}
        try:
            data = json.loads(self.tech_audit)
            return data if isinstance(data, dict) else {}
        except (ValueError, TypeError):
            return {}

    @property
    def display_contact_name(self) -> str:
        if self.first_name:
            return self.first_name
        return "Team"


class Campaign(db.Model):
    __tablename__ = "campaigns"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=True)
    status = db.Column(
        db.String(30), nullable=False, default="draft", index=True
    )  # draft | active | paused | completed
    auto_approve = db.Column(db.Boolean, nullable=False, default=False)
    plain_text_mode = db.Column(db.Boolean, nullable=False, default=True)

    timezone = db.Column(db.String(64), nullable=False, default="America/New_York")
    use_lead_timezone = db.Column(db.Boolean, nullable=False, default=False)
    send_window_start = db.Column(db.String(5), nullable=False, default="09:00")
    send_window_end = db.Column(db.String(5), nullable=False, default="17:00")
    send_days = db.Column(db.String(20), nullable=False, default="0,1,2,3,4")
    min_delay_seconds = db.Column(db.Integer, nullable=False, default=60)
    max_delay_seconds = db.Column(db.Integer, nullable=False, default=240)
    bounce_pause_threshold = db.Column(db.Float, nullable=False, default=5.0)
    pause_reason = db.Column(db.String(500), nullable=True)
    winning_ab_variant = db.Column(db.String(1), nullable=True)
    ab_winning_angle = db.Column(db.String(300), nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    steps = db.relationship(
        "SequenceStep",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="SequenceStep.step_number",
    )
    email_logs = db.relationship(
        "EmailLog", back_populates="campaign", cascade="all, delete-orphan"
    )
    replies = db.relationship("ReplyLog", back_populates="campaign")


class SequenceStep(db.Model):
    __tablename__ = "sequence_steps"

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(
        db.Integer,
        db.ForeignKey("campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_number = db.Column(db.Integer, nullable=False)  # 1, 2, 3
    name = db.Column(db.String(120), nullable=False)
    delay_days = db.Column(db.Integer, nullable=False, default=0)
    use_ai_personalization = db.Column(db.Boolean, nullable=False, default=False)
    subject_template = db.Column(db.String(300), nullable=False, default="")
    body_template = db.Column(db.Text, nullable=False, default="")
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    campaign = db.relationship("Campaign", back_populates="steps")


class EmailLog(db.Model):
    __tablename__ = "email_logs"

    id = db.Column(db.Integer, primary_key=True)
    campaign_id = db.Column(
        db.Integer,
        db.ForeignKey("campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    lead_id = db.Column(
        db.Integer,
        db.ForeignKey("leads.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_number = db.Column(db.Integer, nullable=False, default=1)
    sender_account_id = db.Column(
        db.Integer,
        db.ForeignKey("sender_accounts.id", ondelete="SET NULL"),
        nullable=True,
    )
    ab_variant = db.Column(db.String(1), nullable=False, default="A")  # A | B

    subject = db.Column(db.String(500), nullable=True)
    subject_b = db.Column(db.String(500), nullable=True)
    opening_line = db.Column(db.Text, nullable=True)
    body = db.Column(db.Text, nullable=True)

    # pending_review | approved | rejected | not_needed
    draft_status = db.Column(
        db.String(30), nullable=False, default="pending_review", index=True
    )
    # draft | queued | sent | failed | bounced | cancelled
    status = db.Column(db.String(30), nullable=False, default="draft", index=True)

    message_id = db.Column(db.String(255), nullable=True, index=True)
    thread_message_id = db.Column(db.String(255), nullable=True)

    scheduled_for = db.Column(db.DateTime, nullable=True, index=True)
    sent_at = db.Column(db.DateTime, nullable=True)
    error_message = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    campaign = db.relationship("Campaign", back_populates="email_logs")
    lead = db.relationship("Lead", back_populates="email_logs")
    sender_account = db.relationship("SenderAccount", back_populates="email_logs")

    def active_subject(self) -> str:
        if self.ab_variant == "B" and self.subject_b:
            return self.subject_b
        return self.subject or ""


class ReplyLog(db.Model):
    __tablename__ = "reply_logs"

    id = db.Column(db.Integer, primary_key=True)
    lead_id = db.Column(
        db.Integer, db.ForeignKey("leads.id", ondelete="SET NULL"), nullable=True
    )
    campaign_id = db.Column(
        db.Integer, db.ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True
    )
    email_log_id = db.Column(
        db.Integer, db.ForeignKey("email_logs.id", ondelete="SET NULL"), nullable=True
    )
    sender_account_id = db.Column(
        db.Integer,
        db.ForeignKey("sender_accounts.id", ondelete="SET NULL"),
        nullable=True,
    )

    from_email = db.Column(db.String(255), nullable=False, index=True)
    subject = db.Column(db.String(500), nullable=True)
    snippet = db.Column(db.Text, nullable=True)
    full_body = db.Column(db.Text, nullable=True)
    message_id = db.Column(db.String(255), nullable=True, index=True)
    in_reply_to = db.Column(db.String(255), nullable=True)
    is_opt_out = db.Column(db.Boolean, nullable=False, default=False)
    crm_status = db.Column(
        db.String(40), nullable=False, default="New", index=True
    )  # New | Interested | Call Booked | Not Interested
    ai_intent = db.Column(db.String(40), nullable=True, index=True)
    ai_reply_draft = db.Column(db.Text, nullable=True)
    ai_reply_sent = db.Column(db.Boolean, nullable=False, default=False)
    ooo_return_date = db.Column(db.String(32), nullable=True)

    received_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)

    lead = db.relationship("Lead", back_populates="replies")
    campaign = db.relationship("Campaign", back_populates="replies")


class SuppressionList(db.Model):
    __tablename__ = "suppression_list"

    id = db.Column(db.Integer, primary_key=True)
    value = db.Column(db.String(255), nullable=False, unique=True, index=True)
    entry_type = db.Column(db.String(20), nullable=False, default="email")  # email | domain
    reason = db.Column(db.String(255), nullable=True)
    source = db.Column(db.String(50), nullable=False, default="manual")
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)


class WatchlistKeyword(db.Model):
    __tablename__ = "watchlist_keywords"

    id = db.Column(db.Integer, primary_key=True)
    keyword = db.Column(db.String(200), nullable=False)
    negative_keywords = db.Column(db.String(500), nullable=True, default="")
    sources = db.Column(
        db.String(120), nullable=False, default="linkedin,reddit,feeds"
    )
    is_active = db.Column(db.Boolean, nullable=False, default=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )

    job_leads = db.relationship("JobRadarLead", back_populates="watchlist")

    def source_set(self) -> set[str]:
        return {s.strip().lower() for s in (self.sources or "").split(",") if s.strip()}

    def negative_list(self) -> list[str]:
        return [
            k.strip().lower()
            for k in (self.negative_keywords or "").split(",")
            if k.strip()
        ]


class JobRadarLead(db.Model):
    __tablename__ = "job_radar_leads"

    id = db.Column(db.Integer, primary_key=True)
    watchlist_id = db.Column(
        db.Integer,
        db.ForeignKey("watchlist_keywords.id", ondelete="SET NULL"),
        nullable=True,
    )
    url_hash = db.Column(db.String(64), nullable=False, unique=True, index=True)
    source = db.Column(db.String(60), nullable=False, index=True)
    title = db.Column(db.String(500), nullable=False)
    url = db.Column(db.String(1000), nullable=False)
    snippet = db.Column(db.Text, nullable=True)
    author = db.Column(db.String(200), nullable=True)
    matched_keyword = db.Column(db.String(200), nullable=True)

    relevance_score = db.Column(db.Integer, nullable=False, default=0, index=True)
    ai_reasoning = db.Column(db.Text, nullable=True)
    ai_draft = db.Column(db.Text, nullable=True)
    contact_email = db.Column(db.String(255), nullable=True, index=True)
    auto_applied = db.Column(db.Boolean, nullable=False, default=False)
    auto_applied_at = db.Column(db.DateTime, nullable=True)

    # New | Applied | Saved | Ignored | Filtered
    status = db.Column(db.String(30), nullable=False, default="New", index=True)
    notified_telegram = db.Column(db.Boolean, nullable=False, default=False)
    posted_at = db.Column(db.DateTime, nullable=True)
    discovered_at = db.Column(db.DateTime, nullable=False, default=utc_now, index=True)

    watchlist = db.relationship("WatchlistKeyword", back_populates="job_leads")


class AppSetting(db.Model):
    __tablename__ = "app_settings"

    id = db.Column(db.Integer, primary_key=True)
    key = db.Column(db.String(120), nullable=False, unique=True, index=True)
    value = db.Column(db.Text, nullable=True)
    updated_at = db.Column(
        db.DateTime, nullable=False, default=utc_now, onupdate=utc_now
    )


class ActivityLog(db.Model):
    __tablename__ = "activity_logs"

    id = db.Column(db.Integer, primary_key=True)
    category = db.Column(db.String(40), nullable=False, default="system", index=True)
    level = db.Column(db.String(20), nullable=False, default="info")
    message = db.Column(db.String(500), nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=utc_now, index=True)
