from __future__ import annotations

from datetime import date
from threading import Barrier, Event
from urllib.parse import urlparse

import pytest
import requests

from canvas_task_sync.configuration import CanvasAgendaOverride, CourseSettings
from canvas_task_sync.gemini import build_prompt
from canvas_task_sync.models import (
    AcquisitionStrategy,
    ActionKind,
    AgendaBlock,
    BlockRole,
    Confidence,
    DueRelation,
    ExtractedTask,
    SourceCapture,
    TaskClassification,
    TaskType,
    WeekSelection,
)
from canvas_task_sync.scheduling import build_draft_tasks, find_agenda_range, row_date_ranges
from canvas_task_sync.sources import CourseAgendaSource, create_course_source_adapter
from canvas_task_sync.sources.canvas import (
    CanvasAgendaNotFound,
    CanvasAgendaOverrideError,
    CanvasAgendaSource,
    find_week_matches,
    week_match_score,
)
from canvas_task_sync.week import selected_week_start

TARGET_WEEK = date(2026, 8, 17)
OVERRIDE_WEEK = date(2026, 8, 24)
COURSE_IDS = ["12604", "11126", "11517", "12506"]


def temporary_override(**changes):
    return CanvasAgendaOverride.model_validate(
        {
            "page_slug": "weekly-agenda",
            "table_number": 1,
            "expected_heading_date": TARGET_WEEK,
            "target_week_start": OVERRIDE_WEEK,
            "required_text": "Complete current practice set 1",
            **changes,
        }
    )


def override_source(body, *, course_id="11126", override=None, **kwargs):
    session = FakeSession(
        {
            f"/api/v1/courses/{course_id}/pages/weekly-agenda": {
                "url": "weekly-agenda",
                "title": "Course agenda",
                "html_url": f"https://canvas.example/courses/{course_id}/pages/weekly-agenda",
                "body": body,
            }
        }
    )
    return CanvasAgendaSource(
        course_id=course_id,
        target_week_start=OVERRIDE_WEEK,
        current_week_start=OVERRIDE_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
        agenda_override=override or temporary_override(),
        **kwargs,
    )


class FakeResponse:
    def __init__(self, payload, *, links=None):
        self.payload = payload
        self.links = links or {}

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.headers: dict[str, str] = {}
        self.calls: list[str] = []

    def get(self, url, *, params=None, timeout=None):
        del params, timeout
        path = urlparse(url).path
        self.calls.append(path)
        payload = self.routes.get(path)
        if payload is None:
            raise AssertionError(f"Unexpected Canvas request: {path}")
        return FakeResponse(payload)


def agenda_html(heading: str) -> str:
    return f"""
    <div class="course-home"><p>Other course information</p>
      <section class="weekly-agenda">
        <h2>{heading}</h2>
        <p>Learning Targets for the Week: compare distributions.</p>
        <table>
          <tr><th>Day</th><th>Learning Activities</th><th>Assignments</th></tr>
          <tr><td>M</td><td>Review samples</td><td>Complete practice set 1</td></tr>
          <tr><td>T</td><td>Analyze results</td><td>Bring calculator</td></tr>
        </table>
      </section>
    </div>
    """


def physics_agenda_table(week_start: str, monday_text: str, friday_text: str) -> str:
    return f"""
    <table>
      <tr><td>Learning Targets for the Week: {week_start}. Apply kinematics equations.
        How to find the assignments in Canvas. All assignments are due on the date indicated.
      </td></tr>
      <tr><td></td><td></td><td>Assignments and learning activities</td></tr>
      <tr><td>M</td><td></td><td>Monday {monday_text}</td></tr>
      <tr><td>T</td><td></td><td>Tuesday Classwork: Unit 1 Lab</td></tr>
      <tr><td>W</td><td></td><td>Wednesday Classwork: Unit 1 Lab</td></tr>
      <tr><td>Th</td><td></td><td>Thursday Classwork: Unit 1 practice</td></tr>
      <tr><td>F</td><td></td><td>Friday {friday_text}</td></tr>
    </table>
    """


@pytest.mark.parametrize(
    "heading",
    [
        "Week of August 17",
        "August 17-21",
        "Week of August 17 to August 20",
        "Week of Aug. 17 through Aug. 21",
        "Week of 8/17-8/21",
    ],
)
def test_week_matching_accepts_date_variations_and_ignores_end_date_typos(heading):
    text = f"{heading} Learning Activities Assignments Monday Tuesday"
    assert week_match_score(text, TARGET_WEEK) >= 100


@pytest.mark.parametrize("heading", ["November 4--November 6", "Week of 11/4---11/6"])
def test_dashed_range_above_an_agenda_table_provides_week_evidence(heading):
    week = date(2026, 11, 2)
    table_heading = date(2026, 11, 4)
    matches = find_week_matches(heading, week)
    assert [(match.start, match.matched_text, match.heading) for match in matches] == [
        (table_heading, heading, True)
    ]

    prefix = "/api/v1/courses/123"
    session = FakeSession(
        {
            f"{prefix}/front_page": {"url": "home", "body": agenda_html(heading)},
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
        }
    )
    source = CanvasAgendaSource(
        course_id="123",
        target_week_start=week,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    )
    candidate = source.capture(include_image=False)
    assert source.week_facts(candidate).heading_dates == (table_heading,)

    table_only = source.capture_document(source.documents[0], table_number=1)
    assert heading not in table_only.transcript
    assert source.week_facts(table_only).heading_dates == (table_heading,)


