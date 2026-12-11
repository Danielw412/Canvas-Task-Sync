"""Claude and Codex turns as plain HTTP requests to the token proxy router.

When a router is configured (``agent_router``), a turn does not need either agent's CLI:
the router already speaks the Anthropic Messages API (``/v1/messages``) and the OpenAI
Responses API (``/v1/responses``) for the subscription accounts it holds. These backends
send the same turn the SDK backends send (the same prompt, images, system prompt, strict
output schema, and effort) as streamed requests, so no Claude Code or Codex process of a
few hundred megabytes starts for it.

A turn's tools are the ``AgentToolset`` its ``AgentTurnSpec`` carries and nothing else.
The tool loop runs here, in this process: each call goes through ``toolset.call`` one at a
time, the results of one reply go back together, and ``max_turns`` bounds the requests.

Only ``requests`` is used, on a fresh session per turn that ignores the environment's
proxies and credentials. The router key goes only to the router, only in the
``Authorization`` header, and never into an error message. The streamed response is read
on its own thread, so a cancelled or timed-out turn stops waiting within a poll interval
and shuts the connection, which tells the router to stop as well.
"""

from __future__ import annotations

import base64
import contextlib
import json
import queue
import socket
import threading
from collections.abc import Callable, Iterable, Iterator
from time import monotonic
from typing import Any

from canvas_task_sync.agent_backends import (
    _POLL_SECONDS,
    AGENT_TURN_TIMEOUT_SECONDS,
    CLAUDE_IMAGE_LIMIT_BYTES,
    AgentBackend,
    AgentExtractionError,
    AgentTurnSpec,
    _configured_router,
    extraction_turn,
)
from canvas_task_sync.agent_status import ROUTER_KEY_ENV, AgentRouter, agent_concurrency

ANTHROPIC_VERSION = "2023-06-01"
# Thinking counts toward it; a streamed request may ask for this much.
CLAUDE_MAX_TOKENS = 64_000
# The bound on a tool loop whose turn names none; the verifier's turn sets its own.
DEFAULT_MAX_TURNS = 40
CODEX_FORMAT_NAME = "structured_reply"
_CONNECT_TIMEOUT_SECONDS = 15.0
# How much of a failed response's body is read for its error message.
_ERROR_BODY_LIMIT = 64 * 1024
_DETAIL_LIMIT = 300
_USER_AGENT = "canvas-task-sync"

# These turns hold an open connection, not a CLI process, so the bound is the router's
# capacity rather than this machine's memory.
_ROUTER_SLOTS = threading.BoundedSemaphore(max(agent_concurrency(), 6))

_USAGE_WORDS = ("usage limit", "usage_limit", "rate limit", "rate_limit", "quota")
_KEY_REJECTED = f"The token router rejected {ROUTER_KEY_ENV}"


def router_session() -> Any:
    """A session that takes nothing from the environment: no proxy, netrc, or other auth."""
    import requests

    session = requests.Session()
    session.trust_env = False
    session.proxies = {}
    session.max_redirects = 0
    return session


# --- Server-sent events --------------------------------------------------------------------


def _lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    buffer = b""
    for chunk in chunks:
        if not chunk:
            continue
        buffer += chunk
        *complete, buffer = buffer.split(b"\n")
        for line in complete:
            yield line.removesuffix(b"\r")
    if buffer:
        yield buffer.removesuffix(b"\r")


def sse_events(chunks: Iterable[bytes]) -> Iterator[dict[str, Any]]:
    """Each event's JSON ``data``. Both APIs name the event inside it as ``type``."""
    data: list[str] = []

    def dispatch() -> dict[str, Any] | None:
        payload = "\n".join(data)
        data.clear()
        if not payload or payload == "[DONE]":
            return None
        try:
            event = json.loads(payload)
        except ValueError as error:
            raise AgentExtractionError(
                "The token router sent a malformed event.", retryable=True
            ) from error
        if not isinstance(event, dict):
            raise AgentExtractionError("The token router sent a malformed event.", retryable=True)
        return event

    for raw in _lines(chunks):
        line = raw.decode("utf-8", errors="replace")
        if not line:
            if data and (event := dispatch()) is not None:
                yield event
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if field == "data":
            data.append(value.removeprefix(" "))
    if data and (event := dispatch()) is not None:
        yield event


