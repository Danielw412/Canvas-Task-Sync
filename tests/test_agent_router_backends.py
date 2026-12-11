"""Claude and Codex turns as plain HTTP requests to the token proxy router.

The HTTP layer is faked with an injected session, except in the tests marked as using a
real socket, which run a local stand-in router. No test reaches a real router: a live turn
would spend plan usage.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
import requests

from canvas_task_sync.agent_backends import (
    AgentExtractionError,
    AgentTurnSpec,
    ClaudeAgentBackend,
    CodexAgentBackend,
    agent_output_schema,
    create_agent_backend,
)
from canvas_task_sync.agent_router_backends import (
    _ROUTER_SLOTS,
    ANTHROPIC_VERSION,
    CLAUDE_MAX_TOKENS,
    RouterClaudeBackend,
    RouterCodexBackend,
    router_session,
    sse_events,
)
from canvas_task_sync.agent_status import AgentRouter
from canvas_task_sync.agent_tools import AgentTool, AgentToolset, ToolRefusal
from canvas_task_sync.configuration import ResolvedExtractionAgent

KEY = "router-secret-key"
ROUTER = AgentRouter(url="http://127.0.0.1:8317", key=KEY)

CANDIDATE = {
    "source_anchor": "a1",
    "source_text": "Read chapter 3",
    "row_label": None,
    "classification": "homework",
    "task_type": "assignment",
    "action_kind": "complete",
    "title": "Read chapter 3",
    "details": "Read chapter 3.",
    "due_relation": "next_class",
    "explicit_due_date": None,
    "due_offset_days": None,
    "due_offset_unit": None,
    "confidence": "high",
    "warnings": [],
}
REPLY = json.dumps({"tasks": [CANDIDATE]})
VERDICT_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["status"],
    "properties": {"status": {"type": "string"}},
}


# --- A fake HTTP layer ---------------------------------------------------------------------


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(
        f"event: {event.get('type', 'message')}\ndata: {json.dumps(event)}\n\n".encode()
        for event in events
    )


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        events: list[dict[str, Any]] | None = None,
        body: bytes | None = None,
        content_type: str | None = None,
        hang: bool = False,
    ) -> None:
        self.status_code = status
        if events is not None:
            payload = _sse(events)
            content_type = content_type or "text/event-stream; charset=utf-8"
        else:
            payload = body or b""
            content_type = content_type or "application/json"
        self.headers = {"content-type": content_type}
        self._payload = payload
        self._hang = hang
        self.released = threading.Event()
        self.closed = False

    def iter_content(self, chunk_size: int | None = None):
        # Odd-sized pieces, so events and lines arrive split across chunks.
        for start in range(0, len(self._payload), 7):
            yield self._payload[start : start + 7]
        if self._hang:
            self.released.wait(10)
            raise requests.ConnectionError("connection closed")

    def close(self) -> None:
        self.closed = True
        self.released.set()


class FakeSession:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.posts: list[dict[str, Any]] = []
        self.closed = False

    def post(self, url: str, **kwargs: Any) -> Any:
        self.posts.append({"url": url, **kwargs, "json": json.loads(kwargs["data"])})
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def _backend(cls, responses, *, effort="high", model=None, **kwargs):
    session = FakeSession(responses)
    backend = cls(
        model or ("claude-sonnet-5-5" if cls is RouterClaudeBackend else "gpt-6-luna"),
        effort,
        router=ROUTER,
        session_factory=lambda: session,
        poll_seconds=0.05,
        **kwargs,
    )
    return backend, session


def _claude_events(
    blocks: list[dict[str, Any]], stop_reason: str = "end_turn", **delta: Any
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-5-5",
                "content": [],
                "stop_reason": None,
            },
        },
        {"type": "ping"},
    ]
    for index, block in enumerate(blocks):
        kind = block["type"]
        if kind == "text":
            start, deltas = (
                {"type": "text", "text": ""},
                [
                    {"type": "text_delta", "text": block["text"][:5]},
                    {"type": "text_delta", "text": block["text"][5:]},
                ],
            )
        elif kind == "thinking":
            start, deltas = (
                {"type": "thinking", "thinking": "", "signature": ""},
                [
                    {"type": "thinking_delta", "thinking": block["thinking"]},
                    {"type": "signature_delta", "signature": block["signature"]},
                ],
            )
        else:
            arguments = json.dumps(block["input"])
            start = {"type": "tool_use", "id": block["id"], "name": block["name"], "input": {}}
            deltas = [
                {"type": "input_json_delta", "partial_json": arguments[:4]},
                {"type": "input_json_delta", "partial_json": arguments[4:]},
            ]
        events.append({"type": "content_block_start", "index": index, "content_block": start})
        events.extend(
            {"type": "content_block_delta", "index": index, "delta": item} for item in deltas
        )
        events.append({"type": "content_block_stop", "index": index})
    events.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None, **delta},
            "usage": {"output_tokens": 12},
        }
    )
    events.append({"type": "message_stop"})
    return events


def _codex_events(output: list[dict[str, Any]], *, final_output: bool = False):
    events: list[dict[str, Any]] = [
        {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}}
    ]
    for index, item in enumerate(output):
        events.append({"type": "response.output_item.added", "output_index": index, "item": item})
        events.append({"type": "response.output_item.done", "output_index": index, "item": item})
    events.append(
        {
            "type": "response.completed",
            "response": {
                "id": "resp_1",
                "status": "completed",
                "output": output if final_output else [],
            },
        }
    )
    return events


def _codex_message(text: str) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": text, "annotations": []}],
    }


def _toolset(max_calls: int = 24) -> AgentToolset:
    def read_page(arguments: dict[str, Any]) -> str:
        return f"page {arguments.get('id')}"

    def refuse(arguments: dict[str, Any]) -> str:
        raise ToolRefusal("That link was not shown to you.")

    return AgentToolset(
        tools=[
            AgentTool(
                "read_page",
                "Read one page.",
                {"type": "object", "properties": {"id": {"type": "string"}}},
                read_page,
            ),
            AgentTool(
                "follow_link",
                "Follow a link.",
                {"type": "object", "properties": {"url": {"type": "string"}}},
                refuse,
            ),
        ],
        max_calls=max_calls,
    )


def _turn(toolset: AgentToolset | None, max_turns: int | None = 5) -> AgentTurnSpec:
    return AgentTurnSpec(
        system_prompt="Verify the agenda.",
        output_schema=VERDICT_SCHEMA,
        toolset=toolset,
        max_turns=max_turns,
    )


def _generate(backend, images=None):
    return backend.generate(
        prompt="Extract the agenda.", image_bytes=None, image_mime_type=None, images=images
    )


# --- Request shapes and parsed results -----------------------------------------------------


def test_claude_extraction_request_and_reply():
    backend, session = _backend(
        RouterClaudeBackend,
        [
            FakeResponse(
                events=_claude_events(
                    [
                        {"type": "thinking", "thinking": "", "signature": "sig"},
                        {"type": "text", "text": REPLY},
                    ]
                )
            )
        ],
    )
    candidates = _generate(backend)
    assert [item.title for item in candidates] == ["Read chapter 3"]
    assert backend.used_model == "claude-sonnet-5-5"
    (post,) = session.posts
    assert post["url"] == "http://127.0.0.1:8317/v1/messages"
    assert post["headers"]["anthropic-version"] == ANTHROPIC_VERSION
    assert post["stream"] is True and post["allow_redirects"] is False
    body = post["json"]
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == CLAUDE_MAX_TOKENS
    assert body["stream"] is True
    assert body["system"].startswith("You are Canvas Task Sync's agenda extractor.")
    assert body["output_config"] == {
        "effort": "high",
        "format": {"type": "json_schema", "schema": agent_output_schema()},
    }
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "Extract the agenda."}]}
    ]
    # Adaptive thinking is the default; a budget or forced tool choice is a 400.
    assert "thinking" not in body and "tools" not in body and "tool_choice" not in body
    assert session.closed


def test_claude_without_an_effort_sends_none():
    backend, session = _backend(
        RouterClaudeBackend,
        [FakeResponse(events=_claude_events([{"type": "text", "text": REPLY}]))],
        effort=None,
        model="claude-haiku-4-5-20251001",
    )
    _generate(backend)
    assert session.posts[0]["json"]["output_config"] == {
        "format": {"type": "json_schema", "schema": agent_output_schema()}
    }


def test_codex_extraction_request_and_reply():
    backend, session = _backend(
        RouterCodexBackend,
        [
            FakeResponse(
                events=_codex_events(
                    [
                        {
                            "id": "rs_1",
                            "type": "reasoning",
                            "summary": [],
                            "encrypted_content": "opaque",
                        },
                        _codex_message(REPLY),
                    ]
                )
            )
        ],
    )
    candidates = _generate(backend)
    assert [item.title for item in candidates] == ["Read chapter 3"]
    (post,) = session.posts
    assert post["url"] == "http://127.0.0.1:8317/v1/responses"
    body = post["json"]
    assert body["model"] == "gpt-6-luna"
    assert body["instructions"].startswith("You are Canvas Task Sync's agenda extractor.")
    assert body["input"] == [
        {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "Extract the agenda."}],
        }
    ]
    assert body["text"] == {
        "format": {
            "type": "json_schema",
            "name": "structured_reply",
            "schema": agent_output_schema(),
            "strict": True,
        }
    }
    assert body["reasoning"] == {"effort": "high"}
    assert body["store"] is False and body["stream"] is True
    assert body["include"] == ["reasoning.encrypted_content"]
    assert "tools" not in body


def test_codex_reads_the_completed_output_when_no_item_events_came():
    events = [
        {
            "type": "response.completed",
            "response": {"status": "completed", "output": [_codex_message(REPLY)]},
        }
    ]
    backend, _session = _backend(RouterCodexBackend, [FakeResponse(events=events)], effort=None)
    assert len(_generate(backend)) == 1


def test_a_router_that_ignores_streaming_still_works():
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": REPLY}],
        "stop_reason": "end_turn",
    }
    backend, _session = _backend(
        RouterClaudeBackend, [FakeResponse(body=json.dumps(message).encode())]
    )
    assert len(_generate(backend)) == 1


# --- Tool loops ----------------------------------------------------------------------------


def test_claude_tool_loop_feeds_results_back_and_keeps_thinking():
    toolset = _toolset()
    first = [
        {"type": "thinking", "thinking": "Look at home.", "signature": "sig-1"},
        {"type": "tool_use", "id": "toolu_1", "name": "read_page", "input": {"id": "home"}},
        {"type": "tool_use", "id": "toolu_2", "name": "follow_link", "input": {"url": "x"}},
    ]
    backend, session = _backend(
        RouterClaudeBackend,
        [
            FakeResponse(events=_claude_events(first, "tool_use")),
            FakeResponse(events=_claude_events([{"type": "text", "text": '{"status": "ok"}'}])),
        ],
    )
    verdict = backend.run_structured("Check.", _turn(toolset), lambda payload: payload)
    assert verdict == {"status": "ok"}
    assert toolset.calls == ["read_page", "follow_link"]
    first_body, second_body = (post["json"] for post in session.posts)
    assert first_body["tools"] == [
        {
            "name": "read_page",
            "description": "Read one page.",
            "input_schema": {"type": "object", "properties": {"id": {"type": "string"}}},
        },
        {
            "name": "follow_link",
            "description": "Follow a link.",
            "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}},
        },
    ]
    assert first_body["system"] == "Verify the agenda."
    assert first_body["output_config"]["format"]["schema"] == VERDICT_SCHEMA
    user, assistant, results = second_body["messages"]
    assert user == first_body["messages"][0]
    # The assistant's blocks go back unchanged, the thinking signature included.
    assert assistant == {"role": "assistant", "content": first}
    assert results == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "page home"},
            {
                "type": "tool_result",
                "tool_use_id": "toolu_2",
                "content": "That link was not shown to you.",
                "is_error": True,
            },
        ],
    }
    assert second_body["tools"] == first_body["tools"]


def test_codex_tool_loop_replays_items_and_returns_outputs():
    toolset = _toolset()
    reasoning = {"id": "rs_1", "type": "reasoning", "summary": [], "encrypted_content": "opaque"}
    calls = [
        {
            "id": "fc_1",
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_page",
            "arguments": '{"id": "home"}',
            "status": "completed",
        },
        {
            "id": "fc_2",
            "type": "function_call",
            "call_id": "call_2",
            "name": "follow_link",
            "arguments": '{"url": "x"}',
            "status": "completed",
        },
    ]
    backend, session = _backend(
        RouterCodexBackend,
        [
            FakeResponse(events=_codex_events([reasoning, *calls])),
            FakeResponse(events=_codex_events([_codex_message('{"status": "ok"}')])),
        ],
    )
    verdict = backend.run_structured("Check.", _turn(toolset), lambda payload: payload)
    assert verdict == {"status": "ok"}
    first_body, second_body = (post["json"] for post in session.posts)
    assert first_body["tools"][0] == {
        "type": "function",
        "name": "read_page",
        "description": "Read one page.",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}},
        "strict": False,
    }
    assert first_body["instructions"] == "Verify the agenda."
    assert second_body["input"] == [
        first_body["input"][0],
        {"type": "reasoning", "summary": [], "encrypted_content": "opaque"},
        *({key: value for key, value in call.items() if key != "id"} for call in calls),
        {"type": "function_call_output", "call_id": "call_1", "output": "page home"},
        {
            "type": "function_call_output",
            "call_id": "call_2",
            "output": "Error: That link was not shown to you.",
        },
    ]


@pytest.mark.parametrize("cls", [RouterClaudeBackend, RouterCodexBackend])
def test_the_tool_loop_stops_at_max_turns_without_a_retry(cls):
    toolset = _toolset()
    if cls is RouterClaudeBackend:
        call = {"type": "tool_use", "id": "toolu_1", "name": "read_page", "input": {"id": "a"}}
        response = FakeResponse(events=_claude_events([call], "tool_use"))
    else:
        call = {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_page",
            "arguments": '{"id": "a"}',
        }
        response = FakeResponse(events=_codex_events([call]))
    backend, session = _backend(cls, [response, response])
    with pytest.raises(AgentExtractionError, match="turn limit") as raised:
        backend.run_structured("Check.", _turn(toolset, max_turns=1), lambda payload: payload)
    assert raised.value.retryable is False
    assert len(session.posts) == 1 and toolset.calls == []


def test_a_spent_tool_budget_reaches_the_model_as_an_error():
    toolset = _toolset(max_calls=1)
    calls = [
        {"type": "tool_use", "id": "toolu_1", "name": "read_page", "input": {"id": "a"}},
        {"type": "tool_use", "id": "toolu_2", "name": "read_page", "input": {"id": "b"}},
    ]
    backend, session = _backend(
        RouterClaudeBackend,
        [
            FakeResponse(events=_claude_events(calls, "tool_use")),
            FakeResponse(events=_claude_events([{"type": "text", "text": '{"status": "ok"}'}])),
        ],
    )
    backend.run_structured("Check.", _turn(toolset), lambda payload: payload)
    results = session.posts[1]["json"]["messages"][2]["content"]
    assert results[0] == {"type": "tool_result", "tool_use_id": "toolu_1", "content": "page a"}
    assert results[1]["is_error"] is True and "budget" in results[1]["content"]


def test_a_tool_call_on_a_turn_without_tools_is_a_retryable_error():
    call = {"type": "tool_use", "id": "toolu_1", "name": "read_page", "input": {}}
    backend, _session = _backend(
        RouterClaudeBackend,
        [FakeResponse(events=_claude_events([call], "tool_use"))] * 2,
    )
    with pytest.raises(AgentExtractionError, match="does not offer"):
        _generate(backend)
    assert len(backend.failure_reasons) == 2


# --- Images --------------------------------------------------------------------------------


def _image(id: str, order: int, mime_type: str, data: bytes):
    import hashlib

    from canvas_task_sync.models import SourceImage

    return SourceImage(
        id=id, order=order, mime_type=mime_type, data=data, sha256=hashlib.sha256(data).hexdigest()
    )


def _images():
    return [_image("b", 1, "image/png", b"second"), _image("a", 0, "image/jpeg", b"first")]


def test_images_reach_claude_as_base64_blocks_in_order():
    backend, session = _backend(
        RouterClaudeBackend,
        [FakeResponse(events=_claude_events([{"type": "text", "text": REPLY}]))],
    )
    _generate(backend, images=_images())
    content = session.posts[0]["json"]["messages"][0]["content"]
    assert content[1:] == [
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg", "data": "Zmlyc3Q="},
        },
        {
            "type": "image",
            "source": {"type": "base64", "media_type": "image/png", "data": "c2Vjb25k"},
        },
    ]


def test_claude_refuses_an_oversized_image_before_sending_anything():
    backend, session = _backend(RouterClaudeBackend, [])
    big = _image("a", 0, "image/png", b"x" * (6 * 1024 * 1024))
    with pytest.raises(AgentExtractionError, match="up to 5 MB") as raised:
        _generate(backend, images=[big])
    assert raised.value.retryable is False and session.posts == []


def test_images_reach_codex_as_data_urls():
    backend, session = _backend(
        RouterCodexBackend, [FakeResponse(events=_codex_events([_codex_message(REPLY)]))]
    )
    _generate(backend, images=_images())
    content = session.posts[0]["json"]["input"][0]["content"]
    assert content[1:] == [
        {"type": "input_image", "image_url": "data:image/jpeg;base64,Zmlyc3Q="},
        {"type": "input_image", "image_url": "data:image/png;base64,c2Vjb25k"},
    ]


# --- Failures ------------------------------------------------------------------------------


def _error_body(message: str, kind: str = "error") -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()


@pytest.mark.parametrize("cls", [RouterClaudeBackend, RouterCodexBackend])
@pytest.mark.parametrize(
    ("response", "match", "retryable"),
    [
        (FakeResponse(401, body=_error_body("bad key")), "rejected CANVAS_TASK_SYNC", False),
        (FakeResponse(403, body=_error_body("forbidden")), "rejected CANVAS_TASK_SYNC", False),
        (FakeResponse(429, body=_error_body("slow down")), "usage limit", False),
        (FakeResponse(400, body=_error_body("You hit your usage limit")), "usage limit", False),
        (FakeResponse(400, body=_error_body("bad schema")), "rejected the", False),
        (FakeResponse(404, body=b"no such model"), "rejected the", False),
        (FakeResponse(302, body=b""), "redirect", False),
        (FakeResponse(500, body=_error_body("boom")), "HTTP 500", True),
        (FakeResponse(503, body=b"<html>down</html>"), "HTTP 503", True),
        (FakeResponse(529, body=_error_body("Overloaded", "overloaded_error")), "HTTP 529", True),
        (requests.ConnectionError("refused"), "could not be reached", True),
        (requests.ReadTimeout("slow"), "could not be reached", True),
        (FakeResponse(200, body=b"not json"), "not valid JSON", True),
        (
            FakeResponse(200, body=b"data: {not json\n\n", content_type="text/event-stream"),
            "malformed event",
            True,
        ),
        (FakeResponse(200, events=[{"type": "ping"}]), "ended before", True),
    ],
)
def test_failures_are_classified(cls, response, match, retryable):
    backend, _session = _backend(cls, [response])
    with pytest.raises(AgentExtractionError, match=match) as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is retryable


def test_the_key_never_reaches_an_error_message():
    body = json.dumps({"error": {"message": f"key {KEY} is over its usage limit"}}).encode()
    backend, _session = _backend(RouterClaudeBackend, [FakeResponse(400, body=body)])
    with pytest.raises(AgentExtractionError) as raised:
        backend._run_turn("Extract.", [])
    assert KEY not in str(raised.value) and "[router key]" in str(raised.value)


@pytest.mark.parametrize(
    ("error", "match", "retryable"),
    [
        ({"type": "overloaded_error", "message": "Overloaded"}, "failed through", True),
        ({"type": "api_error", "message": "Internal"}, "failed through", True),
        ({"type": "rate_limit_error", "message": "Limit"}, "usage limit", False),
        ({"type": "authentication_error", "message": "no"}, "rejected CANVAS", False),
        ({"type": "invalid_request_error", "message": "bad"}, "rejected the Claude", False),
    ],
)
def test_claude_errors_inside_a_stream(error, match, retryable):
    events = _claude_events([{"type": "text", "text": "{"}])[:3] + [
        {"type": "error", "error": error}
    ]
    backend, _session = _backend(RouterClaudeBackend, [FakeResponse(events=events)])
    with pytest.raises(AgentExtractionError, match=match) as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is retryable


@pytest.mark.parametrize(
    ("stop", "details", "match", "retryable"),
    [
        ("refusal", {"type": "refusal", "category": "cyber"}, "declined.*cyber", False),
        ("max_tokens", None, "output limit", False),
        ("pause_turn", None, "unexpectedly", True),
    ],
)
def test_claude_stop_reasons(stop, details, match, retryable):
    events = _claude_events([{"type": "text", "text": "{"}], stop, stop_details=details)
    backend, _session = _backend(RouterClaudeBackend, [FakeResponse(events=events)])
    with pytest.raises(AgentExtractionError, match=match) as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is retryable


@pytest.mark.parametrize(
    ("event", "match", "retryable"),
    [
        (
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "usage_limit_reached", "message": "Try later"},
                },
            },
            "Codex usage limit",
            False,
        ),
        (
            {
                "type": "response.failed",
                "response": {
                    "status": "failed",
                    "error": {"code": "server_error", "message": "oops"},
                },
            },
            "failed through",
            True,
        ),
        (
            {
                "type": "response.incomplete",
                "response": {
                    "status": "incomplete",
                    "incomplete_details": {"reason": "max_output_tokens"},
                },
            },
            "max_output_tokens",
            False,
        ),
        ({"type": "error", "code": "rate_limit_exceeded", "message": "Slow"}, "usage", False),
    ],
)
def test_codex_failures_inside_a_stream(event, match, retryable):
    backend, _session = _backend(RouterCodexBackend, [FakeResponse(events=[event])])
    with pytest.raises(AgentExtractionError, match=match) as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is retryable


def test_codex_refusal_and_bad_json_replies():
    refusal = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "refusal", "refusal": "I can't help with that."}],
    }
    backend, _session = _backend(
        RouterCodexBackend,
        [
            FakeResponse(events=_codex_events([refusal])),
            FakeResponse(events=_codex_events([_codex_message("not json")])),
        ],
    )
    with pytest.raises(AgentExtractionError, match="declined") as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is False
    with pytest.raises(AgentExtractionError, match="not valid JSON") as raised:
        backend._run_turn("Extract.", [])
    assert raised.value.retryable is True


def test_a_transient_failure_is_retried_once_on_a_fresh_request():
    backend, session = _backend(
        RouterClaudeBackend,
        [
            FakeResponse(500, body=_error_body("boom")),
            FakeResponse(events=_claude_events([{"type": "text", "text": REPLY}])),
        ],
    )
    assert len(_generate(backend)) == 1
    assert len(session.posts) == 2 and "retried once" in backend.fallback_reasons[0]


# --- Cancellation and the deadline ---------------------------------------------------------


def test_a_cancelled_run_stops_mid_stream():
    response = FakeResponse(events=_claude_events([{"type": "text", "text": "{"}])[:3], hang=True)
    backend, _session = _backend(RouterClaudeBackend, [response])
    started = time.monotonic()
    backend.cancelled = lambda: time.monotonic() - started > 0.2
    with pytest.raises(AgentExtractionError, match="cancelled") as raised:
        _generate(backend)
    assert time.monotonic() - started < 1.5
    assert raised.value.retryable is False
    assert response.released.wait(2) and response.closed


def test_a_turn_that_runs_past_its_timeout_stops():
    response = FakeResponse(events=[], hang=True)
    backend, _session = _backend(RouterCodexBackend, [response], timeout_seconds=0.2)
    started = time.monotonic()
    with pytest.raises(AgentExtractionError, match="did not finish within 0.2 seconds"):
        backend._run_turn("Extract.", [])
    assert time.monotonic() - started < 1.5
    assert response.released.wait(2)


def test_sse_parsing_handles_split_lines_comments_and_crlf():
    raw = (
        b': keep-alive\r\n\r\nevent: a\r\ndata: {"type": "a",\r\ndata:  "n": 1}\r\n\r\n'
        b"data: [DONE]\n\n"
    )
    chunks = [raw[index : index + 3] for index in range(0, len(raw), 3)]
    assert list(sse_events(chunks)) == [{"type": "a", "n": 1}]


# --- A real socket -------------------------------------------------------------------------


@pytest.fixture
def local_router():
    """A stand-in router: one streamed Claude reply, or a stream that never finishes."""
    state: dict[str, Any] = {"requests": [], "hang": False}
    release = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            state["requests"].append(
                {
                    "path": self.path,
                    "headers": dict(self.headers),
                    "body": self.rfile.read(length),
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            if state["hang"]:
                self.wfile.write(_sse(_claude_events([])[:1]))
                self.wfile.flush()
                release.wait(10)
                return
            self.wfile.write(_sse(_claude_events([{"type": "text", "text": REPLY}])))

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state, f"http://127.0.0.1:{server.server_address[1]}"
    release.set()
    server.shutdown()
    server.server_close()


def test_the_key_goes_only_to_the_router_in_the_authorization_header(local_router, monkeypatch):
    state, url = local_router
    # An environment proxy would see the key; the session must ignore it.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "pay-per-token")
    backend = RouterClaudeBackend(
        "claude-sonnet-5-5", "low", router=AgentRouter(url=url, key=KEY), poll_seconds=0.05
    )
    assert len(_generate(backend)) == 1
    (request,) = state["requests"]
    assert request["path"] == "/v1/messages"
    headers = {name.casefold(): value for name, value in request["headers"].items()}
    assert headers["authorization"] == f"Bearer {KEY}"
    assert "x-api-key" not in headers
    assert [name for name, value in headers.items() if KEY in value] == ["authorization"]
    assert KEY.encode() not in request["body"] and b"pay-per-token" not in request["body"]


def test_cancelling_closes_a_real_connection_quickly(local_router):
    state, url = local_router
    state["hang"] = True
    backend = RouterClaudeBackend(
        "claude-sonnet-5-5", "low", router=AgentRouter(url=url, key=KEY), poll_seconds=0.05
    )
    started = time.monotonic()
    backend.cancelled = lambda: time.monotonic() - started > 0.3
    with pytest.raises(AgentExtractionError, match="cancelled"):
        _generate(backend)
    assert time.monotonic() - started < 1.5


def test_the_router_session_takes_nothing_from_the_environment():
    session = router_session()
    assert session.trust_env is False and session.proxies == {}
    assert session.max_redirects == 0
    session.close()


# --- Selection -----------------------------------------------------------------------------


def _agent(provider: str) -> ResolvedExtractionAgent:
    model = "claude-sonnet-5-5" if provider == "claude" else "gpt-6-luna"
    return ResolvedExtractionAgent(provider=provider, models=[model], effort="high")


@pytest.fixture
def no_router(monkeypatch):
    monkeypatch.delenv("CANVAS_TASK_SYNC_AGENT_ROUTER_URL", raising=False)
    monkeypatch.delenv("CANVAS_TASK_SYNC_AGENT_ROUTER_KEY", raising=False)
    monkeypatch.delenv("CANVAS_TASK_SYNC_AGENT_TRANSPORT", raising=False)
    return monkeypatch


def test_without_a_router_the_sdk_backends_are_used(no_router):
    assert type(create_agent_backend(_agent("claude"))) is ClaudeAgentBackend
    assert type(create_agent_backend(_agent("codex"))) is CodexAgentBackend


def test_with_a_router_turns_go_over_http(no_router):
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_URL", "http://127.0.0.1:8317")
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_KEY", KEY)
    claude = create_agent_backend(_agent("claude"))
    codex = create_agent_backend(_agent("codex"))
    assert type(claude) is RouterClaudeBackend and type(codex) is RouterCodexBackend
    assert claude.router == ROUTER and claude.effort == "high"
    # No CLI process per turn, so a wider slot pool than the SDK's memory-bound one.
    assert claude._slots is _ROUTER_SLOTS and _ROUTER_SLOTS._initial_value >= 6


def test_the_sdk_transport_overrides_a_configured_router(no_router):
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_URL", "http://127.0.0.1:8317")
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_KEY", KEY)
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_TRANSPORT", " SDK ")
    assert type(create_agent_backend(_agent("claude"))) is ClaudeAgentBackend
    assert type(create_agent_backend(_agent("codex"))) is CodexAgentBackend
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_TRANSPORT", "carrier-pigeon")
    with pytest.raises(ValueError, match="CANVAS_TASK_SYNC_AGENT_TRANSPORT"):
        create_agent_backend(_agent("claude"))


def test_unusable_router_settings_still_fail_at_the_turn(no_router):
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_URL", "http://router.example.com")
    no_router.setenv("CANVAS_TASK_SYNC_AGENT_ROUTER_KEY", KEY)
    backend = create_agent_backend(_agent("claude"))
    assert type(backend) is ClaudeAgentBackend
    with pytest.raises(AgentExtractionError, match="https"):
        backend.options("/tmp/run", print)
