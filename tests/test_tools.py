"""The remaining tools, from synthetic responses. Today is Wed 2026-12-09."""

import asyncio
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from myschoolapp_mcp import server
from myschoolapp_mcp.formatting import SENTINEL

LIST = "/api/DataDirect/AssignmentCenterAssignments/"
HYDRATE = "/api/gradebook/hydrategradebook"
DAY = "/api/schedule/MyDayCalendarStudentList/"
RANGE = "/api/DataDirect/ScheduleList/"
ANNOUNCED = "/api/schedule/ScheduleCurrentDayAnnouncmentParentStudent/"
CLASSES = "/api/datadirect/ParentStudentUserClassesGet"


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------


def registered():
    return {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}


def test_tools_that_only_read_say_so():
    writers = {
        name for name, t in registered().items() if not t.annotations.read_only_hint
    }
    assert writers == {"api_request", "cookie_refresh", "download_file", "report_card"}


def test_results_are_sent_once():
    """An output schema makes the SDK repeat every result as structured content."""
    assert not [name for name, t in registered().items() if t.output_schema]


def test_readme_lists_exactly_the_tools_that_exist():
    readme = Path(__file__).parents[1].joinpath("README.md").read_text("utf-8")
    section = readme.split("## Tools")[1].split("\n## ")[0]
    listed = set(re.findall(r"^\| `(\w+)` \|", section, re.MULTILINE))
    assert listed == set(registered())


# ---------------------------------------------------------------------------
# whoami, school_years
# ---------------------------------------------------------------------------

YEARS = "/api/datadirect/StudentGradeLevelList/"


def test_whoami_says_who(school):
    school.routes = {
        "/api/user/profiletabs": [
            {"Key": "Progress", "Value": True},
            {"Key": "Conduct", "Value": False},
        ],
        "/api/webapp/context": {
            "UserInfo": {
                "UserId": 123,
                "NickName": "Stu",
                "FirstName": "Stuart",
                "LastName": "Dent",
                "Email": "stu@school.example",
                "StudentInfo": {"GradYear": "2028"},
            }
        },
        YEARS: [
            {"SchoolYearLabel": "2025 - 2026", "GradeLevel": "10th"},
            {"SchoolYearLabel": "2026 - 2027", "GradeLevel": "11th", "CurrentInd": 1},
        ],
    }
    assert server.whoami()["body"] == {
        "name": "Stu Dent",
        "email": "stu@school.example",
        "user_id": 123,
        "grade": "11th",
        "grad_year": "2028",
        "school_year": "2026 - 2027",
        "visible_tabs": ["Progress"],
    }


def test_whoami_reports_an_expired_session(school):
    expired = {"status": 403, "auth_expired": True, "body": {}}
    school.routes = {"/api/user/profiletabs": expired}
    assert server.whoami() is expired


# ---------------------------------------------------------------------------
# Assignments
# ---------------------------------------------------------------------------


def work(idx, due, **fields):
    return {
        "assignment_index_id": idx,
        "section_id": 11,
        "groupname": "Physics - 2",
        "short_description": f"Work {idx}",
        "date_assigned": "12/1/2026 8:00 AM",
        "date_due": due,
        "assignment_status": -1,
        **fields,
    }


def test_work_assigned_before_the_window_is_still_due(school):
    """Filter 0 matches the assigned date and used to hide long-running work."""
    long_running = work(1, "1/28/2027 1:00 PM", date_assigned="9/7/2026 8:00 AM")
    by_filter = {0: [], 1: [long_running], 3: []}
    school.routes = {LIST: lambda p: by_filter[p["filter"]]}

    out = server.assignments()

    assert [r["title"] for r in out["buckets"]["DueAfterNextWeek"]] == ["Work 1"]
    assert out["counts"]["DueAfterNextWeek"] == 1


def test_assignment_rows_are_readable_and_say_only_what_is_true(school):
    school.routes = {
        LIST: lambda p: (
            [
                work(
                    1,
                    "12/10/2026 8:00 AM",
                    short_description="<b>Essay</b>&#160;<span>AI RED!</span>",
                    long_description="<p>Write &amp; revise</p>" + "x" * 900,
                    has_download=True,
                    late_ind=False,
                    dropbox_ind=True,
                )
            ]
            if p["filter"] == 1
            else []
        )
    }
    [row] = server.assignments()["buckets"]["DueTomorrow"]
    assert row.pop("description").startswith("Write & revise")
    assert row == {
        "assignment_index_id": 1,
        "section_id": 11,
        "class": "Physics - 2",
        "title": "Essay AI RED!",
        "assigned": "Tue 2026-12-01 8:00 AM",
        "due": "Thu 2026-12-10 8:00 AM",
        "status": "To do",
        "drop_box": True,
        "attachments": True,
    }


