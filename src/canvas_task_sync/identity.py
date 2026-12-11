from __future__ import annotations

import re
import uuid
from collections import Counter, defaultdict
from dataclasses import dataclass

from canvas_task_sync.gemini import normalized_text, token_similarity
from canvas_task_sync.models import DraftTask, StateRecord, TaskType
from canvas_task_sync.scheduling import (
    has_calendar_date,
    identity_numbers,
    strip_date_references,
)

IDENTITY_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_DNS, "canvas-task-sync.openai")
TABLE_ANCHOR_PATTERN = re.compile(r"^table:(?P<element>.+):r\d+:c(?P<column>\d+)$")
COURSE_PREFIX_PATTERN = re.compile(r"^\s*\[[^\]]*\]\s*")
MATCH_THRESHOLD = 0.75
MATCH_MARGIN = 0.15
# The lone item left in a block is paired by position only if it plausibly is the same item;
# otherwise a replaced row would rename (and inherit the completion of) an unrelated task.
POSITION_MIN_SIMILARITY = 0.4
CARRYOVER_EVIDENCE_SIMILARITY = 0.4
RESCHEDULED_EVIDENCE_SIMILARITY = 0.8
# One extraction quotes a whole line and the next only part of it ("Due Friday: A; B" vs
# "B"). The shorter quote must still say something on its own to count as the same item.
CONTAINED_EVIDENCE_MIN_TOKENS = 3
CONTAINED_EVIDENCE_SIMILARITY = 0.9
# Words that vary between extractions of one item: the assessment noun (task type is
# compared separately), filler "section", and the submission verb.
TITLE_FILLER_PATTERN = re.compile(
    r"\b(?:quiz|test|exam|midterm|complete|submit|finish|turn\s+in|hand\s+in)\b"
    r"|\b(?:section|part)s?\b(?!\s+(?:\d|[a-z]\b))",
    re.IGNORECASE,
)


def initial_logical_id(draft: DraftTask) -> str:
    identity = "|".join(
        [
            draft.course_id,
            draft.source_key,
            draft.source_anchor,
            str(draft.ordinal),
        ]
    )
    return str(uuid.uuid5(IDENTITY_NAMESPACE, identity))


def _unreserved_initial_logical_id(draft: DraftTask, reserved: set[str]) -> str:
    candidate = initial_logical_id(draft)
    collision_index = 0
    while candidate in reserved:
        collision_index += 1
        identity = "|".join(
            [
                draft.course_id,
                draft.source_key,
                draft.source_anchor,
                str(draft.ordinal),
                f"inserted:{collision_index}",
            ]
        )
        candidate = str(uuid.uuid5(IDENTITY_NAMESPACE, identity))
    return candidate


def _family(anchor: str) -> str | None:
    match = TABLE_ANCHOR_PATTERN.match(anchor)
    if not match:
        return None
    return f"table:{match.group('element')}:c{match.group('column')}"


def _evidence_contained(left: str, right: str) -> bool:
    """True when one quote is a word-aligned excerpt of the other.

    Re-extracting an unchanged line can quote all of it or only the part about one item.
    """
    shorter, longer = sorted((normalized_text(left), normalized_text(right)), key=len)
    if len(shorter.split()) < CONTAINED_EVIDENCE_MIN_TOKENS:
        return False
    return f" {shorter} " in f" {longer} "


def _evidence_similarity(left: str, right: str) -> float:
    """Evidence similarity that survives a date change ("September 28" -> "October 5")."""
    return max(
        token_similarity(left, right),
        token_similarity(strip_date_references(left), strip_date_references(right)),
        CONTAINED_EVIDENCE_SIMILARITY if _evidence_contained(left, right) else 0.0,
    )


def _title_similarity(left: str, right: str) -> float:
    # Every title in a course shares its "[PREFIX]", which would inflate the score.
    return token_similarity(
        COURSE_PREFIX_PATTERN.sub("", left), COURSE_PREFIX_PATTERN.sub("", right)
    )


