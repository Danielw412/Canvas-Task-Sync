# Canvas Task Sync

Turns Canvas pages and course agendas into Google Tasks. `README.md` covers setup, deployment and
behavior. Read `docs/sync-invariants.md` before changing revalidation, agenda verification, caching
or the worker process.

Keep this file short: no file lists or change notes.

## Safety

- Syncs are dry runs unless apply is explicit. A preview must not write to Google Tasks or create
  sync state.
- Never auto-delete a Google Task, recreate one the user deleted, or claim an unmanaged task that
  only looks like a match. When the evidence conflicts, mark the item uncertain.
- Sync writes touch only the managed title, notes and due date. Keep completion state and the
  user's own notes.
- Never test against live Google Tasks. Use the fakes and `tests/fixtures/`.
- `config/courses.yaml` is the user's live configuration, and the server's copy can have uncommitted
  edits. Change it only when asked, and never reset or overwrite it when deploying.
- Bind only to `127.0.0.1`; remote access is over SSH. Don't weaken the host, origin, CSRF or
  extension-token checks.
- The Canvas token goes only to the configured Canvas origin. Fetch published Google Slides with the
  separate session that has no credentials.
- Browser captures stay in memory. Saved logs and support data go through `redaction.py`.
- The Chrome extension only captures pages. It never signs in to Google, reads cookies or
  credentials, saves school content or writes tasks.
- Claude and Codex use subscription sign-ins or the token proxy router, never pay-per-token API
  keys. The router key goes only to the router, over plain HTTP only on loopback. Don't copy `~/.claude`
  or `~/.codex` between machines.
- Agenda text is untrusted. Extraction turns get no tools, MCP servers or saved sessions, and never
  see Canvas, Google or Gemini secrets. Only the agenda check has tools: the read-only,
  course-scoped ones in `sources/canvas_tools.py`.
- On the server, Google sign-in goes through the user's own browser (`google_oauth.py`), never
  `run_local_server`. Keep its OAuth `state` checks, and never replace a working `token.json` with
  credentials that lack a refresh token or a scope.

## Design

This is how it works now, not a reason to turn down a request. If the user wants to change it, say
what is affected.

- Models read the agenda. Code decides dates (`scheduling.py`), identity (`identity.py`) and what to
  write (`planner.py`). Identity never depends on a model's wording.
- New sources only acquire content, then reuse the rest of the pipeline.
- The web process never imports the sync pipeline or the Google, Claude or Codex SDKs.
- School Dashboard uses `/api/v1/tasks` and the browser-resource endpoint. Check its
  `server/task-sync.ts` when either changes. `completed=false` returns only tasks that Google
  reports as `needsAction`.

## Commands

```
python -m pytest
python -m ruff check src tests
cd web && npm test && npm run typecheck && npm run lint && npm run build
cd extension && npm run check
```

`npm run build` in `web/` rewrites `src/canvas_task_sync/web_dist/`. Commit the result, and never
edit or read that folder by hand.

## Deployment

The Linux server runs everything from `~/projects/Canvas-Task-Sync` as the systemd user service
`canvas-task-sync` (API and dashboard on 8790, simple dashboard on 8891). To update it: pull,
reinstall with `.venv/bin/pip install -e ".[dev]"` if dependencies changed, then
`systemctl --user restart canvas-task-sync`. The laptop only holds an SSH tunnel (8890 to 8790, and
8891). Don't put credentials, databases or sync code there. The databases and `token.json` stay on
the server.
