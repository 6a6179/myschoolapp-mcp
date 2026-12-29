"""Saving school files (attachments, report cards) to the local disk."""

from __future__ import annotations

import contextlib
import os
import re
import time
from email.message import Message
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import httpx

from .calendar_tools import csrf_token
from .errors import SessionError, UserError

if TYPE_CHECKING:
    from .client import MyschoolappClient

MAX_BYTES = 100 * 1024 * 1024
_REPORT_POLL_S = 1.0
_REPORT_TIMEOUT_S = 90.0


def download_dir() -> Path:
    override = os.environ.get("MSA_DOWNLOAD_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".myschoolapp-mcp" / "downloads"


def safe_filename(name: str) -> str:
    """A plain file name: no directories, control or reserved characters."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r'[\x00-\x1f\x7f<>:"|?*]', "_", name).strip(" .")
    stem, dot, suffix = name.rpartition(".")
    if dot and len(suffix) <= 10:
        return f"{stem[:120]}.{suffix}" if stem else "download"
    return name[:120] or "download"


def _server_name(resp: httpx.Response) -> str:
    header = Message()
    header["content-disposition"] = resp.headers.get("content-disposition", "")
    path = unquote(urlsplit(str(resp.url)).path)
    return header.get_filename() or path.rsplit("/", 1)[-1]


def _is_login_page(resp: httpx.Response) -> bool:
    """Logged out, a file URL answers with the site's HTML instead."""
    html = "text/html" in resp.headers.get("content-type", "")
    asked_for_html = urlsplit(str(resp.url)).path.lower().endswith((".htm", ".html"))
    return html and not asked_for_html and "content-disposition" not in resp.headers


def _free_path(folder: Path, name: str, data: Path) -> tuple[Path, bool]:
    """Where to put the file. True if that exact file is already there."""
    stem, suffix = Path(name).stem, Path(name).suffix
    for n in range(1, 1000):
        path = folder / (name if n == 1 else f"{stem} ({n}){suffix}")
        if not path.exists():
            return path, False
        if (
            path.is_file()
            and path.stat().st_size == data.stat().st_size
            and path.read_bytes() == data.read_bytes()
        ):
            return path, True
    raise SessionError(f"Too many files named {name!r} in {folder}.")


def download(
    client: MyschoolappClient,
    url: str,
    filename: str | None = None,
    max_bytes: int = MAX_BYTES,
) -> dict[str, Any]:
    """Save one school-hosted file; logs in again once if the session died."""
    folder = download_dir()
    folder.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(folder, 0o700)  # Report cards and graded work live here.

    for attempt in (1, 2):
        generation = client.generation
        try:
            with client.open_file(url) as resp:
                if not _is_login_page(resp) and resp.status_code not in (401, 403):
                    return _save(resp, folder, filename, max_bytes)
                status = resp.status_code
        except httpx.HTTPError as e:
            raise SessionError(f"Download failed: {type(e).__name__}: {e}") from e
        if attempt == 2 or not client.recover_session(generation):
            break
    raise SessionError(
        f"The school did not return a file for {url} (status {status}). Either the "
        "link is not a file, this account may not open it, or the session has "
        "expired (check with whoami)."
    )


def _save(
    resp: httpx.Response, folder: Path, filename: str | None, max_bytes: int
) -> dict[str, Any]:
    if resp.status_code != 200:
        raise SessionError(f"Download failed with status {resp.status_code}.")
    original = safe_filename(_server_name(resp))
    name = safe_filename(filename) if filename else original
    if not Path(name).suffix:
        name += Path(original).suffix

    partial = folder / f".{os.getpid()}-{time.monotonic_ns()}.part"
    size = 0
    try:
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            for chunk in resp.iter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise UserError(
                        f"The file is larger than {max_bytes // 1024 // 1024} MB."
                    )
                f.write(chunk)
        path, already_there = _free_path(folder, name, partial)
        if not already_there:
            partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)
    return {
        "path": str(path),
        "name": path.name,
        "size_bytes": size,
        "content_type": resp.headers.get("content-type", "").split(";")[0],
    }


# ---------------------------------------------------------------------------
# Report cards
# ---------------------------------------------------------------------------

# Legacy report ids by (format, landscape, several terms), from the site's code.
_LEGACY_REPORT_IDS = {
    (1, False, False): 162,
    (1, False, True): 384,
    (1, True, False): 163,
    (1, True, True): 385,
    (2, False, False): 164,
    (2, False, True): 386,
    (2, True, False): 165,
    (2, True, True): 387,
}


def report_job(
    row: dict[str, Any], student_id: str, school_year: str
) -> tuple[str, dict[str, Any]]:
    """The render job the site's own report-card link would create."""
    if "ReportCardTemplateId" in row:
        if row.get("OnHold"):
            raise UserError("The school has this report on hold.")
        return "ActiveReportJob", {
            "ReportId": str(row["ReportCardTemplateId"]),
            "ReportParameters": f"|{school_year}|1|{student_id}|0|1|1",
            "Format": "pdf",
            "Type": "0",
            "IsActiveReport": True,
        }
    if not row.get("TaskEnabled"):
        raise UserError("The school has this report turned off.")
    if row.get("CustomInd") == 2:
        report_id = row.get("ReportId")
    else:
        several = (row.get("num_terms") or 1) > 1
        layout = (row.get("format"), bool(row.get("show_landscape")), several)
        report_id = _LEGACY_REPORT_IDS.get(layout) if row.get("rc_type") == 0 else None
    if not report_id:
        raise UserError(
            "This report uses a layout this tool can't open. Open it on the "
            "website: My Day > Progress > Performance."
        )
    year = row.get("school_year_label") or school_year
    return "ReportJob", {
        "ReportId": str(report_id),
        "ReportParameters": (
            f"|{student_id}|{row.get('Id')}|{year}|User|1|0|1|8|0|:,:{student_id}:,:"
        ),
        "Format": "pdf",
        "GeneralReport": True,
    }


def render_report(
    client: MyschoolappClient, kind: str, job: dict[str, Any], filename: str
) -> dict[str, Any]:
    """Have the school render a report as PDF, wait for it, and save it."""
    token = csrf_token(client)
    if token is None:
        raise SessionError("The school did not issue a CSRF token.")
    created = client.request(
        "POST",
        f"/api/Report/{kind}",
        json_body=job,
        extra_headers={"RequestVerificationToken": token},
    )
    job_id = str(created.get("body")).strip('"')
    if created.get("error") or not job_id.isdigit():
        raise SessionError(
            f"The school refused to render the report (status {created.get('status')})."
        )
    deadline = time.monotonic() + _REPORT_TIMEOUT_S
    while time.monotonic() < deadline:
        poll = client.request("GET", f"/api/Report/{kind}Poll/{job_id}")
        body = poll.get("body")
        state = body.get("Status") if isinstance(body, dict) else None
        if state == 3:
            return download(client, f"/api/Report/{kind}/{job_id}", filename)
        if state not in (1, 2):
            raise SessionError("The school failed to render the report.")
        time.sleep(_REPORT_POLL_S)
    raise SessionError("The school is still rendering the report. Try again shortly.")