def _numbers_conflict(draft: DraftTask, record: StateRecord) -> bool:
    """Different item numbers ("Unit 2" vs "Unit 3", "1.4" vs "1.5") are different items.

    An excerpt of the same quote drops the numbers of the text it leaves out ("[Day 63]"),
    which is not a different item.
    """
    left = identity_numbers(draft.source_text)
    right = identity_numbers(record.source_text)
    if not (left and right and left != right):
        return False
    return not _evidence_contained(draft.source_text, record.source_text)


def _score(draft: DraftTask, record: StateRecord) -> float:
    if _numbers_conflict(draft, record):
        return 0.0
    evidence = _evidence_similarity(draft.source_text, record.source_text)
    title = _title_similarity(draft.title, record.title)
    return (0.75 * evidence) + (0.25 * title)


def _plausibly_same_item(draft: DraftTask, record: StateRecord) -> bool:
    if _numbers_conflict(draft, record):
        return False
    return (
        max(
            _evidence_similarity(draft.source_text, record.source_text),
            _title_similarity(draft.title, record.title),
        )
        >= POSITION_MIN_SIMILARITY
    )


def _title_key(title: str) -> str:
    return normalized_text(TITLE_FILLER_PATTERN.sub(" ", title))


def same_task_title(left: str, right: str) -> bool:
    """Titles name the same item, ignoring wording that varies between extractions."""
    key = _title_key(left)
    return bool(key) and key == _title_key(right)


# Words that name a kind of recurring assessment rather than one assessment. A title made only
# of these ("Vocab Quiz", "Weekly Reading Check Quiz") cannot identify a reschedule.
GENERIC_ASSESSMENT_WORDS = frozenset(
    {
        "a", "an", "the", "of", "on", "in", "for", "and", "over", "about", "covering",
        "vocab", "vocabulary", "reading", "pop", "weekly", "daily", "practice", "review",
        "check", "checkpoint", "mini", "quick", "spelling", "grammar", "homework", "hw",
        "warm", "up", "bellringer", "entry", "exit", "ticket", "content", "unit",
        "chapter", "lesson", "module", "topic", "retake", "makeup", "make",
    }
)
ASSESSMENT_TYPES = frozenset({TaskType.QUIZ, TaskType.TEST})
ASSESSMENT_TITLE_PATTERN = re.compile(r"\b(?:quiz|test|exam|midterm|final)\b", re.IGNORECASE)


def _specific_assessment_key(title: str) -> str:
    """The title key of a named assessment ("Personality"), or "" for a generic one."""
    key = _title_key(COURSE_PREFIX_PATTERN.sub("", title))
    if not set(key.split()) - GENERIC_ASSESSMENT_WORDS:
        return ""
    return key


def _rescheduled_assessment(draft: DraftTask, record: StateRecord) -> bool:
    """True when a dropped assessment and an added one in the same agenda are one item.

    "PERSONALITY QUIZ" on Friday becoming "We will quiz on Tuesday" shares no evidence
    wording, only the assessment's name. A specific name, the same task type, and the same
    agenda source make it a reschedule; the caller also requires a one-to-one pairing.
    """
    if draft.task_type not in ASSESSMENT_TYPES or record.source_key != draft.source_key:
        return False
    if record.task_type is None:
        if not ASSESSMENT_TITLE_PATTERN.search(record.title):
            return False
    elif record.task_type != draft.task_type:
        return False
    key = _specific_assessment_key(draft.title)
    return bool(key) and key == _specific_assessment_key(record.title) and not (
        _numbers_conflict(draft, record)
    )


def _draft_due(draft: DraftTask) -> str | None:
    return draft.due_date.isoformat() if draft.due_date else None


@dataclass(frozen=True)
class CarryoverMatch:
    record: StateRecord
    # True when identity is strong enough to follow a date change. A generic title such
    # as "VHL practice" recurs every week, so it only matches a task with the same date.
    reschedulable: bool


