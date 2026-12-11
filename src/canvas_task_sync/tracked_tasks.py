from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from canvas_task_sync.configuration import ProjectSettings
from canvas_task_sync.google_tasks import GoogleTasksError
from canvas_task_sync.models import RemoteTask, StateRecord, TaskType
from canvas_task_sync.state import StateStore
from canvas_task_sync.web_models import (
    TrackedTaskCanvasIdentity,
    TrackedTaskCourse,
    TrackedTaskGoogleIdentity,
    TrackedTaskSource,
    TrackedTaskView,
)

CANVAS_ASSIGNMENT_PATH = re.compile(r"/courses/(?P<course_id>\d+)/assignments/(?P<id>\d+)")

# How long one full read of Google Tasks answers later requests. The dashboard asks again
# on every tab focus, and a full read is ~11 paged requests per thousand tasks; a burst of
# requests should share one. Writes this process makes invalidate it immediately.
REMOTE_SNAPSHOT_SECONDS = 10.0

RemoteKey = tuple[str, str]


@dataclass(frozen=True)
class _RemoteSnapshot:
    taken_at: float
    tasklist_ids: frozenset[str]
    # The mapped tasks it was read for. A record mapped since (a sync just created it)
    # is not in it, so a request that needs one reads again instead of calling it missing.
    record_keys: frozenset[RemoteKey]
    remote_by_key: dict[RemoteKey, RemoteTask]

    def covers(self, tasklist_ids: set[str], record_keys: set[RemoteKey], now: float) -> bool:
        return (
            now - self.taken_at < REMOTE_SNAPSHOT_SECONDS
            and tasklist_ids <= self.tasklist_ids
            and record_keys <= self.record_keys
        )


