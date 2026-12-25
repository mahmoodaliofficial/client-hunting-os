import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, unquote, urlparse

import httpx
from bs4 import BeautifulSoup
from flask import current_app

from app.models import JobRadarLead, WatchlistKeyword, db, utc_now
from app.services.activity_service import log_activity
from app.services.email_sender import get_available_sender, send_with_sender
from app.services.email_verifier import (
    is_institutional_domain,
    is_non_client_email,
    is_placeholder_email,
    is_platform_giant_domain,
    sanitize_email_candidate,
    verify_email,
)
from app.services.llm_service import LLMError, LLMNotConfiguredError, is_llm_configured
from app.services.personalization import score_and_draft_job_radar
from app.services.settings_service import (
    get_bool_setting,
    get_int_setting,
    get_setting,
    is_brave_quota_available,
    is_search_batch_due,
    is_serper_quota_available,
    is_serper_quota_error,
    is_tavily_quota_available,
    mark_brave_quota_exhausted,
    mark_search_batch_ran,
    mark_serper_quota_exhausted,
    mark_tavily_quota_exhausted,
)
from app.services.telegram_service import notify_job_radar_match
from app.services.utils import clean_whitespace, hash_url
from app.services.website_enricher import (
    _decode_cfemail,
    _is_candidate_email_valid,
    scrape_website_context,
)

logger = logging.getLogger(__name__)

HTTP_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def _strip_html(raw: str) -> str:
    if not raw:
        return ""
    if "<" not in raw:
        return clean_whitespace(html.unescape(raw))
    soup = BeautifulSoup(html.unescape(raw), "html.parser")
    return clean_whitespace(soup.get_text(" ", strip=True))


def _unwrap_ddg_url(href: str) -> str:
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    parsed = urlparse(href)
    if "duckduckgo.com" in parsed.netloc and parsed.path.startswith("/l/"):
        qs = parse_qs(parsed.query)
        uddg = qs.get("uddg")
        if uddg:
            return unquote(uddg[0])
    return href


_AGE_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(sec|second|secs|seconds|min|mins|minute|minutes|hr|hrs|hour|hours|day|days|wk|week|weeks|mo|month|months)\b",
    flags=re.I,
)


def _parse_serper_age_hours(date_str: str | None) -> float | None:
    raw = clean_whitespace(date_str or "").lower()
    if not raw:
        return None
    if "just now" in raw or "moment" in raw:
        return 0.0
    m = _AGE_RE.search(raw)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit.startswith("sec"):
        return val / 3600.0
    if unit.startswith("min"):
        return val / 60.0
    if unit.startswith(("hr", "hour")):
        return val
    if unit.startswith("day"):
        return val * 24.0
    if unit.startswith(("wk", "week")):
        return val * 168.0
    if unit.startswith("mo"):
        return val * 720.0
    return None


def _is_within_max_age(date_str: str | None, max_hours: int) -> bool:
    age = _parse_serper_age_hours(date_str)
    if age is None:
        return True
    return age <= float(max_hours)


def _query_serper_fresh(
    client: httpx.Client, serper_key: str, query: str, max_hours: int
) -> list[dict]:
    if not is_serper_quota_available():
        return []

    primary_h = max(1, min(int(max_hours), 6))
    fallback_h = max(primary_h, min(int(max_hours) * 2, 12))
    windows = [f"qdr:h{primary_h}"]
    if fallback_h > primary_h:
        windows.append(f"qdr:h{fallback_h}")

    organic: list[dict] = []
    for tbs in windows:
        resp = client.post(
            "https://google.serper.dev/search",
            headers={"X-API-KEY": serper_key, "Content-Type": "application/json"},
            json={"q": query, "tbs": tbs, "num": 10},
        )
        if resp.status_code >= 400:
            if is_serper_quota_error(resp.text) or resp.status_code in (400, 402, 429):
                mark_serper_quota_exhausted(resp.text, hours=12)
            break
        organic = resp.json().get("organic") or []
        if organic:
            break

    return [
        item for item in organic if _is_within_max_age(item.get("date"), max_hours)
    ]


_DDG_BLOCKED_UNTIL: float = 0.0


def _query_tavily_fresh(
    client: httpx.Client,
    tavily_key: str,
    query: str,
    max_hours: int,
    allowed_hosts: tuple[str, ...],
) -> list[dict]:
    if not is_tavily_quota_available():
        return []
    payload: dict = {
        "query": query,
        "search_depth": "basic",
        "time_range": "week",
        "max_results": 10,
    }
    if allowed_hosts:
        payload["include_domains"] = list(allowed_hosts)
        payload["include_domains_mode"] = "restrict"
    try:
        resp = client.post(
            "https://api.tavily.com/search",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {tavily_key}",
            },
            json=payload,
        )
    except Exception as exc:
        logger.debug("Tavily search error: %s", exc)
        return []
    if resp.status_code >= 400:
        body_l = (resp.text or "").lower()
        if resp.status_code in (402, 429, 432, 433) or any(
            tok in body_l for tok in ("credit", "quota", "limit", "exceeded")
        ):
            mark_tavily_quota_exhausted(hours=24)
        logger.warning("Tavily HTTP %s: %s", resp.status_code, (resp.text or "")[:160])
        return []
    return resp.json().get("results") or []


def _query_brave_fresh(
    client: httpx.Client,
    brave_key: str,
    query: str,
    max_hours: int,
) -> list[dict]:
    if not is_brave_quota_available():
        return []
    req_kwargs = {
        "headers": {
            "Accept": "application/json",
            "X-Subscription-Token": brave_key,
        },
        "params": {
            "q": query,
            "freshness": "pw" if max_hours > 24 else "pd",
            "count": 10,
        },
    }
    try:
        resp = client.get("https://api.search.brave.com/res/v1/web/search", **req_kwargs)
        if resp.status_code == 429 and "quota" not in (resp.text or "").lower():
            # Brave free plan has a 1 QPS rate limit; pause once before treating 429 as exhausted.
            time.sleep(1.05)
            resp = client.get("https://api.search.brave.com/res/v1/web/search", **req_kwargs)
    except Exception as exc:
        logger.debug("Brave search error: %s", exc)
        return []
    if resp.status_code >= 400:
        body_l = (resp.text or "").lower()
        if resp.status_code in (402, 429) or any(
            tok in body_l for tok in ("quota", "limit", "exceeded", "credit")
        ):
            mark_brave_quota_exhausted(hours=24)
        logger.warning("Brave HTTP %s: %s", resp.status_code, (resp.text or "")[:160])
        return []
    return (resp.json().get("web") or {}).get("results") or []


def _match_grouped_keyword(
    keyword: str | list[str], title: str, snippet: str
) -> str:
    if not isinstance(keyword, (list, tuple)):
        return keyword
    hay = f"{title} {snippet}".lower()
    for candidate in keyword:
        clean_k = clean_whitespace(candidate)
        if clean_k and clean_k.lower() in hay:
            return clean_k
    return clean_whitespace(keyword[0]) if keyword else ""


def _format_keyword_clause(keyword: str | list[str]) -> str:
    if isinstance(keyword, (list, tuple)):
        parts = [f'"{clean_whitespace(k)}"' for k in keyword if clean_whitespace(k)]
        return "(" + " OR ".join(parts) + ")" if parts else '""'
    return f'"{clean_whitespace(keyword)}"'


def _format_natural_keywords(keyword: str | list[str]) -> str:
    """Select a rotating slice of clean keywords for semantic search APIs like Tavily."""
    if isinstance(keyword, (list, tuple)):
        parts = [clean_whitespace(k) for k in keyword if clean_whitespace(k)]
        if not parts:
            return ""
        if len(parts) <= 3:
            return " OR ".join(parts)
        batch_size = 3
        chunks = [parts[i : i + batch_size] for i in range(0, len(parts), batch_size)]
        idx = utc_now().hour % len(chunks)
        return " OR ".join(chunks[idx])
    return clean_whitespace(keyword)


