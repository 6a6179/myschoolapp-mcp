"""Downloads and report cards: real client, fake transport, temporary folder."""

import httpx
import pytest

from myschoolapp_mcp import files, server
from myschoolapp_mcp.client import MyschoolappClient

HOST = "school.myschoolapp.com"
LOGIN_PAGE = {"content-type": "text/html; charset=utf-8"}


@pytest.fixture
def web(monkeypatch, tmp_path):
    """serve(handler) installs a client whose every request goes to handler."""
    monkeypatch.setenv("MSA_DOWNLOAD_DIR", str(tmp_path / "dl"))
    monkeypatch.setenv("MSA_STUDENT_ID", "123")
    monkeypatch.setenv("MSA_SCHOOL_YEAR", "2026 - 2027")
    monkeypatch.setattr(files, "_REPORT_POLL_S", 0)
    original = httpx.Client

    def serve(handler):
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
        )
        client = MyschoolappClient(subdomain="school", cookies={"t": "secret"})
        monkeypatch.setattr(server, "_get_client", lambda: client)
        return client

    return serve


def pdf(content=b"%PDF", name="Report.pdf"):
    return httpx.Response(
        200,
        content=content,
        headers={
            "content-type": "application/pdf",
            "content-disposition": f'inline; filename="{name}"',
        },
    )


def test_saves_under_the_servers_name_and_only_once(web, tmp_path):
    web(lambda request: pdf())
    first = server.download_file("/ftpimages/1/download_9.pdf")
    assert first["name"] == "Report.pdf" and first["size_bytes"] == 4
    assert (tmp_path / "dl" / "Report.pdf").read_bytes() == b"%PDF"
    assert server.download_file("/ftpimages/1/download_9.pdf")["path"] == first["path"]
    assert len(list((tmp_path / "dl").iterdir())) == 1


def test_never_overwrites_a_different_file(web, tmp_path):
    web(lambda request: pdf(request.url.path.encode()))
    server.download_file("/one")
    assert server.download_file("/two")["name"] == "Report (2).pdf"
    assert (tmp_path / "dl" / "Report.pdf").read_bytes() == b"/one"


def test_files_are_private(web, tmp_path):
    web(lambda request: pdf())
    server.download_file("/x")
    assert (tmp_path / "dl").stat().st_mode & 0o777 == 0o700
    assert (tmp_path / "dl" / "Report.pdf").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("asked", "saved"),
    [
        ("notes", "notes.pdf"),  # keeps the real extension
        ("../../.bashrc", "bashrc.pdf"),
        ("..\\..\\evil.exe", "evil.exe"),
        ("a:b?c.pdf", "a_b_c.pdf"),
        ("/", "download.pdf"),
        ("n" * 300 + ".pdf", "n" * 120 + ".pdf"),
    ],
)
def test_chosen_names_cannot_leave_the_folder(web, tmp_path, asked, saved):
    web(lambda request: pdf())
    out = server.download_file("/x", asked)
    assert out["path"] == str(tmp_path / "dl" / saved)


def test_cookie_stays_on_the_schools_host(web):
    seen = {}

    def handler(request):
        seen[request.url.host] = request.headers.get("cookie")
        if request.url.host == HOST:
            return httpx.Response(302, headers={"location": "https://files.example/f"})
        return pdf()

    web(handler)
    server.download_file("/x")
    assert seen == {HOST: "t=secret", "files.example": None}

    seen.clear()
    server.download_file("//bbk12e1-cdn.myschoolcdn.com/1/photo/p.jpg")
    assert seen == {"bbk12e1-cdn.myschoolcdn.com": None}


@pytest.mark.parametrize(
    "url",
    [
        "https://files.example/x.pdf",
        "https://myschoolcdn.com.evil.example/x",
        "https://evilmyschoolcdn.com/x",
        "file:///etc/passwd",
    ],
)
def test_other_hosts_are_refused_before_anything_is_sent(web, url):
    web(lambda request: pytest.fail("sent a request"))
    with pytest.raises(server.UserError, match="Refusing"):
        server.download_file(url)


def test_insecure_redirects_are_refused(web):
    web(lambda r: httpx.Response(302, headers={"location": f"http://{HOST}/x"}))
    with pytest.raises(server.UserError, match="non-https"):
        server.download_file("/x")


def test_a_login_page_is_not_saved_as_the_file(web, tmp_path):
    def handler(request):
        if request.url.path == "/api/webapp/userstatus":
            return httpx.Response(200, json={"TokenValid": True})
        return httpx.Response(200, text="<html>", headers=LOGIN_PAGE)

    web(handler)
    with pytest.raises(server.SessionError, match="did not return a file"):
        server.download_file("/x.pdf")
    assert list((tmp_path / "dl").iterdir()) == []