def test_week_selection_resolves_previous_current_and_next_mondays():
    today = date(2026, 8, 19)
    assert selected_week_start(today, WeekSelection.PREVIOUS) == date(2026, 8, 10)
    assert selected_week_start(today, WeekSelection.CURRENT) == TARGET_WEEK
    assert selected_week_start(today, WeekSelection.NEXT) == date(2026, 8, 24)


@pytest.mark.parametrize("course_id", COURSE_IDS)
def test_example_canvas_course_ids_produce_week_scoped_captures(course_id):
    prefix = f"/api/v1/courses/{course_id}"
    session = FakeSession(
        {
            f"{prefix}/front_page": {
                "url": "home",
                "title": "Home",
                "html_url": f"https://canvas.example/courses/{course_id}",
                "body": agenda_html("August 17-21"),
            },
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
        }
    )
    capture = CanvasAgendaSource(
        course_id=course_id,
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    ).capture(include_image=False)

    assert capture.source_key == f"canvas:{course_id}:week:2026-08-17"
    assert capture.resource_id == course_id
    assert capture.selection["week_start"] == "2026-08-17"
    assert "Complete practice set 1" in capture.transcript
    assert capture.source_metadata["screenshot_available"] is False
    monday_assignment = next(
        block
        for block in capture.blocks
        if block.role.value == "assignments" and block.row_label == "M"
    )
    assert monday_assignment.row_index == 1
    assert monday_assignment.column_index == 2
    assert row_date_ranges(capture)[
        (monday_assignment.element_id, monday_assignment.row_index)
    ] == (TARGET_WEEK, TARGET_WEEK)
    course = CourseSettings.model_validate(
        {
            "name": "Canvas course",
            "prefix": "CANVAS",
            "task_list": "School",
            "canvas_course_id": course_id,
            "source": {"type": "none", "extraction": {"mode": "text"}},
        }
    )
    drafts, uncertain, _ = build_draft_tasks(
        course_id=course_id,
        course=course,
        capture=capture,
        tasks=[
            ExtractedTask(
                source_anchor=monday_assignment.anchor,
                source_text="Complete practice set 1",
                row_label="M",
                classification=TaskClassification.HOMEWORK,
                action_kind=ActionKind.COMPLETE,
                title_stem="Practice set 1",
                due_relation=DueRelation.NEXT_CLASS,
                confidence=Confidence.HIGH,
            )
        ],
        today=TARGET_WEEK,
    )
    assert not uncertain
    assert drafts[0].due_date == date(2026, 8, 18)


def test_exact_canvas_assignment_link_is_retained_and_ambiguous_links_are_omitted():
    course_id = "11126"
    prefix = f"/api/v1/courses/{course_id}"
    linked_html = agenda_html("August 17-21").replace(
        "Complete practice set 1",
        f'<a href="/courses/{course_id}/assignments/42">Complete practice set 1</a>'
        f'<a href="https://evil.example/courses/{course_id}/assignments/99">Fake</a>',
    )
    session = FakeSession(
        {
            f"{prefix}/front_page": {
                "url": "home",
                "title": "Home",
                "html_url": f"https://canvas.example/courses/{course_id}",
                "body": linked_html,
            },
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
            f"{prefix}/assignments/42": {
                "id": 42,
                "name": "Practice set 1",
                "html_url": f"https://canvas.example/courses/{course_id}/assignments/42",
                "description": "Complete practice set 1.",
            },
        }
    )
    capture = CanvasAgendaSource(
        course_id=course_id,
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    ).capture(include_image=False)
    assignment_block = next(
        block
        for block in capture.blocks
        if block.role.value == "assignments" and "practice set 1" in block.text
    )
    assert assignment_block.metadata["assignment_links"] == [
        {
            "url": f"https://canvas.example/courses/{course_id}/assignments/42",
            "text": "Complete practice set 1",
        }
    ]
    course = CourseSettings.model_validate(
        {
            "name": "AP Physics C",
            "prefix": "PHYSICS",
            "task_list": "School",
            "canvas_course_id": course_id,
            "source": {"type": "none", "extraction": {"mode": "text"}},
        }
    )
    task = ExtractedTask(
        source_anchor=assignment_block.anchor,
        source_text="Complete practice set 1",
        row_label="M",
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        title_stem="Practice set 1",
        due_relation=DueRelation.NEXT_CLASS,
        confidence=Confidence.HIGH,
    )

    drafts, _, _ = build_draft_tasks(
        course_id=course_id,
        course=course,
        capture=capture,
        tasks=[task],
        today=TARGET_WEEK,
    )
    assert drafts[0].assignment_url == (
        f"https://canvas.example/courses/{course_id}/assignments/42"
    )

    ambiguous = capture.model_copy(deep=True)
    ambiguous_block = next(
        block for block in ambiguous.blocks if block.anchor == task.source_anchor
    )
    ambiguous_block.metadata["assignment_links"] = [
        {
            "url": f"https://canvas.example/courses/{course_id}/assignments/42",
            "text": "Practice set",
        },
        {
            "url": f"https://canvas.example/courses/{course_id}/assignments/43",
            "text": "Practice set",
        },
    ]
    ambiguous_drafts, _, _ = build_draft_tasks(
        course_id=course_id,
        course=course,
        capture=ambiguous,
        tasks=[task],
        today=TARGET_WEEK,
    )
    assert ambiguous_drafts[0].assignment_url is None

    unrelated = capture.model_copy(deep=True)
    unrelated_block = next(
        block for block in unrelated.blocks if block.anchor == task.source_anchor
    )
    unrelated_block.metadata["assignment_links"] = [
        {
            "url": f"https://canvas.example/courses/{course_id}/assignments/44",
            "text": "Different lab report",
        }
    ]
    unrelated_drafts, _, _ = build_draft_tasks(
        course_id=course_id,
        course=course,
        capture=unrelated,
        tasks=[task],
        today=TARGET_WEEK,
    )
    assert unrelated_drafts[0].assignment_url is None


