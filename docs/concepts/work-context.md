# Work context and execution contract

For resuming existing Work by exact identity and cancelling mistaken Work, see [Work continuation](work-continuation.md). Continuation references the original capsule; it does not rebuild it.

ProcessForge source now uses one shared context builder for governed Work capsules and the `assignment-capsule` command. The existing capsule envelope stays version 1; new capsules add a versioned `execution_contract` block. This block makes the assignment’s intent and permissions explicit in a form both creation paths can validate. It does not replace the run/assignment journals or make the worker’s filesystem an OS sandbox.

See [Work and Execution Contract](work-execution-contract.md) for the wider vision-alignment contract, [context capsules](context-capsule.md) for the envelope and launch role, and [Work-scoped resource reads](work-resources.md) for T02’s pinned resource material and current-access rules.

## What the block records

Explicit operator egress intent creates `contract_version: 2`, binding the
policy, detector implementation, recipient, purpose, minimum enforcement and
budgets. v1 stays unchanged and cannot claim strict egress. See the
[managed egress engine](egress-engine.md) for creation, successors and qualification.

`execution_contract.contract_version: 1` includes:

- identity (`project_id`, `run_id`, `assignment_id`, `context_id`) and the normalized assignment-intent checksum;
- pinned project snapshot and process identity, plus selected resource ids and a digest of their T02 bindings;
- explicit file scope, allowed and forbidden actions, immutable required-source checksums, and output/report obligations;
- required and optional capability records, workspace grants, resolved stable parameters, coordination restrictions, source budgets, and readiness blockers.

The assignment-intent digest covers the objective, execution security mode, permissions, sources, context-artifact declarations, outputs, capabilities, workspace access, process/specialization choices, and coordination restrictions. A change to these facts needs a successor context. Stage, status, stage history/evidence, timestamps, result, retries/session identity, and provider/model/reasoning or diagnostic preferences are lifecycle or execution preferences; they do not redefine that intent. A changed required immutable source is separately detected by its recorded checksum.

Stage obligations are derived from the pinned process and the assignment’s current stage. Moving to another stage must not rewrite the capsule or silently select a newer snapshot. The outer capsule remains the byte-pinned record for governed Work; the contract’s own checksum detects internal changes and malformed content.

## Scope, actions, and outputs

Paths in the public contract are project-relative. Private absolute paths are rejected. A read or write requires both an allowed action and a matching allowlisted path; forbidden actions and paths win. An empty allowlist grants nothing. Ownership metadata cannot widen an empty `allowed_files` list. `write_artifact` is limited to `.pf/artifacts/` and still requires a matching allowed path. Required outputs describe obligations: they do not grant permission to write their paths.

When actions are omitted, the builder derives a conservative set from the declared execution mode and path scope. Analysis/read-only/planning modes cannot gain `write_product` through defaults or contradictory flags. ProcessForge’s own journal and evidence writes are service operations, not additional worker file permissions. The contract describes permission policy; it does not enforce a kernel-level sandbox around arbitrary tools.

## Inputs and readiness

`required_sources` and assignment `input_artifacts` declare project-relative input
files. Repeated declarations cannot discard an earlier checksum; conflicting
checksums produce `required_source_conflict`. Review, completion and handoff
obligations are also part of immutable intent. Malformed execution modes and
permission booleans fail validation instead of enabling capabilities by coercion.

Required immutable inputs are regular project files captured with byte checksums. The current limits are 128 files, 1 MiB per file, and 8 MiB total. Paths must stay within the project and cannot traverse symlinks; missing, changed, unreadable, special, oversized, or over-budget sources produce explicit blockers. Assignment and snapshot references remain in the envelope for navigation and lifecycle, not as self-hashed immutable source bytes. Mutable context artifacts are declarations, not frozen corpus snapshots.

Required capabilities are resolved against declared providers. Missing required capabilities block worker preparation; missing optional capabilities are retained as optional. The contract records readiness and specific blockers at creation, and worker preparation revalidates the contract, required sources, and required capabilities before it launches. Capability readiness is a declaration/provider check; it does not guarantee that an external executable or service will remain available.

## Standalone assignments and legacy capsules

A Work identity also requires a matching persisted Run and exact assignment
membership. A claimed run id alone is insufficient. During governed creation the
same check uses the service's new in-memory Run before it is persisted. Reuse and
worker preparation check persisted membership and any recorded capsule byte pin.

A legacy task-batch Run with no process pin can explicitly create a new complete
assignment capsule. That one-time capture is marked `legacy_run_new_context` in
its process pin; future reuse uses the captured definition. A present but corrupt
Run pin is blocked. This does not rewrite an older capsule or migrate the Run.

