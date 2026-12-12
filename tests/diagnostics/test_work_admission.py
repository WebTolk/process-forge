"""Verify project diagnostic delivery across a Work admission decision."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pf_cli.forge_work import ForgeWorkClient

from processforge_core import diagnostics
from processforge_core.common.yaml_io import write_yaml_file


@pytest.fixture
def project_logger(tmp_path, monkeypatch):
    """Capture records from a project logger for admission checks."""
    records: list[dict[str, object]] = []
    monkeypatch.setattr(
        "processforge_core.history.diagnostic.DiagnosticSink",
        lambda project, values: records.append,
    )
    config = diagnostics.resolve_config(
        (
            "test",
            {
                "profile": "trace",
                "expires_at": (
                    datetime.now(timezone.utc) + timedelta(minutes=5)
                ).isoformat(),
                "detail_records": 1,
                "sink": "jsonl",
            },
        )
    )
    return diagnostics.Logger(config, project=tmp_path), records


def test_admitted_operation_keeps_normal_records_after_trace_budget(project_logger):
    """Keep normal diagnostics after the admission trace budget is exhausted."""
    logger, records = project_logger
    with diagnostics.operation(logger, "cli", "work", defer_project_writes=True):
        assert logger.debug("past detail budget") is None
        logger.info("accepted", code="accepted")
        logger.error("handler error", code="handler.error")
        assert records == []
    assert [record["code"] for record in records] == [
        "work.started",
        "accepted",
        "handler.error",
        "work.completed",
    ]


@pytest.mark.parametrize(
    ("response", "project_writable"),
    [
        ({"action": "blocked", "reason": "execution_activity_unknown"}, False),
        (
            {
                "action": "blocked",
                "reason": "storage_activity_unknown",
                "project_write_allowed": False,
            },
            False,
        ),
        ({"action": "blocked", "reason": "evidence_required"}, True),
    ],
)
def test_forge_client_respects_core_write_decision(
    tmp_path, monkeypatch, project_logger, response, project_writable
):
    """Honor Core's project diagnostic write decision in the Forge client."""
    logger, records = project_logger
    monkeypatch.setattr(
        "pf_runtime.mcp_bridge.runtime_tool_result",
        lambda workplace, name, arguments: response,
    )
    client = ForgeWorkClient(tmp_path, tmp_path / "workplace")
    with diagnostics.operation(logger, "cli", "work", defer_project_writes=True):
        assert client.continuation("resume", continuation_id="previous") == response
    assert [record["code"] for record in records] == (
        ["work.started", "work.completed"] if project_writable else []
    )


def test_forge_start_after_project_rebind_discards_cli_diagnostics(
    tmp_path, monkeypatch, project_logger
):
    """Discard CLI diagnostics when Forge start resolves a different project."""
    from pf_runtime import host, mcp_bridge, mcp_server

    logger, records = project_logger
    old, new = tmp_path / "old-workplace", tmp_path / "new-workplace"
    local = tmp_path / ".pf/process-forge.local.yaml"
    write_yaml_file(local.with_name("process-forge.yaml"), {"project": {"id": "moved"}})
    write_yaml_file(local, {"workplace": {"manifest": str(old / "workplace.yaml")}})
    client = ForgeWorkClient(tmp_path, old)
    runtime = SimpleNamespace(core=None, host=host)

    def request(workplace, arguments):
        write_yaml_file(local, {"workplace": {"manifest": str(new / "workplace.yaml")}})
        return mcp_server.operator_work_start(arguments, workplace, runtime)

    monkeypatch.setattr(mcp_bridge, "runtime_work_start", request)
    with diagnostics.operation(logger, "cli", "work-start", defer_project_writes=True):
        result = client.start(
            objective="Check binding", process_id="", security=None, scope_intent=None
        )
        assert result == {
            "action": "blocked",
            "reason": "configuration_scope_invalid",
            "project_write_allowed": False,
        }
        logger.error("Command failed", code="cli.nonzero_exit")
    assert records == []
