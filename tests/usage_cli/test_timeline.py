"""Exercise the shipped usage entry on synthetic project, chat and Codex data."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess  # nosec B404
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from processforge_core.accounting.composition import WorkplaceAccounting
from processforge_core.agents.presence import AgentPresenceReader
from processforge_core.agents.process_events import ProcessEventRecorder
from processforge_core.chat.transcripts import ChatTranscriptReader
from processforge_core.chat.writer import ChatTranscriptWriter
from processforge_core.composition import build_configuration_provider
from processforge_core.maintenance.fresh_project import (
    create_project_storage_root,
    initialize_project_storage,
)

ROOT = Path(__file__).resolve().parents[2]
Row = dict[str, Any]
NOW = "2026-12-01T00:00:00Z"
WORKER = "codex-" + "7" * 64
WORKER_SESSION = "pf-worker-" + WORKER
WORKER_CHAT = "pf-worker:run:task:attempt:1"
CANARY = "fixture-secret-canary"


def _write(path: Path, data: Row) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _lines(rows: list[Row]) -> bytes:
    return b"".join(json.dumps(row).encode() + b"\n" for row in rows)


def _row(kind: str, **fields: Any) -> Row:
    return {"timestamp": NOW, "type": kind, "payload": fields}


def _primary() -> list[Row]:
    tokens = {"input_tokens": 10, "output_tokens": 2, "cached_input_tokens": 4}
    answer = _row(
        "token_usage_record",
        thread_id="main",
        session_id="main",
        turn_id="one",
        root_turn_id="one",
        response_id="first",
        usage=tokens,
        turn_token_usage=tokens,
        thread_token_usage=tokens,
    )
    second = {
        **answer,
        "payload": {
            **answer["payload"],
            "response_id": "second",
            "turn_token_usage": {
                "input_tokens": 20,
                "output_tokens": 4,
                "cached_input_tokens": 8,
            },
            "thread_token_usage": {
                "input_tokens": 20,
                "output_tokens": 4,
                "cached_input_tokens": 8,
            },
        },
    }
    return [
        _row("session_meta", id="main", session_id="main", source="vscode", cwd=CANARY),
        _row("event_msg", type="task_started", turn_id="one", started_at=1796083200),
        _row(
            "response_item",
            type="message",
            role="user",
            id="first-message",
            content=[{"type": "input_text", "text": "Count cities"}],
        ),
        _row(
            "response_item",
            type="message",
            role="user",
            id="second-message",
            content=[{"type": "input_text", "text": "Count cities"}],
        ),
        _row(
            "response_item",
            type="message",
            role="developer",
            id="private",
            content=[{"type": "input_text", "text": CANARY}],
        ),
        _row("response_item", type="reasoning", summary=CANARY),
        _row(
            "response_item",
            type="message",
            role="user",
            id="third-message",
            content=[{"type": "input_text", "text": "Provider only"}],
        ),
        _row(
            "response_item",
            type="function_call",
            call_id="a",
            name="lookup",
            arguments=json.dumps(
                {"limit": 5, "password": CANARY, "file": "C:/" + CANARY}
            ),
        ),
        _row(
            "response_item",
            type="function_call_output",
            call_id="a",
            output=json.dumps({"count": 2, "payload": CANARY}),
        ),
        _row(
            "response_item",
            type="function_call",
            call_id="b",
            name=CANARY,
            arguments="{}",
        ),
        answer,
        answer,
        second,
        _row(
            "event_msg",
            type="task_complete",
            turn_id="one",
            completed_at=1796083210,
            duration_ms=10000,
        ),
        _row("event_msg", type="turn_started", turn_id="two", started_at=1796083260),
        _row("event_msg", type="agent_message", message="Two cities"),
        _row(
            "event_msg",
            type="token_count",
            info={
                "total_token_usage": {
                    "input_tokens": 30,
                    "output_tokens": 6,
                    "cached_input_tokens": 12,
                },
                "last_token_usage": tokens,
            },
        ),
        _row(
            "event_msg",
            type="turn_complete",
            turn_id="two",
            completed_at=1796083268,
            duration_ms=8000,
        ),
    ]


def _binding(worker: bool = False) -> Row:
    session = WORKER_SESSION if worker else "main"
    return {
        "schema_version": 1,
        "primary_records": True,
        "origin_id": "own",
        "source_id": WORKER if worker else "codex-interactive:main",
        "profile": "codex-exec-v1" if worker else "codex-interactive-v1",
        "observed_at": NOW,
        "attribution": {
            "project_id": "demo",
            "agent_instance_id": session,
            "session_id": session,
            "provider": "codex",
            "model": "fixture",
            "run_id": "run" if worker else None,
            "assignment_id": "task" if worker else None,
            "attempt": 1 if worker else None,
        },
    }


class TimelineTests(unittest.TestCase):
    """Check user-visible JSON, errors and read-only state on a real filesystem."""

    def setUp(self) -> None:
        """Isolate all project, device and workplace routes."""
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        clean = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(
                ("PF_", "PROCESSFORGE_", "GIT_", "CODEX_", "GH_", "GITHUB_", "OPENAI_")
            )
        }
        for key in (
            "HOME",
            "USERPROFILE",
            "APPDATA",
            "LOCALAPPDATA",
            "XDG_CONFIG_HOME",
        ):
            clean[key] = str(self.root / "device")
        clean["PYTHONDONTWRITEBYTECODE"] = "1"
        clean["PYTHONUTF8"] = "1"
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.workplace = self.root / "workplace"
        self.workplace.mkdir()
        (self.workplace / "workplace.yaml").write_text(
            "schema_version: 1\n", encoding="utf-8"
        )
        self.project = self.root / "project"
        self.project.mkdir()
        self.assertTrue(create_project_storage_root(self.project))
        flow = self.project / ".pf"
        (flow / "process-forge.yaml").write_text(
            "project:\n  id: demo\n", encoding="utf-8"
        )
        (flow / "process-forge.local.yaml").write_text(
            'workplace:\n  manifest: "'
            + (self.workplace / "workplace.yaml").as_posix()
            + '"\n',
            encoding="utf-8",
        )
        provider = build_configuration_provider(
            project_root=self.project, workplace_root=self.workplace
        )
        self.assertTrue(
            initialize_project_storage(
                self.project, self.workplace, configuration=provider
            )
        )
        self.primary = self.root / "main.jsonl"
        self.primary.write_bytes(_lines(_primary()))
        _write(self.root / "main.json", _binding())
        self.receipt = {
            "session_id": "main",
            "read_file": True,
            "file": "main.jsonl",
            "binding": "main.json",
            "messages": True,
            "tools": True,
        }
        self.sources: Row = {
            "schema_version": 1,
            "project_id": "demo",
            "sources": [self.receipt],
        }
        self.owner = WorkplaceAccounting.discover(self.project)

    def cli(self, *args: str, code: int = 0, managed: bool = False) -> Row:
        """Run the public launcher with exact arguments and check its real exit."""
        env = dict(os.environ)
        if managed:
            env.update(PF_TASK_ID="managed", PF_PROJECT_ROOT=str(self.project))
        argv = [
            sys.executable,
            str(ROOT / "bin/pf.py"),
            # Isolate the page read from normal CLI invocation diagnostics.
            *(("--diagnostic-sink", "none") if args[0] == "timeline" else ()),
            "usage",
            *args,
            "--project-root",
            str(self.project),
            "--json",
        ]
        result = subprocess.run(  # nosec B603
            argv,
            cwd=self.root,
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=90,
        )
        self.assertNotIn(CANARY, result.stdout + result.stderr)
        self.assertNotIn(str(self.root), result.stdout)
        if os.environ.get("USAGE_TEST_EVIDENCE"):
            print(
                json.dumps(
                    {
                        "argv": argv,
                        "exit": result.returncode,
                        "expected": code,
                        "stdout": result.stdout,
                        "stderr": result.stderr,
                    }
                )
            )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def collect(self, action: str = "collect", **kwargs: Any) -> Row:
        """Use the same binding on every delivery."""
        return self.cli(
            action, "--file", "main.jsonl", "--binding", "main.json", **kwargs
        )

    def page(self, *args: str, **kwargs: Any) -> Row:
        """Request one page using exactly the currently granted sources."""
        _write(self.root / "sources.json", self.sources)
        return self.cli("timeline", "--sources", "sources.json", *args, **kwargs)

    def worker(self) -> None:
        """Import an explicit, overlapping managed receipt without launching an agent."""
        binding = _binding(True)
        _write(self.root / "exec.json", binding)
        _write(
            self.root / "time.json",
            {
                "schema_version": 1,
                "source_id": WORKER,
                "start": "2026-12-01T00:00:05Z",
                "wall_end": "2026-12-01T00:00:17Z",
                "elapsed_seconds": 12,
                "revision": 2,
                "attribution": binding["attribution"],
            },
        )
        command = {"id": "a", "type": "command_execution", "command": CANARY}
        (self.root / "exec.jsonl").write_bytes(
            _lines(
                [
                    {"type": "thread.started", "thread_id": "separate"},
                    {"type": "turn.started"},
                    {
                        "type": "item.started",
                        "item": {**command, "status": "in_progress"},
                    },
                    {
                        "type": "item.completed",
                        "item": {
                            **command,
                            "status": "completed",
                            "aggregated_output": CANARY,
                            "exit_code": 0,
                        },
                    },
                    {
                        "type": "turn.completed",
                        "usage": {"input_tokens": 6, "output_tokens": 3},
                    },
                ]
            )
        )
        for action, expected in (("import", 1), ("replay", 0)):
            receipt = self.cli(
                action,
                "--binding",
                "exec.json",
                "--file",
                "exec.jsonl",
                "--timing",
                "time.json",
            )
            self.assertEqual(receipt["collection"]["stored"], expected)
            self.assertEqual(receipt["collection"]["activity_stored"], expected)
        self.sources["sources"].append(
            {
                "session_id": WORKER_SESSION,
                "file": "exec.jsonl",
                "read_file": True,
                "binding": "exec.json",
                "tools": True,
            }
        )

    def test_import_resume_and_overlapping_attempt(self) -> None:
        """Prove 18 primary seconds, 30 summed seconds and 25 occupied seconds."""
        data = self.primary.read_bytes()
        self.primary.write_bytes(data[:-5])
        self.assertEqual(
            self.collect(code=2)["collection"]["error"], "oversized_or_torn_line"
        )
        self.assertEqual(self.cli("summary")["totals"]["total"], 24)
        self.primary.write_bytes(data)
        self.assertEqual(self.collect("replay")["collection"]["stored"], 2)
        self.assertEqual(self.collect("import")["collection"]["stored"], 0)
        main = self.cli("project")
        self.assertEqual(main["execution_seconds"], 18)
        self.assertEqual(main["occupied_seconds"], 18)
        self.assertEqual(main["totals"]["input_total"], 30)
        self.assertEqual(main["totals"]["output_total"], 6)
        self.assertEqual(main["totals"]["input_cache_read"], 12)
        self.assertEqual(main["totals"]["total"], 36)
        self.worker()
        total = self.cli("summary")
        self.assertEqual(total["execution_seconds"], 30)
        self.assertEqual(total["occupied_seconds"], 25)
        self.assertEqual(total["totals"]["total"], 45)
        for command in ("summary", "project", "projects", "details"):
            selected = self.cli(command, "--session-id", "main", "--limit", "1")
            self.assertEqual(selected["totals"]["total"], 36)
            self.assertEqual(selected["coverage"]["observed_sources"], 1)
            self.assertEqual(selected["coverage"]["declared_sources"]["partial"], 1)
            if command == "projects":
                self.assertEqual(
                    selected["items"][0]["summary"]["execution_seconds"], 18
                )
            if command == "details":
                self.assertEqual(selected["pagination"]["total"], 2)
                self.assertEqual(len(selected["items"]), 1)
        worker = self.cli(
            "details", "--session-id", WORKER_SESSION, "--kind", "activity"
        )
        self.assertEqual(worker["pagination"]["total"], 1)
        self.assertEqual(worker["execution_seconds"], 12)
        self.assertEqual(worker["totals"]["total"], 9)
        self.assertEqual(self.cli("projects", "--session-id", "missing")["items"], [])

    def test_history_correlation_and_page_integrity(self) -> None:
        """Correlate actual PF storage, messages and tool receipts without writes."""
        # Import concurrently through two real CLI processes. The managed
        # attempt is an existing receipt, with no external agent invocation.
        with ThreadPoolExecutor(max_workers=1) as pool:
            main = pool.submit(self.collect)
            self.worker()
            self.assertEqual(main.result()["collection"]["stored"], 4)
        self.assertEqual(self.cli("summary")["totals"]["total"], 45)
        route = AgentPresenceReader(self.workplace).path("codex", "main")
        route.parent.mkdir(parents=True, exist_ok=True)
        _write(
            route,
            {
                "agent_id": "codex",
                "session_id": "main",
                "project_id": "demo",
                "project_root": str(self.project),
            },
        )
        writer = ChatTranscriptWriter()
        for key in ("first-message", "second-message"):
            writer.append_chat_message(
                self.project,
                session_id="main",
                participant_id="operator",
                participant_role="operator",
                message_role="user",
                content="Count cities",
                turn_id="one",
                message_id=key,
                include_event_content=True,
            )
        writer.append_chat_message(
            self.project,
            session_id=WORKER_CHAT,
            participant_id="codex",
            participant_role="worker",
            message_role="assistant",
            content="Completed",
            turn_id="worker-turn:run:task:attempt:1",
            message_id="report",
            assignment_id_value="task",
        )
        ProcessEventRecorder().emit_process_event(
            self.project,
            "agent.tool.completed",
            session_id="main",
            data={
                "turn_id": "one",
                "tool_use_id": "a",
                "tool_name": "lookup",
                "raw": CANARY,
            },
        )
        self.sources["sources"].extend(
            [
                {"session_id": "main", "transcript": True, "events": True},
                {
                    "session_id": WORKER_CHAT,
                    "binding": "exec.json",
                    "transcript": True,
                    "events": True,
                },
            ]
        )
        reader = ChatTranscriptReader(self.project, workplace=self.workplace)
        metadata, _ = reader.page("main", {"user"}, "", 5, excerpt_limit=0)
        self.assertEqual(len(metadata), 2)
        self.assertNotIn("Count cities", json.dumps(metadata))
        paths = [
            self.owner.database,
            self.project / ".pf/data/pf.sqlite3",
            self.primary,
        ]

        def fingerprints() -> list[str]:
            return [hashlib.sha256(path.read_bytes()).hexdigest() for path in paths]

        before = fingerprints()
        hidden = self.page()
        self.assertNotIn("Count cities", json.dumps(hidden))
        all_items = self.page("--include-content")
        rows = all_items["items"]
        self.assertEqual(sum(r.get("content") == "Count cities" for r in rows), 2)
        self.assertIn("result_missing", all_items["coverage"]["gaps"])
        self.assertIn("event_time_unknown", all_items["coverage"]["gaps"])
        calls = [
            r for r in rows if r.get("call_id") == "a" and r["session_id"] == "main"
        ]
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["parameters"], {"limit": 5})
        self.assertEqual(calls[0]["result"], {"count": 2})
        self.assertIn("journal", calls[0]["sources"])
        self.assertEqual(calls[0]["outcome"], "returned")
        self.assertEqual(len(rows), 8)
        self.assertIn("Provider only", [r.get("content") for r in rows])
        linked = next(r for r in rows if r.get("message_id") == "first-message")
        self.assertCountEqual(
            linked["sources"], ["transcript", "journal", "response_item"]
        )
        self.assertEqual(linked["participant_id"], "operator")
        self.assertEqual(linked["author"], "user")
        self.assertEqual(linked["turn_id"], "one")
        page = self.page("--limit", "3", "--include-content")
        gathered = list(page["items"])
        first = page["pagination"]["next_cursor"]
        while cursor := page["pagination"]["next_cursor"]:
            page = self.page("--limit", "3", "--include-content", "--cursor", cursor)
            gathered.extend(page["items"])
        self.assertEqual(rows, gathered)
        worker = self.page(
            "--run", "run", "--task", "task", "--attempt", "1", "--limit", "1"
        )
        self.assertEqual(worker["pagination"]["total"], 2)
        self.assertEqual(worker["items"][0]["accounting_session_id"], WORKER_SESSION)
        only = self.page("--session-id", WORKER_SESSION)["items"]
        self.assertEqual(len(only), 1)
        self.assertIsNone(only[0]["time"])
        self.assertNotIn("result", only[0])
        self.assertEqual(self.page("--task", "task", "--attempt", "2")["items"], [])
        self.assertEqual(only[0]["attempt_window"]["start"][:19], "2026-12-01T00:00:05")
        self.page("--limit", "3", "--cursor", first, code=1)
        self.page(
            "--limit",
            "3",
            "--include-content",
            "--session-id",
            "main",
            "--cursor",
            first,
            code=1,
        )
        self.assertEqual(fingerprints(), before)
        self.assertNotIn(CANARY.encode(), self.owner.database.read_bytes())
        self.receipt["messages"] = False
        self.receipt["tools"] = False
        restricted = self.page("--include-content")
        self.assertNotIn("Count cities", json.dumps(restricted))
        self.assertNotIn("Provider only", json.dumps(restricted))
        self.assertFalse(any("parameters" in row for row in restricted["items"]))
        self.sources["sources"][2]["messages"] = True
        transcript = self.page("--include-content")
        self.assertIn("Count cities", json.dumps(transcript))
        self.assertNotIn("Provider only", json.dumps(transcript))
        other = _binding(True)
        other["attribution"]["attempt"] = 2
        _write(self.root / "exec.json", other)
        self.page(code=1)
        _write(self.root / "exec.json", _binding(True))
        self.page("--limit", "3", "--include-content", "--cursor", first, code=1)
        _write(
            route,
            {
                "agent_id": "codex",
                "session_id": "main",
                "project_id": "other",
                "project_root": str(self.project),
            },
        )
        self.page(code=1)

    def test_refusals_do_not_expand_access(self) -> None:
        """Reject unmanaged timing, arbitrary input grants and altered receipts."""
        self.cli(
            "import",
            "--file",
            "main.jsonl",
            "--binding",
            "main.json",
            "--timing",
            "missing",
            code=1,
        )
        self.collect(managed=True, code=1)
        self.assertFalse(self.owner.database.exists())
        self.page(code=1)
        self.collect()
        self.page(managed=True, code=1)
        self.page("--session-id", "ungranted", code=1)
        self.sources["project_id"] = "elsewhere"
        self.page(code=1)
        self.sources["project_id"] = "demo"
        self.receipt["read_file"] = False
        self.page(code=1)
        self.receipt["read_file"] = True
        self.receipt["file"] = "missing.jsonl"
        self.assertIn("receipt_missing", self.page()["coverage"]["gaps"])
        self.receipt["file"] = "main.jsonl"
        _write(self.root / "main.json", {**_binding(), "origin_id": "other"})
        self.page(code=1)
        self.collect(code=3)
        _write(self.root / "main.json", _binding())
        with self.primary.open("ab") as stream:
            stream.write(b'{"private":"not-yet-collected"}\n')
        self.assertIn("uncollected_tail", self.page()["coverage"]["gaps"])
        self.primary.write_bytes(
            self.primary.read_bytes().replace(b"Count cities", b"private text")
        )
        self.page(code=1)
        self.assertEqual(self.cli("summary")["totals"]["total"], 36)
