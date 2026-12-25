import re
import dns.exception
import dns.resolver

from app.models import Lead, SuppressionList, utc_now
from app.services.settings_service import get_bool_setting
from app.services.utils import extract_email_domain

EMAIL_SYNTAX_RE = re.compile(
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)

HARD_INVALID_PREFIXES = {
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "bounce",
    "bounces",
    "abuse",
    "devnull",
    "null",
    "dpo",
    "privacy",
    "gdpr",
    "legal",
    "compliance",
    "dmca",
    "security",
    "aginfo",
    "ukgdpr",
    "casework",
    "notifications",
    "notification",
    "newsletter",
    "unsubscribe",
    "hostmaster",
    "daemon",
    "nfo",
    "infor",
}

NON_CLIENT_LOCAL_SUBSTRINGS = (
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "gdpr",
    "privacy",
    "compliance",
    "consentwithdrawal",
    "data.protection",
    "dataprotection",
    "dpo",
    "unsubscribe",
)

DIGIT_CONCAT_ROLE_RE = re.compile(
    r"^(?:20|\d{3,})(?:info|contact|support|sales|hello|admin|office|enquiries|enquiry|customer\.?support|customerservice|service|help|team|hr|billing)$"
)

FREE_WEBMAIL_DOMAINS = {
    "gmail.com",
    "yahoo.com",
    "outlook.com",
    "hotmail.com",
    "icloud.com",
    "me.com",
    "aol.com",
    "live.com",
    "msn.com",
    "protonmail.com",
    "proton.me",
    "gmx.com",
    "mail.com",
    "zoho.com",
    "yandex.com",
}

NON_CLIENT_PLATFORM_DOMAINS = {
    "slack.com",
    "salesforce.com",
    "github.com",
    "gitlab.com",
    "bitbucket.org",
    "google.com",
    "microsoft.com",
    "apple.com",
    "amazon.com",
    "meta.com",
    "facebook.com",
    "instagram.com",
    "tiktok.com",
    "twitter.com",
    "x.com",
    "linkedin.com",
    "reddit.com",
    "youtube.com",
    "stripe.com",
    "paypal.com",
    "figma.com",
    "notion.so",
    "notion.site",
    "atlassian.com",
    "atlassian.net",
    "discord.com",
    "zoom.us",
    "shopify.com",
    "wordpress.org",
    "vercel.com",
    "netlify.com",
    "cloudflare.com",
    "heroku.com",
    "openai.com",
    "anthropic.com",
    "w3.org",
    "npmjs.com",
    "pypi.org",
    "python.org",
    "mozilla.org",
    "reactjs.org",
    "nextjs.org",
    "reactnative.dev",
    "loom.com",
    "typeform.com",
    "airtable.com",
    "hubspot.com",
    "dropbox.com",
    "trello.com",
    "ico.org.uk",
    "iubenda.com",
    "onetrust.com",
    "cookiebot.com",
    "usercentrics.com",
    "termly.io",
    "godaddy.com",
    "wix.com",
    "wixpress.com",
    "squarespace.com",
    "wordpress.com",
    "elementor.com",
    "mailchimp.com",
    "zendesk.com",
    "intercom.io",
    "intercom.com",
}


def is_institutional_domain(domain: str | None) -> bool:
    """Return True for government, military, NHS, or public-regulator domains."""
    dom = (domain or "").strip().lower()
    if not dom:
        return False
    if dom.endswith((".gov", ".mil", ".nhs.uk", ".police.uk", ".parliament.uk")):
        return True
    if dom == "ico.org.uk" or dom.endswith(".ico.org.uk"):
        return True
    return any(tok in dom for tok in (".gov.", ".gob.", ".mil."))


def is_platform_giant_domain(domain: str | None) -> bool:
    """Return True if domain belongs to a major third-party SaaS/social platform."""
    dom = (domain or "").strip().lower()
    if not dom:
        return False
    return any(dom == d or dom.endswith(f".{d}") for d in NON_CLIENT_PLATFORM_DOMAINS)


