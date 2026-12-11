from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from canvas_task_sync.agent_status import check_agent_sign_in, quick_agent_status
from canvas_task_sync.auth import SCOPES, load_google_credentials
from canvas_task_sync.configuration import CourseSettings, ProjectSettings
from canvas_task_sync.configuration_service import canvas_token_from_env
from canvas_task_sync.redaction import safe_exception_summary
from canvas_task_sync.web_constants import DEFAULT_WEB_HOST, DEFAULT_WEB_PORT
from canvas_task_sync.web_models import (
    ConnectionItem,
    ConnectionStatus,
    HealthCheck,
    HealthState,
)
from canvas_task_sync.week import monday_for

# Course source checks crawl Canvas; a few at once, without flooding it.
MAX_PARALLEL_SOURCE_CHECKS = 4


def _now() -> datetime:
    return datetime.now(UTC)


def _oauth_client_valid(path: Path) -> bool:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, UnicodeDecodeError):
        return False
    return isinstance(value, dict) and isinstance(value.get("installed"), dict)


def connection_status(
    settings: ProjectSettings, *, port: int = DEFAULT_WEB_PORT
) -> ConnectionStatus:
    load_dotenv(settings.root_dir / ".env")
    client_configured = _oauth_client_valid(settings.root_dir / "credentials.json")
    token_path = settings.root_dir / "token.json"
    authorized = False
    scope_summary = "Authorization required"
    if token_path.exists():
        try:
            payload = json.loads(token_path.read_text(encoding="utf-8"))
            token_scopes = set(payload.get("scopes") or [])
            authorized = set(SCOPES).issubset(token_scopes)
            scope_summary = (
                "Required Tasks and Slides scopes are present"
                if authorized
                else ("Required Google scopes are missing")
            )
        except (json.JSONDecodeError, UnicodeDecodeError):
            scope_summary = "token.json is not valid JSON"
    gemini = bool(os.getenv("GEMINI_API_KEY"))
    canvas = bool(canvas_token_from_env())
    agent = settings.extraction_agent
    if agent.provider == "gemini":
        extraction_ready = gemini
        agent_summary = agent.describe() if gemini else "Add a Gemini API key"
    else:
        status = quick_agent_status(agent.provider)
        extraction_ready = bool(status.ready)
        agent_summary = f"{agent.describe()} · {status.detail}"
    if agent.provider == "gemini" or not gemini:
        gemini_state = HealthState.HEALTHY if gemini else HealthState.MISSING
        gemini_summary = (
            f"Configured · {' → '.join(settings.gemini_model_chain)} · per-course reasoning"
            if gemini
            else "Add a Gemini API key"
        )
        if agent.provider != "gemini":
            gemini_state = HealthState.WARNING
            gemini_summary = f"Not configured · not needed while {agent.provider_label} extracts"
    else:
        gemini_state = HealthState.HEALTHY
        gemini_summary = f"Configured · not in use while {agent.provider_label} extracts"
    checks = [
        ConnectionItem(
            key="oauth_client",
            label="OAuth client",
            state=HealthState.HEALTHY if client_configured else HealthState.MISSING,
            summary="Valid desktop client" if client_configured else "Upload credentials.json",
        ),
        ConnectionItem(
            key="google_authorization",
            label="Google authorization",
            state=HealthState.HEALTHY if authorized else HealthState.MISSING,
            summary=scope_summary,
        ),
        ConnectionItem(
            key="extraction_agent",
            label="Extraction agent",
            state=HealthState.HEALTHY if extraction_ready else HealthState.MISSING,
            summary=agent_summary,
        ),
        ConnectionItem(
            key="gemini_api",
            label="Gemini API",
            state=gemini_state,
            summary=gemini_summary,
        ),
        ConnectionItem(
            key="canvas_api",
            label="Canvas API",
            state=HealthState.HEALTHY if canvas else HealthState.MISSING,
            summary="Token saved" if canvas else "Add a Canvas API token",
        ),
        ConnectionItem(
            key="local_database",
            label="Local database",
            state=HealthState.HEALTHY,
            summary="Operational storage is available",
        ),
    ]
    return ConnectionStatus(
        google_client_configured=client_configured,
        google_authorized=authorized,
        gemini_configured=gemini,
        canvas_configured=canvas,
        extraction_provider=agent.provider,
        extraction_label=agent.describe(),
        extraction_ready=extraction_ready,
        local_server=f"{DEFAULT_WEB_HOST}:{port}",
        checks=checks,
    )


def _pipeline():
    """Import the acquisition and Google clients only when a check actually runs.

    ``connection_status`` is called on almost every dashboard request and needs none of
    this; pulling it in at module scope would put the whole pipeline back into the web
    process it was just taken out of.
    """
    from canvas_task_sync.google_tasks import GoogleTasksClient
    from canvas_task_sync.sources import create_course_source_adapter

    return GoogleTasksClient, create_course_source_adapter


