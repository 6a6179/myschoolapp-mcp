"""Authenticated HTTP client for myschoolapp.com."""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__
from .errors import RequestBoundaryError, SessionError, UserError

_EXPIRED_COOKIE_HINT = (
    "The session cookie is expired or invalid. Run the cookie_refresh tool "
    "(or `myschoolapp-mcp-refresh`) and retry."
)
_EXPIRED_HTML_HINT = "Got an HTML page instead of JSON — " + _EXPIRED_COOKIE_HINT
_DENIED_HINT = (
    "The session is fine: the school does not let this account see this. "
    "Refreshing the cookie or retrying will not help."
)
_NOT_JSON_HINT = (
    "Got an HTML page instead of JSON, but the session is fine: this path is "
    "probably not an API endpoint."
)

# Blackbaud returns this JSON body (HTTP 403) once the session token dies —
# and also, word for word, when a live session asks for something it may not
# see. Only _SESSION_PATH tells the two apart.
_AUTH_ERROR_TYPES = {"INVALID_AUTHORIZATION"}
_SESSION_PATH = "/api/webapp/userstatus"

# Reads are repeated once after these; anything else is reported as is.
_RETRY_STATUSES = {502, 503, 504}
_RETRY_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.ReadError,
    httpx.RemoteProtocolError,
)
_RETRY_DELAY_S = 0.3
_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

# Blackbaud's own file host. Public by URL, so it never gets the cookie.
_CDN_SUFFIX = ".myschoolcdn.com"

# Minimum seconds between automatic refresh attempts, so a broken login
# flow cannot hammer Microsoft with Playwright sessions on every request.
AUTO_REFRESH_COOLDOWN_S = 60.0

RefreshHook = Callable[[], dict[str, str]]


def is_auth_expired(response: dict[str, Any]) -> bool:
    """True when a request() result means the session is dead."""
    if response.get("auth_expired"):
        return True
    body = response.get("body")
    return (
        response.get("status") in (401, 403)
        and isinstance(body, dict)
        and body.get("ErrorType") in _AUTH_ERROR_TYPES
    )