def test_canvas_discovery_follows_internal_page_links_without_following_external_links():
    course_id = "12604"
    prefix = f"/api/v1/courses/{course_id}"
    linked_page = f"{prefix}/pages/week-august-17"
    session = FakeSession(
        {
            f"{prefix}/front_page": {
                "url": "home",
                "title": "Course home",
                "html_url": f"https://canvas.example/courses/{course_id}",
                "body": (
                    "<p>Open the weekly materials.</p>"
                    f'<a href="/courses/{course_id}/pages/week-august-17">Agenda</a>'
                    '<a href="https://docs.google.com/document/d/external/edit">External</a>'
                ),
            },
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
            linked_page: {
                "url": "week-august-17",
                "title": "Weekly agenda",
                "html_url": f"https://canvas.example/courses/{course_id}/pages/week-august-17",
                "body": agenda_html("Week of August 17 to August 20"),
            },
        }
    )

    capture = CanvasAgendaSource(
        course_id=course_id,
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    ).capture(include_image=False)

    assert capture.page_id == "week-august-17"
    assert linked_page in session.calls
    assert all("docs.google.com" not in call for call in session.calls)
    assignment_blocks = [block for block in capture.blocks if block.role.value == "assignments"]
    assert any(block.row_label == "M" for block in assignment_blocks)


@pytest.mark.parametrize("include_bodies", [False, True])
def test_discovery_reads_in_parallel_and_applies_results_in_original_order(include_bodies):
    prefix = "/api/v1/courses/123"

    def link(endpoint):
        return f'<a href="{prefix}/{endpoint}">{endpoint}</a>'

    shared = {
        "url": "shared",
        "title": "Shared page",
        "body": link("pages/nested") + link("pages/follow-up"),
    }
    module_page = {"url": "module", "title": "Module page", "body": "<p>Lab safety</p>"}
    list_page = {"url": "listed", "title": "Listed only", "body": "<p>Classroom rules</p>"}
    routes = {
        f"{prefix}/front_page": {
            "url": "home",
            "title": "Home",
            "body": link("pages/shared") + link("assignments/42") + link("pages/first-error"),
        },
        prefix: {"id": 123, "name": "Syllabus", "syllabus_body": link("pages/second-error")},
        f"{prefix}/modules": [
            {"id": 8, "name": "Read fails"},
            {
                "id": 9,
                "name": "Week 1",
                "items": [
                    {"type": "Page", "page_url": "shared"},
                    {"type": "Page", "page_url": "module"},
                ],
            },
        ],
        f"{prefix}/pages": [
            page
            if include_bodies and page is not module_page
            else {key: value for key, value in page.items() if key != "body"}
            for page in (shared, module_page, list_page)
        ],
        f"{prefix}/assignments": [
            {"id": 42, "name": "Practice", "description": link("pages/nested")}
        ],
        f"{prefix}/pages/shared": shared,
        f"{prefix}/pages/module": module_page,
        f"{prefix}/pages/listed": list_page,
        f"{prefix}/pages/nested": {"url": "nested", "title": "Notes", "body": "<p>Notes</p>"},
        f"{prefix}/pages/follow-up": {
            "url": "follow-up",
            "title": "Follow-up",
            "body": "<p>More notes</p>",
        },
    }
    first_reads = set(list(routes)[:5])
    ready = Barrier(len(first_reads), timeout=5)
    second_error = Event()

    class DiscoverySession(FakeSession):
        def get(self, url, *, params=None, timeout=None):
            path = urlparse(url).path
            if path in first_reads:
                ready.wait()
            if path == f"{prefix}/pages":
                assert ("include[]", "body") in params
            if path == f"{prefix}/modules/8/items":
                raise ValueError("bad JSON")
            if path == f"{prefix}/pages/first-error":
                assert second_error.wait(5), "Queue requests should run concurrently"
                raise requests.HTTPError("not found")
            if path == f"{prefix}/pages/second-error":
                second_error.set()
                raise requests.ConnectionError("unreachable")
            return super().get(url, params=params, timeout=timeout)

    session = DiscoverySession(routes)
    source = CanvasAgendaSource(
        course_id="123",
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    )
    source.ensure_discovered()

    assert [(doc.kind, doc.key, doc.context) for doc in source.documents] == [
        ("front_page", "home", ""),
        ("syllabus", "123", ""),
        ("assignment", "42", ""),
        ("page", "shared", "linked from Home"),
        ("page", "module", "Week 1"),
        ("page", "listed", "Listed only"),
        ("page", "nested", "linked from Practice"),
        ("page", "follow-up", "linked from Shared page"),
    ]
    assert source.discovery_warnings == [
        "module 8 items: ValueError",
        "linked Canvas content: HTTPError",
        "linked Canvas content: ConnectionError",
    ]
    assert source.inventory_fingerprint() == (
        "03e9b1535c70e547ddd98929c18134f5b5040ccf58284be60c0653d35bd33fb8"
    )
    assert session.calls.count(f"{prefix}/pages/shared") == int(not include_bodies)
    assert session.calls.count(f"{prefix}/pages/listed") == int(not include_bodies)
    assert session.calls.count(f"{prefix}/pages/module") == 1
    assert session.calls.count(f"{prefix}/pages/nested") == 1
    assert f"{prefix}/assignments/42" not in session.calls