def is_non_client_email(email: str | None) -> tuple[bool, str]:
    """Identify institutional, privacy/compliance trap, or giant-platform emails that should never be pitched."""
    clean = sanitize_email_candidate(email)
    if not clean or "@" not in clean:
        return False, ""
    local_part, domain = clean.split("@", 1)
    base_local = local_part.split("+", 1)[0]
    if (
        local_part in HARD_INVALID_PREFIXES
        or base_local in HARD_INVALID_PREFIXES
        or any(tok in local_part for tok in NON_CLIENT_LOCAL_SUBSTRINGS)
    ):
        return True, "non_replyable_prefix"
    if DIGIT_CONCAT_ROLE_RE.match(base_local):
        return True, "non_replyable_prefix"
    if is_institutional_domain(domain):
        return True, "non_client_institutional_domain"
    if is_platform_giant_domain(domain):
        return True, "non_client_platform_domain"
    return False, ""

PLACEHOLDER_EMAILS = {
    "filler@godaddy.com",
    "example@mail.com",
    "user@workdomain.com",
    "user@domain.com",
    "name@domain.com",
    "your@email.com",
    "email@example.com",
    "john@gmail.com",
    "jane@gmail.com",
    "test@gmail.com",
    "demo@gmail.com",
    "admin@gmail.com",
    "user@gmail.com",
    "info@gmail.com",
    "email@gmail.com",
    "yourname@gmail.com",
    "sample@gmail.com",
    "noreply@gmail.com",
    "hi@mystore.com",
    "impallari@gmail.com",
}

PLACEHOLDER_DOMAINS = {
    "domain.com",
    "yourdomain.com",
    "yoursite.com",
    "workdomain.com",
    "sample.co.jp",
    "placeholder.com",
    "mystore.com",
    "yourstore.com",
    "aaa.co.jp",
}

PLACEHOLDER_PREFIXES = {
    "filler",
    "sample",
    "placeholder",
    "yourname",
    "youremail",
    "firstname",
    "lastname",
    "dummy",
    "fakeemail",
}


def is_placeholder_email(email: str | None) -> bool:
    clean = sanitize_email_candidate(email)
    if not clean or "@" not in clean:
        return False
    local_part, domain = clean.split("@", 1)
    base_local = local_part.split("+", 1)[0]
    if (
        clean in PLACEHOLDER_EMAILS
        or domain in PLACEHOLDER_DOMAINS
        or local_part in PLACEHOLDER_PREFIXES
        or base_local in PLACEHOLDER_PREFIXES
    ):
        return True
    if base_local == "example" and domain in FREE_WEBMAIL_DOMAINS | {"example.com"}:
        return True
    if len(base_local) >= 3 and len(set(base_local)) == 1:
        return True
    sld = domain.split(".", 1)[0]
    if len(sld) >= 3 and len(set(sld)) == 1:
        return True
    if sld.isdigit() and base_local in ("admin", "info", "support", "contact"):
        return True
    return False

GENERIC_PREFIXES = {
    "info",
    "support",
    "admin",
    "administrator",
    "sales",
    "hello",
    "contact",
    "help",
    "billing",
    "office",
    "team",
    "webmaster",
    "hr",
    "jobs",
    "careers",
    "marketing",
    "press",
    "media",
    "enquiry",
    "enquiries",
    "customerservice",
    "service",
}