def test_flagged_work_is_listed_once_and_sorted(school):
    late = work(1, "12/8/2026 8:00 AM", missing_ind=True)
    school.routes = {
        LIST: lambda p: {
            1: [work(3, "12/11/2026 9:00 AM"), work(2, "12/11/2026 8:00 AM"), late],
            3: [late],
        }[p["filter"]]
    }
    buckets = server.assignments()["buckets"]
    assert set(buckets) == {"Missing", "DueThisWeek"}
    assert [r["title"] for r in buckets["DueThisWeek"]] == ["Work 2", "Work 3"]


def test_missing_assignments_names_them(school):
    school.routes = {LIST: [work(1, "9/24/2026 9:55 AM", missing_ind=True)]}
    out = server.missing_assignments()
    assert out["count"] == 1
    assert (out["body"][0]["title"], out["body"][0]["missing"]) == ("Work 1", True)
    assert school.params(LIST)[0]["filter"] == 3


def test_search_covers_the_school_year_and_the_description(school):
    school.routes = {
        LIST: [
            work(1, "10/1/2026 8:00 AM", long_description="About <i>momentum</i>."),
            work(2, "10/2/2026 8:00 AM"),
        ]
    }
    out = server.assignments_in_range(query="Momentum")
    assert [r["title"] for r in out["body"]] == ["Work 1"]
    [params] = school.params(LIST)
    assert (params["dateStart"], params["filter"]) == ("8/1/2026", 1)


@pytest.mark.parametrize(
    ("match", "code"), [("due", 1), ("assigned", 0), ("active", 2)]
)
def test_range_can_match_other_dates(school, match, code):
    school.routes = {LIST: []}
    server.assignments_in_range(match=match)
    assert school.params(LIST)[0]["filter"] == code


def test_unknown_match_is_explained(school):
    with pytest.raises(server.UserError, match="due, assigned, active"):
        server.assignments_in_range(match="graded")


def test_list_errors_are_not_an_empty_list(school):
    failure = {"status": 503, "error": True, "body": ""}
    school.routes = {LIST: failure}
    assert server.assignments() is failure
    assert server.assignments_in_range() is failure
    assert server.missing_assignments() is failure


# ---------------------------------------------------------------------------
# Schedule and attendance
# ---------------------------------------------------------------------------


def block(day, start, title, **fields):
    return {
        "start": f"{day} {start}",
        "end": f"{day} 9:45 AM",
        "title": title,
        **fields,
    }


def test_one_day_has_classes_notes_and_the_announcement(school):
    school.routes = {
        DAY: [
            {
                "CourseTitle": "Physics - 2",
                "MyDayStartTime": "8:45 AM",
                "Contact": "< none >",
                "AttendanceDisplay": "--",
            }
        ],
        RANGE: [
            block("12/9/2026", "12:00 AM", "**5-block Schedule** (School)", allDay=True)
        ],
        ANNOUNCED: [{"Announcement": ""}, {"Announcement": "<p>Bring skates</p>"}],
    }
    assert server.schedule() == {
        "status": 200,
        "date": "Wed 2026-12-09",
        "body": [{"class": "Physics - 2", "start": "8:45 AM"}],
        "notes": ["5-block Schedule"],
        "announcement": "Bring skates",
    }


def test_an_empty_day_says_when_school_is_back(school):
    ahead = [
        block("12/12/2026", "12:00 AM", "Saturday Programming (School)", allDay=True),
        block("1/5/2027", "8:45 AM", "Physics - 2 (C)"),
    ]
    school.routes = {
        DAY: [],
        RANGE: lambda p: ahead if p["end"] > p["start"] else [],
        ANNOUNCED: {"status": 500, "body": ""},  # optional
    }
    out = server.schedule()
    assert out["body"] == []
    assert out["next_school_day"] == "Tue 2027-01-05"