A standalone assignment without a run has `identity.kind: assignment`. It can produce a readable assignment context, but it is not represented as a governed Work; readiness records the missing Work/process identity. Worker preparation requires a ready complete contract and will request a successor Work when the assignment cannot satisfy that condition.

Older capsules without `execution_contract` remain readable as legacy records. Missing permissions are never inferred as broad access: restricted preparation reports `legacy_contract_incomplete` and asks for a successor context. Unknown contract versions fail explicitly. Capsule creation never overwrites an existing immutable capsule; `--force` can affect the separate overlap check, but does not replace a context. Preserve the old capsule and create a new governed successor when intent changes.

## Explicit local Work creation scope

`work-start --scope-file <json>` accepts explicit local operator input before the
normal immutable capsule and pinned Run are created. The UTF-8 JSON is at most
64 KiB, with `schema_version: 1` and an `assignment` object. Supported fields:
`allowed_files`, `allowed_read_files`, `forbidden_files`, `allowed_actions`,
`forbidden_actions`, `execution_mode` (legacy mode name or Assignment mode object), `required_sources`,
`required_outputs`, `expected_report`, `ownership` (owner_id, role, writer),
`workspace_access`, `reservation_paths`.

Use `assignment.reservation_paths` for additional files or masks. A path is
relative to the project root or absolute on the current device. An absolute
path inside the project and its project-relative spelling share one reservation.
An external file or mask competes only with other Work in the same project.
Each new reservation rejects `.` and `..` components, including `src/./a.php`,
with `reservation_path_invalid`. Matching is lexical and also covers future files.
Reserving a path grants no read or write access. Capsule permission paths remain
project-relative.

Output records require an id and project-relative path. Actions are read,
write_artifact and write_product. Existing normalization, readiness and overlap
checks apply. Omitted input retains conservative defaults; objectives imply no
file grants. MCP `pf.work.start.scope_intent` forwards the same declaration to Core.

Core admits the complete write scope in the project database. A successful scoped
start returns `write_scope_admission: allowed`. If another Assignment holds a
matching path or glob, Core returns `action: blocked`, `reason: write_scope_overlap`,
the requested `blocked_paths` and the matching owner and scope in `conflicts`.
Wait for the owner to finish or revise the task scope. Retry through the normal
Work entry point. Core reserves and releases the paths automatically. Read-only
references can coexist. Intermediate stages and retries retain ownership.

Core commits the immutable start intent and active paths before publishing the
Run, Assignment and capsule. An interrupted start resumes the same identities.
Terminal completion and verified cancellation release paths by owner and
capsule checksum. Historical path declarations remain queryable. An active
physical execution keeps its paths until Core can confirm release. An explicit
verified handoff of overlapping paths retires the previous capsule’s write
authority in the same transaction that grants the successor its scope. The operator
can then cancel the retired Work with its original selectors and capsule checksum.
Core refuses a transfer from an untracked standalone Assignment. Complete it before
retrying. Unknown physical execution coverage also keeps the reservation in place.
A blocked final transition retains its completion intent for retry.

During start recovery, task commands cannot create the reserved identity or change
its Run or Assignment until publication finishes. Import validates historical handoffs
before assigning live owners. A path rebuild checks overlaps across all active owners
before committing. On the first Work start or project context refresh under the updated
Core, PF imports the existing Run and Assignment YAML journals into the project
database, including standalone assignments. The archive keeps the original bytes,
their checksums and ordered membership. Starts look up normalized objectives and
active standalone writers through SQL indexes. Current Core writers publish changes
through the same project archive. Legacy YAML files remain available for backup.
An operator can migrate a specific project with `work-start-storage --project-root .
--apply`; the `history` section reports Run, Assignment and membership counts.
An unreadable directory or malformed source blocks migration. Restoring access or
correcting the source permits an atomic retry. External integrations can atomically
replace a standalone Assignment file under its original ID and Run. Core detects
the replacement before the next admission, including completion and reopening.
Before admitting a write scope or reserving a physical execution slot, Core checks
the Assignment names and external file identities even if the directory timestamp
has repeated. Unchanged archived documents need only filesystem metadata. A change
during reconciliation can defer admission until the next consistent read.
Use the Core API for coordinated publication. For an in-place edit to an already
completed Assignment, use the Core writer or an explicit `--apply --rebuild-paths` rescan.

