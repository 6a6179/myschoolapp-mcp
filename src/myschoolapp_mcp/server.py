"""MCP server exposing myschoolapp.com via the MCP Python SDK.

Endpoints were mapped by capturing live network traffic from a logged-in
student session on Tabor Academy's myschoolapp deployment. They follow the
standard Blackbaud onMSA SPA conventions and should work on any school's
instance, though some IDs (categoryId, durationId, directoryId) are
school-specific.

This module only registers tools. Parsing lives in formatting.py, grade math
in grades.py, class pages in pages.py, files in files.py.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from . import __version__, files, grades, pages
from .calendar_tools import fetch_calendar_events
from .client import MyschoolappClient, load_env_file
from .concurrency import parallel
from .errors import SessionError, UserError
from .formatting import (
    ASSIGNMENT_BUCKETS,
    CONTENT_KINDS,
    DEFAULT_ASSIGNMENT_BUCKETS,
    absence,
    assignment_field,
    clean_schedule_item,
    clean_text,
    compact_assignment,
    compact_calendar,
    compact_class,
    compact_directory_entry,
    compact_feed_item,
    compact_group,
    compact_infraction,
    compact_note,
    compact_schedule_row,
    day_note,
    drop_empty,
    due_bucket,
    excuse_names,
    feed_kind,
    fmt_pct,
    format_range,
    friendly_date,
    mdy,
    or_none,
    parse_api_datetime,
    parse_assignment_date,
    status_label,
    strip_html,
    to_float,
)
from .responses import rows_of, succeeded, try_get

_ENV_PATH = load_env_file()

_INSTRUCTIONS = """\
A student's own data from their school's myschoolapp (Blackbaud) site.
Dates in results carry the weekday and are in the school's timezone; the
assignment tools also say what `today` is there.

- What's due: assignments. Anything missing: missing_assignments. Search or a
  custom date range: assignments_in_range.
- One item in depth: assignment_detail, then download_file for its attachments.
- Grades: gradebook. Why a grade is what it is: grade_breakdown. "What do I need
  on the exam" or "what if I get a 90": grade_projection; don't do that
  arithmetic yourself. Scores and comments on past work: recent_grades. Past
  years: report_card.
- Study guides, notes and files a teacher posted: class_page, then topic.
- A day or a week of classes: schedule.

