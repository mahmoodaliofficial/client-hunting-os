import html
import json
import logging
import re
import ssl
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

from app.models import Lead, db, utc_now
from app.services.activity_service import log_activity
from app.services.email_verifier import (
    GENERIC_PREFIXES,
    is_non_client_email,
    is_placeholder_email,
    sanitize_email_candidate,
    verify_and_update_lead,
)
from app.services.utils import (
    clean_whitespace,
    detect_timezone_from_location,
    extract_email_domain,
    normalize_domain,
    normalize_url,
    truncate_words,
)

logger = logging.getLogger(__name__)

EMAIL_EXTRACT_RE = re.compile(
    r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,10}\b"
)

BAD_EMAIL_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".css",
    ".js",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".mp4",
    ".pdf",
)

IGNORED_EMAIL_DOMAINS = {
    "example.com",
    "example.org",
    "example.net",
    "domain.com",
    "yourdomain.com",
    "yoursite.com",
    "sentry.io",
    "sentry.wixpress.com",
    "wixpress.com",
    "wixstatic.com",
    "w3.org",
    "schema.org",
    "googleusercontent.com",
    "googleapis.com",
    "gstatic.com",
    "googletagmanager.com",
    "cloudflare.com",
    "jquery.com",
    "wordpress.org",
    "gravatar.com",
    "email.com",
    "test.com",
}

SOCIAL_PATTERNS = {
    "linkedin": re.compile(r"https?://(?:www\.)?linkedin\.com/(?:company|in)/[^\s\"'<>]+", re.I),
    "twitter": re.compile(r"https?://(?:www\.)?(?:twitter\.com|x\.com)/[^\s\"'<>]+", re.I),
    "facebook": re.compile(r"https?://(?:www\.)?facebook\.com/[^\s\"'<>]+", re.I),
    "instagram": re.compile(r"https?://(?:www\.)?instagram\.com/[^\s\"'<>]+", re.I),
    "youtube": re.compile(r"https?://(?:www\.)?youtube\.com/(?:@|channel/|c/|user/)[^\s\"'<>]+", re.I),
}

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_NON_PERSON_EMAIL_LOCALS = GENERIC_PREFIXES | {
    "booking",
    "bookings",
    "appointment",
    "appointments",
    "desk",
    "reception",
    "clinic",
    "dental",
    "plumbing",
    "roofing",
    "dispatch",
    "orders",
    "order",
    "mail",
    "inbox",
    "noreply",
    "no-reply",
    "quote",
    "quotes",
    "estimates",
    "accounts",
    "accounting",
    "finance",
    "customercare",
    "members",
    "patients",
    "studio",
    "shop",
    "store",
}


def _decode_cfemail(encoded_hex: str) -> str:
    try:
        raw = (encoded_hex or "").strip()
        if len(raw) < 4:
            return ""
        key = int(raw[:2], 16)
        decoded = "".join(
            chr(int(raw[i : i + 2], 16) ^ key) for i in range(2, len(raw), 2)
        )
        return sanitize_email_candidate(decoded)
    except Exception:
        return ""


def _is_candidate_email_valid(email: str) -> bool:
    clean = sanitize_email_candidate(email)
    if not clean or len(clean) > 120 or "@" not in clean:
        return False
    if any(clean.endswith(ext) for ext in BAD_EMAIL_EXTENSIONS):
        return False
    local_part = clean.split("@", 1)[0]
    if local_part.startswith(("noreply", "no-reply", "donotreply", "do-not-reply")):
        return False
    domain = extract_email_domain(clean)
    if not domain or domain in IGNORED_EMAIL_DOMAINS:
        return False
    if is_placeholder_email(clean):
        return False
    non_client, _ = is_non_client_email(clean)
    if non_client:
        return False
    if any(bad in domain for bad in ("wixpress", "sentry.", "example.", "wixstatic")):
        return False
    return True