def _gemini_chain(
    settings: ProjectSettings, course: CourseSettings | None
) -> tuple[list[str], str]:
    if course is not None:
        resolved = settings.extraction_agent_for(course)
        if resolved.provider == "gemini":
            return resolved.models, resolved.effort or "medium"
        return settings.gemini_model_chain_for(course), course.gemini_reasoning
    agent = settings.extraction_agent
    if agent.provider == "gemini" and agent.model is not None:
        fallbacks = [model for model in settings.gemini_model_chain if model != agent.model]
        return [agent.model, *fallbacks], agent.effort
    return settings.gemini_model_chain, "medium"


def gemini_health_check(
    settings: ProjectSettings, course: CourseSettings | None = None
) -> HealthCheck:
    load_dotenv(settings.root_dir / ".env")
    model_chain, reasoning_level = _gemini_chain(settings, course)
    api_key = os.getenv("GEMINI_API_KEY")
    started = perf_counter()
    if not api_key:
        return HealthCheck(
            key="gemini_api",
            label="Gemini API",
            state=HealthState.MISSING,
            summary="GEMINI_API_KEY is missing.",
            duration_ms=int((perf_counter() - started) * 1000),
        )
    try:
        from google import genai

        with genai.Client(api_key=api_key) as client:
            model = None
            selected_model = None
            model_errors: list[Exception] = []
            for candidate in model_chain:
                try:
                    model = client.models.get(model=candidate)
                    selected_model = candidate
                    break
                except Exception as error:
                    model_errors.append(error)
            if model is None or selected_model is None:
                raise model_errors[-1]
    except Exception as error:
        return HealthCheck(
            key="gemini_api",
            label="Gemini API",
            state=HealthState.ERROR,
            summary=safe_exception_summary(error, known_secrets=[api_key]),
            duration_ms=int((perf_counter() - started) * 1000),
        )
    return HealthCheck(
        key="gemini_api",
        label="Gemini API",
        state=HealthState.HEALTHY,
        summary=(
            f"Model {selected_model} is available with {reasoning_level} reasoning."
            if selected_model == model_chain[0]
            else f"Fallback model {selected_model} is available; primary is unavailable."
        ),
        duration_ms=int((perf_counter() - started) * 1000),
        details={
            "model": getattr(model, "name", selected_model),
            "configured_chain": model_chain,
            "thinking_level": reasoning_level,
        },
    )


def _canvas_base_url(settings: ProjectSettings) -> str | None:
    """The Canvas origin the token is used with: .env's, else the courses' own."""
    configured = (os.getenv("CANVAS_BASE_URL") or "").strip().rstrip("/")
    if configured:
        return configured
    for course in sorted(settings.courses.values(), key=lambda item: not item.enabled):
        if course.canvas_base_url:
            return course.canvas_base_url.rstrip("/")
    return None


def canvas_token_health_check(settings: ProjectSettings) -> HealthCheck:
    """Ask Canvas who the token belongs to. Only the configured Canvas origin sees it."""
    load_dotenv(settings.root_dir / ".env")
    started = perf_counter()

    def result(state: HealthState, summary: str) -> HealthCheck:
        return HealthCheck(
            key="canvas_api",
            label="Canvas API",
            state=state,
            summary=summary,
            duration_ms=int((perf_counter() - started) * 1000),
        )

    token = canvas_token_from_env()
    if not token:
        return result(HealthState.MISSING, "No Canvas API token is saved.")
    base_url = _canvas_base_url(settings)
    if not base_url:
        return result(HealthState.MISSING, "Set CANVAS_BASE_URL or a course's Canvas URL first.")
    try:
        import requests

        response = requests.get(
            f"{base_url}/api/v1/users/self",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
            # A redirect could carry the token somewhere else; Canvas answers this directly.
            allow_redirects=False,
        )
    except Exception as error:
        return result(HealthState.ERROR, safe_exception_summary(error, known_secrets=[token]))
    if response.status_code == 200:
        return result(HealthState.HEALTHY, "Canvas accepted the token.")
    if response.status_code == 401:
        return result(HealthState.ERROR, "Canvas rejected the token. It may be expired or revoked.")
    return result(HealthState.ERROR, f"Canvas answered HTTP {response.status_code}.")


def agent_health_check(provider: str) -> HealthCheck:
    """Whether Claude Code or Codex is signed in here. Starts no turn and uses no usage."""
    started = perf_counter()
    status = check_agent_sign_in(provider)
    label = provider.title()
    return HealthCheck(
        key="extraction_agent",
        label=f"{label} sign-in",
        state=(
            HealthState.HEALTHY
            if status.ready
            else HealthState.WARNING
            if status.ready is None
            else HealthState.MISSING
        ),
        summary=status.detail,
        duration_ms=int((perf_counter() - started) * 1000),
        details={"provider": provider},
    )