def carryover_matches(draft: DraftTask, records: list[StateRecord]) -> list[CarryoverMatch]:
    """Return records from another agenda (usually an earlier week) for the same item.

    Weekly agendas repeat upcoming work, often with a new date, and each week is its own
    source. A Canvas assignment link is decisive. Otherwise the title (ignoring wording
    that varies between extractions) and task type must match, item numbers must not
    conflict, and the evidence must be compatible unless the title itself carries an item
    number ("Unit 2 FRQ Exam"). A reschedule is recognized from a numbered title or from
    evidence that states a date both times and otherwise reads the same.
    """
    title = _title_key(draft.title)
    numbered = bool(identity_numbers(draft.title))
    matches: list[CarryoverMatch] = []
    for record in records:
        if draft.assignment_url and record.assignment_url:
            if draft.assignment_url == record.assignment_url:
                matches.append(CarryoverMatch(record, reschedulable=True))
            continue
        if not title or _title_key(record.title) != title:
            continue
        if record.task_type is not None and record.task_type != draft.task_type:
            continue
        if _numbers_conflict(draft, record):
            continue
        if numbered:
            matches.append(CarryoverMatch(record, reschedulable=True))
            continue
        if (
            _evidence_similarity(draft.source_text, record.source_text)
            < CARRYOVER_EVIDENCE_SIMILARITY
        ):
            continue
        restated_date = (
            has_calendar_date(draft.source_text)
            and has_calendar_date(record.source_text)
            and token_similarity(
                strip_date_references(draft.source_text),
                strip_date_references(record.source_text),
            )
            >= RESCHEDULED_EVIDENCE_SIMILARITY
        )
        matches.append(CarryoverMatch(record, reschedulable=restated_date))
    return matches


def _unique_match(
    draft: DraftTask,
    candidates: list[StateRecord],
) -> StateRecord | None:
    ranked = sorted(
        ((_score(draft, record), record.logical_id, record) for record in candidates),
        key=lambda item: (-item[0], item[1]),
    )
    if not ranked or ranked[0][0] < MATCH_THRESHOLD:
        return None
    runner_up = ranked[1][0] if len(ranked) > 1 else 0.0
    if ranked[0][0] - runner_up < MATCH_MARGIN:
        return None
    return ranked[0][2]


