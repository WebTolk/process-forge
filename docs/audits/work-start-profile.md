# Work start with a large history and a busy event journal

[Русский](../ru/audits/work-start-profile.md) · [Issue #108](https://github.com/WebTolk/process-forge/issues/108) · [Roadmap](refactoring-1x/README.md)

**21 December 2026.** With the same matches, objective lookup read two more files for every additional closed Run and assignment pair. Indexed lookup returned the same winner and history order with little change in SQLite instruction count. In a separate publication test, delaying the Run write kept the writer inside the transaction. An interruption left files on disk while an independent reader saw neither of the two staged events. Recovery completed the original Work.

## F02. Objective lookup

The [lookup profile](../../tests/work/profile_objective.py) calls the [existing Work selector](../../src/processforge_core/work/selection.py) after the pending-start branch. Within one request scope, the catalog reads metadata with `include_historical=True`. A [test fixture](../../tests/work/test_canonical_selection_queries.py) builds an indexed projection from the same facts. In a single SQL read session the profile fetches [active candidates and history](../../src/processforge_core/work/selection_queries.py) under the `catalog` model, filters on the normalized objective and applies the preference rule without a session binding. Both queries must return the same catalog revision.

### Results with a valid completion intent

| Closed pairs | Reads | Bytes | Parses / hits | SQL / VM steps | Windows, files / SQL, ms | Linux, files / SQL, ms |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 0 | 16 | 7367 | 16 / 0 | 33 / 1081 | 18.442 / 1.674 | 52.194 / 1.577 |
| 256 | 528 | 63321 | 512 / 16 | 33 / 1082 | 279.601 / 1.538 | 188.354 / 1.508 |
| 5000 | 10016 | 1106257 | 9497 / 519 | 33 / 1082 | 11284.062 / 8.155 | 3684.887 / 2.221 |

Each case has four active records, three matching the objective. The six historical matches include repeated assignment references. Bytes are the sum of the sizes of UTF-8 documents successfully read, counting repeats. The profile counts `Path.read_text` calls for those documents, YAML parses and parse cache hits. File existence checks and physical disk traffic are outside the read counter. SQL counts cover trace notifications and virtual machine instructions across both queries. Elapsed times include instrumentation. File creation, projection setup, opening the SQL session and the subsequent exact selection are excluded.

Both paths chose `pending / pending-task` despite its `done` assignment status. A valid completion intent keeps that assignment active. With a missing document or an invalid fingerprint, `live / live-task` won and the history grew to seven entries. The file path validates the document itself. The SQL fixture receives the previously validated fact.

The cases cover case folding, whitespace, an objective inherited from a Run, folder order differing from ID order, a legacy assignment without a document ID and equal ranks. The winner and the complete history are compared in returned order. For an exact canonical pair, checks cover a fresh read of both documents, the new stage and a `work_identity_mismatch` rejection after the owner changed. The catalog comparison includes legacy records. Direct lookup by ID for every legacy form remains unverified.

**Decision.** Validate import coverage, freshness and authorization before considering a change of ownership. This experiment provides no basis for a shared cache. Pending start discovery in [#125](https://github.com/WebTolk/process-forge/issues/125), end-to-end startup and process activity over 400,000 historical attempts have their own acceptance criteria.

## F04. Publication, failure and retry

The [publication profile](../../tests/work/profile_publication.py) uses [PublicationCase](../../tests/work/test_start_reliability.py), the [Work start publisher](../../src/processforge_core/work/start_publication.py) and the [event recorder](../../src/processforge_core/agents/process_events.py). A temporary project uses a real standalone SQLite journal with schema and WAL prepared in advance. Binding the unified `project_main` database and contention with its other writers fall outside the test. The fixture simplifies file operations, state and projections. External hooks are disabled.

Intervals in milliseconds come from a monotonic clock. Before ends at the call to `BEGIN IMMEDIATE`. BEGIN includes both waiting and execution until the successful return. Work runs from acquisition until the request to finish the transaction. SQL end measures `ROLLBACK` for failure and `COMMIT` otherwise. After ends at the result or exception. Recovery includes `find_pending`. The interrupted transaction also includes visibility probes.

| OS | Case | Before | BEGIN | Work | SQL end | After | Total |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Windows | Baseline | 1.956 | 0.031 | 10.807 | 2.119 | 54.625 | 69.538 |
| Windows | Contention | 1.678 | 21.568 | 33.488 | 2.305 | 16.404 | 75.443 |
| Windows | Delay | 2.087 | 0.028 | 30.063 | 33.738 | 15.580 | 81.497 |
| Windows | Failure | 1.682 | 22.134 | 14.021 | 0.017 | 1.817 | 39.671 |
| Windows | Recovery | 3.729 | 43.862 | 7.697 | 12.225 | 14.003 | 81.515 |
| Linux | Baseline | 0.561 | 0.037 | 42.501 | 82.238 | 17.622 | 142.959 |
| Linux | Contention | 0.443 | 33.595 | 40.871 | 81.906 | 26.940 | 183.755 |
| Linux | Delay | 0.529 | 0.010 | 59.147 | 94.846 | 22.877 | 177.409 |
| Linux | Failure | 0.393 | 34.956 | 38.820 | 0.008 | 0.312 | 74.491 |
| Linux | Recovery | 0.422 | 34.863 | 1.706 | 94.315 | 27.944 | 159.250 |

- During contention, failure and recovery, a second connection held the same file for writing. The holder waited briefly after a trace signal that SQL had begun, then released its reservation. The successful return of `execute` established acquisition.
- With a 20 ms delay, the Run write took 21.024 ms on Windows and 20.239 ms on Linux. Both boundaries of the write fell inside the transaction. This was a controlled simulation of storage latency.
- The writer saw two insertions before the fault. The independent reader saw an empty journal both before and after rollback. The intent, capsule, Run, assignment, plan and index remained on disk. There was no applied receipt. The pending state was `work_start_publication_pending`.
- Recovery under contention preserved the original intent, exact IDs and capsule bytes. Checks verified the receipt, removal of the pending state and four unique events in order — `run.created`, `task.created`, `assignment.created`, `process.stage.started`. The first two IDs matched those observed before rollback.

**Decision.** Keep the current transaction boundary. Moving file operations outside it requires separate evidence for ordering, recovery and protection against partially visible results. One pass per scenario demonstrates behavior and individual timings. It cannot establish a latency target.

## Reproduction

Use the application code at [`d038182e`](https://github.com/WebTolk/process-forge/commit/d038182e51583a4416aced09344196abaf0c6f6c) with the profiles shipped alongside this document. In a separate environment with the [project requirements](../../requirements.txt) and pytest, set `PYTHONPATH` to `src`, `tools`, `tests` and the repository root in that order. Set `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1`. Run from the repository root with pytest temporary data on a local filesystem. Select the `profile_*.py` files explicitly.

```text
python -B -m pytest -q -s -ra -p no:cacheprovider tests/work/profile_objective.py tests/work/profile_publication.py
```

The command prints JSON with timings in nanoseconds. To reproduce the complete test selection, append these four node IDs to the command.

```text
tests/work/test_canonical_selection_queries.py::test_preferred_objective_session_and_first_traversal_ties
tests/work/test_canonical_selection_queries.py::test_assignment_lookup_uses_source_order_not_run_id
tests/work/test_start_reliability.py::test_admission_failure_precedes_all_authoritative_work
tests/work/test_start_reliability.py::test_projection_failure_does_not_duplicate_dispatch
```

One run per platform passed all 14 cases. Windows (build 26300) with Python 3.11.9 took 23.73 s. Linux (WSL2, kernel 6.18.58.1) with Python 3.12.3 took 14.66 s. Both environments used SQLite 3.45.1, PyYAML 6.0.5 and pytest 9.1.1. The first mypy check reported missing PyYAML stubs. The type check passed on the same files after supplying `types-PyYAML==6.0.12.20261206` from the [QA lock file](../../tools/python-qa/requirements.lock.txt).

| F | SHA-256 |
| --- | --- |
| F02 | `c1912ef9db8a359b541758b49732eb86d8a4322844fe742f320faa1e8b244498` |
| F04 | `2c51810c8a5fda18d586e1cfa1a8dc123fd83aec0d0693d132a7df118c170441` |