The tools only read, apart from saving files on this computer. api_request can
write, but only if the server's owner turned that on.
"""

mcp = MCPServer("myschoolapp", version=__version__, instructions=_INSTRUCTIONS)
_client: MyschoolappClient | None = None
_client_lock = threading.Lock()

# Results are plain dicts, so an output schema would say nothing and structured
# content would only repeat the text block.
_read_tool = mcp.tool(
    annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    structured_output=False,
)
_local_write_tool = mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=True,
    ),
    structured_output=False,
)


def _get_client() -> MyschoolappClient:
    global _client
    with _client_lock:
        if _client is None:
            _client = MyschoolappClient()
            _install_refresh_hook(_client)
        return _client


def _auto_refresh_enabled() -> bool:
    return os.environ.get("MSA_AUTO_REFRESH", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _install_refresh_hook(client: MyschoolappClient) -> None:
    """Let the client re-login once on an expired session, if opted in.

    MSA_AUTO_REFRESH=true plus MSA_BROWSER or SCHOOL_EMAIL/SCHOOL_PASS are
    required; the hook runs the same flow as cookie_refresh, on the calling
    thread (tools are sync and the SDK already offloads them).
    """
    if not _auto_refresh_enabled():
        return
    if not (
        os.environ.get("MSA_BROWSER")
        or (os.environ.get("SCHOOL_EMAIL") and os.environ.get("SCHOOL_PASS"))
    ):
        return

    def hook() -> dict[str, str]:
        from .auth import refresh_cookie
        from .client import _load_cookies_from_file

        return _load_cookies_from_file(refresh_cookie())

    client.refresh_hook = hook


def _drop_client() -> None:
    global _client
    with _client_lock:
        if _client is not None:
            with contextlib.suppress(Exception):
                _client.close()
            _client = None


def _student_id() -> str:
    sid = os.environ.get("MSA_STUDENT_ID")
    if not sid:
        raise SessionError(
            "Set MSA_STUDENT_ID to your numeric persona user id. Find it in "
            "any /api/user/profiletabs?showuserid=... request in DevTools."
        )
    return sid


def _persona_id() -> str:
    return os.environ.get("MSA_PERSONA_ID", "2")  # 2 = student


def _school_timezone() -> ZoneInfo:
    name = os.environ.get("MSA_TIMEZONE", "UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise UserError(
            f"Invalid MSA_TIMEZONE {name!r}. Use an available IANA timezone "
            "such as 'America/New_York' or 'UTC' (default)."
        ) from None


def _today() -> date:
    return datetime.now(_school_timezone()).date()


def _school_year() -> str:
    sy = os.environ.get("MSA_SCHOOL_YEAR")
    if sy:
        return sy
    today = _today()
    if today.month >= 7:
        return f"{today.year} - {today.year + 1}"
    return f"{today.year - 1} - {today.year}"


# ---------------------------------------------------------------------------
# Shared request helpers
# ---------------------------------------------------------------------------


def _ok(body: Any, **extra: Any) -> dict[str, Any]:
    return {"status": 200, **extra, "body": body}


def _failure(response: dict[str, Any]) -> str:
    """One line on why a request failed, for a note."""
    if response.get("auth_expired"):
        return "session expired, run cookie_refresh"
    if response.get("access_denied"):
        return "not allowed by the school"
    error = response.get("error")
    return error if isinstance(error, str) else f"status {response.get('status')}"


def _day(d: date) -> str:
    return f"{d:%a} {d.isoformat()}"  # Same format as friendly_date.


def _parse_date(value: str | None, default: date) -> date:
    if not value:
        return default
    mdy(value)  # raises the usual message on a malformed date
    return date.fromisoformat(value.strip())


# ---------------------------------------------------------------------------
# Core
# ---------------------------------------------------------------------------


@_read_tool
def whoami() -> dict[str, Any]:
    """Who the session belongs to, and whether it works.

    Returns name, email, grade level, advisor, dorm, and which profile tabs
    the school shows this account. On `auth_expired`, run `cookie_refresh`.
    """
    client = _get_client()
    # Asked first and alone: it is refused when logged out, which triggers the
    # automatic login. The context endpoint just answers with an empty user.
    tabs = client.request(
        "GET",
        "/api/user/profiletabs",
        params={"showuserid": _student_id(), "personaId": _persona_id()},
    )
    if not succeeded(tabs):
        return tabs
    context, levels = parallel(
        lambda: client.request("GET", "/api/webapp/context"),
        school_years,
    )
    body = context.get("body")
    user = body.get("UserInfo") if isinstance(body, dict) else None
    user = user if isinstance(user, dict) else {}
    now = next((g for g in rows_of(levels) or [] if g.get("current")), {})
    name = user.get("NickName") or user.get("FirstName") or ""
    return _ok(
        drop_empty(
            {
                "name": f"{name} {user.get('LastName') or ''}".strip(),
                "email": user.get("Email"),
                "user_id": user.get("UserId"),
                "grade": now.get("grade"),
                "grad_year": (user.get("StudentInfo") or {}).get("GradYear"),
                "school_year": now.get("school_year"),
                "advisor": now.get("advisor"),
                "dorm": now.get("dorm"),
                "visible_tabs": [
                    t.get("Key") for t in rows_of(tabs) or [] if t.get("Value")
                ],
            }
        )
    )


@_read_tool
def config() -> dict[str, Any]:
    """Show resolved config (school, student, persona, school year, timezone)."""
    client = _get_client()
    return {
        "version": __version__,
        "subdomain": client.subdomain or "",
        "student_id": os.environ.get("MSA_STUDENT_ID")
        or "(unset — set MSA_STUDENT_ID; most tools will fail without it)",
        "persona_id": _persona_id(),
        "school_year": _school_year(),
        "timezone": _school_timezone().key,
        "today": _day(_today()),
        "env_file": str(_ENV_PATH) if _ENV_PATH else None,
        "download_dir": str(files.download_dir()),
        "auto_refresh": client.refresh_hook is not None,
        "api_request_writes": _api_writes_allowed(),
    }


@_local_write_tool
async def cookie_refresh() -> dict[str, Any]:
    """Refresh the session cookie.

    With MSA_BROWSER set, copies the session from that signed-in browser and
    never handles a password. If the browser is signed out, the error says so
    and a person has to sign in there; MFA is fine.

    Otherwise drives a fresh Microsoft OAuth login using SCHOOL_EMAIL /
    SCHOOL_PASS from the environment. That flow requires playwright's own
    chromium and does not work on 2FA / MFA accounts. On a server with a new
    IP, Microsoft may demand additional verification and it will fail; in that
    case, refresh on a trusted machine and copy the cookie file over.

    Either way it writes the new cookie to MSA_COOKIES_FILE (or the default
    ~/.myschoolapp-mcp/cookie.txt), then replaces the cached HTTP client using
    that file even when MSA_COOKIE is set. A failed refresh keeps the existing
    client; environment defaults remain unchanged.

    Use this when other tools start returning HTML or 401/403 — i.e. when
    the cookie has expired. Takes roughly 10-30 seconds.
    """
    global _client
    from .auth import refresh_cookie
    from .client import _load_cookies_from_file

    # refresh_cookie() uses Playwright's sync API, which cannot run inside
    # the asyncio event loop the MCP server runs us in. Offload to a worker
    # thread.
    path = await asyncio.to_thread(refresh_cookie)
    fresh_client = MyschoolappClient(cookies=_load_cookies_from_file(path))
    _install_refresh_hook(fresh_client)
    with _client_lock:
        previous_client = _client
        _client = fresh_client
        if previous_client is not None:
            with contextlib.suppress(Exception):
                previous_client.close()
    return {"ok": True, "cookie_path": str(path)}


# ---------------------------------------------------------------------------
# Assignments
# ---------------------------------------------------------------------------

_LIST_PATH = "/api/DataDirect/AssignmentCenterAssignments/"

# What the endpoint's `filter` codes select, checked against live date ranges.
# 0 in particular is NOT "everything": it leaves out work that is due in the
# range but was assigned before it.
_MATCH_FILTERS = {"due": 1, "assigned": 0, "active": 2}
_FLAGGED_FILTER = 3  # missing or overdue; ignores the date range

# Long enough for the "AI Key" line teachers put under the instructions.
_DESCRIPTION_CHARS = 500


def _list_assignments(
    client: MyschoolappClient,
    filter_code: int,
    start: date,
    end: date,
    status_list: str = "",
    section_list: str = "",
) -> dict[str, Any]:
    return client.request(
        "GET",
        _LIST_PATH,
        params={
            "format": "json",
            "filter": filter_code,
            "dateStart": mdy(start.isoformat()),
            "dateEnd": mdy(end.isoformat()),
            "persona": _persona_id(),
            "statusList": status_list,
            "sectionList": section_list,
        },
    )


def _flagged_assignments(client: MyschoolappClient, today: date) -> dict[str, Any]:
    """Missing/overdue work, however old. Failures come back as a result."""
    try:
        return _list_assignments(
            client, _FLAGGED_FILTER, today - timedelta(days=180), today
        )
    except RuntimeError as e:
        return {"error": True, "status": None, "message": str(e)}


def _due_order(item: dict[str, Any]) -> datetime:
    return parse_api_datetime(assignment_field(item, "due")) or datetime.max


@_read_tool
def assignments(
    display_by_due_date: bool = True,
    buckets: str = "",
    full: bool = False,
    days_ahead: int = 60,
    with_points: bool = True,
    descriptions: bool = True,
) -> dict[str, Any]:
    """What's due, what's missing, what was due lately, grouped by due date.

    Buckets: Missing, Overdue, DueToday, DueTomorrow, DueThisWeek, DueNextWeek,
    DueAfterNextWeek, PastThisWeek, PastLastWeek, PastBeforeLastWeek. Weeks run
    Monday-Sunday. PastBeforeLastWeek is off by default because it can hold
    hundreds of items; asking for it looks ~6 months back. Work the school
    flagged missing/overdue is listed only there, not under its date too.
    Empty buckets are left out; `counts` shows them as 0.

    Each item: assignment_index_id (pass to `assignment_detail`), section_id,
    class, title, type, assigned, due, status (To do / In progress / Completed
    / Overdue / Graded; "Completed" is often just the student's own checkmark),
    max_points, points_earned once graded, the start of the teacher's
    description, and these only when true: missing, late, incomplete, major,
    extra_credit, has_grade, drop_box (submitted online), attachments (get
    them through `assignment_detail`).

    Args:
        display_by_due_date: False = group by class name instead (without
            Missing/Overdue).
        buckets: Comma-separated bucket names. Empty = all but
            PastBeforeLastWeek; "all" = every bucket. With
            display_by_due_date=False this only controls how far back to look.
        full: True = the raw endpoint responses.
        days_ahead: How far forward to look (1-365, default 60).
        with_points: False = skip the per-class gradebook lookups.
        descriptions: False = titles only.
    """
    if not 1 <= days_ahead <= 365:
        raise UserError("days_ahead must be between 1 and 365.")
    if not buckets:
        wanted = set(DEFAULT_ASSIGNMENT_BUCKETS)
    elif buckets.strip().lower() == "all":
        wanted = set(ASSIGNMENT_BUCKETS)
    else:
        wanted = {b.strip() for b in buckets.split(",") if b.strip()}
        unknown = wanted - set(ASSIGNMENT_BUCKETS)
        if unknown:
            raise UserError(
                f"Unknown bucket(s) {sorted(unknown)}. "
                f"Valid: {', '.join(ASSIGNMENT_BUCKETS)} (or 'all')."
            )

    client = _get_client()
    today = _today()
    start = today - timedelta(days=180 if "PastBeforeLastWeek" in wanted else 21)
    end = today + timedelta(days=days_ahead)
    flagged: dict[str, Any] | None = None
    if full or display_by_due_date:
        resp, flagged = parallel(
            lambda: _list_assignments(client, _MATCH_FILTERS["due"], start, end),
            lambda: _flagged_assignments(client, today),
        )
    else:
        resp = _list_assignments(client, _MATCH_FILTERS["due"], start, end)

    if full:
        return {"range": resp, "missing_overdue": flagged}
    # Never dress an error up as an empty assignment list.
    if resp.get("error") or not isinstance(resp.get("body"), list):
        return resp

    items = sorted(resp["body"], key=_due_order)
    notes: list[str] = []
    grouped: dict[str, list[dict[str, Any]]] = {}
    if display_by_due_date:
        assert flagged is not None
        flagged_items = flagged.get("body")
        if flagged.get("error") or not isinstance(flagged_items, list):
            notes.append(
                "missing/overdue fetch failed "
                f"({flagged.get('message') or _failure(flagged)}); "
                "Missing/Overdue buckets may be incomplete"
            )
            flagged_items = []
        flagged_ids = {
            assignment_field(i, "assignment_index_id") for i in flagged_items
        } - {None}
        grouped = {name: [] for name in ASSIGNMENT_BUCKETS}
        for item in sorted(flagged_items, key=_due_order):
            name = "Missing" if assignment_field(item, "missing") else "Overdue"
            grouped[name].append(item)
        for item in items:
            if assignment_field(item, "assignment_index_id") in flagged_ids:
                continue  # listed under Missing/Overdue instead
            due = parse_assignment_date(assignment_field(item, "due"))
            name = due_bucket(due, today) if due else "NoDueDate"
            grouped.setdefault(name, []).append(item)
        grouped = {
            name: rows
            for name, rows in grouped.items()
            if name in wanted or name == "NoDueDate"
        }
    else:
        for item in items:
            key = clean_text(str(assignment_field(item, "class") or "Unknown class"))
            grouped.setdefault(key, []).append(item)

    shown = [item for rows in grouped.values() for item in rows]
    points: dict[str, dict[str, Any]] = {}
    if with_points:
        points, note = _gradebook_points(client, shown)
        if note:
            notes.append(note)

    def row(name: str, item: dict[str, Any]) -> dict[str, Any]:
        chars = _DESCRIPTION_CHARS if descriptions and "Past" not in name else 0
        return _assignment_row(item, points, chars)

    out: dict[str, Any] = {
        "status": resp.get("status"),
        "today": _day(today),
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "counts": {name: len(rows) for name, rows in grouped.items()},
        "buckets": {
            name: [row(name, item) for item in rows]
            for name, rows in grouped.items()
            if rows
        },
    }
    if notes:
        out["note"] = "; ".join(notes)
    return out


def _assignment_row(
    item: dict[str, Any], points: dict[str, dict[str, Any]], description_chars: int
) -> dict[str, Any]:
    row = compact_assignment(item, description_chars)
    return row | points.get(str(row.get("assignment_index_id")), {})


def _gradebook_points(
    client: MyschoolappClient, items: list[dict[str, Any]]
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """{assignment index id: {max_points, points_earned?}} for these items.

    The list endpoint has no point values; the gradebook has them for every
    assignment in a (section, marking period), so one request per pair covers
    all rows. Also returns a note naming classes whose gradebook failed.
    """
    pairs: dict[tuple[Any, Any], str] = {}
    for item in items:
        section = assignment_field(item, "section_id")
        period = item.get("marking_period_id")
        # No marking period = not in a gradebook (ungraded block); skip.
        if section is not None and period is not None:
            name = str(assignment_field(item, "class") or section)
            pairs.setdefault((section, period), name)

    student_id = _student_id() if pairs else ""
    points: dict[str, dict[str, Any]] = {}
    failed: set[str] = set()
    for name, response in zip(
        pairs.values(), _hydrate_all(client, list(pairs), student_id), strict=True
    ):
        body = response.get("body")
        if not succeeded(response) or not isinstance(body, dict):
            failed.add(name)
            continue
        for item in grades.read_book(body, student_id).items:
            points[str(item.index_id)] = {
                k: v
                for k, v in (
                    ("max_points", item.max_points),
                    ("points_earned", item.earned),
                )
                if v is not None
            }
    note = f"points unavailable for: {', '.join(sorted(failed))}" if failed else None
    return points, note


@_read_tool
def assignments_in_range(
    date_start: str | None = None,
    date_end: str | None = None,
    match: str = "due",
    query: str = "",
    section_list: str = "",
    status_list: str = "",
    with_points: bool = True,
    descriptions: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """Search assignments, or list them for any date range, sorted by due date.

    Use `assignments()` for "what's due"; use this to find a particular one
    ("the FDR essay") or to look at a past stretch. Rows look the same as in
    `assignments`. Previous school years are not kept by the school.

    Args:
        date_start: YYYY-MM-DD. Default today; with a query, the start of the
            school year.
        date_end: YYYY-MM-DD. Default 30 days after today; with a query, 180.
        match: Which date must fall in the range: "due" (default), "assigned",
            or "active" (open at any point in it).
        query: Only items whose title, class, type or description contain this.
        section_list: Comma-separated section ids.
        status_list: Comma-separated codes: -1 to do, 0 in progress,
            1 completed, 2 overdue, 4 graded.
        with_points: False = skip the per-class gradebook lookups.
        descriptions: True = include the start of each description.
        full: True = the raw endpoint response (~2 KB per item).
    """
    if match not in _MATCH_FILTERS:
        raise UserError(f"Unknown match {match!r}. Valid: {', '.join(_MATCH_FILTERS)}.")
    client = _get_client()
    today = _today()
    start = _parse_date(date_start, _year_start(today) if query else today)
    end = _parse_date(date_end, today + timedelta(days=180 if query else 30))
    resp = _list_assignments(
        client, _MATCH_FILTERS[match], start, end, status_list, section_list
    )
    if full or resp.get("error") or not isinstance(resp.get("body"), list):
        return resp

    items = sorted(resp["body"], key=_due_order)
    if query:
        wanted = query.casefold()
        items = [i for i in items if wanted in _search_text(i)]
    points, note = _gradebook_points(client, items) if with_points else ({}, None)
    chars = _DESCRIPTION_CHARS if descriptions else 0
    out = _ok(
        [_assignment_row(i, points, chars) for i in items],
        today=_day(today),
        window={"start": start.isoformat(), "end": end.isoformat(), "match": match},
        count=len(items),
    )
    if note:
        out["note"] = note
    return out


def _search_text(item: dict[str, Any]) -> str:
    parts = [assignment_field(item, f) for f in ("title", "class", "type")]
    parts.append(strip_html(item.get("long_description")))
    return " ".join(clean_text(str(p)) for p in parts if p).casefold()


def _year_start(today: date) -> date:
    return date(today.year if today.month >= 7 else today.year - 1, 8, 1)


@_read_tool
def missing_assignments() -> dict[str, Any]:
    """Everything the school currently flags as missing or overdue."""
    client = _get_client()
    resp = _list_assignments(
        client, _FLAGGED_FILTER, _today() - timedelta(days=180), _today()
    )
    if resp.get("error") or not isinstance(resp.get("body"), list):
        return resp
    items = sorted(resp["body"], key=_due_order)
    points, note = _gradebook_points(client, items)
    rows = [_assignment_row(i, points, _DESCRIPTION_CHARS) for i in items]
    out = _ok(rows, count=len(rows))
    if note:
        out["note"] = note
    return out


def _absolute_url(client: MyschoolappClient, url: Any) -> str | None:
    if not isinstance(url, str) or not url:
        return None
    if urlsplit(url).scheme:
        return url
    return urljoin(f"{client.base_url}/", url)


def _submission_method(body: dict[str, Any]) -> str | None:
    if body.get("DropboxInd"):
        return "dropbox"
    if body.get("AssessmentInd"):
        return "assessment"
    if body.get("DiscussionInd"):
        return "discussion"
    if body.get("OnPaperSubmission"):
        return "on_paper"
    return None


def _clean_resource(client: MyschoolappClient, item: dict[str, Any]) -> dict[str, Any]:
    """Compact a DownloadItems / LinkItems entry to {name, url}."""
    return {
        "name": item.get("FriendlyFileName")
        or item.get("ShortDescription")
        or item.get("Url"),
        "url": _absolute_url(client, item.get("DownloadUrl") or item.get("Url")),
    }


def _clean_submission(client: MyschoolappClient, s: dict[str, Any]) -> dict[str, Any]:
    name = s.get("FileName")
    return drop_empty(
        {
            "name": name,
            "submitted_at": friendly_date(s.get("LastSubmitDate")),
            # Work typed into the page has a link too, but no file behind it.
            "url": _absolute_url(client, s.get("DownloadUrl")) if name else None,
            "google_url": s.get("GoogleExternalUrl"),
            "text": strip_html(s.get("Detail")),
        }
    )


@_read_tool
def assignment_detail(
    assignment_index_id: int | str,
    include_rubric: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """One assignment in full: description, attachments, submission, score.

    Returns title, class, type, assigned, due, status, max_points, the whole
    description, `submission` (method, submitted, files), `resources`
    (downloads: save one with `download_file`; links), and once graded
    points_earned and the teacher's comment. Fields that are false or empty
    are left out.

    Args:
        assignment_index_id: From any assignment list, or the number at the
            end of the assignment's URL. Not the global assignment_id.
        include_rubric: Also return the rubric, and once graded the level and
            points for each criterion.
        full: True = the raw endpoint responses.
    """
    client = _get_client()
    aid = str(assignment_index_id)
    detail = client.request(
        "GET",
        "/api/assignment2/UserAssignmentDetailsGetAllStudentData",
        params={
            "assignmentIndexId": aid,
            "studentUserId": _student_id(),
            "personaId": _persona_id(),
        },
    )
    body = detail.get("body")
    if not succeeded(detail) or not isinstance(body, dict):
        return {"detail": detail}

    rubric = (
        _fetch_rubric(client, body.get("RubricId"), aid) if include_rubric else None
    )
    if full:
        out: dict[str, Any] = {"detail": detail}
        if rubric:
            out["rubric"], out["rubric_results"] = rubric
        return out

    out = {"assignment": _compact_detail(client, body, aid)}
    if rubric:
        out["rubric"] = _compact_rubric(*rubric)
    return out


def _compact_detail(
    client: MyschoolappClient, body: dict[str, Any], aid: str
) -> dict[str, Any]:
    grade = body.get("AssignmentGrade") or {}
    # The endpoint sends scores and comments the teacher has not published.
    score_shown = body.get("PublishGradebookGrade") is not False
    comment_shown = body.get("PublishGradebookComment") is not False
    method = _submission_method(body)
    submitted = [
        _clean_submission(client, s) for s in body.get("SubmissionResults") or []
    ]
    submission: dict[str, Any] = {}
    if method or submitted:
        submission = {
            "method": method,
            "submitted": bool(submitted),
            **drop_empty(
                {
                    "submitted_at": friendly_date(grade.get("LastSubmitDate")),
                    "max_files": body.get("DropboxNumFiles"),
                    "can_resubmit": bool(body.get("CanResubmit")),
                    "files": submitted,
                }
            ),
        }
    return drop_empty(
        {
            "assignment_index_id": body.get("AssignmentIndexId") or int(aid),
            "section_id": body.get("SectionId"),
            "url": (
                f"{client.base_url}/lms-assignment/assignment/"
                f"assignment-student-view/{aid}"
            ),
            "title": clean_text(body.get("ShortDescription") or ""),
            "class": body.get("GroupName"),
            "type": body.get("AssignmentType"),
            "assigned": friendly_date(body.get("AssignmentDate")),
            "due": friendly_date(body.get("DueDate") or grade.get("DateDue")),
            "past_due": bool(body.get("PastDue")),
            "status": status_label(grade.get("AssignmentStatusType")),
            "max_points": body.get("MaxPoints"),
            # or_none, not `or`: a real 0 score must survive.
            "points_earned": (
                to_float(or_none(grade.get("GradebookGrade"))) if score_shown else None
            ),
            "comment": strip_html(grade.get("GradedComment"))
            if comment_shown
            else None,
            "not_in_grade": body.get("IncCumGrade") is False,
            "extra_credit": bool(body.get("ExtraCredit")),
            "late": bool(grade.get("Late")),
            "missing": bool(grade.get("Missing")),
            "exempt": bool(grade.get("Exempt")),
            "incomplete": bool(grade.get("Incomplete")),
            "description": strip_html(body.get("LongDescription")),
            "submission": submission,
            "resources": drop_empty(
                {
                    "downloads": [
                        _clean_resource(client, d)
                        for d in body.get("DownloadItems") or []
                    ],
                    "links": [
                        _clean_resource(client, d) for d in body.get("LinkItems") or []
                    ],
                }
            ),
        }
    )


def _fetch_rubric(
    client: MyschoolappClient, rubric_id: Any, aid: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(definition, this student's results) responses; None without a rubric."""
    try:
        rubric_id = int(rubric_id)
    except (TypeError, ValueError):
        return None
    if rubric_id <= 0:
        return None
    definition, results = parallel(
        lambda: try_get(client, "/api/Rubric/AssignmentRubric/", {"id": rubric_id}),
        lambda: try_get(
            client,
            "/api/Rubric/RubricResultsGet/",
            {"assignmentIndexId": aid, "studentId": _student_id()},
        ),
    )
    return definition, results


def _compact_rubric(
    definition: dict[str, Any], results: dict[str, Any]
) -> dict[str, Any]:
    body = definition.get("body")
    if not succeeded(definition) or not isinstance(body, dict):
        return {"error": f"rubric unavailable: {_failure(definition)}"}

    def ordered(rows: Any) -> list[dict[str, Any]]:
        return sorted(rows or [], key=lambda x: x.get("SortOrder") or 0)

    out: dict[str, Any] = {"name": body.get("Name")}
    if about := strip_html(body.get("Description")):
        out["description"] = about

    scored = rows_of(results)
    if scored is None:
        out["results_error"] = f"scores unavailable: {_failure(results)}"
    by_criterion = {r.get("SkillId"): r for r in scored or []}
    out["criteria"] = []
    for skill in ordered(body.get("Skills")):
        levels = ordered(skill.get("Levels"))
        # Results name the criterion and the level by id only.
        result = by_criterion.get(skill.get("Id")) or {}
        level = next((v for v in levels if v.get("Id") == result.get("LevelId")), {})
        out["criteria"].append(
            drop_empty(
                {
                    "name": skill.get("Name"),
                    "description": strip_html(skill.get("Description")),
                    "points_earned": to_float(result.get("Points")),
                    "level_earned": level.get("Name"),
                    "comment": strip_html(result.get("Comment")),
                    "levels": [
                        drop_empty(
                            {
                                "name": v.get("Name"),
                                "description": strip_html(v.get("Description")),
                                "points": format_range(
                                    v.get("Points"), v.get("PointsTo")
                                ),
                            }
                        )
                        for v in levels
                    ],
                }
            )
        )
    return out


@_local_write_tool
def download_file(url: str, filename: str | None = None) -> dict[str, Any]:
    """Save a file from the school's site to this computer; returns its path.

    Works for the download URLs in `assignment_detail`, `class_page` and
    `topic`. Files go to ~/.myschoolapp-mcp/downloads (or MSA_DOWNLOAD_DIR);
    an existing different file is never overwritten. Links to other sites
    (Google, SharePoint, YouTube) need a browser instead.

    Args:
        url: The file's URL on the school's own host.
        filename: Name to save it under. Default: the server's name for it.
    """
    return {"status": 200, **files.download(_get_client(), url, filename)}


# ---------------------------------------------------------------------------
# Schedule and attendance
# ---------------------------------------------------------------------------

_MAX_DAYS = 31


def _day_schedule(client: MyschoolappClient, day: date) -> dict[str, Any]:
    return client.request(
        "GET",
        "/api/schedule/MyDayCalendarStudentList/",
        params={"scheduleDate": mdy(day.isoformat()), "personaId": _persona_id()},
    )


def _schedule_range(
    client: MyschoolappClient, first: date, last: date
) -> dict[str, Any]:
    """Every scheduled block from first to last, in one request."""

    def noon(d: date) -> int:
        # The endpoint turns timestamps into school-local dates. Noon UTC falls
        # on the same date in every US timezone; midnight would be a day early.
        return int(
            datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc).timestamp()
        )

    return try_get(
        client,
        "/api/DataDirect/ScheduleList/",
        {
            "format": "json",
            "viewerId": _student_id(),
            "personaId": _persona_id(),
            "viewerPersonaId": _persona_id(),
            "start": noon(first),
            "end": noon(last),
        },
        "Schedule",
    )