def _rank_emails(emails: set[str], target_domain: str) -> list[str]:
    def score(addr: str) -> tuple[int, int, str]:
        local, dom = addr.split("@", 1)
        domain_match = 0 if (target_domain and dom == target_domain) else 1
        non_generic = 0 if local not in GENERIC_PREFIXES else 1
        return (domain_match, non_generic, addr)

    return sorted(emails, key=score)


def _extract_person_name_from_jsonld(soup: BeautifulSoup) -> str:
    for script in soup.find_all("script", attrs={"type": re.compile(r"ld\+json", re.I)}):
        try:
            payload = json.loads(script.string or "")
        except Exception:
            continue
        nodes = payload if isinstance(payload, list) else [payload]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for key in ("founder", "author", "employee", "director"):
                val = node.get(key)
                if isinstance(val, list) and val:
                    val = val[0]
                raw_name = val.get("name") if isinstance(val, dict) else (val if isinstance(val, str) else "")
                if raw_name:
                    token = clean_whitespace(raw_name).split()[0]
                    if token.isalpha() and 3 <= len(token) <= 15 and token.lower() not in _NON_PERSON_EMAIL_LOCALS:
                        return token.capitalize()
    return ""


def _infer_first_name(ranked_emails: list[str], target_domain: str, jsonld_name: str = "") -> str:
    if jsonld_name:
        return jsonld_name
    for addr in ranked_emails:
        local, dom = addr.split("@", 1)
        if target_domain and dom != target_domain:
            continue
        if local in _NON_PERSON_EMAIL_LOCALS:
            continue
        parts = [p for p in re.split(r"[._\-]", local) if p]
        if len(parts) >= 2:
            candidate = parts[1] if parts[0] in ("dr", "mr", "ms", "mrs") else parts[0]
            if candidate.isalpha() and 3 <= len(candidate) <= 14 and candidate not in _NON_PERSON_EMAIL_LOCALS:
                return candidate.capitalize()
    return ""


def _extract_from_html(html_text: str, page_url: str, target_domain: str) -> dict:
    soup = BeautifulSoup(html_text, "html.parser")

    title = clean_whitespace(soup.title.string if soup.title and soup.title.string else "")
    meta_desc = ""
    meta_tag = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    if meta_tag and meta_tag.get("content"):
        meta_desc = clean_whitespace(meta_tag["content"])

    emails: set[str] = set()
    socials: dict[str, str] = {}
    extra_paths: list[str] = []
    jsonld_name = _extract_person_name_from_jsonld(soup)

    for cf_el in soup.select("[data-cfemail]"):
        decoded = _decode_cfemail(cf_el.get("data-cfemail") or "")
        if _is_candidate_email_valid(decoded):
            emails.add(decoded)

    for link in soup.find_all("a", href=True):
        href = link["href"].strip()
        lower_href = href.lower()

        if lower_href.startswith("mailto:"):
            addr = sanitize_email_candidate(unquote(href))
            if _is_candidate_email_valid(addr):
                emails.add(addr)
            continue

        abs_url = urljoin(page_url, href)
        for social_name, pattern in SOCIAL_PATTERNS.items():
            if social_name not in socials and pattern.match(abs_url):
                socials[social_name] = abs_url.rstrip("/")

        parsed_abs = urlparse(abs_url)
        if normalize_domain(parsed_abs.netloc) == target_domain:
            path_l = parsed_abs.path.lower()
            if any(
                k in path_l
                for k in (
                    "contact",
                    "about",
                    "team",
                    "book",
                    "appointment",
                    "get-in-touch",
                    "imprint",
                    "quote",
                )
            ):
                if abs_url not in extra_paths:
                    extra_paths.append(abs_url)

    raw_text_for_emails = soup.get_text(" ", strip=True)
    unescaped_html = html.unescape(html_text or "").replace("%40", "@").replace("\\u0040", "@")
    unescaped_html = re.sub(
        r"\\?u003[ce]|\\?x3[ce]|\\?u0026|%3[ce]",
        " ",
        unescaped_html,
        flags=re.I,
    )
    tag_spaced_html = re.sub(r"<[^>]+>", " ", unescaped_html)
    for source_blob in (raw_text_for_emails, tag_spaced_html):
        for match in EMAIL_EXTRACT_RE.findall(source_blob):
            candidate = sanitize_email_candidate(match)
            if _is_candidate_email_valid(candidate):
                emails.add(candidate)

    all_hrefs = [
        link["href"].strip().lower() for link in soup.find_all("a", href=True)
    ]
    h1_count = len(soup.find_all("h1"))

    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer"]):
        tag.decompose()

    text_blocks: list[str] = []
    for node in soup.find_all(["h1", "h2", "h3", "p", "li"]):
        txt = clean_whitespace(node.get_text(" ", strip=True))
        if len(txt) >= 25 and txt not in text_blocks:
            text_blocks.append(txt)

    if not text_blocks:
        fallback_txt = clean_whitespace(soup.get_text(" ", strip=True))
        if fallback_txt:
            text_blocks.append(fallback_txt)

    return {
        "title": title,
        "meta_description": meta_desc,
        "emails": emails,
        "socials": socials,
        "extra_paths": extra_paths,
        "all_hrefs": all_hrefs,
        "h1_count": h1_count,
        "jsonld_name": jsonld_name,
        "text": " ".join(text_blocks),
    }


