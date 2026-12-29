"""Class pages, topics and rosters, from synthetic responses."""

import pytest

from myschoolapp_mcp import server

INFO = "/api/datadirect/SectionInfoView/"
LAYOUT = "/api/datadirect/BulletinBoardContentGet/"
TOPICS = "/api/datadirect/sectiontopicsget/11/"
TOPIC = "/api/datadirect/topiccontentget/5/"
SITE = "https://school.myschoolapp.com"


def on(kind):
    return f"/api/{kind}/forsection/11/"


@pytest.fixture
def page(school):
    school.routes = {
        INFO: [{"GroupName": "Physics", "Teacher": "T. Eacher", "Block": "C"}],
        LAYOUT: [{"ContentId": c, "PendingInd": False} for c in (250, 80, 3, 2, 31)],
        TOPICS: [{"TopicID": 5, "TopicIndexID": 55, "Name": "Unit&#160;1 "}],
        on("text"): [{"Description": "Key info", "LongText": "Room<br>S2"}],
        on("expectation"): [
            {
                "ShortDescription": "Syllabus",
                "PublishDate": "9/3/2026 12:00 AM",
                "Attachment": "syllabus.pdf",
                "AttachmentQueryString": "ABC123",
            },
            {"ShortDescription": "Rule", "Description": "Be kind"},
        ],
        on("download"): [
            {"Description": "Notes", "DownloadUrl": "/ftpimages/1/notes.pdf"},
            {"Description": "Old", "DownloadUrl": "/x.pdf", "Expired": True},
        ],
        on("link"): [{"ShortDescription": "Sim", "Url": "https://phet.example/"}],
    }
    return school


def test_page_collects_what_is_on_the_board(page):
    out = server.class_page(11)
    assert out == {
        "status": 200,
        "body": {
            "section_id": 11,
            "name": "Physics",
            "teacher": "T. Eacher",
            "block": "C",
            "notes": [{"title": "Key info", "text": "Room\nS2"}],
            "expectations": [
                {
                    "title": "Syllabus",
                    "date": "Thu 2026-09-03",
                    "url": f"{SITE}/app/utilities/FileDownload.ashx?ABC123",
                },
                {"title": "Rule", "text": "Be kind"},
            ],
            "downloads": [{"name": "Notes", "url": f"{SITE}/ftpimages/1/notes.pdf"}],
            "links": [{"name": "Sim", "url": "https://phet.example/"}],
            "topics": [{"topic_id": 5, "topic_index_id": 55, "name": "Unit 1"}],
            "also_on_page": ["photo"],
        },
    }


def test_content_the_teacher_took_off_the_board_is_not_fetched(page):
    page.routes[LAYOUT] = [
        {"ContentId": 250, "PendingInd": False},
        {"ContentId": 2, "PendingInd": True},
    ]
    body = server.class_page(11)["body"]
    assert "links" not in body and "downloads" not in body
    assert not page.params(on("link")) and not page.params(on("download"))


@pytest.mark.parametrize(
    "failure", [{"status": 500, "body": ""}, server.SessionError("connection reset")]
)
def test_one_broken_part_does_not_hide_the_rest(page, failure):
    page.routes[on("link")] = failure
    page.routes[TOPICS] = failure
    body = server.class_page(11)["body"]
    assert body["unavailable"] == ["links", "topics"]
    assert body["notes"]


def test_a_page_that_cannot_be_read_is_an_error(page):
    failure = {"status": 403, "access_denied": True, "body": {}}
    page.routes[LAYOUT] = failure
    assert server.class_page(11) is failure


def test_class_name_is_resolved_but_group_names_are_not(page):
    page.routes["/api/datadirect/ParentStudentUserClassesGet"] = [
        {"leadsectionid": 11, "sectionidentifier": "Physics - 2 (C)"}
    ]
    assert server.class_page("phys")["body"]["section_id"] == 11
    with pytest.raises(server.UserError, match="group_membership"):
        server.class_page("my dorm", kind="dorm")
    with pytest.raises(server.UserError, match="Unknown kind"):
        server.class_page(11, kind="team")


def block(content_id, row, **fields):
    return {"ContentId": content_id, "RowIndex": row, "CellIndex": 0, **fields}


@pytest.fixture
def topic(school):
    school.routes = {
        TOPIC: [
            block(2, 3, ShortDescription="Video", Url="https://videos.example/1"),
            block(405, 0, ShortDescription="Unit 1"),
            block(404, 0, FileName="cover.jpg"),
            block(1, 1, LongDescription="<p>Read this</p>"),
            block(
                3,
                2,
                ShortDescription="Handout",
                FilePath="/ftpimages/1/download/",
                FileName="download_9.pdf",
                FriendlyFileName="Handout (1).pdf",
            ),
            block(408, 4),  # an assignment list, which has nothing in it here
        ]
    }
    return school


def test_topic_lists_text_files_and_links_in_page_order(topic):
    assert server.topic(5, 55) == {
        "status": 200,
        "name": "Unit 1",
        "count": 3,
        "body": [
            {"text": "Read this"},
            {"file": "Handout", "url": f"{SITE}/ftpimages/1/download/download_9.pdf"},
            {"link": "Video", "url": "https://videos.example/1"},
        ],
    }
    assert topic.params(TOPIC)[0]["index_id"] == 55


def test_topic_can_be_searched_and_paged(topic):
    assert [i["file"] for i in server.topic(5, 55, query="HAND")["body"]] == ["Handout"]
    first = server.topic(5, 55, limit=2)
    assert (first["count"], len(first["body"]), first["next_offset"]) == (3, 2, 2)
    rest = server.topic(5, 55, limit=2, offset=first["next_offset"])
    assert len(rest["body"]) == 1 and "next_offset" not in rest


def test_long_topic_text_is_shortened(topic):
    topic.routes[TOPIC] = [block(1, 1, LongDescription="word " * 500)]
    text = server.topic(5, 55, text_chars=40)["body"][0]["text"]
    assert len(text) <= 42 and text.endswith("…")


def test_roster_leaves_out_private_fields(school):
    school.routes = {
        "/api/datadirect/sectionrosterget/11/": [
            {
                "name": "Stu Dent",
                "email": "stu@school.example",
                "gradYear": "2028",
                "homePhone": "555-0100",
                "city": "Hometown",
                "allergies": "peanuts",
                "medications": "none",
            },
            {"name": "T. Eacher", "email": "t@school.example", "teacherType": "Lead"},
        ]
    }
    assert server.class_roster(11)["body"] == [
        {"name": "T. Eacher", "email": "t@school.example", "role": "teacher"},
        {
            "name": "Stu Dent",
            "email": "stu@school.example",
            "grad_year": "2028",
            "role": "student",
        },
    ]
