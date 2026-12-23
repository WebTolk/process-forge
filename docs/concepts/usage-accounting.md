# Usage accounting

PF records token counters and observed agent execution intervals in one local
workplace database: `runtime/pf-runtime-host/registry.sqlite3`. The configured
workplace is resolved through the project's existing local manifest reference.
There is no checkout, installation or cache fallback. Collection requires an
explicit `project.id` from the PF manifest. All projects and future clients use
the same `AccountingService`; project mappings and a stable local origin are
persisted beside the database. Project names and current directories are not
identities. Explicit imports retain their declared original origin/source ids.

```sh
python bin/pf.py usage summary --project-root <project> --json
python bin/pf.py usage projects --project-root <project> --scope workplace --json
python bin/pf.py usage project --project-root <project> --json
python bin/pf.py usage task --project-root <project> --task <assignment> --json
python bin/pf.py usage run --project-root <project> --run <run> --json
python bin/pf.py usage attempt --project-root <project> --run <run> --task <assignment> --attempt 1 --json
python bin/pf.py usage details --project-root <project> --kind activity --json
```

Queries always return JSON. Scope defaults to the selected project. A local
human CLI may explicitly choose `--scope workplace`; managed worker invocations
cannot expand to that scope. Transports must supply their own authorized project
set to `AccountingService`; command-line scope selection is not an authentication
mechanism. `--project-id`, `--session-id`, `--task`, `--run`, `--attempt`, `--source-id`, `--model`,
`--start`, `--end`, `--limit` and `--offset` select/filter results. UTC windows are
half-open. Limits are 1–500; offsets 0–1000000. Summaries are not paginated.

Queries use read-only Core snapshots and do not create the database or local
origin. A missing store returns `status: unavailable`, `totals: null` and explicit
coverage. Unobserved counters are null; a measured zero remains zero. Cache
counters are subsets of input, not extra tokens. Reasoning counters are unknown
unless independently supplied by a supported source. Public service DTOs omit
private receipt locations and provenance hashes. `as_of`, source freshness and
coverage describe observed/declared sources only, never all device activity.

## Managed Codex capture

The driver runs `codex exec --json` while preserving `-o` final-report delivery,
heartbeat and subprocess exit. Each attempt has a distinct `usage-attempt-N`
directory below its native run directory, with `codex.jsonl`, `binding.json`,
`timing.json` and collection outcome/error metadata. Prior attempt directories
are never truncated. JSON stdout streams directly to disk; it is not accumulated
in memory. Collection happens after exit, including a failed exit. If storage is
unavailable, raw receipts and bounded safe error evidence remain for replay;
accounting errors do not replace the worker exit code.

Codex `turn.completed.usage` maps `input_tokens`, `output_tokens`,
`cached_input_tokens`, `cache_write_input_tokens` and `reasoning_output_tokens`.
Cache and reasoning counters are subsets, not additional tokens.
Ordered physical occurrences in the dedicated attempt
stream have distinct ids even when their payloads match. Absent native event
timestamps use the explicitly pinned source observation time with partial
quality. This timestamp is an observation, not a demonstrated request boundary.

The driver measures one monotonic execution duration for the attempt. Raw UTC
start/finish are retained. If UTC span and monotonic duration disagree, the
normalized interval retains both observed UTC endpoints and the independent
monotonic duration, with clock quality and discrepancy exposed. Calendar clipping
of a discrepant duration is unknown; UTC occupied time uses only observed forward
endpoints. Abrupt termination may leave an open timing receipt;
no tail is extended to query time. Ledger presence and child intervals are not
added to this attempt interval.

## Explicit collection/import/replay

These three command names perform the same bounded, checkpointed operation:

```sh
python bin/pf.py usage import --project-root <project> --file <receipt.jsonl> --binding <binding.json> --json
python bin/pf.py usage replay --project-root <project> --file <codex.jsonl> --binding <binding.json> --timing <timing.json> --json
```

The caller must have permission to read the exact files and must establish the
binding before import. A manifest is an explicit operator/managed-driver
assertion, not evidence automatically inferred from arbitrary source payloads.
No automatic session/history discovery is provided. Files are at most 64 MiB,
JSONL records at most 1 MiB, binding/timing metadata at most 64 KiB. Larger
sources require a profile that accepts independent, verified segments.
Receipts and cursors commit in batches of at most 100 lines in one transaction.
The cursor pins the accepted prefix and binding. Repeating an unchanged source
does not duplicate facts. A changed/truncated prefix is rejected; malformed or
torn input returns an explicit error while retaining only the valid prefix.
Appending the completed tail resumes collection. Never reuse a source id for a
rotated, rewritten or different stream. Retain the original `observed_at` on
replay. A semantic revision is a separate Core ingest operation, not rewriting
an imported stream.

