from dataclasses import dataclass
from datetime import datetime, timedelta
from dotenv import load_dotenv
from icalendar import Calendar, Event
from pathlib import Path
from urllib.request import urlopen
from zoneinfo import ZoneInfo
import argparse
import html, listmonk
import logging, sys, traceback
import os
import re

# Load settings from a .env file sitting next to this script. Using the script's
# own folder (not the current directory) means it also works when run by cron.
load_dotenv(Path(__file__).with_name(".env"))
# --- Environment variables ---

# ICS feed containing the university's exam calendar.
ICS_URL = os.environ.get("ICS_URL")

# Email links
GITHUB_URL = os.environ.get("GITHUB_URL", "")
LADOK_URL = os.environ.get("LADOK_URL", "")

# Listmonk variables
LISTMONK_USERNAME = os.environ.get("LISTMONK_USERNAME", "")
LISTMONK_PASSWORD = os.environ.get("LISTMONK_PASSWORD", "")
LISTMONK_URL = os.environ.get("LISTMONK_URL", "")
SENDER_EMAIL = os.environ.get("SENDER_EMAIL", "")

# Optional healthcheck endpoint; suffixes identify run, start, and failure pings.
HEALTHCHECK_URL = os.environ.get("HEALTHCHECK_URL", "")
LOG_DIR = Path(__file__).with_name("logs")
LOG_RETENTION_DAYS = 30
log = logging.getLogger("exam-notifier")

# Regular expressions
# Course codes such as NEKA12, SYSB23, HARA50
CODE_RE = re.compile(r"\b(?P<code>[A-Z]{4}\d{2})\b")

# Module, skriftlig tentamen
EXAM_LINE_RE = re.compile(
    r"^(?P<module>.+?),\s*"
    r"(?P<kind>[^,.\n]*\b(?:salstentamen|omtentamen|tentamen)\b[^,.\n]*)$",
    re.IGNORECASE,
)

# Module: skriftlig tentamen
EXAM_COLON_RE = re.compile(
    r"^(?P<module>[^:]+):\s*"
    r"(?P<kind>[^,.\n]*\b(?:salstentamen|omtentamen|tentamen)\b[^,.\n]*)$",
    re.IGNORECASE,
)

# Skriftlig tentamen, Skriftlig salstentamen,
# Individuell skriftlig tentamen, Tentamen, etc.
EXAM_KIND_RE = re.compile(
    r"^(?P<kind>[^,.\n]*\b(?:salstentamen|omtentamen|tentamen)\b[^,.\n]*)$",
    re.IGNORECASE,
)

# Exam-hall locations
EXAM_LOCATION_RE = re.compile(
    r"\bSkrivsal\b",
    re.IGNORECASE,
)

# Explicit re-examination wording
REEXAM_RE = re.compile(
    r"\b(?:omtentamen|re-exam|reexamination)\b",
    re.IGNORECASE,
)

# Exclude exam reviews and similar events from the actual exam category
EXAM_REVIEW_RE = re.compile(
    r"\b(?:tentamensgenomgång|exam feedback)\b",
    re.IGNORECASE,
)

# Description lines that are never a module name:
# TimeEdit event IDs ("ID 5690912")
EVENT_ID_RE = re.compile(r"ID\s*\d+", re.IGNORECASE)
# Student group labels
GROUP_LABEL_RE = re.compile(r"BScSem\d+|SASE", re.IGNORECASE)
# Addresses
ADDRESS_RE = re.compile(r"\b(?:Lund|Sölvegatan|Lovisastigen|Tunavägen)\b", re.IGNORECASE)
# Generic instructions
INSTRUCTION_RE = re.compile(r"\b(?:anmälan|digital tenta|digital re-exam)\b", re.IGNORECASE)

# Timezone to follow
TIMEZONE = os.environ.get("TIMEZONE", "Europe/Stockholm")
TZ = ZoneInfo(TIMEZONE)

# --- Constants ---
MONTHS_SV = ["januari", "februari", "mars", "april", "maj", "juni", "juli", "augusti", "september", "oktober", "november", "december"]

# --- Classes ---
@dataclass(frozen=True) #frozen=True to make an exam hashable in a set
class Exam:
    course: str
    module: str
    kind: str
    start: datetime

# --- Exam functions ---

