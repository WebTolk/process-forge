# Project Context Snapshot

Project context snapshot is the computed operational map for a ProcessForge
project. It is created during project init or project refresh and is read at
session start before broad package or template scans.

`project-context-check --json` computes `snapshot_sha256` from the exact bytes
it parses for the snapshot ID, status, reasons and policy action. This includes
the original line endings. If a refresh replaces the file during the check,
the response still describes the version read by that check. Run the command
again to check the replacement.

## Context And Search Readiness

Project initialization, context refresh and refresh-only repair compute or
validate project context and observe the existing workplace search index. First
and repeated calls do not build, rebuild, queue or wait for document indexing.
They remain usable in file-only mode without a running PF App Server.

These states answer different questions:

| State | Meaning |
| --- | --- |
| Context freshness and required-resource readiness | Whether current project inputs and required resources permit the requested work. |
| Search observation | Whether the derived workplace index is available: `missing`, `stale`, `building`, `degraded` or `fresh`. |
| Authorized coverage | Whether that index contains the resources selected for this project; physical freshness alone does not prove useful coverage. |

A fresh context can coexist with a missing or incomplete search index. Search
unavailability does not bypass required-resource checks, current access, Work
identity or stage restrictions. If a requested operation requires search, its
search dependency must still be satisfied.

Observation reads catalogue/index metadata with `verify_files=False`; it does
not scan document contents. Context validation still reads the current sources
it needs. Selected Work material verification may read and hash authorized
files; that is access/material validation, not workplace document indexing.
External document edits are detected during explicit fingerprint verification
or maintenance, rather than by every context refresh.

Request separately authorized workplace maintenance when search is unavailable:

```bash
python bin/pf.py search-index-maintain --workplace <workplace> --apply --json
```

A project context or project Work does not authorize this workplace operation.
Refresh does not start or repair infrastructure. Alpha4 supplies an explicit
manual adapter and a cold callable for a future scheduler; periodic Runtime
scheduling is not delivered. See [Resource Search Index](resource-search-index.md)
for storage, scoped commands and recovery behavior.

Default paths:

```text
.pf/contexts/project-context.snapshot.yaml
.pf/contexts/project-context.snapshot.md
.pf/contexts/project-context.snapshots/<snapshot-id>.yaml
.pf/runtime/cache/workplace-context.snapshot.yaml
```

Commands write these files under `.pf/`; root-level context files are not the
canonical layout.

## Machine Sources

The snapshot is computed from structured sources:

- workplace and project manifests
- package and process definitions
- tool, MCP, and template registries
- assignment YAML front matter or assignment YAML
- project scan results and capability resolution

Markdown reports, logs, handoffs, reviews, and ADRs remain useful context, but
they are not the stable machine merge source. If Markdown conflicts with a
locked hard policy from the snapshot, the hard policy wins and the agent records
a conflict note or telemetry event.

## Required Fields

The YAML snapshot records:

- generated `id`
- `generated_at` and `valid_until`
- `context_requirements` copied from the project manifest
- `resolved_parameters` and `parameter_resolution` for effective structured
  parameter values
- `resolved.knowledge_resources` with instance ids, versions, generations, and fingerprints
- `freshness` and `reproducibility`
- refresh policy
- project identity
- observed `project_classification`, including status, matched classifier/rule
  ids, project types, platforms, and tags
- flow root and manifest paths
- source fingerprints
- resolved hard policies and preferences
- required and optional capabilities
- selected processes, packages, templates, tools, and MCP entries
- `active_resource_profile`, `execution_route`, and `capability_resolution`
- required capabilities, provided capabilities, satisfied requirements, and
  unsatisfied requirements as opaque ids
- `available_platform_contracts`, `selected_platform_contracts`,
  `platform_stack`, and `platform_selection`
- `workplace_coordination` with project mode, workplace default mode, effective
  mode, Director availability, and Director-required/inbox metadata
- session startup read order

The runtime workplace snapshot may contain local tool or MCP availability state.
It lives under `.pf/runtime/cache/` and is private.

## Resolved Parameters

Project context snapshots include the effective `resolved_parameters` tree and
a `parameter_resolution` block with source records, provenance, conflicts, and
status. The resolver starts from structured workplace parameters by default and
does not parse `AGENTS.md` as parameters.

Parameter merge is domain-neutral: maps merge recursively, scalar values are
replaced by more specific layers, lists of objects with `id` merge by `id`, and
lists without item ids are replaced.

Snapshots record source fingerprints for structured parameter files so changes
to workplace or project parameter sources make the snapshot stale. The Markdown
snapshot summarizes parameter namespaces and source/conflict counts; the YAML
snapshot carries the effective tree for agents and tooling.

Assignment capsules resolve assignment-level `parameters` over the pinned
project snapshot. This lets a task temporarily select or override a stand,
render preset, accounting profile, publication channel, or any other structured
parameter without changing the project snapshot.

## Platform Selection

Meta-project types such as `agent-workspace`, `brownfield-workspace`, and
`meta-workspace` can expose available platform contracts without selecting one
platform stack. In that case `selected_platform_contracts` and `platform_stack`
are empty, and `platform_selection.status` is `not_applicable`.

For ordinary projects, selected contracts are recorded in both
`selected_platform_contracts` and `platform_stack` only when workplace/project
data or an active project classifier declares a platform. Core does not infer a
platform from concrete technology filenames.

Use:

```bash
python bin/pf.py project-context-refresh --project-root <project-root>
python bin/pf.py project-context-check --project-root <project-root> --session-start --json
```

See [Project Context Lock Model](project-context-lock-model.md) for resource
versioning modes and capsule pinning rules.

## Evolve And Updates

When a reviewed knowledge package release from the evolve loop is applied
through the update system, impacted project context snapshots follow the normal
freshness policy. ProcessForge does not refresh snapshots silently; session
start and `project-context-check` report whether the snapshot is fresh,
fresh_with_updates, stale, or broken.
## Specializations And Overrides

Project-context snapshots record selected specializations and project overrides
as part of the effective context. The snapshot stores resource ids, source
paths/refs, base hashes, override hashes, merge modes, effective fingerprints,
activation or exclusion reasons, and conflicts. It must not embed full knowledge
package content.

Freshness includes specialization definitions, specialization registries,
project specialization overrides, project overrides, active tool/MCP/template
registries, active project classifiers and their observed result, process
definitions, and selected platform contracts. Existing
capsules remain pinned; new sessions should refresh or report stale context
according to policy.

## Concrete Source Reads

Core `ProjectSnapshotSourcesReader` collects the existing ordered source
fingerprints for both snapshot assembly and freshness checks. It reads current
bytes on each operation, preserves missing records and private display refs,
and retains existing duplicate records and extension filters. For a structured
`workplace.manifest` declaration, the snapshot and Work operations use the same
project metadata reader. Relative paths start at the project root. If the manifest
is missing there, the reader checks the path relative to the local configuration
directory, as used in older installations. Snapshots and `doctor-project` also
recognize historical raw-text references in those configurations. Active
official packs use the shared `OfficialProcessPackReader` with the existing
list-only registry selection.

This reader supplies inputs; snapshot creation/persistence, resource generation
checks, readiness and freshness policy retain their existing owners. It does
not grant access, refresh contexts or change immutable capsules. The compatible
CLI helpers delegate to Core without changing snapshot schemas or commands.