def test_several_days_take_one_request(school):
    school.routes = {
        RANGE: [
            block("12/11/2026", "8:45 AM", "Physics - 2 (C)", facultyName="T. Eacher"),
            block("12/10/2026", "8:45 AM", "Spanish 3 - 3 (F)", roomNumber="L4"),
            block(
                "12/12/2026", "12:00 AM", "Saturday Programming (School)", allDay=True
            ),
            block("12/20/2026", "8:45 AM", "Outside the range"),
        ]
    }
    out = server.schedule("2026-12-09", days=5)
    assert out["body"] == [
        {
            "date": "Thu 2026-12-10",
            "items": [
                {
                    "class": "Spanish 3 - 3",
                    "block": "F",
                    "start": "8:45 AM",
                    "end": "9:45 AM",
                    "room": "L4",
                }
            ],
        },
        {
            "date": "Fri 2026-12-11",
            "items": [
                {
                    "class": "Physics - 2",
                    "block": "C",
                    "start": "8:45 AM",
                    "end": "9:45 AM",
                    "teacher": "T. Eacher",
                }
            ],
        },
        {"date": "Sat 2026-12-12", "notes": ["Saturday Programming"]},
    ]
    [params] = school.params(RANGE)
    sent = [datetime.fromtimestamp(params[k], timezone.utc) for k in ("start", "end")]
    assert [d.date() for d in sent] == [date(2026, 12, 9), date(2026, 12, 13)]
    assert {d.hour for d in sent} == {12}  # midnight UTC is the day before in the US


@pytest.mark.parametrize("days", [0, 32])
def test_schedule_length_is_limited(school, days):
    with pytest.raises(server.UserError, match="between 1 and 31"):
        server.schedule(days=days)


def test_a_malformed_date_is_explained(school):
    """The SDK only shows the model the message of our own exceptions."""
    with pytest.raises(server.UserError, match="expected YYYY-MM-DD"):
        server.schedule("12/10/2026")


ATTENDANCE = "/api/datadirect/ParentStudentUserAttendance/"


def test_attendance_totals_cost_one_request(school):
    school.routes = {ATTENDANCE: [{"category_description": "Tardy", "excuse_count": 1}]}
    assert server.attendance()["totals"] == {"Tardy": 1}
    assert len(school.calls) == 1


def test_attendance_details_list_each_mark(school):
    def mark(course, shown, excuse=SENTINEL, comment=""):
        return {
            "CalendarDate": "9/18/2026 12:00 AM",
            "CourseTitle": course,
            "MyDayStartTime": "1:10 PM",
            "AttendanceDisplay": shown,
            "ExcuseTypeId": excuse,
            "AttendanceComment": comment,
        }

    school.routes = {
        ATTENDANCE: [{"category_description": "Absent Excused", "excuse_count": 3}],
        RANGE: [
            block("9/18/2026", "1:10 PM", "Physics"),
            block("9/19/2026", "12:00 AM", "Holiday", allDay=True),
        ],
        DAY: [
            mark("Physics", "Absent - Other", 45, "Away game"),
            mark("Spanish", "Attended"),
            mark("Calculus", "--"),
            mark("Newspaper", "N/A", 45),  # clubs hide the label, not the excuse id
            mark("Free period", "N/A"),
        ],
    }
    out = server.attendance(details=True)
    assert out["body"] == [
        {
            "date": "Fri 2026-09-18",
            "start": "1:10 PM",
            "class": "Physics",
            "status": "Absent - Other",
            "reason": "Away game",
        },
        {
            "date": "Fri 2026-09-18",
            "start": "1:10 PM",
            "class": "Newspaper",
            "status": "Absent - Other",
        },
    ]
    assert len(school.params(DAY)) == 1  # no request for the holiday
    assert "the school counts 3, but 1 of them" in out["note"]


# ---------------------------------------------------------------------------
# Recent grades
# ---------------------------------------------------------------------------


def test_recent_grades_are_newest_first_with_comments(school):
    def graded(aid, due, **changes):
        return {
            "AssignmentId": aid,
            "AssignmentIndexId": aid,
            "AbbrDescription": f"Work {aid}",
            "AssignmentType": "Homework",
            "MaxPoints": 20.0,
            "IncCumGrade": True,
            "SortDateDue": due,
            **changes,
        }

    school.routes = {
        CLASSES: [
            {"leadsectionid": 11, "markingperiodid": 3, "sectionidentifier": "Physics"}
        ],
        "/api/gradebook/SetupGet": [],
        HYDRATE: {
            "Assignments": [
                graded(1, "12/1/2026 8:00 AM"),
                graded(2, "12/7/2026 8:00 AM", IncCumGrade=False),
                graded(3, "12/8/2026 8:00 AM"),
                graded(4, "9/1/2026 8:00 AM"),
            ],
            "Roster": [
                {
                    "StudentUserId": "123",
                    "AssignmentGrades": [
                        {"AssignmentId": 1, "PointsEarned": 0.0, "Missing": True},
                        {
                            "AssignmentId": 2,
                            "PointsEarned": 17.5,
                            "Comment": "<p>Nice</p>",
                        },
                        {"AssignmentId": 4, "PointsEarned": 20.0},
                    ],
                }
            ],
        },
    }
    out = server.recent_grades()
    assert out["count"] == 2  # one is not graded, one is too old
    newest, oldest = out["body"]
    assert (newest["score"], newest["percent"]) == ("17.5/20", 87.5)
    assert (newest["comment"], newest["not_in_grade"]) == ("Nice", True)
    assert (oldest["score"], oldest["flags"]) == ("0/20", ["missing"])
    assert server.recent_grades(limit=1)["truncated_to"] == 1


