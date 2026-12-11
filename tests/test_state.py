from __future__ import annotations

from canvas_task_sync.models import ExtractionMode, ExtractionOutcome, StateRecord
from canvas_task_sync.state import StateStore


def test_state_and_extraction_cache_round_trip(tmp_path):
    path = tmp_path / "state.sqlite3"
    record = StateRecord(
        logical_id="logical",
        course_id="spanish",
        source_key="source",
        anchor="anchor",
        ordinal=0,
        fingerprint="fingerprint",
        source_text="evidence",
        title="[SPANISH] Task",
        google_task_id="remote",
    )
    outcome = ExtractionOutcome(used_mode=ExtractionMode.HYBRID)
    with StateStore(path, writable=True) as state:
        state.upsert_record(record)
        state.cache_extraction(
            course_id="spanish",
            source_key="source",
            page_hash="hash",
            extractor_version="v1",
            model_name="model",
            configured_mode=ExtractionMode.HYBRID,
            outcome=outcome,
        )

    with StateStore(path, writable=False) as state:
        assert state.records("spanish", "source") == [record]
        cached = state.cached_extraction(
            course_id="spanish",
            source_key="source",
            page_hash="hash",
            extractor_version="v1",
            model_name="model",
            configured_mode=ExtractionMode.HYBRID,
        )
        assert cached == outcome


def test_week_agenda_is_remembered_per_course_and_week(tmp_path):
    path = tmp_path / "state.sqlite3"
    with StateStore(path, writable=False) as state:
        assert state.week_agenda("psych", "canvas:1:week:2026-11-30") is None
    with StateStore(path, writable=True) as state:
        state.remember_week_agenda("psych", "canvas:1:week:2026-11-30", "published_slides")
        state.remember_week_agenda("psych", "canvas:1:week:2026-12-07", "00-agenda-week-17")
        # A later apply that week replaces the entry; an empty page id is ignored.
        state.remember_week_agenda("psych", "canvas:1:week:2026-12-07", "published_slides")
        state.remember_week_agenda("psych", "canvas:1:week:2026-12-07", "")
    with StateStore(path, writable=False) as state:
        assert state.week_agenda("psych", "canvas:1:week:2026-11-30") == "published_slides"
        assert state.week_agenda("psych", "canvas:1:week:2026-12-07") == "published_slides"
        assert state.week_agenda("chem", "canvas:1:week:2026-12-07") is None
        # A read-only connection never writes.
        state.remember_week_agenda("chem", "canvas:1:week:2026-12-07", "page")
        assert state.week_agenda("chem", "canvas:1:week:2026-12-07") is None


def test_latest_agenda_verification_is_the_most_recently_stored(tmp_path):
    path = tmp_path / "state.sqlite3"
    key = {
        "course_id": "psych",
        "source_key": "canvas:1:week:2026-12-07",
        "verifier_version": "v1",
        "agent_key": "claude:model|effort:medium",
    }
    with StateStore(path, writable=True) as state:
        assert state.latest_agenda_verification(**key) is None
        state.cache_agenda_verification(**key, fingerprint="candidate:a", verification_json="A")
        state.cache_agenda_verification(**key, fingerprint="candidate:b", verification_json="B")
        assert state.latest_agenda_verification(**key) == "B"
        assert state.latest_agenda_verification(**{**key, "agent_key": "codex"}) is None
        assert (
            state.cached_agenda_verification(**key, fingerprint="candidate:a") == "A"
        )