def test_discovery_stops_reading_queued_content_at_the_document_cap():
    prefix = "/api/v1/courses/123"
    first_page = {"url": "first", "title": "First", "body": "<p>Course content</p>"}
    session = FakeSession(
        {
            f"{prefix}/front_page": {"url": "home", "body": "<p>Home</p>"},
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [{"url": "first"}, {"url": "beyond-the-cap"}],
            f"{prefix}/assignments": [],
            f"{prefix}/pages/first": first_page,
        }
    )
    source = CanvasAgendaSource(
        course_id="123",
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
        max_documents=2,
    )

    source.ensure_discovered()

    assert [doc.key for doc in source.documents] == ["home", "first"]
    assert not source.discovery_warnings
    assert f"{prefix}/pages/beyond-the-cap" not in session.calls


def test_canvas_discovery_uses_module_week_context_for_a_linked_undated_agenda():
    course_id = "11517"
    prefix = f"/api/v1/courses/{course_id}"
    page_path = f"{prefix}/pages/current-agenda"
    session = FakeSession(
        {
            f"{prefix}/front_page": {},
            prefix: {},
            f"{prefix}/modules": [
                {
                    "id": 9,
                    "name": "Week of August 17",
                    "items": [
                        {
                            "type": "Page",
                            "title": "Agenda",
                            "url": f"https://canvas.example{page_path}",
                        }
                    ],
                }
            ],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
            page_path: {
                "url": "current-agenda",
                "title": "Agenda",
                "html_url": f"https://canvas.example/courses/{course_id}/pages/current-agenda",
                "body": agenda_html("Weekly agenda"),
            },
        }
    )

    capture = CanvasAgendaSource(
        course_id=course_id,
        target_week_start=TARGET_WEEK,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    ).capture(include_image=False)

    assert capture.page_id == "current-agenda"
    assert capture.selection["matched_text"] == "Week of August 17"


def test_canvas_capture_scopes_a_multi_week_page_to_the_target_table():
    course_id = "11126"
    prefix = f"/api/v1/courses/{course_id}"
    body = (
        "<div class='agenda-history'>"
        + physics_agenda_table(
            "August 24",
            "Due on Monday August 24: Unit 1 Assignment 1",
            "Classwork: Unit 1 Assignment 3",
        )
        + physics_agenda_table(
            "August 17",
            "No School",
            "Due on Monday August 24: stale Unit 1 Assignment 1; Read chapter 3",
        )
        + "</div>"
    )
    session = FakeSession(
        {
            f"{prefix}/front_page": {
                "url": "physics-agenda",
                "title": "AP Physics C agenda",
                "html_url": f"https://canvas.example/courses/{course_id}/pages/physics-agenda",
                "body": body,
            },
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
        }
    )

    capture = CanvasAgendaSource(
        course_id=course_id,
        target_week_start=date(2026, 8, 24),
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    ).capture(include_image=False)

    assert "Learning Targets for the Week: August 24" in capture.transcript
    assert "Learning Targets for the Week: August 17" not in capture.transcript
    assert "Read chapter 3" not in capture.transcript
    assert len(capture.blocks) == 12
    assert {block.metadata["table_index"] for block in capture.blocks} == {0}


def test_relative_this_week_heading_requires_current_target_and_current_canvas_update():
    course_id = "11126"
    prefix = f"/api/v1/courses/{course_id}"

    def source(target, updated_at):
        session = FakeSession(
            {
                f"{prefix}/front_page": {
                    "url": "home",
                    "title": "This week's agenda",
                    "updated_at": updated_at,
                    "body": agenda_html("This week's agenda"),
                },
                prefix: {},
                f"{prefix}/modules": [],
                f"{prefix}/pages": [],
                f"{prefix}/assignments": [],
            }
        )
        return CanvasAgendaSource(
            course_id=course_id,
            target_week_start=target,
            current_week_start=TARGET_WEEK,
            timezone_name="America/New_York",
            base_url="https://canvas.example",
            token="test-token",
            session=session,
        )

    capture = source(TARGET_WEEK, "2026-08-17T09:00:00-04:00").capture(include_image=False)
    assert capture.selection["matched_text"].casefold() == "this week's agenda"
    assert capture.source_metadata["canvas_updated_on"] == "2026-08-17"

    with pytest.raises(CanvasAgendaNotFound, match="No sufficiently specific Canvas agenda"):
        source(date(2026, 8, 10), "2026-08-17T09:00:00-04:00").capture(include_image=False)
    with pytest.raises(CanvasAgendaNotFound, match="No sufficiently specific Canvas agenda"):
        source(TARGET_WEEK, "2026-08-10T09:00:00-04:00").capture(include_image=False)


