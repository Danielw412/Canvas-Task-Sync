# AGENTS.md

## Start here

Canvas Task Sync is a local-first pipeline that turns Canvas/course-agenda evidence into deterministic Google Tasks. Keep these responsibilities separate:

`source capture (-> agenda verification, Claude/Codex only) -> semantic extraction (Gemini, Claude, or Codex) -> deterministic scheduling -> stable identity -> reconciliation plan -> revalidation -> Google Tasks apply -> local state`

The web app and Chrome extension are control/acquisition layers around that same pipeline; they are not alternate sync implementations. The default CLI path is dry-run. Writes require explicit apply/auto-apply paths and must pass preview revalidation.

## Repository roadmap

### Core Python: `src/canvas_task_sync/`

- `sync_service.py` — main orchestration. Builds immutable `PreparedPlan`s, hashes config/source/remote state, revalidates before writes, then delegates apply. Start here for end-to-end sync flow; keep domain policy in the modules below instead of growing this file. Revalidation is network reads and runs outside the write lock (a per-course lock orders two applies of one course); only Google Tasks and state writes are serialized. Apply hands revalidation's task snapshot to `apply_sync_plan`, which never lists a task list itself.
- `gemini.py` — the shared prompt/schema, Gemini's backend and model fallback, extraction modes, evidence reconciliation, and extraction quality checks. `GeminiExtractor` runs every agent's candidates through the same reconciliation. The model determines semantic meaning only; it does **not** own dates, IDs, or final sync decisions.
- `agent_backends.py` — Claude (Agent SDK) and Codex (SDK) backends with the same `generate` call
  as Gemini's, so `GeminiExtractor` drives all three. Owns the locked-down turn (no tools, MCP,
  plugins, settings, or saved session; secret-free env; `verbatim_prompts`), the strict output
  schema, one retry for transient failures, cancellation, and the per-process slot limit
  (`CANVAS_TASK_SYNC_AGENT_CONCURRENCY`, default 3) that bounds parallel turns' memory.
  `run_structured` runs any other turn (`AgentTurnSpec`: prompt, schema, optional toolset) under
  the same rules; a toolset is served in-process only (an SDK MCP server for Claude, pre-approved
  by name under `dontAsk`; dynamic tools for Codex, whose request handler declines every approval).
- `agent_router_backends.py` — the same two backends over plain HTTP, used whenever the token
  proxy router is configured (`CANVAS_TASK_SYNC_AGENT_TRANSPORT=sdk` forces the SDK path):
  Claude on the router's Messages API and Codex on its Responses API, streamed with `requests`
  so a cancelled run stops within a poll interval. No CLI process, no SDK import, and the tool
  loop runs in-process through `AgentToolset.call`. The router key goes only to the router, on
  a session that ignores proxy and credential environment variables.
- `agent_tools.py` — standard-library tool contract (`AgentTool`, `AgentToolset`): per-turn call
  budget, bounded results, serialized calls, and errors returned to the agent as text.
- `agenda_verification.py` — the Claude/Codex agenda check between Canvas discovery and
  extraction. Builds the verifier prompt and verdict schema, and `check_verdict` holds every
  quote, date, and source against Canvas, re-captures the named agenda, and reads its own dates
  (`week_conflict`, `week_support`); a status can only move toward caution
  (verified → suspected_mislabeled → unresolved). `AgendaVerifier` is the `CourseAgendaSource`
  resolver: cache reuse, carrying a verification onto an edited agenda (`_carry_forward`), agent
  turn, replay of a preview's record, and stale detection. Non-verified
  results raise `AgendaVerificationError` (a `CanvasSourceError`, so the fallback applies); agent
  failures raise `AgendaVerificationUnavailable` and fail the run.
- `agent_status.py` — standard-library only, so the web process may import it: locates each SDK's
  bundled CLI, the quick file-based sign-in status, `claude auth status` / `codex login status`
  checks that start no turn, the secret-free agent environment, and the concurrency setting.
  Also the optional token proxy router (`agent_router`, from `CANVAS_TASK_SYNC_AGENT_ROUTER_URL`
  and `CANVAS_TASK_SYNC_AGENT_ROUTER_KEY` in `.env`): when set, both agents send turns to it
  (directly over HTTP by default; through the SDKs, via `ANTHROPIC_BASE_URL`/
  `ANTHROPIC_AUTH_TOKEN` and a router `model_provider`, when the transport is forced to `sdk`),
  and the status checks list the router's models instead of asking the local sign-ins.
