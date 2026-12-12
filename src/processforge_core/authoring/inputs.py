"""Existing authoring mode, transaction paths and read-only input checks."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..work.context_documents import ContextContractInputs
from .plans import AuthoringPlan


class AuthoringInputService:
    """Resolve authoring inputs and select the requested apply mode."""

    def __init__(self) -> None:
        """Initialize the project and document readers used during authoring."""
        self.inputs = ContextContractInputs()

    def mode(self, args: argparse.Namespace) -> str:
        """Resolve the requested authoring mode from CLI flags."""
        apply = bool(getattr(args, "apply", False))
        dry_run = bool(getattr(args, "dry_run", False))
        if apply == dry_run:
            raise SystemExit("FAIL: choose exactly one of --dry-run or --apply")
        if apply:
            return "apply"
        return "dry_run"

    def transaction_root(self, plan: AuthoringPlan) -> Path:
        """Locate the selected plan's transaction directory."""
        return plan.runtime_root / "authoring-transactions" / plan.transaction_id

    def journal_path(self, plan: AuthoringPlan) -> Path:
        """Locate the journal for an authoring plan."""
        return self.transaction_root(plan) / "journal.yaml"

    def incomplete_journals(self, runtime_root: Path) -> list[Path]:
        """Find authoring journals with an unfinished transaction."""
        from .journals import owner

        root = runtime_root / "authoring-transactions"
        with owner(runtime_root).connection() as con:
            if con is not None:
                return [
                    root / tx / "journal.yaml"
                    for (tx,) in con.execute(
                        "SELECT tx FROM history_authoring_heads WHERE state NOT IN ('rolled_back','committed_audit_complete') ORDER BY tx"
                    )
                ]
        if not root.is_dir():
            return []
        incomplete: list[Path] = []
        terminal = {"rolled_back", "committed_audit_complete"}
        for path in sorted(root.glob("*/journal.yaml")):
            data = self.inputs.load_yaml_document(path)
            if str(data.get("state") or "") not in terminal:
                incomplete.append(path)
        return incomplete

    def parent_types(self, destination: Path) -> None:
        """Validate destination and parent types before authoring writes."""
        if destination.exists() and destination.is_dir():
            raise SystemExit(
                f"FAIL: authoring destination is a directory: {destination}"
            )
        parent = destination.parent
        missing: list[Path] = []
        while not parent.exists():
            missing.append(parent)
            if parent == parent.parent:
                break
            parent = parent.parent
        if parent.exists() and not parent.is_dir():
            raise SystemExit(
                f"FAIL: authoring destination parent is not a directory: {parent}"
            )

    def parent_chain(self, path: Path) -> list[Path]:
        """List the missing parents needed to publish an authoring destination."""
        chain: list[Path] = []
        parent = path.parent
        while not parent.exists():
            chain.append(parent)
            if parent == parent.parent:
                break
            parent = parent.parent
        return list(reversed(chain))