def front_page_source(course_id: str, body: str, target: date) -> CanvasAgendaSource:
    prefix = f"/api/v1/courses/{course_id}"
    session = FakeSession(
        {
            f"{prefix}/front_page": {
                "url": "agenda",
                "title": "Agenda",
                "html_url": f"https://canvas.example/courses/{course_id}/pages/agenda",
                "body": body,
            },
            prefix: {},
            f"{prefix}/modules": [],
            f"{prefix}/pages": [],
            f"{prefix}/assignments": [],
        }
    )
    return CanvasAgendaSource(
        course_id=course_id,
        target_week_start=target,
        base_url="https://canvas.example",
        token="test-token",
        session=session,
    )


def test_dated_day_cells_schedule_weekday_deadlines_and_duplicate_columns_collapse():
    body = """
    <table>
      <caption><h4>WEEK OF AUGUST 17-21, 2026</h4></caption>
      <thead><tr><th>Days</th><th>Learning Goals</th><th>Learning Activities</th>
        <th>Assignments / Homework</th></tr></thead>
      <tbody>
        <tr><td><p><strong>Monday</strong></p><p><strong>August 17th</strong></p></td>
          <td><span>Explain photoelectron spectroscopy.</span></td>
          <td><span>Explain photoelectron spectroscopy.</span></td>
          <td><ul><li><strong>Unit 2 Packet HW Due Tuesday in class</strong></li>
            <li><strong>Unit 2 AP Classroom MC/FR Due Thursday at midnight</strong></li>
          </ul></td></tr>
        <tr><td><p>Tuesday</p><p>August 18th</p></td><td>Work on AP Classroom</td>
          <td>Work on AP Classroom</td><td>Watch AP Classroom Daily Video 1.5</td></tr>
        <tr><td><p>Friday</p><p>August 21st</p></td>
          <td><ul><li>Take the Unit 2 Free Response Test In Class</li></ul></td>
          <td><ul><li>Take the Unit 2 Free Response Test In Class</li></ul></td>
          <td>Watch AP Classroom Daily Videos 1.3</td></tr>
      </tbody>
    </table>
    """
    capture = front_page_source("12506", body, TARGET_WEEK).capture(include_image=False)

    monday = next(block for block in capture.blocks if block.text == "Monday\nAugust 17th")
    assert (monday.role, monday.row_label) == (BlockRole.DAY, "Monday")
    homework = next(
        block
        for block in capture.blocks
        if block.role == BlockRole.ASSIGNMENTS and block.row_label == "Monday"
    )
    assert homework.text == (
        "Unit 2 Packet HW Due Tuesday in class\n"
        "Unit 2 AP Classroom MC/FR Due Thursday at midnight"
    )
    test_blocks = [block for block in capture.blocks if "Free Response Test" in block.text]
    assert [(block.role, block.row_label) for block in test_blocks] == [
        (BlockRole.LEARNING, "Friday")
    ]
    # The skipped Learning Goals duplicate still consumes its slot, keeping anchors stable.
    assert test_blocks[0].anchor == "canvas:agenda:15"
    assert row_date_ranges(capture)[(test_blocks[0].element_id, test_blocks[0].row_index)] == (
        date(2026, 8, 21),
        date(2026, 8, 21),
    )

    course = CourseSettings.model_validate(
        {
            "name": "AP Chemistry",
            "prefix": "CHEM",
            "task_list": "School",
            "canvas_course_id": "12506",
            "source": {"type": "none", "extraction": {"mode": "text"}},
        }
    )

    def extracted(block, source_text, due_relation, explicit_due_date=None, **overrides):
        fields = {
            "source_anchor": block.anchor,
            "source_text": source_text,
            "row_label": block.row_label,
            "classification": TaskClassification.HOMEWORK,
            "action_kind": ActionKind.COMPLETE,
            "title_stem": source_text,
            "due_relation": due_relation,
            "explicit_due_date": explicit_due_date,
            "confidence": Confidence.HIGH,
        }
        return ExtractedTask(**{**fields, **overrides})

    drafts, uncertain, _ = build_draft_tasks(
        course_id="12506",
        course=course,
        capture=capture,
        tasks=[
            extracted(
                homework,
                "Unit 2 Packet HW Due Tuesday in class",
                DueRelation.EXPLICIT_DATE,
                "Tuesday in class",
            ),
            extracted(
                homework,
                "Unit 2 AP Classroom MC/FR Due Thursday at midnight",
                DueRelation.EXPLICIT_DATE,
                "Thursday at midnight",
            ),
            extracted(
                test_blocks[0],
                "Take the Unit 2 Free Response Test In Class",
                DueRelation.SAME_DAY,
                task_type=TaskType.TEST,
                action_kind=ActionKind.OTHER,
            ),
        ],
        today=TARGET_WEEK,
    )

    assert not uncertain
    assert sorted((draft.due_date, draft.due_uncertain) for draft in drafts) == [
        (date(2026, 8, 18), False),
        (date(2026, 8, 20), False),
        (date(2026, 8, 21), False),
    ]


