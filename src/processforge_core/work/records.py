"""Internal live Run/Assignment reader; callers supply validated identifiers."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator

from ..common.yaml_io import _parse_simple_yaml
from ..documents.reader import YamlDocumentReader
from .inventory import WorkInventory
from .metadata import WorkMetadataReadPass
from .projection import WorkProjectionPolicy

if TYPE_CHECKING:
    from .history_catalog import HistorySnapshot

__all__ = ()


@dataclass(frozen=True, init=False)
class _ProjectWorkDocuments:
    project_root: Path
    documents: YamlDocumentReader
    _use_project_history: bool = field(init=False, repr=False)

    def __init__(self, project_root: Path, documents: YamlDocumentReader | None = None):
        object.__setattr__(self, "project_root", project_root)
        object.__setattr__(self, "_use_project_history", documents is None)
        if documents is None:
            documents = YamlDocumentReader(_parse_simple_yaml)
        object.__setattr__(self, "documents", documents)


@dataclass(frozen=True, init=False)
class YamlWorkRecordReader(_ProjectWorkDocuments):
    @property
    def flow_root(self) -> Path:
        return self.project_root / ".pf"

    def assignment_path(self, assignment_id: str) -> Path:
        return self.flow_root / "assignments" / f"{assignment_id}.yaml"

    def runs(self) -> Iterator[tuple[Path, dict[str, Any]]]:
        from .history_catalog import WorkHistoryCatalog

        if self._use_project_history:
            archive = WorkHistoryCatalog.published(self.project_root, self.flow_root)
            if archive is not None:
                with archive.snapshot() as snapshot:
                    yield from snapshot.runs()
                return
        yield from WorkInventory(self.flow_root, self.documents.load).runs()

    def load_run(self, run_id: str) -> dict[str, Any]:
        path = self.flow_root / "runs" / run_id / "run.yaml"
        return self._load(path, "run", run_id)

    def load_assignment(self, assignment_id: str) -> dict[str, Any]:
        return self._load(
            self.assignment_path(assignment_id), "assignment", assignment_id
        )

    def _load(self, path: Path, kind: str, identifier: str) -> dict[str, Any]:
        value = self.documents.load(path)
        if value or not self._use_project_history or path.exists():
            return value
        from .history_catalog import archived_terminal

        return archived_terminal(self.project_root, self.flow_root, kind, identifier)


@dataclass(frozen=True, init=False)
class CurrentWorkService(_ProjectWorkDocuments):
    work_metadata: Callable[[], WorkMetadataReadPass | HistorySnapshot] | None = field(
        default=None, kw_only=True, repr=False, compare=False
    )

    def __init__(
        self,
        project_root: Path,
        documents: YamlDocumentReader | None = None,
        *,
        work_metadata: Callable[[], WorkMetadataReadPass | HistorySnapshot] | None = None,
    ):
        super().__init__(project_root, documents)
        object.__setattr__(self, "work_metadata", work_metadata)

    def summary(self) -> dict[str, Any]:
        active = self.active_items()
        projection = WorkProjectionPolicy()
        return {
            "governed": bool(active),
            "active_runs": projection.compact_active_runs(active),
            "active_work": active[:10],
            "recommendation": "continue" if active else "start_work",
        }

    def active_items(self) -> list[dict[str, Any]]:
        return [
            item
            for item in self.items()
            if item["state"] == "active" and not item["bootstrap_placeholder"]
        ]

    def find_by_objective(self, objective: str) -> dict[str, Any]:
        projection = WorkProjectionPolicy()
        normalized = projection.normalize_objective(objective)
        active: list[dict[str, Any]] = []
        historical: list[dict[str, Any]] = []
        for item in self.items(objective=objective):
            if (
                item["bootstrap_placeholder"]
                or projection.normalize_objective(str(item.get("objective") or ""))
                != normalized
            ):
                continue
            if item["state"] == "active":
                active.append(item)
            elif item["state"] == "historical":
                historical.append(item)
        return {"active": active[0] if active else None, "historical": historical}

    def items(self, *, objective: str | None = None) -> list[dict[str, Any]]:
        from .history_catalog import WorkHistoryCatalog

        if self.work_metadata is not None:
            return self._items(self.work_metadata())
        if self._use_project_history:
            archive = WorkHistoryCatalog.published(
                self.project_root, self.project_root / ".pf"
            )
            if archive is not None:
                with archive.snapshot(objective) as snapshot:
                    return self._items(snapshot)
        return self._items(WorkMetadataReadPass(self.project_root, self.documents))

    def _items(
        self, records: WorkMetadataReadPass | HistorySnapshot
    ) -> list[dict[str, Any]]:
        from .history_catalog import HistorySnapshot

        projection = WorkProjectionPolicy()
        rows: list[dict[str, Any]] = []
        for run_path, run in records.runs():
            run_status = str(run.get("status") or "")
            run_id = str(run.get("id") or run_path.parent.name)
            tasks_value = (
                records.members(run_id, run)
                if isinstance(records, HistorySnapshot)
                else run.get("tasks")
            )
            tasks = tasks_value if isinstance(tasks_value, list) else []
            if not tasks and not (isinstance(run.get("tasks"), list) and run["tasks"]):
                rows.append(
                    projection.work_item(
                        run_id=run_id, run_status=run_status, task={}, run=run
                    )
                )
            for entry in tasks:
                if not isinstance(entry, dict):
                    continue
                task_id = str(entry.get("id") or "")
                task = (
                    records.assignment(task_id)
                    if records.assignment_exists(task_id)
                    else {
                        "id": task_id,
                        "status": entry.get("status"),
                        "objective": run.get("objective"),
                    }
                )
                rows.append(
                    projection.work_item(
                        run_id=run_id, run_status=run_status, task=task, run=run
                    )
                )
        if records.assignment_exists("first-assignment"):
            task = records.assignment("first-assignment")
            rows.append(
                projection.work_item(run_id="", run_status="", task=task, run={})
            )
        return rows
