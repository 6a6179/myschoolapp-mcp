"""Class pages: bulletin board, topics and roster. Read-only."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin

from .concurrency import parallel
from .errors import UserError
from .formatting import (
    CONTENT_KINDS,
    clean_text,
    clip,
    compact_classmate,
    drop_empty,
    friendly_date,
    strip_html,
)
from .responses import rows_of, try_get

if TYPE_CHECKING:
    from .client import MyschoolappClient

# kind -> (associationId, contextLabelId), as the site's own pages send them.
PAGE_KINDS: dict[str, tuple[int, int]] = {
    "class": (1, 2),
    "community": (3, 12),
    "dorm": (7, 23),
    "advisory": (9, 22),
}


# ---------------------------------------------------------------------------
# Bulletin board
# ---------------------------------------------------------------------------


def _note(row: dict[str, Any], title_key: str, text_key: str) -> dict[str, Any]:
    return drop_empty(
        {
            "title": clean_text(row.get(title_key) or ""),
            "text": strip_html(row.get(text_key)),
            "date": friendly_date(row.get("PublishDate"), time=False),
        }
    )


def _expectation(row: dict[str, Any], base_url: str) -> dict[str, Any]:
    """Usually an attached syllabus or rubric rather than text."""
    out = _note(row, "ShortDescription", "Description")
    if row.get("Attachment") and row.get("AttachmentQueryString"):
        out["url"] = (
            f"{base_url}/app/utilities/FileDownload.ashx?{row['AttachmentQueryString']}"
        )
    return out


def _news(row: dict[str, Any]) -> dict[str, Any]:
    brief = strip_html(row.get("BriefDescription"))
    return _note(row, "Name", "BriefDescription" if brief else "Description")


def _file(row: dict[str, Any], base_url: str) -> dict[str, Any]:
    return drop_empty(
        {
            "name": clean_text(row.get("Description") or row.get("FileName") or ""),
            "url": urljoin(f"{base_url}/", row.get("DownloadUrl") or ""),
        }
    )


def _link(row: dict[str, Any], base_url: str) -> dict[str, Any]:
    return drop_empty(
        {
            "name": clean_text(row.get("ShortDescription") or ""),
            "url": row.get("Url"),
            "about": strip_html(row.get("Description")),
        }
    )


_BOARD_PARAMS = {
    "format": "json",
    "editMode": "false",
    "active": "false",
    "future": "false",
    "expired": "false",
}
_NEWS_PARAMS = {**_BOARD_PARAMS, "active": "true"}

# Content type id -> (output name, endpoint, query, row formatter).
_BOARD: dict[int, tuple[str, str, dict[str, str], Callable[..., dict[str, Any]]]] = {
    250: (
        "notes",
        "text",
        {"format": "json"},
        lambda row, _: _note(row, "Description", "LongText"),
    ),
    80: (
        "expectations",
        "expectation",
        {"format": "json", "active": "true", "future": "false", "expired": "false"},
        _expectation,
    ),
    10: (
        "announcements",
        "announcement",
        _NEWS_PARAMS,
        lambda row, _: _news(row),
    ),
    6: ("news", "news", _NEWS_PARAMS, lambda row, _: _news(row)),
    3: ("downloads", "download", _BOARD_PARAMS, _file),
    2: ("links", "link", _BOARD_PARAMS, _link),
}


def fetch_page(
    client: MyschoolappClient, section_id: int | str, kind: str = "class"
) -> dict[str, Any]:
    """Everything a teacher put on a section's page, plus its topic list.

    The board's layout is read first and only what is on it gets fetched:
    content a teacher took off the page is not shown to students.
    """
    if kind not in PAGE_KINDS:
        raise UserError(f"Unknown kind {kind!r}. Valid: {', '.join(PAGE_KINDS)}.")
    association, context = PAGE_KINDS[kind]
    info, layout, topics = parallel(
        lambda: try_get(
            client,
            "/api/datadirect/SectionInfoView/",
            {
                "format": "json",
                "sectionId": section_id,
                "associationId": association,
            },
        ),
        lambda: try_get(
            client,
            "/api/datadirect/BulletinBoardContentGet/",
            {
                "format": "json",
                "sectionId": section_id,
                "associationId": association,
                "pendingInd": "false",
            },
            "Class page",
        ),
        lambda: try_get(
            client,
            f"/api/datadirect/sectiontopicsget/{section_id}/",
            {
                "format": "json",
                "active": "true",
                "future": "false",
                "expired": "false",
                "sharedTopics": "false",
            },
        ),
    )
    board = rows_of(layout)
    if board is None:
        return layout

    placed = {b.get("ContentId") for b in board if not b.get("PendingInd")}
    on_board = [c for c in _BOARD if c in placed]
    responses = parallel(
        *(
            lambda c=c: try_get(
                client,
                f"/api/{_BOARD[c][1]}/forsection/{section_id}/",
                {**_BOARD[c][2], "contextLabelId": context},
            )
            for c in on_board
        )
    )

    about = next(iter(rows_of(info) or []), {})
    page: dict[str, Any] = {
        "section_id": section_id,
        "name": about.get("GroupName"),
        "teacher": about.get("Teacher"),
        "block": about.get("Block"),
        "room": about.get("Room"),
    }
    failed = ["info"] if rows_of(info) is None else []
    for c, response in zip(on_board, responses, strict=True):
        name, _, _, tidy = _BOARD[c]
        rows = rows_of(response)
        if rows is None:
            failed.append(name)
            continue
        current = [r for r in rows if not r.get("Expired")]
        page[name] = [e for r in current if (e := tidy(r, client.base_url))]
    topic_rows = rows_of(topics)
    if topic_rows is None:
        failed.append("topics")
    page["topics"] = [_topic_entry(t) for t in topic_rows or []]
    page["also_on_page"] = sorted(
        CONTENT_KINDS.get(c, f"type {c}") for c in placed - _BOARD.keys()
    )
    page["unavailable"] = failed
    return {"status": 200, "body": drop_empty(page)}


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------


def _topic_entry(row: dict[str, Any]) -> dict[str, Any]:
    return drop_empty(
        {
            "topic_id": row.get("TopicID"),
            "topic_index_id": row.get("TopicIndexID"),
            "name": clean_text(row.get("Name") or ""),
            "about": strip_html(row.get("Description")),
            "published": friendly_date(row.get("PublishDate"), time=False),
        }
    )


_TITLE, _COVER, _TEXT, _LINK, _FILE = 405, 404, 1, 2, 3


def _topic_item(row: dict[str, Any], base_url: str) -> dict[str, Any] | None:
    kind = row.get("ContentId")
    title = clean_text(row.get("ShortDescription") or row.get("Headline") or "")
    if kind == _FILE and row.get("FileName"):
        path = f"{row.get('FilePath') or ''}{row['FileName']}"
        return {
            "file": title or row.get("FriendlyFileName") or row["FileName"],
            "url": urljoin(f"{base_url}/", path),
        }
    if row.get("Url"):
        return {"link": title or row["Url"], "url": row["Url"]}
    text = strip_html(row.get("LongDescription"))
    if kind in (_TITLE, _COVER) or not (text or title):
        return None
    return {"text": "\n".join(part for part in (title, text) if part)}


def fetch_topic(
    client: MyschoolappClient,
    topic_id: int | str,
    topic_index_id: int | str,
    query: str = "",
    limit: int = 50,
    offset: int = 0,
    text_chars: int = 600,
) -> dict[str, Any]:
    """A topic's contents in page order: text, files and links."""
    response = client.request(
        "GET",
        f"/api/datadirect/topiccontentget/{topic_id}/",
        params={"format": "json", "index_id": topic_index_id},
    )
    rows = rows_of(response)
    if rows is None:
        return response
    rows.sort(
        key=lambda r: tuple(
            r.get(k) or 0 for k in ("RowIndex", "ColumnIndex", "CellIndex", "SortOrder")
        )
    )
    name = next(
        (r.get("ShortDescription") for r in rows if r.get("ContentId") == _TITLE), None
    )
    items = [i for r in rows if (i := _topic_item(r, client.base_url))]
    if query:
        wanted = query.casefold()
        items = [i for i in items if any(wanted in v.casefold() for v in i.values())]
    shown = items[offset : offset + limit]
    for item in shown:
        if "text" in item:
            item["text"] = clip(item["text"], text_chars)
    out: dict[str, Any] = {"status": 200, "count": len(items), "body": shown}
    if name:
        out["name"] = clean_text(name)
    if offset + limit < len(items):
        out["next_offset"] = offset + limit
    return out


# ---------------------------------------------------------------------------
# Roster
# ---------------------------------------------------------------------------


def fetch_roster(client: MyschoolappClient, section_id: int | str) -> dict[str, Any]:
    response = client.request(
        "GET",
        f"/api/datadirect/sectionrosterget/{section_id}/",
        params={"format": "json"},
    )
    rows = rows_of(response)
    if rows is None:
        return response
    people = [compact_classmate(r) for r in rows]
    people.sort(key=lambda p: p["role"] != "teacher")
    return {"status": 200, "count": len(people), "body": people}