- `scheduling.py` — authoritative deadline/date policy and conversion from extracted candidates to deterministic draft tasks. Date bugs belong here. A row may state its own dates (`metadata.row_dates`, as a daily slide's heading does) instead of being walked from the start of the week, and the due date of the one Canvas assignment linked from a task's evidence fills in timing the source leaves unstated — never for an assessment, and never over a stated date or weekday.
- `identity.py` — durable logical IDs and conservative matching across source edits/reordering. Never base primary identity on Gemini wording. Evidence is compared with dates stripped, and differing item numbers ("Unit 2" vs "Unit 3") never match.
- `planner.py` — desired-vs-Google reconciliation and action selection. Owns create/update/unchanged/uncertain/source-missing/remote-missing behavior, and carry-over: each Canvas week is its own source, so an open task from an earlier week's agenda is adopted (not duplicated) when the item reappears.
- `google_tasks.py` — Google Tasks transport only. Updates deliberately preserve completion/user-controlled fields.
- `state.py` — durable sync identity mappings + extraction cache + agenda verification cache +
  the agenda each week's applied syncs used (`week_agendas`) in
  `.canvas-task-sync/state.sqlite3`.
- `memory.py` — `release_memory()`: collect, then hand glibc's freed pages back. Called when the
  run queue drains and on the idle loop, because the backend is long-lived and a run's peak would
  otherwise become its permanent size.
- `managed_notes.py` — legacy managed-note recovery/cleanup and preservation of user-authored task notes.
- `models.py` — shared Pydantic domain models/enums used by extraction, scheduling, planning, and state.

### Source acquisition: `src/canvas_task_sync/sources/`

- `__init__.py` — source registration and `CourseAgendaSource`, which owns Canvas-first vs configured-fallback selection. An optional `agenda_resolver` checks the Canvas capture (never a temporary override's) before it is used; on a missing agenda it is consulted only when no fallback is configured.
- `canvas.py` — Canvas API agenda discovery, same-origin link following, week selection, assignment/source context, canonical capture hashing. It also ranks the published Slides decks a course embeds, reads the most agenda-like one, and lets a daily deck compete with Canvas pages for the week; slide links to module items resolve through the module listing to the Canvas assignment (with its `due_at`). For verification it keeps discovery's inventory, finds course documents (`find_document`), captures a chosen document or agenda table deterministically (`capture_document`), and reads a capture's own dates (`week_facts`).
- `canvas_tools.py` — the verifier agent's read-only, course-scoped tools (`CanvasCourseReader`, `canvas_toolset`): overview, search, document/assignment/module reads, and `follow_link` for links the reader itself showed (this course's content and published decks only). Bounded reads; text only, never tokens or raw payloads.
- `published_slides.py` — reads a "Publish to web" Slides deck (`/presentation/d/e/2PACX-.../pub`) from its public viewer page: per-slide SVG, text boxes, links, and class-day headings. Acquisition only, and fetched with a separate credential-free session — the Canvas bearer token must never reach `docs.google.com`.
- `google_slides.py` — target-page Slides API capture and optional thumbnail retrieval.
- `browser_connector.py` — adapts the in-memory Chrome capture envelope to `SourceCapture`.
- `base.py` — `SourceAdapter` contract.

New formats should do acquisition only, register through `create_source_adapter`, then reuse Gemini, scheduling, identity, and planner unchanged.

### Configuration, CLI, and runtime

- `configuration.py` — validated YAML schema and course/source settings. `extraction_agent` is the
  one global agent/model/effort; `extraction_agent_for(course)` resolves it (Gemini with
  `model: null` keeps each course's chain, and its cache key is unchanged from before agents).
  `verification_agent_for(course)` is the same agent at `verification_effort`, which unset
  follows the extraction effort but never above medium.
- `configuration_service.py` — safe web-driven config/credential writes; preserves YAML comments and creates `.bak` files.
- `config/courses.yaml` — live user configuration. Do not hard-code behavior around its current courses and do not edit it unless the task actually changes user configuration.
- `config/courses.yaml.bak` — automatic backup; ignore/edit only for explicit recovery work.
- `cli.py` / `app.py` — CLI parsing and thin command entry points (`auth`, `doctor`, `sync`, `web`).
- `auth.py` — Google OAuth scopes/token refresh and atomic token persistence.
- `health.py` — connection/source/task-list diagnostics.
- `server.py` — binds the loopback sockets and runs one uvicorn server for both dashboards.
  `PortRouter` sends each connection to the backend app or the simple app, based on the port it
  arrived on.
- `windows_startup.py` / `scripts/` — Windows scheduled-startup integration, in two modes. Without
  `--ssh-target`, it runs the whole application on this machine. With `--ssh-target`, the server
  hosts everything, and this process only supervises `ssh -N -L 8890:…:8790 -L 8891:…:8891`. The
  second mode stays in memory all day, so it must import nothing beyond the standard library and
  `web_constants`, and `tests/test_windows_startup.py` checks that.
- `deploy/` — systemd user service and installer for the Linux server that hosts the backend and
  both dashboards. Lingering starts the service at boot.
- `week.py` — week-selection helpers.

### Web control center backend

- `web_app.py` — FastAPI composition and `/api/v1` routes. This is also the local security boundary: loopback host checks, CSRF for normal mutations, and a separate extension pairing token.
- `run_manager.py` — the run queue, schedules, and the lifetime of the sync worker process. Imports
  nothing from the pipeline on purpose: that is what keeps the web process small.
- `run_executor.py` — what a run actually does. Hosted by the worker process, and in-process only for
  a course whose source is a Chrome capture. One implementation, two hosts.
- `worker.py` — the worker entry point. Reads `{"run_id": N}` lines on stdin, replies on stdout, and
  exits on EOF; the web process decides when that happens. Never print to stdout here. Re-reads
  the config between runs when the file changed, so a Settings change applies to the next run.
- `control_store.py` — operational SQLite (`control.sqlite3`): run history/events, schedules, occurrences, and control settings. It is not sync identity state.
- `web_models.py` — Pydantic request/response models for the local API.
- `tracked_tasks.py` — read-only canonical task feed that merges sync state with live Google completion. `completed=false` is intentionally strict: only live `needsAction` counts as unfinished. School Dashboard consumes this contract.
- `redaction.py` — secret/binary sanitization before logs/support data are persisted or returned.
- `browser_capture.py` — bounded, validated, **memory-only** browser capture broker and automatic capture-request queue.
- `simple_web_app.py` / `web_constants.py` — the secondary simple UI, the shared loopback ports,
  and the public-origin helpers. `CANVAS_TASK_SYNC_PUBLIC_ORIGIN` is the address the browser types
  when an SSH tunnel maps it onto a different backend port. The Google redirect uses it, the
  simple UI's `api_base` uses it, the extension pairing URL uses it, and the backend's
  host/origin guards accept its port in addition to the bound port.
- `google_oauth.py` — browser-delegated OAuth for a headless backend. The backend mints the consent
  URL, the person's own browser completes consent, and the code returns through the dashboard origin.
  `auth.load_google_credentials` still owns non-interactive refresh.

### React frontend: `web/`

- `src/App.tsx` — routes: Overview, Runs/Run Detail, Courses, Schedules, Diagnostics, Settings.
- `src/lib/api.ts` — browser API/CSRF boundary and SWR helpers.
- `src/types.ts` — TypeScript mirror of backend API shapes; update with `web_models.py`/routes when contracts change.
- `src/pages/` — full control-center screens.
- `src/components/` — shared shell/context/UI.
- `src/simple/` — lightweight UI served separately on port 8891.
- `src/styles.css` / `src/simple/simple.css` — bulk styling.
- `vite.config.ts` builds **directly into** `src/canvas_task_sync/web_dist/`.

`src/canvas_task_sync/web_dist/` is committed generated Vite output. Never inspect it to understand frontend behavior and never hand-edit it; change `web/` and rebuild.

### Chrome source connector: `extension/`

- `src/background.js` — automatic/manual capture orchestration, temporary tabs, screenshot throttling, queue processing.
- `src/content/registry.js` — browser adapter contract/registration.
- `src/content/runtime.js` — message dispatch to the active adapter.
- `src/content/adapters/{slides,docs,sheets,readable-page}.js` — format-specific acquisition only.
- `src/lib/acquisition.js` — screenshot/text/fallback mode semantics.
- `src/lib/connection.js` — paired localhost API calls.
- `src/lib/schema.js` — normalized capture envelope.
- `src/lib/config.js` — local connector settings; only pairing/acquisition configuration is stored.
- `src/local-bridge.js` — wakes automatic capture from the local web UI.
- `popup.*` / `options.*` — extension UI.
- `tests/index.test.mjs` — extension behavior/security tests.

`extension/dist/` is generated by `npm run build` and ignored. The extension must not authenticate to Google itself, read cookies/credentials, persist captured school content, call Google Tasks, or implement sync policy.

### Tests and reference material

- `tests/` — Python tests are organized by production module: sources/extraction, scheduling, identity, planner, Google Tasks/state, orchestration, web runtime/API, CLI/auth/startup.
  `test_server.py` covers server hosting: the tunneled public origin, and both dashboards served
  from one server on real sockets.
- `tests/fixtures/` — sanitized extraction fixtures; prefer these over live services.
- `web/src/**/*.test.ts(x)` — React/API UI tests.
- `design/reference/` and `design/implementation/` — screenshots for visual comparison only; not runtime code.
- `canvas_front_page.html`, `canvas_extraction_probe.py` — historical/manual Canvas extraction probe artifacts. They are not imported by the package; do not start there for production behavior.

## Invariants and security

- Preserve dry-run safety. Preparing/previewing must not create writable sync state or mutate Google Tasks.
- Never auto-delete a Google Task, recreate a mapped task that was deleted remotely, or claim an ambiguous unmanaged collision.
- Apply only the reviewed/prepared state: config, source capture, and relevant remote tasks are re-hashed/revalidated before writes. Two narrow exceptions, both in `SyncService._revalidate`: a capture the same process took within `SOURCE_FRESH_SECONDS` (an auto-apply run, moments after it prepared) is not captured a second time, and a plan with no Google Tasks writes checks only the configuration. A preview restored from the control database (every manual approval) is always re-captured, and Google Tasks is always re-read before any write to it.
- Deadlines and identity are deterministic application policy. If Gemini output conflicts with exact evidence, keep the item uncertain rather than guessing.
- An unchanged source page reuses its cached extraction. Keep volatile Google Tasks context out of the extraction cache key; it changes after every write and made due dates flip between runs.
- Preserve user completion state and user-authored notes. Google Tasks writes should touch only managed title/notes/due fields.
- Canvas bearer tokens stay local and may only be sent to the configured same-origin Canvas API. A published Slides deck is public: fetch it with its own credential-free session, never the Canvas session and never Google credentials.
- Browser captures remain bounded and memory-only; do not persist screenshots/page content or accept credential-like metadata.
- Keep the web server loopback-only. Do not weaken host/origin/CSRF/extension-token checks.
- Persisted run/support data must pass the redaction layer.
- Claude and Codex draw from subscription usage, never an API key: either this machine's own
  sign-ins or the configured token proxy router, which holds the subscription accounts itself.
  Keep the pay-per-token keys out of their environment, keep the API-key refusals in both
  backends, and never copy `~/.claude` or `~/.codex` between machines. The router key goes only
  to the configured router (plain HTTP only on loopback) and is injected after the secrets are
  blanked; the direct HTTP backends send it nowhere else, start no process, and never read a
  provider API key. Agents get no tools, MCP servers, plugins,
  user settings, or saved sessions, and never Canvas, Google, or Gemini secrets. The one
  exception is the agenda verifier's turn, which gets only `canvas_tools`: in-process, read-only,
  scoped to the configured course, and following only links it was shown.
- Agenda verification is Claude/Codex only; Gemini neither verifies nor discovers agendas. The
  agent's verdict is a claim: deterministic checks decide, may only lower its confidence, and
  never reinterpret a conflicting date, and only evidence about the named agenda itself can
  support it. A preview carries its verification and revalidation replays it without an agent
  turn; it is cached on apply, keyed on discovery's result. A non-verified record is reused
  only while the course inventory is unchanged, and never cached after Canvas read failures;
  when it ends the run (no fallback, so no apply follows) it is cached at that point, and only
  into a state database that already exists. A verified record is carried onto an edited
  agenda without an agent turn only when discovery still picks the same document the agent
  verified as discovery's own choice that week, the new content's own dates still support the
  week, and nothing in them contradicts it.
- A week stays on the agenda its first applied sync used: apply records the capture's
  `page_id` (`week_agendas`), and later runs that week pass it to Canvas discovery as
  `preferred_page_id` so a weekly page and a daily deck cannot trade places mid-week. The
  preference only breaks the page-versus-deck tie; it never selects a document that does not
  qualify for the week.
- Keep `google.genai`, `googleapiclient`, `google_auth_oauthlib`, `google.auth`,
  `claude_agent_sdk`, and `openai_codex` out of module scope, and keep the pipeline out of the
  web process entirely. Both are enforced by
  `tests/test_memory_footprint.py`, which fails if an import leaks back to module load.
- Run state, progress events, and cancellation cross the process boundary through `control.sqlite3`,
  never through the worker pipe. Keep it that way: the pipe carries only "this run finished", so a
  worker that dies cannot lose a run's recorded outcome.
- In a split deployment the server hosts the backend and both dashboards and is authoritative. The
  laptop only forwards loopback ports over SSH. Do not add an HTTP proxy, web server, sync logic,
  credentials, or SQLite state back to the laptop side. Do not copy `token.json` or either SQLite
  database to the laptop.
- The only thing that widens the backend's loopback guards is the configured public origin, which
  `normalize_loopback_origin` restricts to loopback. Never accept a non-loopback `Host` or `Origin`.
  Do not bind anything but `127.0.0.1`. Remote access goes through SSH.
- Google authorization is delegated to the person's browser, never `run_local_server`, on any backend
  that may be headless. Reject a mismatched, reused, or expired OAuth `state`, and never overwrite a
  working `token.json` with credentials that lack a refresh token or a required scope.
- If `/api/v1/tasks` or browser-resource endpoints change, check the School Dashboard `server/task-sync.ts` integration too.

## Avoid wasting context

Unless the task specifically needs them, skip:

- `src/canvas_task_sync/web_dist/` — generated frontend bundle/source maps.
- `web/package-lock.json` — dependency lock; inspect only for dependency work.
- `design/` — image references only.
- `config/courses.yaml.bak` — stale backup, not source of truth.
- root Canvas sample/probe files — debugging/reference only.
- ignored `.canvas-task-sync/`, `.env`, credentials/token files, caches, venvs, and `extension/dist/` — runtime/generated state.

Prefer targeted files/tests from the map above over repository-wide searches. Search generated bundles only when debugging packaging/build output.

## Build, style, and tests

Python is 3.11+, typed, Pydantic-heavy, and linted with Ruff (100-char line length). Install once with:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
```

Run the narrowest relevant tests first. Useful groups:

```powershell
python -m pytest tests/test_scheduling.py tests/test_identity.py tests/test_planner.py
python -m pytest tests/test_sync_service.py
python -m pytest tests/test_agenda_verification.py tests/test_canvas_tools.py tests/test_agent_backends.py
python -m pytest tests/test_web_runtime.py tests/test_tasks_api.py
python -m pytest tests/test_server.py tests/test_windows_startup.py tests/test_google_oauth.py
```

Before finishing a broad Python/backend change:

```powershell
python -m pytest
python -m ruff check src tests
```

For React changes (`web/`):

```powershell
Set-Location web
npm test
npm run typecheck
npm run lint
npm run build
```

The build rewrites committed `src/canvas_task_sync/web_dist/`; include the generated changes when the frontend source changed.

For extension changes:

```powershell
Set-Location extension
npm run check
```

Do not use live Google Tasks writes as tests. Existing tests use fakes/sanitized fixtures for mutation-sensitive behavior.