def load_feeds(path: Path) -> list[tuple[str, str]]:
    """feeds.txt: one 'label' url per line; blank lines and # comments are ignored."""
    feeds = []

    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), 1
    ):
        line = line.strip()

        if not line or line.startswith("#"):
            continue

        parts = line.split(None, 1)

        if len(parts) != 2:
            raise ValueError(
                f"Invalid feeds.txt entry on line {line_number}: "
                f"expected 'label URL', got {line!r}"
            )

        label, url = parts
        feeds.append((label, url.strip()))
    return feeds

def load_configured_feeds(path: Path) -> list[tuple[str, str]]:
    """Load feeds.txt when present, otherwise use the configured single feed."""
    if path.exists():
        return load_feeds(path)
    if ICS_URL:
        return [("ICS_URL", ICS_URL)]
    raise RuntimeError("No calendar feeds configured: set ICS_URL or add feeds.txt")

def fetch_all_exams(feeds) -> tuple[list[Exam], list[str]]:
    """Returns (exams from all feeds, deduplicated and sorted; labels of feeds that failed)."""
    all_exams: set[Exam] = set()
    failed: list[str] = []
    for label, url in feeds:
        try:
            exams = timed_exams(urlopen(url, timeout=20).read())
        except Exception as e:
            log.error("Feed %s failed: %s: %s", label, type(e).__name__, str(e).replace(url, "<url>"))
            failed.append(label)
            continue
        if not exams:
            log.warning("Feed %s: no exams parsed", label)
        log.debug("Feed %s: %d exams", label, len(exams))
        all_exams.update(exams)
    return sorted(all_exams, key=lambda e: e.start), failed

def find_explicit_exam_details(lines: list[str]) -> tuple[str, str] | None:
    """Return (module, kind) when the description spells them out, otherwise None."""
    for i, line in enumerate(lines):
        # "Module, skriftlig tentamen" or "Module: skriftlig tentamen"
        match = EXAM_LINE_RE.fullmatch(line) or EXAM_COLON_RE.fullmatch(line)
        if match:
            return match["module"].strip(), match["kind"].strip()

        # Exam type on its own line, module on the preceding line.
        match = EXAM_KIND_RE.fullmatch(line)
        if match and i > 0:
            return lines[i - 1], match["kind"].strip()
    return None

def guess_module(lines: list[str]) -> str | None:
    """Guess the module name when the description does not spell it out."""
    module_lines = [
        line for line in lines
        if not CODE_RE.fullmatch(line)
        and not EVENT_ID_RE.fullmatch(line)
        and not GROUP_LABEL_RE.fullmatch(line)
        and not ADDRESS_RE.search(line)
    ]
    if not module_lines:
        return None

    # The module is generally the last meaningful line before the TimeEdit event ID.
    candidate = module_lines[-1]

    # Avoid using generic instructions as a module name.
    if INSTRUCTION_RE.search(candidate):
        return None
    return candidate

def find_course(desc: str, summary: str) -> str:
    """Course code from the description or the summary; otherwise the summary itself."""
    match = CODE_RE.search(desc) or CODE_RE.search(summary)
    return match["code"] if match else summary

def parse_exam(ev: Event) -> Exam | None:
    """Convert an ICS event into an Exam, or ignore events that are not exams."""
    desc = str(ev.get("DESCRIPTION", ""))
    summary = str(ev.get("SUMMARY", ""))
    location = str(ev.get("LOCATION", ""))

    start = ev.decoded("DTSTART")

    # Ignore all-day events.
    if not isinstance(start, datetime):
        return None

    # Don't mistake an exam review for an actual exam.
    if EXAM_REVIEW_RE.search(summary):
        return None

    # Do not mistake administrative bookings for actual exams.
    if "Skrivsalsplatser digitala Beställ" in location:
        return None

    lines = [line.strip() for line in desc.splitlines() if line.strip()]

    # First, look for explicit module + exam type formats.
    details = find_explicit_exam_details(lines)
    if details:
        module, kind = details
    else:
        # No explicit exam type? Infer it only for exam-hall events
        # or explicitly named re-examinations.
        is_exam_hall_event = bool(EXAM_LOCATION_RE.search(location))
        # Re-examinations can have no location, so check the summary too.
        is_reexam = bool(REEXAM_RE.search(summary))
        if not (is_exam_hall_event or is_reexam):
            return None
        module = guess_module(lines)
        kind = "omtentamen" if is_reexam else "tentamen"

    return Exam(
        course=find_course(desc, summary),
        module=module or "Okänd modul",
        kind=kind,
        start=start.astimezone(TZ),
    )