def test_an_expired_session_is_renewed_once(web):
    def handler(request):
        fresh = "t=new" in request.headers["cookie"]
        if request.url.path == "/api/webapp/userstatus":
            return httpx.Response(200, json={"TokenValid": fresh})
        if fresh:
            return pdf()
        return httpx.Response(200, text="<html>", headers=LOGIN_PAGE)

    logins = []
    client = web(handler)
    client.refresh_hook = lambda: logins.append(1) or {"t": "new"}
    assert server.download_file("/x.pdf")["name"] == "Report.pdf"
    assert len(logins) == 1


def test_oversized_and_failed_downloads_leave_nothing_behind(web, tmp_path):
    client = web(lambda request: pdf(b"x" * 2048))
    with pytest.raises(server.UserError, match="larger than"):
        files.download(client, "/x", max_bytes=1024)
    web(lambda request: httpx.Response(404))
    with pytest.raises(server.SessionError, match="404"):
        server.download_file("/x")
    assert list((tmp_path / "dl").iterdir()) == []


# ---------------------------------------------------------------------------
# Report cards
# ---------------------------------------------------------------------------

MODERN = {"ReportCardTemplateId": 7, "Name": "S1 Interim", "OnHold": False}
LEGACY = {
    "performance_type": "Report",
    "performance_description": "Trimester 1 Report Card",
    "Id": 25,
    "format": 1,
    "rc_type": 0,
    "show_landscape": False,
    "num_terms": 1,
    "TaskEnabled": 1,
    "school_year_label": "2025 - 2026",
}


@pytest.fixture
def reports(web):
    """The school's report endpoints; .posted collects the render jobs."""

    class Reports:
        modern, legacy, states = [MODERN], [LEGACY], [1, 2, 3]

        def __init__(self):
            self.posted = []

        def __call__(self, request):
            path = request.url.path
            if path.endswith("StudentReportCardTemplateList"):
                return httpx.Response(200, json=self.modern)
            if path.endswith("ParentStudentUserPerformance/"):
                other = {**LEGACY, "performance_type": "Transcript"}
                return httpx.Response(200, json=[*self.legacy, other])
            if path.endswith("StudentTranscriptTemplateList"):
                return httpx.Response(200, json=[])
            if path == "/api/security/csrftoken":
                return httpx.Response(200, json="token")
            if request.method == "POST":
                assert request.headers["RequestVerificationToken"] == "token"
                self.posted.append((path, httpx.Response(200, content=request.content)))
                return httpx.Response(200, json=99)
            if "Poll" in path:
                state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
                return httpx.Response(200, json={"Status": state})
            assert path.endswith("Job/99")
            return pdf(name="3d997e34.pdf")

    fake = Reports()
    fake.states = [1, 2, 3]
    web(fake)
    return fake


def test_without_a_name_reports_are_listed(reports):
    out = server.report_card()
    assert out["body"] == ["S1 Interim", "Trimester 1 Report Card"]
    assert reports.posted == []


def test_modern_report_is_rendered_like_the_site_does(reports):
    out = server.report_card("interim")
    assert out["name"] == "S1 Interim 2026 - 2027.pdf"
    [(path, job)] = reports.posted
    assert path == "/api/Report/ActiveReportJob"
    assert job.json() == {
        "ReportId": "7",
        "ReportParameters": "|2026 - 2027|1|123|0|1|1",
        "Format": "pdf",
        "Type": "0",
        "IsActiveReport": True,
    }


def test_past_report_is_rendered_like_the_site_does(reports):
    server.report_card("Trimester 1 Report Card", "2025 - 2026")
    [(path, job)] = reports.posted
    assert path == "/api/Report/ReportJob"
    assert job.json() == {
        "ReportId": "162",
        "ReportParameters": "|123|25|2025 - 2026|User|1|0|1|8|0|:,:123:,:",
        "Format": "pdf",
        "GeneralReport": True,
    }


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"modern": [{**MODERN, "OnHold": True}], "legacy": []}, "on hold"),
        ({"modern": [], "legacy": [{**LEGACY, "TaskEnabled": 0}]}, "turned off"),
        ({"modern": [], "legacy": [{**LEGACY, "rc_type": 3}]}, "can't open"),
    ],
)
def test_reports_the_school_withholds_are_not_requested(reports, change, message):
    vars(reports).update(change)
    with pytest.raises(server.UserError, match=message):
        server.report_card("t")
    assert reports.posted == []


def test_unclear_names_list_the_choices(reports):
    with pytest.raises(server.UserError, match=r"Several.*S1 Interim; Trimester 1"):
        server.report_card("r")
    with pytest.raises(server.UserError, match=r"No report matches.*S1 Interim"):
        server.report_card("transcript")


def test_a_failed_render_is_reported(reports):
    reports.states = [1, 4]
    with pytest.raises(server.SessionError, match="failed to render"):
        server.report_card("interim")


def test_a_render_that_never_finishes_gives_up(reports, monkeypatch):
    monkeypatch.setattr(files, "_REPORT_TIMEOUT_S", 0.01)
    reports.states = [1]
    with pytest.raises(server.SessionError, match="still rendering"):
        server.report_card("interim")
