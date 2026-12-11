from __future__ import annotations

from datetime import date

from canvas_task_sync.managed_notes import (
    GENERATED_DESCRIPTION_END,
    GENERATED_DESCRIPTION_START,
    build_managed_block,
    compose_task_notes,
    merge_notes,
    parse_notes,
    set_due_date_uncertain_note,
    strip_managed_block,
)
from canvas_task_sync.models import ActionKind, DraftTask, TaskClassification


def _draft(due=date(2026, 8, 12), *, assignment_url=None):
    return DraftTask(
        course_id="spanish",
        source_key="google_slides:fixture:page",
        source_url="https://example.invalid/source",
        assignment_url=assignment_url,
        source_anchor="table:agenda:r2:c2",
        source_text="Completar actividad de la clase",
        title="[SPANISH] Complete class activity",
        details="Pages 10-12",
        classification=TaskClassification.HOMEWORK,
        action_kind=ActionKind.COMPLETE,
        due_date=due,
        due_basis="Assignments-column work due next configured class",
        fingerprint="fingerprint",
    )


def test_marker_contains_recovery_identity_and_exact_evidence():
    block = build_managed_block(_draft(), "logical-id")
    parsed = parse_notes(block)
    assert parsed.metadata["logical_id"] == "logical-id"
    assert parsed.metadata["source_anchor"] == "table:agenda:r2:c2"
    assert parsed.metadata["source_text"] == "Completar actividad de la clase"
    assert "Pages 10-12" in block
    assert "Exact source evidence:\nCompletar actividad de la clase" in block


def test_replacing_marker_preserves_user_notes_outside_block():
    old = build_managed_block(_draft(), "logical-id")
    new = build_managed_block(_draft(date(2026, 8, 13)), "logical-id")
    existing = f"Remember to ask the teacher.\n\n{old}\n\nBring a blue pen."

    merged = merge_notes(existing, new)

    assert merged.count("canvas-task-sync managed v1") == 1
    assert "Remember to ask the teacher." in merged
    assert "Bring a blue pen." in merged
    assert "Due: 2026-08-13" in merged
    assert "Due: 2026-08-12" not in merged


def test_replacing_marker_preserves_outside_bytes_and_position():
    old = build_managed_block(_draft(), "logical-id")
    new = build_managed_block(_draft(date(2026, 8, 13)), "logical-id")
    prefix = "  exact prefix spacing\n\n"
    suffix = "\n\nexact suffix spacing  "
    existing = f"{prefix}{old}{suffix}"
    assert merge_notes(existing, new) == f"{prefix}{new}{suffix}"


def test_legacy_block_can_be_removed_without_changing_user_note_text():
    block = build_managed_block(_draft(), "logical-id")
    assert strip_managed_block(merge_notes("My exact note", block)) == "My exact note"
    assert strip_managed_block(block) == ""


def test_due_date_uncertain_note_is_exact_and_preserves_user_notes():
    marked = set_due_date_uncertain_note("Keep my note exactly.", uncertain=True)
    assert marked == "Keep my note exactly.\n\nDue date uncertain"
    assert set_due_date_uncertain_note(marked, uncertain=False) == "Keep my note exactly."
    assert set_due_date_uncertain_note(marked, uncertain=True) == marked


def test_generated_description_contains_only_current_details():
    original = _draft(assignment_url="https://canvas.example/courses/7/assignments/10")
    notes = compose_task_notes("", original)
    assert notes == "Pages 10-12"

    changed = original.model_copy(
        update={
            "details": "Complete only the odd-numbered problems.",
            "assignment_url": "https://canvas.example/courses/7/assignments/11",
        }
    )
    refreshed = compose_task_notes(notes, changed, previous_details="Pages 10-12")
    assert refreshed == "Complete only the odd-numbered problems."


def test_legacy_block_is_replaced_in_place_and_user_text_kept():
    draft = _draft(assignment_url="https://canvas.example/courses/7/assignments/10")
    draft.due_uncertain = True
    legacy = merge_notes("Keep exactly.", build_managed_block(draft, "logical-id"))

    notes = compose_task_notes(legacy, draft)

    assert notes == "Keep exactly.\n\nPages 10-12\n\nDue date uncertain"
    assert compose_task_notes(notes, draft) == notes
    assert compose_task_notes(notes, draft, previous_details="Pages 10-12") == notes


def test_user_text_around_our_details_is_kept_and_only_our_part_replaced():
    changed = _draft().model_copy(update={"details": "Pages 10-14"})
    existing = "Ask about question 4.\n\nPages 10-12\n\nBring a calculator."

    notes = compose_task_notes(existing, changed, previous_details="Pages 10-12")

    assert notes == "Ask about question 4.\n\nPages 10-14\n\nBring a calculator."
    # Unchanged details leave such notes exactly as they are, so no update is planned.
    assert compose_task_notes(existing, _draft(), previous_details="Pages 10-12") == existing


def test_notes_the_user_rewrote_are_left_untouched():
    changed = _draft().model_copy(update={"details": "Pages 10-14"})
    rewritten = "My own plan: do half tonight, half tomorrow."

    assert compose_task_notes(rewritten, changed, previous_details="Pages 10-12") == rewritten
    assert compose_task_notes(rewritten, changed) == rewritten
    # Only the reserved uncertainty line, which is ours, still follows the due date.
    uncertain = changed.model_copy(update={"due_uncertain": True})
    marked = compose_task_notes(rewritten, uncertain, previous_details="Pages 10-12")
    assert marked == f"{rewritten}\n\nDue date uncertain"
    assert compose_task_notes(marked, changed, previous_details="Pages 10-12") == rewritten


def test_notes_equal_to_what_we_last_wrote_are_rewritten():
    changed = _draft().model_copy(update={"details": "Pages 10-14", "due_uncertain": True})

    notes = compose_task_notes("Pages 10-12", changed, previous_details="Pages 10-12")

    assert notes == "Pages 10-14\n\nDue date uncertain"
    assert compose_task_notes("", changed, previous_details="Pages 10-12") == notes


def test_removed_details_drop_only_our_part():
    emptied = _draft().model_copy(update={"details": ""})
    existing = "Ask about question 4.\n\nPages 10-12"

    assert compose_task_notes(existing, emptied, previous_details="Pages 10-12") == (
        "Ask about question 4."
    )


def test_existing_generated_wrapper_is_replaced_by_plain_description():
    wrapped = "\n".join(
        [
            GENERATED_DESCRIPTION_START,
            "Old description",
            GENERATED_DESCRIPTION_END,
        ]
    )

    assert compose_task_notes(wrapped, _draft()) == "Pages 10-12"