def timed_exams(data: bytes) -> list[Exam]:
    """Parse the calendar, remove duplicate exams, and sort by exam start."""
    seen: set[Exam] = set()
    for ev in Calendar.from_ical(data).walk("VEVENT"):
        exam = parse_exam(ev)
        if exam:
            seen.add(exam)
    return sorted(seen, key=lambda e: e.start)

def registration_window(start, open_weeks=3, midway=2, close_weeks=1):
    """Calculate opening, midway reminder, and closing dates from the exam start."""
    return (
        start - timedelta(weeks=open_weeks),
        start - timedelta(weeks=midway),
        start - timedelta(weeks=close_weeks),
    )

# --- Email functions ---

def build_email(kind, exam, closes) -> tuple[str, str]:
    """Build the subject and HTML body for one of the registration stages."""
    exam_name = f"{html.escape(exam.course)}: {html.escape(exam.module)}"
    last_day = f"Sista anmälningsdag är: <strong>{swedish_date(closes)}</strong>."

    # Only the subject and the first paragraph differ between the stages.
    if kind == "opens":
        subject = f"Anmälan öppen för tentamen i {exam.module}"
        intro = f"Från och med idag kan du anmäla dig till tentamen i {exam_name}.\n{last_day}"
    elif kind == "midway":
        subject = f"Anmälan för tentamen i {exam.module} stänger om en vecka"
        intro = f"Anmälan till tentamen i {exam_name} stänger om en vecka.\n{last_day}"
    elif kind == "closes":
        subject = f"Anmälan för tentamen i {exam.module} stänger idag"
        intro = f"Idag stänger anmälan för tentamen i {exam_name}, glöm inte att anmäla dig."
    else:
        raise ValueError(f"Unknown reminder kind: {kind}")

    body = f"""
<p>{intro}</p>
<p>Anmäl dig i <a href="{LADOK_URL}">Ladok</a></p>
<p>Vill du kika på koden eller hjälpa till att utveckla scriptet?
<a href="{GITHUB_URL}">GitHub</a></p>
<p>OBS: Alla datum är uträknade, dubbelkolla Ladok för korrekta uppgifter.</p>
"""
    return subject, body

def campaign_name(kind, exam) -> str:
    """Unique campaign name for one reminder. Only visible in Listmonk, not to subscribers."""
    return f"{kind}|{exam.course}|{exam.module}|{exam.start.date()}"

def send_reminder(kind, exam, list_id, existing_names, closes):
    """Create a campaign unless this exact reminder was already scheduled."""
    name = campaign_name(kind, exam)
    if name in existing_names:
        return
    subject, body = build_email(kind, exam, closes)
    campaign = listmonk.create_campaign(
        name=name, subject=subject, body=body, content_type="html",
        list_ids={list_id}, from_email=SENDER_EMAIL
    )
    return campaign

# --- Logging ---

def setup_logging(now: datetime) -> None:
    """One log file per day (logs/2026-11-26.log for example). Runs on the same day append to it."""
    LOG_DIR.mkdir(exist_ok=True)
    log.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())
    formatter = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    # Keep timestamps in the configured timezone instead of the machine timezone.
    formatter.converter = lambda ts: datetime.fromtimestamp(ts, TZ).timetuple()  # timestamps in TZ
    for handler in (logging.FileHandler(LOG_DIR / f"{now:%Y-%m-%d}.log", encoding="utf-8"),
                    logging.StreamHandler()):
        handler.setFormatter(formatter)
        log.addHandler(handler)

def prune_old_logs(days: int) -> None:
    """Delete log files not modified for `days` days."""
    cutoff = datetime.now(TZ) - timedelta(days=days)
    for f in LOG_DIR.glob("*.log"):
        if datetime.fromtimestamp(f.stat().st_mtime, TZ) < cutoff:
            f.unlink()
            log.info("Deleted old log file %s", f.name)

