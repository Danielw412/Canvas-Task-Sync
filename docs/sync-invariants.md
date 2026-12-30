# Sync invariants

Rules that are easy to break and not covered in the README.

## Applying a preview

- Before a write, the configuration, source capture and relevant Google Tasks are read again and
  compared with the preview. There are two exceptions, both in `SyncService._revalidate`:
  - A capture the same process took within `SOURCE_FRESH_SECONDS` is not taken again.
  - A plan with no Google Tasks writes checks only the configuration.
- A preview restored from the control database (every manual approval) is always captured again.
- Google Tasks is always read again before a write. Apply uses that snapshot and does not list the
  tasks a second time.
- Revalidation runs outside the write lock. A per-course lock orders two applies of one course.

## Extraction cache

Keep Google Tasks context out of the cache key. It changes after every write, and including it made
due dates flip between runs.

## Dates and matching

- The due date of a linked Canvas assignment fills in timing the source leaves out. It never
  overrides a stated date or weekday, and never applies to an assessment.
- Matching strips dates from the evidence. Different item numbers ("Unit 2", "Unit 3") never match.
- Each Canvas week is its own source. An open task from an earlier week is adopted, not duplicated,
  when the item appears again.

## Agenda verification (Claude and Codex)

- The agent's verdict is a claim. Code checks can only lower its confidence, and only evidence about
  the named agenda can support it.
- A preview carries its verification, and revalidation replays it without another agent turn.
- A verdict is cached on apply. If a non-verified verdict ends the run, it is cached then, but only
  in a state database that already exists. It is reused only while the course inventory is
  unchanged, and never cached after a Canvas read failed.
- A verified record carries over to an edited agenda only if discovery still picks the same document
  the agent verified as discovery's own choice that week, and the new content's dates support the
  week without contradiction.
- An agent failure fails the run. It does not count as "no agenda".

## One agenda per week

The first applied sync of a week records its agenda (`week_agendas`). Later runs that week pass it to
discovery as `preferred_page_id`, so a weekly page and a daily deck don't trade places. It only
breaks that tie and never selects a document that doesn't qualify.

## Processes

- Run state, progress and cancellation go through `control.sqlite3`. The worker pipe says only that a
  run finished, so a worker that dies can't lose a result. Never print to stdout in `worker.py`.
- Runs from a Chrome capture stay in the web process, because captures are never written to disk.
- `windows_startup.py --ssh-target` stays in memory all day. It imports only the standard library and
  `web_constants`.
- `CANVAS_TASK_SYNC_PUBLIC_ORIGIN` is the only setting that widens the host and origin checks, and it
  must be a loopback address.
