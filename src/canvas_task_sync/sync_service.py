from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic, perf_counter, sleep
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from canvas_task_sync.agenda_verification import (
    VERIFIER_VERSION,
    VERIFYING_PROVIDERS,
    AgendaStatus,
    AgendaVerification,
    AgendaVerificationError,
    AgendaVerifier,
)
from canvas_task_sync.auth import load_google_credentials
from canvas_task_sync.configuration import (
    CourseSettings,
    ProjectSettings,
    ResolvedExtractionAgent,
)
from canvas_task_sync.gemini import EXTRACTOR_VERSION, GeminiExtractor, GoogleGenAIBackend
from canvas_task_sync.google_tasks import GoogleTasksClient
from canvas_task_sync.managed_notes import parse_notes
from canvas_task_sync.models import (
    AcquisitionStrategy,
    ExtractionMode,
    ExtractionOutcome,
    RemoteTask,
    SyncActionKind,
    SyncPlan,
)
from canvas_task_sync.planner import SyncPlanner, apply_sync_plan
from canvas_task_sync.redaction import sanitize
from canvas_task_sync.scheduling import build_draft_tasks
from canvas_task_sync.sources import create_course_source_adapter
from canvas_task_sync.state import StateStore
from canvas_task_sync.web_models import EventLevel, RunStage

# How long a source capture stays "the source as reviewed" within the process that took it.
# An auto-apply run revalidates moments after capturing, and crawling Canvas a second time
# only repeats the read it just made. A preview approved later, or restored from the
# control database, is always re-captured.
SOURCE_FRESH_SECONDS = 180.0

# The actions that write to Google Tasks. Anything else only records local state.
_REMOTE_WRITE_KINDS = frozenset(
    {SyncActionKind.CREATE, SyncActionKind.UPDATE, SyncActionKind.NOTES_CLEANUP}
)
_APPLIED_KINDS = _REMOTE_WRITE_KINDS | {SyncActionKind.UNCHANGED}


class SyncCancelled(RuntimeError):
    pass


def _create_agent_backend(agent: ResolvedExtractionAgent) -> Any:
    # Imported on first use: a Gemini-only run never loads either agent SDK wrapper.
    from canvas_task_sync.agent_backends import create_agent_backend

    return create_agent_backend(agent)


def _today(timezone_name: str) -> date:
    return datetime.now(ZoneInfo(timezone_name)).date()


