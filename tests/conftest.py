"""Shared fixtures. Tests never see the developer's own session or settings."""

import os
from datetime import date
from unittest.mock import patch

import pytest

# Importing the server loads .env; keep real credentials out of the tests.
with patch("myschoolapp_mcp.client.load_env_file", return_value=None):
    from myschoolapp_mcp import concurrency, server


@pytest.fixture(autouse=True)
def clean_settings(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("MSA_", "SCHOOL_")) or name in ("HEADLESS", "TIMEOUT"):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def requests_in_order(monkeypatch):
    """One worker, so canned responses are consumed in the order of the calls."""
    monkeypatch.setattr(concurrency, "MAX_WORKERS", 1)


class FakeSchool:
    """A client that looks its answers up by path.

    An answer is a body, a whole {"status": ...} response, an exception to
    raise, or a function of the request's params returning any of those.
    """

    subdomain = "school"
    base_url = "https://school.myschoolapp.com"
    terms = "/api/DataDirect/StudentGroupTermList/"

    def __init__(self):
        self.routes = {}
        self.calls = []

    def __setattr__(self, name, value):
        if name == "routes":  # Most tools look up the current term first.
            term = {"OfferingType": 1, "DurationId": 7, "CurrentInd": 1}
            value = {self.terms: [term], **value}
        super().__setattr__(name, value)

    def request(self, method, path, params=None, **kwargs):
        self.calls.append((method, path, params or {}, kwargs))
        answer = self.routes[path]
        if callable(answer):
            answer = answer(params or {})
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, dict) and "status" in answer:
            return answer
        return {"status": 200, "url": path, "body": answer}

    def params(self, path):
        """The params of every request to this path."""
        return [params for _, called, params, _ in self.calls if called == path]


@pytest.fixture
def school(monkeypatch):
    fake = FakeSchool()
    monkeypatch.setattr(server, "_get_client", lambda: fake)
    monkeypatch.setenv("MSA_STUDENT_ID", "123")
    monkeypatch.setenv("MSA_SCHOOL_YEAR", "2026 - 2027")
    monkeypatch.setattr(server, "_today", lambda: date(2026, 12, 9))  # a Wednesday
    return fake