def test_day_cells_with_schedule_notes_are_still_dated_day_labels():
    body = """
    <table>
      <caption><h4>WEEK OF SEPTEMBER 21-25</h4></caption>
      <tr><th>Days</th><th>Learning Activities</th><th>Assignments / Homework</th></tr>
      <tr><td><p>Monday</p><p>September 21st</p><p>B Day</p></td>
        <td>Stoichiometry</td><td>Access Unit 3 packet here.</td></tr>
      <tr><td><p>Tuesday</p><p>September</p><p>22nd</p><p>(A)</p></td>
        <td>Solutions</td><td>Friday Quiz</td></tr>
    </table>
    """
    capture = front_page_source("12506", body, date(2026, 9, 21)).capture(
        include_image=False
    )
    dates = row_date_ranges(capture)

    day_cells = [block for block in capture.blocks if block.role == BlockRole.DAY]
    assert [block.row_label for block in day_cells] == ["Monday", "Tuesday"]
    assert [dates[(block.element_id, block.row_index)][0] for block in day_cells] == [
        date(2026, 9, 21),
        date(2026, 9, 22),
    ]
    # A weekday followed by content is content, not a day label.
    quiz = next(block for block in capture.blocks if block.text == "Friday Quiz")
    assert quiz.role == BlockRole.ASSIGNMENTS
    assert quiz.row_label == "Tuesday"


def test_rows_without_a_day_column_are_dated_by_the_weekday_opening_their_cell():
    # AP Physics C: one cell per row, its first line naming the day.
    body = """
    <table>
      <tr><td><p><strong>Learning Targets for the Week: November 16</strong></p>
        <p>apply Newton's second law of motion for rotational dynamics</p></td></tr>
      <tr><td><strong>Assignments and learning activities</strong></td></tr>
      <tr><td><p><strong>Monday</strong></p><p>Classwork:</p>
        <p>submit unit 5 assignment 1</p><p>work on unit 5 lab 1</p></td></tr>
      <tr><td><p>Tuesday</p><p>Classwork:</p><p>work on unit 5 lab 1</p></td></tr>
      <tr><td><p>Wednesday</p><p>Classwork:</p><p>work on unit 6 assignment 1</p></td></tr>
      <tr><td><p>Thursday</p><p>Classwork:</p><p>work on unit 6 assignment 1</p></td></tr>
      <tr><td><p>Friday</p><p>Classwork:</p><p>work on unit 6 assignment 1</p></td></tr>
    </table>
    """
    week = date(2026, 11, 16)
    capture = front_page_source("11126", body, week).capture(include_image=False)
    dates = row_date_ranges(capture)

    day_rows = [block for block in capture.blocks if block.row_label]
    assert [block.row_label for block in day_rows] == [
        "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"
    ]
    # The cell is still the row's content, not a day label.
    assert {block.role for block in day_rows} == {BlockRole.ASSIGNMENTS}
    assert [dates[(block.element_id, block.row_index)][0] for block in day_rows] == [
        date(2026, 11, 16),
        date(2026, 11, 17),
        date(2026, 11, 18),
        date(2026, 11, 19),
        date(2026, 11, 20),
    ]

    course = CourseSettings.model_validate(
        {
            "name": "AP Physics C",
            "prefix": "PHYSICS",
            "task_list": "School",
            "canvas_course_id": "11126",
            "source": {"type": "none", "extraction": {"mode": "text"}},
        }
    )

    def extracted(block, source_text, due_relation, action_kind):
        return ExtractedTask(
            source_anchor=block.anchor,
            source_text=source_text,
            classification=TaskClassification.HOMEWORK,
            action_kind=action_kind,
            title_stem=source_text,
            due_relation=due_relation,
            confidence=Confidence.HIGH,
        )

    monday, *_, friday = day_rows
    drafts, uncertain, _ = build_draft_tasks(
        course_id="11126",
        course=course,
        capture=capture,
        tasks=[
            extracted(monday, "submit unit 5 assignment 1", DueRelation.SAME_DAY,
                      ActionKind.SUBMIT),
            extracted(friday, "work on unit 6 assignment 1", DueRelation.NEXT_CLASS,
                      ActionKind.OTHER),
        ],
        today=week,
    )

    assert not uncertain
    assert sorted((draft.source_text, draft.due_date) for draft in drafts) == [
        ("submit unit 5 assignment 1", date(2026, 11, 16)),
        ("work on unit 6 assignment 1", date(2026, 11, 23)),
    ]


def test_a_row_is_not_dated_by_content_that_merely_mentions_a_day():
    body = """
    <table>
      <caption><h4>WEEK OF NOVEMBER 16-20</h4></caption>
      <tr><td><p>Monday</p><p>Read chapter 10</p></td>
        <td><p>Friday</p><p>Lab due</p></td></tr>
      <tr><td><p>Monday Quiz</p><p>Bring a calculator</p></td></tr>
    </table>
    """
    capture = front_page_source("11126", body, date(2026, 11, 16)).capture(
        include_image=False
    )

    # Two cells open with different days, and "Monday Quiz" is content, not a heading.
    assert all(block.row_label is None for block in capture.blocks)


def linear_algebra_week(heading: str, monday_assignment: str) -> str:
    return f"""
    <div>
      <div><h1>🗓️ {heading}</h1></div>
      <div><p><strong>Learning Targets for the Week:</strong> Ax=b</p></div>
      <table>
        <tr><td></td><td>Learning Activities</td><td>Assignments</td></tr>
        <tr><td>M</td><td>Lesson</td><td>{monday_assignment}</td></tr>
        <tr><td>T</td><td>Lesson</td><td>Pearson</td></tr>
      </table>
      <div><p>📚 See previous weeks</p></div>
    </div>
    """