Synthetic binding example (replace every asserted identity with qualified data):

```json
{
  "schema_version": 1,
  "primary_records": true,
  "origin_id": "explicit-stable-origin",
  "source_id": "explicit-stable-primary-stream",
  "profile": "kimi-code-2.3.0-v1",
  "observed_at": "2026-10-22T12:00:00Z",
  "attribution": {
    "project_id": "example",
    "agent_instance_id": "agent-1",
    "session_id": "session-1",
    "provider": "kimi",
    "model": "qualified-model"
  }
}
```

Work binding is optional. If supplied, `run_id`, `assignment_id` and positive
`attempt` must all be present and demonstrated; a session/project-only source
remains project usage without task attribution. Unknown model may be omitted.

## Interactive Codex sessions

A local operator can count a primary session without starting a worker. Obtain
permission for one specific Codex rollout and verify which project and device
own it. PF never searches home directories for histories. The profile follows
the [Codex rollout protocol](https://github.com/openai/codex/blob/5724afb4a6b58ac06794e1cbae1ab4c633555245/codex-rs/protocol/src/protocol.rs).
Save the verified binding as `main.json`. In this example the PF project ID is
`example` and the session ID is `main`.

```json
{
  "schema_version": 1,
  "primary_records": true,
  "profile": "codex-interactive-v1",
  "origin_id": "workplace-a",
  "source_id": "codex-interactive:main",
  "observed_at": "2026-12-01T00:00:00Z",
  "attribution": {
    "project_id": "example",
    "agent_instance_id": "main",
    "session_id": "main",
    "provider": "codex"
  }
}
```

The following minimal synthetic `main.jsonl` shows the fields PF uses for one
ten-second turn. End each line with a newline. Expect 12 tokens, including four
cached input tokens.

```jsonl
{"type":"session_meta","payload":{"id":"main","session_id":"main","source":"cli"}}
{"type":"event_msg","payload":{"type":"task_started","turn_id":"one","started_at":1796083200}}
{"type":"token_usage_record","payload":{"thread_id":"main","session_id":"main","turn_id":"one","response_id":"r1","usage":{"input_tokens":10,"cached_input_tokens":4,"output_tokens":2}}}
{"type":"event_msg","payload":{"type":"task_complete","turn_id":"one","completed_at":1796083210,"duration_ms":10000}}
```

```sh
python bin/pf.py usage collect --project-root . --file main.jsonl --binding main.json --json
python bin/pf.py usage project --project-root . --json
python bin/pf.py usage summary --project-root . --session-id main --json
python bin/pf.py usage details --project-root . --session-id main --kind activity --json
python bin/pf.py usage replay --project-root . --file main.jsonl --binding main.json --json
```

- Bind `source_id` to `codex-interactive:` followed by the exact root thread ID.
  The `session_meta.id` and any supplied `session_id` must agree. Only primary
  `cli` and `vscode` sources qualify. Forks, attached threads, subagents, Work
  assignments and a separate `--timing` are excluded. A managed invocation
  cannot import an interactive session.
- Keep the same origin, project, binding and append-only stream on resume.
  A second origin cannot claim the same thread. Replay validates the accepted
  prefix and reconstructs any open turn. The existing byte and line limits
  apply to the entire stream. Splitting a primary session under new source
  IDs is unsupported.
- A turn contributes on completion or interruption, keyed by `turn_id`. PF
  reads `task_started` and `task_complete`, their `turn_` equivalents and
  `turn_aborted`. Only unique `response_id` receipts contribute `usage`.
  Totals are cross-checks. Older `token_count` data require verifiable
  cumulative differences or an initial total matching the last sample.
  A reset, missing receipt or missing clock can leave partial coverage.
  Review `collection.gaps` and the query's `coverage`. Unknown values stay
  null. Monetary prices are outside the accounting model.
- `execution_seconds` sums observed work by agent. `occupied_seconds` measures
  the union of observed UTC intervals. Two turns of 10 and 8 seconds with
  a pause and a 12-second attempt overlapping by 5 seconds give 30 and 25.
  Millisecond durations can differ from whole-second UTC endpoints. The
  report retains both and indicates the clock quality.

## Project timeline

Use `usage timeline` as a local operator with prior access to every requested
source. A binding, a session ID and a usage query alone grant no access.
Start with a private `sources.json`. Paths are relative to its directory.
`read_file` confirms authority over the full JSONL. Only its accepted prefix
can produce items. The first command below returns metadata. The last uses a
worker filter and returns an empty page until a matching source is added.

```json
{
  "schema_version": 1,
  "project_id": "example",
  "sources": [
    {
      "session_id": "main", "file": "main.jsonl", "binding": "main.json",
      "read_file": true, "messages": true, "tools": true
    }
  ]
}
```

```sh
python bin/pf.py usage timeline --project-root . --sources sources.json --limit 25 --json
python bin/pf.py usage timeline --project-root . --sources sources.json --session-id main --include-content --json
python bin/pf.py usage timeline --project-root . --sources sources.json --run run --task task --attempt 1 --json
```

Add individual entries from this array to `sources` only as authorized.
Use the full session IDs from your actual binding and transcript.

```json
[
  {"session_id": "main", "transcript": true, "events": true},
  {"session_id": "pf-worker-codex-7777777777777777777777777777777777777777777777777777777777777777", "binding": "exec.json", "file": "exec.jsonl", "read_file": true},
  {"session_id": "pf-worker:run:task:attempt:1", "binding": "exec.json", "transcript": true, "events": true}
]
```

A main transcript or project event stream requires the exact project and
session route in Codex presence. Transcript excerpts require SQL history.
Event logging must be enabled for journal rows. Worker sources require an
imported `codex-exec-v1` stream and its matching execution interval. The
accounting ID is `pf-worker-` plus the source ID. The chat ID carries the
run, assignment and attempt. Each needs its own entry. Use `--task` to
select both views or `--session-id` to select just one.

Messages join by session and message ID. Tool calls and results join by
session, turn and call ID. Without a common ID, PF prefers the view with
more distinct messages per turn or verified attempt. Ties favor the
transcript, then provider records, then project events. When a Codex hook
omits the turn ID, Host stores a receipt ID in the transcript. The timeline
shows `turn_id: null` and `turn_unknown` when reading that transcript alone.
In a combined view, PF keeps a message without a turn if a shared source
distinguishes it from each turn-bound message by the same author role in
that session. Otherwise it keeps the known turns and reports
`uncorrelated_message_views`. Select the transcript alone to inspect
unlinked records. Filtering by session ID selects the original session.
Where a worker event has no timestamp, `time`
is null and `attempt_window` reports the independent attempt bounds.
A missing result is marked in `coverage.gaps` for the selected items.
The subset `coverage.source_gaps` lists source limitations such as empty
journals or pending tails, independently of the task filter.

Showing excerpts requires `--include-content` and the corresponding entry's
`messages` or `tools` flag. Only short plain messages and selected scalar
fields such as `limit`, `count` and `exit_code` can appear. Raw commands,
internal instructions, reasoning and arbitrary tool output are excluded.
The timeline does not store excerpts. The standard CLI may record invocation
diagnostics. Use `--diagnostic-sink none` before `usage` where local policy
allows a read without this diagnostic record.

Repeat the same command with `--cursor` set to `pagination.next_cursor` until
it is null. A changed view, filter, grant or page size requires a fresh first
page. Limits are 16 sources, 5,000 rows per PF stream, 10,000 distinct items
per request and 1–500 items per page. The view covers authorized observations
only. Managed invocations cannot open it.
For example, passing the same manifest from a managed command or changing its
`project_id` to another project returns `usage_scope_denied` and exit code 1.

## Modern Kimi profile and qualification

The initial profile targets the modern TypeScript `kimi-code` 2.3.0 counters,
not legacy Python `kimi-cli`. Explicit import accepts a **PF qualified projection**
of primary wire occurrences, not arbitrary native wire layouts. The upstream
occurrence/session identity, primary provenance and project/Work association
must be established by the importer. Synthetic JSONL example:

```json
{"type":"usage.record","primary":true,"occurrence_id":"native-request-1","session_id":"session-1","agentId":"agent-1","model":"qualified-model","usageScope":"session","timestamp":"2026-10-22T12:00:00Z","usage":{"inputOther":40,"inputCacheRead":20,"inputCacheCreation":10,"output":3}}
```

Input total is the sum of all three input components **only when all are
present**. Session scope neither excludes a record nor proves a cumulative
snapshot. Qualified primary deltas contribute once by stable occurrence id;
summary/status mirrors and parent copies of child usage must not be projected
as new primary facts. Repeated identical occurrences deduplicate; conflicting
payloads under one occurrence id fail atomically. PreCompact `token_count` and
`estimated_token_count` are never usage. The profile
`kimi-cli-legacy-unsupported` records explicit unsupported coverage without
reading/normalizing a legacy history.

Tests include synthetic edge cases and a sanitized real managed Codex terminal
receipt. Modern Kimi mapping is source-qualified and tested synthetically; native
Kimi capture and general provider/subagent completeness remain unqualified.
Collection status conservatively remains partial;
even successfully exhausting a file returns `complete: false`.

Exit codes: 0 successful query/import, 1 invalid input/scope/unavailable store,
2 explicit partial-input/unsupported collection error, 3 replay conflict. A
missing store query is successful with an unavailable envelope. MCP, TUI,
plugins and REST are future clients of the same scoped service DTOs.