def _by_day(rows: list[dict[str, Any]]) -> dict[date, dict[str, list[Any]]]:
    timed = [(t, r) for r in rows if (t := parse_api_datetime(r.get("start")))]
    days: dict[date, dict[str, list[Any]]] = {}
    for start, row in sorted(timed, key=lambda pair: pair[0]):
        day = days.setdefault(start.date(), {"notes": [], "items": []})
        if row.get("allDay"):
            day["notes"].append(day_note(row))
        else:
            day["items"].append(compact_schedule_row(row))
    return days


@_read_tool
def schedule(
    on_date: str | None = None, days: int = 1, full: bool = False
) -> dict[str, Any]:
    """Classes, practices and games for one day, or for up to 31 days.

    One day: items with class, block, start, end, room, building, teacher,
    teacher_email, section_id, attendance once taken, and for games opponent /
    home_away / canceled / rescheduled. Also `notes` (what kind of day it is,
    e.g. "Midterm Exams") and the day's `announcement`. If nothing is
    scheduled, `next_school_day` says when classes are back.

    Several days: the same grouped by date, without attendance, buildings and
    emails. Days with nothing on them are left out.

    Args:
        on_date: First day, YYYY-MM-DD. Default today.
        days: How many days (1-31).
        full: True = the raw one-day endpoint response.
    """
    if not 1 <= days <= _MAX_DAYS:
        raise UserError(f"days must be between 1 and {_MAX_DAYS}.")
    client = _get_client()
    first = _parse_date(on_date, _today())
    if full:
        return _day_schedule(client, first)
    if days == 1:
        return _one_day(client, first)

    last = first + timedelta(days=days - 1)
    resp = _schedule_range(client, first, last)
    rows = rows_of(resp)
    if rows is None:
        return resp
    body = [
        {"date": _day(d), **{k: v for k, v in day.items() if v}}
        for d, day in _by_day(rows).items()
        if first <= d <= last
    ]
    out = _ok(body, today=_day(_today()))
    if not body:
        out["note"] = f"Nothing is scheduled from {_day(first)} to {_day(last)}."
    return out