class ProgressSink(Protocol):
    def emit(
        self,
        stage: RunStage,
        event_type: str,
        message: str,
        *,
        level: EventLevel = EventLevel.INFO,
        metadata: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None: ...


@dataclass
class CancellationToken:
    checker: Callable[[], bool]

    def raise_if_cancelled(self) -> None:
        if self.checker():
            raise SyncCancelled("The run was cancelled before the next stage.")


class NullProgressSink:
    def emit(
        self,
        stage: RunStage,
        event_type: str,
        message: str,
        *,
        level: EventLevel = EventLevel.INFO,
        metadata: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> None:
        del stage, event_type, message, level, metadata, duration_ms


class TaskListSnapshot(BaseModel):
    id: str
    title: str
    remote_hash: str
    task_count: int


class PreparedPlan(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    version: int = 3
    course_id: str
    course: CourseSettings
    source_key: str
    tasklist_id: str = ""
    tasklist_title: str = ""
    tasklists: dict[str, TaskListSnapshot] = Field(default_factory=dict)
    configured_mode: ExtractionMode
    target_week_start: date
    acquisition_strategy: AcquisitionStrategy = AcquisitionStrategy.AUTO
    extraction_cache_key: str = ""
    config_hash: str
    page_hash: str
    remote_hash: str
    relevant_remote_task_ids: dict[str, list[str]] = Field(default_factory=dict)
    plan_hash: str
    extraction_was_cached: bool
    extraction_outcome: ExtractionOutcome
    plan: SyncPlan
    # The agent's checked verdict on the Canvas agenda. Revalidation replays it without an
    # agent, and apply caches it so the unchanged agenda is not verified again.
    agenda_verification: AgendaVerification | None = None
    # The Canvas agenda this capture came from, and the one discovery was asked to stay on
    # (what this week's earlier syncs used). Revalidation repeats the same preference, and
    # apply records the agenda so the week does not flip between a page and a deck.
    source_page_id: str | None = None
    preferred_page_id: str | None = None
    # When this process captured the source (monotonic). Never serialized: a preview read
    # back from the control database has no fresh capture and is fully revalidated.
    _captured_at: float | None = PrivateAttr(default=None)

    def source_is_fresh(self) -> bool:
        return (
            self._captured_at is not None
            and monotonic() - self._captured_at <= SOURCE_FRESH_SECONDS
        )


class AppliedPlanResult(BaseModel):
    applied_counts: dict[str, int]
    completed_action_indexes: list[int]


def action_counts(plan: SyncPlan) -> dict[str, int]:
    counts = Counter(action.kind.value for action in plan.actions)
    result = {kind.value: counts.get(kind.value, 0) for kind in SyncActionKind}
    result["due_uncertain"] = sum(action.due_uncertain for action in plan.actions)
    result["conflict"] = sum(action.conflict for action in plan.actions)
    return result


def _stable_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _remote_hash(tasks: list[RemoteTask]) -> str:
    return _stable_hash(
        [
            {
                "id": task.id,
                "title": task.title,
                "notes": task.notes,
                "due": task.due,
                "status": task.status,
                "completed": task.completed,
                "deleted": task.deleted,
                "hidden": task.hidden,
                "tasklist_id": task.tasklist_id,
            }
            for task in sorted(tasks, key=lambda item: (item.tasklist_id or "", item.id))
        ]
    )


def _read_task_lists(
    tasks_client: GoogleTasksClient,
    course: CourseSettings,
) -> tuple[dict[str, TaskListSnapshot], list[RemoteTask]]:
    snapshots: dict[str, TaskListSnapshot] = {}
    remote_tasks: list[RemoteTask] = []
    for configured_title in dict.fromkeys([course.task_list, course.assessment_task_list]):
        tasklist_id, tasklist_title = tasks_client.resolve_task_list(configured_title)
        tasks = [
            task.model_copy(
                update={"tasklist_id": tasklist_id, "tasklist_title": tasklist_title}
            )
            for task in tasks_client.list_tasks(tasklist_id)
        ]
        snapshots[configured_title] = TaskListSnapshot(
            id=tasklist_id,
            title=tasklist_title,
            remote_hash="",
            task_count=len(tasks),
        )
        remote_tasks.extend(tasks)
    return snapshots, remote_tasks


def _relevant_remote_tasks(
    remote_tasks: list[RemoteTask],
    course: CourseSettings,
    *,
    course_id: str,
    known_task_ids: dict[str, list[str]] | None = None,
) -> list[RemoteTask]:
    known_keys = {
        (tasklist_id, task_id)
        for tasklist_id, task_ids in (known_task_ids or {}).items()
        for task_id in task_ids
    }
    selected: list[RemoteTask] = []
    for task in remote_tasks:
        metadata = parse_notes(task.notes).metadata
        managed_for_course = bool(metadata and metadata.get("course_id") == course_id)
        if (
            (task.tasklist_id, task.id) in known_keys
            or _is_course_task(task.title, course.prefix)
            or managed_for_course
        ):
            selected.append(task)
    return selected


def _task_ids_by_list(
    tasks: list[RemoteTask],
    *,
    additional: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    ids_by_list = {
        tasklist_id: set(task_ids)
        for tasklist_id, task_ids in (additional or {}).items()
    }
    for task in tasks:
        if task.tasklist_id:
            ids_by_list.setdefault(task.tasklist_id, set()).add(task.id)
    return {
        tasklist_id: sorted(task_ids)
        for tasklist_id, task_ids in sorted(ids_by_list.items())
    }


def _scope_tasklist_snapshots(
    snapshots: dict[str, TaskListSnapshot],
    relevant_tasks: list[RemoteTask],
) -> dict[str, TaskListSnapshot]:
    return {
        configured_title: snapshot.model_copy(
            update={
                "remote_hash": _remote_hash(
                    [
                        task
                        for task in relevant_tasks
                        if task.tasklist_id == snapshot.id
                    ]
                )
            }
        )
        for configured_title, snapshot in snapshots.items()
    }


def _canvas_week_source_key(course: CourseSettings, week_start: date) -> str | None:
    """The source key a Canvas agenda capture for this week carries."""
    if not course.canvas_course_id:
        return None
    return f"canvas:{course.canvas_course_id}:week:{week_start.isoformat()}"


def _verified_agenda_page_id(payload: str | None) -> str | None:
    """The capture ``page_id`` of the agenda a stored verification confirmed, if it names one.

    Weeks synced before ``week_agendas`` existed have only this record of which agenda they
    used; it keeps such a week on its agenda too.
    """
    if payload is None:
        return None
    try:
        record = AgendaVerification.model_validate_json(payload)
    except ValueError:
        return None
    reference = record.candidate
    if record.status != AgendaStatus.VERIFIED or not record.uses_candidate or reference is None:
        return None
    if reference.kind == "published_slides":
        return f"published_slides:{reference.id}" if reference.id else None
    return reference.id or None


def _is_course_task(title: str, prefix: str) -> bool:
    header = f"[{prefix}]".casefold()
    folded = title.casefold()
    return folded == header or folded.startswith(f"{header} ")


def _recent_course_tasks(
    remote_tasks: list[RemoteTask],
    course: CourseSettings,
    *,
    today: date,
) -> list[RemoteTask]:
    cutoff = (
        datetime.combine(today, time.min, tzinfo=ZoneInfo(course.timezone))
        - timedelta(days=14)
    ).astimezone(UTC)
    selected: list[RemoteTask] = []
    for task in remote_tasks:
        if task.deleted or not _is_course_task(task.title, course.prefix):
            continue
        if task.status == "completed":
            try:
                completed_at = datetime.fromisoformat((task.completed or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            if completed_at.tzinfo is None:
                completed_at = completed_at.replace(tzinfo=UTC)
            if completed_at.astimezone(UTC) < cutoff:
                continue
        selected.append(task)
    return sorted(selected, key=lambda task: (task.title.casefold(), task.id))


def _assignment_context(tasks: list[RemoteTask]) -> list[str]:
    return [
        f"{task.title} | {task.status} | list {task.tasklist_title or 'unknown'} | "
        f"due {task.due[:10] if task.due else 'no due date'}"
        for task in tasks
    ]


class SyncService:
    def __init__(
        self,
        settings: ProjectSettings,
        *,
        credentials_loader: Callable[..., Any] = load_google_credentials,
        source_factory: Callable[..., Any] = create_course_source_adapter,
        tasks_client_factory: Callable[[Any], GoogleTasksClient] = GoogleTasksClient,
        backend_factory: Callable[..., Any] = GoogleGenAIBackend,
        agent_backend_factory: Callable[[ResolvedExtractionAgent], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.credentials_loader = credentials_loader
        self.source_factory = source_factory
        self.tasks_client_factory = tasks_client_factory
        # Gemini keeps its own factory; Claude and Codex come from the agent factory.
        self.backend_factory = backend_factory
        self.agent_backend_factory = agent_backend_factory or _create_agent_backend
        # Writes (Google Tasks and local state) run one apply at a time. Revalidation, which
        # is network reads, runs outside this lock so one course's Canvas check never queues
        # behind another's; a per-course lock keeps two applies of the same course in order.
        self._apply_lock = threading.Lock()
        self._course_locks: dict[str, threading.Lock] = {}
        self._course_locks_guard = threading.Lock()

    def _course_lock(self, course_id: str) -> threading.Lock:
        with self._course_locks_guard:
            return self._course_locks.setdefault(course_id, threading.Lock())

    def _extraction_backend(
        self,
        agent: ResolvedExtractionAgent,
        sink: ProgressSink,
        token: CancellationToken,
    ) -> Any:
        if agent.provider == "gemini":
            return self.backend_factory(
                model=agent.models[0],
                fallback_models=agent.models[1:],
                api_key=os.getenv("GEMINI_API_KEY"),
                thinking_level=agent.effort,
            )
        return self._agent_backend(agent, sink, token, RunStage.EXTRACT_ASSIGNMENTS)

    def _agent_backend(
        self,
        agent: ResolvedExtractionAgent,
        sink: ProgressSink,
        token: CancellationToken,
        stage: RunStage,
    ) -> Any:
        backend = self.agent_backend_factory(agent)

        def wait_for_agent_slot() -> None:
            sink.emit(
                stage,
                "agent_slot_wait",
                f"Other runs are using every {agent.provider_label} slot; this run starts "
                "when one frees up.",
                metadata={"provider": agent.provider, "model": agent.model},
            )

        backend.cancelled = token.checker
        backend.on_slot_wait = wait_for_agent_slot
        return backend

    def _agenda_verifier(
        self,
        *,
        course_id: str,
        course: CourseSettings,
        agent: ResolvedExtractionAgent,
        acquisition_strategy: AcquisitionStrategy,
        sink: ProgressSink,
        token: CancellationToken,
    ) -> AgendaVerifier | None:
        """The Canvas agenda check, for Claude and Codex only; Gemini keeps discovery's choice."""
        if (
            agent.provider not in VERIFYING_PROVIDERS
            or not course.canvas_course_id
            or acquisition_strategy == AcquisitionStrategy.CONFIGURED_SOURCE
        ):
            return None
        state_path = self.settings.resolved_state_path

        def lookup(source_key: str, fingerprint: str) -> AgendaVerification | None:
            with StateStore(state_path, writable=False) as state:
                payload = state.cached_agenda_verification(
                    course_id=course_id,
                    source_key=source_key,
                    fingerprint=fingerprint,
                    verifier_version=VERIFIER_VERSION,
                    agent_key=agent.cache_key,
                )
            if payload is None:
                return None
            try:
                return AgendaVerification.model_validate_json(payload)
            except ValueError:
                return None

        def lookup_latest(source_key: str) -> AgendaVerification | None:
            with StateStore(state_path, writable=False) as state:
                payload = state.latest_agenda_verification(
                    course_id=course_id,
                    source_key=source_key,
                    verifier_version=VERIFIER_VERSION,
                    agent_key=agent.cache_key,
                )
            if payload is None:
                return None
            try:
                return AgendaVerification.model_validate_json(payload)
            except ValueError:
                return None

        def emit(
            event_type: str, message: str, level: EventLevel, metadata: dict[str, Any]
        ) -> None:
            sink.emit(RunStage.CAPTURE_SOURCE, event_type, message, level=level, metadata=metadata)

        return AgendaVerifier(
            course_id=course_id,
            course=course,
            provider=agent.provider,
            provider_label=agent.provider_label,
            model=agent.model,
            agent_key=agent.cache_key,
            backend_factory=lambda: self._agent_backend(
                agent, sink, token, RunStage.CAPTURE_SOURCE
            ),
            lookup=lookup,
            lookup_latest=lookup_latest,
            today=_today(course.timezone),
            emit=emit,
            cancelled=token.checker,
        )

    def prepare(
        self,
        *,
        course_id: str,
        include_past: bool,
        rebase_week: date | None,
        target_week_start: date | None = None,
        acquisition_strategy: AcquisitionStrategy = AcquisitionStrategy.AUTO,
        extraction_mode: ExtractionMode | None = None,
        progress: ProgressSink | None = None,
        cancellation: CancellationToken | None = None,
    ) -> PreparedPlan:
        sink = progress or NullProgressSink()
        token = cancellation or CancellationToken(lambda: False)
        token.raise_if_cancelled()

        started = perf_counter()
        settings = self.settings
        course = settings.course(course_id).model_copy(deep=True)
        # Resolved once, so a settings change mid-run cannot mix two agents in one run.
        agent = settings.extraction_agent_for(course)
        if not course.enabled:
            raise ValueError(f"Course '{course_id}' is disabled.")
        if rebase_week is not None and rebase_week.weekday() != 0:
            raise ValueError("The rebased week date must be a Monday.")
        if extraction_mode is not None:
            course.source.extraction.mode = extraction_mode
        target_week_start = target_week_start or (
            _today(course.timezone) - timedelta(days=_today(course.timezone).weekday())
        )
        load_dotenv(settings.root_dir / ".env")
        config_hash = _stable_hash(course.model_dump(mode="json"))
        sink.emit(
            RunStage.VALIDATE_CONFIGURATION,
            "stage_completed",
            "Configuration is valid.",
            metadata={
                "course_id": course_id,
                "source_type": course.source.type,
                "config_hash": config_hash,
            },
            duration_ms=int((perf_counter() - started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        credentials = self.credentials_loader(settings.root_dir, interactive=False)
        verifier = self._agenda_verifier(
            course_id=course_id,
            course=course,
            # The same agent and model as extraction, at the (lower) verification effort.
            agent=settings.verification_agent_for(course),
            acquisition_strategy=acquisition_strategy,
            sink=sink,
            token=token,
        )
        canvas_source_key = _canvas_week_source_key(course, target_week_start)
        preferred_page_id: str | None = None
        if canvas_source_key is not None:
            with StateStore(settings.resolved_state_path, writable=False) as state:
                preferred_page_id = state.week_agenda(
                    course_id, canvas_source_key
                ) or _verified_agenda_page_id(
                    state.latest_agenda_verification(
                        course_id=course_id, source_key=canvas_source_key
                    )
                )
        source = self.source_factory(
            course,
            credentials,
            target_week_start=target_week_start,
            acquisition_strategy=acquisition_strategy,
            **({"agenda_resolver": verifier} if verifier is not None else {}),
            **({"preferred_page_id": preferred_page_id} if preferred_page_id else {}),
        )
        tasks_client = self.tasks_client_factory(credentials)
        # Google Tasks is read while Canvas is captured: neither read depends on the other,
        # and together they are most of a cached run's wall time.
        reader = ThreadPoolExecutor(max_workers=1, thread_name_prefix="canvas-tasks-read")
        task_lists_read = reader.submit(_read_task_lists, tasks_client, course)
        reader.shutdown(wait=False)
        # The Google Tasks context is deliberately not part of the key. It changes after
        # every write (including this sync's own), which re-sent unchanged pages to the
        # model and let due dates flip between runs. An unchanged page reuses its extraction.
        # Switching agent or model is a different key, so it extracts afresh.
        extraction_cache_key = (
            f"{agent.cache_key}|instructions:{_stable_hash(course.ai_instructions)[:16]}"
        )
        sink.emit(
            RunStage.AUTHENTICATE_SERVICES,
            "stage_completed",
            "Google credentials and service clients are ready.",
            metadata={
                "scopes": ["Google Tasks", "Google Slides readonly"],
                "source_acquisition": course.source.type,
                "acquisition_strategy": acquisition_strategy.value,
                "target_week_start": target_week_start.isoformat(),
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        try:
            capture = source.capture(include_image=False)
        except Exception as error:
            # An agent stops its verification turn when the run is cancelled; report the
            # cancellation rather than the interrupted turn.
            token.raise_if_cancelled()
            self._remember_unverified_agenda(course_id, verifier, error)
            raise
        captured_at = monotonic()
        tasklists, remote_tasks = task_lists_read.result()
        primary_snapshot = tasklists[course.task_list]
        recent_course_tasks = _recent_course_tasks(
            remote_tasks,
            course,
            today=_today(course.timezone),
        )
        existing_assignments = _assignment_context(recent_course_tasks)
        agenda_verification = verifier.record if verifier is not None else None
        agenda_override = capture.source_metadata.get("agenda_override")
        verified_agenda = capture.source_metadata.get("agenda_verification") or {}
        if agenda_override:
            capture_message = "Captured the Canvas agenda using the temporary course override."
        elif verified_agenda and not verified_agenda.get("uses_candidate"):
            capture_message = (
                f"Captured the Canvas agenda {agent.provider_label} located for this week."
            )
        else:
            capture_message = (
                f"Captured the configured {capture.source_type.replace('_', ' ')} source."
            )
        sink.emit(
            RunStage.CAPTURE_SOURCE,
            "stage_completed",
            capture_message,
            level=EventLevel.WARNING if agenda_override else EventLevel.INFO,
            metadata={
                "source_type": capture.source_type,
                "resource_id": capture.resource_id,
                "page_id": capture.page_id,
                "block_count": len(capture.blocks),
                "page_hash": capture.page_hash,
                "selection": capture.selection,
                "capture_warnings": capture.source_metadata.get("warnings", []),
                "acquisition_fallback": capture.source_metadata.get("acquisition_fallback"),
                "agenda_override": agenda_override,
                "agenda_verification": verified_agenda or None,
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        with StateStore(settings.resolved_state_path, writable=False) as state:
            outcome = state.cached_extraction(
                course_id=course_id,
                source_key=capture.source_key,
                page_hash=capture.page_hash,
                extractor_version=EXTRACTOR_VERSION,
                model_name=extraction_cache_key,
                configured_mode=course.source.extraction.mode,
            )
            state_records = state.records(course_id, capture.source_key)
            carryover_records = [
                record
                for record in state.course_records(course_id)
                if record.source_key != capture.source_key
            ]
        extraction_was_cached = outcome is not None
        if outcome is None:
            effective_mode = course.source.extraction.mode
            if capture.source_metadata.get("screenshot_available") is False and effective_mode in {
                ExtractionMode.AUTO,
                ExtractionMode.HYBRID,
            }:
                effective_mode = ExtractionMode.TEXT
            needs_image = effective_mode in {
                ExtractionMode.IMAGE,
                ExtractionMode.HYBRID,
                ExtractionMode.AUTO,
            }
            if (
                effective_mode == ExtractionMode.AUTO
                and capture.source_metadata.get("screenshot_available") is False
            ):
                needs_image = False
            if needs_image:
                add_image = getattr(source, "add_image", None)
                if not callable(add_image):
                    raise RuntimeError(
                        f"Source adapter '{course.source.type}' cannot provide image extraction."
                    )
                capture = add_image(capture)
            backend = self._extraction_backend(agent, sink, token)
            if isinstance(backend, GoogleGenAIBackend):
                def wait_for_gemini_retry(seconds: float, attempts: list[str]) -> None:
                    sink.emit(
                        RunStage.EXTRACT_ASSIGNMENTS,
                        "gemini_retry_wait",
                        (
                            f"Gemini fallback is in use; waiting {seconds:g} seconds before "
                            "the next model attempt."
                        ),
                        level=EventLevel.WARNING,
                        metadata={
                            "wait_seconds": seconds,
                            "attempts": attempts,
                            "fallback_in_use": True,
                        },
                    )
                    deadline = perf_counter() + seconds
                    while True:
                        token.raise_if_cancelled()
                        remaining = deadline - perf_counter()
                        if remaining <= 0:
                            return
                        sleep(min(1.0, remaining))

                backend.retry_waiter = wait_for_gemini_retry
            extraction_course = course.model_copy(deep=True)
            extraction_course.source.extraction.mode = effective_mode
            try:
                outcome = GeminiExtractor(backend).extract(
                    capture,
                    extraction_course,
                    existing_assignments=existing_assignments,
                )
            except Exception:
                # An agent stops its turn when the run is cancelled; report the cancellation
                # rather than the interrupted turn.
                token.raise_if_cancelled()
                raise
            if effective_mode != course.source.extraction.mode:
                outcome.fallback_reasons.insert(
                    0,
                    "Canvas supplied sufficient agenda text; image acquisition was not required.",
                )
        fallback_model_used = bool(outcome.model_name and outcome.model_name != agent.model)
        extraction_status = (
            f"{agent.provider_label} extraction completed using fallback model "
            f"{outcome.model_name}."
            if fallback_model_used
            else "Reused cached extraction."
            if extraction_was_cached
            else f"{agent.provider_label} extraction completed."
        )
        sink.emit(
            RunStage.EXTRACT_ASSIGNMENTS,
            "stage_completed",
            extraction_status,
            metadata={
                "cache": "hit" if extraction_was_cached else "miss",
                "task_count": len(outcome.tasks),
                "uncertain_count": len(outcome.uncertain),
                "used_mode": outcome.used_mode.value,
                "fallback_reasons": outcome.fallback_reasons,
                "provider": agent.provider,
                "model": outcome.model_name or agent.model,
                "configured_model_chain": agent.models,
                "reasoning_level": agent.effort,
                "model_fallback_reasons": outcome.model_fallback_reasons,
                "fallback_used": fallback_model_used,
                "existing_assignment_context_count": len(existing_assignments),
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        drafts, policy_uncertain, ignored = build_draft_tasks(
            course_id=course_id,
            course=course,
            capture=capture,
            tasks=outcome.tasks,
            today=_today(course.timezone),
            rebase_week=rebase_week,
        )
        sink.emit(
            RunStage.CALCULATE_DEADLINES,
            "stage_completed",
            "Calculated deterministic task deadlines.",
            metadata={
                "draft_count": len(drafts),
                "policy_uncertain_count": len(policy_uncertain),
                "ignored_count": len(ignored),
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        mapped_task_ids: dict[str, list[str]] = {}
        for record in [*state_records, *carryover_records]:
            if record.tasklist_id and record.google_task_id:
                mapped_task_ids.setdefault(record.tasklist_id, []).append(
                    record.google_task_id
                )
        relevant_remote_tasks = _relevant_remote_tasks(
            remote_tasks,
            course,
            course_id=course_id,
            known_task_ids=mapped_task_ids,
        )
        relevant_remote_task_ids = _task_ids_by_list(
            relevant_remote_tasks,
            additional=mapped_task_ids,
        )
        tasklists = _scope_tasklist_snapshots(tasklists, relevant_remote_tasks)
        remote_hash = _remote_hash(relevant_remote_tasks)
        tasklist_titles = [snapshot.title for snapshot in tasklists.values()]
        sink.emit(
            RunStage.COMPARE_GOOGLE_TASKS,
            "stage_completed",
            f"Read Google Tasks lists {', '.join(repr(title) for title in tasklist_titles)}.",
            metadata={
                "task_lists": tasklist_titles,
                "remote_task_count": len(remote_tasks),
                "relevant_remote_task_count": len(relevant_remote_tasks),
                "remote_hash": remote_hash,
                "mapping_count": len(state_records),
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        token.raise_if_cancelled()

        stage_started = perf_counter()
        plan = SyncPlanner().plan(
            course_id=course_id,
            source_key=capture.source_key,
            task_list=primary_snapshot.title,
            assessment_task_list=tasklists[course.assessment_task_list].title,
            tasklist_ids={snapshot.title: snapshot.id for snapshot in tasklists.values()},
            extraction_mode=outcome.used_mode,
            fallback_reasons=outcome.fallback_reasons,
            drafts=drafts,
            uncertain=[*outcome.uncertain, *policy_uncertain],
            ignored=ignored,
            state_records=state_records,
            remote_tasks=remote_tasks,
            collision_remote_tasks=recent_course_tasks,
            course_prefix=course.prefix,
            carryover_records=carryover_records,
            week_start=target_week_start,
            today=_today(course.timezone),
            include_past=include_past,
            dry_run=True,
        )
        plan_hash = _stable_hash(
            {
                "version": 3,
                "config_hash": config_hash,
                "page_hash": capture.page_hash,
                "remote_hash": remote_hash,
                "plan": plan.model_dump(mode="json"),
            }
        )
        counts = action_counts(plan)
        sink.emit(
            RunStage.BUILD_REVIEW_PLAN,
            "stage_completed",
            "Built an immutable review plan.",
            metadata={"counts": counts, "plan_hash": plan_hash},
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        prepared = PreparedPlan(
            course_id=course_id,
            course=course,
            source_key=capture.source_key,
            tasklist_id=primary_snapshot.id,
            tasklist_title=primary_snapshot.title,
            tasklists=tasklists,
            configured_mode=course.source.extraction.mode,
            target_week_start=target_week_start,
            acquisition_strategy=acquisition_strategy,
            extraction_cache_key=extraction_cache_key,
            config_hash=config_hash,
            page_hash=capture.page_hash,
            remote_hash=remote_hash,
            relevant_remote_task_ids=relevant_remote_task_ids,
            plan_hash=plan_hash,
            extraction_was_cached=extraction_was_cached,
            extraction_outcome=outcome,
            plan=plan,
            agenda_verification=agenda_verification,
            source_page_id=(
                capture.page_id if capture.source_key == canvas_source_key else None
            ),
            preferred_page_id=preferred_page_id,
        )
        prepared._captured_at = captured_at
        return prepared

    def _remember_unverified_agenda(
        self, course_id: str, verifier: AgendaVerifier | None, error: Exception
    ) -> None:
        """Keep a "no agenda verified" verdict that ends the run, so it is not re-asked daily.

        With no fallback source the run fails here and never reaches apply, which is where
        verifications are otherwise cached. The record is reused only while the course
        inventory it judged is unchanged, and is never kept after Canvas read failures. It is
        a cache entry, not sync identity, and it is only added to a state database that
        already exists: a preview never creates one.
        """
        record = verifier.record if verifier is not None else None
        state_path = self.settings.resolved_state_path
        if (
            not isinstance(error, AgendaVerificationError)
            or record is None
            or record.cached
            or not record.cacheable
            or not record.inventory
            or not state_path.exists()
        ):
            return
        with StateStore(state_path, writable=True) as state:
            state.cache_agenda_verification(
                course_id=course_id,
                source_key=record.source_key,
                fingerprint=record.fingerprint,
                verifier_version=record.version,
                agent_key=record.agent_key,
                verification_json=record.model_dump_json(exclude={"cached"}),
            )

    def validate_prepared_plan(
        self,
        prepared: PreparedPlan,
        *,
        progress: ProgressSink | None = None,
    ) -> None:
        """Check in full that the source, configuration, and Google Tasks match the preview."""
        credentials = self.credentials_loader(self.settings.root_dir, interactive=False)
        self._revalidate(
            prepared,
            progress or NullProgressSink(),
            credentials=credentials,
            tasks_client=self.tasks_client_factory(credentials),
            trust_fresh_capture=False,
            remote_writes=True,
        )

    def _revalidate(
        self,
        prepared: PreparedPlan,
        sink: ProgressSink,
        *,
        credentials: Any,
        tasks_client: GoogleTasksClient,
        trust_fresh_capture: bool,
        remote_writes: bool,
    ) -> list[RemoteTask]:
        """Hold the preview against the present, and return the Google Tasks it was read from.

        The configuration is always checked. With nothing to write to Google Tasks there is
        nothing a changed source or task list could spoil, so neither is read again. A
        capture this process took moments ago (``trust_fresh_capture``) is the source as it
        stands; otherwise Canvas is captured again.
        """
        stage_started = perf_counter()
        if prepared.version != 3 or not prepared.tasklists:
            raise ValueError(
                "This preview predates course-scoped Google Tasks checks; create a new preview."
            )
        current_course = self.settings.course(prepared.course_id).model_copy(deep=True)
        if prepared.configured_mode:
            current_course.source.extraction.mode = prepared.configured_mode
        current_config_hash = _stable_hash(current_course.model_dump(mode="json"))
        if current_config_hash != prepared.config_hash:
            raise ValueError("Course configuration changed after this preview.")
        if not remote_writes:
            sink.emit(
                RunStage.REVALIDATE_PREVIEW,
                "stage_completed",
                "The configuration still matches the preview; there are no Google Tasks "
                "changes to check the source and task lists for.",
                metadata={
                    "config_hash": current_config_hash,
                    "source_check": "not_needed",
                    "remote_check": "not_needed",
                },
                duration_ms=int((perf_counter() - stage_started) * 1000),
            )
            return []
        source_check = "fresh_capture"
        page_hash = prepared.page_hash
        if not (trust_fresh_capture and prepared.source_is_fresh()):
            source_check = "recaptured"
            page_hash = self._recapture_page_hash(prepared, current_course, credentials)
        current_tasklists, current_remote_tasks = _read_task_lists(tasks_client, current_course)
        current_relevant_tasks = _relevant_remote_tasks(
            current_remote_tasks,
            current_course,
            course_id=prepared.course_id,
            known_task_ids=prepared.relevant_remote_task_ids,
        )
        current_tasklists = _scope_tasklist_snapshots(
            current_tasklists,
            current_relevant_tasks,
        )
        current_remote_hash = _remote_hash(current_relevant_tasks)
        if page_hash != prepared.page_hash:
            raise ValueError("The source page changed after this preview.")
        if current_remote_hash != prepared.remote_hash:
            raise ValueError("Google Tasks changed after this preview.")
        if {
            key: (snapshot.id, snapshot.remote_hash)
            for key, snapshot in current_tasklists.items()
        } != {
            key: (snapshot.id, snapshot.remote_hash)
            for key, snapshot in prepared.tasklists.items()
        }:
            raise ValueError("A configured Google Tasks list changed after this preview.")
        sink.emit(
            RunStage.REVALIDATE_PREVIEW,
            "stage_completed",
            "The source, configuration, and Google Tasks still match the preview.",
            metadata={
                "config_hash": current_config_hash,
                "page_hash": page_hash,
                "remote_hash": current_remote_hash,
                "task_lists": [snapshot.title for snapshot in current_tasklists.values()],
                "source_check": source_check,
            },
            duration_ms=int((perf_counter() - stage_started) * 1000),
        )
        return current_remote_tasks

    def _recapture_page_hash(
        self, prepared: PreparedPlan, current_course: CourseSettings, credentials: Any
    ) -> str:
        # The preview's agenda verification is replayed, never re-asked: the same Canvas
        # discovery result must lead to the same agenda, or the preview is stale.
        replay = (
            {
                "agenda_resolver": AgendaVerifier.replay(
                    prepared.agenda_verification, course=current_course
                )
            }
            if prepared.agenda_verification is not None
            else {}
        )
        source = self.source_factory(
            current_course,
            credentials,
            target_week_start=prepared.target_week_start,
            acquisition_strategy=prepared.acquisition_strategy,
            **replay,
            **(
                {"preferred_page_id": prepared.preferred_page_id}
                if prepared.preferred_page_id
                else {}
            ),
        )
        return source.capture(include_image=False).page_hash

    def apply(
        self,
        prepared: PreparedPlan,
        *,
        progress: ProgressSink | None = None,
        safe_subset: bool = False,
    ) -> AppliedPlanResult:
        sink = progress or NullProgressSink()
        writable_plan = prepared.plan.model_copy(deep=True)
        writable_plan.dry_run = False
        if safe_subset:
            writable_plan.actions = [
                action for action in writable_plan.actions if action.kind in _APPLIED_KINDS
            ]
        remote_writes = any(
            action.kind in _REMOTE_WRITE_KINDS for action in writable_plan.actions
        )
        with self._course_lock(prepared.course_id):
            load_dotenv(self.settings.root_dir / ".env")
            credentials = self.credentials_loader(self.settings.root_dir, interactive=False)
            tasks_client = self.tasks_client_factory(credentials)
            # Network reads, deliberately outside the write lock: only this course waits.
            remote_tasks = self._revalidate(
                prepared,
                sink,
                credentials=credentials,
                tasks_client=tasks_client,
                trust_fresh_capture=True,
                remote_writes=remote_writes,
            )
            with self._apply_lock:
                return self._write(prepared, writable_plan, tasks_client, remote_tasks, sink)

    def _write(
        self,
        prepared: PreparedPlan,
        writable_plan: SyncPlan,
        tasks_client: GoogleTasksClient,
        remote_tasks: list[RemoteTask],
        sink: ProgressSink,
    ) -> AppliedPlanResult:
        completed_indexes: list[int] = []
        applied_counts: Counter[str] = Counter()
        state_path = self.settings.resolved_state_path
        snapshots_by_title = {
            snapshot.title: snapshot for snapshot in prepared.tasklists.values()
        }
        # What revalidation just read, per list: the existing notes an update preserves come
        # from here instead of a fresh listing of the whole list for every action.
        remote_by_list: dict[str, list[RemoteTask]] = {}
        for task in remote_tasks:
            if task.tasklist_id:
                remote_by_list.setdefault(task.tasklist_id, []).append(task)
        with StateStore(state_path, writable=True) as state:
            for index, action in enumerate(writable_plan.actions):
                if action.kind not in _APPLIED_KINDS:
                    continue
                if not action.task_list or action.task_list not in snapshots_by_title:
                    raise RuntimeError(
                        f"Action for '{action.title}' has no resolved destination list."
                    )
                destination = snapshots_by_title[action.task_list]
                single = SyncPlan(
                    course_id=writable_plan.course_id,
                    task_list=writable_plan.task_list,
                    task_lists=writable_plan.task_lists,
                    dry_run=False,
                    extraction_mode=writable_plan.extraction_mode,
                    fallback_reasons=writable_plan.fallback_reasons,
                    actions=[action],
                )
                stage_started = perf_counter()
                apply_sync_plan(
                    single,
                    tasklist_id=destination.id,
                    tasks_client=tasks_client,
                    state=state,
                    remote_tasks=remote_by_list.get(destination.id, []),
                )
                completed_indexes.append(index)
                applied_counts[action.kind.value] += 1
                sink.emit(
                    RunStage.APPLY_CHANGES,
                    "action_applied",
                    f"{action.kind.value.title()} completed for '{action.title}'.",
                    metadata=sanitize(
                        {
                            "action": action.kind.value,
                            "title": action.title,
                            "remote_task_id": action.remote_task_id,
                            "action_index": index,
                            "task_list": action.task_list,
                            "due_date": (
                                action.due_date.isoformat() if action.due_date else None
                            ),
                            "due_uncertain": action.due_uncertain,
                            "due_uncertain_reason": action.due_uncertain_reason,
                            "due_verified": action.due_verified,
                        }
                    ),
                    duration_ms=int((perf_counter() - stage_started) * 1000),
                )
            if not prepared.extraction_was_cached:
                state.cache_extraction(
                    course_id=prepared.course_id,
                    source_key=prepared.source_key,
                    page_hash=prepared.page_hash,
                    extractor_version=EXTRACTOR_VERSION,
                    model_name=(
                        prepared.extraction_cache_key or self.settings.gemini_cache_key
                    ),
                    configured_mode=prepared.configured_mode,
                    outcome=prepared.extraction_outcome,
                )
            verification = prepared.agenda_verification
            if verification is not None and not verification.cached and (
                verification.cacheable
            ):
                state.cache_agenda_verification(
                    course_id=prepared.course_id,
                    source_key=verification.source_key,
                    fingerprint=verification.fingerprint,
                    verifier_version=verification.version,
                    agent_key=verification.agent_key,
                    verification_json=verification.model_dump_json(exclude={"cached"}),
                )
            if prepared.source_page_id:
                state.remember_week_agenda(
                    prepared.course_id, prepared.source_key, prepared.source_page_id
                )
        sink.emit(
            RunStage.PERSIST_STATE,
            "stage_completed",
            "Persisted sync identity, extraction cache, and agenda verification state.",
            metadata={"state_path": str(state_path), "applied_counts": dict(applied_counts)},
        )
        return AppliedPlanResult(
            applied_counts=dict(applied_counts),
            completed_action_indexes=completed_indexes,
        )


def prepared_plan_from_json(payload: str) -> PreparedPlan:
    return PreparedPlan.model_validate_json(payload)
