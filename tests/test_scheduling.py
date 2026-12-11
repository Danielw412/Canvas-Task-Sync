from __future__ import annotations

from datetime import date

import pytest

from canvas_task_sync.configuration import CourseSettings
from canvas_task_sync.gemini import GeminiExtractor
from canvas_task_sync.models import (
    ActionKind,
    AgendaBlock,
    BlockRole,
    Confidence,
    DayCount,
    DueRelation,
    ExtractedTask,
    SourceCapture,
    TaskClassification,
    TaskType,
)
from canvas_task_sync.scheduling import (
    EVIDENCE_TIMING_REASONS,
    SEVERAL_WEEKDAYS_REASON,
    UNCLEAR_BY_INSTRUCTION_REASON,
    build_draft_tasks,
    find_agenda_range,
    row_date_ranges,
)


class _Backend:
    def __init__(self, candidates):
        self.candidates = candidates

    def generate(self, **_):
        return self.candidates


def _extracted(spanish_capture, spanish_course, spanish_candidates):
    return GeminiExtractor(_Backend(spanish_candidates)).extract(
        spanish_capture, spanish_course
    ).tasks


def test_week_range_and_compound_row_end_are_deterministic(spanish_capture):
    assert find_agenda_range(spanish_capture) == (date(2026, 5, 25), date(2026, 5, 29))
    dates = row_date_ranges(spanish_capture)
    assert dates[("agenda_table", 3)] == (date(2026, 5, 27), date(2026, 5, 28))
    assert dates[("agenda_table", 5)] == (date(2026, 6, 1), date(2026, 6, 1))


def test_spanish_fixture_rebases_to_expected_deadlines(
    spanish_capture, spanish_course, spanish_candidates
):
    drafts, uncertain, ignored = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=_extracted(spanish_capture, spanish_course, spanish_candidates),
        today=date(2026, 8, 11),
        rebase_week=date(2026, 8, 10),
    )

    assert not uncertain
    assert not ignored
    assert [(draft.title, draft.due_date) for draft in drafts] == [
        ("[SPANISH] Complete class activity", date(2026, 8, 12)),
        ("[SPANISH] VHL practice", date(2026, 8, 14)),
        ("[SPANISH] Present hypothetical conversations", date(2026, 8, 14)),
        ("[SPANISH] Submit class activity", date(2026, 8, 14)),
        ("[SPANISH] VHL practice", date(2026, 8, 18)),
        ("[SPANISH] Bring money", date(2026, 8, 17)),
    ]
    assert all(not draft.historical for draft in drafts)
    monday_tasks = [draft for draft in drafts if draft.source_anchor.endswith("r5:c2")]
    assert [draft.ordinal for draft in monday_tasks] == [0, 1]


def test_application_policy_overrides_gemini_for_same_day_actions(
    spanish_capture, spanish_course, spanish_candidates
):
    drafts, _, _ = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=_extracted(spanish_capture, spanish_course, spanish_candidates),
        today=date(2026, 5, 1),
    )
    by_title = {draft.title: draft for draft in drafts}
    assert by_title["[SPANISH] Present hypothetical conversations"].due_date == date(
        2026, 5, 29
    )
    assert by_title["[SPANISH] Submit class activity"].due_date == date(2026, 5, 29)
    assert by_title["[SPANISH] Bring money"].due_date == date(2026, 6, 1)


def test_assessment_uses_explicit_date_then_dated_row_and_formats_title(
    spanish_capture, spanish_course
):
    explicit = ExtractedTask(
        source_anchor="table:agenda_table:r3:c2",
        source_text="Crime and Punishment Exam May 29, 2026",
        row_label="W/Th",
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.TEST,
        action_kind=ActionKind.OTHER,
        title_stem="Crime and Punishment Exam",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="2026-05-29",
        confidence=Confidence.HIGH,
    )
    row_quiz = ExtractedTask(
        source_anchor="table:agenda_table:r3:c2",
        source_text="Vocabulary",
        row_label="W/Th",
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.QUIZ,
        action_kind=ActionKind.OTHER,
        title_stem="Vocabulary",
        confidence=Confidence.HIGH,
    )
    drafts, uncertain, _ = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[explicit, row_quiz],
        today=date(2026, 5, 1),
    )
    assert not uncertain
    assert [(task.title, task.due_date, task.task_type) for task in drafts] == [
        ("[SPANISH] Crime and Punishment Exam", date(2026, 5, 29), TaskType.TEST),
        ("[SPANISH] Vocabulary Quiz", date(2026, 5, 28), TaskType.QUIZ),
    ]


def test_numeric_explicit_date_takes_precedence_over_weekday_in_evidence(
    spanish_capture, spanish_course
):
    task = ExtractedTask(
        source_anchor="table:agenda_table:r2:c2",
        source_text="Exam will be on Monday, 8/31.",
        row_label="T",
        classification=TaskClassification.CLASSWORK,
        task_type=TaskType.TEST,
        action_kind=ActionKind.COMPLETE,
        title_stem="Crime and Punishment Exam",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="Monday, 8/31",
        confidence=Confidence.HIGH,
    )

    drafts, uncertain, _ = build_draft_tasks(
        course_id="english",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )

    assert not uncertain
    assert drafts[0].due_date == date(2026, 8, 31)
    assert drafts[0].due_basis == "Explicit date stated in source evidence"