def _one_day(client: MyschoolappClient, day: date) -> dict[str, Any]:
    resp, around, announced = parallel(
        lambda: _day_schedule(client, day),
        lambda: _schedule_range(client, day, day),
        lambda: try_get(
            client,
            "/api/schedule/ScheduleCurrentDayAnnouncmentParentStudent/",
            {
                "mydayDate": mdy(day.isoformat()),
                "viewerId": _student_id(),
                "viewerPersonaId": _persona_id(),
            },
        ),
    )
    items = rows_of(resp)
    if items is None:
        return resp
    out = _ok([clean_schedule_item(i) for i in items], date=_day(day))
    if notes := _by_day(rows_of(around) or []).get(day, {}).get("notes"):
        out["notes"] = notes
    texts = [strip_html(r.get("Announcement")) for r in rows_of(announced) or []]
    announcement = "\n".join(t for t in texts if t)
    if announcement and announcement not in (notes or []):
        out["announcement"] = announcement
    if not items:
        out["note"] = "Nothing is scheduled this day."
        ahead = _by_day(
            rows_of(_schedule_range(client, day, day + timedelta(days=60))) or []
        )
        upcoming = next((d for d, v in ahead.items() if d > day and v["items"]), None)
        if upcoming:
            out["next_school_day"] = _day(upcoming)
    return out


@_read_tool
def attendance(school_year: str | None = None, details: bool = False) -> dict[str, Any]:
    """Absences and tardies: totals per category, and each one with details.

    Args:
        school_year: Label from `school_years()`. Default the current year.
        details: True = also list every mark with its date, class, status and
            reason. This reads each past school day, so it takes a few seconds.
    """
    client = _get_client()
    year = school_year or _school_year()
    resp = client.request(
        "GET",
        "/api/datadirect/ParentStudentUserAttendance/",
        params={
            "userId": _student_id(),
            "personaId": _persona_id(),
            "schoolYearLabel": year,
        },
    )
    rows = rows_of(resp)
    if rows is None:
        return resp
    totals = {r.get("category_description"): r.get("excuse_count") for r in rows}
    out: dict[str, Any] = {"status": 200, "school_year": year, "totals": totals}
    if details:
        out |= _attendance_marks(client, year, sum(v or 0 for v in totals.values()))
    return out


