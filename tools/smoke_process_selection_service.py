"""Check the process selections returned from the effective catalog."""

from __future__ import annotations

import argparse
import ast
import json
import sys
import tempfile
import types
from pathlib import Path
from types import SimpleNamespace

ROOT = next(
    p
    for p in Path(__file__).resolve().parents
    if (p / "src/processforge_core").is_dir()
)
sys.path.insert(0, str(ROOT / "src"))
from processforge_core import process_execution as module  # noqa: E402
from processforge_core.composition import build_process_execution_service  # noqa: E402


def retained(path):
    """Load the retained implementation for a behavior parity comparison."""
    ns = dict(vars(module))
    ns["__name__"] = "processforge_core._retained_baseline"
    old = types.ModuleType(ns["__name__"])
    old.__dict__.update(ns)
    sys.modules[old.__name__] = old
    tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    cls = next(
        n
        for n in tree.body
        if isinstance(n, ast.ClassDef) and n.name == "ProcessExecutionService"
    )
    # Load the class from the historical source selected with --baseline.
    exec(  # nosec B102
        "from __future__ import annotations\n" + ast.unparse(cls), old.__dict__
    )
    return old.ProcessExecutionService


def fixture(cls, root, resolve, *, baseline):
    """Supply the resolver at the dependency seam of the selected implementation."""
    core = SimpleNamespace(resolve_process_definition=resolve) if baseline else object()
    svc = cls(root, None, core)
    if not baseline:
        object.__setattr__(svc, "_resolve_definition", resolve)
    return svc


def suite(cls, root, *, baseline=False):
    """Collect results for the scenario matrix."""
    rows = []
    calls = []
    definitions = {
        "a": {
            "id": "a",
            "name": "Alpha",
            "purpose": "purpose",
            "expected_result": "result",
        },
        "b": {"id": "renamed", "description": "fallback"},
    }

    def resolve(project, pid):
        assert project == root
        calls.append(pid)
        if pid == "missing":
            raise OSError("missing")
        if pid == "exit":
            raise SystemExit("exit")
        if pid == "invalid":
            raise ValueError("invalid")
        return SimpleNamespace(process=definitions.get(pid, {}))

    svc = fixture(cls, root, resolve, baseline=baseline)
    for selection, requested, identifier, reason in [
        ({"allowed": ["a"]}, "", "a", None),
        ({"allowed": ["a", "b"], "default": "a"}, "", "", "process_choice_required"),
        ({"allowed": [], "default": "a"}, "", "", "process_choice_required"),
        ({"allowed": ["a"]}, "a", "a", None),
        ({"allowed": ["a"]}, "b", "", "process_not_allowed"),
        ({"allowed": ["a"]}, "missing", "", "process_not_found"),
        ({"allowed": ["a"]}, "exit", "", "process_not_found"),
        ({"allowed": ["a"]}, "invalid", "", "process_not_found"),
    ]:
        result = svc._select_process(selection, requested)
        assert result[0] == identifier
        if reason:
            assert result[1]["reason"] == reason
        else:
            assert result[1] == {}
        rows.append(result)
    result = svc._process_candidates(["a", "missing", "b"], default="a")
    assert (
        result[0]["default"]
        and result[1]["purpose"] == "Process definition unavailable."
    )
    assert result[2]["id"] == "renamed" and result[2]["purpose"] == "fallback"
    rows.append(result)
    sentinel = [{"id": "override"}]
    object.__setattr__(svc, "_process_candidates", lambda ids, **kw: sentinel)
    assert svc._select_process({"allowed": ["a", "b"]}, "")[1]["candidates"] is sentinel
    rows.append("facade override")
    object.__setattr__(
        svc, "_blocked", lambda reason, **kw: {"reason": reason, "custom": True, **kw}
    )
    assert svc._select_process({"allowed": ["a"]}, "b")[1]["custom"]
    error = RuntimeError("resolver required failure")

    def fail(*a):
        raise error

    svc = fixture(cls, root, fail, baseline=baseline)
    try:
        svc._select_process({"allowed": ["a"]}, "b")
    except RuntimeError as e:
        assert e is error
        rows.append("exception identity")
    else:
        raise AssertionError("required resolver failure hidden")
    # An allowed explicit id is not resolved by the selection policy.
    assert svc._select_process({"allowed": ["a"]}, "a") == ("a", {})
    return rows


