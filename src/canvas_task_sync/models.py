from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ExtractionMode(StrEnum):
    IMAGE = "image"
    TEXT = "text"
    HYBRID = "hybrid"
    AUTO = "auto"


class WeekSelection(StrEnum):
    PREVIOUS = "previous_week"
    CURRENT = "this_week"
    NEXT = "next_week"


class AcquisitionStrategy(StrEnum):
    AUTO = "auto"
    CANVAS_API = "canvas_api"
    CONFIGURED_SOURCE = "configured_source"


class BlockRole(StrEnum):
    HEADER = "header"
    DAY = "day"
    LEARNING = "learning"
    ASSIGNMENTS = "assignments"
    UNKNOWN = "unknown"


class TaskClassification(StrEnum):
    HOMEWORK = "homework"
    CLASSWORK = "classwork"


class TaskType(StrEnum):
    ASSIGNMENT = "assignment"
    QUIZ = "quiz"
    TEST = "test"


class ActionKind(StrEnum):
    PRACTICE = "practice"
    COMPLETE = "complete"
    BRING = "bring"
    PRESENT = "present"
    SUBMIT = "submit"
    READ = "read"
    STUDY = "study"
    WRITE = "write"
    OTHER = "other"


class DueRelation(StrEnum):
    EXPLICIT_DATE = "explicit_date"
    SAME_DAY = "same_day"
    NEXT_CLASS = "next_class"
    # A fixed number of days after the agenda row, from the source or a course rule such as
    # "Pearson assignments are due 2 days after they are assigned".
    DAYS_AFTER = "days_after"
    # Only when the course's own instructions say to leave an item's due date unclear
    # ("put due date unclear if it's unclear"). The task is made without a date.
    UNCLEAR = "unclear"
    NONE = "none"


