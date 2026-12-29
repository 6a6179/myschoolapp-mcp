"""What-if and "what do I need" answers, with synthetic gradebooks."""

import pytest
from test_grade_breakdown import (
    CLASSES,
    HYDRATE,
    SETUP,
    assignment,
    gradebook,
    listed,
    score,
    setup_row,
)

from myschoolapp_mcp import server


@pytest.fixture
def project(school):
    def run(assignments, scores, posted, *, method=None, setup=(), **question):
        school.routes = {
            CLASSES: listed(11),
            HYDRATE: gradebook(assignments, scores, posted, method),
            SETUP: list(setup),
        }
        return server.grade_projection(11, duration_id=1, **question)

    return run


# 70% major at 90, 30% exam that is not in the gradebook yet.
EXAM_AHEAD = {
    "assignments": [assignment(1, "Major", 70.0, 100.0, title="Test 1")],
    "scores": [score(1, 90.0)],
    "posted": 90.0,
    "setup": [setup_row("Major", 70.0), setup_row("Midterm Exam", 30.0)],
}


def test_score_needed_on_an_exam_without_an_assignment_yet(project):
    out = project(**EXAM_AHEAD, target=87, solve_for="midterm")
    assert out["solving_for"] == ["Midterm Exam"]
    assert out["needed_percent"] == pytest.approx(80.0)
    assert out["reachable"] is True
    assert out["if_you_score"]["100%"] == pytest.approx(93.0)
    # The rounded answer really does reach the target.
    check = project(**EXAM_AHEAD, what_if={"midterm": out["needed_percent"]})
    assert check["projected_grade"] >= 87


def test_needed_score_is_given_in_points_for_a_real_assignment(project):
    out = project(
        [
            assignment(1, "Major", 100.0, 100.0),
            assignment(2, "Major", 100.0, 50.0, title="Quiz"),
        ],
        [score(1, 90.0)],
        90.0,
        target=88,
        solve_for="Quiz",
    )
    assert out["needed_percent"] == pytest.approx(84.0)
    assert out["needed_points"] == "42/50"


def test_unreachable_target_says_what_the_best_case_is(project):
    out = project(**EXAM_AHEAD, target=95, solve_for="Midterm Exam")
    assert out["reachable"] is False
    assert out["needed_percent"] == pytest.approx(106.67)
    assert out["best_case"] == pytest.approx(93.0)


def test_target_that_cannot_be_missed(project):
    out = project(**EXAM_AHEAD, target=50, solve_for="Midterm Exam")
    assert (out["needed_percent"], out["note"]) == (0.0, "Already secured.")


def test_scores_can_be_percent_or_points(project):
    as_percent = project(**EXAM_AHEAD, what_if={"Midterm Exam": 85})
    assert as_percent["projected_grade"] == pytest.approx(88.5)
    for same in ("85%", "42.5/50", "85"):
        again = project(**EXAM_AHEAD, what_if={"Midterm Exam": same})
        assert again["projected_grade"] == as_percent["projected_grade"]


def test_an_existing_score_can_be_replaced(project):
    out = project(**EXAM_AHEAD, what_if={"Test 1": 100})
    assert out["projected_grade"] == pytest.approx(100.0)
    assert out["not_included"] == ["Midterm Exam"]


def test_what_if_and_solve_for_combine(project):
    out = project(
        [
            assignment(1, "All", 100.0, 100.0),
            assignment(2, "All", 100.0, 100.0, title="Project"),
            assignment(3, "All", 100.0, 100.0, title="Exam"),
        ],
        [score(1, 90.0)],
        90.0,
        what_if={"Project": 80},
        solve_for="Exam",
        target=85,
    )
    assert out["projected_grade"] == pytest.approx(85.0)  # without the exam
    assert out["needed_percent"] == pytest.approx(85.0)
    assert "not_included" not in out


def test_without_a_question_everything_open_is_varied(project):
    out = project(
        [
            assignment(1, "All", 100.0, 100.0),
            assignment(2, "All", 100.0, 100.0, title="A"),
            assignment(3, "All", 100.0, 10.0, title="Bonus", ExtraCredit=True),
        ],
        [score(1, 90.0)],
        90.0,
    )
    assert out["solving_for"] == ["A"]
    assert out["if_you_score"]["70%"] == pytest.approx(80.0)


