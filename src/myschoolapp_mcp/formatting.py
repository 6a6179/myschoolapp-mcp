"""Pure formatting/parsing helpers for the MCP server.

Everything in here is side-effect free: no network, no env vars, no file
I/O. That keeps it unit-testable without a live session.
"""

from __future__ import annotations

import html
import math
import re
from datetime import date, datetime, timedelta
from typing import Any

from .errors import UserError

# .NET int.MinValue — Blackbaud's "not set" sentinel.
SENTINEL = -2147483648


def mdy(d: str | None) -> str:
    """Convert an ISO date string to the M/D/YYYY format the API expects."""
    if not d:
        return ""
    try:
        parsed = date.fromisoformat(d.strip())
    except ValueError:
        raise UserError(f"Invalid date {d!r}: expected YYYY-MM-DD.") from None
    return f"{parsed.month}/{parsed.day}/{parsed.year}"


_API_DATE_FORMATS = ("%m/%d/%Y %I:%M %p", "%m/%d/%Y")


def parse_api_datetime(raw: Any) -> datetime | None:
    """Parse the API's '1/5/2027 1:10 PM' (or a bare date, or ISO)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    for fmt in _API_DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(s[:19])
    except ValueError:
        return None


def friendly_date(raw: Any, *, time: bool = True) -> str | None:
    """'1/5/2027 1:10 PM' -> 'Tue 2027-01-05 1:10 PM'.

    Models get weekdays wrong, so every date a tool returns carries one, and
    the date itself is in the format the tools take. Anything unparseable is
    passed through.
    """
    parsed = parse_api_datetime(raw)
    if parsed is None:
        return raw or None
    out = f"{parsed:%a} {parsed.date().isoformat()}"
    if time and " " in raw.strip():
        out += f" {parsed.hour % 12 or 12}:{parsed:%M %p}"
    return out


def drop_empty(d: dict[str, Any]) -> dict[str, Any]:
    """Drop fields that say nothing: None, '', [], {}, False, the sentinel.

    A real 0 stays.
    """
    return {
        k: v
        for k, v in d.items()
        if not (v is None or v is False or v == "" or v == [] or v == {})
        and v != SENTINEL
    }


def clip(text: str | None, limit: int) -> str | None:
    """Shorten text at a word boundary, marking the cut."""
    if text is None or len(text) <= limit:
        return text
    return text[:limit].rsplit(None, 1)[0] + " …"


def or_none(v: Any) -> Any:
    """Collapse empty strings to None while preserving 0 and False."""
    return None if v == "" else v


# ---------------------------------------------------------------------------
# Assignments
# ---------------------------------------------------------------------------

ASSIGNMENT_BUCKETS = (
    "Missing",
    "Overdue",
    "DueToday",
    "DueTomorrow",
    "DueThisWeek",
    "DueNextWeek",
    "DueAfterNextWeek",
    "PastThisWeek",
    "PastLastWeek",
    "PastBeforeLastWeek",
)

# PastBeforeLastWeek can contain hundreds of items, so it's opt-in.
DEFAULT_ASSIGNMENT_BUCKETS = tuple(
    b for b in ASSIGNMENT_BUCKETS if b != "PastBeforeLastWeek"
)

# Canonical output field -> candidate keys in the endpoint response.
# DataDirect endpoints return lowercase keys; the CamelCase variants are
# kept as fallbacks in case a deployment differs.
ASSIGNMENT_FIELD_MAP: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("assignment_index_id", ("assignment_index_id", "AssignmentIndexId")),
    ("section_id", ("section_id", "SectionId")),
    ("class", ("groupname", "group_name", "GroupName")),
    ("title", ("short_description", "ShortDescription")),
    ("type", ("assignment_type", "AssignmentType")),
    ("assigned", ("date_assigned", "DateAssigned")),
    ("due", ("date_due", "DateDue")),
    ("max_points", ("maxpoints", "max_points", "MaxPoints")),
    ("status", ("assignment_status", "AssignmentStatus", "StudentStatus")),
    ("missing", ("missing_ind", "MissingInd")),
    ("late", ("late_ind", "LateInd")),
    ("incomplete", ("incomplete_ind", "IncompleteInd")),
    ("major", ("major", "Major")),
    ("extra_credit", ("extra_credit", "ExtraCredit")),
    ("marking_period", ("marking_period_description", "MarkingPeriodDescription")),
    ("has_grade", ("has_grade", "HasGrade")),
    ("drop_box", ("dropbox_ind", "drop_box_ind", "DropBoxInd")),
)

_ASSIGNMENT_CANDIDATES: dict[str, tuple[str, ...]] = dict(ASSIGNMENT_FIELD_MAP)


def assignment_field(item: dict[str, Any], canon: str) -> Any:
    for k in _ASSIGNMENT_CANDIDATES.get(canon, ()):
        if k in item:
            return item[k]
    return None


def compact_assignment(
    item: dict[str, Any], description_chars: int = 0
) -> dict[str, Any]:
    """One list row: only fields that say something, status as a word.

    `description_chars` > 0 adds the start of the teacher's description.
    """
    out: dict[str, Any] = {}
    for canon, candidates in ASSIGNMENT_FIELD_MAP:
        for k in candidates:
            if k in item:
                out[canon] = item[k]
                break
    if "due" not in out and "title" not in out:
        # Unrecognized schema — pass the item through rather than silently
        # dropping every field.
        return dict(item)
    if isinstance(out.get("title"), str):
        out["title"] = clean_text(out["title"])
    for field in ("due", "assigned"):
        out[field] = friendly_date(out.get(field))
    if "status" in out:
        out["status"] = status_label(out["status"]) or f"code {out['status']}"
    out["attachments"] = bool(item.get("has_download") or item.get("has_link"))
    if description_chars:
        text = strip_html(item.get("long_description"))
        out["description"] = clip(text, description_chars)
    return drop_empty(out)


def clean_text(s: str) -> str:
    """One readable line: no tags or entities, whitespace (incl. NBSP) collapsed."""
    s = _HTML_BLOCK_TAGS.sub(" ", _HTML_BREAK_TAGS.sub(" ", s))
    return " ".join(html.unescape(_HTML_TAG.sub("", s)).split())


def parse_assignment_date(raw: Any) -> date | None:
    parsed = parse_api_datetime(raw)
    return parsed.date() if parsed else None


def due_bucket(due: date, today: date) -> str:
    week_start = today - timedelta(days=today.weekday())  # Monday
    if due == today:
        return "DueToday"
    if due == today + timedelta(days=1):
        return "DueTomorrow"
    if due > today:
        if due <= week_start + timedelta(days=6):
            return "DueThisWeek"
        if due <= week_start + timedelta(days=13):
            return "DueNextWeek"
        return "DueAfterNextWeek"
    if due >= week_start:
        return "PastThisWeek"
    if due >= week_start - timedelta(days=7):
        return "PastLastWeek"
    return "PastBeforeLastWeek"


# AssignmentStatusType enum, decoded from the lms-assignment SPA bundle.
# The sentinel is treated as ToDo by the SPA too.
STATUS_TYPE_LABELS: dict[int, str] = {
    SENTINEL: "To do",
    -1: "To do",
    0: "In progress",
    1: "Completed",
    2: "Overdue",
    3: "Retake",
    4: "Graded",
    6: "Paused",
}


def status_label(t: Any) -> str | None:
    if t is None:
        return None
    try:
        return STATUS_TYPE_LABELS.get(int(t))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# HTML → text
# ---------------------------------------------------------------------------

_HTML_BLOCK_TAGS = re.compile(
    r"</\s*(p|div|li|h[1-6]|tr|blockquote|pre)\s*>", re.IGNORECASE
)
_HTML_BREAK_TAGS = re.compile(r"<\s*br\s*/?\s*>", re.IGNORECASE)
_HTML_LIST_ITEM = re.compile(r"<\s*li[^>]*>", re.IGNORECASE)
_HTML_LINK = re.compile(
    r"""<\s*a\b[^>]*?\s+href\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))"""
    r"[^>]*>(.*?)</\s*a\s*>",
    re.IGNORECASE | re.DOTALL,
)
# A tag name must follow "<", so "x < 5 and y > 3" is left alone.
_HTML_TAG = re.compile(r"</?[a-zA-Z][^>]*>|<!--.*?-->", re.DOTALL)
_HTML_HIDDEN = re.compile(r"<(style|script)\b.*?</\1\s*>", re.IGNORECASE | re.DOTALL)
_WS_RUN = re.compile(r"[ \t]+")
_NL_RUN = re.compile(r"\n{3,}")


def strip_html(s: Any) -> str | None:
    """Turn the SPA's HTML descriptions into readable plain text."""
    if not isinstance(s, str) or not s.strip():
        return None
    out = _HTML_HIDDEN.sub("", s)
    # Anchors → "label (url)" so the model still sees the destination.
    out = _HTML_LINK.sub(
        lambda m: (
            f"{m.group(4).strip()} "
            f"({(m.group(1) or m.group(2) or m.group(3) or '').strip()})"
        ),
        out,
    )
    out = _HTML_LIST_ITEM.sub("\n- ", out)
    out = _HTML_BREAK_TAGS.sub("\n", out)
    out = _HTML_BLOCK_TAGS.sub("\n\n", out)
    out = _HTML_TAG.sub("", out)
    out = html.unescape(out)
    out = _WS_RUN.sub(" ", out)
    out = "\n".join(line.rstrip() for line in out.splitlines())
    out = _NL_RUN.sub("\n\n", out).strip()
    return out or None