_JOB_SEEKER_NOISE_TOKENS = (
    "[for hire]",
    "[offer]",
    "opentowork",
    "#opentowork",
    "open to work",
    "looking for a job",
    "looking for opportunities",
    "looking for clients",
    "available for hire",
    "hire me",
    "i build websites",
    "i'm a developer",
    "i am a developer",
    "my portfolio",
    "dm me for",
    "our agency",
    "we offer",
    "tutorial",
    "source code",
    "follow for more",
    "open source contributor",
    "need a web developer for your next project? i",
    "full-time",
    "full time",
    "w2",
    "salaried",
)


def _filter_buyer_intent_posts(
    items: list[dict], blocked_url_parts: tuple[str, ...] = ()
) -> list[dict]:
    kept: list[dict] = []
    for item in items:
        url_l = (item.get("url") or "").lower()
        if blocked_url_parts and any(p in url_l for p in blocked_url_parts):
            continue
        hay_l = f"{item.get('title', '')} {item.get('snippet', '')}".lower()
        if not hay_l.strip():
            continue
        if any(tok in hay_l for tok in _JOB_SEEKER_NOISE_TOKENS):
            continue
        kept.append(item)
    return kept


def _append_dork_results(
    results: list[dict],
    raw_items: list[dict],
    allowed_hosts: tuple[str, ...],
    source_fn,
    engine_label: str,
    keyword: str | list[str],
    url_key: str = "link",
    snippet_key: str = "snippet",
) -> None:
    for item in raw_items:
        link = (item.get(url_key) or item.get("url") or item.get("link") or "").strip()
        if not link:
            continue
        if allowed_hosts and not any(h in link.lower() for h in allowed_hosts):
            continue
        title = clean_whitespace(item.get("title") or "Post")
        snippet = clean_whitespace(item.get(snippet_key) or "")
        results.append(
            {
                "source": source_fn(link, engine_label),
                "title": title,
                "url": link,
                "snippet": snippet,
                "author": "",
                "matched_keyword": _match_grouped_keyword(keyword, title, snippet),
                "posted_at": utc_now(),
            }
        )


def _any_search_api_ready() -> bool:
    if get_setting("serper_api_key").strip() and is_serper_quota_available():
        return True
    if get_setting("tavily_api_key").strip() and is_tavily_quota_available():
        return True
    if get_setting("brave_search_api_key").strip() and is_brave_quota_available():
        return True
    return bool(
        get_setting("google_cse_api_key").strip() and get_setting("google_cse_cx").strip()
    )


def _search_public_web_dork(
    query: str,
    keyword: str | list[str],
    max_hours: int,
    allowed_hosts: tuple[str, ...],
    source_fn,
    allow_ddg: bool = False,
    tavily_query: str | None = None,
) -> list[dict]:
    """
    Search public web posts using Serper -> Tavily (1,000/mo recurring) ->
    Brave Search -> Google Custom Search -> optional DDG HTML.
    Never logs in or bypasses private social walls/CAPTCHAs.
    """
    global _DDG_BLOCKED_UNTIL
    serper_key = get_setting("serper_api_key").strip()
    tavily_key = get_setting("tavily_api_key").strip()
    brave_key = get_setting("brave_search_api_key").strip()
    google_cse_key = get_setting("google_cse_api_key").strip()
    google_cse_cx = get_setting("google_cse_cx").strip()

    results: list[dict] = []
    with httpx.Client(headers=HTTP_HEADERS, timeout=12.0, follow_redirects=True) as client:
        if serper_key and is_serper_quota_available():
            raw_serper = _query_serper_fresh(client, serper_key, query, max_hours)
            _append_dork_results(
                results, raw_serper, allowed_hosts, source_fn, "Serper", keyword
            )
            if results or is_serper_quota_available():
                return results

        if tavily_key and is_tavily_quota_available():
            raw_tavily = _query_tavily_fresh(
                client, tavily_key, tavily_query or query, max_hours, allowed_hosts
            )
            _append_dork_results(
                results,
                raw_tavily,
                allowed_hosts,
                source_fn,
                "Tavily",
                keyword,
                url_key="url",
                snippet_key="content",
            )
            if results or is_tavily_quota_available():
                return results

        if brave_key and is_brave_quota_available():
            raw_brave = _query_brave_fresh(client, brave_key, query, max_hours)
            _append_dork_results(
                results,
                raw_brave,
                allowed_hosts,
                source_fn,
                "Brave",
                keyword,
                url_key="url",
                snippet_key="description",
            )
            if results or is_brave_quota_available():
                return results

        if google_cse_key and google_cse_cx:
            resp = client.get(
                "https://www.googleapis.com/customsearch/v1",
                params={
                    "key": google_cse_key,
                    "cx": google_cse_cx,
                    "q": query,
                    "dateRestrict": "d1",
                    "num": 10,
                },
            )
            if resp.status_code < 400:
                _append_dork_results(
                    results,
                    resp.json().get("items") or [],
                    allowed_hosts,
                    source_fn,
                    "Google CSE",
                    keyword,
                )
                return results

        if allow_ddg and time.monotonic() >= _DDG_BLOCKED_UNTIL:
            try:
                resp = client.post(
                    "https://html.duckduckgo.com/html/",
                    data={"q": query, "df": "d"},
                )
                body_lower = (resp.text or "").lower()
                if resp.status_code in (202, 403, 429) or "captcha" in body_lower or "anomaly" in body_lower:
                    _DDG_BLOCKED_UNTIL = time.monotonic() + 21600.0
                    logger.info("DuckDuckGo HTML rate-limited/CAPTCHA'd on cloud IP; skipping DDG for 6h.")
                elif resp.status_code < 400:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    for card in soup.select(".result")[:10]:
                        anchor = card.select_one("a.result__a")
                        if not anchor:
                            continue
                        link = _unwrap_ddg_url(anchor.get("href") or "")
                        if allowed_hosts and not any(h in link.lower() for h in allowed_hosts):
                            continue
                        snip_el = card.select_one(".result__snippet")
                        title = clean_whitespace(anchor.get_text(" ", strip=True))
                        snippet = clean_whitespace(
                            snip_el.get_text(" ", strip=True) if snip_el else ""
                        )
                        results.append(
                            {
                                "source": source_fn(link, "DuckDuckGo"),
                                "title": title,
                                "url": link,
                                "snippet": snippet,
                                "author": "",
                                "matched_keyword": _match_grouped_keyword(keyword, title, snippet),
                                "posted_at": utc_now(),
                            }
                        )
            except Exception as exc:
                _DDG_BLOCKED_UNTIL = time.monotonic() + 3600.0
                logger.debug("DuckDuckGo fallback error: %s", exc)

    return results


def discover_linkedin_dork(keyword: str | list[str]) -> list[dict]:
    """
    Passive LinkedIn freelance-project discovery via Search APIs (Serper/Tavily/Brave/CSE).
    NEVER logs into LinkedIn or automates LinkedIn connections/DMs.
    """
    max_hours = max(1, get_int_setting("job_radar_max_age_hours", 3))
    kw_clause = _format_keyword_clause(keyword)
    base_terms = (
        '("freelancer" OR "need a developer" OR "looking for a developer" '
        'OR "need someone to build" OR "build a website" OR "build an app" OR "freelance") '
        f'{kw_clause} -recruiter -"full-time" -"full time"'
    )
    tavily_q = (
        '("looking for a developer" OR "need a developer" OR "looking for a freelancer" '
        'OR "need someone to build" OR "need a website") '
        f"({_format_natural_keywords(keyword)})"
    )
    raw = _search_public_web_dork(
        query=f"site:linkedin.com/posts {base_terms}",
        tavily_query=tavily_q,
        keyword=keyword,
        max_hours=max_hours,
        allowed_hosts=("linkedin.com",),
        source_fn=lambda _link, eng: f"LinkedIn ({eng})",
        allow_ddg=True,
    )
    return _filter_buyer_intent_posts(raw, blocked_url_parts=("/pulse/", "/jobs/view/"))


