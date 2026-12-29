"""Grade math: weighting, factors, total points, drops, extra credit, checking."""

import pytest

from myschoolapp_mcp import server
from myschoolapp_mcp.formatting import SENTINEL

CLASSES = "/api/datadirect/ParentStudentUserClassesGet"
HYDRATE = "/api/gradebook/hydrategradebook"
SETUP = "/api/gradebook/SetupGet"
PERIOD = 3


def listed(*section_ids):
    return [
        {
            "leadsectionid": sid,
            "markingperiodid": PERIOD,
            "sectionidentifier": f"Class {sid}",
            "groupownername": "Teacher",
            "currentterm": "1st Semester",
        }
        for sid in section_ids
    ]


def assignment(aid, category, weight, max_points, *, title="Work", **changes):
    return {
        "AssignmentId": aid,
        "AssignmentIndexId": aid * 10,
        "AssignmentTypeId": category,
        "AssignmentType": category,
        "Weight": weight,
        "MaxPoints": max_points,
        "Factor": 1.0,
        "NumberToDrop": SENTINEL,
        "IncCumGrade": True,
        "ExtraCredit": False,
        "PublishGrade": True,
        "AbbrDescription": title,
        "DateDue": "09/10",
        "SortDateDue": "9/10/2026 8:00 AM",
        **changes,
    }


def score(aid, earned=None, **changes):
    """Ungraded work omits PointsEarned entirely: mirror that, don't null it."""
    row = {"AssignmentId": aid, "AssignmentIndexId": aid * 10, **changes}
    return row if earned is None else {**row, "PointsEarned": earned}


def gradebook(assignments, scores, posted=None, method=None):
    return {
        "Assignments": assignments,
        "Summary": {"CalculationMethod": method},
        "Roster": [
            {
                "StudentUserId": "123",
                "SectionGrade": posted,
                "AssignmentGrades": scores,
            }
        ],
    }


def setup_row(category, weight, *, method=3, drop=SENTINEL, period=PERIOD):
    return {
        "MarkingPeriodId": period,
        "AssignmentTypeId": category,
        "AssignmentType": f"{category} (Abbr)",
        "Weight": weight,
        "NumToDrop": drop,
        "CalcMethod": method,
    }


@pytest.fixture
def breakdown(school):
    """Run the tool on one class and return its row."""

    def run(assignments, scores, posted=None, *, method=None, setup=(), **kwargs):
        school.routes = {
            CLASSES: listed(11),
            HYDRATE: gradebook(assignments, scores, posted, method),
            SETUP: list(setup),
        }
        return server.grade_breakdown(duration_id=1, **kwargs)["body"][0]

    return run


def by_name(row):
    return {c["category"]: c for c in row["categories"]}


def test_weights_normalize_when_they_do_not_sum_to_100(breakdown):
    """A 7/63 raw split counts as 10%/90%."""
    row = breakdown(
        [assignment(1, "Minor", 7.0, 10.0), assignment(2, "Major", 63.0, 100.0)],
        [score(1, 10.0), score(2, 86.0)],
        posted=87.4,
    )
    assert row["verified"] is True
    assert row["computed_grade"] == pytest.approx(87.4)
    assert by_name(row)["Minor"]["counts_now_pct"] == pytest.approx(10.0)
    assert by_name(row)["Major"]["counts_now_pct"] == pytest.approx(90.0)
    assert by_name(row)["Major"]["contribution"] == pytest.approx(77.4)


def test_factor_scales_both_earned_and_possible(breakdown):
    """A teacher can count a 100-point quiz as 25 points."""
    row = breakdown(
        [
            assignment(1, "Major", 100.0, 100.0),
            assignment(2, "Major", 100.0, 100.0, Factor=0.25),
        ],
        [score(1, 90.0), score(2, 40.0)],
        posted=80.0,  # (90 + 10) / 125; ignoring the factor would give 65
    )
    assert row["verified"] is True
    assert row["categories"][0]["points_possible"] == pytest.approx(125.0)


def test_total_points_class_ignores_weights(breakdown):
    row = breakdown(
        [
            assignment(1, "Homework", None, 97.0),
            assignment(2, "Project", None, 390.0),
            assignment(3, "Quiz", None, 60.0),
            assignment(4, "Exam", 0.0, 125.0, title="Midterm"),
        ],
        [score(1, 97.0), score(2, 371.0), score(3, 48.0)],
        posted=94.33,
        method=1,
    )
    assert row["calculation"] == "total points"
    assert row["verified"] is True
    assert by_name(row)["Project"]["counts_now_pct"] == pytest.approx(71.3)
    assert "weight" not in by_name(row)["Project"]