def _attendance_marks(
    client: MyschoolappClient, year: str, expected: int
) -> dict[str, Any]:
    try:
        start = date(int(year.split("-")[0]), 8, 1)
    except ValueError:
        raise UserError(
            f"Can't read the school year {year!r}. Use a label from school_years()."
        ) from None
    end = min(_today(), date(start.year + 1, 7, 31))
    blocks = rows_of(_schedule_range(client, start, end)) if start <= end else []
    if blocks is None:
        return {"note": "The schedule could not be read, so marks can't be listed."}
    school_days = [d for d, v in _by_day(blocks).items() if v["items"]]

    def read(day: date) -> list[dict[str, Any]] | None:
        try:
            return rows_of(_day_schedule(client, day))
        except SessionError:
            return None

    results = parallel(*(lambda d=d: read(d) for d in school_days))
    items = [item for rows in results for item in rows or []]
    # Teams and clubs show "N/A" even when a mark exists. Its excuse id still
    # tells which, as long as some class shows the same one with a label.
    names = excuse_names(items)
    marks = [m for item in items if (m := absence(item, names))]
    out: dict[str, Any] = {"count": len(marks), "body": marks}
    notes = []
    if unread := sum(rows is None for rows in results):
        notes.append(f"{unread} day(s) could not be read")
    if len(marks) < expected:
        notes.append(
            f"the school counts {expected}, but {expected - len(marks)} of them "
            "do not appear on the daily schedule"
        )
    if notes:
        out["note"] = "; ".join(notes)
    return out


# ---------------------------------------------------------------------------
# Terms and classes
# ---------------------------------------------------------------------------


@_read_tool
def school_years() -> dict[str, Any]:
    """The student's school years: label, grade level, advisor, dorm.

    The labels are what every `school_year` argument expects. The list
    includes past years, the current one, and usually the next.
    """
    resp = _get_client().request("GET", "/api/datadirect/StudentGradeLevelList/")
    rows = rows_of(resp)
    if rows is None:
        return resp
    return _ok(
        [
            drop_empty(
                {
                    "school_year": r.get("SchoolYearLabel"),
                    "grade": r.get("GradeLevel"),
                    "advisor": r.get("AllAdvisors"),
                    "dorm": r.get("AllDorms"),
                    "current": bool(r.get("CurrentInd")),
                }
            )
            for r in rows
        ]
    )


@_read_tool
def student_terms(school_year: str | None = None) -> dict[str, Any]:
    """List the student's terms (durations) for the school year.

    Each row has DurationId + DurationDescription (e.g. "Year Long",
    "Fall Season"), OfferingType (1 = academics, 2 = activities,
    3 = advisory, 4 = dorm, 9 = athletics, 11 = community), and CurrentInd
    (1 = term is currently active). Only needed for a term other than the
    current one: the other tools find the current term themselves.

    Args:
        school_year: Label from `school_years()`. Default the current year.
    """
    return _get_client().request(
        "GET",
        "/api/DataDirect/StudentGroupTermList/",
        params={
            "studentUserId": _student_id(),
            "schoolYearLabel": school_year or _school_year(),
            "personaId": _persona_id(),
        },
    )


def _resolve_duration_id(offering_type: int = 1, school_year: str | None = None) -> int:
    """Pick the current term for an offering type (academics by default)."""
    resp = student_terms(school_year)
    body = rows_of(resp)
    if body is None:
        raise SessionError(
            f"Could not look up the current term ({_failure(resp)}). "
            "Pass duration_id explicitly — see student_terms()."
        )
    current = [
        t
        for t in body
        if isinstance(t, dict)
        and t.get("CurrentInd")
        and t.get("DurationId")
        and t.get("OfferingType") == offering_type
    ]
    if not current:
        raise SessionError(
            f"No currently-active term for OfferingType {offering_type} found. "
            "Pass duration_id explicitly — see student_terms()."
        )
    return int(current[0]["DurationId"])


def _fetch_classes(
    duration_id: int, marking_period_id: str = "", school_year: str | None = None
) -> dict[str, Any]:
    return _get_client().request(
        "GET",
        "/api/datadirect/ParentStudentUserClassesGet",
        params={
            "userId": _student_id(),
            "schoolYearLabel": school_year or _school_year(),
            "memberLevel": 3,
            "persona": _persona_id(),
            "durationList": duration_id,
            "markingPeriodId": marking_period_id,
        },
    )


@_read_tool
def classes(
    duration_id: int = 0,
    marking_period_id: str = "",
    full: bool = False,
    school_year: str | None = None,
) -> dict[str, Any]:
    """The student's classes: section ids, teacher + email, room, current grade.

    Args:
        duration_id: A DurationId from `student_terms()`. 0 = the current term.
        marking_period_id: Optional marking-period filter.
        full: True = the raw response, with HTML course descriptions.
        school_year: Label from `school_years()`. A past year also needs a
            duration_id, since none of its terms is current.
    """
    duration_id = duration_id or _resolve_duration_id(school_year=school_year)
    resp = _fetch_classes(duration_id, marking_period_id, school_year)
    rows = rows_of(resp)
    if full or rows is None:
        return resp
    return _ok([compact_class(c) for c in rows], duration_id=duration_id)


def _pick_class(rows: list[dict[str, Any]], wanted: int | str) -> dict[str, Any]:
    """The one class `wanted` names: a section id, or words from its name.

    Words may be shortened: "comp sci" finds "Advanced Computer Science - 1".
    """
    text = str(wanted).strip().casefold()
    if text.isdigit():
        found = [
            c
            for c in rows
            if text in (str(c.get("leadsectionid")), str(c.get("sectionid")))
        ]
    else:
        found = [
            c
            for c in rows
            if text
            and all(
                any(word.startswith(part) for word in _class_name(c).casefold().split())
                for part in text.split()
            )
        ]
    if len(found) == 1:
        return found[0]
    names = [f"{_class_name(c)} ({c.get('leadsectionid')})" for c in found or rows]
    raise UserError(
        f"{'Several classes match' if found else 'No class matches'} {wanted!r}. "
        f"{'Matches' if found else 'Classes'}: {'; '.join(names) or 'none'}."
    )


def _class_name(c: dict[str, Any]) -> str:
    return clean_text(str(c.get("sectionidentifier") or ""))


def _section_id(wanted: int | str) -> int:
    """A section id from an id or a class name."""
    if str(wanted).strip().isdigit():
        return int(wanted)
    resp = _fetch_classes(_resolve_duration_id())
    rows = rows_of(resp)
    if rows is None:
        raise SessionError(f"Could not list classes ({_failure(resp)}).")
    return int(_pick_class(rows, wanted)["leadsectionid"])


# ---------------------------------------------------------------------------
# Grades
# ---------------------------------------------------------------------------


def _hydrate_section(
    client: MyschoolappClient,
    section_id: Any,
    marking_period_id: Any,
    student_id: Any,
) -> dict[str, Any]:
    """One section's raw gradebook. Failures come back as a result."""
    return try_get(
        client,
        "/api/gradebook/hydrategradebook",
        {
            "sectionId": section_id,
            "markingPeriodId": marking_period_id,
            "sortAssignmentId": "null",
            "sortSkillPk": "null",
            "sortDesc": "null",
            "sortCumulative": "null",
            "studentUserId": student_id,
            "fromProgress": "true",
        },
        "hydrategradebook",
    )


def _hydrate_all(
    client: MyschoolappClient, pairs: list[tuple[Any, Any]], student_id: Any
) -> list[dict[str, Any]]:
    """Gradebooks for (section, marking period) pairs, fetched in parallel."""
    return parallel(
        *(
            lambda section=section, period=period: _hydrate_section(
                client, section, period, student_id
            )
            for section, period in pairs
        )
    )


def _gradebook_error(response: dict[str, Any], student_id: Any) -> str | None:
    """Why a hydrategradebook response is unusable, or None if it's fine."""
    if not succeeded(response) or not isinstance(response.get("body"), dict):
        return f"gradebook unavailable: {_failure(response)}"
    if grades.roster_row(response["body"], student_id) is None:
        return "student not found in gradebook roster"
    return None


def _class_info(c: dict[str, Any]) -> dict[str, Any]:
    return {
        "section_id": c.get("leadsectionid"),
        "class": _class_name(c),
        "teacher": c.get("groupownername"),
        "marking_period": c.get("currentterm"),
        "marking_period_id": c.get("markingperiodid"),
    }


def _with_failures(result: dict[str, Any], rows: list[dict[str, Any]]) -> dict:
    """Flag a multi-class result in which some or all classes failed."""
    failed = [row for row in rows if row.get("error")]
    if failed:
        partial = len(failed) < len(rows)
        # Not an HTTP status from the school: 207 = some classes failed,
        # 502 = all of them did.
        result.update(
            status=207 if partial else 502,
            status_source="synthetic",
            error=f"Could not read the gradebook for {len(failed)} class(es)",
            partial=partial,
        )
    return result