_CHATBOT_MARKERS = (
    "intercom",
    "widget.intercom.io",
    "drift.com",
    "tidio",
    "crisp.chat",
    "tawk.to",
    "zdassets",
    "zendesk",
    "hs-scripts",
    "livechatinc",
    "freshchat",
    "botpress",
    "voiceflow",
    "chatwoot",
)

_BOOKING_MARKERS = (
    "calendly.com",
    "acuityscheduling",
    "fresha.com",
    "cliniko.com",
    "janeapp.com",
    "getjobber.com",
    "housecallpro",
    "servicetitan",
    "setmore.com",
    "booksy.com",
    "squareup.com/appointments",
    "typeform.com",
    "jotform.com",
    "mindbodyonline",
    "opentable.com",
    "resy.com",
    "book-online",
    "book-now",
    "schedule-appointment",
    "online-booking",
)


def _detect_tech_audit(
    raw_html: str,
    headers: dict,
    title: str,
    meta_description: str,
    h1_count: int,
    all_hrefs: list[str],
    load_time_ms: int,
    broken_links_count: int,
    final_url: str = "",
) -> dict:
    lower_html = (raw_html or "").lower()
    header_str = " ".join(
        f"{str(k).lower()}:{str(v).lower()}"
        for k, v in (headers or {}).items()
    )

    stacks: list[str] = []
    if "wp-content" in lower_html or "wp-includes" in lower_html or "wordpress" in lower_html:
        stacks.append("WordPress")
    if "cdn.shopify.com" in lower_html or "shopify.theme" in lower_html or "x-shopify" in header_str:
        stacks.append("Shopify")
    if "/_next/static" in lower_html or "__next_data__" in lower_html or "next.js" in header_str:
        stacks.append("Next.js")
    if "webflow" in lower_html:
        stacks.append("Webflow")
    if "wixstatic.com" in lower_html or "x-wix" in header_str:
        stacks.append("Wix")
    if "squarespace" in lower_html:
        stacks.append("Squarespace")
    if not stacks:
        if "react" in lower_html or "data-reactroot" in lower_html or "vite" in lower_html:
            stacks.append("React/SPA")
        else:
            stacks.append("Static HTML / Custom")

    has_careers = any(
        any(tok in href for tok in ("/careers", "/career", "/jobs", "/hiring", "/join-us", "/join-our-team"))
        for href in all_hrefs
    )
    has_chatbot = any(marker in lower_html for marker in _CHATBOT_MARKERS)
    has_online_booking = any(marker in lower_html for marker in _BOOKING_MARKERS) or any(
        any(tok in href for tok in ("book-online", "book-now", "calendly", "appointments", "schedule"))
        for href in all_hrefs
    )
    insecure_http = bool(final_url and str(final_url).strip().lower().startswith("http://"))
    not_mobile_friendly = bool(lower_html) and ("name=\"viewport\"" not in lower_html and "name='viewport'" not in lower_html)
    is_slow = load_time_ms > 3500
    missing_meta = not bool((meta_description or "").strip())
    missing_title = not bool((title or "").strip())
    missing_h1 = h1_count == 0

    outdated_year = None
    years = [int(y) for y in re.findall(r"(?:©|&copy;|copyright)\s*(20\d{2})\b", lower_html)]
    if years:
        max_y = max(years)
        if 2010 <= max_y <= 2024:
            outdated_year = max_y

    pain_points: list[str] = []
    if insecure_http:
        pain_points.append("Website loads over insecure HTTP (shows Not Secure warning)")
    if not_mobile_friendly:
        pain_points.append("Not mobile-friendly (missing mobile viewport tag)")
    if is_slow:
        pain_points.append(f"Slow homepage load ({load_time_ms / 1000:.1f}s)")
    if broken_links_count > 0:
        pain_points.append(f"{broken_links_count} broken contact/about link(s) (HTTP 4xx/5xx)")
    if not has_online_booking:
        pain_points.append("No online booking/scheduling flow detected on site")
    if outdated_year:
        pain_points.append(f"Outdated site footer copyright ({outdated_year})")
    if missing_meta:
        pain_points.append("Missing Google search meta description")
    if missing_h1:
        pain_points.append("Missing primary H1 heading")
    if has_careers:
        pain_points.append("Actively hiring (/careers or /jobs page found)")
    if not has_chatbot:
        pain_points.append(f"No live chat / instant inquiry widget ({stacks[0]})")

    return {
        "load_time_ms": load_time_ms,
        "is_slow": is_slow,
        "insecure_http": insecure_http,
        "not_mobile_friendly": not_mobile_friendly,
        "has_online_booking": has_online_booking,
        "outdated_copyright_year": outdated_year,
        "tech_stack": stacks,
        "has_careers_page": has_careers,
        "has_chatbot": has_chatbot,
        "missing_meta_description": missing_meta,
        "missing_title": missing_title,
        "missing_h1": missing_h1,
        "broken_links_count": broken_links_count,
        "pain_points": pain_points,
    }