def test_header_numeric_date_uses_selected_agenda_week_for_year_context(
    spanish_capture, spanish_course
):
    header = spanish_capture.blocks[0]
    task = ExtractedTask(
        source_anchor=header.anchor,
        source_text="Exam will be on Monday, 8/31.",
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.TEST,
        action_kind=ActionKind.OTHER,
        title_stem="Crime and Punishment Exam",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="2026-08-31",
        confidence=Confidence.HIGH,
    )

    drafts, uncertain, _ = build_draft_tasks(
        course_id="english",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )

    assert not uncertain
    assert drafts[0].due_date == date(2026, 8, 31)
    assert drafts[0].due_uncertain is False


def test_multi_day_exam_is_split_into_one_dated_task_per_section(
    spanish_capture, spanish_course
):
    header = spanish_capture.blocks[0]
    task = ExtractedTask(
        source_anchor=header.anchor,
        source_text=(
            "Unit 1 Exam: Tuesday September 8: Free Response Question (FRQ) Section "
            "Wednesday September 9: Multiple Choice Question (MCQ) Section"
        ),
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.TEST,
        action_kind=ActionKind.OTHER,
        title_stem="Unit 1 Exam",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="September 8 and September 9",
        confidence=Confidence.HIGH,
    )

    drafts, uncertain, _ = build_draft_tasks(
        course_id="physics",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )

    assert not uncertain
    assert sorted((draft.title, draft.due_date) for draft in drafts) == [
        ("[SPANISH] Unit 1 FRQ Exam", date(2026, 9, 8)),
        ("[SPANISH] Unit 1 MCQ Exam", date(2026, 9, 9)),
    ]
    assert all(not draft.due_uncertain for draft in drafts)


def test_undated_assessment_without_a_dated_row_is_imported_as_due_uncertain(
    spanish_capture, spanish_course
):
    header = spanish_capture.blocks[0]
    assessment = ExtractedTask(
        source_anchor=header.anchor,
        source_text="Course final exam",
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.TEST,
        action_kind=ActionKind.OTHER,
        title_stem="Course Final",
        confidence=Confidence.HIGH,
    )
    drafts, uncertain, _ = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[assessment],
        today=date(2026, 5, 1),
    )
    assert len(drafts) == 1
    assert not uncertain
    assert drafts[0].due_date is None
    assert drafts[0].due_uncertain is True
    assert "dated agenda row" in drafts[0].due_uncertain_reason


def test_holidays_and_ordinary_in_class_activity_are_ignored(
    spanish_capture, spanish_course
):
    tasks = [
        ExtractedTask(
            source_anchor="table:agenda_table:r1:c1",
            source_text="Memorial Day",
            row_label="M",
            classification=TaskClassification.CLASSWORK,
            action_kind=ActionKind.OTHER,
            title_stem="Memorial Day",
            due_relation=DueRelation.NONE,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r0:c1",
            source_text="Learning Activities / Learning Targets",
            classification=TaskClassification.CLASSWORK,
            action_kind=ActionKind.OTHER,
            title_stem="Learning targets",
            due_relation=DueRelation.NONE,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r2:c1",
            source_text="La profesora explicará cómo se calificará la actividad",
            row_label="T",
            classification=TaskClassification.CLASSWORK,
            action_kind=ActionKind.OTHER,
            title_stem="Grading explanation",
            due_relation=DueRelation.NONE,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r5:c1",
            source_text="Actividad de De Niño y repaso de gramática",
            row_label="M",
            classification=TaskClassification.CLASSWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem="De Niño activity",
            due_relation=DueRelation.NONE,
            confidence=Confidence.HIGH,
        ),
    ]
    drafts, uncertain, ignored = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=tasks,
        today=date(2026, 5, 1),
    )
    assert not drafts
    assert not uncertain
    assert {item.title for item in ignored} == {
        "Memorial Day",
        "De Niño activity",
        "Learning targets",
        "Grading explanation",
    }


def test_unsupported_explicit_date_is_imported_as_due_uncertain(
    spanish_capture, spanish_course
):
    task = ExtractedTask(
        source_anchor="table:agenda_table:r2:c2",
        source_text="Completar actividad de la clase",
        row_label="T",
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        title_stem="Complete class activity",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="2026-05-28",
        confidence=Confidence.HIGH,
    )
    drafts, uncertain, _ = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )
    assert len(drafts) == 1
    assert not uncertain
    assert drafts[0].due_date is None
    assert drafts[0].due_uncertain is True
    assert "not present" in drafts[0].due_uncertain_reason


def test_duplicate_gemini_candidates_are_collapsed_by_application_code(
    spanish_capture, spanish_course, spanish_candidates
):
    tasks = _extracted(spanish_capture, spanish_course, spanish_candidates)
    drafts, uncertain, ignored = build_draft_tasks(
        course_id="spanish",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[tasks[0], tasks[0].model_copy(deep=True)],
        today=date(2026, 5, 1),
    )
    assert len(drafts) == 1
    assert not uncertain
    assert len(ignored) == 1
    assert "Duplicate extraction" in ignored[0].reason