def live_catalog(root):
    """Read each project's current definitions and its locally admitted pack."""
    distribution = root / "distribution"
    pack = distribution / "packs/official/example"
    (pack / "processes").mkdir(parents=True)
    (pack / "package.yaml").write_text(
        "kind: processforge.pack\norigin: official\nid: example\n", encoding="utf-8"
    )
    (pack / "processes/pack-process.yaml").write_text(
        "id: pack-process\nname: From pack\n", encoding="utf-8"
    )
    core = SimpleNamespace(ROOT=distribution)
    projects = (root / "alpha", root / "bravo")
    for project in projects:
        definition = project / ".pf/processes/user/shared.yaml"
        definition.parent.mkdir(parents=True)
        (project / ".pf/process-forge.yaml").write_text("{}\n", encoding="utf-8")
        definition.write_text(f"id: shared\nname: {project.name}\n", encoding="utf-8")

    alpha, bravo = projects
    reader_a = build_process_execution_service(alpha, None, core)
    reader_b = module.ProcessExecutionService(bravo, None, core)

    def titles(reader):
        return [
            item["title"]
            for item in reader._process_candidates(["shared", "pack-process"])
        ]

    assert titles(reader_a) == ["alpha", "pack-process"]
    assert titles(reader_b) == ["bravo", "pack-process"]
    workplace = root / "workplace"
    (workplace / "registries").mkdir(parents=True)
    (workplace / "workplace.yaml").write_text("{}\n", encoding="utf-8")
    (workplace / "registries/process-packs.yaml").write_text(
        "process_packs: [{id: example, status: active}]\n", encoding="utf-8"
    )
    (alpha / ".pf/process-forge.local.yaml").write_text(
        "workplace:\n  manifest: ../../workplace/workplace.yaml\n", encoding="utf-8"
    )
    (alpha / ".pf/processes/user/shared.yaml").write_text(
        "id: shared\nname: delta\n", encoding="utf-8"
    )
    assert titles(reader_a) == ["delta", "From pack"]
    assert titles(reader_b) == ["bravo", "pack-process"]


def direct(root):
    """Exercise the composed implementation with explicit fixture dependencies."""
    try:
        from processforge_core.process_catalog.selection import ProcessSelectionService
    except ModuleNotFoundError:
        return
    svc = ProcessSelectionService(
        project_root=root,
        stable_ids=lambda value: value,
        resolve_definition=lambda *a: SimpleNamespace(process={}),
        blocked=lambda reason, **kw: {"reason": reason, **kw},
        candidates=lambda *a, **kw: [],
    )
    assert svc.select({"allowed": ["a"]}, "") == ("a", {})
    assert svc.process_candidates(["a"]) == [
        {
            "id": "a",
            "title": "a",
            "purpose": "",
            "expected_result": "",
            "default": False,
        }
    ]


def main():
    """Check the process selections returned from the effective catalog."""
    p = argparse.ArgumentParser()
    p.add_argument("--baseline", type=Path)
    p.add_argument("--scratch-root", type=Path)
    a = p.parse_args()
    if a.scratch_root:
        a.scratch_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=a.scratch_root) as tmp:
        root = Path(tmp)
        current = suite(module.ProcessExecutionService, root)
        if a.baseline:
            assert current == suite(retained(a.baseline), root, baseline=True)
        direct(root)
        live_catalog(root)
        print(
            json.dumps(
                {"status": "pass", "cases": len(current), "results": current},
                sort_keys=True,
            )
        )


if __name__ == "__main__":
    main()