class _Stream:
    """One streamed POST, read on its own thread.

    The turn's thread only waits on a queue, so it can stop waiting at any time. Closing
    shuts the socket, which ends the reader and tells the router the client is gone.
    """

    def __init__(
        self,
        session: Any,
        url: str,
        headers: dict[str, str],
        body: bytes,
        read_timeout: float,
    ) -> None:
        self.items: queue.Queue[tuple[str, Any, Any]] = queue.Queue()
        self._lock = threading.Lock()
        self._response: Any = None
        self._closed = False
        self._thread = threading.Thread(
            target=self._read,
            args=(session, url, headers, body, read_timeout),
            name="agent-router-stream",
            daemon=True,
        )
        self._thread.start()

    def _read(
        self,
        session: Any,
        url: str,
        headers: dict[str, str],
        body: bytes,
        read_timeout: float,
    ) -> None:
        response = None
        try:
            response = session.post(
                url,
                data=body,
                headers=headers,
                stream=True,
                timeout=(_CONNECT_TIMEOUT_SECONDS, read_timeout),
                allow_redirects=False,
            )
            with self._lock:
                if self._closed:
                    return
                self._response = response
            content_type = str(response.headers.get("content-type") or "").casefold()
            if response.status_code != 200 or "text/event-stream" not in content_type:
                limit = _ERROR_BODY_LIMIT if response.status_code != 200 else None
                self.items.put(("body", response.status_code, _read_body(response, limit)))
                return
            for event in sse_events(response.iter_content(chunk_size=None)):
                if self._closed:
                    return
                self.items.put(("event", event, None))
            self.items.put(("end", None, None))
        except BaseException as error:  # Handed to the turn's thread, which decides.
            self.items.put(("error", error, None))
        finally:
            if response is not None:
                with contextlib.suppress(Exception):
                    response.close()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            response = self._response
        if response is not None:
            # Off this thread: if the socket cannot be reached, closing waits for the read.
            threading.Thread(target=_shut, args=(response,), daemon=True).start()


def _read_body(response: Any, limit: int | None) -> bytes:
    body = bytearray()
    for chunk in response.iter_content(chunk_size=8192):
        body.extend(chunk)
        if limit is not None and len(body) >= limit:
            break
    return bytes(body)


def _response_socket(response: Any) -> socket.socket | None:
    raw = getattr(response, "raw", None)
    connection = getattr(raw, "connection", None)
    sock = getattr(connection, "sock", None)
    if not isinstance(sock, socket.socket):
        # A response that closes its connection holds the only reference to the socket:
        # http.client's response, its buffered reader, and the SocketIO under that.
        reader = getattr(getattr(raw, "_fp", None), "fp", None)
        sock = getattr(getattr(reader, "raw", None), "_sock", None)
    return sock if isinstance(sock, socket.socket) else None


def _shut(response: Any) -> None:
    # Closing does not wake a thread blocked reading the socket (and waits for its read to
    # finish); shutting the socket down does both at once.
    sock = _response_socket(response)
    if sock is not None:
        with contextlib.suppress(OSError):
            sock.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(Exception):
        response.close()


# --- Failures ------------------------------------------------------------------------------


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "[router key]") if key else text


def _error_detail(body: bytes, key: str) -> str:
    text = body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        error = parsed.get("error", parsed)
        if isinstance(error, dict):
            error = error.get("message") or error.get("type") or error.get("code") or ""
        text = str(error)
    line = next((item.strip() for item in text.splitlines() if item.strip()), "")
    return _scrub(line, key)[:_DETAIL_LIMIT]


def _usage_limited(text: str) -> bool:
    folded = text.casefold()
    return any(word in folded for word in _USAGE_WORDS)


def _suffix(detail: str) -> str:
    return f": {detail}" if detail else "."


# --- The shared turn -----------------------------------------------------------------------