def test_repeated_homework_is_due_after_latest_consecutive_occurrence(spanish_course):
    rows = [
        (1, "Monday", "No School"),
        (
            2,
            "Tuesday",
            "Read chapter 3 in the text book, and sign up for AP Classroom Using the Join Codes.",
        ),
        (
            3,
            "Wednesday",
            "Read chapter 3 in the text book, and sign up for AP Classroom Using the Join Codes",
        ),
        (
            4,
            "Thursday",
            "Read chapter 2 in the text book, and sign up for AP Classroom Using the Join Codes",
        ),
        (
            5,
            "Friday",
            "Read chapter 2 in the text book, and sign up for AP Classroom Using the Join Codes",
        ),
    ]
    blocks = [
        AgendaBlock(
            anchor="header",
            element_id="agenda",
            kind="heading",
            role=BlockRole.HEADER,
            text="August 17-21, 2026",
        )
    ]
    blocks.extend(
        AgendaBlock(
            anchor=f"table:agenda:r{row}:c2",
            element_id="agenda",
            kind="table_cell",
            role=BlockRole.ASSIGNMENTS,
            row_index=row,
            column_index=2,
            row_label=label,
            text=text,
            order=row,
        )
        for row, label, text in rows
    )
    capture = SourceCapture(
        source_key="canvas:physics:week:2026-08-17",
        source_url="https://canvas.example/physics",
        page_hash="fixture",
        transcript="\n".join(block.text for block in blocks),
        blocks=blocks,
    )
    tasks = [
        ExtractedTask(
            source_anchor="table:agenda:r2:c2",
            source_text="Read chapter 3 in the text book",
            row_label="Tuesday",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.READ,
            title_stem="Read chapter 3",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda:r2:c2",
            source_text="sign up for AP Classroom Using the Join Codes",
            row_label="Tuesday",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.OTHER,
            title_stem="Sign up for AP Classroom",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda:r4:c2",
            source_text="Read chapter 2 in the text book",
            row_label="Thursday",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.READ,
            title_stem="Read chapter 2",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
    ]

    drafts, uncertain, ignored = build_draft_tasks(
        course_id="physics",
        course=spanish_course,
        capture=capture,
        tasks=tasks,
        today=date(2026, 8, 17),
    )

    assert not uncertain
    assert not ignored
    assert [(draft.title, draft.source_date, draft.due_date) for draft in drafts] == [
        ("[SPANISH] Read chapter 3", date(2026, 8, 19), date(2026, 8, 20)),
        ("[SPANISH] Sign up for AP Classroom", date(2026, 8, 21), date(2026, 8, 24)),
        ("[SPANISH] Read chapter 2", date(2026, 8, 21), date(2026, 8, 24)),
    ]


def test_repeated_candidates_collapse_to_latest_scheduled_occurrence(spanish_course):
    blocks = [
        AgendaBlock(
            anchor="header",
            element_id="agenda",
            kind="heading",
            role=BlockRole.HEADER,
            text="August 17-21, 2026",
        ),
        AgendaBlock(
            anchor="table:agenda:r2:c2",
            element_id="agenda",
            kind="table_cell",
            role=BlockRole.ASSIGNMENTS,
            row_index=2,
            column_index=2,
            row_label="Tuesday",
            text="Read chapter 3 in the text book",
        ),
        AgendaBlock(
            anchor="table:agenda:r3:c2",
            element_id="agenda",
            kind="table_cell",
            role=BlockRole.ASSIGNMENTS,
            row_index=3,
            column_index=2,
            row_label="Wednesday",
            text="Read chapter 3 in the text book",
        ),
    ]
    capture = SourceCapture(
        source_key="canvas:physics:week:2026-08-17",
        source_url="https://canvas.example/physics",
        page_hash="fixture",
        transcript="\n".join(block.text for block in blocks),
        blocks=blocks,
    )
    tasks = [
        ExtractedTask(
            source_anchor=anchor,
            source_text="Read chapter 3 in the text book",
            row_label=label,
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.READ,
            title_stem="Read chapter 3",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        )
        for anchor, label in (
            ("table:agenda:r2:c2", "Tuesday"),
            ("table:agenda:r3:c2", "Wednesday"),
        )
    ]

    drafts, uncertain, ignored = build_draft_tasks(
        course_id="physics",
        course=spanish_course,
        capture=capture,
        tasks=tasks,
        today=date(2026, 8, 17),
    )

    assert not uncertain
    assert len(drafts) == 1
    assert drafts[0].source_date == date(2026, 8, 19)
    assert drafts[0].due_date == date(2026, 8, 20)
    assert len(ignored) == 1
    assert "latest consecutive agenda row" in ignored[0].reason


def test_statistics_agenda_classwork_default_due_and_explicit_thursday(
    spanish_capture, spanish_course
):
    replacements = {
        "table:agenda_table:r2:c1": (
            "Practice identifying null and alternative hypotheses",
            "T",
        ),
        "table:agenda_table:r2:c2": (
            "Complete Unit 6 AP Classroom practice problems",
            "T",
        ),
        "table:agenda_table:r3:c0": ("W", "W"),
        "table:agenda_table:r3:c1": ("Work through released AP FRQs", "W"),
        "table:agenda_table:r3:c2": (
            "Complete 2022 AP FRQ #4\nBring completed FRQ to class Thursday",
            "W",
        ),
    }
    blocks = [
        block.model_copy(
            update={
                "text": replacements[block.anchor][0],
                "row_label": replacements[block.anchor][1],
            }
        )
        if block.anchor in replacements
        else block
        for block in spanish_capture.blocks
    ]
    capture = spanish_capture.model_copy(update={"blocks": blocks})
    tasks = [
        ExtractedTask(
            source_anchor="table:agenda_table:r2:c1",
            source_text="Practice identifying null and alternative hypotheses",
            row_label="T",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem="Practice identifying hypotheses",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r2:c2",
            source_text="Complete Unit 6 AP Classroom practice problems",
            row_label="T",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem="Complete Unit 6 practice",
            due_relation=DueRelation.NONE,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r3:c1",
            source_text="Work through released AP FRQs",
            row_label="W",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem="Work through released AP FRQs",
            due_relation=DueRelation.NEXT_CLASS,
            confidence=Confidence.HIGH,
        ),
        ExtractedTask(
            source_anchor="table:agenda_table:r3:c2",
            source_text="Bring completed FRQ to class Thursday",
            row_label="W",
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.BRING,
            title_stem="Bring completed FRQ",
            due_relation=DueRelation.SAME_DAY,
            confidence=Confidence.HIGH,
        ),
    ]

    drafts, uncertain, ignored = build_draft_tasks(
        course_id="statistics",
        course=spanish_course,
        capture=capture,
        tasks=tasks,
        today=date(2026, 5, 1),
    )

    assert not uncertain
    assert [(item.title, item.due_date) for item in drafts] == [
        ("[SPANISH] Complete Unit 6 practice", date(2026, 5, 27)),
        ("[SPANISH] Bring completed FRQ", date(2026, 5, 28)),
    ]
    assert {item.title for item in ignored} == {
        "Practice identifying hypotheses",
        "Work through released AP FRQs",
    }


def test_assignment_work_days_collapse_into_the_later_submission(spanish_course):
    rows = [(2, "T", "Unit 2 Assignment 1"), (3, "W", "Submit : Unit 2 Assignment 1")]
    blocks = [
        AgendaBlock(
            anchor="header",
            element_id="agenda",
            kind="heading",
            role=BlockRole.HEADER,
            text="September 14-18, 2026",
        ),
        *(
            AgendaBlock(
                anchor=f"table:agenda:r{row}:c2",
                element_id="agenda",
                kind="table_cell",
                role=BlockRole.ASSIGNMENTS,
                row_index=row,
                column_index=2,
                row_label=label,
                text=text,
                order=row,
            )
            for row, label, text in rows
        ),
    ]
    capture = SourceCapture(
        source_key="canvas:physics:week:2026-09-14",
        source_url="https://canvas.example/physics",
        page_hash="fixture",
        transcript="\n".join(block.text for block in blocks),
        blocks=blocks,
    )
    tasks = [
        ExtractedTask(
            source_anchor=f"table:agenda:r{row}:c2",
            source_text=text,
            row_label=label,
            classification=TaskClassification.CLASSWORK,
            action_kind=action,
            title_stem="Unit 2 Assignment 1",
            due_relation=DueRelation.SAME_DAY,
            confidence=Confidence.HIGH,
        )
        for (row, label, text), action in zip(
            rows, (ActionKind.COMPLETE, ActionKind.SUBMIT), strict=True
        )
    ]

    drafts, uncertain, ignored = build_draft_tasks(
        course_id="physics",
        course=spanish_course,
        capture=capture,
        tasks=tasks,
        today=date(2026, 9, 14),
    )

    assert not uncertain
    assert [(draft.action_kind, draft.due_date) for draft in drafts] == [
        (ActionKind.SUBMIT, date(2026, 9, 16))
    ]
    assert [item.reason for item in ignored] == [
        "Work on this assignment is tracked by its later submission task."
    ]


def test_weekday_only_explicit_due_date_resolves_within_the_agenda_week(
    spanish_capture, spanish_course
):
    header = spanish_capture.blocks[0]
    task = ExtractedTask(
        source_anchor=header.anchor,
        source_text="Unit 2 AP Classroom MC/FR Due Thursday at midnight",
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        title_stem="Unit 2 AP Classroom MC/FR",
        due_relation=DueRelation.EXPLICIT_DATE,
        explicit_due_date="Thursday at midnight",
        confidence=Confidence.HIGH,
    )

    drafts, uncertain, _ = build_draft_tasks(
        course_id="chemistry",
        course=spanish_course,
        capture=spanish_capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )

    assert not uncertain
    assert drafts[0].due_date == date(2026, 5, 28)
    assert drafts[0].due_uncertain is False
    assert drafts[0].due_basis == "Weekday explicitly stated in source evidence"


def _row_task(source_text, **overrides):
    # Row r2 of the fixture is Tuesday May 26, 2026, in the Assignments column.
    fields = {
        "source_anchor": "table:agenda_table:r2:c2",
        "source_text": source_text,
        "row_label": "T",
        "classification": TaskClassification.HOMEWORK,
        "action_kind": ActionKind.COMPLETE,
        "title_stem": "Assignment",
        "confidence": Confidence.HIGH,
    }
    return ExtractedTask(**{**fields, **overrides})


def _single_draft(capture, course, task):
    drafts, uncertain, _ = build_draft_tasks(
        course_id="fixture",
        course=course,
        capture=capture,
        tasks=[task],
        today=date(2026, 5, 1),
    )
    assert not uncertain
    assert len(drafts) == 1
    return drafts[0]


@pytest.mark.parametrize(
    ("source_text", "explicit_due_date", "expected"),
    [
        # Abbreviated month with a period: the shape of the Frankenstein deadline.
        ("Frankenstein due Oct. 8. Here is the Intro to novel.", "Oct. 8", date(2026, 10, 8)),
        ("Revised paragraph due Sept 21", "Sept. 21", date(2026, 9, 21)),
        ("All unit 2 exams must be completed by October 9th", "October 9th", date(2026, 10, 9)),
        # Gemini sometimes returns a timestamp or the wrong year; the evidence decides.
        ("Frankenstein due Oct. 8.", "2026-10-08T00:00:00", date(2026, 10, 8)),
        ("Exam will be on Monday, 8/31.", "2020-08-31", date(2026, 8, 31)),
        # No usable proposal: a single date in the evidence is the deadline.
        ("Due on Monday August 24: Unit 1 Assignment 1", None, date(2026, 8, 24)),
        ("Frankenstein due Oct. 8.", "the date listed", date(2026, 10, 8)),
    ],
)
def test_explicit_dates_resolve_from_evidence_in_common_teacher_formats(
    spanish_capture, spanish_course, source_text, explicit_due_date, expected
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            source_text,
            due_relation=DueRelation.EXPLICIT_DATE,
            explicit_due_date=explicit_due_date,
        ),
    )

    assert draft.due_date == expected
    assert draft.due_uncertain is False
    assert draft.due_basis == "Explicit date stated in source evidence"