class TrackedTaskReader:
    """Read canonical Task Sync mappings and merge their live Google Task status."""

    def __init__(
        self,
        settings: ProjectSettings,
        *,
        credentials_loader: Callable[..., Any] | None = None,
        tasks_client_factory: Callable[[Any], Any] | None = None,
    ) -> None:
        self.settings = settings
        # Resolved on first use: importing the Google client at module scope would
        # put ~14 MB back into a web process that may never touch Google Tasks.
        self._credentials_loader = credentials_loader
        self._tasks_client_factory = tasks_client_factory
        self._state_lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self._generation = 0
        self._snapshot: _RemoteSnapshot | None = None

    @property
    def credentials_loader(self) -> Callable[..., Any]:
        if self._credentials_loader is None:
            from canvas_task_sync.auth import load_google_credentials

            self._credentials_loader = load_google_credentials
        return self._credentials_loader

    @credentials_loader.setter
    def credentials_loader(self, loader: Callable[..., Any]) -> None:
        self._credentials_loader = loader
        self.invalidate()

    @property
    def tasks_client_factory(self) -> Callable[[Any], Any]:
        if self._tasks_client_factory is None:
            from canvas_task_sync.google_tasks import GoogleTasksClient

            self._tasks_client_factory = GoogleTasksClient
        return self._tasks_client_factory

    @tasks_client_factory.setter
    def tasks_client_factory(self, factory: Callable[[Any], Any]) -> None:
        self._tasks_client_factory = factory
        self.invalidate()

    def list(
        self,
        *,
        completed: bool | None = None,
        course_id: str | None = None,
    ) -> list[TrackedTaskView]:
        with StateStore(self.settings.resolved_state_path, writable=False) as state:
            records = state.all_records()
        if course_id is not None:
            records = [record for record in records if record.course_id == course_id]
        views = self._views(records)
        if completed is not None:
            if completed:
                views = [view for view in views if view.completed is True]
            else:
                # The unfinished-work feed is intentionally strict: only a live Google Task
                # status of needsAction is proof that an item is still unfinished. Unknown,
                # missing, or unavailable statuses must never resurrect a checked-off task.
                views = [view for view in views if view.completed is False]
        return sorted(
            views,
            key=lambda view: (
                view.due_date is None,
                view.due_date.isoformat() if view.due_date else "",
                view.course.name.casefold(),
                view.display_title.casefold(),
                view.logical_id,
            ),
        )

    def invalidate(self) -> None:
        """Forget the shared Google Tasks read. Call after any write to Google Tasks."""
        with self._state_lock:
            self._generation += 1
            self._snapshot = None

    def get(self, logical_id: str) -> TrackedTaskView | None:
        with StateStore(self.settings.resolved_state_path, writable=False) as state:
            record = state.get_record(logical_id)
        if record is None:
            return None
        if not record.tasklist_id or not record.google_task_id:
            return self._views([record])[0]
        key = (record.tasklist_id, record.google_task_id)
        snapshot = self._fresh_snapshot({key[0]}, {key})
        if snapshot is not None:
            return self._view(record, snapshot.remote_by_key.get(key), remote_status_available=True)
        # One task needs one request, not a read of every task in its list.
        remote: RemoteTask | None = None
        remote_status_available = True
        try:
            credentials = self.credentials_loader(self.settings.root_dir, interactive=False)
            client = self.tasks_client_factory(credentials)
            remote = client.get_task(*key)
        except (GoogleTasksError, RuntimeError) as error:
            if not _is_not_found(error):
                remote_status_available = False
        return self._view(record, remote, remote_status_available=remote_status_available)

    def _fresh_snapshot(
        self, tasklist_ids: set[str], record_keys: set[RemoteKey]
    ) -> _RemoteSnapshot | None:
        now = time.monotonic()
        with self._state_lock:
            snapshot = self._snapshot
            if snapshot is None:
                return None
            if now - snapshot.taken_at >= REMOTE_SNAPSHOT_SECONDS:
                self._snapshot = None
                return None
            return snapshot if snapshot.covers(tasklist_ids, record_keys, now) else None

    def _remote_tasks(
        self, tasklist_ids: set[str], record_keys: set[RemoteKey]
    ) -> dict[RemoteKey, RemoteTask]:
        snapshot = self._fresh_snapshot(tasklist_ids, record_keys)
        if snapshot is not None:
            return snapshot.remote_by_key
        # Serialized so concurrent requests wait for one read instead of each starting one.
        with self._fetch_lock:
            snapshot = self._fresh_snapshot(tasklist_ids, record_keys)
            if snapshot is not None:
                return snapshot.remote_by_key
            with self._state_lock:
                generation = self._generation
            started = time.monotonic()
            credentials = self.credentials_loader(self.settings.root_dir, interactive=False)
            client = self.tasks_client_factory(credentials)
            remote_by_key: dict[RemoteKey, RemoteTask] = {}
            for tasklist_id in sorted(tasklist_ids):
                for remote in client.list_tasks(tasklist_id):
                    # Notes are never shown from here; do not hold them in the snapshot.
                    remote_by_key[(tasklist_id, remote.id)] = (
                        remote.model_copy(update={"notes": ""}) if remote.notes else remote
                    )
            with self._state_lock:
                # A write that landed while this read was in flight may be missing from it:
                # answer this request with it, but do not let later requests reuse it.
                if generation == self._generation:
                    self._snapshot = _RemoteSnapshot(
                        taken_at=started,
                        tasklist_ids=frozenset(tasklist_ids),
                        record_keys=frozenset(record_keys),
                        remote_by_key=remote_by_key,
                    )
            return remote_by_key

    def _views(self, records: list[StateRecord]) -> list[TrackedTaskView]:
        if not records:
            return []
        tasklist_ids = {record.tasklist_id for record in records if record.tasklist_id}
        remote_by_key: dict[RemoteKey, RemoteTask] = {}
        remote_status_available = True
        try:
            if tasklist_ids:
                remote_by_key = self._remote_tasks(tasklist_ids, _record_keys(records))
            else:
                # Nothing to read, but an unusable Google authorization still reports as such.
                self.credentials_loader(self.settings.root_dir, interactive=False)
        except (GoogleTasksError, RuntimeError):
            remote_status_available = False
        return [
            self._view(
                record,
                remote_by_key.get((record.tasklist_id or "", record.google_task_id or "")),
                remote_status_available=remote_status_available,
            )
            for record in records
        ]

    def _view(
        self,
        record: StateRecord,
        remote: RemoteTask | None,
        *,
        remote_status_available: bool,
    ) -> TrackedTaskView:
        course = self.settings.courses.get(record.course_id)
        course_name = course.name if course else record.course_id
        prefix = course.prefix if course else record.course_id
        canvas = _canvas_identity(record, course)
        tasklist_title = record.tasklist_title or _tasklist_title(record, course)
        completed = None
        completion_status = "unknown"
        if remote is not None and not remote.deleted:
            completed = remote.status == "completed"
            completion_status = "completed" if completed else "incomplete"
        elif not remote_status_available:
            completion_status = "unavailable"
        elif record.google_task_id:
            completion_status = "missing"

        source_url = record.source_url or record.assignment_url
        return TrackedTaskView(
            logical_id=record.logical_id,
            course=TrackedTaskCourse(
                id=record.course_id,
                name=course_name,
                prefix=prefix,
                canvas_course_id=canvas.course_id,
                canvas_base_url=course.canvas_base_url if course else None,
                canvas_url=canvas.course_url,
            ),
            title=record.title,
            display_title=_display_title(record.title, prefix),
            details=record.details,
            due_date=record.due_date,
            completed=completed,
            completion_status=completion_status,
            classification=record.classification,
            task_type=record.task_type,
            action_kind=record.action_kind,
            due_basis=record.due_basis,
            due_uncertain=record.due_uncertain,
            due_uncertain_reason=record.due_uncertain_reason,
            source_date=record.source_date,
            historical=record.historical,
            manually_managed=record.manually_managed,
            google_task=TrackedTaskGoogleIdentity(
                task_id=record.google_task_id,
                tasklist_id=record.tasklist_id,
                tasklist_title=tasklist_title,
                status=remote.status if remote else completion_status,
                completed_at=remote.completed if remote else None,
                deleted=remote.deleted if remote else False,
                hidden=remote.hidden if remote else False,
            ),
            source=TrackedTaskSource(
                key=record.source_key,
                type=_source_type(record.source_key, source_url),
                url=source_url,
                anchor=record.anchor,
                text=record.source_text,
                assignment_url=record.assignment_url,
            ),
            canvas=canvas,
        )