class MyschoolappClient:
    def __init__(
        self,
        subdomain: str | None = None,
        cookies: dict[str, str] | str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.subdomain = subdomain or os.environ.get("MSA_SUBDOMAIN")
        if not self.subdomain:
            raise SessionError(
                "Missing subdomain. Set MSA_SUBDOMAIN env var (e.g. 'myschool' "
                "for myschool.myschoolapp.com)."
            )
        self.base_url = f"https://{self.subdomain}.myschoolapp.com"
        self._host = f"{self.subdomain}.myschoolapp.com".lower()

        # Optional callback that logs in again and returns fresh cookies.
        # When set, an expired-session response triggers one refresh + retry.
        self.refresh_hook: RefreshHook | None = None
        self._refresh_lock = threading.Lock()
        self._last_refresh_attempt = 0.0
        # Counts cookie swaps, so requests that were already in flight when
        # another thread logged in again know to simply retry.
        self._generation = 0

        cookie_dict = _load_cookies(cookies, allowed_host=self._host)

        self._client = httpx.Client(
            base_url=self.base_url,
            cookies=self._build_jar(cookie_dict),
            headers={
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/124.0 Safari/537.36 myschoolapp-mcp/{__version__}"
                ),
                "Referer": f"{self.base_url}/",
                "X-Requested-With": "XMLHttpRequest",
            },
            timeout=timeout,
            follow_redirects=True,
            event_hooks={"request": [self._validate_request]},
        )

    def _build_jar(self, cookie_dict: dict[str, str]) -> httpx.Cookies:
        # Scope every cookie to the school host. A plain dict jar in httpx
        # is domain-unscoped and would happily be sent to any absolute URL.
        jar = httpx.Cookies()
        for name, value in cookie_dict.items():
            jar.set(name, value, domain=self._host)
        for cookie in jar.jar:
            cookie.secure = True
        return jar

    def replace_cookies(self, cookie_dict: dict[str, str]) -> None:
        """Swap the session cookies in place (used after a refresh)."""
        self._client.cookies = self._build_jar(cookie_dict)
        self._generation += 1

    def _session_alive(self) -> bool:
        """Ask the school whether the current cookies still log someone in."""
        try:
            out = self._request_once("GET", _SESSION_PATH)
        except (SessionError, RequestBoundaryError):
            return False
        body = out.get("body")
        return isinstance(body, dict) and body.get("TokenValid") is True

    def _refused_while_alive(self, generation: int) -> bool:
        """True if the cookies a failed request was sent with still work.

        Asked under the refresh lock, because another thread may be swapping
        the cookies: that the new ones work says nothing about the old ones.
        """
        with self._refresh_lock:
            return self._generation == generation and self._session_alive()

    def _try_auto_refresh(self, generation: int) -> bool:
        """Get a working session after a failure. True if a retry makes sense.

        `generation` is the cookie generation the failed request was sent
        with. Tools send requests in parallel, so several can fail at once:
        the first one logs in, the rest see a newer generation and retry.
        """
        hook = self.refresh_hook
        if hook is None:
            return False
        with self._refresh_lock:
            if self._generation != generation:
                return True
            now = time.monotonic()
            if now - self._last_refresh_attempt < AUTO_REFRESH_COOLDOWN_S:
                return False
            self._last_refresh_attempt = now
            fresh = hook()
            if not fresh:
                return False
            self.replace_cookies(fresh)
            return True

    def _resolve_path(self, path: str) -> str:
        return resolve_request_path(path, self._host)

    def _validate_request(self, request: httpx.Request) -> None:
        # HTTPX runs request hooks before every send, including each redirect.
        try:
            self._resolve_path(str(request.url))
        except ValueError as exc:
            raise RequestBoundaryError(str(exc)) from exc

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any | None = None,
        data: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        args = (method, path, params, json_body, data, extra_headers)
        generation = self._generation
        out = self._request_once(*args)
        if not is_auth_expired(out):
            return out
        if self._refused_while_alive(generation):
            return _mark_denied(out)

        out["auth_expired"] = True
        out.setdefault("hint", _EXPIRED_COOKIE_HINT)
        try:
            refreshed = self._try_auto_refresh(generation)
        except Exception as exc:  # login flow broke; report, don't raise
            out["auto_refresh_error"] = f"{type(exc).__name__}: {exc}"
            return out
        if not refreshed:
            return out

        out = self._request_once(*args)
        if not is_auth_expired(out):
            out["auto_refreshed"] = True
        elif self._session_alive():
            _mark_denied(out)
        else:
            out["auth_expired"] = True
            out.setdefault("hint", _EXPIRED_COOKIE_HINT)
            out["auto_refresh_error"] = (
                "Session refreshed but the request is still unauthorized."
            )
        return out

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        """Send a request; a read gets one more try after a transient failure."""
        if method in _SAFE_METHODS:
            try:
                resp = self._client.request(method, path, **kwargs)
                if resp.status_code not in _RETRY_STATUSES:
                    return resp
            except _RETRY_ERRORS:
                pass
            time.sleep(_RETRY_DELAY_S)
        return self._client.request(method, path, **kwargs)

    def _request_once(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        path = self._resolve_path(path)

        try:
            resp = self._send(
                method.upper(),
                path,
                params=params,
                json=json_body,
                data=data,
                headers=extra_headers,
            )
        except httpx.HTTPError as e:
            raise SessionError(
                f"Request to {path} failed: {type(e).__name__}: {e}"
            ) from e

        out: dict[str, Any] = {
            "status": resp.status_code,
            "url": str(resp.url),
        }
        ct = resp.headers.get("content-type", "")
        if "application/json" in ct:
            try:
                out["body"] = resp.json()
            except json.JSONDecodeError:
                out["body"] = resp.text[:50_000]
                out["error"] = True
                out["message"] = "Response claimed to be JSON but failed to parse."
        else:
            text = resp.text
            head = text[:300].lstrip().lower()
            is_html = "text/html" in ct or head.startswith(("<!doctype", "<html"))
            if is_html and resp.status_code < 400:
                # A 200 HTML page from an /api/ endpoint means we got bounced
                # to the login page: the session is dead. Don't bury that in
                # 50 KB of markup.
                out["body"] = text[:2_000]
                out["error"] = True
                out["auth_expired"] = True
                out["hint"] = _EXPIRED_HTML_HINT
            elif len(text) > 50_000:
                out["body"] = text[:50_000]
                out["truncated"] = True
            else:
                out["body"] = text
            out["content_type"] = ct
        if resp.status_code >= 400:
            out["error"] = True
        return out

    @contextlib.contextmanager
    def open_file(self, url: str) -> Iterator[httpx.Response]:
        """Stream a school-hosted file, following redirects.

        The cookie goes to the school's own host only. Blackbaud's CDN, and
        any https storage link the school redirects to, is fetched without it.
        Never logs in again; see `download` in files.py for that.
        """
        host = (urlsplit(url.strip()).hostname or "").lower()
        target = url.strip() if self._is_cdn(host) else self._resolve_path(url)
        with httpx.Client(timeout=self._client.timeout) as public:
            for _ in range(6):
                parts = urlsplit(urljoin(f"{self.base_url}/", target))
                own = (parts.hostname or "").lower() == self._host
                if parts.scheme != "https":
                    raise RequestBoundaryError("Refusing a non-https file redirect.")
                sender = self._client if own else public
                with sender.stream(
                    "GET", parts.geturl(), follow_redirects=False
                ) as resp:
                    if not resp.is_redirect:
                        yield resp
                        return
                    target = urljoin(str(resp.url), resp.headers["location"])
        raise SessionError("Too many redirects while fetching the file.")

    @staticmethod
    def _is_cdn(host: str) -> bool:
        return host.endswith(_CDN_SUFFIX)

    def recover_session(self, generation: int) -> bool:
        """After a file request got a login page: log in again if that helps."""
        if self._refused_while_alive(generation):
            return False
        return self._try_auto_refresh(generation)

    @property
    def generation(self) -> int:
        return self._generation

    def close(self) -> None:
        self._client.close()


def _mark_denied(out: dict[str, Any]) -> dict[str, Any]:
    """Relabel an "expired" result whose session turned out to be alive."""
    html = out.pop("auth_expired", False)
    out["error"] = True
    out["access_denied"] = not html
    out["hint"] = _NOT_JSON_HINT if html else _DENIED_HINT
    return out


def resolve_request_path(path: str, allowed_host: str) -> str:
    """Normalize a request path, refusing to leak the session off-site.

    Relative paths pass through (with a leading slash added). Absolute and
    protocol-relative URLs are only allowed when they point at the school's
    own host over https — anything else (other hosts, plain http) would
    expose the session cookie.
    """
    path = path.strip()
    parts = urlsplit(path)
    if parts.scheme or parts.netloc:
        if parts.scheme not in ("", "https") or (parts.netloc.lower() != allowed_host):
            raise UserError(
                f"Refusing to send the session cookie to {path!r}: only "
                f"https://{allowed_host} is allowed. Use a path like '/api/...'."
            )
        return path
    if not path.startswith("/"):
        return "/" + path
    return path


def default_cookie_path() -> Path:
    """Default location for the cookie file produced by the refresh script."""
    return Path.home() / ".myschoolapp-mcp" / "cookie.txt"


def load_env_file() -> Path | None:
    """Find and load .env from several reasonable locations.

    Order: $MSA_ENV_FILE, cwd, ~/.myschoolapp-mcp/.env, then walk up from
    this file's location looking for a project root (a directory containing
    pyproject.toml). The walk is capped at a few levels so a pip-installed
    package doesn't scan all the way to /.

    Returns the loaded path, or None if python-dotenv is unavailable or no
    .env file was found.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return None

    candidates: list[Path] = []
    override = os.environ.get("MSA_ENV_FILE")
    if override:
        candidates.append(Path(override))
    with contextlib.suppress(OSError):
        candidates.append(Path.cwd() / ".env")
    candidates.append(Path.home() / ".myschoolapp-mcp" / ".env")
    here = Path(__file__).resolve()
    for parent in list(here.parents)[:4]:
        candidates.append(parent / ".env")
        if (parent / "pyproject.toml").exists():
            break

    seen: set[Path] = set()
    for p in candidates:
        if p in seen:
            continue
        seen.add(p)
        if p.exists():
            load_dotenv(p, override=False)
            return p
    return None


def _load_cookies(
    cookies: dict[str, str] | str | None, allowed_host: str | None = None
) -> dict[str, str]:
    if isinstance(cookies, dict):
        return cookies
    if isinstance(cookies, str):
        parsed = _parse_cookie_header(cookies)
        if not parsed:
            raise SessionError("Cookie string contained no name=value pairs.")
        return parsed

    raw = os.environ.get("MSA_COOKIE")
    if raw:
        parsed = _parse_cookie_header(raw)
        if not parsed:
            raise SessionError("MSA_COOKIE contained no name=value pairs.")
        return parsed

    path_str = os.environ.get("MSA_COOKIES_FILE")
    path = Path(path_str) if path_str else default_cookie_path()
    if path.exists():
        return _load_cookies_from_file(path, allowed_host=allowed_host)

    raise SessionError(
        "No cookies provided. Either:\n"
        "  - Set MSA_COOKIE (raw 'k=v; k2=v2' header), or\n"
        "  - Set MSA_COOKIES_FILE to a cookies file "
        "(JSON / Netscape / raw header), or\n"
        "  - Run `myschoolapp-mcp-refresh` to generate "
        f"{default_cookie_path()}."
    )


def _parse_cookie_header(s: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in s.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, _, v = part.partition("=")
        out[k.strip()] = v.strip()
    return out


def _cookie_domain_matches(domain: str | None, allowed_host: str | None) -> bool:
    if not allowed_host or not domain:
        return True  # Raw headers and older exports contain no scope metadata.
    domain = domain.lstrip(".").lower()
    return allowed_host == domain or allowed_host.endswith(f".{domain}")


def _load_cookies_from_file(
    path: Path, allowed_host: str | None = None
) -> dict[str, str]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise SessionError(f"Cookie file {path} is empty.")

    if text.startswith(("{", "[")):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise SessionError(
                f"Cookie file {path} looks like JSON but failed to parse: {e}"
            ) from e
        if isinstance(data, dict):
            out = {str(k): str(v) for k, v in data.items()}
        elif isinstance(data, list):
            # Browser-export format: [{"name": "...", "value": "...", ...}, ...]
            out = {
                str(entry["name"]): str(entry["value"])
                for entry in data
                if isinstance(entry, dict)
                and "name" in entry
                and "value" in entry
                and _cookie_domain_matches(entry.get("domain"), allowed_host)
            }
        else:
            raise SessionError(
                f"Unsupported cookie JSON shape in {path}: {type(data).__name__}"
            )
    elif "\t" in text:
        # Netscape cookies.txt: domain/flag/path/secure/expiry/name/value
        out = {}
        for line in text.splitlines():
            if line.startswith("#HttpOnly_"):
                line = line.removeprefix("#HttpOnly_")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and _cookie_domain_matches(parts[0], allowed_host):
                out[parts[5]] = parts[6]
    else:
        # Raw Cookie header format: "name=value; name2=value2; ..."
        # (matches the cookie.txt output of the refresh script)
        out = _parse_cookie_header(text)

    if not out:
        raise SessionError(f"No cookies could be parsed from {path}.")
    return out