# ---------------------------------------------------------------------------
# Grades
# ---------------------------------------------------------------------------


def fmt_pct(n: Any) -> str | None:
    """Format a grade like 85.39 as '85.39%'; missing grades stay None."""
    f = to_float(n)
    return None if f is None else f"{f:.2f}%"


def to_float(n: Any) -> float | None:
    """Parse a grade, mapping the API's missing-grade placeholders to None."""
    if n is None or n == "":
        return None
    try:
        f = float(n)
    except (TypeError, ValueError, OverflowError):
        return None
    # The large negative value is the API's decimal missing-grade sentinel.
    if not math.isfinite(f) or f in (SENTINEL, -7.922816251426434e28):
        return None
    return f


def format_range(low: Any, high: Any) -> str | None:
    """Render a rubric level point range like '3.1-4' or just '4'."""
    if low is None and high is None:
        return None
    if low is None:
        return str(high)
    if high is None or low == high:
        return str(low)
    return f"{low}-{high}"


# ---------------------------------------------------------------------------
# Schedule
# ---------------------------------------------------------------------------


def clean_schedule_item(item: dict[str, Any]) -> dict[str, Any]:
    """Compact one MyDayCalendarStudentList row (~50 raw fields, mostly
    zeros, sentinels, and '1/1/1900' dates) down to what matters."""
    out: dict[str, Any] = {
        "class": item.get("CourseTitle"),
        "block": item.get("Block"),
        "start": item.get("MyDayStartTime"),
        "end": item.get("MyDayEndTime"),
        "room": item.get("RoomNumber"),
        "building": item.get("BuildingName"),
        "teacher": _person(item.get("Contact")),
        "teacher_email": item.get("ContactEmail"),
        "section_id": item.get("SectionId"),
        "attendance": _attendance(item),
    }
    # Athletics-only fields.
    if item.get("ScheduleItemType"):
        out["type"] = item["ScheduleItemType"]
    if item.get("Opponent"):
        out["opponent"] = item["Opponent"]
        out["home_away"] = item.get("AthHomeAway")
    if item.get("CanceledInd"):
        out["canceled"] = True
    if item.get("RescheduledInd"):
        out["rescheduled"] = True
    if item.get("RescheduledNote"):
        out["rescheduled_note"] = item["RescheduledNote"]
    return {k: v for k, v in out.items() if v not in (None, "", SENTINEL)}