def test_hypothetical_scores_can_change_what_gets_dropped(project):
    out = project(
        [
            assignment(1, "Quiz", 100.0, 10.0, NumberToDrop=1),
            assignment(2, "Quiz", 100.0, 10.0, NumberToDrop=1),
            assignment(3, "Quiz", 100.0, 10.0, NumberToDrop=1, title="Next"),
        ],
        [score(1, 6.0, Dropped=True), score(2, 9.0)],
        90.0,
        what_if={"Next": 20},
    )
    assert out["projected_grade"] == pytest.approx(75.0)  # 20% goes, 60% returns


def test_a_new_score_in_a_total_points_class_needs_its_size(project):
    book = {
        "assignments": [assignment(1, "Quiz", None, 100.0)],
        "scores": [score(1, 90.0)],
        "posted": 90.0,
        "method": 1,
    }
    with pytest.raises(server.UserError, match="depends on its size"):
        project(**book, what_if={"Quiz": 50})
    out = project(**book, what_if={"Quiz": "50/100"})
    assert out["projected_grade"] == pytest.approx(70.0)


def test_refuses_when_the_posted_grade_cannot_be_rebuilt(project):
    with pytest.raises(server.UserError, match="Not projecting"):
        project([assignment(1, "Work", 100.0, 10.0)], [score(1, 5.0)], 93.0, target=95)


@pytest.mark.parametrize(
    ("question", "message"),
    [
        ({"what_if": {"Pop quiz": 80}}, "Nothing in this class matches"),
        ({"what_if": {"Midterm Exam": "ninety"}}, "Can't read the score"),
        ({"what_if": {"Midterm Exam": "5/0"}}, "Can't read the score"),
        ({"what_if": {"Midterm Exam": "nan"}}, "Can't read the score"),
        ({"what_if": {"Midterm Exam": "5/inf"}}, "Can't read the score"),
        ({"what_if": {"Midterm Exam": -5}}, "Can't read the score"),
        ({"what_if": {"midterm": 80}, "solve_for": "midterm"}, "already has a score"),
        ({"solve_for": "Major"}, "waiting for a grade"),
    ],
)
def test_unclear_questions_are_explained(project, question, message):
    with pytest.raises(server.UserError, match=message):
        project(**EXAM_AHEAD, **question)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"MaxPoints": None}, "has no point value"),
        ({"IncCumGrade": False}, "doesn't count toward the grade"),
    ],
)
@pytest.mark.parametrize(
    "question", [{"what_if": {"20": 80}}, {"solve_for": "20", "target": 95}]
)
def test_work_that_cannot_move_the_grade_is_not_called_unreachable(
    project, change, message, question
):
    with pytest.raises(server.UserError, match=message):
        project(
            [
                assignment(1, "All", 100.0, 10.0),
                assignment(2, "All", 100.0, 10.0, **change),
            ],
            [score(1, 9.0)],
            90.0,
            **question,
        )


def test_says_when_there_is_no_posted_grade_to_check_against(project):
    out = project(**{**EXAM_AHEAD, "posted": None}, what_if={"Midterm Exam": 85})
    assert "No grade is posted" in out["unverified"]
    assert "unverified" not in project(**EXAM_AHEAD, what_if={"Midterm Exam": 85})


def test_ambiguous_titles_are_listed(project):
    with pytest.raises(server.UserError, match="'Lab 1', 'Lab 2'"):
        project(
            [
                assignment(1, "All", 100.0, 10.0),
                assignment(2, "All", 100.0, 10.0, title="Lab 1"),
                assignment(3, "All", 100.0, 10.0, title="Lab 2"),
            ],
            [score(1, 9.0)],
            90.0,
            what_if={"lab": 100},
        )


def test_nothing_left_to_grade(project):
    out = project([assignment(1, "All", 100.0, 10.0)], [score(1, 9.0)], 90.0, target=95)
    assert out["note"] == "Nothing is left to be graded in this class."


def test_an_unreadable_gradebook_is_an_error_not_a_guess(school):
    school.routes = {
        CLASSES: listed(11),
        HYDRATE: {"status": 403, "access_denied": True, "body": {}},
        SETUP: [],
    }
    out = server.grade_projection(11, target=90, duration_id=1)
    assert out["status"] == 502
    assert "not allowed by the school" in out["error"]