class _RouterBackend(AgentBackend):
    """What both router agents share: the router, a session per turn, and the event wait."""

    path = ""
    usage_limit_text = ""

    def __init__(
        self,
        model: str,
        effort: str | None,
        *,
        router: AgentRouter | None = None,
        session_factory: Callable[[], Any] | None = None,
        timeout_seconds: float = AGENT_TURN_TIMEOUT_SECONDS,
        slots: threading.BoundedSemaphore | None = None,
        poll_seconds: float = _POLL_SECONDS,
    ) -> None:
        super().__init__(
            model, effort, timeout_seconds=timeout_seconds, slots=slots or _ROUTER_SLOTS
        )
        self.router = router
        self.poll_seconds = poll_seconds
        self._session_factory = session_factory or router_session

    def _run_turn(
        self,
        prompt: str,
        images: list[tuple[bytes, str]],
        turn: AgentTurnSpec | None = None,
    ) -> Any:
        router = self.router or _configured_router()
        if router is None:
            raise AgentExtractionError("The token router is not configured.")
        self._check_images(images)
        deadline = monotonic() + self.timeout_seconds
        session = self._session_factory()
        try:
            exchange = _Exchange(self, router, session, deadline)
            return self._converse(exchange, prompt, images, turn or extraction_turn())
        finally:
            with contextlib.suppress(Exception):
                session.close()

    def _check_images(self, images: list[tuple[bytes, str]]) -> None:
        return None

    def _converse(
        self,
        exchange: _Exchange,
        prompt: str,
        images: list[tuple[bytes, str]],
        turn: AgentTurnSpec,
    ) -> Any:
        raise NotImplementedError

    def _turn_limit(self, turn: AgentTurnSpec) -> int:
        return max(1, turn.max_turns or DEFAULT_MAX_TURNS)

    def _limit_reached(self) -> AgentExtractionError:
        return AgentExtractionError(
            f"{self.provider_label} reached its turn limit before replying."
        )

    def _wrong_tool(self) -> AgentExtractionError:
        return AgentExtractionError(
            f"{self.provider_label} asked for a tool this turn does not offer.", retryable=True
        )

    def _http_failure(self, status: int, body: bytes, key: str) -> AgentExtractionError:
        detail = _error_detail(body, key)
        if status in {401, 403}:
            return AgentExtractionError(f"{_KEY_REJECTED} (HTTP {status}).")
        if 300 <= status < 400:
            return AgentExtractionError(
                f"The token router answered HTTP {status}, a redirect, which is not followed."
            )
        if status == 429 or (status != 529 and _usage_limited(detail)):
            return AgentExtractionError(f"{self.usage_limit_text} (router){_suffix(detail)}")
        if status in {408, 409} or status >= 500:
            return AgentExtractionError(
                f"The token router failed (HTTP {status}){_suffix(detail)}", retryable=True
            )
        return AgentExtractionError(
            f"The token router rejected the {self.provider_label} request "
            f"(HTTP {status}){_suffix(detail)}"
        )

    def _stream_failure(self, kind: str | None, message: str, key: str) -> AgentExtractionError:
        """An error the router reported inside a stream that had started."""
        kind = (kind or "").casefold()
        detail = _scrub(message.strip().splitlines()[0] if message.strip() else "", key)
        detail = detail[:_DETAIL_LIMIT]
        if kind in {"authentication_error", "permission_error", "invalid_api_key"}:
            return AgentExtractionError(f"{_KEY_REJECTED}.")
        if kind not in {"overloaded_error"} and (_usage_limited(kind) or _usage_limited(detail)):
            return AgentExtractionError(f"{self.usage_limit_text} (router){_suffix(detail)}")
        if kind in {"invalid_request_error", "not_found_error", "invalid_prompt"}:
            return AgentExtractionError(
                f"The token router rejected the {self.provider_label} request{_suffix(detail)}"
            )
        return AgentExtractionError(
            f"{self.provider_label} failed through the token router{_suffix(detail or kind)}",
            retryable=True,
        )


