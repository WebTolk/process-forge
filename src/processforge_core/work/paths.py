"""Resolve the project-local locations of Work documents and attempts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from processforge_core.common.ids import safe_id
from processforge_core.project.metadata import ProjectMetadataReader


class WorkPaths:
    """Resolve canonical project-local paths for Work records and artifacts."""

    @staticmethod
    def run_key(run_id: str) -> str:
        """Use the same Run ID for admission, locks and document paths."""
        candidate = str(run_id or "").strip()
        # ProcessExecutionService may append a collision suffix to a truncated id,
        # leaving a valid repeated hyphen such as `review--2`. Preserve that ID.
        return (
            candidate
            if re.fullmatch(r"[a-z0-9]+(?:-+[a-z0-9]+)*", candidate)
            else safe_id(candidate, "run")
        )

    @classmethod
    def assigned_run(cls, task: Mapping[str, object]) -> str:
        """Select Work documents before deriving any physical attempt key."""
        return cls.run_key(str(task.get("run_id") or "run"))

    @staticmethod
    def attempt_run_key(run_id: str) -> str:
        """Address the same worker attempt in SQL and the existing file layout."""
        return safe_id(run_id, "run")

    def run_root(self, project_root: Path, run_id: str) -> Path:
        """Locate the selected run directory below project state."""
        return (
            ProjectMetadataReader(project_root).flow_root()
            / "runs"
            / self.run_key(run_id)
        )

    def run_document(self, project_root: Path, run_id: str) -> Path:
        """Locate the persisted run document."""
        return self.run_root(project_root, run_id) / "run.yaml"

    def assignment_document(self, project_root: Path, task_id: str) -> Path:
        """Locate the persisted task assignment document."""
        return (
            ProjectMetadataReader(project_root).flow_root()
            / "assignments"
            / f"{safe_id(task_id, 'task')}.yaml"
        )

    def task_artifacts(self, project_root: Path, run_id: str, task_id: str) -> Path:
        """Locate the artifact directory for the selected run and task."""
        return (
            ProjectMetadataReader(project_root).flow_root()
            / "artifacts"
            / "runs"
            / safe_id(run_id, "run")
            / safe_id(task_id, "task")
        )

    def summary(self, project_root: Path, run_id: str) -> Path:
        """Locate the summary document for the selected run."""
        return self.run_root(project_root, run_id) / "summary.md"

    def handoff(self, project_root: Path, run_id: str) -> Path:
        """Locate the handoff document for a validated run identifier."""
        return (
            ProjectMetadataReader(project_root).flow_root()
            / "handoffs"
            / "runs"
            / f"{self.run_key(run_id)}-handoff.md"
        )

    def worker_prompt(self, project_root: Path, run_id: str, task_id: str) -> Path:
        """Locate the immutable worker prompt for the selected task."""
        return (
            self.run_root(project_root, run_id)
            / "worker-prompts"
            / f"{safe_id(task_id, 'task')}.md"
        )

    def agent_run(self, project_root: Path, run_id: str, task_id: str) -> Path:
        """Locate the worker attempt state directory for the task."""
        return (
            ProjectMetadataReader(project_root).flow_root()
            / "runtime"
            / "agent-runs"
            / self.attempt_run_key(run_id)
            / safe_id(task_id, "task")
        )

    def worker_run(
        self, project_root: Path, run_id: str, task_id: str
    ) -> dict[str, Path]:
        """Locate the worker run files derived from the attempt directory."""
        root = self.agent_run(project_root, run_id, task_id)
        return {
            "root": root,
            "status": root / "status.json",
            "command": root / "command.json",
            "process": root / "process.json",
            "exit": root / "exit.json",
            "stdout": root / "stdout.log",
            "stderr": root / "stderr.log",
            "heartbeat": root / "heartbeat.json",
            "collection": root / "collection-report.md",
            "workspace_access": root / "workspace-access.json",
        }
