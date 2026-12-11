from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from canvas_task_sync.control_store import ControlStore
from canvas_task_sync.models import ExtractionMode, SyncPlan
from canvas_task_sync.web_models import RunMode, RunStage, RunStatus, RunTrigger


def _create_run(store: ControlStore) -> int:
    return store.create_run(
        course_id="spanish",
        operation_id="fixture-operation",
        trigger=RunTrigger.MANUAL,
        requested_mode=RunMode.PREVIEW,
    )


def test_run_summaries_and_run_state_skip_plan_columns(tmp_path):
    path = tmp_path / "control.sqlite3"
    with closing(ControlStore(path)) as store:
        run_id = _create_run(store)
        plan = SyncPlan(
            course_id="spanish",
            task_list="School",
            dry_run=True,
            extraction_mode=ExtractionMode.TEXT,
        )
        store.update_run(
            run_id,
            status=RunStatus.AWAITING_APPROVAL,
            plan_json=plan.model_dump_json(),
            prepared_json="{}",
        )

        def deny_plan_reads(action, table, column, *_args):
            if (
                action == sqlite3.SQLITE_READ
                and table == "runs"
                and column in {"plan_json", "prepared_json"}
            ):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        store.connection.set_authorizer(deny_plan_reads)
        assert [run.id for run in store.list_runs(course_id="spanish")] == [run_id]
        assert [run.id for run in store.runs_for_operation("fixture-operation")] == [run_id]
        assert store.get_run_state(run_id).status == RunStatus.AWAITING_APPROVAL

        store.connection.set_authorizer(None)
        assert store.get_run(run_id, include_events=False).plan == plan


def test_concurrent_startup_migrates_legacy_runs(tmp_path):
    path = tmp_path / "control.sqlite3"
    with closing(ControlStore(path)) as store:
        run_ids = {status: _create_run(store) for status in RunStatus}

    with closing(sqlite3.connect(path)) as legacy, legacy:
        legacy.execute("PRAGMA journal_mode = DELETE")
        legacy.execute("UPDATE schema_meta SET value = '2' WHERE key = 'version'")
        legacy.execute("DROP INDEX runs_operation")
        legacy.execute("ALTER TABLE runs DROP COLUMN operation_id")
        legacy.executemany(
            "UPDATE runs SET status = ?, prepared_json = '{}', plan_json = '{}' WHERE id = ?",
            [(status, run_id) for status, run_id in run_ids.items()],
        )

    start = Barrier(2, timeout=10)

    def open_store() -> None:
        start.wait()
        with closing(ControlStore(path)) as store:
            assert store.connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            for status, run_id in run_ids.items():
                status_retains_snapshot = status in {
                    RunStatus.AWAITING_APPROVAL,
                    RunStatus.QUEUED,
                    RunStatus.APPLYING,
                }
                assert store.prepared_json(run_id) == ("{}" if status_retains_snapshot else None)
                assert store.get_run_state(run_id).operation_id == f"legacy-run-{run_id}"
            assert store.connection.execute(
                "SELECT COUNT(*) FROM runs WHERE plan_json = '{}'"
            ).fetchone()[0] == len(run_ids)

    with ThreadPoolExecutor(max_workers=2) as threads:
        futures = [threads.submit(open_store) for _ in range(2)]
        for future in futures:
            future.result()


def test_progress_increments_and_sequences_are_atomic_across_connections(tmp_path):
    path = tmp_path / "control.sqlite3"
    with closing(ControlStore(path)) as web, closing(ControlStore(path)) as worker:
        run_id = _create_run(web)
        web.update_run(run_id, applied_counts_json={"update": 2})
        start = Barrier(2, timeout=10)

        def emit_actions(store: ControlStore) -> None:
            start.wait()
            for _ in range(10):
                store.add_event(
                    run_id,
                    stage=RunStage.APPLY_CHANGES,
                    event_type="action_applied",
                    message="Applied task.",
                    metadata={"action": "create"},
                )

        with ThreadPoolExecutor(max_workers=2) as threads:
            futures = [threads.submit(emit_actions, store) for store in (web, worker)]
            for future in futures:
                future.result()

        run = web.get_run(run_id)
        assert [event.sequence for event in run.events] == list(range(1, 21))
        assert run.applied_counts == {"create": 20, "update": 2}
        assert run.stage == RunStage.APPLY_CHANGES

        web.connection.execute("""
            CREATE TRIGGER reject_counts BEFORE UPDATE OF applied_counts_json ON runs
            BEGIN SELECT RAISE(ABORT, 'counts rejected'); END
        """)
        with pytest.raises(sqlite3.IntegrityError, match="counts rejected"):
            worker.add_event(
                run_id,
                stage=RunStage.COMPLETE,
                event_type="action_applied",
                message="Applied task.",
                metadata={"action": "create"},
            )
        assert web.get_run(run_id) == run