def test_weekday_with_a_calendar_date_uses_that_date_not_the_next_weekday(
    spanish_capture, spanish_course
):
    # Gemini called this same_day. On the May 26 row, "Monday" alone would mean June 1.
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Exam will be on Monday, 8/31.",
            task_type=TaskType.TEST,
            action_kind=ActionKind.OTHER,
            title_stem="Crime and Punishment Exam",
            due_relation=DueRelation.SAME_DAY,
        ),
    )

    assert draft.due_date == date(2026, 8, 31)


def test_weekday_and_date_that_disagree_stay_uncertain(spanish_capture, spanish_course):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Quiz Tuesday, 8/31",  # August 31, 2026 is a Monday.
            task_type=TaskType.QUIZ,
            action_kind=ActionKind.OTHER,
            title_stem="Vocabulary",
            due_relation=DueRelation.EXPLICIT_DATE,
            explicit_due_date="Tuesday",
        ),
    )

    assert draft.due_date is None
    assert draft.due_uncertain is True
    assert "disagree" in draft.due_uncertain_reason


@pytest.mark.parametrize(
    ("relation", "explicit_due_date"),
    [(DueRelation.SAME_DAY, None), (DueRelation.EXPLICIT_DATE, "next week")],
)
def test_assessment_announced_for_next_week_is_not_placed_on_its_row(
    spanish_capture, spanish_course, relation, explicit_due_date
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Exam will be next week.",
            task_type=TaskType.TEST,
            action_kind=ActionKind.OTHER,
            title_stem="Crime and Punishment Exam",
            due_relation=relation,
            explicit_due_date=explicit_due_date,
        ),
    )

    assert draft.due_date is None
    assert draft.due_uncertain is True
    assert "vague" in draft.due_uncertain_reason