def discover_reddit_dork(keyword: str | list[str]) -> list[dict]:
    """
    Discover recent Reddit freelance project posts via Search APIs when direct Reddit
    JSON is rate-limited on cloud IPs.
    """
    max_hours = max(1, get_int_setting("job_radar_max_age_hours", 3))
    kw_clause = _format_keyword_clause(keyword)
    query = (
        f'(site:reddit.com/r/forhire OR site:reddit.com/r/freelance_forhire '
        f'OR site:reddit.com/r/slavelabour OR site:reddit.com/r/DoneDirtCheap) '
        f'("[Hiring]" OR "[TASK]" OR "looking for" OR "need") {kw_clause} '
        f'-"[For Hire]" -"[Offer]" -"full-time"'
    )
    tavily_q = f"hiring looking for freelance developer build project {_format_natural_keywords(keyword)}"
    raw = _search_public_web_dork(
        query=query,
        tavily_query=tavily_q,
        keyword=keyword,
        max_hours=max_hours,
        allowed_hosts=("reddit.com",),
        source_fn=lambda _link, eng: f"Reddit ({eng})",
        allow_ddg=False,
    )
    return _filter_buyer_intent_posts(raw)


def _label_social_source(link: str, engine: str) -> str:
    lower = (link or "").lower()
    if "facebook.com" in lower:
        return f"Facebook ({engine})"
    if "instagram.com" in lower:
        return f"Instagram ({engine})"
    if "threads.net" in lower or "threads.com" in lower:
        return f"Threads ({engine})"
    if "x.com" in lower or "twitter.com" in lower:
        return f"X / Twitter ({engine})"
    return f"Social ({engine})"


def discover_social_dork(keyword: str | list[str]) -> list[dict]:
    """
    Passive public search across Facebook, Instagram, Threads, and X/Twitter
    via Serper / Tavily / Brave / Google CSE (zero logins or private DMs).
    """
    if not _any_search_api_ready():
        return []

    max_hours = max(1, get_int_setting("job_radar_max_age_hours", 3))
    kw_clause = _format_keyword_clause(keyword)
    intent_terms = (
        '("looking for a developer" OR "need a website" OR "need an app" '
        'OR "looking for a freelancer" OR "need someone to build" OR "hiring freelance") '
        f'{kw_clause} -recruiter -"full-time"'
    )
    query = (
        f'(site:facebook.com/groups OR site:facebook.com/posts OR site:instagram.com '
        f'OR site:threads.net OR site:x.com OR site:twitter.com) {intent_terms}'
    )
    tavily_q = (
        '("looking for a developer" OR "need a website" OR "need an app" '
        'OR "looking for a freelancer" OR "need someone to build") '
        f"({_format_natural_keywords(keyword)})"
    )
    raw = _search_public_web_dork(
        query=query,
        tavily_query=tavily_q,
        keyword=keyword,
        max_hours=max_hours,
        allowed_hosts=("facebook.com", "instagram.com", "threads.net", "threads.com", "x.com", "twitter.com"),
        source_fn=_label_social_source,
        allow_ddg=False,
    )
    return _filter_buyer_intent_posts(raw, blocked_url_parts=("/reel/", "/stories/", "/share/r/"))


def _parse_reddit_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url, headers={"User-Agent": "ClientHuntingOS/1.0 (PassiveJobRadar)"})
    if resp.status_code >= 400:
        return []
    data = resp.json()
    children = (data.get("data") or {}).get("children") or []
    max_hours = max(1, get_int_setting("job_radar_max_age_hours", 3))
    now_utc = utc_now()
    posts: list[dict] = []
    for child in children:
        item = child.get("data") or {}
        title = clean_whitespace(item.get("title") or "")
        title_lower = title.lower()
        # Exclude job-seekers posting "[For Hire]" on r/forhire or "$bid" offers
        if "[for hire]" in title_lower or "[offer]" in title_lower:
            continue
        # Exclude salaried full-time employee postings (focus strictly on freelance project clients)
        if any(tok in title_lower for tok in ("full-time", "full time", "w2", "salaried")):
            continue
        permalink = item.get("permalink") or ""
        post_url = (
            f"https://www.reddit.com{permalink}"
            if permalink.startswith("/")
            else (item.get("url") or "")
        )
        if not post_url or not title:
            continue
        subreddit = item.get("subreddit") or "reddit"
        created_utc = item.get("created_utc")
        if created_utc:
            posted_dt = datetime.fromtimestamp(float(created_utc), tz=timezone.utc).replace(tzinfo=None)
            if (now_utc - posted_dt).total_seconds() > max_hours * 3600:
                continue
        else:
            posted_dt = now_utc
        posts.append(
            {
                "source": f"Reddit r/{subreddit}",
                "title": title,
                "url": post_url,
                "snippet": clean_whitespace(item.get("selftext") or "")[:1500],
                "author": item.get("author") or "",
                "posted_at": posted_dt,
            }
        )
    return posts


def _extract_links_from_html(raw: str) -> list[str]:
    if not raw or "<a" not in raw.lower():
        return []
    soup = BeautifulSoup(html.unescape(raw), "html.parser")
    urls: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("http://", "https://")) and href not in urls:
            urls.append(href)
    return urls


def _parse_hn_algolia_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    hits = (resp.json() or {}).get("hits") or []
    posts: list[dict] = []
    for item in hits[:40]:
        raw_html = item.get("comment_text") or ""
        text = _strip_html(raw_html)
        if not text:
            continue
        text_lower = text.lower()
        if "seeking work" in text_lower or "[for hire]" in text_lower:
            continue
        if not any(tok in text_lower for tok in ("seeking freelancer", "hiring", "freelance", "contract")):
            continue
        obj_id = item.get("objectID")
        if not obj_id:
            continue
        post_url = f"https://news.ycombinator.com/item?id={obj_id}"
        author = clean_whitespace(item.get("author") or "")
        ext_links = [
            u for u in _extract_links_from_html(raw_html)
            if "news.ycombinator.com" not in u.lower()
        ]
        created_i = item.get("created_at_i")
        posted_dt = (
            datetime.fromtimestamp(int(created_i), tz=timezone.utc).replace(tzinfo=None)
            if created_i
            else utc_now()
        )
        title = clean_whitespace(f"{author}: {text[:95]}") if author else clean_whitespace(text[:110])
        snippet_text = text[:1400]
        if ext_links:
            snippet_text = f"{snippet_text} Links: {' '.join(ext_links[:2])}"[:1500]
        posts.append(
            {
                "source": "HackerNews",
                "title": title,
                "url": post_url,
                "snippet": snippet_text,
                "author": author,
                "external_links": ext_links,
                "posted_at": posted_dt,
            }
        )
    return posts


