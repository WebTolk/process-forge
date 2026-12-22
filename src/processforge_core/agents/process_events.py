"""Record existing process events and coordinate mandatory hook dispatch."""

from __future__ import annotations

import sqlite3
import sys
from contextlib import ExitStack
from contextvars import ContextVar, Token
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..maintenance.storage_migration import StorageMigrationHost
    from ..runtime.tick_summary import TickPolicy, TickSummary

from ..configuration import ConfigurationProvider, PFConfig
from ..database import DatabaseFactory
from ..maintenance.diagnostics import interrupt_dispatch
from ..process_event_journal import DispatchBoundary, ProcessEventJournal
from ..project.configuration_inputs import (
    ProjectConfigurationReader,
    journal_operation_host,
    operation_device_path,
    project_configuration_reader,
)
from ..sqlite_storage import JournalError
from ..work.consistency import RunTaskInputReader
from .hook_dispatch import RuntimeHookDispatcher
from .hook_policy import HookDispatchPolicy
from .telemetry import TelemetryEventService


class PendingDispatchError(JournalError):
    """Report pending event dispatch failures by event ID and reason."""

    def __init__(
        self,
        failures: list[dict[str, str]],
        *,
        boundary: DispatchBoundary = DispatchBoundary(),
        interrupted: Exception | None = None,
    ) -> None:
        """Keep delivery evidence separate from a later page interruption."""
        self.failures = failures
        self.boundary = boundary
        self.interrupted = interrupted
        first = failures[0]
        super().__init__(f"{first['event_id']}: {first['reason']}")