@pytest.mark.parametrize(
    ("source_text", "action_kind", "relation", "explicit_due_date", "expected", "basis"),
    [
        # A same-day deadline in the evidence beats the next-class homework default.
        (
            "Time in class for Pearson Study Plan. Closes at 9 pm",
            ActionKind.COMPLETE,
            DueRelation.NEXT_CLASS,
            None,
            date(2026, 5, 26),
            "Same-day deadline stated in source evidence",
        ),
        # "Tomorrow" beats the same-day default for bring actions.
        (
            "Bring your copy of the novel to class tomorrow.",
            ActionKind.BRING,
            DueRelation.SAME_DAY,
            None,
            date(2026, 5, 27),
            "Next class stated in source evidence",
        ),
        # An explicit relation whose "date" is relative wording falls back to row policy.
        (
            "Complete the reading survey for start of class tomorrow.",
            ActionKind.COMPLETE,
            DueRelation.EXPLICIT_DATE,
            "tomorrow",
            date(2026, 5, 27),
            "Next class stated in source evidence",
        ),
    ],
)
def test_timing_stated_in_the_evidence_outranks_relation_defaults(
    spanish_capture,
    spanish_course,
    source_text,
    action_kind,
    relation,
    explicit_due_date,
    expected,
    basis,
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            source_text,
            action_kind=action_kind,
            due_relation=relation,
            explicit_due_date=explicit_due_date,
        ),
    )

    assert (draft.due_date, draft.due_basis) == (expected, basis)


def test_undated_explicit_assessment_falls_back_to_its_agenda_row(
    spanish_capture, spanish_course
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Take the Unit 2 Atomic Theory Free Response Test In Class",
            task_type=TaskType.TEST,
            action_kind=ActionKind.OTHER,
            title_stem="Unit 2 Atomic Theory Test",
            due_relation=DueRelation.EXPLICIT_DATE,
            explicit_due_date="in class",
        ),
    )

    assert draft.due_date == date(2026, 5, 26)
    assert draft.due_basis == "Assessment scheduled on its agenda row"