def resolve_logical_ids(
    drafts: list[DraftTask],
    records: list[StateRecord],
) -> dict[int, str]:
    """Map draft list indexes to durable IDs without using Gemini wording as identity."""

    available = {record.logical_id: record for record in records}
    resolved: dict[int, str] = {}
    drafts_by_anchor: dict[str, list[int]] = defaultdict(list)
    records_by_anchor: dict[str, list[StateRecord]] = defaultdict(list)
    for index, draft in enumerate(drafts):
        drafts_by_anchor[draft.source_anchor].append(index)
    for record in records:
        records_by_anchor[record.anchor].append(record)

    # Exact fingerprints preserve IDs when deterministic in-cell ordering changes.
    for anchor, indexes in drafts_by_anchor.items():
        candidates = records_by_anchor.get(anchor, [])
        for index in indexes:
            exact = [
                record
                for record in candidates
                if record.logical_id in available
                and record.fingerprint == drafts[index].fingerprint
            ]
            if len(exact) == 1:
                record = exact[0]
                resolved[index] = record.logical_id
                available.pop(record.logical_id, None)

    # Unique normalized-token matches handle reordered or lightly edited in-cell actions.
    for anchor, indexes in drafts_by_anchor.items():
        for index in indexes:
            if index in resolved:
                continue
            candidates = [
                record
                for record in records_by_anchor.get(anchor, [])
                if record.logical_id in available
            ]
            match = _unique_match(drafts[index], candidates)
            if match:
                resolved[index] = match.logical_id
                available.pop(match.logical_id, None)

    # Position is authoritative for a wholesale wording edit only when one unambiguous item
    # remains in the stable block. Multiple unmatched actions are never paired by position,
    # and neither is a replacement that shares nothing with the old item.
    for anchor, indexes in drafts_by_anchor.items():
        unresolved = [index for index in indexes if index not in resolved]
        candidates = [
            record
            for record in records_by_anchor.get(anchor, [])
            if record.logical_id in available
        ]
        if (
            len(unresolved) == 1
            and len(candidates) == 1
            and _plausibly_same_item(drafts[unresolved[0]], candidates[0])
        ):
            resolved[unresolved[0]] = candidates[0].logical_id
            available.pop(candidates[0].logical_id, None)

    # When one legacy assessment is split into dated sections, preserve its remote task
    # as the first section and allocate new IDs only for the remaining sections.
    assessment_words = re.compile(r"\b(?:quiz|test|exam)\b", re.IGNORECASE)
    for anchor, indexes in drafts_by_anchor.items():
        unresolved = [index for index in indexes if index not in resolved]
        candidates = [
            record
            for record in records_by_anchor.get(anchor, [])
            if record.logical_id in available
        ]
        if (
            len(unresolved) < 2
            or len(candidates) != 1
            or not assessment_words.search(candidates[0].title)
            or not all(
                drafts[index].task_type in {TaskType.QUIZ, TaskType.TEST}
                for index in unresolved
            )
        ):
            continue
        first_section = min(
            unresolved,
            key=lambda index: (
                drafts[index].due_date is None,
                drafts[index].due_date or drafts[index].ordinal,
                drafts[index].ordinal,
            ),
        )
        resolved[first_section] = candidates[0].logical_id
        available.pop(candidates[0].logical_id, None)

    # A unique high-confidence match in the same table column survives inserted table rows.
    records_by_family: dict[str, list[StateRecord]] = defaultdict(list)
    for record in available.values():
        family = _family(record.anchor)
        if family:
            records_by_family[family].append(record)
    for index, draft in enumerate(drafts):
        if index in resolved:
            continue
        family = _family(draft.source_anchor)
        if not family:
            continue
        candidates = [
            record
            for record in records_by_family.get(family, [])
            if record.logical_id in available
        ]
        match = _unique_match(draft, candidates)
        if match:
            resolved[index] = match.logical_id
            available.pop(match.logical_id, None)

    # Order-based anchors (Canvas) shift when a block is added above them, so a unique
    # high-confidence match anywhere in the same source keeps the item's identity.
    for index, draft in enumerate(drafts):
        if index in resolved:
            continue
        match = _unique_match(draft, list(available.values()))
        if match:
            resolved[index] = match.logical_id
            available.pop(match.logical_id, None)

    # A rewritten row ("work on unit 5 assignment 1" -> "unit 5 assignment 1 will be due on
    # Monday November 16") reads too differently to score, and its date changed too. Within
    # one agenda the same item is still recognized by the rule carry-over uses across weeks:
    # same title and task type, no conflicting item numbers, and compatible evidence unless
    # the title is numbered. Only a one-to-one pairing is accepted, and an item that recurs
    # (a generic title) must also keep its date.
    unresolved = [index for index in range(len(drafts)) if index not in resolved]
    pairs: dict[int, StateRecord] = {}
    for index in unresolved:
        draft = drafts[index]
        matches = [
            match.record
            for match in carryover_matches(draft, list(available.values()))
            if match.reschedulable or match.record.due_date == _draft_due(draft)
        ]
        if len(matches) == 1:
            pairs[index] = matches[0]
    claimed = Counter(record.logical_id for record in pairs.values())
    for index, record in pairs.items():
        if claimed[record.logical_id] == 1:
            resolved[index] = record.logical_id
            available.pop(record.logical_id, None)

    # A named assessment this agenda moved to another day ("PERSONALITY QUIZ" on Friday,
    # then "We will quiz on Tuesday") is the same task, updated rather than duplicated. Only
    # a one-to-one pairing of a dropped and an added assessment is accepted.
    assessment_pairs: dict[int, StateRecord] = {}
    for index in range(len(drafts)):
        if index in resolved:
            continue
        matches = [
            record
            for record in available.values()
            if _rescheduled_assessment(drafts[index], record)
        ]
        if len(matches) == 1:
            assessment_pairs[index] = matches[0]
    claimed = Counter(record.logical_id for record in assessment_pairs.values())
    for index, record in assessment_pairs.items():
        if claimed[record.logical_id] == 1:
            resolved[index] = record.logical_id
            available.pop(record.logical_id, None)

    # A newly inserted action can occupy an ordinal previously used by a matched
    # record later in the same block. Reserve every stored/resolved ID so the new
    # action cannot accidentally alias the existing remote task.
    reserved = {record.logical_id for record in records} | set(resolved.values())
    for index, draft in enumerate(drafts):
        if index in resolved:
            continue
        logical_id = _unreserved_initial_logical_id(draft, reserved)
        resolved[index] = logical_id
        reserved.add(logical_id)
    return resolved
