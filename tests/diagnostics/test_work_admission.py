"""Verify project diagnostic delivery across a Work admission decision."""

from datetime import datetime, timedelta, timezone

import pytest
from pf_cli.forge_work import ForgeWorkClient

from processforge_core import diagnostics


@pytest.fixture
def project_logger(tmp_path, monkeypatch):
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
