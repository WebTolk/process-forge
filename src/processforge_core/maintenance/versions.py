"""Pure update manifest normalization and version selection rules."""

from __future__ import annotations

import hashlib
from typing import Any

from processforge_core.common.ids import safe_id
from processforge_core.common.release_identity import ReleaseKey, release_key
from processforge_core.maintenance.sites import UpdateSitePolicy


class UpdateVersionSelectionPolicy:
    """Select existing update records without fetching or applying updates."""

    def __init__(self) -> None:
        """Use the update site policy to resolve manifest locations."""
        self._update_site_policy = UpdateSitePolicy()

    def latest(
        self, update_index: dict[str, Any], channel: str
    ) -> dict[str, Any] | None:
        channels = (
            update_index.get("channels", {})
            if isinstance(update_index.get("channels"), dict)
            else {}
        )
        latest = None
        channel_data = channels.get(channel)
        if isinstance(channel_data, dict):
            latest = channel_data.get("latest")
        elif isinstance(channel_data, str):
            latest = channel_data
        versions = (
            update_index.get("versions")
            if isinstance(update_index.get("versions"), list)
            else []
        )
        if latest is not None and release_key(latest) is None:
            raise ValueError("channel latest version is not valid SemVer 2.0.0")
        for item in versions:
            if (
                latest is not None
                and isinstance(item, dict)
                and item.get("version") == latest
            ):
                return item
        return None

    def normalize(
        self, raw: dict[str, Any], site: dict[str, Any], channel: str
    ) -> list[dict[str, Any]]:
        subject = site.get("subject") if isinstance(site.get("subject"), dict) else {}
        manifest_subject = (
            raw.get("subject") if isinstance(raw.get("subject"), dict) else {}
        )
        subject_type = str(manifest_subject.get("type") or subject.get("type") or "")
        subject_id = str(manifest_subject.get("id") or subject.get("id") or "")
        source = site.get("source") if isinstance(site.get("source"), dict) else site
        source_id = str(source.get("id") or site.get("site_id") or "update-site")
        manifest_url = self._update_site_policy.location(source, "provider")
        site_changelog = str(source.get("changelog_url") or "")
        versions: list[dict[str, Any]] = []

        channels = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
        channel_data = channels.get(channel)
        if isinstance(channel_data, dict):
            for item in (
                channel_data.get("versions", [])
                if isinstance(channel_data.get("versions"), list)
                else []
            ):
                if not isinstance(item, dict):
                    continue
                versions.append(
                    {
                        "subject": {
                            "type": subject_type,
                            "id": subject_id,
                            "scope": str(subject.get("scope") or "global"),
                        },
                        "version": item.get("version"),
                        "source_id": source_id,
                        "manifest_url": manifest_url,
                        "changelog_url": str(
                            item.get("changelog_url") or site_changelog
                        ),
                        "download_url": str(
                            item.get("download_url") or item.get("url") or ""
                        ),
                        "sha256": str(item.get("sha256") or ""),
                        "size_bytes": item.get("size_bytes") or item.get("size"),
                        "breaking": bool(item.get("breaking", False)),
                        "migration_required": bool(
                            item.get("migration_required", False)
                        ),
                        "notes": item.get("notes"),
                        "post_update_doctor": item.get("post_update_doctor")
                        if isinstance(item.get("post_update_doctor"), list)
                        else [],
                        "update_policy": item.get("update_policy")
                        if isinstance(item.get("update_policy"), dict)
                        else {},
                    }
                )

        for manifest_subject_item in (
            raw.get("subjects", []) if isinstance(raw.get("subjects"), list) else []
        ):
            if not isinstance(manifest_subject_item, dict):
                continue
            normalized_subject = {
                "type": str(manifest_subject_item.get("type") or subject_type),
                "id": str(manifest_subject_item.get("id") or subject_id),
                "scope": str(
                    subject.get("scope")
                    or manifest_subject_item.get("scope")
                    or "global"
                ),
            }
            if (
                normalized_subject["id"]
                and subject_id
                and normalized_subject["id"] != subject_id
            ):
                continue
            for item in (
                manifest_subject_item.get("versions", [])
                if isinstance(manifest_subject_item.get("versions"), list)
                else []
            ):
                if not isinstance(item, dict):
                    continue
                item_channels = item.get("channels")
                if isinstance(item_channels, list) and channel not in item_channels:
                    continue
                artifacts = (
                    item.get("artifacts")
                    if isinstance(item.get("artifacts"), list)
                    else []
                )
                artifact = next(
                    (entry for entry in artifacts if isinstance(entry, dict)), {}
                )
                migration = (
                    item.get("migration")
                    if isinstance(item.get("migration"), dict)
                    else {}
                )
                release = (
                    item.get("release") if isinstance(item.get("release"), dict) else {}
                )
                versions.append(
                    {
                        "subject": normalized_subject,
                        "version": item.get("version"),
                        "source_id": source_id,
                        "manifest_url": manifest_url,
                        "changelog_url": str(
                            item.get("changelog_url")
                            or release.get("changelog_url")
                            or site_changelog
                        ),
                        "download_url": str(artifact.get("url") or ""),
                        "sha256": str(artifact.get("sha256") or ""),
                        "size_bytes": artifact.get("size")
                        or artifact.get("size_bytes"),
                        "breaking": any(
                            bool(change.get("breaking"))
                            for change in item.get("changes", [])
                            if isinstance(change, dict)
                        ),
                        "migration_required": bool(migration.get("required", False)),
                        "notes": item.get("notes"),
                        "post_update_doctor": item.get("post_update_doctor")
                        if isinstance(item.get("post_update_doctor"), list)
                        else [],
                        "update_policy": item.get("update_policy")
                        if isinstance(item.get("update_policy"), dict)
                        else {},
                    }
                )
        return versions

    def select(
        self, versions: list[dict[str, Any]], installed: str | None
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Return the preferred release and warnings in the legacy result format."""
        selected, warnings, conflict = self.select_admissible(versions, installed)
        if conflict and conflict not in warnings:
            warnings.append(conflict)
        return selected, warnings

    def select_admissible(
        self,
        versions: list[dict[str, Any]],
        installed: str | None,
        *,
        pin_version: str | None = None,
        allow_major: bool = True,
    ) -> tuple[dict[str, Any] | None, list[str], str | None]:
        """Select the greatest admissible newer release, preserving ties by input order."""
        installed_key = release_key(installed)
        if installed is not None and installed_key is None:
            return None, [], "installed version is not valid SemVer 2.0.0"
        if pin_version == "":
            pin_version = None
        if pin_version is not None and release_key(pin_version) is None:
            return None, [], "pin_version is not valid SemVer 2.0.0"

        newer: list[tuple[ReleaseKey, dict[str, Any]]] = []
        warnings: list[str] = []
        for record in versions:
            key = release_key(record.get("version"))
            if key is None:
                if not warnings:
                    warnings.append("manifest contains an invalid SemVer 2.0.0 release")
            elif installed_key is None or key > installed_key:
                newer.append((key, record))

        conflict = None
        newer.sort(key=lambda pair: pair[0])
        for key, record in reversed(newer):
            available = record["version"]
            if pin_version is not None and available != pin_version:
                reason = f"candidate {available} blocked by pin_version {pin_version}"
            elif (
                not allow_major
                and installed_key is not None
                and key[0][0] != installed_key[0][0]
            ):
                reason = f"candidate {available} blocked by allow_major=false"
            else:
                return record, warnings, None
            if conflict is None:
                conflict = reason
        return None, warnings, conflict or (warnings[0] if warnings else None)

    def cached_candidate_error(self, candidate: dict[str, Any]) -> str | None:
        """Recheck candidates persisted by older versions before staging or use."""
        policy = candidate.get("update_policy")
        policy = policy if isinstance(policy, dict) else {}
        selected, _, conflict = self.select_admissible(
            [{"version": candidate.get("available_version")}],
            candidate.get("installed_version"),
            pin_version=policy.get("pin_version"),
            allow_major=policy.get("allow_major") is not False,
        )
        return (
            None
            if selected
            else conflict or "candidate is not newer than the installed version"
        )

    def candidate_id(
        self, subject_type: str, subject_id: str, available_version: str, source_id: str
    ) -> str:
        """Derive a stable identifier from the subject, offered version and source."""
        raw = f"{subject_type}:{subject_id}:{available_version}:{source_id}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        return f"candidate-{safe_id(subject_type)}-{safe_id(subject_id)}-{safe_id(available_version)}-{digest}"