def _task_list_check(
    selected_id: str,
    course: CourseSettings,
    task_lists: dict[str, tuple[dict[str, object], int] | Exception],
) -> HealthCheck:
    """One course's task-list check, from the lists ``run_health_checks`` read once."""
    list_details: list[dict[str, object]] = []
    duration_ms = 0
    for configured_title in dict.fromkeys([course.task_list, course.assessment_task_list]):
        result = task_lists[configured_title]
        if isinstance(result, Exception):
            return HealthCheck(
                key=f"tasks:{selected_id}",
                label=f"{course.name} task list",
                state=HealthState.ERROR,
                summary=safe_exception_summary(result),
                duration_ms=duration_ms,
            )
        item, elapsed_ms = result
        list_details.append(dict(item))
        duration_ms += elapsed_ms
    return HealthCheck(
        key=f"tasks:{selected_id}",
        label=f"{course.name} task lists",
        state=HealthState.HEALTHY,
        summary=" · ".join(
            f"'{item['title']}' readable ({item['task_count']} tasks)" for item in list_details
        ),
        duration_ms=duration_ms,
        details={"course_id": selected_id, "task_lists": list_details},
    )


def run_health_checks(
    settings: ProjectSettings,
    course_id: str | None = None,
    *,
    capture_broker: Any | None = None,
) -> list[HealthCheck]:
    load_dotenv(settings.root_dir / ".env")
    checks: list[HealthCheck] = []
    selected_course = settings.course(course_id) if course_id else None
    if settings.extraction_agent.provider == "gemini":
        checks.append(gemini_health_check(settings, selected_course))
    else:
        checks.append(agent_health_check(settings.extraction_agent.provider))

    started = perf_counter()
    try:
        credentials = load_google_credentials(settings.root_dir, interactive=False)
        checks.append(
            HealthCheck(
                key="google_authorization",
                label="Google authorization",
                state=HealthState.HEALTHY,
                summary="Required Google OAuth scopes are valid.",
                duration_ms=int((perf_counter() - started) * 1000),
            )
        )
    except Exception as error:
        checks.append(
            HealthCheck(
                key="google_authorization",
                label="Google authorization",
                state=HealthState.ERROR,
                summary=safe_exception_summary(error),
                duration_ms=int((perf_counter() - started) * 1000),
            )
        )
        return checks

    GoogleTasksClient, create_course_source_adapter = _pipeline()
    course_ids = [course_id] if course_id else sorted(settings.courses)
    courses = [(selected_id, settings.course(selected_id)) for selected_id in course_ids]

    def source_check(selected_id: str, course: CourseSettings) -> HealthCheck:
        started = perf_counter()
        try:
            local_today = datetime.now(ZoneInfo(course.timezone)).date()
            capture = create_course_source_adapter(
                course,
                credentials,
                target_week_start=monday_for(local_today),
                capture_broker=capture_broker,
            ).capture(include_image=False)
        except Exception as error:
            return HealthCheck(
                key=f"source:{selected_id}",
                label=f"{course.name} source",
                state=HealthState.ERROR,
                summary=safe_exception_summary(error),
                duration_ms=int((perf_counter() - started) * 1000),
            )
        return HealthCheck(
            key=f"source:{selected_id}",
            label=f"{course.name} source",
            state=HealthState.HEALTHY,
            summary=(
                f"{capture.source_type.replace('_', ' ').title()} capture is readable · "
                f"{len(capture.blocks)} blocks."
            ),
            duration_ms=int((perf_counter() - started) * 1000),
            details={
                "course_id": selected_id,
                "source_type": capture.source_type,
                "resource_id": capture.resource_id,
                "page_id": capture.page_id,
            },
        )

    # Source checks crawl Canvas (or read a deck), which is slow and independent per
    # course, so a few run at once. The Google Tasks client stays on this thread: its
    # HTTP transport is not thread-safe, and the courses mostly share the same two lists,
    # so each distinct list is resolved and read once while the captures run.
    workers = min(MAX_PARALLEL_SOURCE_CHECKS, len(courses))
    with ThreadPoolExecutor(max_workers=max(workers, 1)) as pool:
        source_futures = [pool.submit(source_check, *item) for item in courses]
        tasks_client = GoogleTasksClient(credentials)
        task_lists: dict[str, tuple[dict[str, object], int] | Exception] = {}
        for _selected_id, course in courses:
            for configured_title in (course.task_list, course.assessment_task_list):
                if configured_title in task_lists:
                    continue
                started = perf_counter()
                try:
                    tasklist_id, tasklist_title = tasks_client.resolve_task_list(
                        configured_title
                    )
                    item: dict[str, object] = {
                        "title": tasklist_title,
                        "task_count": len(tasks_client.list_tasks(tasklist_id)),
                    }
                    task_lists[configured_title] = (
                        item,
                        int((perf_counter() - started) * 1000),
                    )
                except Exception as error:
                    task_lists[configured_title] = error
        source_checks = [future.result() for future in source_futures]

    for (selected_id, course), source in zip(courses, source_checks, strict=True):
        checks.append(source)
        checks.append(_task_list_check(selected_id, course, task_lists))
    checked_at = _now()
    for check in checks:
        check.details.setdefault("checked_at", checked_at.isoformat())
    return checks