def scrape_website_context(website_url: str) -> dict:
    """
    Visit homepage + /contact + /about using httpx & BeautifulSoup4.
    Returns structured dict with emails, social links, title, meta description, and 400-500 word context.
    """
    normalized_url = normalize_url(website_url)
    if not normalized_url:
        return {"ok": False, "error": "empty_website"}

    target_domain = normalize_domain(normalized_url)
    parsed_root = urlparse(normalized_url)
    base_root = f"{parsed_root.scheme}://{parsed_root.netloc}"

    visited: set[str] = set()
    all_emails: set[str] = set()
    all_socials: dict[str, str] = {}
    text_parts: list[str] = []
    title = ""
    meta_description = ""
    first_error = None
    load_time_ms = 0
    broken_links_count = 0
    raw_home_html = ""
    raw_home_headers: dict = {}
    parsed_home: dict = {}
    final_url = normalized_url
    jsonld_name = ""
    all_hrefs: list[str] = []

    try:
        with httpx.Client(
            headers=DEFAULT_HEADERS,
            timeout=httpx.Timeout(10.0, connect=6.0),
            follow_redirects=True,
            max_redirects=5,
        ) as client:
            # 1. Fetch homepage
            try:
                t0 = time.perf_counter()
                resp = client.get(normalized_url)
                load_time_ms = int((time.perf_counter() - t0) * 1000)
                final_url = str(resp.url or normalized_url)
                visited.add(normalized_url.rstrip("/"))
                if resp.status_code >= 400:
                    return {"ok": False, "error": f"http_{resp.status_code}"}
                ctype = (resp.headers.get("content-type") or "").lower()
                if "html" not in ctype and "text" not in ctype and ctype:
                    return {"ok": False, "error": "non_html_content"}

                raw_home_html = (resp.text or "")[:1_500_000]
                try:
                    raw_home_headers = dict(resp.headers)
                except Exception:
                    raw_home_headers = {}

                parsed_home = _extract_from_html(
                    raw_home_html, final_url, target_domain
                )
                title = parsed_home["title"]
                meta_description = parsed_home["meta_description"]
                all_emails.update(parsed_home["emails"])
                all_socials.update(parsed_home["socials"])
                all_hrefs.extend(parsed_home.get("all_hrefs", []))
                jsonld_name = parsed_home.get("jsonld_name") or ""
                if parsed_home["text"]:
                    text_parts.append(parsed_home["text"])
            except (httpx.TimeoutException, httpx.ConnectError, ssl.SSLError, httpx.HTTPError) as exc:
                first_error = str(exc)[:200]
                return {"ok": False, "error": first_error}

            # 2. Candidate secondary pages (/contact, /about, /book, /privacy + discovered links)
            secondary_candidates = list(parsed_home.get("extra_paths", []))
            for suffix in (
                "/contact",
                "/contact-us",
                "/about",
                "/about-us",
                "/book",
                "/appointments",
                "/get-in-touch",
                "/privacy-policy",
            ):
                candidate = urljoin(base_root, suffix)
                if candidate not in secondary_candidates:
                    secondary_candidates.append(candidate)

            fetched_secondary = 0
            for url_item in secondary_candidates:
                if fetched_secondary >= 5:
                    break
                clean_key = url_item.rstrip("/")
                if clean_key in visited:
                    continue
                visited.add(clean_key)
                try:
                    sub_resp = client.get(url_item)
                    if sub_resp.status_code >= 400:
                        if url_item in parsed_home.get("extra_paths", []):
                            broken_links_count += 1
                        continue
                    sub_ctype = (sub_resp.headers.get("content-type") or "").lower()
                    if "html" not in sub_ctype and "text" not in sub_ctype and sub_ctype:
                        continue
                    fetched_secondary += 1
                    parsed_sub = _extract_from_html(
                        sub_resp.text[:1_000_000], str(sub_resp.url), target_domain
                    )
                    all_emails.update(parsed_sub["emails"])
                    all_hrefs.extend(parsed_sub.get("all_hrefs", []))
                    if not jsonld_name and parsed_sub.get("jsonld_name"):
                        jsonld_name = parsed_sub["jsonld_name"]
                    for k, v in parsed_sub["socials"].items():
                        all_socials.setdefault(k, v)
                    if parsed_sub["text"]:
                        text_parts.append(parsed_sub["text"])
                except (httpx.HTTPError, ssl.SSLError):
                    continue
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:200]}

    ranked_emails = _rank_emails(all_emails, target_domain)
    contact_first_name = _infer_first_name(ranked_emails, target_domain, jsonld_name)
    combined_summary_parts = []
    if title:
        combined_summary_parts.append(f"Title: {title}.")
    if meta_description:
        combined_summary_parts.append(f"Description: {meta_description}.")
    combined_summary_parts.extend(text_parts)

    website_context = truncate_words(" ".join(combined_summary_parts), max_words=450)
    tech_audit = _detect_tech_audit(
        raw_html=raw_home_html,
        headers=raw_home_headers,
        title=title,
        meta_description=meta_description,
        h1_count=parsed_home.get("h1_count", 0),
        all_hrefs=all_hrefs,
        load_time_ms=load_time_ms,
        broken_links_count=broken_links_count,
        final_url=final_url,
    )

    return {
        "ok": True,
        "emails": ranked_emails,
        "primary_email": ranked_emails[0] if ranked_emails else "",
        "contact_first_name": contact_first_name,
        "social_links": all_socials,
        "page_title": title[:500],
        "meta_description": meta_description,
        "website_context": website_context,
        "tech_audit": tech_audit,
    }


