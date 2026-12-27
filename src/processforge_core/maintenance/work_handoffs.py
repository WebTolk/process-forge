"""Join frozen handoff documents to their manifests and explicit Run references."""

from __future__ import annotations

from ..work.import_handoffs import HandoffRecord
from ..work.start_intent import valid_identifier
from .contracts import JsonObject, MaintenanceError
from .import_checks import mapping
from .work_inventory import HANDOFF_DOCUMENTS


def _packages(files: dict[str, bytes]) -> dict[str, dict[str, bytes]]:
    """Group by exact directory name, including packages missing handoff.yaml."""
    packages: dict[str, dict[str, bytes]] = {}
    for path, raw in files.items():
        if not path.startswith("handoffs/"):
            continue
        if path.lower().endswith(".lock.guard") and not raw:
            continue
        ident, _, name = path.removeprefix("handoffs/").partition("/")
        if not valid_identifier(ident) or name not in HANDOFF_DOCUMENTS:
            raise MaintenanceError("work_import_invalid_catalog")
        packages.setdefault(ident, {})[name] = raw
    return packages


def _check_project(data: JsonObject, project_id: str) -> None:
    if data.get("project_id", project_id) != project_id:
        raise MaintenanceError("work_import_invalid_catalog")


def _check_run(run: JsonObject, run_id: str, process: str, project_id: str) -> None:
    _check_project(run, project_id)
    if run.get("id", run_id) != run_id or run.get("process") != process:
        raise MaintenanceError("work_import_invalid_catalog")


def _check_links(
    handoff: JsonObject, runs: dict[str, JsonObject], project_id: str
) -> None:
    source = handoff["from"]
    recipient = handoff["to"]
    for link in (source, recipient, handoff["return_to"]):
        _check_project(link, project_id)

    # A logical source can predate the Run catalog. Never infer a target.
    origin = source["run_id"]
    if origin in runs:
        _check_run(runs[origin], origin, source["process"], project_id)
    destination = handoff["return_to"]
    if "run_id" in destination:
        return_id = destination["run_id"]
        for field in ("process", "to_process"):
            if field in destination and return_id in runs:
                _check_run(runs[return_id], return_id, destination[field], project_id)
    if "target" not in handoff:
        return
    target = handoff["target"]
    _check_project(target, project_id)
    run_id = target["run_id"]
    process = recipient["process"]
    if run_id not in runs or recipient.get("run_id", run_id) != run_id:
        raise MaintenanceError("work_import_invalid_catalog")
    _check_run(runs[run_id], run_id, process, project_id)


def prepare_handoffs(
    files: dict[str, bytes], runs: dict[str, JsonObject], project_id: str
) -> tuple[HandoffRecord, ...]:
    """Check every v1 publication before returning the validated pairs in ID order."""
    records: list[HandoffRecord] = []
    for ident, documents in sorted(_packages(files).items()):
        if documents.keys() != HANDOFF_DOCUMENTS:
            raise MaintenanceError("work_import_invalid_catalog")
        handoff = mapping(documents["handoff.yaml"])
        package = mapping(documents["return-package.yaml"])
        record = HandoffRecord.prepare(
            ident, {"handoff": handoff, "return_package": package}
        )
        inputs = mapping(documents["input-manifest.yaml"])
        outputs = mapping(documents["expected-output.yaml"])
        for data in (handoff, package, inputs, outputs):
            _check_project(data, project_id)
        for manifest in (inputs, outputs):
            version = manifest.get("schema_version")
            if (
                type(version) is not int
                or version != 1
                or manifest.get("handoff_id") != ident
            ):
                raise MaintenanceError("work_import_invalid_catalog")
        if (
            inputs.get("artifacts") != handoff["input_artifacts"]
            or outputs.get("expected_results") != handoff["expected_results"]
        ):
            raise MaintenanceError("work_import_invalid_catalog")
        _check_links(handoff, runs, project_id)
        records.append(record)
    return tuple(records)