@_read_tool
def gradebook(
    duration_id: int = 0,
    section_ids: list[int] | None = None,
    full: bool = False,
    school_year: str | None = None,
) -> dict[str, Any]:
    """Current grades, one row per class.

    Rows have section_id, class, teacher, marking_period, current_grade and
    current_grade_display, and year_grade once the school publishes one.
    `graded: false` marks blocks without a gradebook (free periods).

    The school closes a year's gradebooks when it ends; for past grades use
    `report_card`.

    Args:
        duration_id: A DurationId from `student_terms()`. 0 = the current term.
        section_ids: Only these classes.
        full: True = also attach each raw gradebook (~30-75 KB per class).
        school_year: Label from `school_years()`.
    """
    client = _get_client()
    student_id = _student_id()
    duration_id = duration_id or _resolve_duration_id(school_year=school_year)
    resp = _fetch_classes(duration_id, school_year=school_year)
    listed = rows_of(resp)
    if listed is None:
        return resp
    if section_ids is not None:
        wanted = {int(s) for s in section_ids}
        listed = [c for c in listed if int(c.get("leadsectionid") or 0) in wanted]

    # Free periods and the like have no marking period: nothing to fetch.
    graded = [c for c in listed if c.get("leadsectionid") and c.get("markingperiodid")]
    responses = _hydrate_all(
        client, [(c["leadsectionid"], c["markingperiodid"]) for c in graded], student_id
    )
    by_class = {id(c): r for c, r in zip(graded, responses, strict=True)}

    out: list[dict[str, Any]] = []
    for c in listed:
        response = by_class.get(id(c))
        # The class list has its own, sometimes older copy of the grade.
        listed_grade = compact_class(c).get("current_grade")
        row = {
            **_class_info(c),
            "graded": response is not None,
            "current_grade": listed_grade,
            "current_grade_display": fmt_pct(listed_grade),
        }
        out.append(row)
        if response is None:
            continue
        if error := _gradebook_error(response, student_id):
            row["error"] = error
            continue
        me = grades.roster_row(response["body"], student_id) or {}
        current = to_float(me.get("SectionGrade"))
        if current is not None:
            row["current_grade"] = current
            row["current_grade_display"] = fmt_pct(current)
        # Zero is how this endpoint says "no year grade yet"; unlike the
        # current grade, it has no display field to tell a real zero apart.
        if year_grade := to_float(me.get("SectionGradeYear")):
            row["year_grade"] = year_grade
            row["year_grade_display"] = fmt_pct(year_grade)
        if full:
            row["hydrate"] = response["body"]
    return _with_failures(_ok(out, duration_id=duration_id), out)


@dataclass
class _Section:
    info: dict[str, Any]
    book: grades.Book | None = None
    error: str | None = None


def _open_gradebooks(
    duration_id: int, school_year: str | None, wanted: int | str | None
) -> tuple[int, list[_Section], dict[str, Any] | None]:
    """(term, parsed gradebooks, failed response) for one or all graded classes."""
    client = _get_client()
    student_id = _student_id()
    duration_id = duration_id or _resolve_duration_id(school_year=school_year)
    resp = _fetch_classes(duration_id, school_year=school_year)
    listed = rows_of(resp)
    if listed is None:
        return duration_id, [], resp
    graded = [c for c in listed if c.get("leadsectionid") and c.get("markingperiodid")]
    if wanted is not None:
        graded = [_pick_class(graded, wanted)]

    def fetch(c: dict[str, Any]) -> list[Any]:
        section, period = c["leadsectionid"], c["markingperiodid"]
        return [
            lambda: _hydrate_section(client, section, period, student_id),
            lambda: try_get(
                client,
                "/api/gradebook/SetupGet",
                {"sectionId": section, "setupBy": 1},
            ),
        ]

    responses = parallel(*(call for c in graded for call in fetch(c)))
    sections = []
    for c, response, setup in zip(graded, responses[::2], responses[1::2], strict=True):
        section = _Section(_class_info(c), error=_gradebook_error(response, student_id))
        if not section.error:
            section.book = grades.read_book(
                response["body"], student_id, rows_of(setup), c["markingperiodid"]
            )
        sections.append(section)
    return duration_id, sections, None


@_read_tool
def grade_breakdown(
    section_id: int | str | None = None,
    duration_id: int = 0,
    school_year: str | None = None,
    include_ungraded: bool = True,
) -> dict[str, Any]:
    """What a grade is made of: categories, weights, points, what's still open.

    Per class: posted_grade (what the school shows), computed_grade (rebuilt
    from its parts), `verified`, and `calculation` ("weighted categories" or
    "total points"). Per category: the teacher's `weight`, `counts_now_pct`
    (its share of the grade today; a category without scores counts 0),
    percent, contribution, points, and how much is ungraded.
    `not_counted_yet` lists weights still to come, such as the exam.

    `verified: false` means the parts don't add up to the posted grade: quote
    posted_grade and say the split is uncertain.

    For "what do I need" or "what if" questions use `grade_projection`.

    Args:
        section_id: A section id or class name ("calc"). Omit for all classes.
        duration_id: A DurationId from `student_terms()`. 0 = the current term.
        school_year: Label from `school_years()`.
        include_ungraded: False = leave out the list of ungraded work.
    """
    duration_id, sections, failed = _open_gradebooks(
        duration_id, school_year, section_id
    )
    if failed:
        return failed
    today = _today()
    out = [
        {
            **s.info,
            **(
                grades.breakdown(s.book, today, include_ungraded=include_ungraded)
                if s.book
                else {"error": s.error}
            ),
        }
        for s in sections
    ]
    result = _ok(out, duration_id=duration_id)
    unverified = [
        r["class"]
        for r in out
        if not r.get("error") and not r["verified"] and r["posted_grade"] is not None
    ]
    if unverified:
        result["note"] = (
            f"The parts don't add up to the posted grade for: {', '.join(unverified)}. "
            "The teacher's scheme isn't fully visible; trust posted_grade there."
        )
    return _with_failures(result, out)


@_read_tool
def grade_projection(
    section_id: int | str,
    target: float | None = None,
    solve_for: str | None = None,
    what_if: dict[str, float | str] | None = None,
    duration_id: int = 0,
) -> dict[str, Any]:
    """What a grade would become, or what score it takes to reach a target.

    Uses the teacher's real weights, per-item multipliers and drop rules. It
    first rebuilds today's grade, and refuses if that doesn't match the posted
    one, so an answer can be trusted as far as the gradebook goes.

    - "What do I need on the midterm for a 90?"
      solve_for="Midterm Exam", target=90
    - "What if I get an 85 on it and 45/50 on the project?"
      what_if={"Midterm Exam": 85, "Project 4": "45/50"}
    - Neither: outcomes for a range of scores on everything still open.

    `not_included` names open work the answer ignores.

    Args:
        section_id: A section id or class name ("calc").
        target: Grade to reach, in percent.
        solve_for: Assignment title, assignment_index_id or category the
            needed score is for. Default: all open work, same percent on each.
        what_if: {assignment or category: score}, as percent or "earned/max".
        duration_id: A DurationId from `student_terms()`. 0 = the current term.
    """
    _, sections, failed = _open_gradebooks(duration_id, None, section_id)
    if failed:
        return failed
    section = sections[0]
    if section.book is None:
        return {"status": 502, "error": section.error, **section.info}
    answer = grades.project(
        section.book, what_if=what_if, solve_for=solve_for, target=target
    )
    return {"status": 200, "class": section.info["class"], **answer}


@_read_tool
def recent_grades(
    section_id: int | str | None = None, days: int = 30, limit: int = 25
) -> dict[str, Any]:
    """Scores and teacher comments on graded work, newest due date first.

    The school doesn't record when a grade was entered, so this goes by due
    date. `not_in_grade` marks practice work that doesn't count.

    Args:
        section_id: A section id or class name ("calc"). Omit for all classes.
        days: How far back, by due date (1-365).
        limit: Most rows to return.
    """
    if not 1 <= days <= 365:
        raise UserError("days must be between 1 and 365.")
    _, sections, failed = _open_gradebooks(0, None, section_id)
    if failed:
        return failed
    since = _today() - timedelta(days=days)
    found = [
        (due, {"class": s.info["class"], **row})
        for s in sections
        if s.book
        for due, row in grades.graded_rows(s.book)
        if due and due >= since
    ]
    found.sort(key=lambda pair: pair[0], reverse=True)
    limit = max(1, limit)
    out = _ok([row for _, row in found[:limit]], count=len(found), since=_day(since))
    if len(found) > limit:
        out["truncated_to"] = limit
    if unread := [s.info["class"] for s in sections if s.error]:
        out["note"] = f"gradebook unavailable for: {', '.join(unread)}"
    return out


# ---------------------------------------------------------------------------
# Report cards
# ---------------------------------------------------------------------------


