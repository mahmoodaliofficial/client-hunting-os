import logging
import random
import re
import threading
import time
from urllib.parse import quote_plus

import httpx

from app.models import Lead, ScrapeJob, db, utc_now
from app.services.activity_service import log_activity
from app.services.settings_service import get_setting
from app.services.telegram_service import notify_scrape_completed
from app.services.utils import (
    clean_whitespace,
    detect_timezone_from_location,
    normalize_domain,
    normalize_url,
)

logger = logging.getLogger(__name__)

LOW_RAM_CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--no-first-run",
    "--mute-audio",
    "--disable-features=TranslateUI",
]


def _parse_rating_reviews(raw_text: str) -> tuple[float | None, int | None]:
    if not raw_text:
        return None, None
    rating_match = re.search(r"(\d\.\d|\d)\s*(?:stars?|\()", raw_text, re.I)
    if not rating_match:
        rating_match = re.search(r"\b([1-5](?:\.\d)?)\b", raw_text)
    rev_match = re.search(r"\(([\d,]+)\)|([\d,]+)\s*reviews?", raw_text, re.I)
    rating = float(rating_match.group(1)) if rating_match else None
    reviews = None
    if rev_match:
        digits = (rev_match.group(1) or rev_match.group(2) or "").replace(",", "")
        if digits.isdigit():
            reviews = int(digits)
    return rating, reviews


def _scrape_with_playwright(niche: str, location: str, max_results: int) -> list[dict]:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
    from playwright.sync_api import sync_playwright

    query = quote_plus(f"{niche} in {location}")
    search_url = f"https://www.google.com/maps/search/{query}?hl=en"
    records: list[dict] = []

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=LOW_RAM_CHROMIUM_ARGS)
        try:
            context = browser.new_context(
                viewport={"width": 1280, "height": 840},
                locale="en-US",
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
                ),
            )

            def _block_heavy(route):
                if route.request.resource_type in ("image", "media", "font"):
                    route.abort()
                else:
                    route.continue_()

            context.route("**/*", _block_heavy)
            page = context.new_page()
            page.set_default_timeout(16000)

            page.goto(search_url, wait_until="domcontentloaded", timeout=22000)
            time.sleep(random.uniform(1.0, 1.6))

            # Handle EU/GDPR consent redirect or overlay cleanly
            for selector in (
                'button[aria-label*="Accept all"]',
                'form[action*="consent"] button',
                'button:has-text("Accept all")',
                'button:has-text("Reject all")',
            ):
                btn = page.locator(selector).first
                if btn.count() > 0:
                    try:
                        btn.click(timeout=2000)
                        try:
                            page.wait_for_url("**/maps/**", timeout=5000)
                        except Exception:
                            pass
                        time.sleep(1.0)
                        break
                    except Exception:
                        pass

            feed = page.locator('div[role="feed"]').first
            try:
                feed.wait_for(state="visible", timeout=15000)
            except PlaywrightTimeoutError:
                # Single place fallback if Maps redirected directly to one business
                h1 = page.locator("h1").first
                if h1.count() > 0:
                    name = clean_whitespace(h1.inner_text())
                    if name:
                        website_loc = page.locator('a[data-item-id="authority"]').first
                        phone_loc = page.locator('button[data-item-id^="phone:tel:"]').first
                        addr_loc = page.locator('button[data-item-id="address"]').first
                        cat_loc = page.locator('button[jsaction*="category"]').first
                        records.append(
                            {
                                "business_name": name,
                                "category": clean_whitespace(cat_loc.inner_text()) if cat_loc.count() else niche,
                                "rating": None,
                                "review_count": None,
                                "phone": clean_whitespace(phone_loc.inner_text()) if phone_loc.count() else "",
                                "website": website_loc.get_attribute("href") if website_loc.count() else "",
                                "address": clean_whitespace(addr_loc.inner_text()) if addr_loc.count() else "",
                                "google_maps_url": page.url,
                            }
                        )
                return records

            # Scroll feed quickly to collect listing URLs
            seen_hrefs: list[str] = []
            stagnant_scrolls = 0
            scroll_deadline = time.monotonic() + 16.0
            while len(seen_hrefs) < max_results and stagnant_scrolls < 3 and time.monotonic() < scroll_deadline:
                prev_count = len(seen_hrefs)
                anchors = page.locator('div[role="feed"] a[href*="/maps/place/"]').all()
                for anchor in anchors:
                    href = anchor.get_attribute("href")
                    if href and href not in seen_hrefs:
                        seen_hrefs.append(href)
                        if len(seen_hrefs) >= max_results:
                            break

                if len(seen_hrefs) >= max_results:
                    break

                end_banner = page.locator('text="You\'ve reached the end of the list"').count()
                if end_banner > 0:
                    break

                feed.evaluate("el => el.scrollBy(0, el.scrollHeight)")
                time.sleep(0.8)
                if len(seen_hrefs) == prev_count:
                    stagnant_scrolls += 1
                else:
                    stagnant_scrolls = 0

            # Visit collected place URLs with a strict 65s budget so low-RAM servers collect full batches safely
            detail_deadline = time.monotonic() + 65.0
            for place_url in seen_hrefs[:max_results]:
                if time.monotonic() >= detail_deadline:
                    logger.info("Playwright detail deadline reached cleanly with %d leads.", len(records))
                    break
                try:
                    page.goto(place_url, wait_until="domcontentloaded", timeout=9000)
                    time.sleep(0.4)
                    h1 = page.locator("h1").first
                    h1.wait_for(state="visible", timeout=4000)
                    name = clean_whitespace(h1.inner_text())
                    if not name:
                        continue

                    website_loc = page.locator('a[data-item-id="authority"]').first
                    phone_loc = page.locator('button[data-item-id^="phone:tel:"]').first
                    addr_loc = page.locator('button[data-item-id="address"]').first
                    cat_loc = page.locator('button[jsaction*="category"]').first
                    rating_loc = page.locator('div.F7nice, span[aria-label*="stars"]').first

                    website = website_loc.get_attribute("href") if website_loc.count() else ""
                    phone = ""
                    if phone_loc.count():
                        raw_phone = phone_loc.get_attribute("data-item-id") or phone_loc.inner_text()
                        phone = clean_whitespace(raw_phone.replace("phone:tel:", ""))
                    address = ""
                    if addr_loc.count():
                        raw_addr = addr_loc.get_attribute("aria-label") or addr_loc.inner_text()
                        address = clean_whitespace(re.sub(r"^Address:\s*", "", raw_addr, flags=re.I))
                    category = clean_whitespace(cat_loc.inner_text()) if cat_loc.count() else niche
                    rating_txt = rating_loc.inner_text() if rating_loc.count() else ""
                    rating, review_count = _parse_rating_reviews(rating_txt)

                    records.append(
                        {
                            "business_name": name,
                            "category": category,
                            "rating": rating,
                            "review_count": review_count,
                            "phone": phone,
                            "website": website or "",
                            "address": address,
                            "google_maps_url": place_url,
                        }
                    )
                except Exception as exc:
                    logger.debug("Skipping place card error: %s", exc)
                    continue
        finally:
            try:
                context.unroute_all(behavior="ignoreErrors")
            except Exception:
                pass
            browser.close()

    return records


