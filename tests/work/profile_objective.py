"""Opt-in F02 profile of objective lookup after pending-start handling.

Run pytest -q -s tests/work/profile_objective.py with src and tests on PYTHONPATH.
Only the two instrumented lookups are timed. Fixture creation, session opening
and exact selection are separate. File bytes count successful whole-document
reads including repeats, independent of OS caching or YAML parse reuse.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import test_canonical_selection_queries as fixture
from runtime_profile.meter import measure
from test_canonical_selection_queries import stores as stores

from processforge_core.common.request_scope import request_scope
from processforge_core.composition import build_process_execution_service
from processforge_core.process_execution import canonical_fingerprint
from processforge_core.work.metadata import WorkMetadataReadPass
from processforge_core.work.selection_contract import normalize_objective, preferred

_QUERY = "  STRASSE\tNeedle "
_OBJECTIVE = "Straße   needle"
_PROCESS = "profile"
_LIVE = ("live", "live-task")
_PENDING = ("pending", "pending-task")


@pytest.fixture(name="service")
def _service():
    """Keep the project beside the database under the autouse stores fixture."""
    assert fixture._store_root.is_absolute() and fixture._store_root.is_dir()
    root = fixture._store_root / "project"
    core = SimpleNamespace(
        load_yaml_document=WorkMetadataReadPass(root).documents.load,
        rel=lambda path, base: path.relative_to(base).as_posix(),
        project_id=lambda _root: "fixture",
    )
    return build_process_execution_service(root, None, core)


def _terminal_intent(service, run, task):
    """Build the retained journal and both terminal documents with Core."""
    process = {"id": _PROCESS, "version": "1.0.0", "stages": [{"id": "finish"}]}
    run["process_execution"] = {
        "definition": process,
        "process_id": _PROCESS,
        "process_version": process["version"],
        "process_fingerprint": canonical_fingerprint(process),
    }
    completed = "2026-01-03T00:00:00Z"
    task["stage"] = "finish"
    task["stage_history"] = [
        {
            "stage_id": "finish",
            "status": "completed",
            "outcome": "completed",
            "completed_at": completed,
            "next_stage_id": "",
        }
    ]
    return service._build_completion_intent(
        run, task, process, outcome="completed", notes="", completed_at=completed
    )


def _case(service, count, journal):
    """Keep live candidates and matching history fixed as unrelated history grows."""
    facts = fixture._history_fixture(count)
    runs = dict(facts.run_documents)
    tasks = facts.assignments
    for run_id, task_id in (_LIVE, _PENDING):
        runs[run_id].update(process=_PROCESS, objective=_OBJECTIVE)
        tasks[task_id].update(process=_PROCESS, objective="")
    tasks["live-task"].update(updated_at="2026-01-02T00:00:00Z", session={"id": "s"})
    runs["live"]["tasks"].extend([{"id": "z-older"}, {"id": "unrelated"}])
    tasks["z-older"] = fixture._task(
        "z-older", "live", updated_at="2026-01-01T00:00:00Z"
    )
    tasks["unrelated"] = fixture._task("unrelated", "live", objective="other")

    intent = _terminal_intent(service, runs["pending"], tasks["pending-task"])
    runs["pending"] = intent["final"]["run"]
    tasks["pending-task"] = intent["final"]["assignment"]
    if journal != "valid":
        facts.pending.clear()
    if journal == "corrupt":
        intent["fingerprint"] = "invalid"

    # Physical order differs from Run ID order. Keep duplicates interleaved
    # with a local match, a different owner and a document missing its ID.
    refs = ("repeat", "local", "wrong", "repeat", "legacy", "local")
    runs["a-folder"] = fixture._run(
        "z-run", "completed", [{"id": key} for key in refs], _OBJECTIVE
    )[1]
    tasks["repeat"] = fixture._task("repeat", "z-run", "done", objective="")
    tasks["local"] = fixture._task("local", "z-run", "done", objective="strasse NEEDLE")
    tasks["wrong"] = fixture._task("wrong", "elsewhere", "done")
    tasks["legacy"] = {"run_id": "z-run", "status": "done"}
    runs["b-run"] = fixture._run("b-run", "completed", [{"id": "last"}], "other")[1]
    tasks["last"] = fixture._task("last", "b-run", "done", objective=_OBJECTIVE)
    facts.run_documents = list(runs.items())

    return facts, intent if journal != "absent" else None


def _write_documents(service, facts, intent=None):
    """Materialize the same fixture facts for the filesystem reader."""
    sizes: dict[Path, int] = {}

    def write(path, document):
        """Write immutable UTF-8 YAML in JSON flow style and retain byte lengths."""
        data = json.dumps(document, ensure_ascii=False).encode("utf-8")
        path.write_bytes(data)
        sizes[path] = len(data)

    for folder, run in facts.run_documents:
        path = service._run_path(folder)
        path.parent.mkdir(parents=True)
        write(path, run)
    (service._flow_root() / "assignments").mkdir()
    for key, task in facts.assignments.items():
        write(service._assignment_path(key), task)
    if intent is not None:
        write(service._completion_intent_path("pending"), intent)
    return sizes


def _files(service, sizes):
    """Observe actual reads without changing the exact YamlDocumentReader type."""
    reads: list[Path] = []
    read = Path.read_text

    def observed(path, *args, **kwargs):
        """Record successful reads of the synthetic documents only."""
        text = read(path, *args, **kwargs)
        if path in sizes:
            reads.append(path)
        return text

    with request_scope() as scope, patch.object(Path, "read_text", observed):
        result, metrics = measure(
            lambda: service._find_by_objective(_QUERY), instrumented=True
        )
    assert set(reads) == sizes.keys()
    assert len(reads) == scope.loads == scope.parses + scope.hits
    return result, {
        "file_wall_ns": metrics["wall_ns"],
        "file_reads": len(reads),
        "file_bytes": sum(sizes[path] for path in reads),
        "yaml_parses": scope.parses,
        "yaml_hits": scope.hits,
    }


def _indexed(store, queries):
    """Measure both catalog queries and preference on the same read connection."""
    statements = 0

    def trace(_sql):
        """Count statements without retaining SQL text."""
        nonlocal statements
        statements += 1

    def lookup():
        """Compose the catalog answer using the existing selection contract."""
        active = queries.catalog_active()
        target = normalize_objective(_QUERY)
        matches = tuple(
            row for row in active.rows if normalize_objective(row.objective) == target
        )
        winner = preferred(matches, session_id="")
        history = queries.objective_history(objective=_QUERY, model="catalog")
        assert active.catalog_revision == history.catalog_revision
        return winner, history.rows, len(active.rows), len(matches)

    store.set_trace_callback(trace)
    try:
        steps, (result, metrics) = fixture._vm_steps(
            store, lambda: measure(lookup, instrumented=False)
        )
    finally:
        store.set_trace_callback(None)
    assert statements > 0 and steps > 0
    return result, {
        "sql_wall_ns": metrics["wall_ns"],
        "sql_statements": statements,
        "vm_steps": steps,
    }


def _check_exact(service, queries, winner):
    """Require fresh canonical bodies and reject a changed owner on reread."""
    run_id, task_id = winner.key.run_id, winner.assignment_id
    pair = {"run_id": run_id, "assignment_id": task_id}
    assert queries.exact_members(**pair) == (winner.key,)
    run_path = service._run_path(run_id)
    task_path = service._assignment_path(task_id)
    read = Path.read_text
    seen: list[Path] = []

    def observe(path, *args, **kwargs):
        """Change the fixture only between preflight and final reads."""
        text = read(path, *args, **kwargs)
        seen.append(path)
        if seen == [run_path, task_path]:
            task = json.loads(text)
            task["stage"] = "fresh"
            if change_owner:
                task["run_id"] = "other"
            path.write_bytes(json.dumps(task).encode("utf-8"))
        return text

    for change_owner in (False, True):
        seen.clear()
        with patch.object(Path, "read_text", observe):
            if change_owner:
                with pytest.raises(ValueError, match="^work_identity_mismatch$"):
                    service._select_work(**pair)
            else:
                run, task = service._select_work(**pair)
                assert (run["id"], task["id"], task["run_id"]) == (
                    run_id,
                    task_id,
                    run_id,
                )
                assert task["stage"] == "fresh"
        assert seen == [run_path, task_path] * 2


@pytest.mark.parametrize(
    ("count", "journal"),
    [(0, "valid"), (256, "valid"), (5000, "valid"), (0, "absent"), (0, "corrupt")],
)
def test_objective_lookup(service, count, journal):
    """Compare full ordered results and isolate pending completion from status."""
    facts, intent = _case(service, count, journal)
    sizes = _write_documents(service, facts, intent)
    store, queries = fixture._open(facts)
    files, file_metrics = _files(service, sizes)
    (winner, history, active, matches), sql_metrics = _indexed(store, queries)
    pending = journal == "valid"
    assert (active, matches) == (3 + pending, 2 + pending)
    # Each background pair adds two reads. A retained journal also forces
    # both full documents to be loaded again, even if validation fails.
    assert len(facts.run_documents) == count + 4
    assert len(facts.assignments) == count + 9
    assert file_metrics["file_reads"] == len(sizes) + 2 * (intent is not None)
    assert (winner.key.run_id, winner.assignment_id) == (_PENDING if pending else _LIVE)
    assert winner.pending_completion is pending
    assert files["active"]["status"] == ("done" if pending else "open")
    assert fixture._candidate_tuple(winner) == fixture._catalog_tuple(files["active"])
    expected = [
        ("z-run", "repeat"),
        ("z-run", "local"),
        ("z-run", "repeat"),
        ("z-run", "legacy"),
        ("z-run", "local"),
        ("b-run", "last"),
    ]
    if not pending:
        expected.append(_PENDING)
    if journal == "corrupt":
        _, error = service._load_completion_intent(
            dict(facts.run_documents)["pending"], facts.assignments["pending-task"]
        )
        assert error == "journal content fingerprint mismatch"
    assert [(row.key.run_id, row.assignment_id) for row in history] == expected
    assert [row.key.ordinal for row in history[:5]] == [0, 1, 3, 4, 5]
    assert [fixture._candidate_tuple(row) for row in history] == [
        fixture._catalog_tuple(row) for row in files["historical"]
    ]
    _check_exact(service, queries, winner)
    sample = {
        "profile": "F02",
        "closed_unrelated": count,
        "journal": journal,
        "pending_completion": pending,
        "winner": [winner.key.run_id, winner.assignment_id],
        "active": active,
        "active_matches": matches,
        "history_matches": len(history),
        "instrumented": True,
        **file_metrics,
        **sql_metrics,
    }
    print("\n" + json.dumps(sample, sort_keys=True))


def test_equal_rank_keeps_first_folder(service):
    """An ownerless legacy assignment can tie across two catalog memberships."""
    facts = fixture.Facts([], {"shared": {"status": "open", "id": "shared"}})
    for folder, identifier in (("b", "a-run"), ("a", "z-run")):
        _, run = fixture._run(
            identifier, tasks=[{"id": "shared"}], objective=_OBJECTIVE
        )
        facts.run_documents.append((folder, run))
    _write_documents(service, facts)
    _, queries = fixture._open(facts)
    rows = queries.catalog_active().rows
    assert [row.key.run_id for row in rows] == ["z-run", "a-run"]
    assert preferred(rows, session_id="") is rows[0]
    with request_scope():
        result = service._find_by_objective(_QUERY)
    assert fixture._catalog_tuple(result["active"]) == fixture._candidate_tuple(rows[0])