class DayCount(StrEnum):
    CALENDAR_DAYS = "calendar_days"
    CLASS_DAYS = "class_days"


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SyncActionKind(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    UNCHANGED = "unchanged"
    UNCERTAIN = "uncertain"
    IGNORED = "ignored"
    SOURCE_MISSING = "source_missing"
    REMOTE_MISSING = "remote_missing"
    HISTORICAL_BLOCKED = "historical_blocked"
    NOTES_CLEANUP = "notes_cleanup"


class AgendaBlock(BaseModel):
    anchor: str
    element_id: str
    kind: str
    role: BlockRole = BlockRole.UNKNOWN
    row_index: int | None = None
    column_index: int | None = None
    row_label: str | None = None
    text: str
    geometry: dict[str, Any] = Field(default_factory=dict)
    order: int = 0
    slide_id: str | None = None
    section_id: str | None = None
    sheet_id: str | None = None
    sheet_name: str | None = None
    range_a1: str | None = None
    structured_data: Any | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceImage(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    id: str
    order: int = 0
    item_id: str | None = None
    mime_type: str = "image/png"
    data: bytes
    sha256: str
    width: int | None = None
    height: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SourceCapture(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    source_key: str
    source_url: str
    source_type: str = "google_slides"
    resource_id: str | None = None
    presentation_id: str | None = None
    page_id: str | None = None
    page_hash: str
    transcript: str
    blocks: list[AgendaBlock]
    captured_at: datetime | None = None
    selection: dict[str, Any] = Field(default_factory=dict)
    source_metadata: dict[str, Any] = Field(default_factory=dict)
    images: list[SourceImage] = Field(default_factory=list)
    image_bytes: bytes | None = None
    image_mime_type: str | None = None
    image_sha256: str | None = None


class GeminiTaskCandidate(BaseModel):
    source_anchor: str | None = None
    source_text: str
    row_label: str | None = None
    classification: TaskClassification
    task_type: TaskType = TaskType.ASSIGNMENT
    action_kind: ActionKind
    title: str
    details: str = ""
    due_relation: DueRelation = DueRelation.NONE
    explicit_due_date: str | None = None
    due_offset_days: int | None = None
    due_offset_unit: DayCount | None = None
    confidence: Confidence = Confidence.MEDIUM
    warnings: list[str] = Field(default_factory=list)


class ExtractedTask(BaseModel):
    source_anchor: str
    source_text: str
    row_label: str | None = None
    classification: TaskClassification
    task_type: TaskType = TaskType.ASSIGNMENT
    action_kind: ActionKind
    title_stem: str
    details: str = ""
    due_relation: DueRelation = DueRelation.NONE
    explicit_due_date: str | None = None
    due_offset_days: int | None = None
    due_offset_unit: DayCount | None = None
    confidence: Confidence = Confidence.MEDIUM
    warnings: list[str] = Field(default_factory=list)


class UncertainItem(BaseModel):
    title: str
    evidence: str = ""
    reason: str
    source_anchor: str | None = None


class IgnoredItem(BaseModel):
    title: str
    evidence: str = ""
    reason: str
    source_anchor: str | None = None


class ExtractionOutcome(BaseModel):
    used_mode: ExtractionMode
    tasks: list[ExtractedTask] = Field(default_factory=list)
    uncertain: list[UncertainItem] = Field(default_factory=list)
    fallback_reasons: list[str] = Field(default_factory=list)
    model_name: str | None = None
    model_fallback_reasons: list[str] = Field(default_factory=list)


class DraftTask(BaseModel):
    course_id: str
    source_key: str
    source_url: str
    assignment_url: str | None = None
    source_anchor: str
    source_text: str
    ordinal: int = 0
    title: str
    details: str
    classification: TaskClassification
    task_type: TaskType = TaskType.ASSIGNMENT
    action_kind: ActionKind
    due_date: date | None = None
    due_basis: str
    due_uncertain: bool = False
    due_uncertain_reason: str | None = None
    source_date: date | None = None
    historical: bool = False
    fingerprint: str


class DesiredTask(DraftTask):
    logical_id: str
    destination_task_list: str


class RemoteTask(BaseModel):
    id: str
    title: str = ""
    notes: str = ""
    due: str | None = None
    status: str = "needsAction"
    completed: str | None = None
    deleted: bool = False
    hidden: bool = False
    tasklist_id: str | None = None
    tasklist_title: str | None = None


class StateRecord(BaseModel):
    logical_id: str
    course_id: str
    source_key: str
    source_url: str | None = None
    assignment_url: str | None = None
    anchor: str
    ordinal: int
    fingerprint: str
    source_text: str
    title: str
    details: str = ""
    classification: TaskClassification | None = None
    task_type: TaskType | None = None
    action_kind: ActionKind | None = None
    due_date: str | None = None
    due_basis: str | None = None
    due_uncertain: bool = False
    due_uncertain_reason: str | None = None
    source_date: str | None = None
    historical: bool = False
    google_task_id: str | None = None
    tasklist_id: str | None = None
    tasklist_title: str | None = None
    payload_hash: str | None = None
    manually_managed: bool = False


class SyncAction(BaseModel):
    kind: SyncActionKind
    title: str
    logical_id: str | None = None
    due_date: date | None = None
    due_uncertain: bool = False
    due_uncertain_reason: str | None = None
    reason: str
    evidence: str | None = None
    source_anchor: str | None = None
    remote_task_id: str | None = None
    desired: DesiredTask | None = None
    task_list: str | None = None
    replacement_notes: str | None = None
    recovered_state: StateRecord | None = None
    due_verified: bool = False
    # True when the remote task state is inconsistent (duplicate managed IDs, malformed
    # managed notes) and the sync could not safely act on this item.
    conflict: bool = False

    def model_post_init(self, __context: Any) -> None:
        if self.desired is not None and self.desired.due_uncertain:
            self.due_uncertain = True
            self.due_uncertain_reason = self.desired.due_uncertain_reason


class SyncPlan(BaseModel):
    course_id: str
    task_list: str
    task_lists: list[str] = Field(default_factory=list)
    dry_run: bool
    extraction_mode: ExtractionMode
    fallback_reasons: list[str] = Field(default_factory=list)
    actions: list[SyncAction] = Field(default_factory=list)

    def grouped(self) -> dict[SyncActionKind, list[SyncAction]]:
        return {
            kind: [action for action in self.actions if action.kind == kind]
            for kind in SyncActionKind
        }