# ---------------------------------------------------------------------------
# Conduct, groups
# ---------------------------------------------------------------------------

INFRACTIONS = "/api/ConductInfractionDetail/StudentDetail"
POINTS = "/api/datadirect/ParentStudentUserConduct/"


def test_conduct_reads_every_page_and_only_what_students_are_shown(school):
    def page(params):
        start = params["startNum"]
        return [
            {
                "ReportedInfractionId": n,
                "TotalCount": 45,
                "OccurredOnDatetime": "12/7/2026 8:15 AM",
                "InfractionType": "Tardy",
                "Points": 1,
                "ExternalDescription": "Late",
                "InternalDescription": "staff only",
                "Notes": "staff only",
            }
            for n in range(start, min(start + 20, 45))
        ]

    school.routes = {
        INFRACTIONS: page,
        POINTS: [
            {
                "use_points_ind": True,
                "infraction_points_total": 45,
                "total_points_label": "Total points for 1st Semester",
            }
        ],
    }
    out = server.conduct()
    assert out["count"] == len(out["body"]) == 45
    assert out["points"] == {"Total points for 1st Semester": 45}
    assert out["body"][0] == {
        "date": "Mon 2026-12-07 8:15 AM",
        "type": "Tardy",
        "points": 1,
        "description": "Late",
    }
    assert "staff only" not in str(out)


def test_conduct_says_when_a_later_page_is_lost(school):
    rows = [{"ReportedInfractionId": n, "TotalCount": 45} for n in range(20)]
    school.routes = {
        INFRACTIONS: lambda p: rows if p["startNum"] == 0 else RuntimeError("reset"),
        POINTS: [],
    }
    out = server.conduct()
    assert out["count"] == 20
    assert out["note"] == "Only 20 of 45 infractions could be read."


def test_a_clean_record_is_not_an_error(school):
    school.routes = {INFRACTIONS: [], POINTS: []}
    assert server.conduct() == {
        "status": 200,
        "school_year": "2026 - 2027",
        "count": 0,
        "body": [],
    }


def test_all_groups_at_once_even_between_seasons(school):
    group = "/api/datadirect/ParentStudentUser{}GroupsGet".format
    school.routes = {
        school.terms: [
            {"OfferingType": t, "DurationId": t, "CurrentInd": 1} for t in (2, 3, 4)
        ],
        group("Advisory"): [
            {
                "sectionid": 5,
                "sectionidentifier": "Advisory",
                "groupownername": "A. Dvisor",
            }
        ],
        group("Dorm"): [
            {"sectionid": 6, "sectionidentifier": "North", "roomnumber": "108"}
        ],
        group("Activity"): {"status": 500, "body": ""},
        group("Community"): [],
    }
    out = server.group_membership()
    assert out["body"] == [
        {
            "section_id": 5,
            "name": "Advisory",
            "leader": "A. Dvisor",
            "kind": "advisory",
        },
        {"section_id": 6, "name": "North", "room": "108", "kind": "dorm"},
    ]
    assert "athletic (No currently-active term" in out["note"]
    assert "activity (status 500)" in out["note"]


# ---------------------------------------------------------------------------
# Notes, feed, directory, calendars
# ---------------------------------------------------------------------------

FEED = "/api/datadirect/ActivityFeedGet/"


@pytest.fixture
def feed(school):
    """30 items, 10 per page; every third is news, the rest events."""
    items = [
        {
            "feed_index_log_id": 100 - n,
            "audit_dateTicks": 5000 - n,
            "content_type": 6 if n % 3 == 0 else 5,
            "headline_filename_url": f"Item {n}",
            "content_locations": "Dorm $^6 $^7",
        }
        for n in range(30)
    ]

    def page(params):
        if "lastIndex" not in params:
            return items[:10]  # what the school does with a date alone
        seen = 101 - params["lastIndex"] if params["lastIndex"] else 0
        return items[seen : seen + 10]

    def answer(params):
        if "lastIndex" in params:
            params = {**params, "lastIndex": int(params["lastIndex"])}
        return page(params)

    school.routes = {FEED: answer}
    return school


