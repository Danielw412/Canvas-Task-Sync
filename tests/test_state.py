from __future__ import annotations

import sqlite3

import pytest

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


def test_a_state_file_without_tables_reads_as_empty(tmp_path):
    path = tmp_path / "state.sqlite3"
    path.touch()  # an empty file is a valid, table-less SQLite database
    with StateStore(path, writable=False) as state:
        assert state.all_records() == []


def test_a_locked_state_database_is_an_error_not_an_empty_list(tmp_path):
    import sqlite3

    import pytest

    class Locked:
        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("database is locked")

        def close(self):
            pass

    with StateStore(tmp_path / "missing.sqlite3", writable=False) as state:
        state.connection = Locked()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            state.all_records()


def test_backup_keeps_a_readable_copy_and_replaces_it_on_the_next_one(tmp_path):
    def record(logical_id: str) -> StateRecord:
        return StateRecord(
            logical_id=logical_id,
            course_id="spanish",
            source_key="source",
            anchor="anchor",
            ordinal=0,
            fingerprint="fingerprint",
            source_text="evidence",
            title="[SPANISH] Task",
            google_task_id="remote",
        )

    path = tmp_path / "state.sqlite3"
    copy_path = tmp_path / "state.sqlite3.bak"
    with StateStore(path, writable=True) as state:
        state.upsert_record(record("first"))
        state.backup()
        state.upsert_record(record("second"))
    with StateStore(copy_path, writable=False) as copy:
        assert [item.logical_id for item in copy.all_records()] == ["first"]

    with StateStore(path, writable=True) as state:
        state.backup()
    with StateStore(copy_path, writable=False) as copy:
        assert {item.logical_id for item in copy.all_records()} == {"first", "second"}
    assert not (tmp_path / "state.sqlite3.bak.tmp").exists()



def _identity(logical_id: str) -> StateRecord:
    return StateRecord(
        logical_id=logical_id,
        course_id="spanish",
        source_key="source",
        anchor="anchor",
        ordinal=0,
        fingerprint="fingerprint",
        source_text="evidence",
        title="[SPANISH] Task",
        google_task_id="remote",
    )


def test_backup_does_not_collide_on_a_shared_temporary_name(tmp_path):
    # Another process sharing this database used to own the one fixed temporary path.
    path = tmp_path / "state.sqlite3"
    (tmp_path / "state.sqlite3.bak.tmp").mkdir()
    with StateStore(path, writable=True) as first, StateStore(path, writable=True) as second:
        first.upsert_record(_identity("first"))
        first.backup()
        second.backup()
    with StateStore(tmp_path / "state.sqlite3.bak", writable=False) as copy:
        assert [item.logical_id for item in copy.all_records()] == ["first"]
    leftovers = [item.name for item in tmp_path.iterdir() if item.name.endswith(".tmp")]
    assert leftovers == ["state.sqlite3.bak.tmp"]


def test_failed_backup_removes_its_temporary_file_and_keeps_the_previous_copy(tmp_path):
    path = tmp_path / "state.sqlite3"
    with StateStore(path, writable=True) as state:
        state.upsert_record(_identity("first"))
        state.backup()
        state.upsert_record(_identity("second"))

        class FailingConnection:
            def __init__(self, real):
                self.real = real

            def backup(self, _target):
                raise sqlite3.OperationalError("disk I/O error")

            def __getattr__(self, name):
                return getattr(self.real, name)

        real = state.connection
        state.connection = FailingConnection(real)
        try:
            with pytest.raises(sqlite3.OperationalError):
                state.backup()
            assert state.try_backup() == "OperationalError: disk I/O error"
        finally:
            state.connection = real
    assert not [item for item in tmp_path.iterdir() if item.name.endswith(".tmp")]
    with StateStore(tmp_path / "state.sqlite3.bak", writable=False) as copy:
        assert [item.logical_id for item in copy.all_records()] == ["first"]