def apply_enrichment_result(lead: Lead, data: dict) -> bool:
    if not lead.lead_timezone:
        tz = detect_timezone_from_location(lead.location, lead.address)
        if tz:
            lead.lead_timezone = tz

    if not data.get("ok"):
        lead.enrichment_status = "failed"
        lead.enriched_at = utc_now()
        return False

    lead.enrichment_status = "enriched"
    lead.page_title = data.get("page_title") or lead.page_title
    lead.meta_description = data.get("meta_description") or lead.meta_description
    lead.website_context = data.get("website_context") or lead.website_context
    if not lead.first_name and data.get("contact_first_name"):
        lead.first_name = data["contact_first_name"][:120]
    if data.get("tech_audit"):
        lead.tech_audit = json.dumps(data["tech_audit"])
    if data.get("social_links"):
        lead.social_links = json.dumps(data["social_links"])
    lead.enriched_at = utc_now()

    if not lead.email and data.get("primary_email"):
        lead.email = sanitize_email_candidate(data["primary_email"])[:255] or None
    elif lead.email:
        lead.email = sanitize_email_candidate(lead.email)[:255] or None
    if lead.email:
        verify_and_update_lead(lead)
    return True


def enrich_lead(lead: Lead) -> bool:
    if not lead.website:
        lead.enrichment_status = "no_website"
        lead.enriched_at = utc_now()
        if lead.email:
            verify_and_update_lead(lead)
        return False

    result = scrape_website_context(lead.website)
    return apply_enrichment_result(lead, result)