On the first import, a terminal Run member establishes that its previous attempt
was released. If its Assignment file is missing from an active Run, the journal
keeps that release by Run and Assignment ID and binds it to the restored
Assignment when the file becomes available. An active standalone file can also
come from an external writer.
Older versions left no record distinguishing a file prepared by Core from a
restored copy with the same bytes and timestamps. On upgrade, an active legacy
Assignment keeps its declared paths, including after an interrupted start.
Retry the original `task-start` to complete readmission and enable a new attempt.
If the older catalog has already saved the reopened Run member and cleared its
release, the upgrade preserves that admission. If SQLite still records its completion, run `task-start`
once after upgrading, even if the files are active and the event log shows a
previous start. Older start events did not identify the Run revision they reopened.
Core now archives the active Run member and its Assignment in the transaction
that releases the fence, including for Assignments with no declared paths.
When Core observes a completed Run, each associated standalone Assignment needs
its own successful `task-start` before its first collection or next attempt.
Core also identifies owners through the Assignment's `run_id` and existing
attempts when an older Run has an incomplete member list. A refused worker
operation preserves any completion it observed, including another member's.
When only one member completes, the other active members keep their admission.
The first receipt is published while Core holds both the SQLite writer and the
tracked document lock. A concurrent Run closure either precedes that receipt
and blocks it or follows the accepted receipt.
Core records the identity and digest of each temporary file before its
atomic publication. A pending start and subsequent iteration notes therefore
stay provisional until readmission succeeds. A restored copy owns its declared
paths even when its bytes match.

Operator `--apply` can recover an interrupted readiness marker
when its matching database and storage fence are intact.

Before publishing terminal state or events, Core verifies physical quiescence and
fences late launches in SQLite. An interrupted terminal operation can replay the
same decision. Standalone physical launches check managed reservations in the
transaction that claims the execution slot. Standalone capsule creation also
respects a pending Work identity. A reviewer with artifact-only write access
reserves reports inside `.pf/artifacts/` and can share source files for reading.

The first start on an upgraded project imports existing start journals under
the project start lock. Run all writers on the upgraded Core. Operators can use
`work-start-storage --project-root .` to inspect legacy journals or audit the
SQL history, `--apply` to import explicitly and `--apply --rebuild-paths` to
repair derived path rows. Back up and restore the project database together
with its matching private Work files and capsules.

Older Windows versions could store the same reservation spelling for both `İ`
and `i` followed by a combining dot. During upgrade, Core retains every
possible spelling for that owner. For very long ambiguous names it uses a
conservative pattern. New reservations preserve the distinction. If two old
owners overlap, Core reports the conflict and blocks physical starts. Once a
quiescent owner completes or is cancelled, retrying the start completes migration.

Optional `assignment.workspace_access` records resource requests and advisory MCP
declarations in immutable intent and the capsule. It accepts only
`knowledge_resources`, `templates`, `tools` and `mcp`, each a list of at most 64
distinct public IDs. An ID is at most 256 ASCII characters, with lowercase letters
or digits separated by single dots, underscores or hyphens; an optional colon
qualifies `package-id:resource-id`. For example:

```json
{"schema_version": 1, "assignment": {"workspace_access": {
  "knowledge_resources": ["docs.python-practices:root"],
  "tools": ["python-pytest", "python-ruff"]
}}}
```

For `knowledge_resources`, `templates` and `tools`, resource IDs must be available
and selected in the project's snapshot; this example uses the registered
`docs.python-practices:root` resource.
Combine this fragment with the explicit file/action scope required for the Work.
Omitted groups, `{}` and empty lists request no resources. Unknown groups,
duplicates, wrong types, wildcards, private paths, raw command definitions and
object references (including `path_ref` and native-maintenance requests) are
rejected by this creation API. Existing assignment APIs retain their reference
formats. Requests grant no access by themselves: for these three resource groups,
snapshot availability, admission, resource bindings, revocation and native
preparation checks still apply. No resource is inferred from the objective or
available registry. Retrying the same
objective with changed resource intent returns `scope_intent_mismatch`; it never
widens the existing capsule.

`workspace_access.mcp` is descriptive metadata, not authorization for host tools.
Its declarations remain normalized and immutable and are retained in prepared
input at `input.resources.requested.mcp`. Worker preparation does not resolve or
pin MCP connections, check their revocation or probe their availability;
`input.resources.grants.mcp` is empty. Each coding agent's own configuration
controls its actual MCP connections and tool approvals. PF declarations neither
grant nor control that availability, and preparation changes no agent configuration
file or running MCP server. Capsule, required-source, file/action scope and
filesystem checks remain in force. This compatibility behavior retains the MCP
fields and catalogs; their removal is separate future work.

Supplied modes are normalized into the persisted Assignment object before immutable
capture; omitted modes keep existing creation defaults. Existing legacy Assignments
and capsules are not rewritten on retry. Object flags retain their boolean values
and additional mode metadata; effective permissions still follow the shared checks.

