"""Inspect or migrate the project Work start journal."""

import argparse
import json
from pathlib import Path

from processforge_core.configuration import ConfigurationError
from processforge_core.database import DatabaseError
from processforge_core.executions.model import ExecutionError
from processforge_core.maintenance.contracts import MaintenanceError
from processforge_core.work.start_intent import StartIntentError
from processforge_core.work.start_maintenance import inspect_storage


def work_start_storage(args: argparse.Namespace) -> int:
    project = Path(args.project_root).expanduser().resolve()
    workplace = Path(args.workplace).expanduser().resolve() if args.workplace else None
    if args.rebuild_paths and not args.apply:
        print(json.dumps({"status": "blocked", "reason": "explicit_apply_required"}))
        return 1
    try:
        result = inspect_storage(
            project, workplace, apply=args.apply, rebuild_paths=args.rebuild_paths
        )
    except (
        ConfigurationError,
        DatabaseError,
        ExecutionError,
        MaintenanceError,
        StartIntentError,
    ) as error:
        print(json.dumps({"status": "blocked", "reason": error.code}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0
