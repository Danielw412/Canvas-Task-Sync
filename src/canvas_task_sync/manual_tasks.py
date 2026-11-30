from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable
from typing import Any

from canvas_task_sync.configuration import ProjectSettings
from canvas_task_sync.google_tasks import GoogleDueDateRejected, GoogleTasksError
from canvas_task_sync.models import StateRecord, TaskType
from canvas_task_sync.state import StateStore
from canvas_task_sync.web_models import ManualTaskSave


class ManualTaskError(ValueError):
    pass


class ManualTaskIncompleteError(GoogleTasksError):
    """The Google Task exists and is tracked, but a later Google step failed.

    ``logical_id`` lets a client edit the task it already has instead of creating it
    again, which would leave a duplicate in Google Tasks.
    """

    def __init__(self, message: str, *, logical_id: str) -> None:
        super().__init__(message)
        self.logical_id = logical_id


class ManualTaskService:
    """Apply explicit user task edits to Google Tasks and the canonical local mapping."""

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

    @property
    def credentials_loader(self) -> Callable[..., Any]:
        if self._credentials_loader is None:
            from canvas_task_sync.auth import load_google_credentials

            self._credentials_loader = load_google_credentials
        return self._credentials_loader

    @credentials_loader.setter
    def credentials_loader(self, loader: Callable[..., Any]) -> None:
        self._credentials_loader = loader

    @property
    def tasks_client_factory(self) -> Callable[[Any], Any]:
        if self._tasks_client_factory is None:
            from canvas_task_sync.google_tasks import GoogleTasksClient

            self._tasks_client_factory = GoogleTasksClient
        return self._tasks_client_factory

    @tasks_client_factory.setter
    def tasks_client_factory(self, factory: Callable[[Any], Any]) -> None:
        self._tasks_client_factory = factory

    def create(self, payload: ManualTaskSave) -> str:
        course = self._course(payload.course_id)
        client = self._client()
        tasklist_title = self._destination(course, payload.task_type)
        tasklist_id, resolved_title = client.resolve_task_list(tasklist_title)
        title = _prefixed_title(payload.title, course.prefix)
        remote = client.create_task(
            tasklist_id,
            title=title,
            notes=payload.details,
            due_date=payload.due_date,
        )
        logical_id = str(uuid.uuid4())
        source_key = f"manual:{logical_id}"
        record = StateRecord(
            logical_id=logical_id,
            course_id=payload.course_id,
            source_key=source_key,
            source_url=payload.source_url,
            assignment_url=payload.assignment_url,
            anchor=source_key,
            ordinal=0,
            fingerprint=_fingerprint(payload),
            source_text=payload.details,
            title=title,
            details=payload.details,
            classification=payload.classification,
            task_type=payload.task_type,
            action_kind=payload.action_kind,
            due_date=payload.due_date.isoformat() if payload.due_date else None,
            due_basis="manual",
            google_task_id=remote.id,
            tasklist_id=tasklist_id,
            tasklist_title=resolved_title,
            manually_managed=True,
        )
        # Saved before the checks below, so a failure once the task exists cannot orphan it.
        with StateStore(self.settings.resolved_state_path, writable=True) as state:
            state.upsert_record(record)
            state.try_backup()
        try:
            self._verify_due(client, record, payload)
            if payload.completed:
                client.set_task_completed(tasklist_id, remote.id, completed=True)
        except GoogleTasksError as error:
            raise ManualTaskIncompleteError(str(error), logical_id=logical_id) from error
        return logical_id

    def update(self, logical_id: str, payload: ManualTaskSave) -> None:
        with StateStore(self.settings.resolved_state_path, writable=False) as state:
            record = state.get_record(logical_id)
        if record is None:
            raise ManualTaskError("Tracked task was not found.")
        if payload.course_id != record.course_id:
            raise ManualTaskError("A task's course cannot be changed after creation.")
        if not record.tasklist_id or not record.google_task_id:
            raise ManualTaskError("This task is not linked to a writable Google Task.")
        course = self._course(record.course_id)
        client = self._client()
        existing = client.get_task(record.tasklist_id, record.google_task_id)
        if existing.deleted:
            raise ManualTaskError("The linked Google Task was deleted and cannot be edited.")
        title = _prefixed_title(payload.title, course.prefix)
        client.update_task(
            record.tasklist_id,
            record.google_task_id,
            title=title,
            notes=payload.details,
            due_date=payload.due_date,
        )
        updated = record.model_copy(
            update={
                "source_url": payload.source_url,
                "assignment_url": payload.assignment_url,
                "source_text": payload.details,
                "title": title,
                "details": payload.details,
                "classification": payload.classification,
                "task_type": payload.task_type,
                "action_kind": payload.action_kind,
                "due_date": payload.due_date.isoformat() if payload.due_date else None,
                "due_basis": "manual",
                "due_uncertain": False,
                "due_uncertain_reason": None,
                "fingerprint": _fingerprint(payload),
                "manually_managed": True,
            }
        )
        # Saved before the checks below, so the dashboard matches what Google already holds.
        with StateStore(self.settings.resolved_state_path, writable=True) as state:
            state.upsert_record(updated)
            state.try_backup()
        self._verify_due(client, updated, payload)
        if (existing.status == "completed") != payload.completed:
            client.set_task_completed(
                record.tasklist_id,
                record.google_task_id,
                completed=payload.completed,
            )

    def _verify_due(self, client: Any, record: StateRecord, payload: ManualTaskSave) -> None:
        """Check Google kept the due date; if it kept another, track the one it kept."""
        if not record.tasklist_id or not record.google_task_id:
            raise ManualTaskError("This task is not linked to a writable Google Task.")
        try:
            client.verify_due(record.tasklist_id, record.google_task_id, payload.due_date)
        except GoogleDueDateRejected as error:
            requested = payload.due_date.isoformat() if payload.due_date else "no due date"
            kept = error.actual.isoformat() if error.actual else "no due date"
            corrected = record.model_copy(
                update={
                    "due_date": error.actual.isoformat() if error.actual else None,
                    "due_uncertain": True,
                    "due_uncertain_reason": (
                        f"Google Tasks kept {kept} instead of the requested {requested}."
                    ),
                }
            )
            with StateStore(self.settings.resolved_state_path, writable=True) as state:
                state.upsert_record(corrected)
                state.try_backup()
            raise

    def _client(self) -> Any:
        try:
            credentials = self.credentials_loader(self.settings.root_dir, interactive=False)
            return self.tasks_client_factory(credentials)
        except (GoogleTasksError, RuntimeError) as error:
            raise ManualTaskError(str(error)) from error

    def _course(self, course_id: str) -> Any:
        course = self.settings.courses.get(course_id)
        if course is None:
            raise ManualTaskError("Choose a configured course.")
        return course

    @staticmethod
    def _destination(course: Any, task_type: TaskType) -> str:
        if task_type in {TaskType.QUIZ, TaskType.TEST}:
            return course.assessment_task_list
        return course.task_list


def _prefixed_title(title: str, prefix: str) -> str:
    cleaned = title.strip()
    marker = f"[{prefix}]"
    if cleaned.casefold() == marker.casefold() or cleaned.casefold().startswith(
        f"{marker} ".casefold()
    ):
        return cleaned
    return f"{marker} {cleaned}"


def _fingerprint(payload: ManualTaskSave) -> str:
    value = "|".join(
        [
            payload.course_id,
            payload.title.strip(),
            payload.details.strip(),
            payload.due_date.isoformat() if payload.due_date else "",
            payload.task_type.value,
        ]
    )
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