@_local_write_tool
def report_card(name: str = "", school_year: str | None = None) -> dict[str, Any]:
    """List report cards and interim reports, or save one as a PDF.

    The only source for grades from past years. Without a name, returns what
    the school offers for the year. With one, asks the school to render that
    report (5-20 s) and returns the saved file's path.

    Args:
        name: Which report, e.g. "Trimester 2 Report Card". Part of it will do
            if only one matches.
        school_year: Label from `school_years()`. Default the current year.
    """
    client = _get_client()
    year = school_year or _school_year()
    student_id = _student_id()
    modern, legacy, transcripts = parallel(
        lambda: client.request(
            "GET",
            "/api/Grading/StudentReportCardTemplateList",
            params={"studentId": student_id, "schoolYearLabel": year},
        ),
        lambda: client.request(
            "GET",
            "/api/datadirect/ParentStudentUserPerformance/",
            params={
                "userId": student_id,
                "personaId": _persona_id(),
                "schoolYearLabel": year,
            },
        ),
        lambda: try_get(
            client,
            "/api/Grading/StudentTranscriptTemplateList",
            {"studentId": student_id, "schoolYearLabel": year},
        ),
    )
    for resp in (modern, legacy):
        if rows_of(resp) is None:
            return resp
    reports = {
        **{str(r.get("Name")): r for r in rows_of(modern) or []},
        **{
            str(r.get("performance_description")): r
            for r in rows_of(legacy) or []
            if r.get("performance_type") == "Report"
        },
    }
    if not name:
        out = _ok(list(reports), school_year=year)
        if listed := rows_of(transcripts):
            out["transcripts"] = listed
        if not reports:
            out["note"] = "The school has not published any report for this year."
        return out

    wanted = name.casefold().strip()
    found = [n for n in reports if n.casefold() == wanted] or [
        n for n in reports if wanted in n.casefold()
    ]
    if len(found) != 1:
        raise UserError(
            f"{'Several reports match' if found else 'No report matches'} {name!r} "
            f"in {year}. Available: {'; '.join(found or reports) or 'none'}."
        )
    kind, job = files.report_job(reports[found[0]], student_id, year)
    saved = files.render_report(client, kind, job, f"{found[0]} {year}.pdf")
    return {"status": 200, "report": found[0], "school_year": year, **saved}


# ---------------------------------------------------------------------------
# Class pages
# ---------------------------------------------------------------------------


@_read_tool
def class_page(section_id: int | str, kind: str = "class") -> dict[str, Any]:
    """What a teacher put on the class page, and the class's topics.

    Returns the parts that exist: notes (often office hours, exam dates, exam
    codes), expectations, announcements, news, downloads (save one with
    `download_file`), links, and topics. Topics are folders of unit material;
    open one with `topic`.

    Args:
        section_id: A section id or class name ("spanish"). For the other
            kinds, a section_id from `group_membership`.
        kind: class, community, dorm or advisory.
    """
    if kind == "class":
        section_id = _section_id(section_id)
    elif not str(section_id).strip().isdigit():
        raise UserError(f"For a {kind} page pass a section_id from group_membership.")
    return pages.fetch_page(_get_client(), section_id, kind)


@_read_tool
def topic(
    topic_id: int | str,
    topic_index_id: int | str,
    query: str = "",
    limit: int = 50,
    offset: int = 0,
    text_chars: int = 600,
) -> dict[str, Any]:
    """A topic's contents in page order: text, files and links.

    `count` is how many items match; `next_offset` is there when more follow.

    Args:
        topic_id: From `class_page`.
        topic_index_id: From the same row.
        query: Only items containing this.
        limit: Most items to return.
        offset: Skip this many items.
        text_chars: Shorten each text to about this many characters.
    """
    return pages.fetch_topic(
        _get_client(),
        topic_id,
        topic_index_id,
        query,
        limit=max(1, limit),
        offset=max(0, offset),
        text_chars=max(1, text_chars),
    )


@_read_tool
def class_roster(section_id: int | str) -> dict[str, Any]:
    """Teachers and students in a class or group: name, email, class year.

    Args:
        section_id: A section id or class name ("physics"), or a section_id
            from `group_membership`.
    """
    return pages.fetch_roster(_get_client(), _section_id(section_id))


# ---------------------------------------------------------------------------
# Conduct and groups
# ---------------------------------------------------------------------------

_CONDUCT_PAGE = 20


@_read_tool
def conduct(school_year: str | None = None) -> dict[str, Any]:
    """Conduct infractions: date, type, points, what happened, and the total.

    Args:
        school_year: Label from `school_years()`. Default the current year.
    """
    client = _get_client()
    year = school_year or _school_year()

    def page(start: int) -> dict[str, Any]:
        return try_get(
            client,
            "/api/ConductInfractionDetail/StudentDetail",
            {
                "studentUserId": _student_id(),
                "viewerPersonaId": _persona_id(),
                "schoolYearLabel": year,
                "search": "",
                "startNum": start,
            },
            "Conduct",
        )

    first, totals = parallel(
        lambda: page(0),
        lambda: try_get(
            client,
            "/api/datadirect/ParentStudentUserConduct/",
            {
                "studentUserId": _student_id(),
                "viewerPersonaId": _persona_id(),
                "schoolYearLabel": year,
                "levelNum": 0,
            },
        ),
    )
    rows = rows_of(first)
    if rows is None:
        return first
    seen = {r.get("ReportedInfractionId"): r for r in rows}
    total = rows[0].get("TotalCount") or len(rows) if rows else 0
    for start in range(_CONDUCT_PAGE, total, _CONDUCT_PAGE):
        more = rows_of(page(start))
        if not more:
            break
        seen.update((r.get("ReportedInfractionId"), r) for r in more)

    out = _ok(
        [compact_infraction(r) for r in seen.values()],
        school_year=year,
        count=len(seen),
    )
    summary = next(iter(rows_of(totals) or []), {})
    if summary.get("use_points_ind"):
        # The label says what the total covers, e.g. only this semester.
        label = summary.get("total_points_label") or "Total points"
        out["points"] = {label: summary.get("infraction_points_total")}
    if len(seen) < total:
        out["note"] = f"Only {len(seen)} of {total} infractions could be read."
    return out


_GROUP_ENDPOINTS: dict[str, tuple[str, str, int]] = {
    "advisory": ("ParentStudentUserAdvisoryGroupsGet", "durationId", 3),
    "athletic": ("ParentStudentUserAthleticGroupsGet", "durationList", 9),
    "dorm": ("ParentStudentUserDormGroupsGet", "durationId", 4),
    "activity": ("ParentStudentUserActivityGroupsGet", "durationId", 2),
    "community": ("ParentStudentUserCommunityGroupsGet", "durationId", 11),
}


@_read_tool
def group_membership(
    kind: str = "all", duration_id: int = 0, school_year: str | None = None
) -> dict[str, Any]:
    """The student's advisory, teams, dorm, activities and communities.

    Each group has section_id, name, kind, leader, leader_email, and room or
    next_game where there is one.

    Args:
        kind: all, advisory, athletic, dorm, activity or community.
        duration_id: A DurationId from `student_terms()`, for one kind only.
            0 = the current term.
        school_year: Label from `school_years()`. A past year also needs a
            duration_id, since none of its terms is current.
    """
    if kind != "all" and kind not in _GROUP_ENDPOINTS:
        raise UserError(
            f"Unknown kind '{kind}'. Valid: all, {', '.join(sorted(_GROUP_ENDPOINTS))}."
        )
    if kind != "all":
        resp = _fetch_groups(kind, duration_id, school_year)
        rows = rows_of(resp)
        if rows is None:
            return resp
        return _ok([{**compact_group(r), "kind": kind} for r in rows])
    if duration_id:
        raise UserError("duration_id belongs to one kind of group: pass that kind too.")

    def attempt(one: str) -> dict[str, Any]:
        try:
            return _fetch_groups(one, 0, school_year)
        except SessionError as exc:
            # Usually "no active term", e.g. a team sport between seasons.
            return {"status": None, "error": str(exc), "body": None}

    responses = parallel(*(lambda k=k: attempt(k) for k in _GROUP_ENDPOINTS))
    body, missing = [], []
    for one, resp in zip(_GROUP_ENDPOINTS, responses, strict=True):
        rows = rows_of(resp)
        if rows is None:
            missing.append(f"{one} ({_failure(resp)})")
        body += [{**compact_group(r), "kind": one} for r in rows or []]
    out = _ok(body)
    if missing:
        out["note"] = f"Not available: {'; '.join(missing)}"
    return out