DISPOSABLE_DOMAINS = {
    "10minutemail.com",
    "10minutemail.net",
    "20minutemail.com",
    "33mail.com",
    "anonbox.net",
    "binkmail.com",
    "bobmail.info",
    "burnermail.io",
    "byom.de",
    "cock.li",
    "crazymailing.com",
    "deadaddress.com",
    "despammed.com",
    "discard.email",
    "discardmail.com",
    "disposable.com",
    "disposableaddress.com",
    "disposableemailaddresses.com",
    "dispostable.com",
    "dodgeit.com",
    "dodgit.com",
    "dontreg.com",
    "e4ward.com",
    "emailondeck.com",
    "emailsensei.com",
    "emailtemporanea.com",
    "emailthe.net",
    "ephemail.net",
    "fakeinbox.com",
    "fakeinformation.com",
    "fakemailgenerator.com",
    "fastacura.com",
    "filzmail.com",
    "getairmail.com",
    "getnada.com",
    "guerrillamail.biz",
    "guerrillamail.com",
    "guerrillamail.de",
    "guerrillamail.info",
    "guerrillamail.net",
    "guerrillamail.org",
    "harakirimail.com",
    "hatespam.org",
    "hulapla.de",
    "imails.info",
    "incognitomail.com",
    "inboxalias.com",
    "jetable.org",
    "kasmail.com",
    "klzlk.com",
    "kurzepost.de",
    "letthemeatspam.com",
    "lhsdv.com",
    "lookugly.com",
    "lopl.co.cc",
    "mail-temporaire.fr",
    "mailblocks.com",
    "mailcatch.com",
    "maildrop.cc",
    "maileater.com",
    "mailexpire.com",
    "mailin8r.com",
    "mailinator.com",
    "mailinator.net",
    "mailinator2.com",
    "mailme.lv",
    "mailmetrash.com",
    "mailmoat.com",
    "mailnator.com",
    "mailnesia.com",
    "mailnull.com",
    "mailshell.com",
    "mailsiphon.com",
    "mailscrap.com",
    "meltmail.com",
    "mintemail.com",
    "mohmal.com",
    "mt2014.com",
    "mytrashmail.com",
    "nervmich.net",
    "neverbox.com",
    "no-spam.ws",
    "nobulk.com",
    "noclickemail.com",
    "nomail.xl.cx",
    "nomail2me.com",
    "nospam.ze.tc",
    "nowmymail.com",
    "objectmail.com",
    "oneoffemail.com",
    "pookmail.com",
    "proxymail.eu",
    "putthisinyourspamdatabase.com",
    "quickinbox.com",
    "rcpt.at",
    "recode.me",
    "rejectmail.com",
    "safe-mail.net",
    "selfdestructingmail.com",
    "sharklasers.com",
    "shieldedmail.com",
    "shitmail.me",
    "smellfear.com",
    "snakemail.com",
    "sneakemail.com",
    "sofimail.com",
    "soodonims.com",
    "spam4.me",
    "spamavert.com",
    "spambob.com",
    "spambog.com",
    "spambox.us",
    "spamcero.com",
    "spamcon.org",
    "spamcorptastic.com",
    "spamcowboy.com",
    "spamday.com",
    "spamex.com",
    "spamfree24.org",
    "spamgourmet.com",
    "spamherelots.com",
    "spamhole.com",
    "spamify.com",
    "spaminator.de",
    "spamkill.info",
    "spaml.com",
    "spammotel.com",
    "spamobox.com",
    "spamoff.de",
    "spamspot.com",
    "spamthis.co.uk",
    "spamtrail.com",
    "superrito.com",
    "temp-mail.org",
    "temp-mail.ru",
    "tempalias.com",
    "tempe-mail.com",
    "tempemail.biz",
    "tempemail.com",
    "tempemail.net",
    "tempinbox.com",
    "tempmail.com",
    "tempmail.de",
    "tempmail.eu",
    "tempmail.it",
    "tempmail.us",
    "tempmail2.com",
    "tempmaildemo.com",
    "tempmailer.com",
    "temporaryemail.net",
    "temporaryinbox.com",
    "thanksnospam.info",
    "thisisnotmyrealemail.com",
    "throwawayemailaddress.com",
    "throwawaymail.com",
    "tmailinator.com",
    "tradermail.info",
    "trash-mail.at",
    "trash-mail.com",
    "trash2009.com",
    "trashemail.de",
    "trashmail.at",
    "trashmail.com",
    "trashmail.de",
    "trashmail.me",
    "trashmail.net",
    "trashmail.org",
    "trashymail.com",
    "uggsrock.com",
    "wegwerfmail.de",
    "wegwerfmail.net",
    "wegwerfmail.org",
    "wh4f.org",
    "whyspam.me",
    "willselfdestruct.com",
    "wuzup.net",
    "yopmail.com",
    "yopmail.fr",
    "yopmail.net",
    "yuurok.com",
    "zehnminutenmail.de",
    "zippymail.info",
    "zoemail.org",
}


def is_suppressed(email: str | None) -> bool:
    if not email or "@" not in email:
        return False
    clean_email = email.strip().lower()
    domain = extract_email_domain(clean_email)
    hit = SuppressionList.query.filter(
        SuppressionList.value.in_([clean_email, domain])
    ).first()
    return hit is not None