def titles(out):
    return [row["title"] for row in out["body"]]


def test_feed_pages_do_not_repeat(feed):
    first = server.activity_feed(limit=12)
    assert titles(first) == [f"Item {n}" for n in range(12)]
    second = server.activity_feed(limit=12, cursor=first["next_cursor"])
    assert titles(second) == [f"Item {n}" for n in range(12, 24)]


def test_feed_can_be_limited_to_news(feed):
    out = server.activity_feed(kind="news", limit=4)
    assert titles(out) == ["Item 0", "Item 3", "Item 6", "Item 9"]
    assert {row["kind"] for row in out["body"]} == {"news"}
    with pytest.raises(server.UserError, match="Valid: announcement"):
        server.activity_feed(kind="gossip")


def test_feed_ends(feed):
    out = server.activity_feed(limit=50)
    assert len(out["body"]) == 30
    assert "next_cursor" not in out and "note" not in out


def test_new_assignments_in_the_feed_can_be_opened(school):
    school.routes = {
        FEED: lambda p: (
            []
            if "lastIndex" in p
            else [
                {
                    "feed_index_log_id": 1,
                    "audit_dateTicks": 2,
                    "content_type": 58,
                    "content_short_description": "Exam",
                    "content_locations": "Physics - 2 $^11 $^1 $^4331",
                    "publish_date": "12/8/2026 9:00 AM",
                }
            ]
        )
    }
    assert server.activity_feed()["body"] == [
        {
            "date": "Tue 2026-12-08",
            "kind": "assignment",
            "title": "Exam",
            "where": "Physics - 2",
            "assignment_index_id": 4331,
        }
    ]


def test_notes_keep_what_matters(school):
    school.routes = {
        "/api/officialnote/InboxExternal/": [
            {
                "CommentType": "Highlight",
                "CreatedDate": "11/13/2026 2:49 PM",
                "AuthorName": "T. Eacher",
                "Comment": "Great&nbsp;job!",
                "Viewed": False,
                "ThumbFilename": "x.jpg",
            }
        ]
    }
    [note] = server.official_notes()["body"]
    assert note == {
        "date": "Fri 2026-11-13 2:49 PM",
        "type": "Highlight",
        "from": "T. Eacher",
        "text": "Great\u00a0job!",
        "unread": True,
    }


RESULTS = "/api/directory/directoryresultsget"


@pytest.fixture
def directory(school):
    people = {
        1: [{"UserID": 7, "UserNameFormatted": "T. Eacher"}],
        2: [
            {"UserID": 7, "UserNameFormatted": "T. Eacher"},
            {"UserID": 8, "UserNameFormatted": "Stu", "IsStudentInd": True},
        ],
    }
    school.routes = {
        "/api/webapp/context": {
            "Directories": [{"DirectoryID": 1}, {"DirectoryID": 2}]
        },
        RESULTS: lambda p: people[p["directoryId"]],
    }
    return school


def test_people_are_searched_in_every_directory(directory):
    out = server.directory_search("e")
    assert [p["name"] for p in out["body"]] == ["T. Eacher", "Stu"]
    assert out["total_results"] == 2
    assert server.directory_search("e", limit=1)["truncated_to"] == 1


def test_an_unreachable_directory_does_not_hide_the_others(directory):
    answer = directory.routes[RESULTS]
    directory.routes[RESULTS] = lambda p: (
        RuntimeError("reset") if p["directoryId"] == 1 else answer(p)
    )
    out = server.directory_search("e")
    assert out["total_results"] == 2
    assert out["note"] == "1 of 2 directories failed."


def test_one_directory_costs_one_request(directory):
    assert server.directory_search("e", directory_id=2)["total_results"] == 2
    assert [path for _, path, *_ in directory.calls] == [RESULTS]


def test_the_whole_directory_is_not_returned_by_accident(directory):
    with pytest.raises(server.UserError, match="pass a query"):
        server.directory_search()


def test_calendar_list_is_just_names_and_ids(school):
    school.routes = {
        "/api/mycalendar/list/": [
            {
                "Calendar": "Athletics",
                "Selected": True,
                "Color": "#fff",
                "Filters": [
                    {"CalendarId": "a_1", "FilterName": "Home", "Selected": True}
                ],
            }
        ]
    }
    assert server.calendar_list()["body"] == [
        {
            "calendar": "Athletics",
            "selected": True,
            "filters": [{"calendar_id": "a_1", "name": "Home", "selected": True}],
        }
    ]
