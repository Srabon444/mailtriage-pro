import re
import unicodedata
from datetime import date, datetime, time, timedelta
from email.message import EmailMessage
from email.utils import formataddr, make_msgid
from string import Template
from zoneinfo import ZoneInfo

from .config import ROOT, Category, Org
from .text import one_line

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DOMAIN_LIKE = re.compile(r"\w\.\w|www|http", re.I)


def safe_name(name: str) -> str:
    name = one_line(name, 100).strip("\"' ")
    if (
        not name
        or len(name) > 40
        or DOMAIN_LIKE.search(name)
        or not all(unicodedata.category(ch)[0] in "LM" or ch in " .'-" for ch in name)
    ):
        return "Customer"
    return name


def _is_working_day(org: Org, day: date) -> bool:
    return DAY_NAMES[day.weekday()] in org.business_days and day.isoformat() not in org.holidays


def followup_note(org: Org, at: datetime) -> str:
    local = at.astimezone(ZoneInfo(org.timezone))
    opens, closes = time.fromisoformat(org.opens), time.fromisoformat(org.closes)
    if _is_working_day(org, local.date()) and opens <= local.time() < closes:
        return ""
    day = local.date() if local.time() < opens else local.date() + timedelta(days=1)
    while not _is_working_day(org, day):
        day += timedelta(days=1)
    return (
        f"\n\nOur office is closed right now. A person will follow up on {day:%A, %d %B} from {org.opens}"
        f" ({org.timezone})."
    )


def reference(email_id: int) -> str:
    return f"MT-{email_id:06d}"


def build_reply(
    org: Org,
    category: Category,
    email: dict,
    from_address: str,
    at: datetime,
) -> EmailMessage:
    body = Template(category.template).safe_substitute(
        name=safe_name(email["from_name"]),
        org=org.name,
        ref=reference(email["id"]),
        followup=followup_note(org, at),
    )
    subject = one_line(email["subject"], 150)
    message = EmailMessage()
    message["From"] = formataddr((org.name, from_address))
    message["To"] = email["from_addr"]
    message["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject or category.label}"
    message["Message-ID"] = make_msgid(domain=from_address.rsplit("@", 1)[-1])
    message["In-Reply-To"] = email["message_id"]
    message["References"] = email["message_id"]
    message["Auto-Submitted"] = "auto-replied"
    message["X-Auto-Response-Suppress"] = "All"
    message.set_content(body)
    if category.document:
        message.add_attachment(
            (ROOT / "documents" / category.document).read_bytes(),
            maintype="application",
            subtype="pdf",
            filename=category.document,
        )
    return message