def test_page_of_past_weeks_is_scoped_to_the_target_week_section():
    # Each week's heading sits beside its table, so only the page as a whole contains
    # the target heading. The last week is also wrapped in an outer table.
    body = (
        linear_algebra_week("Week of September 14 to September 18", "Open Pearson")
        + linear_algebra_week("Week of September 7 to September 11", "Chapter 0 homework")
        + "<table><tr><td>"
        + linear_algebra_week("Week of August 31 to September 4", "1.2 Pearson")
        + "</td></tr></table>"
    )

    current = front_page_source("11517", body, date(2026, 9, 14)).capture(include_image=False)
    assert "Open Pearson" in current.transcript
    assert "Chapter 0 homework" not in current.transcript
    assert "1.2 Pearson" not in current.transcript
    assert "September 7" not in current.transcript

    nested = front_page_source("11517", body, date(2026, 8, 31)).capture(include_image=False)
    assert "Open Pearson" not in nested.transcript
    # The nested table's rows are captured once, not again as rows of the outer table.
    assert [block.text for block in nested.blocks].count("1.2 Pearson") == 1


def test_narrative_first_row_is_not_a_column_header_and_list_items_stay_separate():
    body = physics_agenda_table(
        "August 17",
        "<ul><li>Submit : Unit 1 Assignment 1</li><li>Unit 1 Assignment 2</li></ul>",
        "Classwork: Unit 1 Assignment 2",
    )
    capture = front_page_source("11126", body, TARGET_WEEK).capture(include_image=False)

    assert capture.blocks[0].role == BlockRole.HEADER
    monday = next(
        block
        for block in capture.blocks
        if block.row_label == "M" and block.role != BlockRole.DAY
    )
    assert monday.role == BlockRole.ASSIGNMENTS
    assert monday.text == "Monday\nSubmit : Unit 1 Assignment 1\nUnit 1 Assignment 2"


@pytest.mark.parametrize("course_id", COURSE_IDS)
def test_temporary_override_scopes_one_table_and_schedules_the_intended_week(course_id):
    current = physics_agenda_table(
        "August 17, 2026",
        "Complete current practice set 1",
        "Submit lab on August 31",
    )
    older = physics_agenda_table("August 17, 2026", "Complete older worksheet", "Old work")
    capture = override_source(current + older, course_id=course_id).capture(include_image=False)

    assert capture.source_key == f"canvas:{course_id}:week:2026-08-24"
    assert "older worksheet" not in capture.transcript
    assert "August 17, 2026" in capture.transcript  # Raw source evidence is preserved.
    assert "August 31" in capture.transcript
    assert find_agenda_range(capture) == (OVERRIDE_WEEK, date(2026, 8, 30))
    assert capture.source_metadata["agenda_override"]["expires_on"] == "2026-08-30"
    monday = next(block for block in capture.blocks if "current practice" in block.text)
    friday = next(block for block in capture.blocks if "Submit lab" in block.text)
    assert row_date_ranges(capture)[(monday.element_id, monday.row_index)] == (
        OVERRIDE_WEEK,
        OVERRIDE_WEEK,
    )
    course = CourseSettings(
        name="Any course",
        prefix="COURSE",
        task_list="School",
        canvas_course_id=course_id,
        source={"type": "none"},
    )
    tasks = [
        ExtractedTask(
            source_anchor=monday.anchor,
            source_text="Complete current practice set 1",
            row_label="M",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem="Practice set 1",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor=friday.anchor,
            source_text="Submit lab on August 31",
            row_label="F",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.SUBMIT,
            title_stem="Lab",
            due_relation=DueRelation.EXPLICIT_DATE,
            explicit_due_date="2026-08-31",
            confidence=Confidence.HIGH,
        ),
    ]
    drafts, uncertain, _ = build_draft_tasks(
        course_id=course_id,
        course=course,
        capture=capture,
        tasks=tasks,
        today=OVERRIDE_WEEK,
    )
    assert not uncertain
    assert {draft.title: draft.due_date for draft in drafts} == {
        "[COURSE] Practice set 1": date(2026, 8, 25),
        "[COURSE] Lab": date(2026, 8, 31),
    }
    prompt = build_prompt(capture, course, include_text=True)
    assert "TEMPORARY AGENDA OVERRIDE" in prompt
    assert "week of 2026-08-24" in prompt


def test_temporary_override_accepts_a_heading_outside_the_table_and_ignores_layout_tables():
    body = "<table><tr><td>Navigation</td></tr></table>" + agenda_html("August 17-21")
    body = body.replace("Complete practice set 1", "Complete current practice set 1")
    capture = override_source(body).capture(include_image=False)
    assert "current practice" in capture.transcript
    assert "Navigation" not in capture.transcript


@pytest.mark.parametrize(
    ("body", "changes", "message"),
    [
        (
            physics_agenda_table("August 17", "Complete current practice set 1", "Work"),
            {"table_number": 2},
            "contains only",
        ),
        (physics_agenda_table("August 17", "Different work", "Work"), {}, "confirmation text"),
        (
            physics_agenda_table("August 10", "Complete current practice set 1", "Work"),
            {},
            "heading no longer matches",
        ),
        (
            physics_agenda_table("August 24", "Complete current practice set 1", "Work"),
            {},
            "heading no longer matches",
        ),
        (
            physics_agenda_table("August 17", "Complete current practice set 1", "Work") * 2,
            {},
            "confirmation text",
        ),
        (
            physics_agenda_table("August 17", "Older work", "Work")
            + physics_agenda_table("August 17", "Complete current practice set 1", "Work"),
            {},
            "confirmation text",
        ),
        (
            physics_agenda_table("August 17", "Complete current practice set 1", "Work").replace(
                "<td>M</td>", "<td>Monday August 17</td>"
            ),
            {},
            "conflicts with a date",
        ),
    ],
)
def test_temporary_override_rejects_changed_or_ambiguous_sources(body, changes, message):
    source = override_source(body, override=temporary_override(**changes))
    with pytest.raises(CanvasAgendaOverrideError, match=message):
        source.capture(include_image=False)