def _person(name: Any) -> str | None:
    """Free periods are taught by '< none >'."""
    return None if not name or name == "< none >" else name


def _attendance(item: dict[str, Any]) -> str | None:
    """'--' means not recorded and 'N/A' not applicable; neither says anything."""
    shown = item.get("AttendanceDisplay")
    return None if shown in ("", "--", "N/A") else shown


def excuse_names(items: list[dict[str, Any]]) -> dict[Any, str]:
    """{excuse id: label} learned from the schedule rows that show a label."""
    return {
        i["ExcuseTypeId"]: status
        for i in items
        if i.get("ExcuseTypeId") not in (None, SENTINEL)
        and (status := _attendance(i)) not in (None, "Attended")
    }


def absence(
    item: dict[str, Any], names: dict[Any, str] | None = None
) -> dict[str, Any] | None:
    """The attendance mark on a schedule row, or None if present/unrecorded."""
    status = _attendance(item) or (names or {}).get(item.get("ExcuseTypeId"))
    if status in (None, "Attended"):
        return None
    return drop_empty(
        {
            "date": friendly_date(item.get("CalendarDate"), time=False),
            "start": item.get("MyDayStartTime"),
            "class": item.get("CourseTitle"),
            "status": status,
            "reason": strip_html(item.get("AttendanceComment")),
        }
    )


