"""Handling the {status, url, body, error...} dicts that the client returns."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx

from .errors import RequestBoundaryError

if TYPE_CHECKING:
    from .client import MyschoolappClient


def succeeded(response: dict[str, Any]) -> bool:
    status = response.get("status")
    return isinstance(status, int) and 200 <= status < 300 and not response.get("error")


def rows_of(response: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The response's rows; None if it failed or isn't a list of objects.

    On None, tools hand back the response itself, so that neither an error nor
    a surprising shape is ever mistaken for "nothing there".
    """
    body = response.get("body")
    if (
        not succeeded(response)
        or not isinstance(body, list)
        or not all(isinstance(row, dict) for row in body)
    ):
        return None
    return body


def try_get(
    client: MyschoolappClient,
    path: str,
    params: dict[str, Any],
    what: str = "Component",
) -> dict[str, Any]:
    """GET where a transport failure becomes an error result, not an exception.

    For the parts of a multi-request tool: one broken part must not throw
    away the ones that worked.
    """
    try:
        return client.request("GET", path, params=params)
    except (httpx.HTTPError, RuntimeError, RequestBoundaryError) as exc:
        # The client wraps httpx errors; the original one says what happened.
        # Only its type: the message can contain the URL with the student's id.
        reason = type(exc.__cause__ or exc).__name__
        return {
            "status": None,
            "error": f"{what} transport failure: {reason}",
            "url": path,
            "body": None,
        }