class ProcessEventRecorder:
    """Record lifecycle events in the selected project's journal."""

    def __init__(
        self,
        *,
        journal: ProcessEventJournal | None = None,
        inputs: RunTaskInputReader | None = None,
        hooks: HookDispatchPolicy | None = None,
        telemetry: TelemetryEventService | None = None,
        configuration: ProjectConfigurationReader | ConfigurationProvider | None = None,
        dispatcher: RuntimeHookDispatcher | None = None,
        storage_host: StorageMigrationHost | None = None,
    ) -> None:
        """Bind project event storage, local hook delivery, and telemetry services."""
        self.journal = (
            journal
            if journal is not None
            else ProcessEventJournal(storage_host=storage_host)
        )
        self.inputs = inputs if inputs is not None else RunTaskInputReader()
        if hooks is None:
            hooks = (
                dispatcher.policy if dispatcher is not None else HookDispatchPolicy()
            )
        self.hooks = hooks
        self.telemetry = telemetry if telemetry is not None else TelemetryEventService()
        self.configuration = (
            configuration if configuration is not None else project_configuration_reader
        )
        self.dispatcher = (
            dispatcher
            if dispatcher is not None
            else RuntimeHookDispatcher(policy=self.hooks)
        )

    def delivery_targets(
        self, project_root: Path, event: dict[str, Any]
    ) -> list[dict[str, Any]]:
        """Select stable records for downstream local dispatch."""
        # Only fields consumed by local dispatch belong in the pending journal.
        fields = ("id", "type", "path", "outbox", "blocking")
        return [
            {key: hook[key] for key in fields if key in hook}
            for hook in self.hooks.selected_hooks(project_root, event)
        ]

    def deliver_pending_event(
        self,
        project_root: Path,
        journal: ProcessEventJournal,
        path: Path,
        event: dict[str, Any],
        *,
        admitted_targets: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Send the pending event to its authorized local targets."""
        event_id = self.hooks.event_id_value(event)
        # The admitting transaction already selected these routes. Its caller
        # can still verify and report the receipts if a host tick finishes first.
        targets = admitted_targets
        if targets is None:
            targets = journal.bind_dispatch_targets(
                path, event_id, lambda: self.delivery_targets(project_root, event)
            )
        if targets is None:
            return []  # A concurrent dispatcher already acknowledged this event.
        delivered = self.dispatcher.dispatch_hooks(project_root, event, targets=targets)
        journal.complete_dispatch(path, event_id)
        return delivered

    def flush_pending_dispatches(
        self,
        project_root: Path,
        journal: ProcessEventJournal,
        path: Path,
        *,
        limit: int,
    ) -> None:
        """Replay pending events and report failures for the selected journal."""
        failures: list[dict[str, str]] = []
        boundary = None
        for event_id, position in journal.next_dispatch_page(path, limit=limit):
            try:
                for pending in journal.pending_dispatch(path, event_id=event_id):
                    self.deliver_pending_event(project_root, journal, path, pending)
            except Exception as error:
                local = isinstance(error, (JournalError, OSError, ValueError))
                if local and not interrupt_dispatch(error):
                    failures.append({"event_id": event_id, "reason": str(error)})
                    # A page is ordered by admission, even after cursor wrap.
                    boundary = position
                    continue
                if boundary is None:
                    raise
                raise PendingDispatchError(
                    failures, boundary=boundary, interrupted=error
                ) from error
        if boundary is not None:
            raise PendingDispatchError(failures, boundary=boundary)

    def admit_process_event(
        self,
        project_root: Path,
        event: dict[str, Any],
        *,
        dispatch: bool = True,
        workplace_root: Path | None = None,
        actions: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Check event identity and project policy before persistence."""
        if not (event.get("event_id") or event.get("id")):
            raise JournalError("journal_event_id_required")
        active = _PUBLICATION.get()
        if (
            active is not None
            and active.recorder is self
            and active.project_root == project_root
        ):
            return active.append(event, dispatch=dispatch)
        events_path, config, journal = self._event_journal(project_root, workplace_root)
        if not dispatch:
            return journal.append(
                events_path,
                event,
                event_id_value=self.hooks.event_id_value,
                record=config.logging.events,
            )
        targets = self.delivery_targets(project_root, event)
        inserted, deliveries = journal.append_for_dispatch(
            events_path,
            event,
            event_id_value=self.hooks.event_id_value,
            record=config.logging.events,
            queue_dispatch=bool(targets),
            dispatch_targets=targets,
        )
        for pending in deliveries:
            delivered = self.deliver_pending_event(
                project_root,
                journal,
                events_path,
                pending,
                admitted_targets=targets if inserted else None,
            )
            if actions is not None:
                actions.extend(delivered)
        return inserted

    def admit_tick(
        self,
        project_root: Path,
        event: dict[str, Any],
        report: bytes,
        policy: TickPolicy,
        *,
        expected: int,
        workplace_root: Path | None = None,
    ) -> TickSummary | None:
        """Admit an Inspector pass and retry only its original pending routes.

        A duplicate returns no new summary. Read current_tick independently
        for report recovery, including after an interrupted delivery.
        """
        if _PUBLICATION.get() is not None:
            raise JournalError("journal_publication_nested")
        path, config, journal = self._event_journal(project_root, workplace_root)
        targets = self.delivery_targets(project_root, event)
        summary, pending = journal.append_tick(
            path,
            event,
            report,
            policy,
            expected=expected,
            record=config.logging.events,
            targets=targets,
        )
        for original in pending:
            self.deliver_pending_event(
                project_root,
                journal,
                path,
                original,
                admitted_targets=targets if summary is not None else None,
            )
        return summary

    def current_tick(
        self, project_root: Path, workplace_root: Path | None = None
    ) -> TickSummary | None:
        """Return the current pass even when event history is disabled."""
        path, _, journal = self._event_journal(project_root, workplace_root)
        return journal.current_tick(path)

    def latest_process_event(
        self, project_root: Path, workplace_root: Path | None = None
    ) -> dict[str, Any] | None:
        """Read the latest event with the configured project storage identity."""
        logical, _outbox = self.inputs.event_runtime_paths(project_root)
        if (
            not logical.is_file()
            and not (logical.parents[2] / "data/execution-storage.json").is_file()
        ):
            from ..project_journals import unified_layout

            # The journal of an enrolled project lives in its main database.
            # Losing its binding cannot turn a required read into an empty one.
            if not unified_layout(project_root):
                return None
        events_path, _config, journal = self._event_journal(
            project_root, workplace_root
        )
        return journal.latest(events_path)

    def event_journal_for_project(
        self, project_root: Path, workplace_root: Path | None = None
    ) -> ProcessEventJournal:
        """Use the same configured owner for Runtime reads and event publication."""
        return self._event_journal(project_root, workplace_root)[2]

    def _event_journal(
        self, project_root: Path, workplace_root: Path | None = None
    ) -> tuple[Path, PFConfig, ProcessEventJournal]:
        events_path, _outbox = self.inputs.event_runtime_paths(project_root)
        config = (
            self.configuration.current()
            if isinstance(self.configuration, ConfigurationProvider)
            else self.configuration.project_configuration(
                project_root, workplace_root
            ).config
        )
        journal = self.journal
        if type(journal) is ProcessEventJournal and journal.storage_host is None:
            from ..composition import build_storage_migration_host
            from ..project.metadata import ProjectMetadataReader

            metadata = ProjectMetadataReader(project_root)
            declared = metadata.workplace_manifest()
            owner = metadata.manifest().get("project")
            if isinstance(owner, dict) and owner.get("id"):
                pinned = ConfigurationProvider.pinned(config)
                selected_workplace = workplace_root or (
                    declared.parent if declared else None
                )
                host = journal_operation_host(
                    events_path.with_name("events.sqlite3"),
                    project_root,
                    selected_workplace,
                )
                host = host or build_storage_migration_host(
                    project_root=project_root,
                    workplace_root=selected_workplace,
                    device_config_path=operation_device_path(
                        project_root,
                        selected_workplace,
                        self.configuration.device_path
                        if isinstance(self.configuration, ConfigurationProvider)
                        else None,
                    ),
                    configuration=pinned,
                )
                journal = ProcessEventJournal(driver=journal.driver, storage_host=host)
        if type(journal) is ProcessEventJournal and journal.driver is None:
            journal = ProcessEventJournal(
                driver=DatabaseFactory.resolve_driver(config.database),
                storage_host=journal.storage_host,
            )
        return events_path, config, journal

    def publication(
        self, project_root: Path, workplace_root: Path | None, *, event_time: str
    ) -> ProcessEventPublication:
        """Preflight and retain one short journal admission for Work publication."""
        return ProcessEventPublication(self, project_root, workplace_root, event_time)

    def append_process_event(
        self,
        project_root: Path,
        event: dict[str, Any],
        *,
        dispatch: bool = True,
        workplace_root: Path | None = None,
    ) -> Path:
        """Append an admitted event to its project journal."""
        events_path, _outbox = self.inputs.event_runtime_paths(project_root)
        self.admit_process_event(
            project_root, event, dispatch=dispatch, workplace_root=workplace_root
        )
        return events_path

    def emit_process_event(
        self, project_root: Path, event_type: str, **kwargs: Any
    ) -> dict[str, Any]:
        """Build and append a structured project event using Core telemetry."""
        event = self.telemetry.processforge_event(project_root, event_type, **kwargs)
        active = _PUBLICATION.get()
        if (
            active is not None
            and active.recorder is self
            and active.project_root == project_root
        ):
            event["time"] = active.event_time
        self.append_process_event(project_root, event)
        return event


_PUBLICATION: ContextVar[ProcessEventPublication | None] = ContextVar(
    "pf_process_event_publication", default=None
)


class ProcessEventPublication:
    """One durable SQL batch; dispatch only after its durable commit.

    Resource exits are not injected with frozen domain exceptions. SQL rollback
    is explicit, while the existing connection and gate owners close normally.
    State rendering and projections belong outside this short context.
    """

    def __init__(
        self,
        recorder: ProcessEventRecorder,
        project_root: Path,
        workplace_root: Path | None,
        event_time: str,
    ) -> None:
        """Bind a prepared event writer to its project and recorder."""
        self.recorder, self.project_root = recorder, project_root
        self.workplace_root, self.event_time = workplace_root, event_time
        self.stack = ExitStack()
        self.token: Token[ProcessEventPublication | None] | None = None
        self.connection: sqlite3.Connection | None = None
        self.pending: list[str] = []

    def __enter__(self) -> ProcessEventPublication:
        """Open and bind one project event publication transaction."""
        if _PUBLICATION.get() is not None:
            raise JournalError("journal_publication_nested")
        try:
            self.path, self.config, self.journal = self.recorder._event_journal(
                self.project_root, self.workplace_root
            )
            module = sys.modules.get("pf_native_control")
            current = getattr(module, "current_entry", None)
            entry = current() if callable(current) else None
            if entry is not None:
                self.stack.enter_context(entry.operation())
            # The actual journal open and SQL reservation below are the
            # preflight. Do not hold workplace admission during SQL lock waits.
            self.connection = self.stack.enter_context(
                self.journal.connection(
                    self.path,
                    writable=True,
                    driver=self.journal.driver,
                    storage_host=self.journal.storage_host,
                )
            )
            self.connection.execute("BEGIN IMMEDIATE")
            self.token = _PUBLICATION.set(self)
            return self
        except BaseException:
            self.stack.close()
            raise

    def append(self, event: dict[str, Any], *, dispatch: bool) -> bool:
        """Persist an admitted event through the active writer."""
        if self.connection is None:
            raise JournalError("journal_publication_inactive")
        targets = (
            self.recorder.delivery_targets(self.project_root, event) if dispatch else []
        )
        inserted = self.journal._append(
            self.connection,
            event,
            self.recorder.hooks.event_id_value,
            self.config.logging.events,
            queue_dispatch=bool(targets),
            dispatch_targets=targets,
        )
        if dispatch:
            self.pending.append(self.recorder.hooks.event_id_value(event))
        return inserted

    def __exit__(self, kind: Any, error: Any, traceback: Any) -> None:
        """Commit the publication on normal exit and roll it back if the caller raises."""
        try:
            if self.token is not None:
                _PUBLICATION.reset(self.token)
            if self.connection is not None and self.connection.in_transaction:
                self.connection.execute("ROLLBACK" if kind is not None else "COMMIT")
        finally:
            self.stack.close()
        if kind is None:
            # The batch and its native/admission/identity gates have closed.
            # Dispatch uses existing idempotent event/delivery IDs and outbox.
            for event_id in self.pending:
                for pending in self.journal.pending_dispatch(
                    self.path, event_id=event_id
                ):
                    self.recorder.deliver_pending_event(
                        self.project_root, self.journal, self.path, pending
                    )