def test_fraction_is_not_read_as_a_calendar_date(spanish_capture, spanish_course):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Finish 1/2 of the packet for tomorrow",
            due_relation=DueRelation.EXPLICIT_DATE,
            explicit_due_date=None,
        ),
    )

    assert draft.due_date == date(2026, 5, 27)


@pytest.mark.parametrize(
    ("title_stem", "task_type", "expected"),
    [
        ("Unit 2 Exam FRQ Section", TaskType.TEST, "[SPANISH] Unit 2 FRQ Exam"),
        ("Unit 2 FRQ Section Exam", TaskType.TEST, "[SPANISH] Unit 2 FRQ Exam"),
        ("Crime and Punishment Exam", TaskType.TEST, "[SPANISH] Crime and Punishment Exam"),
        ("Section A Test", TaskType.TEST, "[SPANISH] Section A Test"),
        ("Course Final", TaskType.TEST, "[SPANISH] Course Final"),
        ("Quiz on Chapter 3", TaskType.QUIZ, "[SPANISH] Chapter 3 Quiz"),
        ("Vocabulary", TaskType.QUIZ, "[SPANISH] Vocabulary Quiz"),
    ],
)
def test_assessment_titles_have_one_canonical_form(
    spanish_capture, spanish_course, title_stem, task_type, expected
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Assessment in class",
            task_type=task_type,
            action_kind=ActionKind.OTHER,
            title_stem=title_stem,
            due_relation=DueRelation.SAME_DAY,
        ),
    )

    assert draft.title == expected


FRIDAY_ROW = {"source_anchor": "table:agenda_table:r4:c2", "row_label": "F"}


@pytest.mark.parametrize(
    ("row", "offset", "unit", "action_kind", "expected", "basis"),
    [
        ({}, 2, DayCount.CALENDAR_DAYS, ActionKind.COMPLETE, date(2026, 5, 28),
         "Due 2 days after its agenda row"),
        # Calendar days are literal, even across a weekend.
        (FRIDAY_ROW, 2, DayCount.CALENDAR_DAYS, ActionKind.COMPLETE, date(2026, 5, 31),
         "Due 2 days after its agenda row"),
        # Class days skip days the course does not meet.
        (FRIDAY_ROW, 2, DayCount.CLASS_DAYS, ActionKind.COMPLETE, date(2026, 6, 2),
         "Due 2 class days after its agenda row"),
        (FRIDAY_ROW, 1, DayCount.CLASS_DAYS, ActionKind.COMPLETE, date(2026, 6, 1),
         "Due 1 class day after its agenda row"),
        # A course rule outranks the same-day default for submit actions.
        ({}, 2, None, ActionKind.SUBMIT, date(2026, 5, 28), "Due 2 days after its agenda row"),
    ],
)
def test_days_after_rule_is_scheduled_from_the_agenda_row(
    spanish_capture, spanish_course, row, offset, unit, action_kind, expected, basis
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            "Open Pearson",
            action_kind=action_kind,
            due_relation=DueRelation.DAYS_AFTER,
            due_offset_days=offset,
            due_offset_unit=unit,
            **row,
        ),
    )

    assert (draft.due_date, draft.due_basis, draft.due_uncertain) == (expected, basis, False)


@pytest.mark.parametrize(
    ("source_text", "expected"),
    [
        ("Pearson 1.4 due Friday", date(2026, 5, 29)),  # "Unless specified otherwise."
        ("Pearson Study Plan closes at 9 pm", date(2026, 5, 26)),
    ],
)
def test_deadline_stated_in_the_source_outranks_a_days_after_rule(
    spanish_capture, spanish_course, source_text, expected
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task(
            source_text,
            due_relation=DueRelation.DAYS_AFTER,
            due_offset_days=2,
            due_offset_unit=DayCount.CALENDAR_DAYS,
        ),
    )

    assert draft.due_date == expected


@pytest.mark.parametrize("offset", [None, 0, 45])
def test_days_after_rule_without_a_usable_offset_is_due_uncertain(
    spanish_capture, spanish_course, offset
):
    draft = _single_draft(
        spanish_capture,
        spanish_course,
        _row_task("Open Pearson", due_relation=DueRelation.DAYS_AFTER, due_offset_days=offset),
    )

    assert draft.due_date is None
    assert draft.due_uncertain is True
    assert "days after assignment" in draft.due_uncertain_reason


def test_days_after_cannot_be_a_course_default_without_a_number(spanish_course):
    settings = spanish_course.model_dump(mode="json")
    settings["source"]["extraction"]["assignments_default_due"] = "days_after"

    with pytest.raises(ValueError, match="AI instructions"):
        CourseSettings.model_validate(settings)