@pytest.mark.parametrize("weight", [None, 50.0])
def test_unstated_method_is_recognized_by_what_fits(breakdown, weight):
    row = breakdown(
        [assignment(1, "A", weight, 10.0), assignment(2, "B", weight, 90.0)],
        [score(1, 5.0), score(2, 90.0)],
        posted=95.0,
    )
    assert row["calculation"] == "total points"
    assert row["verified"] is True


def test_unverified_when_computed_diverges_from_posted(breakdown, school):
    row = breakdown([assignment(1, "Work", 50.0, 10.0)], [score(1, 5.0)], posted=93.0)
    assert row["verified"] is False
    assert row["delta"] == pytest.approx(-43.0)
    assert "don't add up" in server.grade_breakdown(duration_id=1)["note"]


def test_no_posted_grade_is_not_reported_as_a_mismatch(breakdown):
    row = breakdown([assignment(1, "Homework", 0.0, 10.0)], [score(1, 10.0)])
    assert row["posted_grade"] is None
    assert row["delta"] is None
    assert row["note"] == "no grade posted for this class yet"
    assert "note" not in server.grade_breakdown(duration_id=1)


def test_drop_lowest_removes_worst_ratio_not_worst_points(breakdown):
    """5/10 goes before 80/100."""
    row = breakdown(
        [
            assignment(1, "Quiz", 100.0, 10.0, NumberToDrop=1, title="Small"),
            assignment(2, "Quiz", 100.0, 100.0, NumberToDrop=1, title="Big"),
        ],
        [score(1, 5.0), score(2, 80.0)],
        posted=80.0,
    )
    category = row["categories"][0]
    assert category["drop_lowest"] == 1
    assert category["dropped"] == [{"title": "Small", "score": "5/10"}]
    assert row["verified"] is True


def test_the_schools_own_record_of_dropped_scores_wins(breakdown):
    row = breakdown(
        [
            assignment(1, "Quiz", 100.0, 10.0, NumberToDrop=1, title="Tied, kept"),
            assignment(2, "Quiz", 100.0, 20.0, NumberToDrop=1, title="Tied, dropped"),
            assignment(3, "Quiz", 100.0, 10.0, NumberToDrop=1),
        ],
        [score(1, 5.0), score(2, 10.0, Dropped=True), score(3, 10.0)],
        posted=75.0,
    )
    assert [d["title"] for d in row["categories"][0]["dropped"]] == ["Tied, dropped"]
    assert row["verified"] is True


def test_drop_is_skipped_when_it_would_empty_the_category(breakdown):
    row = breakdown(
        [assignment(1, "Quiz", 100.0, 10.0, NumberToDrop=2)],
        [score(1, 7.0)],
        posted=70.0,
    )
    assert "dropped" not in row["categories"][0]
    assert row["verified"] is True


def test_extra_credit_adds_points_without_adding_possible(breakdown):
    row = breakdown(
        [
            assignment(1, "Work", 100.0, 10.0),
            assignment(2, "Work", 100.0, 5.0, ExtraCredit=True),
        ],
        [score(1, 10.0), score(2, 5.0)],
        posted=150.0,
    )
    assert row["categories"][0]["points_possible"] == pytest.approx(10.0)
    assert row["verified"] is True


def test_exempt_work_is_excluded_from_both_earned_and_ungraded(breakdown):
    row = breakdown(
        [assignment(1, "Work", 100.0, 10.0), assignment(2, "Work", 100.0, 10.0)],
        [score(1, 9.0), score(2, Exempt=True)],
        posted=90.0,
    )
    assert row["categories"][0]["points_possible"] == pytest.approx(10.0)
    assert row["categories"][0]["ungraded_count"] == 0
    assert row["ungraded"] == []


def test_non_cumulative_assignments_are_ignored(breakdown):
    row = breakdown(
        [
            assignment(1, "Work", 100.0, 10.0),
            assignment(2, "Work", 100.0, 999.0, IncCumGrade=False),
        ],
        [score(1, 10.0), score(2, 0.0)],
        posted=100.0,
    )
    assert row["verified"] is True


