# Measuring repeated Inspector passes

[Русский](../ru/audits/runtime-tick-profile.md) · [Plan #235, step A0](https://github.com/WebTolk/process-forge/issues/235) · [Events #157](https://github.com/WebTolk/process-forge/issues/157)

The measured unit is one `host.tick_payload` call for one SQL-backed project. Inspector runs with automatic starts, Director, presence and projection disabled. Each series reuses one `InspectorObservations` instance. Setup, evidence queries, receipt checks and explicit collection are outside the timed call.

## Reproduce the profile

In a clean checkout with Python 3.11 or later, install the project dependencies from `requirements.txt` in a separate environment. Run this command from the repository root.

```sh
python -B tests/runtime_profile/profile_ticks.py --repeats 2
```

Keep Python assertions enabled. Use a temporary directory that supports private permissions. In WSL use the native Linux filesystem. All data is generated locally. The profiler and the WTAICC test redirect `LOCALAPPDATA` and `XDG_CONFIG_HOME` to temporary paths before setup. Child commands inherit these settings. The previous environment is restored on exit. No existing Workplace or running service is required. The fixture uses the regular onboarding entry point to create an isolated SQL project and an offline Python test driver. After validation it prints one JSON document with aggregates. Increase `--repeats` for a longer series.

Each of four projects goes through three phases. Two projects have no targets. The other two have local targets `exact` for `supervisor.tick.completed` and `wildcard` for `*`. Each setting gets a timing run and a separate instrumented run.

| Phase | First call | Subsequent calls |
| --- | --- | --- |
| `idle` | The project has no Work. | The project stays idle. |
| `refusal` | A required source changes after physical worker exit. Collection reports `required_source_changed`. | The same attempt retains the cause. The task now appears in `observed`. |
| `recovered` | Original bytes have been restored and explicit collection has already succeeded. | Inspector confirms prior collection in `historical_observed`. |

Each phase includes the first call and two repeats, for 36 calls per OS with the command above. On refusal the tick returns 1 while `scheduler_status` stays `ok`. Successful collection of one attempt does not complete the enclosing Work.

## Reference measurements

Runtime comes from [revision 8157622e](https://github.com/WebTolk/process-forge/tree/8157622ea479507b9c30aab3fd3d46da00fbd344). The fixture and tests are in `tests/runtime_profile/` in the same checkout as this report.

Windows 11 (Python 3.11.9, SQLite 3.45.1) and Ubuntu 24.04 WSL2 (Python 3.12.3, SQLite 3.45.1). Times come from the uninstrumented run. Each timing cell shows elapsed time and calling thread CPU in rounded milliseconds. The three counter columns use the separate instrumented run. Each counter pair gives the first call and the sum of the next two.

| OS | Targets | Phase | First, ms | Two repeats, ms | Opens | Connections | SQL |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |
| Windows | 0 | idle | 285 / 250 | 479 / 453 | 67 / 134 | 6 / 12 | 90 / 180 |
| Windows | 0 | refusal | 1152 / 1031 | 874 / 781 | 217 / 186 | 56 / 30 | 601 / 354 |
| Windows | 0 | recovered | 340 / 313 | 640 / 609 | 91 / 174 | 12 / 24 | 148 / 296 |
| Windows | 2 | idle | 376 / 359 | 748 / 719 | 81 / 162 | 7 / 14 | 111 / 222 |
| Windows | 2 | refusal | 1359 / 1234 | 1180 / 1078 | 231 / 214 | 57 / 32 | 622 / 396 |
| Windows | 2 | recovered | 471 / 422 | 976 / 719 | 105 / 202 | 13 / 26 | 169 / 338 |
| Linux | 0 | idle | 808 / 43 | 3445 / 41 | 85 / 170 | 6 / 12 | 90 / 180 |
| Linux | 0 | refusal | 2930 / 122 | 3258 / 75 | 259 / 234 | 56 / 30 | 601 / 354 |
| Linux | 0 | recovered | 1687 / 30 | 3395 / 56 | 112 / 216 | 12 / 24 | 148 / 296 |
| Linux | 2 | idle | 1042 / 25 | 2649 / 50 | 99 / 198 | 7 / 14 | 111 / 222 |
| Linux | 2 | refusal | 2029 / 120 | 2649 / 89 | 273 / 262 | 57 / 32 | 622 / 396 |
| Linux | 2 | recovered | 1403 / 38 | 1573 / 69 | 126 / 244 | 13 / 26 | 169 / 338 |

Bytes for two targets, first call and sum of two repeats. Each tick was checked against its SQL record, admission, envelopes and receipts. The report size was read after every call. Its sum represents the content of successive overwrites of one file.

| OS | Phase | SQL record | Report | Two envelopes per tick | Receipts |
| --- | --- | ---: | ---: | ---: | ---: |
| Windows | idle | 872 / 1744 | 278 / 556 | 2673 / 5346 | 1095 / 2190 |
| Windows | refusal | 1062 / 2202 | 378 / 822 | 3229 / 6678 | 1095 / 2190 |
| Windows | recovered | 996 / 1992 | 344 / 688 | 3017 / 6034 | 1095 / 2190 |
| Linux | idle | 872 / 1744 | 265 / 530 | 2673 / 5346 | 1095 / 2190 |
| Linux | refusal | 1062 / 2202 | 365 / 796 | 3229 / 6678 | 1095 / 2190 |
| Linux | recovered | 996 / 1992 | 331 / 662 | 3017 / 6034 | 1095 / 2190 |

## Interpreting the measurements

On the first refusal Inspector returned an empty `observed` list. On both subsequent passes it included the same task. The attempt number and cause remained stable. Within each phase the two repeats had identical data and identical reports. Each tick still had a distinct admission and history row. With two targets the two refusal repeats accounted for 2,202 bytes of SQL records, 6,678 bytes of envelopes and 2,190 bytes of receipts per OS. The unsubscribed cases had neither delivery. Each instrumented tick rewrote the report once.

- `first` is the first call of a phase. Only the first `idle` call begins observation of a fresh project. `repeat_totals` sums the next `repeats` calls. `distinct_data` and `distinct_reports` span the phase, while their `repeat_` counterparts exclude the first call. Output omits source content, paths and event IDs.
- `wall_ns` and `thread_ns` measure elapsed time and calling thread CPU. The latter excludes worker setup and CPU spent by children. Fixed ordering, filesystem caching and concurrent load limit timing comparisons. This single reference run sets no performance thresholds and measures no background service load.
- `file_opens` counts successful calls through `builtins.open` and `io.open`, including `Path.open`. `report_writes` counts successful `Path.write_text` calls for the basename `last-tick-report.md`. Direct system calls, SQLite engine I/O and saved function references can bypass these counters.
- `sqlite_connections` counts new connections through `sqlite3.connect`. `sql_statements` counts trace notifications on those connections, including Workplace activity, implicit operations and triggers. Existing connections are excluded. The patches assume one thread without nested measurements and retain references until the call ends. Reserve the trace slot for the experiment.
- `event_bytes` counts the UTF-8 bytes of `events.record`. Indexes, WAL and physical I/O are outside the measurement. Each envelope and receipt is matched by event and target key and checked against its digest and content. The tick has no pending dispatch after successful delivery.

## Who consumes the result

The [process](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/processes/core/process-supervisor.yaml#L14-L22) declares `supervisor.tick.completed` required. The [common tick path](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L17542-L17594) rewrites `last-tick-report.md` before publishing the result. Events with identical data can have different IDs. Equal content alone does not permit skipping delivery.

| Consumer | Fields and cadence |
| --- | --- |
| [Supervisor commands](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_cli/parsers/execution.py#L306-L420) | [One pass](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L17329-L17338) returns 1 for a nonempty `failed` list. The [loop](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L17625-L17713) tracks status, stores the report path and can run additional drain ticks. An [orchestration plan](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/processforge.py#L18424-L18439) can also invoke it. |
| [Host](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_runtime/host.py#L2707-L2862) and [manual HTTP requests](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_runtime/service.py#L1587-L1601) | Inspector has automatic starts disabled. Callers receive a per-project `inspector_result`. On tick failure the host returns a nonzero status and manual `/tick` responds with HTTP 500. |
| [Scheduler](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/tools/pf_runtime/service.py#L1146-L1194) | Consumes `scheduler_status`. A failed collection can coexist with a healthy scheduling pass. [By default](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/runtime/schedule.py#L10-L45) Inspector becomes due five seconds after the last completion recorded for that project. This gives no guarantee of delivery every five seconds. |
| [Recorder](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/agents/process_events.py#L131-L177) and [SQL journal](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/process_event_journal.py#L260-L351) | Admission tracks the event ID and digest. Optional history, verification state and pending delivery are separate. A row in `events` does not prove delivery. |
| [Local targets](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/agents/hook_policy.py#L42-L106) | An exact type and `*` match independently. The [dispatcher](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/agents/hook_dispatch.py#L91-L144) uses a target-specific receipt key. [New projects](https://github.com/WebTolk/process-forge/blob/b32ba6e7a7ffd2699335a4eadca98fd5a99056a3/src/processforge_core/project/file_templates.py#L491-L515) enable the wildcard `wtaicc-outbox` with network sending off. Its local envelope includes the event. An external reader's contract and acceptable gap between deliveries require separate confirmation. |

A separate check on `b32ba6e7a7ffd2699335a4eadca98fd5a99056a3` kept the generated `hooks.yaml`. Each OS ran two idle ticks with history and two after disabling `logging.events` in the disposable Workplace. Each tick produced one admission, a 1,459-byte WTAICC envelope and a 561-byte receipt. History contained one row per tick when enabled and none when disabled. In both cases the SHA-256 digests matched and the tick had no pending dispatch. These sizes describe this fixture. The main benchmark replaces the targets and measures the combined cost of an exact and a wildcard subscription.

## Check delivery and history size

The additional checks require pytest in the test environment. Include the checkout root, `src`, `tools` and `tests` in `PYTHONPATH`. Run from the repository root.

```sh
python -B -m pytest -q -s tests/runtime_profile
```

The `test_default_outbox` case prints four lines with the history setting and file sizes. The remaining tests cover counter boundaries and rejection of pending, damaged or stale tick records.

A separate [D11](../architecture/README.md) check ran `python -B tools/smoke_worker_storage_scale.py --scratch-root <directory> --histories 0 256 5000 400000 --currents 0 2` on both systems. Supply an absolute path to an empty temporary directory. This check leaves its fixture data there. For each of the eight combinations per OS the two current-activity reads took six SQL operations together. Both lookups used indexes. Two current attempts led to four attempt rows read, and zero led to none. No terminal rows or status files were read. This measures `shutdown_workers` and `active_worker_count` separately from Work traversal and the cost of a full tick.

Other A0 evidence covers [static declarations](https://github.com/WebTolk/process-forge/issues/72#issuecomment-7837077275), the [earlier active execution profile](https://github.com/WebTolk/process-forge/issues/235#issuecomment-7763513676) and [an inaccessible neighbouring project](https://github.com/WebTolk/process-forge/issues/230#issuecomment-7766021304). These observations do not authorize any change to data ownership or required delivery.