def _parse_remotive_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    jobs = (resp.json() or {}).get("jobs") or []
    posts: list[dict] = []
    for entry in jobs[:40]:
        if not isinstance(entry, dict):
            continue
        title = clean_whitespace(entry.get("title") or "")
        company = clean_whitespace(entry.get("company_name") or "")
        url = (entry.get("url") or "").strip()
        if not title or not url:
            continue
        tags = ", ".join(entry.get("tags") or [])
        job_type = clean_whitespace(entry.get("job_type") or "")
        desc = _strip_html(entry.get("description") or "")
        ext_links = _extract_links_from_html(entry.get("description") or "")
        posts.append(
            {
                "source": "Remotive",
                "title": f"{title} @ {company}" if company else title,
                "url": url,
                "snippet": clean_whitespace(f"{tags} {job_type}. {desc}")[:1500],
                "author": company,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_himalayas_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    jobs = (resp.json() or {}).get("jobs") or []
    posts: list[dict] = []
    for entry in jobs[:40]:
        if not isinstance(entry, dict):
            continue
        title = clean_whitespace(entry.get("title") or "")
        company = clean_whitespace(entry.get("companyName") or "")
        url = (entry.get("applicationLink") or entry.get("guid") or "").strip()
        if not title or not url:
            continue
        cats = ", ".join(entry.get("categories") or [])
        emp_type = clean_whitespace(entry.get("employmentType") or "")
        desc = _strip_html(entry.get("description") or entry.get("excerpt") or "")
        ext_links = _extract_links_from_html(entry.get("description") or "")
        posts.append(
            {
                "source": "Himalayas",
                "title": f"{title} @ {company}" if company else title,
                "url": url,
                "snippet": clean_whitespace(f"{cats} {emp_type}. {desc}")[:1500],
                "author": company,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_jobicy_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    jobs = (resp.json() or {}).get("jobs") or []
    posts: list[dict] = []
    for entry in jobs[:40]:
        if not isinstance(entry, dict):
            continue
        title = clean_whitespace(entry.get("jobTitle") or "")
        company = clean_whitespace(entry.get("companyName") or "")
        url = (entry.get("url") or "").strip()
        if not title or not url:
            continue
        ind = clean_whitespace(str(entry.get("jobIndustry") or ""))
        jtype = clean_whitespace(str(entry.get("jobType") or ""))
        raw_desc = entry.get("jobDescription") or entry.get("jobExcerpt") or ""
        desc = _strip_html(raw_desc)
        ext_links = _collect_external_urls(raw_desc)
        posts.append(
            {
                "source": "Jobicy",
                "title": f"{title} @ {company}" if company else title,
                "url": url,
                "snippet": clean_whitespace(f"{ind} {jtype}. {desc}")[:1500],
                "author": company,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_remoteok_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    items = resp.json()
    if not isinstance(items, list):
        return []
    posts: list[dict] = []
    for entry in items[1:40]:  # Element 0 is API legal metadata
        if not isinstance(entry, dict):
            continue
        position = clean_whitespace(entry.get("position") or "")
        company = clean_whitespace(entry.get("company") or "")
        url = entry.get("url") or entry.get("apply_url") or ""
        if not position or not url:
            continue
        if url.startswith("/"):
            url = f"https://remoteok.com{url}"
        tags = ", ".join(entry.get("tags") or [])
        desc = _strip_html(entry.get("description") or "")
        ext_links = _extract_links_from_html(entry.get("description") or "")
        posts.append(
            {
                "source": "RemoteOK",
                "title": f"{position} @ {company}" if company else position,
                "url": url,
                "snippet": clean_whitespace(f"{tags}. {desc}")[:1500],
                "author": company,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_xml_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    root = ET.fromstring(resp.text)
    posts: list[dict] = []
    host = urlparse(feed_url).netloc.replace("www.", "") or "RSS Feed"
    source_label = (
        "WeWorkRemotely"
        if "weworkremotely" in host
        else ("Upwork RSS" if "upwork" in host else f"Feed ({host})")
    )

    # RSS 2.0 <channel><item>
    for item in root.findall(".//item")[:40]:
        title = clean_whitespace(item.findtext("title") or "")
        link = clean_whitespace(item.findtext("link") or "")
        raw_desc = item.findtext("description") or ""
        desc = _strip_html(raw_desc)
        if title and link:
            posts.append(
                {
                    "source": source_label,
                    "title": title,
                    "url": link,
                    "snippet": desc[:1500],
                    "author": "",
                    "external_links": _collect_external_urls(raw_desc),
                    "posted_at": utc_now(),
                }
            )

    # Atom <entry>
    if not posts:
        ns = {"atom": "http://www.w3.org/2005/Atom"}
        entries = root.findall(".//atom:entry", ns) or root.findall(".//entry")
        for entry in entries[:40]:
            title_el = entry.find("atom:title", ns) or entry.find("title")
            link_el = entry.find("atom:link", ns) or entry.find("link")
            sum_el = (
                entry.find("atom:summary", ns)
                or entry.find("summary")
                or entry.find("atom:content", ns)
                or entry.find("content")
            )
            title = clean_whitespace(title_el.text if title_el is not None and title_el.text else "")
            link = ""
            if link_el is not None:
                link = link_el.attrib.get("href") or (link_el.text or "")
            raw_desc = sum_el.text if sum_el is not None and sum_el.text else ""
            desc = _strip_html(raw_desc)
            if title and link:
                posts.append(
                    {
                        "source": source_label,
                        "title": title,
                        "url": link.strip(),
                        "snippet": desc[:1500],
                        "author": "",
                        "external_links": _collect_external_urls(raw_desc),
                        "posted_at": utc_now(),
                    }
                )
    return posts


def _parse_freelancer_api_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    projects = ((resp.json() or {}).get("result") or {}).get("projects") or []
    posts: list[dict] = []
    for proj in projects[:40]:
        if not isinstance(proj, dict):
            continue
        title = clean_whitespace(proj.get("title") or "")
        seo_url = (proj.get("seo_url") or "").strip("/")
        proj_id = proj.get("id")
        url = (
            f"https://www.freelancer.com/projects/{seo_url}"
            if seo_url
            else (f"https://www.freelancer.com/projects/{proj_id}" if proj_id else "")
        )
        if not title or not url:
            continue
        curr = (proj.get("currency") or {}).get("code") or ""
        budget = proj.get("budget") or {}
        bmin, bmax = budget.get("minimum"), budget.get("maximum")
        budget_str = f"[{curr} {bmin}-{bmax}] " if (bmin or bmax) else ""
        desc = clean_whitespace(proj.get("description") or proj.get("preview_description") or "")
        ext_links = re.findall(r"https?://[^\s<>\"')]+", desc)
        posts.append(
            {
                "source": "Freelancer.com",
                "title": title,
                "url": url,
                "snippet": clean_whitespace(f"{budget_str}{desc}")[:1500],
                "author": "",
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_mastodon_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    statuses = resp.json()
    if not isinstance(statuses, list):
        return []
    posts: list[dict] = []
    for st in statuses[:30]:
        if not isinstance(st, dict):
            continue
        raw_content = st.get("content") or ""
        text = _strip_html(raw_content)
        url = (st.get("url") or "").strip()
        if not text or not url:
            continue
        acct = st.get("account") or {}
        bio_html = acct.get("note") or ""
        fields_html = " ".join(str((f or {}).get("value") or "") for f in (acct.get("fields") or []))
        bio_text = _strip_html(f"{bio_html} {fields_html}")
        ext_links = [
            u
            for u in _extract_links_from_html(f"{raw_content} {bio_html} {fields_html}")
            if "mastodon." not in u.lower()
        ]
        author = clean_whitespace(acct.get("display_name") or acct.get("acct") or "")
        snippet = clean_whitespace(f"{text} {bio_text}")[:1500]
        posts.append(
            {
                "source": "Mastodon Social",
                "title": clean_whitespace(f"{author}: {text[:95]}") if author else text[:110],
                "url": url,
                "snippet": snippet,
                "author": author,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_github_issues_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    items = (resp.json() or {}).get("items") or []
    posts: list[dict] = []
    for it in items[:30]:
        if not isinstance(it, dict):
            continue
        title = clean_whitespace(it.get("title") or "")
        url = (it.get("html_url") or "").strip()
        if not title or not url:
            continue
        body = clean_whitespace(it.get("body") or "")
        author = clean_whitespace((it.get("user") or {}).get("login") or "")
        ext_links = [
            u
            for u in re.findall(r"https?://[^\s<>\"')]+", body)
            if "github.com" not in u.lower()
        ]
        posts.append(
            {
                "source": "GitHub Bounties",
                "title": title,
                "url": url,
                "snippet": body[:1500],
                "author": author,
                "external_links": ext_links,
                "posted_at": utc_now(),
            }
        )
    return posts


def _parse_devto_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    articles = resp.json()
    if not isinstance(articles, list):
        return []
    now_utc = utc_now()
    posts: list[dict] = []
    for art in articles[:30]:
        if not isinstance(art, dict):
            continue
        pub_raw = (art.get("published_at") or art.get("published_timestamp") or "").strip()
        posted_dt = now_utc
        if pub_raw:
            try:
                parsed_dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                posted_dt = parsed_dt.astimezone(timezone.utc).replace(tzinfo=None)
                if (now_utc - posted_dt).total_seconds() > 14 * 86400:
                    continue
            except Exception:
                pass
        title = clean_whitespace(art.get("title") or "")
        url = (art.get("url") or "").strip()
        if not title or not url:
            continue
        tags = ", ".join(art.get("tag_list") or [])
        desc = clean_whitespace(art.get("description") or "")
        author = clean_whitespace((art.get("user") or {}).get("name") or "")
        posts.append(
            {
                "source": "Dev.to",
                "title": title,
                "url": url,
                "snippet": clean_whitespace(f"{tags}. {desc}")[:1500],
                "author": author,
                "posted_at": posted_dt,
            }
        )
    return posts


def _parse_telegram_public_feed(feed_url: str, client: httpx.Client) -> list[dict]:
    """Parse public Telegram web channel preview pages (https://t.me/s/<channel>)."""
    resp = client.get(feed_url)
    if resp.status_code >= 400:
        return []
    soup = BeautifulSoup(resp.text or "", "html.parser")
    parsed_feed = urlparse(feed_url)
    channel_slug = parsed_feed.path.strip("/").split("/")[-1] or "channel"
    posts: list[dict] = []
    for wrap in soup.select(".tgme_widget_message_wrap")[-30:]:
        msg_el = wrap.select_one(".tgme_widget_message_text")
        if not msg_el:
            continue
        raw_html = str(msg_el)
        text = clean_whitespace(msg_el.get_text(" ", strip=True))
        if not text:
            continue
        date_anchor = wrap.select_one("a.tgme_widget_message_date")
        post_url = (date_anchor.get("href") or "").strip() if date_anchor else ""
        if not post_url:
            continue
        owner_el = wrap.select_one(".tgme_widget_message_owner_name")
        author = (
            clean_whitespace(owner_el.get_text(" ", strip=True))
            if owner_el
            else channel_slug
        )
        time_el = wrap.select_one("time[datetime]")
        posted_dt = utc_now()
        if time_el and time_el.get("datetime"):
            try:
                dt = datetime.fromisoformat(time_el["datetime"].replace("Z", "+00:00"))
                posted_dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
            except Exception:
                pass
        ext_links = [
            u
            for u in _extract_links_from_html(raw_html)
            if "t.me/" not in u.lower() and "telegram.me/" not in u.lower()
        ]
        snippet_text = text[:1400]
        if ext_links:
            snippet_text = f"{snippet_text} Links: {' '.join(ext_links[:2])}"[:1500]
        posts.append(
            {
                "source": f"Telegram (@{channel_slug})",
                "title": clean_whitespace(text[:110]),
                "url": post_url,
                "snippet": snippet_text,
                "author": author,
                "external_links": ext_links,
                "posted_at": posted_dt,
            }
        )
    return list(reversed(posts))


def fetch_configured_feeds(feed_urls: list[str]) -> list[dict]:
    all_posts: list[dict] = []
    with httpx.Client(headers=HTTP_HEADERS, timeout=18.0, follow_redirects=True) as client:
        for url in feed_urls:
            clean_u = url.strip()
            if not clean_u:
                continue
            try:
                lower = clean_u.lower()
                if "reddit.com" in lower and ".json" in lower:
                    all_posts.extend(_parse_reddit_feed(clean_u, client))
                elif "t.me/s/" in lower or "telegram.me/s/" in lower:
                    all_posts.extend(_parse_telegram_public_feed(clean_u, client))
                elif "hn.algolia.com" in lower:
                    all_posts.extend(_parse_hn_algolia_feed(clean_u, client))
                elif "freelancer.com/api/" in lower:
                    all_posts.extend(_parse_freelancer_api_feed(clean_u, client))
                elif "/api/v1/timelines/" in lower:
                    all_posts.extend(_parse_mastodon_feed(clean_u, client))
                elif "api.github.com/search/issues" in lower:
                    all_posts.extend(_parse_github_issues_feed(clean_u, client))
                elif "dev.to/api/articles" in lower:
                    all_posts.extend(_parse_devto_feed(clean_u, client))
                elif "remotive.com" in lower:
                    all_posts.extend(_parse_remotive_feed(clean_u, client))
                elif "himalayas.app" in lower:
                    all_posts.extend(_parse_himalayas_feed(clean_u, client))
                elif "jobicy.com" in lower:
                    all_posts.extend(_parse_jobicy_feed(clean_u, client))
                elif "remoteok.com/api" in lower:
                    all_posts.extend(_parse_remoteok_feed(clean_u, client))
                else:
                    all_posts.extend(_parse_xml_feed(clean_u, client))
            except Exception as exc:
                logger.debug("Feed fetch skipped for %s: %s", clean_u, exc)
    return all_posts


def _contains_negative(text: str, negative_words: list[str]) -> bool:
    lower = (text or "").lower()
    return any(neg in lower for neg in negative_words)


def _match_feed_posts_to_watchlist(
    feed_posts: list[dict], wl: WatchlistKeyword
) -> list[dict]:
    kw_lower = wl.keyword.strip().lower()
    neg_words = wl.negative_list()
    matched: list[dict] = []
    is_reddit_wl = "reddit" in wl.source_set()
    is_feeds_wl = "feeds" in wl.source_set()

    for post in feed_posts:
        src_l = (post.get("source") or "").lower()
        if "reddit" in src_l and not is_reddit_wl:
            continue
        if "reddit" not in src_l and not is_feeds_wl:
            continue

        haystack = f"{post.get('title', '')} {post.get('snippet', '')}".lower()
        if kw_lower not in haystack:
            continue
        if _contains_negative(haystack, neg_words):
            continue

        item = dict(post)
        item["matched_keyword"] = wl.keyword
        matched.append(item)
    return matched


POST_EMAIL_RE = re.compile(
    r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,10}\b"
)

_WALLED_OR_BOARD_HOSTS = (
    "linkedin.com",
    "reddit.com",
    "facebook.com",
    "instagram.com",
    "threads.net",
    "threads.com",
    "twitter.com",
    "x.com",
    "news.ycombinator.com",
    "github.com",
    "freelancer.com",
    "mastodon.social",
    "dev.to",
    "remoteok.com",
    "weworkremotely.com",
    "remotive.com",
    "himalayas.app",
    "jobicy.com",
    "t.me",
    "telegram.me",
)

_NOISE_URL_HOSTS = (
    "t.co",
    "bit.ly",
    "lnkd.in",
    "forms.gle",
    "docs.google.com",
    "calendly.com",
    "zoom.us",
    "meet.google.com",
    "youtube.com",
    "youtu.be",
    "imgur.com",
    "giphy.com",
    "kym-cdn.com",
    "media2.dev.to",
    "shields.io",
    "badge.fury.io",
    "w3.org",
    "googleusercontent.com",
)
PLAIN_URL_RE = re.compile(r"https?://[^\s<>\"'\)\]]+", flags=re.I)
_GITHUB_URL_RE = re.compile(
    r"github\.com/([a-zA-Z0-9_.\-]+)/([a-zA-Z0-9_.\-]+)(?:/issues/(\d+))?",
    flags=re.I,
)
_DEVTO_URL_RE = re.compile(
    r"dev\.to/([a-zA-Z0-9_\-]+)(?:/([a-zA-Z0-9_\-]+))?",
    flags=re.I,
)


_SOCIAL_SOURCE_HINTS = (
    "linkedin",
    "facebook",
    "instagram",
    "threads",
    "twitter",
    "x.com",
)
_SOCIAL_COMMENT_CUT_RE = re.compile(
    r"(?:#\s*Comments\b|\n\s*Comments\b|\bComments\s*[-–—]\s*|\bView all \d+ comments\b|\bMost relevant\b)",
    flags=re.I,
)
_SOCIAL_PITCH_SNIPPET_RE = re.compile(
    r"(?:^\s*(?:int(?:e)?rested|cfbr|dm sent|check dm)\b|"
    r"\b(?:websites? for clients|i(?:'m| am) an individual (?:web |wordpress |app |software )?(?:designer|developer)|"
    r"i(?:'m| am) a freelance\b|i(?:'d| would) be interested in\b|happy to connect,|"
    r"years? of (?:production )?experience|we offer custom website|hire me|"
    r"available to join immediately|immediately available|open to opportunities|"
    r"my resume|my cv|attached resume|please find my (?:resume|cv|portfolio)|"
    r"i(?:'m| am) applying for|i have \d+\+? years of experience)\b)",
    flags=re.I,
)


def _is_github_bounty_post(source: str | None, url: str | None) -> bool:
    return "github" in (source or "").lower() or "github.com/" in (url or "").lower()


def _is_vip_manual_dm_candidate(lead: JobRadarLead) -> bool:
    """Return True when a high-score non-email lead should alert via DM/WhatsApp channels."""
    if not get_bool_setting("job_radar_notify_vip_manual_dm", False):
        return False
    vip_min = get_int_setting("job_radar_vip_min_score", 8)
    if (lead.relevance_score or 0) < vip_min:
        return False
    if _is_github_bounty_post(lead.source, lead.url):
        return False
    src_l = (lead.source or "").lower()
    return any(
        tok in src_l
        for tok in (
            "reddit",
            "linkedin",
            "facebook",
            "instagram",
            "threads",
            "twitter",
            "hackernews",
            "telegram",
            "freelancer",
            "remoteok",
            "weworkremotely",
            "mastodon",
        )
    )


def _is_social_post(source: str | None, url: str | None) -> bool:
    hay = f"{source or ''} {url or ''}".lower()
    return any(tok in hay for tok in _SOCIAL_SOURCE_HINTS)


def _clean_social_contact_text(
    title: str | None, snippet: str | None, source: str | None = "", url: str | None = ""
) -> tuple[str, str]:
    """Strip social post comments and third-party agency pitches before extracting buyer emails or URLs."""
    clean_title = title or ""
    clean_snippet = snippet or ""
    if not _is_social_post(source, url):
        return clean_title, clean_snippet
    body_before_comments = _SOCIAL_COMMENT_CUT_RE.split(clean_snippet, maxsplit=1)[0]
    if _SOCIAL_PITCH_SNIPPET_RE.search(body_before_comments):
        body_before_comments = ""
    return clean_title, body_before_comments


def _is_candidate_company_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    host = (urlparse(u).hostname or urlparse(u).netloc.split(":", 1)[0]).lower()
    if not host:
        return False
    if is_institutional_domain(host) or is_platform_giant_domain(host):
        return False
    if any(h in host for h in _WALLED_OR_BOARD_HOSTS):
        return False
    if any(h in host for h in _NOISE_URL_HOSTS):
        return False
    if u.lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf")):
        return False
    return True


def _collect_external_urls(*chunks: str) -> list[str]:
    urls: list[str] = []
    for chunk in chunks:
        if not chunk:
            continue
        for href in _extract_links_from_html(chunk):
            clean_u = href.rstrip(".,;:!?)']\"")
            if _is_candidate_company_url(clean_u) and clean_u not in urls:
                urls.append(clean_u)
        for match in PLAIN_URL_RE.findall(html.unescape(chunk)):
            clean_u = match.rstrip(".,;:!?)']\"")
            if _is_candidate_company_url(clean_u) and clean_u not in urls:
                urls.append(clean_u)
    return urls


def extract_post_email(
    title: str | None,
    snippet: str | None,
    source: str | None = "",
    url: str | None = "",
) -> str:
    clean_title, clean_snippet = _clean_social_contact_text(title, snippet, source, url)
    combined = html.unescape(f"{clean_title} {clean_snippet}")
    normalized = re.sub(r"\s*(?:\[at\]|\(at\))\s*", "@", combined, flags=re.I)
    normalized = re.sub(r"\s*(?:\[dot\]|\(dot\))\s*", ".", normalized, flags=re.I)
    for match in POST_EMAIL_RE.findall(normalized):
        candidate = sanitize_email_candidate(match)
        if _is_candidate_email_valid(candidate):
            return candidate
    return ""


def _enrich_github_contact(
    post_url: str, candidate_urls: list[str], client: httpx.Client
) -> str:
    m = _GITHUB_URL_RE.search(post_url or "")
    if not m:
        return ""
    owner, repo, issue_num = m.group(1), m.group(2), m.group(3)
    gh_headers = {"Accept": "application/vnd.github+json", "User-Agent": "ClientHuntingOS/1.0"}
    try:
        u_resp = client.get(f"https://api.github.com/users/{owner}", headers=gh_headers)
        if u_resp.status_code < 400:
            udata = u_resp.json() or {}
            pub_email = sanitize_email_candidate(udata.get("email") or "")
            if pub_email and _is_candidate_email_valid(pub_email):
                return pub_email
            blog = (udata.get("blog") or "").strip()
            if blog and not blog.startswith(("http://", "https://")):
                blog = f"https://{blog}"
            if _is_candidate_company_url(blog) and blog not in candidate_urls:
                candidate_urls.append(blog)
    except Exception:
        pass
    if issue_num:
        try:
            c_resp = client.get(
                f"https://api.github.com/repos/{owner}/{repo}/issues/{issue_num}/comments?per_page=5",
                headers=gh_headers,
            )
            if c_resp.status_code < 400 and isinstance(c_resp.json(), list):
                owner_l = owner.lower()
                for cm in c_resp.json():
                    comment_author = (((cm or {}).get("user") or {}).get("login") or "").lower()
                    if comment_author and comment_author != owner_l:
                        continue
                    body = (cm or {}).get("body") or ""
                    found = extract_post_email("", body)
                    if found:
                        return found
        except Exception:
            pass
    return ""


def _enrich_devto_contact(
    post_url: str, candidate_urls: list[str], client: httpx.Client
) -> str:
    m = _DEVTO_URL_RE.search(post_url or "")
    if not m:
        return ""
    username, slug = m.group(1), m.group(2)
    try:
        u_resp = client.get(f"https://dev.to/api/users/by_username?url={username}")
        if u_resp.status_code < 400:
            website = ((u_resp.json() or {}).get("website_url") or "").strip()
            if _is_candidate_company_url(website) and website not in candidate_urls:
                candidate_urls.append(website)
    except Exception:
        pass
    if slug:
        try:
            a_resp = client.get(f"https://dev.to/api/articles/{username}/{slug}")
            if a_resp.status_code < 400:
                adata = a_resp.json() or {}
                body = f"{adata.get('body_markdown') or ''} {adata.get('body_html') or ''}"
                found = extract_post_email("", body)
                if found:
                    return found
                for u in _collect_external_urls(body):
                    if u not in candidate_urls:
                        candidate_urls.append(u)
        except Exception:
            pass
    return ""


def _resolve_post_contact_email(post: dict) -> str:
    source = post.get("source") or ""
    post_url = (post.get("url") or "").strip()
    lower_u = post_url.lower()
    clean_title, clean_snippet = _clean_social_contact_text(
        post.get("title"), post.get("snippet"), source, post_url
    )
    direct = extract_post_email(clean_title, clean_snippet, source, post_url)
    if direct:
        return direct

    candidate_urls: list[str] = []
    for ext in post.get("external_links") or []:
        if isinstance(ext, str) and _is_candidate_company_url(ext) and ext not in candidate_urls:
            candidate_urls.append(ext)

    if "github.com/" not in lower_u:
        for u in _collect_external_urls(clean_title, clean_snippet):
            if u not in candidate_urls:
                candidate_urls.append(u)

    if post_url:
        if _is_candidate_company_url(post_url) and post_url not in candidate_urls:
            candidate_urls.append(post_url)
        elif "github.com/" in lower_u or "dev.to/" in lower_u:
            try:
                with httpx.Client(
                    headers=HTTP_HEADERS, timeout=6.0, follow_redirects=True
                ) as client:
                    if "github.com/" in lower_u:
                        gh_email = _enrich_github_contact(post_url, candidate_urls, client)
                        if gh_email:
                            return gh_email
                    elif "dev.to/" in lower_u:
                        dv_email = _enrich_devto_contact(post_url, candidate_urls, client)
                        if dv_email:
                            return dv_email
            except Exception:
                pass

    for url in candidate_urls[:3]:
        try:
            res = scrape_website_context(url)
            if res.get("ok") and res.get("primary_email"):
                clean_e = sanitize_email_candidate(res["primary_email"])
                if _is_candidate_email_valid(clean_e):
                    return clean_e
        except Exception:
            continue
    return ""


def _split_subject_and_body(draft: str, fallback_title: str) -> tuple[str, str]:
    raw = (draft or "").strip()
    lines = raw.splitlines()
    if lines and lines[0].lower().startswith("subject:"):
        subject = lines[0].split(":", 1)[1].strip()[:180]
        body = "\n".join(lines[1:]).strip()
        return subject or f"Regarding {fallback_title[:80]}", body
    subject = f"Re: {clean_whitespace(fallback_title)[:100]}" if fallback_title else "Project inquiry"
    return subject, raw


def auto_apply_job_radar_lead(
    job_lead: JobRadarLead, force: bool = False
) -> tuple[bool, str]:
    """Verify extracted contact email and send Job Radar pitch via active sender."""
    if job_lead.auto_applied:
        return False, "Already auto-applied."

    contact_email = (job_lead.contact_email or "").strip() or extract_post_email(
        job_lead.title, job_lead.snippet, job_lead.source, job_lead.url
    )
    if not contact_email:
        return False, "No contact email found in post."
    if job_lead.contact_email != contact_email:
        job_lead.contact_email = contact_email

    already_emailed = (
        JobRadarLead.query.filter(
            JobRadarLead.id != job_lead.id,
            JobRadarLead.auto_applied.is_(True),
            db.func.lower(JobRadarLead.contact_email) == contact_email.lower(),
        ).first()
    )
    if already_emailed:
        log_activity(
            "radar",
            f"Skipped duplicate Job Radar auto-apply for {contact_email} (already applied on lead #{already_emailed.id}).",
            "info",
        )
        return False, f"Already auto-applied to {contact_email}."

    if not force:
        if not get_bool_setting("job_radar_auto_apply_enabled", False):
            return False, "Job Radar auto-apply is disabled."
        if get_bool_setting("job_radar_skip_github_auto_apply", False) and _is_github_bounty_post(
            job_lead.source, job_lead.url
        ):
            return False, "GitHub Bounties require repo PR/comment (auto-email skipped)."
        min_apply_score = get_int_setting("job_radar_auto_apply_min_score", 7)
        if (job_lead.relevance_score or 0) < min_apply_score:
            return (
                False,
                f"Score {job_lead.relevance_score} below auto-apply threshold {min_apply_score}.",
            )

    v_status, v_reason = verify_email(contact_email)
    if v_status == "invalid":
        log_activity(
            "radar",
            f"Skipped Job Radar auto-apply for {contact_email}: invalid ({v_reason}).",
            "warning",
        )
        return False, f"Email failed verification ({v_reason})."

    sender = get_available_sender()
    if not sender:
        return False, "No active sender account with remaining daily capacity."

    subject, body = _split_subject_and_body(job_lead.ai_draft or "", job_lead.title or "")
    if not body:
        return False, "Empty AI pitch draft."

    ok, _msg_id, err, _ = send_with_sender(
        sender=sender,
        to_email=contact_email,
        to_name=job_lead.author or "",
        subject=subject,
        body=body,
        plain_text_mode=True,
    )
    if not ok:
        log_activity(
            "radar",
            f"Job Radar auto-apply send failed for {contact_email}: {err}",
            "error",
        )
        return False, err or "Email delivery failed."

    job_lead.auto_applied = True
    job_lead.auto_applied_at = utc_now()
    job_lead.status = "Applied"
    sender.sent_today = (sender.sent_today or 0) + 1
    db.session.commit()

    log_activity(
        "radar",
        f"Auto-applied via {sender.email} to {contact_email} for '{(job_lead.title or '')[:60]}' "
        f"(Score {job_lead.relevance_score}/10).",
        "success",
    )
    return True, f"Sent pitch to {contact_email} via {sender.email}"


def _retry_pending_auto_applies(
    limit: int = 3, exclude_ids: set[int] | None = None
) -> int:
    """Retry recent hot leads whose auto-apply was previously blocked by daily quota."""
    if not get_bool_setting("job_radar_auto_apply_enabled", True):
        return 0
    if not get_available_sender():
        return 0

    min_apply_score = get_int_setting("job_radar_auto_apply_min_score", 7)
    cutoff = utc_now() - timedelta(hours=48)
    q = JobRadarLead.query.filter(
        JobRadarLead.status == "New",
        JobRadarLead.auto_applied.is_(False),
        JobRadarLead.relevance_score >= min_apply_score,
        JobRadarLead.contact_email.isnot(None),
        JobRadarLead.contact_email != "",
        JobRadarLead.discovered_at >= cutoff,
    )
    if exclude_ids:
        q = q.filter(~JobRadarLead.id.in_(exclude_ids))
    pending = (
        q.order_by(JobRadarLead.discovered_at.desc())
        .limit(max(1, limit * 2))
        .all()
    )
    retried = 0
    for lead in pending:
        if retried >= limit:
            break
        if is_placeholder_email(lead.contact_email) or is_non_client_email(lead.contact_email)[0]:
            lead.contact_email = None
            db.session.commit()
            continue
        ok, err = auto_apply_job_radar_lead(lead)
        if ok:
            retried += 1
            if not lead.notified_telegram and notify_job_radar_match(lead):
                lead.notified_telegram = True
                db.session.commit()
        elif err and err.startswith("Email failed verification"):
            lead.contact_email = None
            db.session.commit()
    return retried


def run_job_radar_scan(max_eval: int = 25) -> dict:
    """
    Execute one passive multi-platform Job Radar discovery + AI scoring + auto-apply + notification cycle.
    """
    watchlists = WatchlistKeyword.query.filter_by(is_active=True).all()
    if not watchlists:
        return {"checked": 0, "new_matches": 0, "filtered_out": 0, "errors": []}

    min_score = get_int_setting("job_radar_min_score", 7)
    raw_feeds = get_setting("job_radar_feeds", "")
    feed_urls = [line.strip() for line in raw_feeds.splitlines() if line.strip()]

    need_feeds = any(
        ("reddit" in wl.source_set() or "feeds" in wl.source_set()) for wl in watchlists
    )
    feed_posts = fetch_configured_feeds(feed_urls) if (need_feeds and feed_urls) else []
    has_direct_reddit = any(
        "reddit" in (p.get("source") or "").lower() for p in feed_posts
    )
    if need_feeds and feed_urls and not feed_posts:
        logger.warning(
            "Direct Job Radar feeds returned 0 posts (cloud IP may be blocked); using Serper fallback when configured."
        )

    candidates: list[tuple[WatchlistKeyword, dict]] = []

    def _collect_platform_dorks(
        platform_wls: list[WatchlistKeyword], discover_fn, *, grouped: bool
    ) -> None:
        if not platform_wls:
            return
        if grouped:
            kws = [w.keyword for w in platform_wls[:8]]
            arg: str | list[str] = kws if len(kws) > 1 else kws[0]
            try:
                posts = discover_fn(arg)
            except Exception as exc:
                logger.warning("Grouped platform search skipped: %s", exc)
                return
            for post in posts:
                haystack = f"{post.get('title', '')} {post.get('snippet', '')}"
                hay_lower = haystack.lower()
                matched_wl = next(
                    (w for w in platform_wls if w.keyword.strip().lower() in hay_lower),
                    platform_wls[0],
                )
                if not _contains_negative(haystack, matched_wl.negative_list()):
                    post_copy = dict(post)
                    post_copy["matched_keyword"] = matched_wl.keyword
                    candidates.append((matched_wl, post_copy))
            return

        for wl in platform_wls:
            neg_words = wl.negative_list()
            try:
                for post in discover_fn(wl.keyword):
                    haystack = f"{post.get('title', '')} {post.get('snippet', '')}"
                    if not _contains_negative(haystack, neg_words):
                        candidates.append((wl, post))
            except Exception as exc:
                logger.warning("Platform search skipped for '%s': %s", wl.keyword, exc)

    serper_ready = bool(
        get_setting("serper_api_key").strip() and is_serper_quota_available()
    )
    cse_ready = bool(
        get_setting("google_cse_api_key").strip()
        and get_setting("google_cse_cx").strip()
    )
    metered_recurring_mode = (
        not serper_ready
        and not cse_ready
        and (is_tavily_quota_available() or is_brave_quota_available())
    )
    run_dork_platforms = True
    if metered_recurring_mode:
        run_dork_platforms = is_search_batch_due("tavily_next_allowed_at")

    if run_dork_platforms:
        can_dork_reddit = (
            serper_ready or cse_ready or is_brave_quota_available()
        )
        linkedin_wls = [wl for wl in watchlists if "linkedin" in wl.source_set()]
        reddit_wls = (
            [wl for wl in watchlists if "reddit" in wl.source_set()]
            if (not has_direct_reddit and can_dork_reddit)
            else []
        )
        social_wls = [wl for wl in watchlists if "social" in wl.source_set()]

        _collect_platform_dorks(
            linkedin_wls, discover_linkedin_dork, grouped=metered_recurring_mode
        )
        _collect_platform_dorks(
            reddit_wls, discover_reddit_dork, grouped=metered_recurring_mode
        )
        _collect_platform_dorks(
            social_wls, discover_social_dork, grouped=metered_recurring_mode
        )
        ran_channels = sum(1 for grp in (linkedin_wls, reddit_wls, social_wls) if grp)
        if metered_recurring_mode and ran_channels:
            cooldown_mins = 100 if ran_channels <= 2 else 150
            mark_search_batch_ran("tavily_next_allowed_at", minutes=cooldown_mins)

    for wl in watchlists:
        sources = wl.source_set()
        if "reddit" in sources or "feeds" in sources:
            for post in _match_feed_posts_to_watchlist(feed_posts, wl):
                candidates.append((wl, post))

    skip_github = get_bool_setting("job_radar_skip_github_auto_apply", False)

    def _candidate_priority(pair: tuple[WatchlistKeyword, dict]) -> int:
        p = pair[1]
        if skip_github and _is_github_bounty_post(p.get("source"), p.get("url")):
            return 5
        if extract_post_email(p.get("title"), p.get("snippet"), p.get("source"), p.get("url")):
            return 0
        _, clean_snip = _clean_social_contact_text(
            p.get("title"), p.get("snippet"), p.get("source"), p.get("url")
        )
        if p.get("external_links") or _collect_external_urls(
            p.get("title") or "", clean_snip
        ):
            return 1
        src_l = (p.get("source") or "").lower()
        if any(
            tok in src_l
            for tok in (
                "hackernews",
                "reddit",
                "linkedin",
                "facebook",
                "threads",
                "instagram",
                "twitter",
                "telegram",
                "dev.to",
                "weworkremotely",
                "remoteok",
                "mastodon",
                "github",
            )
        ):
            return 2
        if "freelancer" in src_l:
            return 4
        return 3

    candidates.sort(key=_candidate_priority)

    existing_hashes = {
        row[0] for row in db.session.query(JobRadarLead.url_hash).all()
    }
    seen_titles: set[str] = set()

    checked = 0
    new_matches = 0
    auto_applied = 0
    filtered_out = 0
    errors: list[str] = []
    current_scan_ids: set[int] = set()
    llm_ready = is_llm_configured()

    for wl, post in candidates:
        if checked >= max_eval:
            break
        url = (post.get("url") or "").strip()
        if not url:
            continue
        title_norm = clean_whitespace((post.get("title") or "").lower())
        if title_norm and title_norm in seen_titles:
            continue
        url_h = hash_url(url)
        if url_h in existing_hashes:
            continue
        existing_hashes.add(url_h)
        if title_norm:
            seen_titles.add(title_norm)
        checked += 1

        if llm_ready:
            try:
                is_testing = False
                try:
                    is_testing = bool(current_app.config.get("TESTING", False))
                except RuntimeError:
                    pass
                if checked > 1 and not is_testing:
                    time.sleep(0.5)
                ai_res = score_and_draft_job_radar(post)
                score = ai_res["relevance_score"]
                reasoning = ai_res["reasoning"]
                draft = ai_res["ai_draft"]
            except LLMNotConfiguredError:
                llm_ready = False
                score = min_score
                reasoning = "Keyword matched (add Gemini/OpenAI key in Settings for AI scoring)."
                draft = ""
            except (LLMError, Exception) as exc:
                errors.append(str(exc))
                continue
        else:
            skills = get_setting("user_skills", "Python automation and AI workflows")
            sender_name = get_setting("sender_name", "Alex")
            score = min_score
            reasoning = "Keyword matched (configure Gemini/OpenAI API key in Settings for AI filtering & personalized pitches)."
            draft = (
                f"Hi — saw your post regarding {post['title'][:75]}. "
                f"I specialize in {skills[:80]} and have delivered similar builds quickly. "
                f"Happy to share relevant examples—open to a quick chat?\n- {sender_name}"
            )

        is_hot = score >= min_score
        contact_email = (
            _resolve_post_contact_email(post)
            if is_hot
            else extract_post_email(
                post.get("title", ""),
                post.get("snippet", ""),
                post.get("source", ""),
                url,
            )
        )
        lead = JobRadarLead(
            watchlist_id=wl.id,
            url_hash=url_h,
            source=post.get("source", "Feed")[:60],
            title=post.get("title", "Untitled")[:500],
            url=url[:1000],
            snippet=(post.get("snippet") or "")[:3000],
            author=(post.get("author") or "")[:200],
            matched_keyword=wl.keyword[:200],
            relevance_score=score,
            ai_reasoning=reasoning[:500],
            ai_draft=draft,
            contact_email=contact_email[:255] or None,
            status="New" if is_hot else "Filtered",
            notified_telegram=False,
            posted_at=post.get("posted_at") or utc_now(),
        )
        db.session.add(lead)
        db.session.commit()
        current_scan_ids.add(lead.id)

        if is_hot:
            new_matches += 1
            applied_ok = False
            if contact_email:
                applied_ok, _ = auto_apply_job_radar_lead(lead)
                if applied_ok:
                    auto_applied += 1
            notify_manual = get_bool_setting("job_radar_notify_manual_matches", False)
            if applied_ok or notify_manual or _is_vip_manual_dm_candidate(lead):
                if notify_job_radar_match(lead):
                    lead.notified_telegram = True
                    db.session.commit()
        else:
            filtered_out += 1

    retried_applies = _retry_pending_auto_applies(limit=3, exclude_ids=current_scan_ids)
    auto_applied += retried_applies

    if new_matches > 0 or checked > 0 or retried_applies > 0:
        log_activity(
            "radar",
            f"Job Radar scan: {checked} new post(s) evaluated, {new_matches} hot match(es), "
            f"{auto_applied} auto-applied, {filtered_out} filtered.",
            "success" if (new_matches > 0 or auto_applied > 0) else "info",
        )

    return {
        "checked": checked,
        "new_matches": new_matches,
        "auto_applied": auto_applied,
        "filtered_out": filtered_out,
        "errors": errors,
    }