def test_a_score_the_teacher_has_not_published_is_not_revealed(breakdown):
    row = breakdown(
        [
            assignment(1, "Work", 100.0, 10.0),
            assignment(2, "Work", 100.0, 10.0, title="Secret", PublishGrade=False),
        ],
        [score(1, 10.0), score(2, 3.0, Comment="Oh dear")],
        posted=100.0,
    )
    assert row["categories"][0]["points_earned"] == pytest.approx(10.0)
    assert [u["title"] for u in row["ungraded"]] == ["Secret"]
    assert server.recent_grades(days=365)["count"] == 1


def test_ungraded_category_holds_no_weight_until_first_grade(breakdown):
    """An empty exam category must not dilute the grade to 0."""
    row = breakdown(
        [assignment(1, "HW", 20.0, 10.0), assignment(2, "Test", 60.0, 100.0)],
        [score(1, 10.0)],
        posted=100.0,
    )
    assert row["verified"] is True
    assert by_name(row)["Test"]["counts_now_pct"] == 0.0
    assert by_name(row)["Test"]["ungraded_points"] == pytest.approx(100.0)
    assert row["not_counted_yet"] == {"Test": 60.0}


def test_setup_reveals_a_category_without_assignments(breakdown):
    row = breakdown(
        [assignment(1, "Major", 63.0, 100.0)],
        [score(1, 90.0)],
        posted=90.0,
        setup=[
            setup_row("Major", 63.0),
            setup_row("Midterm Exam", 30.0),
            setup_row("Final Exam", 30.0, period=PERIOD + 1),  # next semester
            setup_row("Unused", 0.0),
        ],
    )
    assert row["not_counted_yet"] == {"Midterm Exam": 30.0}
    assert set(by_name(row)) == {"Major", "Midterm Exam"}


def test_ungraded_work_is_listed_with_its_due_date(breakdown):
    row = breakdown(
        [
            assignment(1, "Minor", 7.0, 10.0),
            assignment(2, "Minor", 7.0, 10.0, title="Old", Factor=0.5),
            assignment(
                3, "Major", 63.0, 100.0, title="Far", SortDateDue="9/10/2099 8:00 AM"
            ),
        ],
        [score(1, 10.0)],
        posted=100.0,
    )
    assert by_name(row)["Minor"]["ungraded_points"] == pytest.approx(5.0)
    old, far = row["ungraded"]
    assert (old["title"], old["past_due"], old["factor"]) == ("Old", True, 0.5)
    assert far["due"] == "Thu 2099-09-10 8:00 AM"
    assert "past_due" not in far


def test_include_ungraded_false_omits_the_list(breakdown):
    row = breakdown([assignment(1, "Work", 100.0, 10.0)], [], include_ungraded=False)
    assert "ungraded" not in row
    assert row["categories"][0]["ungraded_count"] == 1


def test_failures_mark_only_their_class(school):
    good = gradebook([assignment(1, "Work", 100.0, 10.0)], [score(1, 10.0)], 100.0)
    school.routes = {
        CLASSES: listed(11, 12),
        HYDRATE: lambda p: (
            {"status": 403, "body": {}} if p["sectionId"] == 11 else good
        ),
        SETUP: RuntimeError("the setup endpoint is optional"),
    }
    result = server.grade_breakdown(duration_id=1)

    assert (result["status"], result["partial"]) == (207, True)
    failed, fine = result["body"]
    assert "gradebook unavailable" in failed["error"]
    assert fine["verified"] is True


class TestPickingAClass:
    ROWS = [  # noqa: RUF012
        {"leadsectionid": 1, "sectionid": 91, "sectionidentifier": "Adv. Calculus - 1"},
        {"leadsectionid": 2, "sectionid": 92, "sectionidentifier": "Computer Science"},
        {"leadsectionid": 3, "sectionid": 93, "sectionidentifier": "Life Science"},
    ]

    @pytest.mark.parametrize(
        ("wanted", "found"),
        [(1, 1), ("2", 2), (93, 3), ("calc", 1), ("COMP sci", 2), ("life", 3)],
    )
    def test_by_id_or_shortened_name(self, wanted, found):
        assert server._pick_class(self.ROWS, wanted)["leadsectionid"] == found

    @pytest.mark.parametrize(
        ("wanted", "message"),
        [
            ("science", r"Several classes match.*Computer Science \(2\); Life"),
            ("history", r"No class matches.*Adv. Calculus"),
            (999, "No class matches"),
            ("", "No class matches"),
        ],
    )
    def test_otherwise_names_the_choices(self, wanted, message):
        with pytest.raises(server.UserError, match=message):
            server._pick_class(self.ROWS, wanted)
