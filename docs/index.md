# ProcessForge Documentation

![ProcessForge workplace layout](assets/processforge-architecture.svg)

Start from the top-level operating model: ProcessForge is installed once as a
tool, a workplace is the machine-level home for reusable resources, and each
repository keeps `.pf/` process state and a root `AGENTS.md` entry contract.

The required initialization order is workplace first, workplace resources
second, and project onboarding third. Use guided workplace setup by default for
human-led machine setup. Use the fully automatic path only when the operator
provides explicit paths and choices.

**1.4.0** · [Install a new Core](getting-started/installation.md) · [Upgrade an existing Workplace](releases/1.4.0-migration.md) · [Release notes](releases/1.4.0.md)

## For Humans

- [Top-level README](../README.md)
- [Quickstart prompts](../QUICKSTART.md)
- [Requirements and memory planning](requirements.md)
- [Installation](getting-started/installation.md)
- [Guided workplace setup](getting-started/guided-workplace-setup.md)
- [Initialization order](getting-started/initialization-order.md)
- [Workplace vs project](concepts/workplace-vs-project.md)
- [Resource authoring](getting-started/resource-authoring.md)
- [Project onboarding](getting-started/project-onboarding.md)
- [Built-in process stages](processes/built-in-processes.md)

## For AI Agents

- [Architecture decisions and their revision history](architecture/README.md)
- [Requirements and optional infrastructure](requirements.md)
- [Agent command runbook and prompts](getting-started/agent-prompts.md)
- [Guided workplace setup agent prompt](../prompts/guided-workplace-setup-agent.md)
- [Automatic workplace initialization agent prompt](../prompts/workplace-initialization-agent.md)
- [Project onboarding agent prompt](../prompts/project-onboarding-agent.md)
- [Release checklist](release-checklist.md)
- [Validation](validation/validation.md)

## Getting Started

- [Requirements](requirements.md)
- [First run](getting-started/first-run.md)
- [Installation](getting-started/installation.md)
- [Initialization order](getting-started/initialization-order.md)
- [Workplace initialization](getting-started/workplace-initialization.md)
- [Guided workplace setup](getting-started/guided-workplace-setup.md)
- [Project onboarding](getting-started/project-onboarding.md)
- [Agent command runbook and prompts](getting-started/agent-prompts.md)
- [Create your first process](getting-started/create-your-first-process.md)
- [Task batch workflow](getting-started/task-batch-workflow.md)
- [Built-in process stages](processes/built-in-processes.md)
- [Multi-agent orchestration](getting-started/multi-agent-orchestration.md)
- [Runtime driver and supervisor quickstart](getting-started/runtime-driver-supervisor.md)
- [Runtime autostart and MCP client setup](getting-started/runtime-autostart.md)
- [Quick getting started path](getting-started.md)
- [Russian documentation](ru/index.md)

## Authoring

- [Reusable templates](authoring/reusable-template-authoring.md)
- [Knowledge packages](authoring/knowledge-package-authoring.md)
- [Platform contracts](authoring/platform-contract-authoring.md)
- [Knowledge resource navigation](concepts/knowledge-resource-navigation.md)
- [Process authoring](authoring/process-authoring.md)
- [Authoring parity](authoring/authoring-parity.md)
- [Backfill existing processes](authoring/backfill-existing-processes.md)
- [Resource authoring](getting-started/resource-authoring.md)
- [Task batch execution](authoring/task-batch-execution.md)

## Concepts

- [Agent entry and compatibility](concepts/agent-entry.md)
- [Project flow root](concepts/project-flow-root.md)
- [Session bootstrap](concepts/session-bootstrap.md)
- [Global agent section](concepts/global-agent-section.md)

- [Workplace vs project](concepts/workplace-vs-project.md)
- [Path constants](concepts/path-constants.md)
- [Context resolution](concepts/context-resolution.md)
- [Cascade merge](concepts/cascade-merge.md)
- [Package roots](concepts/workplace-resources.md)
- [Package roots overview](concepts/package-roots.md)
- [Project snapshot](concepts/project-context-snapshot.md)
- [Project snapshot overview](concepts/project-snapshot.md)
- [Hooks and events](concepts/processforge-events.md)
- [Hooks and events overview](concepts/hooks-events.md)
- [Runtime model](concepts/runtime-model.md)
- [Durable execution](concepts/durable-execution.md)
- [Human-in-the-loop (HITL)](concepts/human-in-the-loop.md)
- [Garage Core](concepts/garage-core.md)
- [Declarative process execution](concepts/declarative-process-execution.md)
- [PF Runtime MCP facade](concepts/runtime-mcp.md)
- [Agent session model](concepts/agent-session-model.md)
- [Project coordination modes](concepts/project-coordination-modes.md)
- [Runtime drivers](concepts/runtime-drivers.md)
- [Process supervisor](concepts/process-supervisor.md)
- [Director, ledger, inspector, and worker boundary](concepts/director-ledger-inspector-boundary.md)
- [Platform inheritance](concepts/platform-inheritance.md)
- [Process definition, run, task, iteration](concepts/process-definition-run-task-iteration.md)
- [Semantic parity](concepts/semantic-parity.md)
- [Runs, tasks, and iterations](concepts/runs-tasks-iterations.md)
- [Multi-agent orchestration](concepts/multi-agent-orchestration.md)
- [Known limitations](known-limitations.md)

For everyday work, start with [Garage and governed Work](concepts/garage-core.md).
Use [continuation](concepts/work-continuation.md) to resume a selected Work after a
session change. The [agent runbook](getting-started/agent-prompts.md) includes
the CLI path when MCP is unavailable.

## Developer And Maintainer Reference

These pages explain implementation and validation; they are not setup steps:

- [Python Core architecture](concepts/python-core-structure.md)
- [Document reads and cache boundaries](concepts/document-reads.md)
- [SQLite journal storage and migration](concepts/hook-journal-sqlite.md)
- [Development audit evidence](audits/canonical-work-selection-20261016.md)
- [Two-device measurements and Core documentation audit, November 2026](audits/core-measurements-20261120.md)
- [Validation](validation/validation.md)

## Layer Order

1. Workplace device: computer, laptop, server, or runner host.
2. ProcessForge tool root: CLI, schemas, processes, docs, templates, checks.
3. Global workplace resources: knowledge packages, reusable templates, tools,
   MCP providers, platform contracts, roots, registries, runtime data.
4. Project `.pf/` layer: selected resources, project context, assignments,
   runs, tasks, iterations, artifacts, reviews, handoffs, hooks.

Platform contracts are composition manifests. They can model a single platform
or a parent/child stack and connect the resources needed by a concrete project.
Process definitions remain platform-agnostic process mechanics.

## Release And Validation

- [Check the local version or the remote channel](concepts/processforge-self-update.md)
- [Apply Core and package updates](getting-started/update-system.md)
- [Repair an interrupted Core update](concepts/core-update-manifest.md#recovery)
- [Back up and migrate existing journals](concepts/sqlite-journal-maintenance.md)

- [ProcessForge 1.4.0 release notes](releases/1.4.0.md)
- [Upgrade from 1.3.1, recover Core and check SQLite](releases/1.4.0-migration.md)
- [Known limitations](known-limitations.md)
- Earlier releases · [1.3.1](releases/1.3.1.md) · [1.3.0](../release/1.3.0/notes.md) · [1.2.0](releases/1.2.0.md) · [1.2.0 migration](releases/1.2.0-migration.md)
- [Release checklist](release-checklist.md)
- [Release publishing](maintainers/release-publishing.md)
- [Initial release notes](releases/initial-release.md)
- [Validation](validation/validation.md)
