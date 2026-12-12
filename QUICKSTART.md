# ProcessForge Quickstart Prompts

This quickstart is for people. Copy one prompt into your AI agent. The agent
should use the complete command runbook in
[docs/getting-started/agent-prompts.md](docs/getting-started/agent-prompts.md).

Already using ProcessForge? Follow the [upgrade guide](docs/releases/1.4.0-migration.md)
before returning to these prompts. Keep the existing Workplace and project
bindings. A fresh setup is for a new installation.

## One-time workstation setup

First follow the [installation guide](docs/getting-started/installation.md)
and check the [requirements](docs/requirements.md). You can use the Python CLI
without MCP or a background service.

If your agent supports stdio MCP, configure its client to launch the PF server
with the installed Python interpreter and the workplace path. The client starts
one process for each connection. The [MCP setup guide](docs/getting-started/runtime-autostart.md)
gives the command and arguments. The CLI also works directly.

If your Forge workplace needs a background service on Windows, install its Runtime task.

```powershell
python <processforge-root>/bin/pf.py runtime autostart install --workplace <workplace-root> --apply
```

Garage does not need Runtime autostart. After setup, open the project in your
agent, read its root `AGENTS.md`, and use the current context and governed Work.
See the [agent runbook](docs/getting-started/agent-prompts.md) for the full cycle.

| | Garage | Forge |
|---|---|---|
| Runtime service | Optional for local CLI and Garage MCP | Required for the Forge MCP backend |
| MCP | Host starts stdio when selected | Host starts stdio and connects to Runtime |
| Ledger session | Project context and Work operations accept project/Work selectors | Session views require a bound Ledger session |
| Host event hooks | Optional collection via `runtime.garage_hooks` | Setup on an `organized` workplace depends on the installed adapter and host. [Hook support](docs/guides/forge-init-hooks.md) |
| Director | No | Yes when coordination requires it |
| Runtime autostart | Not needed | Optional when using the service |

## 1. Prepare The Tool

```text
Prepare ProcessForge on this machine. It is located at <processforge-root>.

Inspect the README, docs/requirements.md and the installation guide. Use
docs/getting-started/agent-prompts.md as the operational command runbook.

Verify that the distribution root is usable and tell me the exact path I should
use as <processforge-root>.
```

## 2. Set Up A Workplace By Guided Dialogue

```text
Initialize ProcessForge in step-by-step mode. It is located at
<processforge-root>.

Use explicit paths for the ProcessForge distribution, workplace, optional
global agent root, and project roots. Do not treat the current working directory
as a project unless I explicitly select it for project onboarding.
```

The guided setup command family is `workplace-setup start`,
`workplace-setup review`, `workplace-setup apply`, and
`workplace-setup status`.

## 3. Fully Automatic Setup

```text
Initialize ProcessForge in fully automatic mode. It is located at
<processforge-root>. First inspect the current AGENTS.md and setup skills.

Use explicit paths for the ProcessForge distribution, workplace, optional
global agent root, and project roots. Do not treat the current working directory
as a project unless I explicitly select it for project onboarding.
```

In automatic mode, the agent first explains what is where and what role it has,
proposes a setup scenario, gets approval, and only then applies changes.
An agent configuration directory can supply shared instructions or knowledge.
Choose project directories explicitly when onboarding.

## 4. Create Shared Resources

```text
Create shared ProcessForge resources for this workplace.

Ask which resources are needed: knowledge packages, reusable templates, tools,
MCP providers, platform contracts, or all of them.

Work dependency-first. Register tools and MCP providers, create or import
knowledge packages, create reusable templates, then create platform contracts
that compose those resources for a concrete project context.
```

## 5. Onboard A Project

```text
Onboard this repository into ProcessForge.

Inspect the repository first, choose a conservative project type, connect it to
the existing workplace, and first verify that required workplace resources are
already present or explicitly out of scope.

Create the project-local .pf state and root AGENTS.md, read the entry contract,
run doctor-project, refresh the project context, and summarize what ProcessForge
now knows about the project. Run project-context-check and confirm whether the
snapshot is fresh, fresh_with_updates, stale, or broken.
```

