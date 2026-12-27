"""Regression coverage for scalar types and formatting in emitted YAML."""

import sys
from inspect import getfile
from pathlib import Path
from runpy import run_path
from unittest.mock import patch

import pytest

from processforge_core.common.request_scope import safe_load
from processforge_core.common.yaml_dump import dump_yaml, format_scalar
from processforge_core.common.yaml_io import load_yaml_document


def test_multiline_task_objective_loads_without_scanner_error(tmp_path: Path) -> None:
    """Load a multiline task objective without a YAML scanner error."""
    assignment = {
        "id": "multiline-objective",
        "objective": (
            "Repair the existing task serializer.\n"
            "Preserve the assignment's evidence and lifecycle.\n"
        ),
        "status": "ready",
    }
    path = tmp_path / "assignment.yaml"
    path.write_text(dump_yaml(assignment) + "\n", encoding="utf-8")

    assert load_yaml_document(path) == assignment


@pytest.mark.parametrize(
    "text",
    [
        "first\nsecond",
        "\nfirst\n\nsecond\n\n",
        "first\rsecond\r\nthird\tend",
        'Worker\'s "objective" uses C:\\tasks\\next\nKeep \\n literal.',
        "Задача 😀\nСледующая строка",
        "first\u2028second\u2029third",
        *[f"before{chr(code)}after" for code in range(0x20)],
        *[f"before{chr(code)}after" for code in range(0x7F, 0xA0)],
        "'quoted'",
        '"quoted"',
        ",entry",
        "...",
        "- item",
        "? key",
        "&anchor",
        "*alias",
        "!tag",
        "%directive",
        "@reserved",
        "`reserved",
        ">folded",
        "|literal",
        "0",
        "42",
        "052",
        "0x2a",
        "0b101010",
        "+42",
        "4_200",
        "42.00",
        ".42",
        "4.2e+1",
        ".inf",
        "+.Inf",
        ".NaN",
        "2026-12-27",
        pytest.param("9" * 5000, id="long-decimal-id"),
    ],
)
def test_objective_and_list_scalar_round_trip(text: str) -> None:
    """Round-trip an objective and its scalar list values."""
    document = {"objective": text, "values": [text]}

    assert safe_load(dump_yaml(document)) == document


def test_numeric_string_keys_remain_distinct_in_nested_mappings() -> None:
    """Keep different spellings of the same number as separate string keys."""
    outputs = {"42": "0", "052": ["42"], "0x2a": {"0": "052"}, "42.00": "+42"}
    document = {"outputs": [outputs]}

    assert safe_load(dump_yaml(document)) == document


@pytest.mark.parametrize(
    ("value", "expected"),
    [(0, "0"), (42.0, "42.0"), (True, "true"), (False, "false"), (None, "null")],
)
def test_native_scalar_format_and_type(value: object, expected: str) -> None:
    """Preserve native scalar types even when Python considers values equal."""
    rendered = dump_yaml(value)
    assert rendered == expected
    loaded = safe_load(rendered)
    assert type(loaded) is type(value)
    assert loaded == value


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("ordinary objective", "ordinary objective"),
        ("1.5.0", "1.5.0"),
        ("42/report.yaml", "42/report.yaml"),
        ("-42", "'-42'"),
        ("1:02", "'1:02'"),
        ("2026-12-27T12:34:56Z", "'2026-12-27T12:34:56Z'"),
        ("42\n", '"42\\n"'),
        ("worker's objective", "worker's objective"),
        ('say "hello"', 'say "hello"'),
        ("", '""'),
        ("true", "'true'"),
        ("null", "'null'"),
        ("a: b", "'a: b'"),
        ("worker's: objective", "'worker''s: objective'"),
        ("a # b", "'a # b'"),
        ("[entry]", "'[entry]'"),
        ("C:\\tasks\\next", "'C:\\tasks\\next'"),
        (" leading ", "' leading '"),
    ],
)
def test_existing_safe_string_formats_are_preserved(value: str, expected: str) -> None:
    """Preserve supported scalar string representations."""
    assert format_scalar(value) == expected
    rendered = dump_yaml({"42-task": value})
    assert rendered == f"42-task: {expected}"
    assert safe_load(rendered) == {"42-task": value}


def test_standalone_dumper_without_pyyaml(tmp_path: Path) -> None:
    """Load and use a fresh copy of the dumper with PyYAML unavailable."""
    document = {"id": "42", "path": "0", "version": "1.5.0"}
    submodules = {name: None for name in tuple(sys.modules) if name.startswith("yaml.")}
    with patch.dict(sys.modules, {"yaml": None, **submodules}):
        standalone = run_path(getfile(dump_yaml))
        rendered = standalone["dump_yaml"](document)
        path = tmp_path / "standalone.yaml"
        numeric_key = {"42": "052"}
        path.write_text(standalone["dump_yaml"](numeric_key), encoding="utf-8")
        assert load_yaml_document(path) == numeric_key

    assert safe_load(rendered) == document