@pytest.mark.parametrize(
    "target, current", [(TARGET_WEEK, OVERRIDE_WEEK), (OVERRIDE_WEEK, date(2026, 8, 31))]
)
def test_temporary_override_is_inactive_for_other_weeks_and_after_expiry(target, current):
    body = physics_agenda_table(target.strftime("%B %d"), "Normal agenda work", "Work")
    source = front_page_source("11126", body, target)
    source.agenda_override = temporary_override()
    source.current_week_start = current
    capture = source.capture(include_image=False)
    assert "agenda_override" not in capture.source_metadata
    assert "Normal agenda work" in capture.transcript


def test_temporary_override_hash_covers_effective_week_and_source_changes():
    body = physics_agenda_table("August 17", "Complete current practice set 1", "Work")
    first = override_source(body).capture(include_image=False)
    again = override_source(body).capture(include_image=False)
    changed = override_source(body.replace("Work", "Updated work")).capture(include_image=False)
    assert first.page_hash == again.page_hash
    assert first.page_hash != changed.page_hash
    alternate = temporary_override(target_week_start=date(2026, 8, 31))
    source = override_source(body, override=alternate)
    source.target_week_start = alternate.target_week_start
    assert first.page_hash != source.capture(include_image=False).page_hash


def test_temporary_override_guard_failure_does_not_silently_use_configured_fallback():
    primary = override_source(
        physics_agenda_table("August 10", "Complete current practice set 1", "Work")
    )

    def fallback():
        pytest.fail("A failed override must stop instead of selecting a fallback")

    source = CourseAgendaSource(lambda: primary, fallback, AcquisitionStrategy.AUTO)
    with pytest.raises(CanvasAgendaOverrideError):
        source.capture(include_image=False)


def test_course_source_factory_passes_override_and_preferred_page():
    course = CourseSettings(
        name="Any course",
        prefix="COURSE",
        task_list="School",
        canvas_course_id="11126",
        canvas_base_url="https://canvas.example",
        canvas_agenda_override=temporary_override(),
        source={"type": "none"},
    )
    import os
    from unittest.mock import patch

    with patch.dict(os.environ, {"CANVAS_TOKEN": "test-token"}):
        source = create_course_source_adapter(
            course, object(), target_week_start=OVERRIDE_WEEK, preferred_page_id="weekly-agenda"
        )
        assert source._primary().agenda_override == course.canvas_agenda_override
        assert source._primary().preferred_page_id == "weekly-agenda"
        course.canvas_agenda_override = None
        normal = create_course_source_adapter(course, object(), target_week_start=OVERRIDE_WEEK)
        assert normal._primary().agenda_override is None
        assert normal._primary().preferred_page_id is None


def test_incidental_date_in_an_older_week_table_does_not_claim_the_next_week():
    body = physics_agenda_table(
        "August 17",
        "Classwork: Unit 1 FRQ Exam",
        "Make up exams must be completed by Wednesday August 26",
    )

    with pytest.raises(CanvasAgendaNotFound, match="No sufficiently specific Canvas agenda"):
        front_page_source("11126", body, date(2026, 8, 24)).capture(include_image=False)


def test_course_can_use_canvas_without_any_fallback_source():
    course = CourseSettings.model_validate(
        {
            "name": "Canvas only",
            "prefix": "CANVAS",
            "task_list": "School",
            "canvas_course_id": "12506",
            "source": {"type": "none", "extraction": {"mode": "text"}},
        }
    )
    assert course.source.type == "none"
    assert course.source.extraction.mode.value == "text"


def _stub_capture(source_type: str) -> SourceCapture:
    return SourceCapture(
        source_key=f"{source_type}:fixture",
        source_url="https://example.test/agenda",
        source_type=source_type,
        page_hash="a" * 64,
        transcript="Agenda",
        blocks=[AgendaBlock(anchor="fixture:1", element_id="1", kind="text", text="Agenda")],
    )


def test_api_first_source_does_not_initialize_fallback_when_canvas_is_sufficient():
    created: list[str] = []

    class Primary:
        def capture(self, *, include_image):
            del include_image
            return _stub_capture("canvas")

    source = CourseAgendaSource(
        lambda: Primary(),
        lambda: created.append("fallback") or None,
        AcquisitionStrategy.AUTO,
    )

    assert source.capture(include_image=False).source_type == "canvas"
    assert created == []


def test_api_first_source_uses_configured_fallback_only_after_canvas_is_insufficient():
    class Primary:
        def capture(self, *, include_image):
            del include_image
            raise CanvasAgendaNotFound("No matching week")

    class Fallback:
        def capture(self, *, include_image):
            del include_image
            return _stub_capture("google_slides")

    capture = CourseAgendaSource(
        lambda: Primary(),
        lambda: Fallback(),
        AcquisitionStrategy.AUTO,
    ).capture(include_image=False)

    assert capture.source_type == "google_slides"
    assert capture.source_metadata["acquisition_fallback"]["from"] == "canvas_api"