def _fetch_groups(
    kind: str, duration_id: int, school_year: str | None
) -> dict[str, Any]:
    endpoint, duration_param, offering_type = _GROUP_ENDPOINTS[kind]
    if not duration_id and kind != "community":  # Communities have no terms.
        duration_id = _resolve_duration_id(offering_type, school_year)
    return _get_client().request(
        "GET",
        f"/api/datadirect/{endpoint}",
        params={
            "userId": _student_id(),
            "schoolYearLabel": school_year or _school_year(),
            "memberLevel": 3,
            "persona": _persona_id(),
            duration_param: duration_id,
        },
    )


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------


@_read_tool
def calendar_list(full: bool = False) -> dict[str, Any]:
    """The calendars this account can see, with the ids `calendar_events` takes.

    Args:
        full: True = the raw definitions (~45 KB).
    """
    today = mdy(_today().isoformat())
    resp = _get_client().request(
        "GET",
        "/api/mycalendar/list/",
        params={
            "startDate": today,
            "endDate": today,
            "settingsTypeId": 1,
            "calendarSetId": 1,
            "recentFilterSave": "false",
        },
    )
    rows = rows_of(resp)
    if full or rows is None:
        return resp
    return _ok([compact_calendar(r) for r in rows])


@_read_tool
def calendar_events(
    date_start: str,
    date_end: str,
    calendar_ids: list[str] | None = None,
    include_practice: bool = False,
    full: bool = False,
) -> dict[str, Any]:
    """School, group and athletic calendar events in a date range.

    By default this covers every team's games, not just the student's own.
    Assignments and classes are separate: use `assignments` and `schedule`.

    Args:
        date_start: First day, YYYY-MM-DD.
        date_end: Last day, YYYY-MM-DD.
        calendar_ids: calendar_id values from `calendar_list()`. Default: the
            calendars switched on on the website.
        include_practice: Include practices.
        full: True = raw rows, duplicates included.
    """
    return fetch_calendar_events(
        _get_client(),
        date_start,
        date_end,
        calendar_ids=calendar_ids,
        include_practice=include_practice,
        full=full,
    )


# ---------------------------------------------------------------------------
# Notes and news
# ---------------------------------------------------------------------------


@_read_tool
def official_notes(
    to_date: str | None = None,
    category_id: int = 22,
    current_only: int = 1,
    sort_by: int = 1,
    search_text: str = "",
) -> dict[str, Any]:
    """Official notes teachers and staff sent about the student (the inbox).

    Args:
        to_date: Latest date, YYYY-MM-DD. Default today.
        category_id: Note category; 22 is what the site's inbox page uses.
        current_only: 1 = inbox, 0 = archived.
        sort_by: Sort key.
        search_text: Only notes containing this.
    """
    resp = _get_client().request(
        "GET",
        "/api/officialnote/InboxExternal/",
        params={
            "format": "json",
            "currentInd": current_only,
            "statusXml": "",
            "commentTypeXml": "",
            "fromDate": "",
            "toDate": mdy(to_date or _today().isoformat()),
            "searchText": search_text,
            "studentUserId": "",
            "categoryId": category_id,
            "fromParentUnread": "false",
            "sortBy": sort_by,
        },
    )
    rows = rows_of(resp)
    return resp if rows is None else _ok([compact_note(r) for r in rows])


_FEED_PAGES = 8


@_read_tool
def activity_feed(limit: int = 15, kind: str = "", cursor: str = "") -> dict[str, Any]:
    """The site's activity stream, newest first: news, new assignments, events.

    Args:
        limit: How many items (1-50).
        kind: Only this kind: news, announcement, assignment, event, download,
            link, topic, ... Much of the feed is events, so news is best asked
            for by itself.
        cursor: `next_cursor` from the previous call, to continue from there.
    """
    if not 1 <= limit <= 50:
        raise UserError("limit must be between 1 and 50.")
    if kind and kind not in CONTENT_KINDS.values():
        valid = ", ".join(sorted(CONTENT_KINDS.values()))
        raise UserError(f"Unknown kind {kind!r}. Valid: {valid}.")
    ticks, _, index = cursor.partition(":")
    client = _get_client()
    found: list[dict[str, Any]] = []
    more = True
    for _ in range(_FEED_PAGES):
        params = {"format": "json", "lastDate": ticks}
        if index:  # The date alone is ignored and returns the first page again.
            params["lastIndex"] = index
        resp = client.request("GET", "/api/datadirect/ActivityFeedGet/", params=params)
        rows = rows_of(resp)
        if rows is None:
            return resp
        for row in rows:
            ticks, index = str(row.get("audit_dateTicks")), row.get("feed_index_log_id")
            if not kind or feed_kind(row) == kind:
                found.append(compact_feed_item(row))
            if len(found) == limit:
                break
        more = bool(rows)
        if not more or len(found) == limit:
            break
    out = _ok(found)
    if more and index:
        out["next_cursor"] = f"{ticks}:{index}"
    if len(found) < limit and more:
        out["note"] = "Stopped looking; pass next_cursor to search further back."
    return out


# ---------------------------------------------------------------------------
# Directory
# ---------------------------------------------------------------------------


@_read_tool
def directory_list() -> dict[str, Any]:
    """List available directories (DirectoryID, SortOrder, DirectoryName)."""
    response = _get_client().request("GET", "/api/webapp/context")
    body = response.get("body")
    directories = body.get("Directories") if isinstance(body, dict) else None
    result = {**response, "body": directories}
    if not isinstance(directories, list):
        result["error"] = response.get("error") or "Expected a Directories list."
    return result


@_read_tool
def directory_search(
    query: str = "", directory_id: int = 0, limit: int = 25, full: bool = False
) -> dict[str, Any]:
    """Find teachers, staff and students: name, email, phone, title, year.

    `total_results` says how many matched when `limit` cuts the list short.

    Args:
        query: Name to look for. May be empty only with a directory_id.
        directory_id: From `directory_list()`. 0 = search all of them.
        limit: Most results to return.
        full: True = raw rows, without the limit. Needs a directory_id.
    """
    client = _get_client()

    def search(directory: Any) -> dict[str, Any]:
        return try_get(
            client,
            "/api/directory/directoryresultsget",
            {
                "directoryId": directory,
                "searchVal": query,
                "facets": "",
                "searchAll": "false",
            },
            "Directory",
        )

    if directory_id:
        responses = [search(directory_id)]
        if full:
            return responses[0]
    else:
        if not query.strip() or full:
            raise UserError("Without a directory_id, pass a query and not full=True.")
        listed = directory_list()
        directories = rows_of(listed)
        if directories is None:
            return listed
        responses = parallel(
            *(lambda d=d: search(d.get("DirectoryID")) for d in directories)
        )

    failed = [r for r in responses if rows_of(r) is None]
    if len(failed) == len(responses) and failed:
        return failed[0]
    people: dict[Any, dict[str, Any]] = {}
    for response in responses:
        for row in rows_of(response) or []:
            entry = compact_directory_entry(row)
            people.setdefault(entry.get("user_id") or id(entry), entry)
    limit = max(1, limit)
    out = _ok(list(people.values())[:limit], total_results=len(people))
    if len(people) > limit:
        out["truncated_to"] = limit
    if failed:
        out["note"] = f"{len(failed)} of {len(responses)} directories failed."
    return out


# ---------------------------------------------------------------------------
# Escape hatch
# ---------------------------------------------------------------------------


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


def _api_writes_allowed() -> bool:
    return os.environ.get("MSA_ALLOW_WRITES", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


# Can write when the owner allows it, so it carries no read-only promise.
@mcp.tool(
    annotations=ToolAnnotations(read_only_hint=False, open_world_hint=True),
    structured_output=False,
)
def api_request(
    method: str,
    path: str,
    params: dict[str, Any] | None = None,
    json_body: Any | None = None,
    form_data: dict[str, Any] | None = None,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Call any myschoolapp endpoint with the authenticated session.

    Use for anything not covered by a typed tool. Discover endpoints with
    DevTools > Network tab while using the site in a browser.

    Requests are pinned to the school's own host — absolute URLs pointing
    anywhere else are rejected so the session cookie can't leak.

    Only GET/HEAD/OPTIONS are allowed unless the server was started with
    MSA_ALLOW_WRITES=true.

    Args:
        method: HTTP method.
        path: Path starting with `/`.
        params: Query string parameters.
        json_body: JSON body for POST/PUT/PATCH.
        form_data: Form-encoded body.
        extra_headers: Additional headers (e.g. X-CSRF-Token).
    """
    verb = method.strip().upper()
    if verb not in _SAFE_METHODS and not _api_writes_allowed():
        raise UserError(
            f"api_request refuses {verb}: write methods are disabled. Start the "
            "server with MSA_ALLOW_WRITES=true to permit POST/PUT/PATCH/DELETE."
        )
    return _get_client().request(
        verb,
        path,
        params=params,
        json_body=json_body,
        data=form_data,
        extra_headers=extra_headers,
    )


def main() -> None:
    # httpx logs every request URL at INFO, and those contain the student id.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":
    main()
