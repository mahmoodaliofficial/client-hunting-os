import hashlib
import re
from datetime import datetime, timezone
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def clean_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def normalize_url(url: str | None) -> str:
    if not url:
        return ""
    raw = url.strip()
    if not raw:
        return ""
    if not re.match(r"^https?://", raw, flags=re.IGNORECASE):
        raw = "https://" + raw
    return raw


def normalize_domain(value: str | None) -> str:
    """Extract lowercase root hostname without www., port, or path."""
    if not value:
        return ""
    raw = value.strip().lower()
    if "@" in raw and "://" not in raw:
        raw = raw.split("@", 1)[1]
    if "://" not in raw:
        raw = "http://" + raw
    try:
        parsed = urlparse(raw)
        host = parsed.netloc or parsed.path.split("/")[0]
        host = host.split(":")[0].strip(".")
        if host.startswith("www."):
            host = host[4:]
        return host
    except Exception:
        return ""


def extract_email_domain(email: str | None) -> str:
    if not email or "@" not in email:
        return ""
    return email.strip().lower().split("@", 1)[1]


def canonicalize_url(url: str) -> str:
    """Strip tracking query params and normalize URL for deduplication hashing."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlparse(raw)
        drop_prefixes = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "trk")
        filtered_qs = [
            (k, v)
            for k, v in parse_qsl(parsed.query, keep_blank_values=False)
            if not any(k.lower().startswith(p) for p in drop_prefixes)
        ]
        clean_path = parsed.path.rstrip("/") or "/"
        return urlunparse(
            (
                parsed.scheme.lower() or "https",
                parsed.netloc.lower(),
                clean_path,
                "",
                urlencode(filtered_qs),
                "",
            )
        )
    except Exception:
        return raw.lower().rstrip("/")


def hash_url(url: str) -> str:
    canon = canonicalize_url(url)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def truncate_words(text: str | None, max_words: int = 450) -> str:
    if not text:
        return ""
    words = text.split()
    if len(words) <= max_words:
        return " ".join(words)
    return " ".join(words[:max_words])


def safe_zoneinfo(tz_name: str | None) -> ZoneInfo:
    name = (tz_name or "UTC").strip()
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, Exception):
        return ZoneInfo("UTC")


def is_within_send_window(
    tz_name: str,
    start_hhmm: str,
    end_hhmm: str,
    send_days_csv: str,
    now_utc: datetime | None = None,
) -> bool:
    """Return True if current time in campaign timezone falls inside allowed days and hours."""
    if now_utc is None:
        now_aware = datetime.now(timezone.utc)
    elif now_utc.tzinfo is None:
        now_aware = now_utc.replace(tzinfo=timezone.utc)
    else:
        now_aware = now_utc

    local_dt = now_aware.astimezone(safe_zoneinfo(tz_name))
    allowed_days = set()
    for part in (send_days_csv or "0,1,2,3,4").split(","):
        part = part.strip()
        if part.isdigit():
            allowed_days.add(int(part))

    if allowed_days and local_dt.weekday() not in allowed_days:
        return False

    try:
        sh, sm = [int(x) for x in (start_hhmm or "09:00").split(":")]
        eh, em = [int(x) for x in (end_hhmm or "17:00").split(":")]
    except ValueError:
        return True

    current_minutes = local_dt.hour * 60 + local_dt.minute
    start_minutes = sh * 60 + sm
    end_minutes = eh * 60 + em

    if start_minutes <= end_minutes:
        return start_minutes <= current_minutes <= end_minutes
    # Overnight window fallback
    return current_minutes >= start_minutes or current_minutes <= end_minutes


_LOCATION_TZ_RULES: list[tuple[str, str]] = [
    # UK & Ireland
    (r"\b(london|manchester|bristol|birmingham|leeds|edinburgh|glasgow|liverpool|united kingdom|uk|england|scotland|wales)\b", "Europe/London"),
    (r"\b(dublin|ireland)\b", "Europe/Dublin"),
    # Middle East
    (r"\b(dubai|abu dhabi|sharjah|uae|united arab emirates)\b", "Asia/Dubai"),
    (r"\b(riyadh|jeddah|saudi arabia)\b", "Asia/Riyadh"),
    (r"\b(doha|qatar)\b", "Asia/Qatar"),
    # Asia & Oceania
    (r"\b(singapore)\b", "Asia/Singapore"),
    (r"\b(sydney|new south wales|canberra)\b", "Australia/Sydney"),
    (r"\b(melbourne|victoria)\b", "Australia/Melbourne"),
    (r"\b(brisbane|queensland)\b", "Australia/Brisbane"),
    (r"\b(perth|western australia)\b", "Australia/Perth"),
    (r"\b(australia)\b", "Australia/Sydney"),
    (r"\b(auckland|wellington|new zealand)\b", "Pacific/Auckland"),
    (r"\b(karachi|lahore|islamabad|pakistan)\b", "Asia/Karachi"),
    (r"\b(mumbai|delhi|bangalore|bengaluru|hyderabad|chennai|pune|india)\b", "Asia/Kolkata"),
    (r"\b(tokyo|osaka|japan)\b", "Asia/Tokyo"),
    # Continental Europe
    (r"\b(berlin|munich|frankfurt|hamburg|cologne|germany)\b", "Europe/Berlin"),
    (r"\b(paris|lyon|marseille|france)\b", "Europe/Paris"),
    (r"\b(amsterdam|rotterdam|netherlands|holland)\b", "Europe/Amsterdam"),
    (r"\b(madrid|barcelona|spain)\b", "Europe/Madrid"),
    (r"\b(rome|milan|italy)\b", "Europe/Rome"),
    (r"\b(zurich|geneva|switzerland)\b", "Europe/Zurich"),
    (r"\b(stockholm|sweden)\b", "Europe/Stockholm"),
    # Canada
    (r"\b(toronto|ottawa|montreal|quebec|ontario)\b|,\s*(?:ON|QC)\b", "America/Toronto"),
    (r"\b(vancouver|british columbia)\b|,\s*BC\b", "America/Vancouver"),
    (r"\b(calgary|edmonton|alberta)\b|,\s*AB\b", "America/Edmonton"),
    (r"\bcanada\b", "America/Toronto"),
    # US Pacific
    (r"\b(los angeles|san francisco|seattle|san diego|san jose|portland|las vegas|palo alto|oakland|sacramento|california|oregon|washington state|nevada)\b|,\s*(?:CA|WA|OR|NV)\b", "America/Los_Angeles"),
    # US Mountain
    (r"\b(denver|boulder|phoenix|scottsdale|salt lake|colorado|arizona|utah)\b|,\s*(?:CO|AZ|UT|NM)\b", "America/Denver"),
    # US Central
    (r"\b(austin|dallas|houston|san antonio|chicago|nashville|minneapolis|kansas city|new orleans|texas|illinois|minnesota|tennessee|wisconsin)\b|,\s*(?:TX|IL|MN|TN|WI|MO|LA)\b", "America/Chicago"),
    # US Eastern
    (r"\b(new york|nyc|brooklyn|manhattan|boston|miami|orlando|tampa|atlanta|charlotte|philadelphia|washington d\.?c\.?|new jersey|florida|massachusetts|georgia|north carolina|pennsylvania|virginia)\b|,\s*(?:NY|FL|MA|GA|NC|PA|NJ|VA|MD|DC|OH|MI)\b", "America/New_York"),
    # Country fallback
    (r"\b(usa|united states|u\.s\.a\.|america)\b", "America/New_York"),
]


def detect_timezone_from_location(
    location: str | None, address: str | None = None
) -> str | None:
    """Infer an IANA timezone string from a lead's location and/or street address."""
    combined = clean_whitespace(f"{location or ''} {address or ''}")
    if not combined:
        return None
    for pattern, tz_name in _LOCATION_TZ_RULES:
        if re.search(pattern, combined, flags=re.I):
            return tz_name
    return None
