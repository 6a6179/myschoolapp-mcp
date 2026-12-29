"""Assignment detail regressions using synthetic response wrappers only."""

from unittest.mock import Mock, patch

import httpx
import pytest

with patch("myschoolapp_mcp.client.load_env_file", return_value=None):
    from myschoolapp_mcp import server


@pytest.fixture
def detail_client(monkeypatch):
    client = Mock(base_url="https://school.myschoolapp.com")
    monkeypatch.setattr(server, "_get_client", lambda: client)
    monkeypatch.setenv("MSA_STUDENT_ID", "123")
    return client


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize(
    "response",
    [
        {"status": 403, "error": True, "body": {"message": "Forbidden"}},
        {"status": 403, "body": {"RubricId": 17}},
        {"status": 200, "error": "expired", "body": {"RubricId": 17}},
    ],
)
def test_detail_failure_preserves_wrapper_without_rubric_requests(
    detail_client, response, full
):
    detail_client.request.return_value = response

    assert server.assignment_detail(42, include_rubric=True, full=full) == {
        "detail": response
    }
    detail_client.request.assert_called_once()


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 403, "error": True, "body": {"message": "Forbidden"}},
        {"status": 503, "body": {"message": "Unavailable"}},
        {"status": 200, "error": "invalid", "body": {}},
    ],
)
def test_rubric_definition_failure_keeps_detail(detail_client, failure):
    detail_client.request.side_effect = [
        {"status": 200, "body": {"ShortDescription": "Essay", "RubricId": 17}},
        failure,
        {"status": 200, "body": [{"SkillName": "Clarity", "Points": 3}]},
    ]

    result = server.assignment_detail(42, include_rubric=True)

    assert result["assignment"]["title"] == "Essay"
    assert list(result["rubric"]) == ["error"]
    assert "rubric unavailable" in result["rubric"]["error"]


@pytest.mark.parametrize(
    "failure",
    [
        {"status": 403, "error": True, "body": {"message": "Forbidden"}},
        {"status": 503, "body": []},
        {"status": 200, "error": "invalid", "body": []},
        {"status": 200, "body": "unexpected results"},
    ],
)
def test_rubric_results_failure_keeps_detail_and_definition(detail_client, failure):
    detail_client.request.side_effect = [
        {"status": 200, "body": {"ShortDescription": "Essay", "RubricId": 17}},
        {"status": 200, "body": {"RubricId": 17, "Name": "Writing"}},
        failure,
    ]

    result = server.assignment_detail(42, include_rubric=True)

    assert result["assignment"]["title"] == "Essay"
    assert result["rubric"]["name"] == "Writing"
    assert "scores unavailable" in result["rubric"]["results_error"]


@pytest.mark.parametrize("rubric_id", [-2147483648, "-2147483648", -1, 0, "0", None])
def test_no_value_rubric_ids_skip_rubric_requests(detail_client, rubric_id):
    detail_client.request.return_value = {
        "status": 200,
        "body": {"ShortDescription": "Essay", "RubricId": rubric_id},
    }

    result = server.assignment_detail(42, include_rubric=True)

    assert result["assignment"]["title"] == "Essay"
    assert "rubric" not in result
    detail_client.request.assert_called_once()


@pytest.mark.parametrize("failed_component", ["definition", "results"])
@pytest.mark.parametrize("failure_type", [httpx.ConnectError, RuntimeError])
def test_rubric_transport_failure_keeps_available_components(
    detail_client, failed_component, failure_type
):
    definition = {"status": 200, "body": {"RubricId": 17, "Name": "Writing"}}
    results = {"status": 200, "body": [{"SkillName": "Clarity", "Points": 3}]}
    failure = failure_type("synthetic request failure")
    detail_client.request.side_effect = [
        {"status": 200, "body": {"ShortDescription": "Essay", "RubricId": 17}},
        failure if failed_component == "definition" else definition,
        failure if failed_component == "results" else results,
    ]

    result = server.assignment_detail(42, include_rubric=True)

    assert result["assignment"]["title"] == "Essay"
    if failed_component == "definition":
        assert "transport failure" in result["rubric"]["error"]
    else:
        assert result["rubric"]["name"] == "Writing"
        assert "transport failure" in result["rubric"]["results_error"]
    assert detail_client.request.call_count == 3