# 'Spanish 3 - 3 (F)': class name, then its block in parentheses.
_TRAILING_PARENS = re.compile(r"^(.*\S)\s*\(([^()]*)\)$")


def _split_parens(title: Any) -> tuple[str, str | None]:
    text = clean_text(title or "")
    m = _TRAILING_PARENS.match(text)
    return (m.group(1), m.group(2)) if m else (text, None)


def _clock(raw: Any) -> str | None:
    parsed = parse_api_datetime(raw)
    return f"{parsed.hour % 12 or 12}:{parsed:%M %p}" if parsed else None


def compact_schedule_row(row: dict[str, Any]) -> dict[str, Any]:
    """One timed ScheduleList row (the date-range schedule)."""
    name, block = _split_parens(row.get("title"))
    return drop_empty(
        {
            "class": name,
            "block": block,
            "start": _clock(row.get("start")),
            "end": _clock(row.get("end")),
            "room": row.get("roomNumber") or row.get("roomName"),
            "teacher": _person(row.get("facultyName")),
            "section_id": row.get("SectionId"),
        }
    )


def day_note(row: dict[str, Any]) -> str:
    """An all-day ScheduleList row: '**Midterm Exams** (School name)'."""
    return _split_parens(row.get("title"))[0].strip("* ")


# ---------------------------------------------------------------------------
# Classes
# ---------------------------------------------------------------------------

# Raw ParentStudentUserClassesGet key -> canonical snake_case name. The raw
# response mixes lowercase-mashed and PascalCase keys; normalize them.
_CLASS_KEY_MAP: dict[str, str] = {
    "sectionid": "section_id",
    "leadsectionid": "lead_section_id",
    "sectionidentifier": "class",
    "room": "room",
    "currentterm": "current_term",
    "DurationId": "duration_id",
    "markingperiodid": "marking_period_id",
    "groupownername": "teacher",
    "groupowneremail": "teacher_email",
    "cumgrade": "current_grade",
    "CumulativeDisplay": "current_grade_display",
    "OverdueCount": "overdue_count",
    "UpcomingCount": "upcoming_count",
}


def compact_class(c: dict[str, Any]) -> dict[str, Any]:
    out = {canon: c[raw] for raw, canon in _CLASS_KEY_MAP.items() if raw in c}
    if out.get("lead_section_id") == out.get("section_id"):
        out.pop("lead_section_id", None)  # They only differ after the first term.
    # Only a class-list zero with no display is the "no grade yet" marker.
    # Hydrated SectionGrade values and displayed class zeros are real grades.
    if "current_grade" in out:
        out["current_grade"] = to_float(out["current_grade"])
        if out["current_grade"] == 0 and not c.get("CumulativeDisplay"):
            out["current_grade"] = None
    if "current_grade_display" in out:
        out["current_grade_display"] = or_none(out["current_grade_display"])
    return out


# ---------------------------------------------------------------------------
# Directory
# ---------------------------------------------------------------------------


def compact_directory_entry(item: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "user_id": item.get("UserID"),
        "name": (item.get("UserNameFormatted") or "").strip() or None,
        "email": item.get("Email") or None,
        "phone": (item.get("OfficePhone") or "").strip() or None,
        "job_title": item.get("JobTitle") or None,
        "department": item.get("DepartmentDisplay") or None,
        "grad_year": item.get("GradYear") or None,
        "grade": item.get("Grade") or None,
        "is_student": bool(item.get("IsStudentInd")),
    }
    return {k: v for k, v in out.items() if v is not None}