def check_mx_record(domain: str) -> tuple[bool | None, str]:
    """Query DNS MX records for domain. Returns (True/False/None, reason)."""
    if not domain:
        return False, "missing_domain"
    try:
        answers = dns.resolver.resolve(domain, "MX", lifetime=5.0)
        if len(answers) > 0:
            return True, "mx_verified"
        return False, "no_mx_record"
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer, dns.resolver.NoRootSOA):
        return False, "no_mx_record"
    except (dns.resolver.LifetimeTimeout, dns.resolver.NoNameservers):
        return None, "dns_timeout"
    except dns.exception.DNSException:
        return None, "dns_lookup_error"
    except Exception:
        return None, "dns_lookup_error"


_LEADING_ESCAPED_ANGLE_RE = re.compile(
    r"^(?:\\?u003[ce]|\\?x3[ce]|%3[ce]|u003[ce]|x3[ce])+",
    re.IGNORECASE,
)
_TRAILING_ESCAPED_ANGLE_RE = re.compile(
    r"(?:\\?u003[ce]|\\?x3[ce]|%3[ce]|u003[ce]|x3[ce])+$",
    re.IGNORECASE,
)


def sanitize_email_candidate(raw: str | None) -> str:
    if not raw or not isinstance(raw, str):
        return ""
    clean = raw.strip()
    while clean.lower().startswith("mailto:"):
        clean = clean[7:].strip()
    clean = clean.split("?", 1)[0].strip(" <>.,;:\"'()[]{}")
    clean = _LEADING_ESCAPED_ANGLE_RE.sub("", clean)
    clean = _TRAILING_ESCAPED_ANGLE_RE.sub("", clean)
    clean = clean.strip(" <>.,;:\"'()[]{}").lower()
    return clean


def verify_email(
    email: str | None,
    skip_generic: bool | None = None,
    check_suppression: bool = True,
) -> tuple[str, str]:
    """
    Validate an email across 4 layers:
    1. Syntax & format
    2. Global suppression list (optional)
    3. Disposable domains & hard non-replyable prefixes
    4. DNS MX lookup + configurable generic prefix shield

    Returns (status, reason) where status in {'valid', 'risky', 'invalid'}.
    """
    clean = sanitize_email_candidate(email)
    if not clean:
        return "invalid", "missing_email"

    if len(clean) > 254 or not EMAIL_SYNTAX_RE.match(clean):
        return "invalid", "invalid_syntax"

    local_part, domain = clean.split("@", 1)
    if (
        len(local_part) > 64
        or ".." in clean
        or local_part.startswith(("-", "_", "."))
        or local_part.endswith(("-", "_", "."))
    ):
        return "invalid", "invalid_syntax"

    if check_suppression and is_suppressed(clean):
        return "invalid", "suppressed"

    if domain in DISPOSABLE_DOMAINS:
        return "invalid", "disposable_domain"

    if is_placeholder_email(clean):
        return "invalid", "placeholder_email"

    non_client, non_client_reason = is_non_client_email(clean)
    if non_client:
        return "invalid", non_client_reason

    mx_ok, mx_reason = check_mx_record(domain)
    if mx_ok is False:
        return "invalid", mx_reason

    if skip_generic is None:
        try:
            skip_generic = get_bool_setting("skip_generic_prefixes", default=True)
        except Exception:
            skip_generic = True

    if skip_generic and local_part in GENERIC_PREFIXES:
        return "risky", "generic_role_prefix"

    if mx_ok is None:
        return "risky", mx_reason

    return "valid", "mx_verified"


def verify_and_update_lead(lead: Lead, skip_generic: bool | None = None) -> tuple[str, str]:
    cleaned = sanitize_email_candidate(lead.email)
    if not cleaned:
        lead.email = None
        lead.verification_status = "unverified"
        lead.verification_reason = "no_email"
        lead.verified_at = utc_now()
        return "unverified", "no_email"

    if cleaned != lead.email:
        lead.email = cleaned[:255]

    status, reason = verify_email(cleaned, skip_generic=skip_generic)
    lead.verification_status = status
    lead.verification_reason = reason
    lead.verified_at = utc_now()
    return status, reason
