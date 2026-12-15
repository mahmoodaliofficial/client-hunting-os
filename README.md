# AI Client-Hunting OS

[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Flask](https://img.shields.io/badge/Flask-3.0%2B-000000?logo=flask&logoColor=white)](https://flask.palletsprojects.com/)
[![Playwright](https://img.shields.io/badge/Playwright-Chromium-2EAD33?logo=playwright&logoColor=white)](https://playwright.dev/python/)
[![APScheduler](https://img.shields.io/badge/Scheduler-24%2F7%20APScheduler-5A45FF)](#247-deployment-on-ubuntu--oracle-cloud-vm)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

A lightweight, low-RAM **autonomous client acquisition & outbound engineering platform** built with Flask, SQLAlchemy, HTMX, Playwright, and APScheduler. Designed to run 24/7 on a single 1GB–2GB cloud VM while unifying lead discovery, technical site auditing, deliverability-hardened cold outreach, reply intelligence, and live job-radar monitoring inside one dark-mode dashboard.

---

## Core Engines

### 1. 24/7 Autopilot Scraper & Technical Website Auditor
- **Multi-Source Lead Discovery:** Headless Playwright Google Maps scraping with automatic fallback to Serper Maps and Outscraper APIs, plus CSV/Excel bulk import with domain/email deduplication.
- **Deep Website Enrichment (`httpx` + `BeautifulSoup4`):** Crawls `/`, `/contact`, `/about`, `/team`, `/imprint`, and `/quote` pages; recovers Cloudflare-protected (`data-cfemail`), JSON-LD, and `mailto:` emails; and strips escaped HTML/JSON artifacts (`\u003e`, `%40`).
- **Technical Conversion Auditor:** Automatically detects insecure HTTP, missing mobile viewport tags, slow load times, broken links, missing booking/quote capture, outdated copyright years, active hiring pages, and tech stack signals.

### 2. 4-Layer Email Verification & Deliverability Shield
- **Multi-Layer Verification:** Syntax & escaped-prefix sanitization, Global Suppression List check, Disposable/Placeholder/Role-concat trap blocking, Institutional (`.gov`/`.mil`/`.nhs.uk`) & SaaS-giant domain filtering, plus live DNS `MX` record checks.
- **Primary-Inbox Campaign Engine:** Enforces zero-link Step-1 cold emails, per-lead local business-hours timezone pacing, multi-sender pool rotation (**Brevo API v3** & **Custom SMTP**), A/B subject optimization, and automatic campaign pausing if bounce rates exceed threshold (`>5%`).

### 3. Niche-Aware AI Personalization & Reply Brain
- **Segment-Tailored Copy (`Gemini` / `OpenAI`):** Classifies prospects into `agency`, `saas_tech`, `ecommerce`, or `local_service` segments so digital agencies receive white-label overflow engineering pitches while SMBs receive concrete site/conversion fixes.
- **Automated IMAP & Webhook Loop:** Polls IMAP inboxes with read-only `BODY.PEEK[]` + syncs `/webhooks/brevo` events, detects opt-outs (`stop soliciting` / domain-level blacklist), auto-pauses active sequences on reply, classifies intent (`Interested`, `Meeting`, `Out of Office`, `Not Interested`), and auto-reschedules follow-ups around OOO return dates.

### 4. Passive Live Job Radar & Multi-Channel Alerts
- **Account-Safe Discovery:** Scans public hiring RSS/JSON feeds & passive 24-hour search dorks across Reddit, Freelancer, Mastodon, RemoteOK, WeWorkRemotely, Hacker News, GitHub, and public social posts — **never** automating authenticated LinkedIn/social logins or spam DMs.
- **AI Scoring & Sniper Mode:** Scores posts `1–10`, filters non-freelance/salaried/country-locked noise, strips developer comment spam, generates link-free `<95`-word tailored pitches, flags **VIP Fast DM** buyers (with WhatsApp/direct links), and delivers real-time interactive alerts via **Telegram Bot**, **WhatsApp (CallMeBot)**, and **ntfy.sh**.

---

## Project Structure

```text
client-hunting-os/
├── app/
│   ├── __init__.py                   # App factory, SQLite WAL pragmas, Blueprint & Scheduler setup
│   ├── auth.py                       # Session auth & @login_required protection
│   ├── models.py                     # SQLAlchemy ORM schema (leads, campaigns, logs, radar, settings)
│   ├── scheduler.py                  # Persistent APScheduler (SQLAlchemyJobStore)
│   ├── routes/
│   │   ├── dashboard.py              # Auth, /health, Overview KPIs, quick triggers
│   │   ├── scraper.py                # Google Maps launcher, HTMX job stream, CSV/XLSX upload
│   │   ├── leads.py                  # Leads CRM, enrich/verify actions, Global Suppression List
│   │   ├── campaigns.py              # 3-step sequence builder, A/B stats, Draft Review Queue
│   │   ├── job_radar.py              # Live Job Radar feed, Sniper controls & Keyword Watchlists
│   │   ├── replies.py                # Unified Replies Inbox, intent & CRM tracking
│   │   ├── settings.py               # LLM, Persona, Sender Pool, Telegram/WhatsApp/ntfy settings
│   │   └── webhooks.py               # /webhooks/brevo bounce, unsubscribe & inbound sync
│   ├── services/
│   │   ├── ab_optimizer.py           # Automated A/B subject winner detection
│   │   ├── activity_service.py       # Persistent activity feed logging
│   │   ├── autopilot.py              # 24/7 discover -> enrich -> verify -> draft -> queue pipeline
│   │   ├── campaign_engine.py        # Enrollment guardrails, send-time shield, sequence runner
│   │   ├── csv_importer.py           # CSV/XLSX mapping & deduplication
│   │   ├── email_sender.py           # Brevo API v3 & Custom SMTP delivery
│   │   ├── email_verifier.py         # Syntax, Suppression, Disposable, Trap & MX verifier
│   │   ├── imap_monitor.py           # IMAP reply, opt-out & DSN bounce monitor
│   │   ├── job_radar.py              # Passive job discovery, AI scoring, VIP & auto-apply flow
│   │   ├── llm_service.py            # Unified Gemini & OpenAI JSON client with model fallback
│   │   ├── maps_scraper.py           # Low-RAM Playwright Google Maps + Serper/Outscraper fallback
│   │   ├── personalization.py        # Segment-aware cold email, follow-up & Job Radar drafting
│   │   ├── reply_brain.py            # AI reply intent classification & OOO date extraction
│   │   ├── settings_service.py       # DB-backed settings with .env & default fallbacks
│   │   ├── telegram_bot.py           # Two-way interactive Telegram commands & callbacks
│   │   ├── telegram_service.py       # Telegram, WhatsApp (CallMeBot) & ntfy.sh alert dispatchers
│   │   ├── utils.py                  # Domain normalization, URL hashing, timezone window helpers
│   │   └── website_enricher.py       # Concurrent httpx + BS4 contact, social & tech-audit scraper
│   ├── static/js/app.js              # Clipboard copy, modals, toast & UI interactions
│   └── templates/                    # Tailwind CSS + HTMX dark-mode SaaS dashboard templates
├── docs/
│   └── AI_Client_Hunting_OS_A_to_Z_Guide.pdf
├── tests/
│   └── test_smoke.py                 # Automated unit & integration smoke test suite
├── .env.example                      # Safe environment template
├── .gitignore
├── client_hunter.service             # Systemd unit (single Gunicorn worker + 4 threads)
├── config.py                         # Flask, SQLite/PostgreSQL & env configuration
├── install_playwright.sh             # Ubuntu / Oracle Cloud VM bootstrap script
├── LICENSE
├── requirements.txt
└── run.py                            # WSGI & local entry point
```

---

## Local Quickstart

```bash
git clone https://github.com/mahmoodaliofficial/client-hunting-os.git
cd client-hunting-os

python -m venv .venv
# Linux / macOS:
source .venv/bin/activate
# Windows PowerShell:
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
playwright install chromium

cp .env.example .env
# Edit .env and set SECRET_KEY, ADMIN_USERNAME, ADMIN_PASSWORD

python run.py
```

Open `http://127.0.0.1:8000` and sign in with your configured `ADMIN_USERNAME` and `ADMIN_PASSWORD`.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```

All external HTTP, SMTP, IMAP, DNS, and LLM calls are cleanly mocked in `tests/test_smoke.py`.

---

## 24/7 Deployment on Ubuntu / Oracle Cloud VM

1. Clone this repository into `/opt/client-hunting-os`.
2. Run the bootstrap script (creates a 2GB `/swapfile` on low-RAM VMs if needed, sets up `.venv`, installs Chromium + OS deps, and initializes `.env`):

```bash
chmod +x install_playwright.sh
./install_playwright.sh
nano .env   # Set SECRET_KEY, ADMIN_USERNAME, ADMIN_PASSWORD
```

3. Enable and start the `systemd` service (runs **1 Gunicorn worker with 4 threads** so APScheduler never triggers duplicate jobs):

```bash
sudo cp client_hunter.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now client_hunter
sudo systemctl status client_hunter
```

4. *(Optional)* Switch from SQLite to PostgreSQL anytime by setting `DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/client_hunter` in `.env` (and installing `psycopg[binary]`).

---

## Brevo Webhook Setup (Optional Real-Time Sync)

In Brevo **Transactional -> Settings -> Webhooks**, add:
- **URL:** `https://your-domain.com/webhooks/brevo?secret=YOUR_BREVO_WEBHOOK_SECRET`
- **Events:** `Hard bounce`, `Soft bounce`, `Blocked`, `Spam`, `Unsubscribed`, `Invalid email`

---

## Account Safety & Deliverability Design

- **Zero Auth-Wall Automation:** Never automates LinkedIn logins, connection requests, or authenticated social scraping; relies exclusively on public feeds and search dorks.
- **Deliverability First:** Enforces zero-link initial cold emails, strict role/trap filtering, DNS MX verification, domain-level opt-out suppression, and automatic campaign bounce protection.
- **No Secrets Committed:** Credentials, API keys, and runtime SQLite databases remain strictly outside version control in `.env` and `instance/`.