class _Exchange:
    """One turn's requests: the router, its session, and the turn's deadline."""

    def __init__(
        self, backend: _RouterBackend, router: AgentRouter, session: Any, deadline: float
    ) -> None:
        self.backend = backend
        self.router = router
        self.session = session
        self.deadline = deadline
        self._checked = 0.0

    def check(self, *, now: bool = True) -> None:
        """Raise when the run was cancelled or the turn is out of time."""
        moment = monotonic()
        if not now and moment - self._checked < self.backend.poll_seconds:
            return
        self._checked = moment
        problem = self.backend._interrupted()
        if problem is None and moment > self.deadline:
            problem = self.backend._timed_out()
        if problem is not None:
            raise problem

    def events(self, body: dict[str, Any], headers: dict[str, str]) -> Iterator[dict[str, Any]]:
        """The events of one streamed request; a whole JSON body comes as ``router.body``."""
        self.check()
        key = self.router.key
        stream = _Stream(
            self.session,
            self.router.url + self.backend.path,
            {
                **headers,
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "User-Agent": _USER_AGENT,
            },
            json.dumps(body).encode("utf-8"),
            read_timeout=max(1.0, self.deadline - monotonic()) + 5.0,
        )
        try:
            while True:
                try:
                    kind, first, second = stream.items.get(timeout=self.backend.poll_seconds)
                except queue.Empty:
                    self.check()
                    continue
                if kind == "event":
                    yield first
                    self.check(now=False)
                elif kind == "end":
                    return
                elif kind == "body":
                    if first != 200:
                        raise self.backend._http_failure(first, second, key)
                    try:
                        parsed = json.loads(second)
                    except ValueError as error:
                        raise AgentExtractionError(
                            "The token router's reply was not valid JSON.", retryable=True
                        ) from error
                    yield {"type": "router.body", "body": parsed}
                    return
                else:
                    raise self._transport_failure(first)
        finally:
            stream.close()

    def _transport_failure(self, error: BaseException) -> AgentExtractionError:
        if isinstance(error, AgentExtractionError):
            return error
        return AgentExtractionError(
            f"The token router could not be reached or stopped answering ({type(error).__name__}).",
            retryable=True,
        )


def _json_reply(text: str, label: str) -> Any:
    if not text.strip():
        raise AgentExtractionError(f"{label} finished without a reply.", retryable=True)
    try:
        return json.loads(text)
    except ValueError as error:
        raise AgentExtractionError(
            "The agent's reply was not valid JSON.", retryable=True
        ) from error


# --- Claude: the Messages API --------------------------------------------------------------