def test_date_stated_in_a_day_cell_wins_over_counting_from_the_week_heading():
    # The heading still names last week, but each day cell states its own date.
    blocks = [
        AgendaBlock(
            anchor="header",
            element_id="agenda",
            kind="heading",
            role=BlockRole.HEADER,
            text="September 14-18, 2026",
        ),
        AgendaBlock(
            anchor="table:agenda:r1:c0",
            element_id="agenda",
            kind="table_cell",
            role=BlockRole.DAY,
            row_index=1,
            column_index=0,
            row_label="Monday",
            text="Monday\nSeptember 21st\nB Day",
        ),
        AgendaBlock(
            anchor="table:agenda:r2:c0",
            element_id="agenda",
            kind="table_cell",
            role=BlockRole.DAY,
            row_index=2,
            column_index=0,
            row_label="Tuesday",
            text="Tuesday\nSeptember 29th",  # The wrong weekday for that date: ignored.
        ),
    ]
    capture = SourceCapture(
        source_key="canvas:chem:week:2026-09-21",
        source_url="https://canvas.example/chem",
        page_hash="fixture",
        transcript="\n".join(block.text for block in blocks),
        blocks=blocks,
    )

    dates = row_date_ranges(capture)

    assert dates[("agenda", 1)] == (date(2026, 9, 21), date(2026, 9, 21))
    assert dates[("agenda", 2)] == (date(2026, 9, 22), date(2026, 9, 22))


# Regression cases from audited runs. The week of Monday December 7, 2026: each weekday row
# has a Learning Activities cell (c1) and an Assignments cell (c2).
DECEMBER_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")


def _december_capture(cells):
    """``cells`` maps (row label, role) to text; rows are Monday..Friday, Dec 7-11, 2026."""
    blocks = [
        AgendaBlock(
            anchor="header",
            element_id="agenda",
            kind="heading",
            role=BlockRole.HEADER,
            text="December 7-11, 2026",
        )
    ]
    for row_index, label in enumerate(DECEMBER_WEEKDAYS, start=1):
        for column_index, role in ((1, BlockRole.LEARNING), (2, BlockRole.ASSIGNMENTS)):
            blocks.append(
                AgendaBlock(
                    anchor=f"table:agenda:r{row_index}:c{column_index}",
                    element_id="agenda",
                    kind="table_cell",
                    role=role,
                    row_index=row_index,
                    column_index=column_index,
                    row_label=label,
                    text=cells.get((label, role), ""),
                )
            )
    return SourceCapture(
        source_key="canvas:course:week:2026-12-07",
        source_url="https://canvas.example/course",
        page_hash="fixture",
        transcript="\n".join(block.text for block in blocks),
        blocks=blocks,
    )


def _december_course(*, same_day=("bring", "present", "submit"), ai_instructions=""):
    return CourseSettings.model_validate(
        {
            "name": "Fixture course",
            "prefix": "FIX",
            "task_list": "School",
            "timezone": "America/New_York",
            "meeting_days": ["mon", "tue", "wed", "thu", "fri"],
            "ai_instructions": ai_instructions,
            "source": {
                "type": "google_slides",
                "url": "https://docs.google.com/presentation/d/fixture/edit",
                "page_id": "page",
                "extraction": {"same_day_action_kinds": list(same_day)},
            },
        }
    )


def _december_task(label, role, source_text, **overrides):
    row_index = DECEMBER_WEEKDAYS.index(label) + 1
    column_index = 1 if role == BlockRole.LEARNING else 2
    fields = {
        "source_anchor": f"table:agenda:r{row_index}:c{column_index}",
        "source_text": source_text,
        "row_label": label,
        "classification": TaskClassification.CLASSWORK,
        "action_kind": ActionKind.OTHER,
        "title_stem": "Agenda item",
        "due_relation": DueRelation.NONE,
        "confidence": Confidence.HIGH,
    }
    return ExtractedTask(**{**fields, **overrides})


def _schedule(course, cells, tasks):
    return build_draft_tasks(
        course_id="fixture",
        course=course,
        capture=_december_capture(cells),
        tasks=tasks,
        today=date(2026, 12, 1),
    )


@pytest.mark.parametrize(
    ("label", "source_text", "action", "expected", "basis"),
    [
        (
            "Monday",
            "Read chapters 1 and 2 of Sound and Sense for tomorrow",
            ActionKind.READ,
            date(2026, 12, 8),
            "Next class stated in source evidence",
        ),
        (
            "Tuesday",
            "annotate all poems in Poetry Packet 2 for start of class tomorrow",
            ActionKind.COMPLETE,
            date(2026, 12, 9),
            "Next class stated in source evidence",
        ),
        (
            "Wednesday",
            "Annotate poetry handout for tomorrow",
            ActionKind.COMPLETE,
            date(2026, 12, 10),
            "Next class stated in source evidence",
        ),
        (
            "Thursday",
            "Due: Elements of Classical Conditioning [above]",
            ActionKind.COMPLETE,
            date(2026, 12, 10),
            "Marked \"Due:\" in source evidence; due on its agenda row",
        ),
    ],
)
def test_learning_activity_with_stated_timing_is_not_dropped(
    label, source_text, action, expected, basis
):
    task = _december_task(
        label, BlockRole.LEARNING, source_text, action_kind=action, title_stem="Homework"
    )
    drafts, uncertain, ignored = _schedule(
        _december_course(), {(label, BlockRole.LEARNING): source_text}, [task]
    )

    assert not uncertain
    assert not ignored
    assert [(draft.due_date, draft.due_basis) for draft in drafts] == [(expected, basis)]


def test_learning_activity_without_timing_is_still_ordinary_classwork():
    text = "Discuss the poem in small groups"
    task = _december_task("Monday", BlockRole.LEARNING, text, action_kind=ActionKind.PRACTICE)
    drafts, _, ignored = _schedule(
        _december_course(), {("Monday", BlockRole.LEARNING): text}, [task]
    )

    assert not drafts
    assert [item.reason for item in ignored] == ["Ordinary classwork has no supported deadline."]


