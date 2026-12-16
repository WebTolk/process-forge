"""Validate update documents against their schema and source contracts."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from ..common.checks import Check, check
from ..common.values import as_dict
from .documents import UpdateDocumentReader
from .schema_checks import UpdateSchemaChecks
from .source_contracts import UpdateSourceContractPolicy

SHA256_HEX_RE = re.compile(r"^[A-Fa-f0-9]{64}$")


class UpdateDocumentValidationService:
    """Validate existing update document semantics through concrete Core owners."""

    def __init__(self, distribution_root: Path) -> None:
        """Bind the schemas and update-source rules for document validation."""
        self.schema_checks = UpdateSchemaChecks(distribution_root)
        self.source_contracts = UpdateSourceContractPolicy()

    def official_pack_manifest_error(
        self, data: dict[str, Any], pack_id: str, channel: str
    ) -> str | None:
        """Check the two manifest layouts consumed by pack release selection."""
        declared = data.get("subject", {})
        if not isinstance(declared, dict):
            return "manifest rejected: invalid subject"
        if (
            declared.get("id", pack_id) != pack_id
            or declared.get("type", "process_package") != "process_package"
        ):
            return "manifest rejected: official process pack subject mismatch"
        channels = data.get("channels", {})
        subjects = data.get("subjects", [])
        if (
            not isinstance(channels, dict)
            or not isinstance(subjects, list)
            or any(not isinstance(subject, dict) for subject in subjects)
        ):
            return "manifest rejected: invalid release catalog"
        if "subjects" in data:
            # Validate the normalized envelope and subject identities. Pack
            # releases have their own shape and tolerate mixed SemVer catalogs.
            catalog = [
                {**entry, "versions": []}
                if isinstance(entry.get("versions"), list)
                else entry
                for entry in subjects
            ]
            checks = self.normalized_manifest(
                {**data, "subjects": catalog}, Path("manifest")
            )
            if any(item.level == "FAIL" for item in checks):
                return "manifest rejected: invalid normalized catalog"
        elif "schema_version" in data and (
            not self.schema_checks.type_matches(data["schema_version"], "integer")
            or data["schema_version"] != 1
        ):
            return "manifest rejected: unsupported schema version"
        relevant = [subject for subject in subjects if subject.get("id") == pack_id]
        # A normalized manifest can use channels only for metadata. In a
        # channel-only manifest the version lists are the catalog itself.
        channel_catalog = {
            key: entry
            for key, entry in channels.items()
            if isinstance(entry, dict) and "versions" in entry
        }
        if not subjects and not channel_catalog:
            if "subjects" in data:
                return None
            return "manifest rejected: invalid release catalog"
        if (
            subjects
            and not channel_catalog
            and not any(subject["type"] == "process_package" for subject in relevant)
        ):
            return "manifest rejected: official process pack subject mismatch"
        if channel in channel_catalog:
            relevant.append(channel_catalog[channel])
        elif channel in channels and not subjects:
            return "manifest rejected: invalid release channel"
        elif not subjects:
            relevant.extend(channel_catalog.values())
        for entry in relevant:
            releases = entry.get("versions")
            if not isinstance(releases, list) or any(
                not self._pack_release_shape(release) for release in releases
            ):
                return "manifest rejected: invalid release list"
        return None

    @staticmethod
    def _pack_release_shape(release: object) -> bool:
        """Check structure before normalization coerces URLs and hashes to text."""
        if not isinstance(release, dict):
            return False
        version = release.get("version")
        channels = release.get("channels", [])
        artifacts = release.get("artifacts", [])
        if (
            not isinstance(version, str)
            or not version.strip()
            or not isinstance(channels, list)
            or any(not isinstance(name, str) or not name.strip() for name in channels)
            or not isinstance(artifacts, list)
            or not isinstance(release.get("changes", []), list)
        ):
            return False
        return all(
            isinstance(item, dict)
            and all(
                item.get(key) is None or isinstance(item[key], str)
                for key in ("download_url", "url", "sha256")
            )
            for item in (release, *artifacts)
        )

    def official_pack_artifact_error(
        self, release: dict[str, Any], source: dict[str, Any]
    ) -> str | None:
        """Check the artifact of the release selected under the existing policy."""
        url = release.get("download_url") or ""
        if not url.strip():
            return "manifest rejected: missing artifact URL"
        try:
            parsed = urlparse(url)
            if parsed.scheme or not release.get("channel_catalog"):
                if not self.source_contracts.artifact_url_shape(url, source)[0]:
                    return "manifest rejected: invalid artifact URL"
            if parsed.scheme in {"http", "https"}:
                UpdateDocumentReader.remote_artifact_name(parsed.path)
            elif parsed.scheme in {"", "file"}:
                # Check the final component before Path collapses dot segments.
                local, is_url = UpdateDocumentReader.local_file_reference(url)
                name = local.replace("\\", "/").rsplit("/", 1)[-1].strip()
                if (
                    is_url != (parsed.scheme == "file")
                    or name in {"", ".", ".."}
                    or "\x00" in local
                ):
                    return "manifest rejected: invalid artifact URL"
        except ValueError:
            return "manifest rejected: invalid artifact URL"
        if not SHA256_HEX_RE.fullmatch(release.get("sha256") or ""):
            return "manifest rejected: artifact SHA-256 must be 64 hex characters"
        return None

    def cached_artifact_error(self, candidate: dict[str, Any]) -> str | None:
        """Check a stored remote destination before replacing an existing stage."""
        url = str(candidate.get("download_url") or "")
        try:
            parsed = urlparse(url)
            if parsed.scheme in {"http", "https"}:
                valid, reason = self.source_contracts.remote_url_shape(
                    url, require_https=False
                )
                if not valid:
                    return f"invalid remote artifact URL: {reason}"
                UpdateDocumentReader.remote_artifact_name(parsed.path)
        except ValueError:
            return "invalid remote artifact URL"
        return None

    def site_overrides(self, data: dict[str, Any], path: Path) -> list[Check]:
        """Validate override shape and environment references for each site."""
        checks: list[Check] = []
        if not data:
            return [check("FAIL", f"{path} missing or invalid")]
        self.schema_checks.append(
            checks, data, "update-site-overrides.schema.json", str(path)
        )
        overrides = data.get("overrides")
        if not isinstance(overrides, list):
            checks.append(check("FAIL", f"{path} overrides must be a list"))
            return checks
        seen: set[str] = set()
        for index, item in enumerate(overrides):
            label = f"overrides[{index}]"
            if not isinstance(item, dict):
                checks.append(check("FAIL", f"{label} must be an object"))
                continue
            site_id = item.get("site_id")
            subject_id = item.get("subject_id")
            if isinstance(site_id, str) and site_id.strip():
                if site_id in seen:
                    checks.append(check("FAIL", f"{label} duplicate site_id {site_id}"))
                seen.add(site_id)
            elif not (
                isinstance(subject_id, str) and subject_id.strip()
            ) and not isinstance(item.get("subject"), dict):
                checks.append(
                    check("FAIL", f"{label} missing site_id, subject_id, or subject")
                )
            if "enabled" in item and not isinstance(item.get("enabled"), bool):
                checks.append(check("FAIL", f"{label}.enabled must be boolean"))
            if "disabled" in item and not isinstance(item.get("disabled"), bool):
                checks.append(check("FAIL", f"{label}.disabled must be boolean"))
            if "channels" in item and (
                not isinstance(item.get("channels"), list)
                or not all(
                    isinstance(channel, str) and channel.strip()
                    for channel in item.get("channels", [])
                )
            ):
                checks.append(
                    check(
                        "FAIL", f"{label}.channels must be a list of non-empty strings"
                    )
                )
            self.source_contracts.append_env_checks(checks, item, label)
            preserved = as_dict(item.get("preserved_local"))
            self.source_contracts.append_env_checks(
                checks, preserved, f"{label}.preserved_local"
            )
        if not checks:
            checks.append(check("PASS", f"{path} valid update site overrides"))
        return checks

    def normalized_manifest(self, data: dict[str, Any], path: Path) -> list[Check]:
        """Check release manifest schema, product identity and artifact fields."""
        checks: list[Check] = []
        self.schema_checks.append(
            checks, data, "normalized-update-manifest.schema.json", str(path)
        )
        if data.get("schema_version") != 1:
            checks.append(check("FAIL", f"{path} schema_version must be 1"))
        product = as_dict(data.get("product"))
        if not product.get("id"):
            checks.append(check("FAIL", f"{path} product.id missing"))
        subjects = data.get("subjects")
        if not isinstance(subjects, list):
            checks.append(check("FAIL", f"{path} subjects must be a list"))
            return checks
        for subject_index, subject in enumerate(subjects):
            if not isinstance(subject, dict):
                checks.append(
                    check("FAIL", f"subjects[{subject_index}] must be an object")
                )
                continue
            for key in ("type", "id"):
                if (
                    not isinstance(subject.get(key), str)
                    or not str(subject.get(key)).strip()
                ):
                    checks.append(
                        check("FAIL", f"subjects[{subject_index}].{key} missing")
                    )
            versions = subject.get("versions")
            if not isinstance(versions, list):
                checks.append(
                    check("FAIL", f"subjects[{subject_index}].versions must be a list")
                )
                continue
            for version_index, version in enumerate(versions):
                if not isinstance(version, dict):
                    checks.append(
                        check(
                            "FAIL",
                            f"subjects[{subject_index}].versions[{version_index}] must be an object",
                        )
                    )
                    continue
                artifacts = version.get("artifacts")
                if not isinstance(artifacts, list):
                    checks.append(
                        check(
                            "FAIL",
                            f"subjects[{subject_index}].versions[{version_index}].artifacts must be a list",
                        )
                    )
                    continue
                for artifact_index, artifact in enumerate(artifacts):
                    if not isinstance(artifact, dict):
                        checks.append(
                            check(
                                "FAIL",
                                f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}] must be an object",
                            )
                        )
                        continue
                    artifact_url = artifact.get("url")
                    if not artifact_url:
                        checks.append(
                            check(
                                "FAIL",
                                f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}].url missing",
                            )
                        )
                    elif not isinstance(artifact_url, str):
                        checks.append(
                            check(
                                "FAIL",
                                f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}].url must be a string",
                            )
                        )
                    else:
                        valid, reason = self.source_contracts.artifact_url_shape(
                            artifact_url, artifact
                        )
                        if not valid:
                            checks.append(
                                check(
                                    "FAIL",
                                    f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}].url {reason}",
                                )
                            )
                    artifact_sha256 = artifact.get("sha256")
                    if not artifact_sha256:
                        checks.append(
                            check(
                                "FAIL",
                                f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}].sha256 missing",
                            )
                        )
                    elif not isinstance(
                        artifact_sha256, str
                    ) or not SHA256_HEX_RE.fullmatch(artifact_sha256):
                        checks.append(
                            check(
                                "FAIL",
                                f"subjects[{subject_index}].versions[{version_index}].artifacts[{artifact_index}].sha256 must be 64 hex characters",
                            )
                        )
        if not checks:
            checks.append(check("PASS", f"{path} valid normalized update manifest"))
        return checks
