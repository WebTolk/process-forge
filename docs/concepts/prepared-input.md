# Prepared worker input

Strict v2 egress Work enters the [managed broker](egress-engine.md). Native
preparation rejects it with `enforcement_unavailable` before copying source
material into a worker prompt. Existing v1 preparation remains unchanged.

Prepared input is the private, bounded delivery package for one validated assignment context and one attempt. ProcessForge builds it from the current ready execution contract, pinned capsule and snapshot, required sources, outputs and currently authorized resource grants. It does not create a second Work or let the worker choose a newer process, stage, source, or permission set.

The version 1 shape is defined by [`prepared-input.schema.json`](../../schemas/prepared-input.schema.json). A manifest is stored under the attempt's private runtime directory as `attempts/<attempt>/prepared-input.json`; the command and run state retain its project-relative path and `sha256:` checksum. The top-level project root is private runtime metadata. Do not copy it or resolved workplace paths into public artifacts.

## What the manifest contains

The envelope identifies `kind: pf.prepared-input`, `visibility: private_runtime`, the project/run/assignment/context and attempt, the complete prepared `input`, its fingerprint, an output baseline, and fixed inline/JSON ceilings. The input contains the objective, capsule path and byte/contract/intent checksums, pinned snapshot and process, current stage view, explicit scope/actions, output/report obligations, source records, capabilities, parameters, subagent policy, and resource grants.

The manifest is written once per attempt. Its overall UTF-8 JSON ceiling is 4 MiB. Required text inputs may include at most a 64 KiB prefix per file and 256 KiB total. An oversized or non-text input is represented by its checked project-relative reference and checksums; ProcessForge does not copy a full source tree into the prompt. Preparation checks the source's declared checksum and read scope before delivery. A larger source still needs a valid declared reference and worker authorization to read it.

Atomic publication uses a flushed temporary file and an exclusive hard link in the same directory. The runtime filesystem must support hard links; unsupported publication fails explicitly instead of leaving a partial final manifest or overwriting an existing one.

T02 resource-material verification retains its own fixed ceilings: 64 resources, 2,048 files and 32 MiB overall; 20,000 visited entries; 256 files and 8 MiB per resource; 1,000,000 bytes per file; and 2,048 generated documents / 32 MiB of generated searchable content. These limits bound resource verification and derived material, not permission to access a directory. They can cause preparation to fail before a worker starts.

A knowledge grant marked `metadata_only` contains navigation metadata and no resolved body path. It does not authorize reading the resource body or its containing root. Full-text knowledge is checked against the pinned binding, current project authorization and stage subset; the private manifest records portable references, provenance and bounded file hashes. Templates and tool grants are also matched to pinned/current selections and resolved before launch. A registry entry by itself grants nothing.

Explicit tool grants use the selected registry ID. The public snapshot keeps
only its portable `path_ref` (`registry: tools`, `id`) and a
`definition_fingerprint`: SHA-256 of the complete authoritative definition,
serialized as UTF-8 JSON with sorted keys, compact separators, Unicode preserved
and non-finite numbers rejected. Commands, private paths, status and restrictions
are covered by the digest; commands and private paths are not copied into the
snapshot. Prepare and start check pinned/current selections and reread the unique
current registry record, including revocation and drift without a refresh.

A file-backed tool retains the existing path containment and existence checks.
A command-only tool may instead receive `resolution.status: descriptor` with its
verified `entry`, including a nonempty command, only in the private prepared
input. The descriptor conveys metadata only. Templates retain their file-backed form.
Missing references/digests, ambiguous or changed identities, changed definitions
and revoked records fail closed. Existing immutable snapshots/capsules are not
upgraded in place: new tool grants require a fresh governed context.

MCP declarations are retained at `input.resources.requested.mcp` as descriptive
metadata; `input.resources.grants.mcp` is empty. Preparation does not resolve or
pin MCP connections, check their revocation or probe availability. The coding
agent's own configuration controls its connections and tool approvals. PF neither
grants that access nor changes the agent configuration or a running MCP server.
Capsule, required-source, file/action scope and filesystem checks still apply.
See [Work context](work-context.md) for this compatibility contract.

## Driver handoff and execution

Every prepared driver receives the reserved `PF_PREPARED_INPUT_FILE` and `PF_PREPARED_INPUT_SHA256` environment pointers together with `PF_WORKER_ATTEMPT`. Runtime drivers may not set these variables themselves. `runtime-driver.schema.json` describes the optional `prepared_lifecycle_wrapper` boolean and reserves these names. A driver opts into wrapper behavior through trusted driver configuration, not event data.

Manual preparation produces the same per-attempt manifest and prompt pointer but starts no process. The built-in generic-shell driver opts into `tools/prepared_executor.py`, which validates the manifest pointer, raw-byte digest, identity and size before starting the existing target argv with inherited stdin/stdout/stderr, working directory and environment. It records starting, periodic and final heartbeat state plus the durable exit contract. The wrapper does not bootstrap PF or MCP and makes no OS sandbox claim.

