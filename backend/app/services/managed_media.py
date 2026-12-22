"""Persistent catalog for source videos stored in the local media workspace."""

from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from pathlib import PureWindowsPath
from threading import RLock
from urllib.parse import urlsplit

MAX_CATALOG_BYTES = 8 * 1024 * 1024
MAX_SOURCE_RECORDS = 500
SUPPORTED_SOURCE_SUFFIXES = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"}


class ManagedMediaCatalogError(OSError):
    """The local managed-source catalog cannot be safely read or written."""


class ManagedMediaCatalog:
    def __init__(self, workspace_provider):
        self._workspace_provider = workspace_provider
        self._lock = RLock()

    def _catalog_path(self) -> Path:
        return self._workspace_provider() / ".clipforge-sources.json"

    @staticmethod
    def _safe_filename(name: object) -> bool:
        return (
            isinstance(name, str)
            and len(name) <= 160
            and Path(name).name == name
            and PureWindowsPath(name).name == name
            and Path(name).suffix.lower() in SUPPORTED_SOURCE_SUFFIXES
            and not any(ord(character) < 32 or character in '<>:"/\\|?*' for character in name)
        )

    def _read_records(self) -> list[dict]:
        catalog = self._catalog_path()
        try:
            if catalog.is_symlink():
                raise ManagedMediaCatalogError("Managed source catalog is unsafe.")
            with catalog.open("rb") as handle:
                raw = handle.read(MAX_CATALOG_BYTES + 1)
        except FileNotFoundError:
            return []
        except ManagedMediaCatalogError:
            raise
        except OSError as error:
            raise ManagedMediaCatalogError("Managed source catalog is unavailable.") from error
        if len(raw) > MAX_CATALOG_BYTES:
            raise ManagedMediaCatalogError("Managed source catalog exceeds its size limit.")
        try:
            records = json.loads(raw)
        except (UnicodeDecodeError, ValueError) as error:
            raise ManagedMediaCatalogError("Managed source catalog is invalid.") from error
        if not isinstance(records, list) or len(records) > MAX_SOURCE_RECORDS:
            raise ManagedMediaCatalogError("Managed source catalog is invalid.")
        return records

    def list_sources(self) -> list[dict]:
        with self._lock:
            records = self._read_records()
            workspace = self._workspace_provider()
            resolved_workspace = workspace.resolve()
            result = []
            for item in records:
                if not isinstance(item, dict):
                    continue
                name = item.get("filename")
                if not self._safe_filename(name):
                    continue
                title = item.get("title")
                duration = item.get("duration_seconds")
                source_url = item.get("source_url")
                imported_at = item.get("imported_at")
                if (
                    not isinstance(title, str) or not 1 <= len(title) <= 200
                    or (duration is not None and (isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration < 0))
                    or (source_url is not None and (not isinstance(source_url, str) or len(source_url) > 2048 or urlsplit(source_url).scheme != "https"))
                    or not isinstance(imported_at, str) or len(imported_at) > 64
                    or item.get("source_type") not in {"local_upload", "direct_download", "youtube_download"}
                ):
                    continue
                path = workspace / name
                try:
                    resolved_path = path.resolve(strict=True)
                    resolved_path.relative_to(resolved_workspace)
                    info = path.lstat()
                    if path.is_symlink() or not path.is_file():
                        continue
                    size = info.st_size
                except (OSError, RuntimeError, ValueError, TypeError):
                    continue
                result.append({
                    "filename": name,
                    "title": title,
                    "duration_seconds": duration,
                    "source_url": source_url,
                    "source_type": item["source_type"],
                    "size_bytes": size,
                    "relative_path": name,
                    "imported_at": imported_at,
                })
            return sorted(result, key=lambda item: item.get("imported_at", ""), reverse=True)

    def register(
        self,
        filename: str,
        *,
        title: str,
        duration: float | None,
        source_url: str | None = None,
        source_type: str = "local_upload",
    ) -> dict:
        with self._lock:
            if not self._safe_filename(filename) or not isinstance(title, str) or not 1 <= len(title) <= 200:
                raise ManagedMediaCatalogError("Managed source metadata is invalid.")
            if source_type not in {"local_upload", "direct_download", "youtube_download"}:
                raise ManagedMediaCatalogError("Managed source type is invalid.")
            if duration is not None and (not math.isfinite(duration) or duration < 0):
                raise ManagedMediaCatalogError("Managed source duration is invalid.")
            workspace = self._workspace_provider()
            path = workspace / filename
            try:
                if path.is_symlink() or not path.is_file():
                    raise OSError("Managed source file is unavailable.")
                size = path.stat().st_size
                records = self._read_records()
            except OSError as error:
                raise ManagedMediaCatalogError("Managed source file or catalog is unavailable.") from error
            record = {
                "filename": filename,
                "title": title,
                "duration_seconds": duration,
                "source_url": source_url,
                "source_type": source_type,
                "relative_path": filename,
                "size_bytes": size,
                "imported_at": datetime.now(timezone.utc).isoformat(),
            }
            # Replace prior record for a same-named source without exposing filesystem paths.
            records = [item for item in records if not isinstance(item, dict) or item.get("filename") != filename]
            if len(records) >= MAX_SOURCE_RECORDS:
                raise ManagedMediaCatalogError("Managed source catalog has reached its item limit.")
            records.append(record)
            catalog = self._catalog_path()
            descriptor, temporary = tempfile.mkstemp(prefix=".clipforge-catalog-", suffix=".partial", dir=workspace)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(records, handle, ensure_ascii=False)
                os.replace(temporary, catalog)
            finally:
                Path(temporary).unlink(missing_ok=True)
            return record