Before publishing the new Run, Assignment or capsule, `work-start` also checks
the effective permission readiness derived from the normalized execution mode
and scope. For example, an implicit implementation scope that omits
`write_product`, an empty grant set, or a contradictory deny returns a blocked
result instead of creating Work that is immediately unusable.

An optional `predecessor` contains run_id, assignment_id and sha256-prefixed
capsule_checksum. It records lineage, not automatic ownership transfer. Explicit
`predecessor_handoff` may name an existing `.pf/handoffs/` document authorizing
serial ownership transfer from that verified predecessor only. The operator must
ensure the predecessor stopped writing. Its capsule and the handoff hash are
checked by overlap validation; other writers and forbidden paths remain blockers.
Old assignments and capsules are unchanged. Repeating the same objective/intent
continues Work; changed scope returns `scope_intent_mismatch` and requires a new
objective. After a timeout, retry by checking the exact returned identity or by
reusing the same objective and intent; do not blindly create a wider successor.
Malformed/unready declarations fail before new Work records publish.

A handoff stored under artifacts may be pinned through `required_sources`; it is
not a `predecessor_handoff` ownership-transfer document.

## Request-local YAML parsing

Core context and Work start/state/transition, including their MCP request, share
a bounded cache of parsed YAML for that synchronous request only. Exact document
text and the safe loader type identify entries; returned values are independent
copies. When available, PyYAML's CSafeLoader is used, otherwise SafeLoader.
The cache holds at most 1024 documents, 8 MiB of UTF-8 input and 512 KiB per
document. Larger inputs are still parsed without retention.

File reads, source hashes, capsule pins, current access, identity selection and
stage validation still run. There is no cross-request cache or metadata-only
freshness shortcut. Repeated loader calls therefore remain visible even when
their parsing is reused. Private diagnostic/trace profiles can record
`work.request.yaml` counts and `work.request` spans; they do not write MCP stdout
or contain document contents or paths. After a timeout, inspect the exact durable
Work identity before attempting another creation.

`YamlDocumentReader` supplies the same live-reading boundary to Core and the
process catalog, including the mapping-only fallback when PyYAML is absent.
Strict reads retain the `FAIL: ... is invalid YAML` error; parser-specific
location formatting can differ between safe loader implementations.
`WorkInventory` shares sorted raw Run discovery and Assignment reads between
Garage and lifecycle. It does not cache directories or documents, select Work,
interpret permissions or merge their different missing/legacy record rules.
Every inventory call sees current files. Selection uses the canonical exact-pair
rule below; other requests retain catalog precedence and full-history
identity/ambiguity checks.

### Canonical exact Work selection

After the existing session-binding and selector validation, a complete Run and
Assignment pair can be selected without enumerating historical Work. This also
applies to a pair returned by verified session binding; explicit selectors still
take precedence over session lookup. The canonical documents must declare the
requested IDs, the Assignment must belong to that Run, and the existing shared
membership validator must confirm exactly one matching task reference, its
canonical Assignment path if recorded, and compatible processes. Its existing
unpinned legacy-container process exception is preserved.

A positively verified pair is authoritative over inconsistent aliases in other
historical Runs and is isolated from unrelated historical read failures. This is
an intentional correction to historical first-match behavior for a verified
exact pair. An incomplete selector or unsuccessful canonical proof uses the
existing complete catalog, including legacy identity derivation, duplicate
ambiguity, activity/pending-completion handling, and historical first matches.
If the shared validator cannot load because optional PyYAML is absent, canonical
authority remains unproved and the existing catalog path is used.

Successful canonical selection performs four live reads: Run, Assignment, then
Run and Assignment again. The final full documents, including unknown fields,
are returned only after repeating the identity, membership and process proof.
Non-identity changes visible in those final reads are returned. A missing,
malformed or incompatible final document fails with `work_identity_mismatch`;
it cannot return a preflight body or restart catalog discovery. Selected-reader
exceptions propagate unchanged at either read boundary. They are not swallowed
as speculative failures or converted into successful selection through fallback.
Consequently, failed canonical proof can add two raw reads before the old catalog
path, while a verified pair avoids inventory enumeration even with an injected
reader. There is no persistent index or cross-request cache.

Selection proves the pair only. State still checks the requested context and
current intent/access after selection. Transition retains its Run lock, locked
document reloads, contract and process-pin checks, cancellation recovery and
pending-completion replay/error handling in their existing owners.

## Qualification boundary

These behaviors describe the current source checkout. They do not claim that an installed Core or a real host has been qualified. Installed and host integration acceptance belongs to T06; source-level smokes and schema checks are not a substitute for that boundary.