def _scrape_with_serper(
    niche: str, location: str, max_results: int, api_key: str
) -> list[dict]:
    if not api_key:
        raise RuntimeError("Serper API key is not configured.")

    records: list[dict] = []
    page_num = 1
    ll: str | None = None
    query = f"{niche} in {location}"

    with httpx.Client(timeout=20.0) as client:
        while len(records) < max_results and page_num <= 10:
            payload: dict = {"q": query, "page": page_num}
            if page_num > 1:
                if not ll:
                    break
                payload["ll"] = ll

            resp = client.post(
                "https://google.serper.dev/maps",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json=payload,
            )
            if resp.status_code >= 400:
                if page_num > 1 and records:
                    break
                raise RuntimeError(f"Serper Maps API HTTP {resp.status_code}: {resp.text[:250]}")
            data = resp.json()
            places = data.get("places") or []
            if not places:
                break
            if not ll:
                ll = data.get("ll")
                if not ll:
                    for p in places:
                        if p.get("latitude") is not None and p.get("longitude") is not None:
                            ll = f"@{p['latitude']},{p['longitude']},12z"
                            break
            for item in places:
                if len(records) >= max_results:
                    break
                title = clean_whitespace(item.get("title", ""))
                if not title:
                    continue
                cid = item.get("cid")
                maps_url = (
                    f"https://www.google.com/maps?cid={cid}"
                    if cid
                    else item.get("website", "")
                )
                records.append(
                    {
                        "business_name": title,
                        "category": item.get("type") or niche,
                        "rating": item.get("rating"),
                        "review_count": item.get("ratingCount"),
                        "phone": item.get("phoneNumber") or "",
                        "website": item.get("website") or "",
                        "address": item.get("address") or "",
                        "google_maps_url": maps_url,
                    }
                )
            page_num += 1
    return records


