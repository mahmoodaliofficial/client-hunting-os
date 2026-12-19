import re

from app.models import EmailLog, Lead
from app.services.llm_service import LLMService, is_llm_configured
from app.services.settings_service import get_all_settings


def _enforce_word_limit(text: str, max_words: int) -> str:
    words = (text or "").split()
    if len(words) <= max_words:
        return (text or "").strip()
    return " ".join(words[:max_words]).rstrip(",;:") + "..."


def _short_company_name(name: str | None) -> str:
    raw = (name or "your team").strip()
    head = re.split(r"\s*[\(\|\–\—\-]\s*|\s*,\s*", raw, maxsplit=1)[0].strip()
    head = re.sub(
        r"\b(?:llc|ltd|inc|pty|limited|co\.?)\b\.?",
        "",
        head,
        flags=re.I,
    ).strip()
    words = head.split()
    if not words:
        return "your"
    return " ".join(words[:3])


def _strip_urls_for_deliverability(text: str) -> str:
    raw = text or ""
    had_url = bool(re.search(r"https?://\S+|www\.\S+", raw, flags=re.I))
    cleaned = re.sub(r"https?://\S+|www\.\S+", "", raw)
    if had_url:
        cleaned = re.sub(
            r"(?im)^[^\n]*(?:here|below|example|work|portfolio|demo|link|sample|build|site|check(?:\s+out)?)\s*:\s*$",
            "",
            cleaned,
        )
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([.,!?])", r"\1", cleaned)
    lines = [ln.rstrip() for ln in cleaned.splitlines()]
    out = "\n".join(lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


def _format_tech_audit_signals(lead: Lead) -> str:
    audit = lead.tech_audit_dict
    if not audit:
        return "None recorded."
    parts: list[str] = []
    if audit.get("tech_stack"):
        parts.append(f"Tech Stack: {', '.join(audit['tech_stack'])}")
    if audit.get("insecure_http"):
        parts.append("Security: Loads over insecure HTTP (Chrome shows 'Not Secure')")
    if audit.get("not_mobile_friendly"):
        parts.append("Mobile Issue: Missing responsive viewport tag")
    if audit.get("load_time_ms"):
        ms = audit["load_time_ms"]
        parts.append(f"Homepage Load: {ms / 1000:.1f}s{' (SLOW)' if audit.get('is_slow') else ''}")
    if audit.get("broken_links_count"):
        parts.append(f"Broken Contact/About Links: {audit['broken_links_count']}")
    if audit.get("has_online_booking") is False:
        parts.append("Conversion Gap: No online booking/instant scheduling flow detected")
    if audit.get("outdated_copyright_year"):
        parts.append(f"Outdated Copyright Year: {audit['outdated_copyright_year']}")
    parts.append(f"Careers/Hiring Page: {'Yes (active hiring/budget)' if audit.get('has_careers_page') else 'Not detected'}")
    parts.append(f"Live Chat / AI Widget: {'Yes' if audit.get('has_chatbot') else 'Missing'}")
    if audit.get("missing_meta_description"):
        parts.append("SEO Issue: Missing meta description")
    if audit.get("pain_points"):
        parts.append(f"Key Flaws/Opportunities: {'; '.join(audit['pain_points'])}")
    return " | ".join(parts)


def _classify_prospect_segment(lead: Lead | None) -> str:
    """Classify prospect into agency, saas_tech, ecommerce, or local_service for tailored pitches."""
    if not lead:
        return "local_service"
    haystack = " ".join(
        filter(
            None,
            [
                lead.niche,
                lead.category,
                lead.business_name,
                (lead.website_context or "")[:400],
            ],
        )
    ).lower()
    if any(
        tok in haystack
        for tok in (
            "agency",
            "studio",
            "marketing",
            "seo",
            "digital",
            "branding",
            "creative",
            "web design",
            "recruitment",
            "recruiting",
            "consulting",
        )
    ):
        return "agency"
    if any(
        tok in haystack
        for tok in (
            "saas",
            "software",
            "startup",
            "ai ",
            "artificial intelligence",
            "logistics software",
            "platform",
            "cloud",
            "developer",
        )
    ):
        return "saas_tech"
    if any(
        tok in haystack
        for tok in (
            "shopify",
            "ecommerce",
            "e-commerce",
            "online store",
            "dtc",
            "retail",
            "merch",
        )
    ):
        return "ecommerce"
    return "local_service"


def _segment_playbook(segment: str) -> tuple[str, str]:
    """Return (step1_angle_guidance, followup_angle_guidance) tailored to the prospect segment."""
    if segment == "agency":
        return (
            "WHITE-LABEL AGENCY OVERFLOW ANGLE: Pitch helping their agency handle overflow client engineering cleanly under their brand "
            "(Python/FastAPI APIs, Next.js/React builds, WordPress/Shopify custom dev, AI chatbots, and backend automation) without full-time hiring overhead.",
            "follow up politely on white-label overflow engineering / client build bandwidth so they never turn away technical scopes",
        )
    if segment == "saas_tech":
        return (
            "SAAS & TECH VELOCITY ANGLE: Pitch shipping focused engineering capacity fast — Python/FastAPI backends, AI/LLM agent features, "
            "data/scraping pipelines, REST integrations, or Next.js frontend velocity directly inside their product roadmap.",
            "follow up politely on shipping an upcoming backend, AI, or API integration milestone without adding headcount",
        )
    if segment == "ecommerce":
        return (
            "ECOMMERCE CONVERSION & SPEED ANGLE: Focus on the single biggest store revenue leak from their site signals "
            "(mobile page speed, broken links, Shopify/WooCommerce UX friction, or automated order/support chat).",
            "follow up politely on fixing their store speed/conversion bottleneck or custom Shopify workflow",
        )
    return (
        "LOCAL BUSINESS CONVERSION ANGLE: Focus on the #1 concrete website issue hurting incoming customer inquiries "
        "(Not-Secure HTTP warning, mobile layout issue, slow load time, broken contact link, or missing instant quote/booking capture).",
        "follow up politely on upgrading their site speed, mobile clarity, or instant customer booking/quote flow",
    )


def generate_cold_email_draft(lead: Lead, winning_angle: str | None = None) -> dict:
    """
    Use the configured LLM (Gemini or OpenAI) to generate high-deliverability,
    zero-link Step-1 cold email copy designed for Primary Inbox placement and daily replies.
    """
    settings = get_all_settings()
    sender_name = settings.get("sender_name") or "Alex"
    sender_title = settings.get("sender_title") or "Full-Stack & Automation Developer"
    user_skills = settings.get("user_skills") or "Python automation, web scraping, AI workflows"
    user_offer = settings.get("user_offer") or "Fast modern business websites and custom software"

    company = lead.business_name or "your business"
    short_co = _short_company_name(company)
    greeting = f"Hi {lead.first_name}," if lead.first_name else f"Hi {short_co} team,"
    niche = lead.niche or lead.category or "your industry"
    website_ctx = (
        lead.website_context
        or lead.meta_description
        or lead.page_title
        or f"{company} operates in {niche} ({lead.location or 'local market'})."
    )
    tech_signals = _format_tech_audit_signals(lead)
    segment = _classify_prospect_segment(lead)
    step1_playbook, _ = _segment_playbook(segment)
    angle_block = (
        f"\n- Proven High-Reply Subject Pattern: {winning_angle}"
        if winning_angle
        else ""
    )

    review_info = (
        f"{lead.review_count} Google reviews (small/local business)"
        if lead.review_count is not None
        else "Small/independent business"
    )

    system_prompt = (
        "You are an elite B2B & agency cold email strategist obsessed with PRIMARY INBOX deliverability and genuine human replies. "
        "CRITICAL RULES: NEVER include any URLs, website links, or portfolio links in Email #1 (links trigger Spam/Promotions folders). "
        "NEVER reuse cookie-cutter phrasing like 'lacks an instant online booking or quote capture flow' or 'Mind if I put together a quick custom preview? Just reply yes'. "
        "NEVER use spam words (free, guarantee, revolutionary, synergy, skyrocket, limited time, book a call, 100%). "
        "NEVER open with generic greetings like 'Hi there' or 'I hope this finds you well'. "
        "Adapt your angle specifically to their business type: for agencies/SaaS/tech firms pitch backend/Python/AI automation, API pipelines, Next.js/FastAPI capacity, or scraper tooling; for ecommerce/local businesses pitch fixing the exact concrete bug/speed/mobile/conversion bottleneck found on their site. "
        "Write naturally like a senior software engineer emailing a peer — specific, brief, zero hype. "
        "Output strictly valid JSON with keys: subject_a, subject_b, opening_line, email_body."
    )

    user_prompt = f"""
SENDER PROFILE:
- Name: {sender_name} ({sender_title})
- Core Skills: {user_skills}
- Offer: {user_offer}{angle_block}

PROSPECT DETAILS:
- Greeting to use verbatim: {greeting}
- Company Name: {company} (Short name: {short_co})
- Segment / Niche: {segment} ({niche})
- Tailored Value Angle: {step1_playbook}
- Business Scale: {review_info}
- Location: {lead.location or 'N/A'}
- Website Context:
{website_ctx[:2000]}

TECHNICAL WEBSITE AUDIT SIGNALS:
{tech_signals}

REQUIREMENTS:
1. "subject_a" & "subject_b": Two natural, short, lowercase B2B subjects (2-5 words, no exclamation marks or emojis), e.g. "{short_co.lower()} dev capacity" or "quick note on {short_co.lower()}".
2. "opening_line": One specific, plain-English observation grounded in their Website Context or TECHNICAL WEBSITE AUDIT SIGNALS — for agencies/SaaS mention their service focus, active hiring, or stack; for ecommerce/local businesses prioritize real technical flaws (Not-Secure HTTP -> mobile -> slow load -> broken links -> missing quote/booking -> outdated stack -> missing SEO).
3. "email_body": Plain text ONLY (NO URLs/links at all), 45-68 WORDS total, strictly following:
   - Start with "{greeting}"
   - Your "opening_line" referencing ONE real detail specific to {short_co}
   - 1 crisp sentence applying the Tailored Value Angle above (specialist pitch, NOT a generic list of everything you do)
   - Natural, varied low-friction question (e.g., "Open to a quick note on how we could support overflow builds?" or "Worth sending a 2-minute breakdown of how we'd fix that?"). Avoid repeating "Just reply 'yes'".
   - Sign off simply with: Best,\n{sender_name}
"""

    result = LLMService.generate_json(system_prompt, user_prompt, temperature=0.6)
    subject_a = (result.get("subject_a") or f"quick question about {short_co.lower()}").strip()[:160]
    subject_b = (result.get("subject_b") or f"{short_co.lower()} capacity").strip()[:160]
    opening_line = (result.get("opening_line") or "").strip()
    raw_body = (result.get("email_body") or "").strip()
    email_body = _strip_urls_for_deliverability(raw_body)

    if not email_body:
        if segment == "agency":
            pitch_line = (
                f"I partner white-label with digital teams to handle overflow Python, AI automation, "
                f"and Next.js/WordPress client builds without full-time overhead."
            )
            cta_line = f"Open to keeping a reliable overflow engineer on standby for {short_co}?"
        elif segment == "saas_tech":
            pitch_line = (
                f"I help software teams ship FastAPI/Python backends, AI workflows, and Next.js modules "
                f"quickly alongside existing sprints."
            )
            cta_line = f"Worth a quick note if extra engineering bandwidth would help {short_co}?"
        elif segment == "ecommerce":
            pitch_line = (
                f"I help online brands fix mobile speed leaks, Shopify/checkout friction, and backend order automation."
            )
            cta_line = f"Want a quick 2-minute breakdown of what I noticed on {short_co}'s site?"
        else:
            pitch_line = (
                f"I help local businesses turn more visitors into inquiries with fast, mobile-ready sites and instant booking flows."
            )
            cta_line = f"Want me to send a quick 2-minute breakdown tailored to {short_co}?"
        email_body = (
            f"{greeting}\n\n"
            f"{opening_line}\n\n"
            f"{pitch_line}\n\n"
            f"{cta_line}\n\n"
            f"Best,\n{sender_name}"
        ).strip()

    return {
        "subject_a": subject_a,
        "subject_b": subject_b,
        "opening_line": opening_line,
        "email_body": email_body,
    }


def generate_followup_draft(
    lead: Lead | None,
    step_number: int,
    step1_log: EmailLog | None = None,
    settings_dict: dict | None = None,
) -> tuple[str, str]:
    """
    Generate unique, context-aware Step 2 / Step 3 follow-up subject & body
    matching Step 1's actual audit angle (avoids identical bulk-template spam filters).
    """
    settings = settings_dict or get_all_settings()
    sender_name = settings.get("sender_name") or "Alex"
    segment = _classify_prospect_segment(lead)
    _, followup_goal = _segment_playbook(segment)
    company = lead.business_name if lead else "your business"
    short_co = _short_company_name(company)
    greeting = f"Hi {lead.first_name}," if (lead and lead.first_name) else f"Hi {short_co} team,"
    orig_subj = (
        step1_log.active_subject()
        if step1_log and step1_log.active_subject()
        else f"{short_co.lower()} website"
    )
    subject = orig_subj if orig_subj.lower().startswith("re:") else f"Re: {orig_subj}"
    opening_ctx = (step1_log.opening_line if step1_log and step1_log.opening_line else "")[:300]

    if is_llm_configured():
        role_note = (
            f"Step 2 (friendly 2-day nudge: {followup_goal}; link-free — offer relevant examples upon reply)"
            if step_number == 2
            else f"Step 3 (polite 5-day closing-the-loop note matching {segment} fit, link-free, leaving the door open)"
        )
        system_prompt = (
            "You write ultra-short, human, high-converting cold-email follow-ups under 55 words. "
            "Keep the email completely link-free (NEVER include direct project URLs or website links). "
            "Never sound pushy, never repeat verbatim 'in case it slipped past your inbox', and keep it aligned with the initial email's exact topic. "
            "Return strictly valid JSON: {\"subject\": str, \"body\": str}."
        )
        user_prompt = f"""
FOLLOW-UP STEP: {role_note}
PROSPECT: {greeting} | Company: {short_co} | Segment: {segment} | Niche: {(lead.niche or lead.category) if lead else 'local business'}
STEP 1 SUBJECT: {orig_subj}
STEP 1 HOOK: {opening_ctx or 'Noticed a relevant growth/engineering opportunity for their team.'}
SENDER: {sender_name}

Write plain-text JSON {{"subject": "{subject}", "body": "..."}} strictly under 55 words starting with "{greeting}" and ending with "Best,\n{sender_name}". No URLs.
"""
        try:
            res = LLMService.generate_json(system_prompt, user_prompt, temperature=0.65)
            ai_subj = (res.get("subject") or subject).strip()[:180]
            ai_body = _strip_urls_for_deliverability(_enforce_word_limit((res.get("body") or "").strip(), 70))
            if ai_body:
                return ai_subj, ai_body
        except Exception:
            pass

    if step_number == 2:
        if segment == "agency":
            nudge_line = (
                f"Just following up in case {short_co} ever hits dev overflow on Next.js, Python, or AI client projects — "
                f"happy to share a couple relevant case summaries or take a small test scope."
            )
        elif segment == "saas_tech":
            nudge_line = (
                f"Wanted to circle back — if your team needs extra Python, API, or AI sprint velocity without full-time hiring, "
                f"I can share a quick 2-minute scope outline."
            )
        else:
            nudge_line = (
                f"Wanted to follow up on my note for {short_co}. I can put together a quick 2-minute fix breakdown "
                f"tailored to your site so you can review it anytime."
            )
        body = (
            f"{greeting}\n\n"
            f"{nudge_line}\n\n"
            f"Worth sending over?\n\n"
            f"Best,\n{sender_name}"
        )
        return subject[:180], body

    if segment in ("agency", "saas_tech"):
        close_line = (
            f"If extra white-label Python, Next.js, or AI engineering capacity ever moves up the priority list, "
            f"feel free to reply anytime."
        )
    else:
        close_line = (
            f"If upgrading your website, online booking, or a custom build ever moves up the priority list, "
            f"feel free to reply anytime."
        )
    body = (
        f"{greeting}\n\n"
        f"I know running {short_co} keeps you busy, so I won't crowd your inbox. {close_line}\n\n"
        f"Wishing you a strong month,\n{sender_name}"
    )
    return subject[:180], body


def render_step_template(
    template_str: str,
    lead: Lead,
    step1_log: EmailLog | None = None,
    settings_dict: dict | None = None,
) -> str:
    settings = settings_dict or get_all_settings()
    replacements = {
        "{{first_name}}": lead.first_name or "there",
        "{{company_name}}": lead.business_name or "your team",
        "{{niche}}": lead.niche or lead.category or "your space",
        "{{location}}": lead.location or "",
        "{{opening_line}}": (step1_log.opening_line if step1_log and step1_log.opening_line else ""),
        "{{original_subject}}": (
            step1_log.active_subject() if step1_log else f"quick question for {lead.business_name}"
        ),
        "{{sender_name}}": settings.get("sender_name") or "Alex",
        "{{portfolio_links}}": settings.get("portfolio_links") or "",
        "{{user_offer}}": settings.get("user_offer") or "",
        "{{cta_preference}}": settings.get("cta_preference") or "Worth a quick chat?",
    }
    rendered = template_str or ""
    for token, val in replacements.items():
        rendered = rendered.replace(token, val)
    return rendered.strip()


def score_and_draft_job_radar(post: dict) -> dict:
    """
    Evaluate a discovered hiring post (1-10) against user skills and draft a <80-word pitch.
    """
    settings = get_all_settings()
    sender_name = settings.get("sender_name") or "Alex"
    user_skills = settings.get("user_skills") or "Python automation, web scraping, AI workflows"
    user_offer = settings.get("user_offer") or ""
    portfolio = settings.get("portfolio_links") or ""

    system_prompt = (
        "You evaluate live hiring posts ONLY for an independent Python, AI, Web & Automation Engineer delivering paid contract projects "
        "(Python automation, bots, web scraping, AI/LLM chatbots & agents, FastAPI/Flask/Django backends, Next.js/React web apps, WordPress/Shopify sites, REST APIs, dashboards, SaaS MVPs, and bug fixes). "
        "Score <= 3 for: full-time salaried W2 employee roles, HR recruiter ads, '[For Hire]' self-promotion, unpaid work, homework/exams, onsite-only roles, country-restricted hiring when outside (e.g. 'based in India only', 'US citizens only'), or unrelated native mobile/hardware stacks (e.g. Flutter/Dart, iOS SwiftUI, Android Kotlin, Rust embedded) where the team lacks verified native portfolio proof. "
        "Score 8-10 ONLY when a genuine buyer, founder, or agency wants a freelancer RIGHT NOW for Python, AI, automation, scraping, APIs, web development, Shopify/WordPress, or SaaS MVP work. "
        "Return strictly valid JSON: {\"relevance_score\": int, \"reasoning\": str, \"subject_line\": str, \"ai_draft\": str}."
    )

    user_prompt = f"""
FREELANCER PROFILE:
- Name: {sender_name}
- Skills: {user_skills}
- Offer: {user_offer}
- Background Profiles (reference only — do NOT include direct project URLs): {portfolio}

DISCOVERED POST:
- Source: {post.get('source', '')}
- Matched Keyword: {post.get('matched_keyword', '')}
- Title: {post.get('title', '')}
- Author: {post.get('author', '')}
- URL: {post.get('url', '')}
- Content / Snippet:
{(post.get('snippet') or '')[:1800]}

INSTRUCTIONS:
1. "relevance_score": integer 1 to 10 (salaried/recruiter/onsite/country-locked/'based in X only'/unrelated native mobile stack/homework = 1-3; genuine remote contract project fitting Python/AI/Automation/Web/SaaS/Shopify/WordPress = 8-10).
2. "reasoning": 1 concise sentence explaining why this buyer fits or should be skipped.
3. "subject_line": If relevance_score >= 5, write a sharp 4-8 word subject naming their exact deliverable (zero emojis/exclamation marks).
4. "ai_draft": If relevance_score >= 5, write a high-converting pitch STRICTLY UNDER 90 WORDS in plain text:
   - Greeting: Start with "Hi there," unless the recipient's first name is unmistakably confirmed as the post author (NEVER guess a name or copy a third-party name from the title/comments).
   - Line 1: Hook referencing the exact problem/build from their post (no 'I hope you are well', no mentioning an automated scraper/agent).
   - Line 2: Concrete 1-2 sentence technical plan showing exactly how you will build/solve it fast using Python/FastAPI/Next.js/AI/web tools.
   - Line 3: Concise credibility note + direct CTA ("Happy to share relevant examples or a quick 2-min plan — available today."), signed off by {sender_name}. Keep the email link-free: NEVER include direct links or URLs to personal projects or live project demos in the draft.
"""

    result = LLMService.generate_json(system_prompt, user_prompt, temperature=0.4)
    try:
        score = int(result.get("relevance_score", 0))
    except (TypeError, ValueError):
        score = 0
    score = max(1, min(10, score))

    reasoning = (result.get("reasoning") or "").strip()[:500]
    subject_line = (result.get("subject_line") or "").strip()[:140]
    raw_body = re.sub(
        r"https?://(?:www\.)?(?:pillora\.life|swiftsave-three\.vercel\.app)\S*",
        "",
        (result.get("ai_draft") or ""),
        flags=re.IGNORECASE,
    )
    raw_body = re.sub(r"[ \t]{2,}", " ", raw_body).strip()
    body = _enforce_word_limit(raw_body, 95)

    if body and subject_line and not body.lower().startswith("subject:"):
        formatted_draft = f"Subject: {subject_line}\n\n{body}"
    else:
        formatted_draft = body

    return {
        "relevance_score": score,
        "reasoning": reasoning,
        "subject_line": subject_line,
        "ai_draft": formatted_draft,
    }