## 6. Compose A Platform Stack

```text
Compose a project platform stack in ProcessForge.

Use platform contracts as composition manifests. If the stack has a parent and
child platform, model the parent/child relationship in extends or
requires.platforms. Connect knowledge packages, templates, tools, MCP providers,
capabilities, processes, coding standards, and project type hints by id. Run the
platform doctor and then refresh the project context snapshot.
```

## 7. Start A Run

```text
Immerse yourself in this project using .pf and complete the task in task.md.

Use the normal ProcessForge path: pf.context, then pf.search and pf.resolve
when authorized knowledge is needed, then pf.work.start for substantive work.
Follow the selected assignment/capsule and complete its artifacts, review,
checks, and handoff. Do not install or repair Runtime, MCP, hooks, or Ledger;
report an operator-level blocker if PF requires infrastructure action.
```

## 8. Create A Custom Process

```text
Author a new ProcessForge process.

Use the process authoring flow rather than writing YAML by hand first. Ask me
for the process purpose, stages, roles, gates, artifacts, required knowledge,
and expected task loop. Review the draft, apply it, and verify the resulting
process.
```

## 9. Use Subagents

```text
Plan a ProcessForge-assisted multi-agent run.

Use the built-in multi-agent orchestration flow. Create and validate an
orchestrator task plan, apply it to create worker assignments and capsules,
launch each worker with only its worker launch prompt, and reconcile outputs
into an integration report before delivery.
```

For shell-agent plans, `orchestrator-shell-plan-apply --model <model>` is the
top-level way to select a model for every shell worker in that plan. If the
flag is omitted, worker commands are generated without model arguments.

## 10. Use Agent Ledger And Process Handoffs

```text
Plan a ProcessForge handoff with agent attendance tracking.

Register the relevant workplace agents, check in the active agent roles, create
or validate .pf/process-routes.yaml, create a handoff package, run
agent-director-tick to grant leases when the required role is online, and return
only concrete expected artifacts.
```

## 11. Validate Before Delivery

```text
Validate the repository before delivery.

Use the ProcessForge release and validation runbook for agents. Run the required
checks, rebuild the release archive with a neutral filename, test the archive,
and report exact pass/fail evidence before commit or push.
```

## 12. Run A Supervised Worker Smoke

```text
Use ProcessForge runtime drivers for a bounded supervised test run.

List and validate the built-in neutral runtime drivers, create or use an
orchestrator plan with runtime.default_driver set to test-echo-worker, run the
Process Execution Inspector for a small fixed number of ticks, and report the
worker-run status files and produced reports. The compatible technical commands
are `supervisor tick` and `supervisor run`; the clearer aliases are
`execution-inspector-tick` and `execution-inspector-run`.
```

## Required Order

1. Install ProcessForge distribution.
2. Verify ProcessForge itself.
3. Run guided workplace setup by default for human-led setup, or direct
   workplace-init only for explicit automatic setup.
4. Configure path constants and roots.
5. Configure knowledge roots.
6. Register tools and MCP servers.
7. Create or import knowledge packages.
8. Create reusable templates.
9. Create platform contracts.
10. Onboard project.
11. Create run/task workflow.
12. Create custom processes as needed.
13. Configure update sites when packages, tools, or workplace resources should
    receive operator-controlled updates.

Capabilities say what work may be needed, knowledge packages say where to read
the rules, and platform contracts compose application or domain stacks for
projects. Base technologies are knowledge packages and capabilities, not
platform contracts.

ProcessForge core is domain-agnostic. Platforms, inheritance, package
dependencies, and detection rules come from manifests and policy data.

For update checks, start with `python bin/pf.py update candidates refresh
--workplace <workplace>` and continue through `stage`, `verify`, `apply
--confirm`, or `rollback` as documented in
`docs/getting-started/update-system.md`.

Install ProcessForge once and point each agent at the distribution. Use the
project’s root `AGENTS.md` for instructions, with `.pf/AGENTS.md` as the explicit
fallback in older projects. [Entry compatibility](docs/concepts/agent-entry.md)