The worker assignment must declare `expected_report.artifact` and grant write access to that path. Preparation returns `worker_report_undeclared` when a primary Work has no worker report.

For example, the `codex-exec` wrapper delivers fixed instructions and the verified manifest. It neither rereads mutable prompt or capsule files nor grants broad directory access through `--add-dir`. A local `generic-shell` worker can run without MCP or network access. Process isolation depends on the execution environment. [Runtime drivers](runtime-drivers.md)

Immediately before launch, ProcessForge reloads and checks the attempt file and checksum, exact Work/assignment/context identity, capsule pins, input fingerprint, and current sources and authorization. A changed source, stale snapshot, revoked grant, or mismatched path blocks launch. The manifest is a delivery record, not a new authority source.

## Attempts, outputs, and collection

After migration to the Work start journal, a completed standalone assignment can replay a verified receipt from the same attempt. A first collection or a new preparation requires successful readmission through `task-start`, including for assignments closed by an earlier release.

The journal retains the release if `task-start` stops between the Assignment and Run updates. Retry `task-start` to finish readmission. The first collection commits its receipt while the Run still permits publication. A replay checks the original receipt, completion identity and output bytes. It preserves the recorded diagnostics even if the output has changed or the live worker directories have been removed.

Each deliberate prepare uses a new attempt directory and never overwrites a prior manifest. It records each required output/report baseline (missing or present with checksum, size and timestamp) and increments the attempt; a failed/retried worker does not silently reuse the old attempt. The current driver `max_retries` setting is a limit/configuration field; retry is not an automatic loop. After `ready`, `start` reuses the same prepared attempt and exact saved command. Preference changes require an explicit new prepare. A blocked launch requires repair followed by explicit prepare before another start.

Collection revalidates the prepared context and requires required outputs, including the expected report, to exist and be attributable to the current attempt. The expected report is preflighted as UTF-8 and limited to 2 MiB before the receipt is committed; output files are limited to 8 MiB each and 32 MiB total. A non-UTF-8 or oversized report fails without committing a receipt, so it can be repaired and collected again on the same attempt. An unchanged file already present in the baseline is not accepted as this attempt's output. ProcessForge writes a per-attempt collection receipt that pins output bytes. Repeating collection with the same receipt returns the prior completed result; changed output bytes are rejected. Governed collection preserves the primary lifecycle; durable receipt/completion identifiers and dead-owner recovery support interruption recovery without duplicate completion events.

Supervisor ticks distinguish an already completed capture from a fresh collection. A consistent private prepared-input, capsule, receipt and completion chain is reported as `historical_observed` and included in `observed`. The observation attests to a past collection.

The scheduled Runtime Inspector keeps a bounded, in-memory record of terminal Run headers and verified capture chains. Subsequent passes open the current files to check read permissions and metadata, then check attempt identity. A reliable change time allows Inspector to skip rereading contents. Inspector reads the current bytes after a change, with an unreliable change time, or during a periodic refresh. The body read detects any I/O error that occurs after opening the file. Restart begins with fresh observations. A manual tick rereads the proof chain. Explicit collection checks current source and output contents. The final drain uses the existing verification and recovery paths.

A first full collection can record an outstanding semantic refusal for that exact attempt. The recognized reasons are `required_source_changed`, `prepared_input_changed`, `prepared_input_context_mismatch` and `work_context_mismatch`, raised directly by the existing prepared-input checks. Arbitrary matching exception messages, filesystem/lock failures, invalid UTF-8 and unknown failures do not establish this observation. A private `collect-block-<progress-key>.json` binds the exact prepared bytes, identity, input fingerprint and capture-progress metadata. The short key only routes the lookup; the complete document must match. Every automatic observation rereads and checks that metadata. Changed capture progress permits full recovery and a separate refusal observation if that recovery encounters another stable semantic failure. Inconsistent, missing or unreadable proof retains full collection.

While a refusal is outstanding, supervisor reports `recovery_required` with task, attempt and reason, includes the task in `observed` and `failed`, and returns failure. It does not repeat the full collection, report a capture, or complete the parent Work. Restoring a source alone does not trigger automatic acceptance: use explicit `worker-run collect`, or prepare a new attempt. Explicit collect always retains full current checks. Successful capture takes priority over the old refusal; changed receipt/completion metadata also invalidates the old observation and allows full interruption recovery. A failed manual retry does not prove the previous semantic refusal resolved. Final drain remains visibly pending/failed instead of retrying the same full collection in a loop.

These are source-checkout contracts. Installed Core, Workplace and actual-host acceptance remain a separate T06 qualification; source schema validation or local smokes do not prove installed behavior.

See [Work context](work-context.md), [Work-scoped resource reads](work-resources.md), [context capsules](context-capsule.md), and [runtime drivers](runtime-drivers.md).