def _scrape_with_outscraper(
    niche: str, location: str, max_results: int, api_key: str
) -> list[dict]:
    if not api_key:
        raise RuntimeError("Outscraper API key is not configured.")

    query = f"{niche}, {location}"
    with httpx.Client(timeout=60.0) as client:
        resp = client.get(
            "https://api.app.outscraper.com/maps/search-v3",
            headers={"X-API-KEY": api_key},
            params={"query": query, "limit": max_results, "async": "false"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(
                f"Outscraper API HTTP {resp.status_code}: {resp.text[:250]}"
            )
        payload = resp.json()
    raw_groups = payload.get("data") or []
    items = raw_groups[0] if raw_groups and isinstance(raw_groups[0], list) else []
    records: list[dict] = []
    for item in items[:max_results]:
        name = clean_whitespace(item.get("name", ""))
        if not name:
            continue
        records.append(
            {
                "business_name": name,
                "category": item.get("type") or item.get("category") or niche,
                "rating": item.get("rating"),
                "review_count": item.get("reviews"),
                "phone": item.get("phone") or "",
                "website": item.get("site") or "",
                "address": item.get("full_address") or item.get("address") or "",
                "google_maps_url": item.get("location_link") or "",
            }
        )
    return records


def save_scraped_leads(
    records: list[dict],
    scrape_job_id: int | None,
    niche: str,
    location: str,
    source: str = "google_maps",
) -> tuple[int, int]:
    """Persist scraped leads while deduplicating by website domain or business name."""
    existing_domains = {
        d[0].lower()
        for d in db.session.query(Lead.domain).filter(Lead.domain.isnot(None), Lead.domain != "").all()
    }
    existing_names = {
        (n[0].strip().lower(), (n[1] or "").strip().lower())
        for n in db.session.query(Lead.business_name, Lead.location).all()
    }

    new_count = 0
    dup_count = 0

    for rec in records:
        biz = clean_whitespace(rec.get("business_name", ""))
        if not biz:
            continue
        website_raw = rec.get("website") or ""
        website = normalize_url(website_raw) if website_raw else ""
        domain = normalize_domain(website) if website else ""
        name_key = (biz.lower(), (location or "").strip().lower())

        is_dup = False
        if domain and domain in existing_domains:
            is_dup = True
        elif name_key in existing_names:
            is_dup = True

        if is_dup:
            dup_count += 1
            continue

        lead = Lead(
            scrape_job_id=scrape_job_id,
            source=source,
            business_name=biz[:255],
            phone=clean_whitespace(rec.get("phone"))[:80] or None,
            website=website[:500] or None,
            domain=domain[:255] or None,
            category=clean_whitespace(rec.get("category") or niche)[:200] or None,
            niche=niche[:200],
            location=location[:200],
            address=clean_whitespace(rec.get("address"))[:500] or None,
            rating=float(rec["rating"]) if rec.get("rating") is not None else None,
            review_count=(
                int(rec["review_count"])
                if rec.get("review_count") is not None
                else None
            ),
            google_maps_url=(rec.get("google_maps_url") or "")[:1000] or None,
            lead_timezone=detect_timezone_from_location(
                location, clean_whitespace(rec.get("address"))
            ),
            enrichment_status="pending" if website else "no_website",
            verification_status="unverified",
            status="new",
        )
        db.session.add(lead)
        if domain:
            existing_domains.add(domain)
        existing_names.add(name_key)
        new_count += 1

    db.session.commit()
    return new_count, dup_count


def run_scrape_job(app, job_id: int) -> None:
    with app.app_context():
        job = db.session.get(ScrapeJob, job_id)
        if not job:
            return
        job.status = "running"
        job.started_at = utc_now()
        job.error_message = None
        db.session.commit()

        mode = (job.scraper_mode or get_setting("scraper_mode", "playwright")).lower()
        serper_key = get_setting("serper_api_key")
        outscraper_key = get_setting("outscraper_api_key")
        niche = job.niche
        location = job.location
        max_results = max(1, min(int(job.max_results or 30), 200))

        try:
            if mode == "serper":
                try:
                    records = _scrape_with_serper(niche, location, max_results, serper_key)
                except Exception as serper_exc:
                    logger.warning("Serper scrape failed (%s), falling back to Playwright.", serper_exc)
                    records = _scrape_with_playwright(niche, location, min(max_results, 18))
            elif mode == "outscraper":
                records = _scrape_with_outscraper(
                    niche, location, max_results, outscraper_key
                )
            elif mode == "auto":
                if serper_key:
                    try:
                        records = _scrape_with_serper(niche, location, max_results, serper_key)
                    except Exception as serper_exc:
                        logger.warning("Serper scrape failed (%s), falling back to Playwright.", serper_exc)
                        records = _scrape_with_playwright(niche, location, min(max_results, 18))
                else:
                    records = _scrape_with_playwright(niche, location, min(max_results, 18))
            else:
                records = _scrape_with_playwright(niche, location, max_results)

            new_count, dup_count = save_scraped_leads(
                records, job.id, niche, location, source="google_maps"
            )
            job.total_found = len(records)
            job.new_leads = new_count
            job.duplicates_skipped = dup_count
            job.status = "completed"
            job.completed_at = utc_now()
            db.session.commit()

            log_activity(
                "scraper",
                f"Scrape '{niche} in {location}' completed: {new_count} new leads ({dup_count} duplicates skipped).",
                "success",
            )
            notify_scrape_completed(job)
        except Exception as exc:
            db.session.rollback()
            job = db.session.get(ScrapeJob, job_id)
            if job:
                job.status = "failed"
                job.error_message = str(exc)[:1000]
                job.completed_at = utc_now()
                db.session.commit()
            log_activity(
                "scraper",
                f"Scrape '{niche} in {location}' failed: {str(exc)[:180]}",
                "error",
            )


def launch_scrape_job_async(app, job_id: int) -> None:
    t = threading.Thread(
        target=run_scrape_job,
        args=(app, job_id),
        name=f"maps-scrape-{job_id}",
        daemon=True,
    )
    t.start()
