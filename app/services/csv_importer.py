import csv
import os
from pathlib import Path

from openpyxl import load_workbook

from app.models import Lead, db
from app.services.activity_service import log_activity
from app.services.email_verifier import verify_and_update_lead
from app.services.utils import (
    clean_whitespace,
    detect_timezone_from_location,
    normalize_domain,
    normalize_url,
)

STANDARD_FIELDS = [
    ("business_name", "Business / Company Name"),
    ("first_name", "First Name"),
    ("last_name", "Last Name"),
    ("email", "Email Address"),
    ("phone", "Phone"),
    ("website", "Website URL"),
    ("category", "Category"),
    ("niche", "Niche"),
    ("location", "Location / City"),
    ("address", "Street Address"),
]

HEADER_HINTS = {
    "business_name": {"company", "company name", "business", "business name", "organization", "account"},
    "first_name": {"first", "first name", "firstname", "contact first name", "given name"},
    "last_name": {"last", "last name", "lastname", "surname", "family name"},
    "email": {"email", "e-mail", "email address", "work email", "contact email"},
    "phone": {"phone", "telephone", "phone number", "mobile", "tel"},
    "website": {"website", "url", "web", "site", "domain", "company website", "homepage"},
    "category": {"category", "industry", "type", "sector"},
    "niche": {"niche", "keyword", "segment"},
    "location": {"location", "city", "state", "country", "region"},
    "address": {"address", "street", "full address"},
}


def _read_rows(filepath: str) -> tuple[list[str], list[list[str]]]:
    ext = Path(filepath).suffix.lower()
    if ext in (".xlsx", ".xlsm"):
        wb = load_workbook(filename=filepath, read_only=True, data_only=True)
        try:
            ws = wb.active
            rows_iter = ws.iter_rows(values_only=True)
            raw_headers = next(rows_iter, None)
            if not raw_headers:
                return [], []
            headers = [clean_whitespace(str(h or f"col_{idx}")) for idx, h in enumerate(raw_headers)]
            data_rows: list[list[str]] = []
            for row in rows_iter:
                vals = [clean_whitespace("" if v is None else str(v)) for v in row]
                if any(vals):
                    data_rows.append(vals)
            return headers, data_rows
        finally:
            wb.close()

    # CSV fallback handling UTF-8 BOM & Latin-1
    content = None
    for enc in ("utf-8-sig", "utf-8", "latin-1"):
        try:
            with open(filepath, "r", encoding=enc, newline="") as fh:
                content = fh.read()
                break
        except UnicodeDecodeError:
            continue
    if content is None:
        raise ValueError("Unable to decode CSV file.")

    lines = content.splitlines()
    if not lines:
        return [], []
    try:
        dialect = csv.Sniffer().sniff("\n".join(lines[:10]), delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel

    reader = csv.reader(lines, dialect=dialect)
    headers = next(reader, [])
    headers = [clean_whitespace(h) for h in headers]
    data_rows = []
    for row in reader:
        vals = [clean_whitespace(v) for v in row]
        if any(vals):
            data_rows.append(vals)
    return headers, data_rows


def _guess_mapping(headers: list[str]) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for field_key, _ in STANDARD_FIELDS:
        mapping[field_key] = ""
        hints = HEADER_HINTS.get(field_key, set())
        for h in headers:
            hl = h.lower().strip()
            if hl == field_key or hl in hints:
                mapping[field_key] = h
                break
    return mapping


def inspect_upload(filepath: str) -> dict:
    headers, rows = _read_rows(filepath)
    return {
        "headers": headers,
        "sample_rows": rows[:5],
        "total_rows": len(rows),
        "suggested_mapping": _guess_mapping(headers),
    }


def import_leads_from_file(
    filepath: str,
    column_map: dict[str, str],
    default_niche: str = "",
    default_location: str = "",
    remove_file: bool = True,
) -> dict:
    headers, rows = _read_rows(filepath)
    header_index = {h: idx for idx, h in enumerate(headers)}

    existing_emails = {
        e[0].strip().lower()
        for e in db.session.query(Lead.email).filter(Lead.email.isnot(None), Lead.email != "").all()
    }
    existing_domains = {
        d[0].strip().lower()
        for d in db.session.query(Lead.domain).filter(Lead.domain.isnot(None), Lead.domain != "").all()
    }
    existing_names = {
        (n[0].strip().lower(), (n[1] or "").strip().lower())
        for n in db.session.query(Lead.business_name, Lead.location).all()
    }

    imported = 0
    duplicates = 0
    skipped = 0

    def _cell(row: list[str], field: str) -> str:
        col_name = column_map.get(field, "")
        if not col_name or col_name not in header_index:
            return ""
        idx = header_index[col_name]
        return row[idx] if idx < len(row) else ""

    try:
        for row in rows:
            email = _cell(row, "email").strip().lower()
            website_raw = _cell(row, "website").strip()
            website = normalize_url(website_raw) if website_raw else ""
            domain = normalize_domain(website or email)
            biz_name = _cell(row, "business_name").strip()
            if not biz_name:
                if domain:
                    biz_name = domain
                elif email:
                    biz_name = email.split("@", 1)[0]
                else:
                    skipped += 1
                    continue

            loc = _cell(row, "location").strip() or default_location.strip()
            niche = _cell(row, "niche").strip() or default_niche.strip()

            # Deduplication check: email -> domain -> (business_name, location)
            is_dup = False
            if email and email in existing_emails:
                is_dup = True
            elif domain and domain in existing_domains:
                is_dup = True
            elif (biz_name.lower(), loc.lower()) in existing_names:
                is_dup = True

            if is_dup:
                duplicates += 1
                continue

            lead = Lead(
                source="csv_import",
                business_name=biz_name[:255],
                first_name=_cell(row, "first_name")[:120] or None,
                last_name=_cell(row, "last_name")[:120] or None,
                email=email[:255] or None,
                phone=_cell(row, "phone")[:80] or None,
                website=website[:500] or None,
                domain=domain[:255] or None,
                category=_cell(row, "category")[:200] or (niche[:200] if niche else None),
                niche=niche[:200] or None,
                location=loc[:200] or None,
                address=_cell(row, "address")[:500] or None,
                lead_timezone=detect_timezone_from_location(loc, _cell(row, "address")),
                enrichment_status="pending" if website else "no_website",
                verification_status="unverified",
                status="new",
            )
            if lead.email:
                verify_and_update_lead(lead)

            db.session.add(lead)
            if email:
                existing_emails.add(email)
            if domain:
                existing_domains.add(domain)
            existing_names.add((biz_name.lower(), loc.lower()))
            imported += 1

        db.session.commit()
        log_activity(
            "scraper",
            f"Bulk import complete: {imported} imported, {duplicates} duplicates, {skipped} skipped.",
            "success" if imported > 0 else "info",
        )
    finally:
        if remove_file and os.path.exists(filepath):
            try:
                os.remove(filepath)
            except OSError:
                pass

    return {"imported": imported, "duplicates": duplicates, "skipped": skipped}