def _record_keys(records: Iterable[StateRecord]) -> set[RemoteKey]:
    return {
        (record.tasklist_id, record.google_task_id)
        for record in records
        if record.tasklist_id and record.google_task_id
    }


def _is_not_found(error: BaseException) -> bool:
    """Whether Google answered 404 for the task, as opposed to not answering at all."""
    cause = error.__cause__
    response = getattr(cause, "resp", None)
    status = getattr(response, "status", None) or getattr(cause, "status_code", None)
    return str(status) == "404"


def _display_title(title: str, prefix: str) -> str:
    return re.sub(rf"^\[{re.escape(prefix)}\]\s*", "", title, flags=re.IGNORECASE).strip()


def _tasklist_title(record: StateRecord, course: Any | None) -> str | None:
    if course is None:
        return None
    if record.task_type in {TaskType.QUIZ, TaskType.TEST}:
        return course.assessment_task_list
    return course.task_list


def _source_type(source_key: str, source_url: str | None) -> str:
    lowered = source_key.casefold()
    if lowered.startswith("manual:"):
        return "manual"
    for candidate in ("canvas", "google_slides", "google_docs", "google_sheets", "browser"):
        if candidate in lowered:
            return candidate
    if source_url and "instructure.com" in urlparse(source_url).netloc.casefold():
        return "canvas"
    return "unknown"


def _canvas_identity(record: StateRecord, course: Any | None) -> TrackedTaskCanvasIdentity:
    assignment_url = record.assignment_url
    if (
        assignment_url is None
        and record.source_url
        and CANVAS_ASSIGNMENT_PATH.search(urlparse(record.source_url).path)
    ):
        assignment_url = record.source_url
    match = CANVAS_ASSIGNMENT_PATH.search(urlparse(assignment_url).path) if assignment_url else None
    canvas_course_id = (
        match.group("course_id")
        if match
        else (course.canvas_course_id if course is not None else None)
    )
    assignment_id = match.group("id") if match else None
    base_url = course.canvas_base_url if course is not None else None
    if base_url is None and assignment_url:
        parsed = urlparse(assignment_url)
        if parsed.scheme and parsed.netloc:
            base_url = f"{parsed.scheme}://{parsed.netloc}"
    course_url = (
        f"{base_url.rstrip('/')}/courses/{canvas_course_id}"
        if base_url and canvas_course_id
        else None
    )
    return TrackedTaskCanvasIdentity(
        course_id=canvas_course_id,
        assignment_id=assignment_id,
        course_url=course_url,
        assignment_url=assignment_url,
    )