# ---------------------------------------------------------------------------
# Groups, feed, notes, conduct
# ---------------------------------------------------------------------------


def compact_group(row: dict[str, Any]) -> dict[str, Any]:
    about = row.get("groupdescription") or row.get("coursedescription")
    next_game = drop_empty(
        {
            "date": friendly_date(row.get("gamedatenext"), time=False),
            "start": row.get("starttimenext"),
            "opponent": row.get("opponentnamenext"),
            "home_away": row.get("homeawaynext"),
            "location": row.get("locationnext"),
        }
    )
    return drop_empty(
        {
            "section_id": row.get("sectionid"),
            "name": row.get("sectionidentifier"),
            "leader": _person(row.get("groupownername")),
            "leader_email": row.get("groupowneremail"),
            "term": row.get("currentterm"),
            "building": row.get("buildingname"),
            "room": row.get("roomnumber") or row.get("room"),
            "about": clip(strip_html(about), 300),
            "next_game": next_game,
        }
    )


# Blackbaud content type ids, from GroupPossibleContentGet.
CONTENT_KINDS: dict[int, str] = {
    2: "link",
    3: "download",
    5: "event",
    6: "news",
    10: "announcement",
    31: "photo",
    58: "assignment",
    78: "syllabus",
    80: "expectation",
    111: "signup",
    165: "audio",
    167: "video",
    250: "text",
    386: "topic",
}


def feed_kind(item: dict[str, Any]) -> str:
    kind = item.get("content_type")
    return CONTENT_KINDS.get(kind, f"type {kind}")


def compact_feed_item(item: dict[str, Any]) -> dict[str, Any]:
    # "Spanish 3 - 3 $^<section> $^<association> $^<assignment index id>"
    where, *ids = str(item.get("content_locations") or "").split(" $^")
    headline, short, long = (
        item.get("headline_filename_url"),
        item.get("content_short_description"),
        item.get("content_long_description"),
    )
    kind = feed_kind(item)
    return drop_empty(
        {
            "date": friendly_date(item.get("publish_date"), time=False),
            "kind": kind,
            "title": clean_text(headline or short or ""),
            "text": clip(strip_html(long or (short if headline else None)), 400),
            "from": item.get("user_name"),
            "where": where.strip("* "),
            "assignment_index_id": (
                int(ids[2])
                if kind == "assignment" and len(ids) > 2 and ids[2].isdigit()
                else None
            ),
        }
    )


def compact_note(row: dict[str, Any]) -> dict[str, Any]:
    return drop_empty(
        {
            "date": friendly_date(row.get("CreatedDate")),
            "type": row.get("CommentType"),
            "from": row.get("AuthorName"),
            "subject": row.get("SubjectLine"),
            "text": strip_html(row.get("Comment")),
            "unread": row.get("Viewed") is False,
        }
    )


def compact_infraction(row: dict[str, Any]) -> dict[str, Any]:
    """What the site's own Conduct page shows a student, and nothing else."""
    return drop_empty(
        {
            "date": friendly_date(row.get("OccurredOnDatetime")),
            "type": row.get("InfractionType"),
            "points": row.get("Points"),
            "description": strip_html(row.get("ExternalDescription")),
            "consequence": strip_html(row.get("Consequence")),
        }
    )


def compact_calendar(parent: dict[str, Any]) -> dict[str, Any]:
    return {
        "calendar": parent.get("Calendar"),
        "selected": bool(parent.get("Selected")),
        "filters": [
            {
                "calendar_id": child.get("CalendarId"),
                "name": clean_text(child.get("FilterName") or ""),
                "selected": bool(child.get("Selected")),
            }
            for child in parent.get("Filters") or []
        ],
    }


def compact_classmate(row: dict[str, Any]) -> dict[str, Any]:
    """Roster rows also carry home towns, phones and health fields: left out."""
    name = clean_text(row.get("name") or row.get("formatted_name") or "")
    return drop_empty(
        {
            "name": name,
            "email": row.get("email"),
            "grad_year": row.get("gradYear"),
            "role": "teacher" if row.get("teacherType") else "student",
        }
    )