class RouterClaudeBackend(_RouterBackend):
    """Claude turns as Messages API requests to the router."""

    provider = "claude"
    provider_label = "Claude"
    path = "/v1/messages"
    usage_limit_text = "The Claude plan's usage limit was reached"

    def _check_images(self, images: list[tuple[bytes, str]]) -> None:
        for data, _mime in images:
            if len(data) > CLAUDE_IMAGE_LIMIT_BYTES:
                raise AgentExtractionError(
                    f"A source screenshot is {len(data) / 1_048_576:.1f} MB; Claude accepts "
                    "images up to 5 MB. Use text extraction or another agent for this course."
                )

    def request_body(self, messages: list[dict[str, Any]], turn: AgentTurnSpec) -> dict[str, Any]:
        output_config: dict[str, Any] = {}
        if self.effort:
            output_config["effort"] = self.effort
        output_config["format"] = {"type": "json_schema", "schema": turn.output_schema}
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": CLAUDE_MAX_TOKENS,
            "system": turn.system_prompt,
            "messages": messages,
            "output_config": output_config,
            "stream": True,
        }
        if turn.toolset is not None:
            body["tools"] = [
                {
                    "name": item.name,
                    "description": item.description,
                    "input_schema": item.input_schema,
                }
                for item in turn.toolset.tools
            ]
        return body

    def _converse(
        self,
        exchange: _Exchange,
        prompt: str,
        images: list[tuple[bytes, str]],
        turn: AgentTurnSpec,
    ) -> Any:
        content: list[dict[str, Any]] = [{"type": "text", "text": prompt}]
        content.extend(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": base64.b64encode(data).decode("ascii"),
                },
            }
            for data, mime in images
        )
        messages: list[dict[str, Any]] = [{"role": "user", "content": content}]
        headers = {"anthropic-version": ANTHROPIC_VERSION}
        limit = self._turn_limit(turn)
        for number in range(1, limit + 1):
            with contextlib.closing(
                exchange.events(self.request_body(messages, turn), headers)
            ) as events:
                message = self._message(events, exchange.router.key)
            blocks = message.get("content") or []
            if message.get("stop_reason") != "tool_use":
                return self._reply(message)
            calls = [block for block in blocks if block.get("type") == "tool_use"]
            if turn.toolset is None or not calls:
                raise self._wrong_tool()
            if number == limit:
                raise self._limit_reached()
            # Sent back unchanged, thinking blocks and their signatures included.
            messages.append({"role": "assistant", "content": blocks})
            results: list[dict[str, Any]] = []
            for block in calls:
                exchange.check()
                text, is_error = turn.toolset.call(str(block.get("name") or ""), block.get("input"))
                result: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_use_id": block.get("id"),
                    "content": text,
                }
                if is_error:
                    result["is_error"] = True
                results.append(result)
            # Every result of one reply in one message.
            messages.append({"role": "user", "content": results})
        raise self._limit_reached()

    def _message(self, events: Iterator[dict[str, Any]], key: str) -> dict[str, Any]:
        """Assemble the streamed message: its content blocks, stop reason, and details."""
        message: dict[str, Any] | None = None
        blocks: dict[int, dict[str, Any]] = {}
        partial: dict[int, list[str]] = {}
        for event in events:
            kind = event.get("type")
            if kind == "router.body":
                body = event.get("body")
                if not isinstance(body, dict) or body.get("type") == "error":
                    error = body.get("error") if isinstance(body, dict) else None
                    error = error if isinstance(error, dict) else {}
                    raise self._stream_failure(
                        error.get("type"), str(error.get("message") or ""), key
                    )
                return body
            if kind == "message_start":
                message = dict(event.get("message") or {})
            elif kind == "content_block_start":
                index = int(event.get("index", len(blocks)))
                block = dict(event.get("content_block") or {})
                blocks[index] = block
                if block.get("type") in {"tool_use", "server_tool_use"}:
                    partial[index] = []
            elif kind == "content_block_delta":
                index = int(event.get("index", -1))
                block = blocks.get(index)
                delta = event.get("delta") or {}
                if block is None:
                    continue
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    block["text"] = block.get("text", "") + str(delta.get("text", ""))
                elif delta_type == "input_json_delta" and index in partial:
                    partial[index].append(str(delta.get("partial_json", "")))
                elif delta_type == "thinking_delta":
                    block["thinking"] = block.get("thinking", "") + str(delta.get("thinking", ""))
                elif delta_type == "signature_delta":
                    block["signature"] = block.get("signature", "") + str(
                        delta.get("signature", "")
                    )
                elif delta_type == "citations_delta":
                    block.setdefault("citations", []).append(delta.get("citation"))
            elif kind == "content_block_stop":
                index = int(event.get("index", -1))
                if index in partial and index in blocks:
                    text = "".join(partial.pop(index))
                    try:
                        blocks[index]["input"] = json.loads(text) if text.strip() else {}
                    except ValueError as error:
                        raise AgentExtractionError(
                            "Claude sent malformed tool arguments.", retryable=True
                        ) from error
            elif kind == "message_delta" and message is not None:
                delta = event.get("delta") or {}
                for name in ("stop_reason", "stop_sequence", "stop_details"):
                    if name in delta:
                        message[name] = delta[name]
            elif kind == "message_stop":
                if message is None:
                    break
                message["content"] = [blocks[index] for index in sorted(blocks)]
                return message
            elif kind == "error":
                error = event.get("error") or {}
                raise self._stream_failure(error.get("type"), str(error.get("message") or ""), key)
        raise AgentExtractionError(
            "The token router's Claude stream ended before the reply was complete.",
            retryable=True,
        )

    def _reply(self, message: dict[str, Any]) -> Any:
        stop = message.get("stop_reason")
        if stop == "refusal":
            category = (message.get("stop_details") or {}).get("category")
            raise AgentExtractionError(
                "Claude declined the request" + (f" ({category})." if category else ".")
            )
        if stop == "max_tokens":
            raise AgentExtractionError(
                f"Claude's reply reached the {CLAUDE_MAX_TOKENS}-token output limit."
            )
        if stop not in {"end_turn", "stop_sequence"}:
            raise AgentExtractionError(f"Claude stopped unexpectedly ({stop}).", retryable=True)
        text = "".join(
            str(block.get("text", ""))
            for block in message.get("content") or []
            if block.get("type") == "text"
        )
        return _json_reply(text, "Claude")


# --- Codex: the Responses API --------------------------------------------------------------


def _replayable(item: dict[str, Any]) -> dict[str, Any]:
    # With store=false nothing is kept by id, so items go back whole and without one;
    # reasoning keeps its encrypted_content.
    return {key: value for key, value in item.items() if key != "id"}