def test_full_detail_keeps_raw_component_wrappers(detail_client):
    detail = {
        "status": 200,
        "body": {"ShortDescription": "Essay", "RubricId": 17, "ExtraField": 5},
    }
    rubric = {"status": 403, "error": True, "body": {"message": "Forbidden"}}
    results = {"status": 200, "body": []}
    detail_client.request.side_effect = [detail, rubric, results]

    assert server.assignment_detail(42, include_rubric=True, full=True) == {
        "detail": detail,
        "rubric": rubric,
        "rubric_results": results,
    }


def graded(**changes):
    return {
        "AssignmentIndexId": 42,
        "ShortDescription": "<p>Test&#160;1</p>",
        "MaxPoints": 100.0,
        "AssignmentGrade": {
            "GradebookGrade": 0.0,
            "GradedComment": "<div>See me</div>",
            "AssignmentStatusType": 4,
        },
        **changes,
    }


def test_score_and_comment_are_returned(detail_client):
    detail_client.request.return_value = {"status": 200, "body": graded()}
    out = server.assignment_detail(42)["assignment"]
    assert out["title"] == "Test 1"
    assert out["status"] == "Graded"
    assert out["points_earned"] == 0.0  # a real zero
    assert out["comment"] == "See me"
    assert "late" not in out and "submission" not in out


def test_unpublished_score_and_comment_stay_hidden(detail_client):
    body = graded(PublishGradebookGrade=False, PublishGradebookComment=False)
    detail_client.request.return_value = {"status": 200, "body": body}
    out = server.assignment_detail(42)["assignment"]
    assert "points_earned" not in out and "comment" not in out


def test_rubric_scores_are_matched_to_their_criteria(detail_client):
    definition = {
        "Name": "Essay rubric",
        "Skills": [
            {"Id": 2, "Name": "Style", "SortOrder": 2, "Levels": []},
            {
                "Id": 1,
                "Name": "Thesis",
                "SortOrder": 1,
                "Levels": [
                    {"Id": 11, "Name": "Weak", "SortOrder": 1, "Points": "0"},
                    {"Id": 12, "Name": "Strong", "SortOrder": 2, "Points": "1"},
                ],
            },
        ],
    }
    detail_client.request.side_effect = [
        {"status": 200, "body": graded(RubricId=17)},
        {"status": 200, "body": definition},
        {"status": 200, "body": [{"SkillId": 1, "LevelId": 12, "Points": 1.0}]},
    ]
    rubric = server.assignment_detail(42, include_rubric=True)["rubric"]
    assert rubric["name"] == "Essay rubric"
    thesis, style = rubric["criteria"]
    assert (thesis["name"], thesis["points_earned"]) == ("Thesis", 1.0)
    assert thesis["level_earned"] == "Strong"
    assert style == {"name": "Style"}


def test_online_submission_says_whether_anything_was_handed_in(detail_client):
    detail_client.request.return_value = {
        "status": 200,
        "body": graded(DropboxInd=True, DropboxNumFiles=3, CanResubmit=True),
    }
    submission = server.assignment_detail(42)["assignment"]["submission"]
    assert submission == {
        "method": "dropbox",
        "submitted": False,
        "max_files": 3,
        "can_resubmit": True,
    }

    detail_client.request.return_value["body"]["SubmissionResults"] = [
        {"FileName": "", "Detail": "<p>typed in</p>", "DownloadUrl": "/no/file"},
        {"FileName": "essay.docx", "DownloadUrl": "/app/file/1"},
    ]
    submission = server.assignment_detail(42)["assignment"]["submission"]
    assert submission["submitted"] is True
    assert submission["files"] == [
        {"text": "typed in"},
        {"name": "essay.docx", "url": "https://school.myschoolapp.com/app/file/1"},
    ]