def ping_healthcheck(suffix: str = "", message: str = "") -> None:
    """suffix: '' = success, '/start', '/fail'. A failed ping must never break the script."""
    if not HEALTHCHECK_URL:
        return
    try:
        data = message.encode("utf-8")[:10_000] if message else None    # giving data makes it a POST
        urlopen(HEALTHCHECK_URL + suffix, data=data, timeout=10)
    except Exception as e:
        log.warning("Healthcheck ping %r failed: %s", suffix or "success", e)

# --- Miscellaneous / helper functions ---
def swedish_date(d) -> str:
    """Convert a datetime to Swedish long date form, e.g. 1 januari 2024."""
    return f"{d.day} {MONTHS_SV[d.month - 1]} {d.year}"

def run(dry_run: bool = False) -> str:
    """Refresh the calendar and start only reminders due on the current date.

    With dry_run=True nothing is created or sent; the reminders are only logged.
    """
    today = datetime.now(TZ)

    listmonk.set_url_base(LISTMONK_URL)
    if not listmonk.login(LISTMONK_USERNAME, LISTMONK_PASSWORD): # login() returns False silently
        raise RuntimeError("listmonk login failed (check the URL scheme and the API user/token)")

    feeds = load_configured_feeds(Path(__file__).with_name("feeds.txt"))
    exams, failed_feeds = fetch_all_exams(feeds)

    if not exams:
        if failed_feeds:
            raise RuntimeError(f"No exams parsed; failed feeds: {', '.join(failed_feeds)}")
        raise RuntimeError("No exams parsed from any feed. Has the format changed?")
    upcoming = [e for e in exams if e.start > today]
    log.info("Feed: %d exams, %d upcoming", len(exams), len(upcoming))

    lists = {l.name: l.id for l in listmonk.lists()}
    existing = {c.name for c in listmonk.campaigns()}

    missing = {e.course for e in upcoming if e.course not in lists}
    for course in sorted(missing):
        log.warning("No listmonk list for course %s", course)

    started = 0
    for exam in upcoming:
        list_id = lists.get(exam.course)
        if list_id is None:
            continue
        opens, mid, closes = registration_window(exam.start)
        # A reminder is actionable only when one of its calculated dates is today.
        for kind, day in (("opens", opens), ("midway", mid), ("closes", closes)):
            if day.date() != today.date():
                continue
            if dry_run:
                name = campaign_name(kind, exam)
                if name not in existing:
                    subject, _ = build_email(kind, exam, closes)
                    started += 1
                    log.info("Dry run: would start campaign %s (list=%d): %s", name, list_id, subject)
                continue
            campaign = send_reminder(kind, exam, list_id, existing, closes)
            if campaign is None:
                continue
            listmonk.start_campaign(campaign.id)
            existing.add(campaign.name)
            started += 1
            log.info("Started campaign %s (id=%d, list=%d)", campaign.name, campaign.id, list_id)

    summary = f"{len(exams)} exams, {started} campaigns {'would be started (dry run)' if dry_run else 'started'}"
    # Reminders from the working feeds have been sent above; now make the
    # failure visible (non-zero exit and /fail ping in main()).
    if failed_feeds:
        raise RuntimeError(f"{summary}, but these feeds failed: {', '.join(failed_feeds)}")
    return summary

def main(argv=None) -> None:
    # argparse rejects unknown options, so a typo such as --dryrun stops the
    # script instead of silently doing a real run.
    parser = argparse.ArgumentParser(description="Start exam registration reminder campaigns.")
    parser.add_argument("--dry-run", action="store_true",
                        help="only log the reminders that would be sent; create and send nothing")
    args = parser.parse_args(argv)

    setup_logging(datetime.now(TZ))
    prune_old_logs(LOG_RETENTION_DAYS)
    log.info("=== Run started%s ===", " (dry run)" if args.dry_run else "")
    # A dry run is a manual test, so it does not ping the healthcheck.
    if not args.dry_run:
        ping_healthcheck("/start")
    try:
        summary = run(dry_run=args.dry_run)
    except Exception:
        log.exception("Run failed")                       # message plus traceback
        if not args.dry_run:
            ping_healthcheck("/fail", traceback.format_exc())
        sys.exit(1)                                       # non-zero exit code, so cron sees the failure
    log.info("=== Run finished: %s ===", summary)
    if not args.dry_run:
        ping_healthcheck("", summary)
    
if __name__ == "__main__":
    main()