class RouterCodexBackend(_RouterBackend):
    """Codex turns as Responses API requests to the router."""

    provider = "codex"
    provider_label = "Codex"
    path = "/v1/responses"
    usage_limit_text = "The ChatGPT plan's Codex usage limit was reached"

    def request_body(self, items: list[dict[str, Any]], turn: AgentTurnSpec) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.model,
            "instructions": turn.system_prompt,
            "input": items,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": CODEX_FORMAT_NAME,
                    "schema": turn.output_schema,
                    "strict": True,
                }
            },
            "store": False,
            "stream": True,
            "include": ["reasoning.encrypted_content"],
        }
        if self.effort:
            body["reasoning"] = {"effort": self.effort}
        if turn.toolset is not None:
            body["tools"] = [
                {
                    "type": "function",
                    "name": item.name,
                    "description": item.description,
                    "parameters": item.input_schema,
                    "strict": False,
                }
                for item in turn.toolset.tools
            ]
        return body

    def _converse(
        self,
        exchange: _Exchange,
        prompt: str,
        images: list[tuple[bytes, str]],
        turn: AgentTurnSpec,
    ) -> Any:
        content: list[dict[str, Any]] = [{"type": "input_text", "text": prompt}]
        content.extend(
            {
                "type": "input_image",
                "image_url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}",
            }
            for data, mime in images
        )
        items: list[dict[str, Any]] = [{"type": "message", "role": "user", "content": content}]
        limit = self._turn_limit(turn)
        for number in range(1, limit + 1):
            with contextlib.closing(exchange.events(self.request_body(items, turn), {})) as events:
                output = self._output(events, exchange.router.key)
            calls = [item for item in output if item.get("type") == "function_call"]
            if not calls:
                return self._reply(output)
            if turn.toolset is None:
                raise self._wrong_tool()
            if number == limit:
                raise self._limit_reached()
            items.extend(_replayable(item) for item in output)
            for call in calls:
                exchange.check()
                try:
                    arguments = json.loads(call.get("arguments") or "{}")
                except ValueError:
                    arguments = None
                text, is_error = turn.toolset.call(str(call.get("name") or ""), arguments)
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": call.get("call_id"),
                        # The Responses API has no error flag for a function's output.
                        "output": f"Error: {text}" if is_error else text,
                    }
                )
        raise self._limit_reached()

    def _output(self, events: Iterator[dict[str, Any]], key: str) -> list[dict[str, Any]]:
        """The finished response's output items."""
        done: dict[int, dict[str, Any]] = {}
        for event in events:
            kind = event.get("type")
            if kind == "router.body":
                body = event.get("body")
                if not isinstance(body, dict):
                    raise AgentExtractionError(
                        "The token router's Codex reply was malformed.", retryable=True
                    )
                return self._finished(body, key)
            if kind == "response.output_item.done":
                item = event.get("item")
                if isinstance(item, dict):
                    done[int(event.get("output_index", len(done)))] = item
            elif kind in {"response.completed", "response.incomplete", "response.failed"}:
                response = event.get("response") or {}
                output = self._finished(response, key)
                # Some backends finish with an empty output list; the items came as they
                # completed.
                return [done[index] for index in sorted(done)] or output
            elif kind == "error":
                raise self._stream_failure(
                    event.get("code") or event.get("type"), str(event.get("message") or ""), key
                )
        raise AgentExtractionError(
            "The token router's Codex stream ended before the reply was complete.",
            retryable=True,
        )

    def _finished(self, response: dict[str, Any], key: str) -> list[dict[str, Any]]:
        status = response.get("status")
        if status == "failed" or response.get("error"):
            error = response.get("error") or {}
            code = str(error.get("code") or error.get("type") or "")
            message = str(error.get("message") or "")
            raise self._stream_failure(code or None, message, key)
        if status == "incomplete":
            reason = (response.get("incomplete_details") or {}).get("reason") or "unknown"
            raise AgentExtractionError(f"Codex stopped before finishing its reply ({reason}).")
        output = response.get("output") or []
        return [item for item in output if isinstance(item, dict)]

    def _reply(self, output: list[dict[str, Any]]) -> Any:
        texts: list[str] = []
        for item in output:
            if item.get("type") != "message":
                continue
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    texts.append(str(part.get("text", "")))
                elif part.get("type") == "refusal":
                    detail = str(part.get("refusal") or "")[:_DETAIL_LIMIT]
                    raise AgentExtractionError(f"Codex declined the request{_suffix(detail)}")
        return _json_reply("".join(texts), "Codex")


ROUTER_BACKENDS: dict[str, type[_RouterBackend]] = {
    "claude": RouterClaudeBackend,
    "codex": RouterCodexBackend,
}