LEWIS = "Unit 6 Lewis structures packet"


def test_course_instruction_can_leave_a_due_date_unclear():
    course = _december_course(ai_instructions="put due date unclear if its unclear")
    task = _december_task(
        "Monday",
        BlockRole.ASSIGNMENTS,
        LEWIS,
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        title_stem="Lewis structures packet",
        due_relation=DueRelation.UNCLEAR,
    )
    drafts, uncertain, ignored = _schedule(
        course, {("Monday", BlockRole.ASSIGNMENTS): LEWIS}, [task]
    )

    assert not uncertain and not ignored
    (draft,) = drafts
    assert draft.due_date is None
    assert draft.due_uncertain is True
    assert draft.due_uncertain_reason == UNCLEAR_BY_INSTRUCTION_REASON
    # Like literal "TBD", this withdraws a fake date an earlier sync set.
    assert UNCLEAR_BY_INSTRUCTION_REASON in EVIDENCE_TIMING_REASONS


def test_unclear_without_a_course_instruction_keeps_the_normal_default():
    task = _december_task(
        "Monday",
        BlockRole.ASSIGNMENTS,
        LEWIS,
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        due_relation=DueRelation.UNCLEAR,
    )
    drafts, _, _ = _schedule(
        _december_course(), {("Monday", BlockRole.ASSIGNMENTS): LEWIS}, [task]
    )

    assert [(draft.due_date, draft.due_uncertain) for draft in drafts] == [
        (date(2026, 12, 8), False)
    ]


def test_unclear_yields_to_timing_the_evidence_states():
    course = _december_course(ai_instructions="put due date unclear if its unclear")
    text = "Lewis structures packet due Thursday"
    task = _december_task(
        "Monday",
        BlockRole.ASSIGNMENTS,
        text,
        classification=TaskClassification.HOMEWORK,
        due_relation=DueRelation.UNCLEAR,
    )
    drafts, _, _ = _schedule(course, {("Monday", BlockRole.ASSIGNMENTS): text}, [task])

    assert [(draft.due_date, draft.due_uncertain) for draft in drafts] == [
        (date(2026, 12, 10), False)
    ]


@pytest.mark.parametrize(
    ("source_text", "expected"),
    [
        # Alternatives leave the earliest day, not the last one named.
        ("You may test either on Tuesday or Wednesday.", date(2026, 12, 8)),
        ("Test Wednesday or Tuesday", date(2026, 12, 8)),
        # The day a deadline word introduces wins over another day mentioned in passing.
        ("Quiz Tuesday (review Monday)", date(2026, 12, 8)),
        ("Review on Thursday; quiz Friday", date(2026, 12, 11)),
        # Nothing says which day is the deadline: uncertain rather than a guess.
        ("Stations Tuesday and Thursday", None),
        ("Quiz Tuesday, retake quiz Thursday", None),
    ],
)
def test_several_weekdays_in_one_phrase(source_text, expected):
    task = _december_task(
        "Monday",
        BlockRole.ASSIGNMENTS,
        source_text,
        classification=TaskClassification.HOMEWORK,
        task_type=TaskType.QUIZ,
        title_stem="Unit quiz",
        due_relation=DueRelation.SAME_DAY,
    )
    drafts, uncertain, _ = _schedule(
        _december_course(), {("Monday", BlockRole.ASSIGNMENTS): source_text}, [task]
    )

    assert not uncertain
    (draft,) = drafts
    assert draft.due_date == expected
    if expected is None:
        assert draft.due_uncertain is True
        assert draft.due_uncertain_reason == SEVERAL_WEEKDAYS_REASON


def test_row_weekday_with_a_due_weekday_uses_the_due_weekday():
    text = "Monday: lab worksheet due Wednesday"
    task = _december_task(
        "Monday",
        BlockRole.ASSIGNMENTS,
        text,
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
    )
    drafts, _, _ = _schedule(
        _december_course(), {("Monday", BlockRole.ASSIGNMENTS): text}, [task]
    )

    assert [draft.due_date for draft in drafts] == [date(2026, 12, 9)]


def test_work_on_is_not_a_same_day_completion():
    course = _december_course(same_day=("bring", "present", "submit", "complete"))
    work_on = "work on : Unit 6 Assignment 2 (Unit 5&6 Review)"
    finish = "Complete Unit 6 Assignment 3"
    tasks = [
        _december_task(
            "Monday",
            BlockRole.ASSIGNMENTS,
            text,
            classification=TaskClassification.HOMEWORK,
            action_kind=ActionKind.COMPLETE,
            title_stem=title,
        )
        for text, title in ((work_on, "Unit 6 Assignment 2"), (finish, "Unit 6 Assignment 3"))
    ]
    drafts, _, _ = _schedule(
        course, {("Monday", BlockRole.ASSIGNMENTS): f"{work_on}\n{finish}"}, tasks
    )

    by_title = {draft.title: draft.due_date for draft in drafts}
    # Not due on its own row: the normal next-class default applies.
    assert by_title["[FIX] Unit 6 Assignment 2"] == date(2026, 12, 8)
    assert by_title["[FIX] Unit 6 Assignment 3"] == date(2026, 12, 7)
