"""Fetch update manifests and stage artifacts through supported transports."""

from __future__ import annotations

import json
import shutil
from http.client import HTTPException, HTTPMessage
from pathlib import Path
from typing import IO, Any
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .documents import UpdateDocumentReader
from .sites import UpdateSitePolicy


class _UpdateRedirectHandler(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> Request | None:
        """Keep redirects on the remote update transports."""
        if urlparse(newurl).scheme not in {"http", "https"}:
            raise HTTPError(
                req.full_url, code, "Unsupported update redirect scheme", headers, fp
            )
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class UpdateManifestError(ValueError):
    """A required manifest could not be fetched or decoded."""


class UpdateTransferService:
    """Fetch update manifests and copy or download their artifacts."""

    def __init__(self, distribution_root: Path) -> None:
        """Use the selected distribution to resolve local update documents."""
        self.site_policy = UpdateSitePolicy()
        self.documents = UpdateDocumentReader(distribution_root)

    def manifest(
        self, source: dict[str, Any], workplace_root: Path
    ) -> tuple[dict[str, Any], list[str]]:
        """Read the selected update manifest using its configured transport."""
        warnings: list[str] = []
        location = self.site_policy.location(source, "provider")
        if not location:
            return {}, ["missing manifest_url"]
        parsed = urlparse(location)
        scheme = parsed.scheme.lower()
        if scheme == "file" or not scheme:
            path = self.documents.file_url_path(location, workplace_root)
            data = self.documents.document(path)
            if not data:
                return {}, [f"manifest not found or invalid: {path}"]
            return data, warnings
        if scheme in {"http", "https"}:
            try:
                text = self._remote_manifest_text(location)
            except Exception as exc:
                return {}, [f"manifest fetch failed: {exc}"]
            data = self.documents.text(text)
            if not data:
                return {}, [f"manifest response invalid: {location}"]
            return data, warnings
        return {}, [f"manifest_url scheme is unsupported: {scheme}"]

    def required_manifest(
        self, source: dict[str, Any], workplace_root: Path
    ) -> dict[str, Any]:
        """Read a manifest once and distinguish transport, empty and invalid responses."""
        location = self.site_policy.location(source, "provider")
        if not location:
            raise UpdateManifestError("manifest fetch failed: missing manifest_url")
        try:
            scheme = urlparse(location).scheme.lower()
        except ValueError as error:
            raise UpdateManifestError(
                "manifest rejected: invalid manifest URL"
            ) from error
        if scheme not in {"file", "", "http", "https"}:
            raise UpdateManifestError("manifest fetch failed: unsupported scheme")
        try:
            json_only = False
            if scheme in {"file", ""}:
                path = self.documents.file_url_path(location, workplace_root)
                json_only = path.suffix.lower() == ".json"
                text = path.read_text(encoding="utf-8")
            else:
                text = self._remote_manifest_text(location)
        except (OSError, HTTPException) as error:
            raise UpdateManifestError("manifest fetch failed") from error
        except UnicodeError as error:
            raise UpdateManifestError("manifest rejected: invalid UTF-8") from error
        except ValueError as error:
            raise UpdateManifestError(
                "manifest rejected: invalid manifest URL"
            ) from error
        if not text.strip():
            raise UpdateManifestError("manifest empty")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as error:
            if json_only:
                raise UpdateManifestError(
                    "manifest rejected: invalid document"
                ) from error
            data = self._yaml_manifest(text)
        except (ValueError, RecursionError) as error:
            raise UpdateManifestError("manifest rejected: invalid document") from error
        if not isinstance(data, dict):
            raise UpdateManifestError("manifest rejected: expected an object")
        if not data:
            raise UpdateManifestError("manifest empty")
        return data

    @staticmethod
    def _yaml_manifest(text: str) -> Any:
        try:
            import yaml
        except ImportError as error:
            raise UpdateManifestError("manifest rejected: YAML unavailable") from error
        try:
            return yaml.safe_load(text)
        except (ValueError, RecursionError, yaml.YAMLError) as error:
            raise UpdateManifestError("manifest rejected: invalid document") from error

    @staticmethod
    def _remote_manifest_text(location: str) -> str:
        opener = build_opener(_UpdateRedirectHandler())
        with opener.open(location, timeout=15) as response:
            return response.read().decode("utf-8")

    def artifact(
        self, candidate: dict[str, Any], target: Path, workplace_root: Path
    ) -> Path:
        """Stage a copy or download of the selected update artifact."""
        url = str(candidate.get("download_url") or "")
        if not url:
            raise ValueError("candidate has no download_url")
        parsed = urlparse(url)
        if parsed.scheme in {"", "file"}:
            source = self.documents.file_url_path(url, workplace_root)
            if not source.is_file():
                raise FileNotFoundError(source)
            target_name = source.name
            destination = target / target_name
            shutil.copy2(source, destination)
            return destination
        if parsed.scheme in {"http", "https"}:
            destination = target / self.documents.remote_artifact_name(parsed.path)
            opener = build_opener(_UpdateRedirectHandler())
            with (
                opener.open(url, timeout=30) as response,
                destination.open("wb") as output,
            ):
                shutil.copyfileobj(response, output)
            return destination
        raise ValueError(f"unsupported artifact URL scheme: {parsed.scheme}")