def enrich_pending_leads_batch(app, limit: int = 100) -> dict:
    """Enrich pending leads concurrently via httpx while writing sequentially inside SQLAlchemy."""
    with app.app_context():
        pending_leads = (
            Lead.query.filter(Lead.enrichment_status == "pending")
            .order_by(Lead.id.asc())
            .limit(limit)
            .all()
        )
        targets: list[tuple[int, str | None]] = [
            (lead.id, lead.website) for lead in pending_leads
        ]

    if not targets:
        return {"processed": 0, "enriched": 0, "failed": 0}

    results: dict[int, dict] = {}
    no_website_ids: list[int] = []
    fetch_jobs: list[tuple[int, str]] = []

    for lead_id, website in targets:
        if not website:
            no_website_ids.append(lead_id)
        else:
            fetch_jobs.append((lead_id, website))

    if fetch_jobs:
        with ThreadPoolExecutor(max_workers=4) as pool:
            future_map = {
                pool.submit(scrape_website_context, site): lid
                for lid, site in fetch_jobs
            }
            for future in as_completed(future_map):
                lid = future_map[future]
                try:
                    results[lid] = future.result()
                except Exception as exc:
                    results[lid] = {"ok": False, "error": str(exc)[:200]}

    enriched_count = 0
    failed_count = 0

    with app.app_context():
        for lid in no_website_ids:
            lead = db.session.get(Lead, lid)
            if lead:
                lead.enrichment_status = "no_website"
                lead.enriched_at = utc_now()
                if lead.email:
                    verify_and_update_lead(lead)
                failed_count += 1

        for lid, data in results.items():
            lead = db.session.get(Lead, lid)
            if not lead:
                continue
            if apply_enrichment_result(lead, data):
                enriched_count += 1
            else:
                failed_count += 1

        # Also verify any unverified leads that already have emails
        unverified_with_email = Lead.query.filter(
            Lead.email.isnot(None),
            Lead.email != "",
            Lead.verification_status == "unverified",
        ).limit(limit).all()
        for u_lead in unverified_with_email:
            verify_and_update_lead(u_lead)

        db.session.commit()
        log_activity(
            "scraper",
            f"Enrich & Verify finished: {enriched_count} enriched, {failed_count} failed/no website.",
            "success" if enriched_count > 0 else "info",
        )

    return {
        "processed": len(targets),
        "enriched": enriched_count,
        "failed": failed_count,
    }
