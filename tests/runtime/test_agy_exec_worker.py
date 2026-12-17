#!/usr/bin/env python3
"""Unit tests for `agy_exec_worker` and `agy_catalog`."""

from __future__ import annotations

import json
import os
import stat
import subprocess  # nosec B404
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import agy_catalog  # noqa: E402
import agy_exec_worker  # noqa: E402


def _write_fake_agy(bin_dir: Path, *, mode: str = "success") -> Path:
    fake = bin_dir / "fake_agy.py"
    fake.write_text(
        f"""
from __future__ import annotations

import json
import sys

argv = sys.argv[1:]
if argv == ["models"]:
    print("Fetching available models...")
    print("gemini-4-neon-high\\tGemini 4 Neon (High)")
    print("gemini-4-carbon-low\\tGemini 4 Carbon (Low)")
    raise SystemExit(0)

raw_stdin = sys.stdin.buffer.read().decode("utf-8")
req = json.loads(raw_stdin.splitlines()[0])
if req.get("event") != "user" or not isinstance(req.get("message"), dict):
    raise SystemExit(2)

print(json.dumps({{"event": "init", "conversation_id": "conv-unit-1"}}), flush=True)
if {json.dumps(mode)} == "error":
    print(
        json.dumps(
            {{
                "event": "result",
                "result": {{
                    "conversation_id": "conv-unit-1",
                    "status": "ERROR",
                    "response": "",
                    "error": "simulated failure",
                }},
            }}
        ),
        flush=True,
    )
    raise SystemExit(1)

print(
    json.dumps(
        {{
            "event": "result",
            "result": {{
                "conversation_id": "conv-unit-1",
                "status": "SUCCESS",
                "response": "ok: " + req["message"]["content"],
                "usage": {{"input_tokens": 5, "output_tokens": 2, "total_tokens": 7}},
            }},
        }},
        ensure_ascii=False,
    ),
    flush=True,
)
""".lstrip(),
        encoding="utf-8",
    )
    cmd = bin_dir / "agy.cmd"
    cmd.write_text(
        f'@echo off\n"{sys.executable}" -B "%~dp0fake_agy.py" %*\n', encoding="utf-8"
    )
    shell = bin_dir / "agy"
    shell.write_text(
        f'#!/usr/bin/env sh\n"{sys.executable}" -B "$(dirname "$0")/fake_agy.py" "$@"\n',
        encoding="utf-8",
    )
    shell.chmod(shell.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return cmd if os.name == "nt" else shell


class AgyCatalogUnitTests(unittest.TestCase):
    """Verify `agy models` parsing and executable discovery."""

    def test_parse_models_output(self) -> None:
        raw = (
            "Fetching available models...\n"
            "\n"
            "gemini-4-neon-high\tGemini 4 Neon (High)\n"
            "gemini-4-carbon-low\tGemini 4 Carbon (Low)\n"
            "gemini-4-neon-high\tDuplicate\n"
        )
        models = agy_catalog.parse_agy_models_output(raw)
        self.assertEqual(
            [item["id"] for item in models],
            ["gemini-4-neon-high", "gemini-4-carbon-low"],
        )

    def test_read_agy_catalog_with_fake_binary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            exe = _write_fake_agy(bin_dir)
            catalog = agy_catalog.read_agy_catalog(
                bin_dir, os.environ, executable=str(exe)
            )
            self.assertEqual(catalog["status"], "ready")
            self.assertEqual(len(catalog["models"]), 2)


class AgyWorkerUnitTests(unittest.TestCase):
    """Verify effort/sandbox mapping, NDJSON parsing, and API fallback."""

    def test_mappings_and_command_builder(self) -> None:
        self.assertEqual(agy_exec_worker.map_cli_effort("minimal"), "none")
        self.assertEqual(agy_exec_worker.map_cli_effort("high"), "high")
        self.assertEqual(agy_exec_worker.map_api_thinking_budget("medium"), 8192)
        self.assertTrue(agy_exec_worker.sandbox_enabled("read-only"))
        self.assertFalse(agy_exec_worker.sandbox_enabled("off"))

        cmd = agy_exec_worker.build_agy_command(
            agy_bin="/usr/bin/agy",
            model="gemini-4-neon-high",
            cli_effort="high",
            use_sandbox=True,
            add_dirs=[],
            print_timeout="",
        )
        self.assertIn("stream-json", cmd)
        self.assertIn("--disable-slash-commands", cmd)
        self.assertIn("--sandbox", cmd)

    def test_parse_stream_json_events(self) -> None:
        raw = "\n".join(
            [
                "not-json-warning",
                json.dumps({"event": "init", "conversation_id": "c1"}),
                json.dumps(
                    {
                        "event": "result",
                        "result": {"status": "SUCCESS", "response": "done"},
                    }
                ),
            ]
        )
        result, events = agy_exec_worker.parse_stream_json_events(raw)
        self.assertEqual(len(events), 2)
        assert result is not None
        self.assertEqual(result["response"], "done")

    def test_api_fallback_against_local_mock(self) -> None:
        received: list[dict[str, Any]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append(body)
                if "generationConfig" in body:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"no thinkingConfig"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(
                    json.dumps(
                        {"candidates": [{"content": {"parts": [{"text": "API OK"}]}}]}
                    ).encode("utf-8")
                )

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                prompt = root / "prompt.md"
                capsule = root / "capsule.yaml"
                ws = root / "ws.json"
                out = root / "out.txt"
                prompt.write_text("Prompt", encoding="utf-8")
                capsule.write_text("Capsule", encoding="utf-8")
                ws.write_text("{}", encoding="utf-8")

                env = os.environ.copy()
                for key in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
                    env.pop(key, None)
                env.update(
                    {
                        "PF_AGY_MODE": "api",
                        "PF_AGY_API_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                        "GEMINI_API_KEY": "test-key",
                        "PF_AGENT_MODEL": "gemini-4-carbon-low",
                        "PF_AGY_REASONING_EFFORT": "low",
                        "PF_PROJECT_ROOT": str(root),
                    }
                )
                proc = subprocess.run(  # nosec B603
                    [
                        sys.executable,
                        "-B",
                        str(TOOLS_DIR / "agy_exec_worker.py"),
                        "--worker-prompt",
                        str(prompt),
                        "--capsule",
                        str(capsule),
                        "--workspace-access",
                        str(ws),
                        "--output",
                        str(out),
                    ],
                    env=env,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", errors="replace"))
                self.assertEqual(out.read_text(encoding="utf-8"), "API OK")
                self.assertEqual(len(received), 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
