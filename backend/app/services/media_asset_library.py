"""Bounded local media catalog for user-supplied, rights-described assets."""

from __future__ import annotations

import json
from contextlib import closing
import math
import os
import re
import sqlite3
import stat
import subprocess
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictStr


AssetCategory = Literal["footage", "music", "ambience", "sfx"]
RightsStatus = Literal["commercial", "personal_noncommercial", "public_domain", "restricted", "unverified", "prohibited"]
SUPPORTED = {
    "footage": {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"},
    "music": {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"},
    "ambience": {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"},
    "sfx": {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"},
}
MAX_ASSET_BYTES = 512 * 1024 * 1024
MAX_ASSETS_PER_SCAN = 100
MAX_CATALOG_ASSETS = 2000


class AssetMetadataUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tags: list[Annotated[StrictStr, Field(min_length=1, max_length=48)]] = Field(default_factory=list, max_length=24)
    description: StrictStr = Field(default="", max_length=500)
    provenance: StrictStr = Field(default="", max_length=500)
    rights_status: RightsStatus = "unverified"
    license_name: StrictStr = Field(default="", max_length=200)
    restrictions: StrictStr = Field(default="", max_length=500)
    approved_for_use: StrictBool = False


def _is_safe_regular_file(path: Path, root: Path) -> bool:
    try:
        info = path.lstat()
        return (
            stat.S_ISREG(info.st_mode)
            and not stat.S_ISLNK(info.st_mode)
            and info.st_size > 0
            and info.st_size <= MAX_ASSET_BYTES
            and path.resolve(strict=True).is_relative_to(root.resolve(strict=True))
        )
    except (OSError, RuntimeError):
        return False


class LocalAssetLibrary:
    def __init__(self, root: Path | None = None):
        default_root = Path(__file__).absolute().parents[2] / "storage" / "library"
        self.root = Path(os.path.abspath(root or default_root))
        self.database = self.root / "catalog.sqlite3"

    def _prepare(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        if self.root.is_symlink() or not self.root.is_dir() or self.root.resolve(strict=True) != self.root:
            raise OSError("Asset library root is not a safe directory.")
        for category in SUPPORTED:
            folder = self.root / category
            folder.mkdir(exist_ok=True)
            if folder.is_symlink() or folder.resolve(strict=True).parent != self.root:
                raise OSError("Asset category folder is not safe.")
        with closing(self._connect()) as connection:
            connection.execute("""CREATE TABLE IF NOT EXISTS assets (
                asset_id TEXT PRIMARY KEY, category TEXT NOT NULL, relative_path TEXT NOT NULL UNIQUE,
                file_type TEXT NOT NULL, duration REAL, width INTEGER, height INTEGER, file_size INTEGER NOT NULL,
                tags_json TEXT NOT NULL DEFAULT '[]', description TEXT NOT NULL DEFAULT '', provenance TEXT NOT NULL DEFAULT '',
                rights_status TEXT NOT NULL DEFAULT 'unverified', license_name TEXT NOT NULL DEFAULT '',
                restrictions TEXT NOT NULL DEFAULT '', approved_for_use INTEGER NOT NULL DEFAULT 0,
                modified_ns INTEGER NOT NULL DEFAULT 0, file_identity TEXT NOT NULL DEFAULT '',
                indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")
            columns = {row[1] for row in connection.execute("PRAGMA table_info(assets)")}
            if "modified_ns" not in columns:
                connection.execute("ALTER TABLE assets ADD COLUMN modified_ns INTEGER NOT NULL DEFAULT 0")
            if "file_identity" not in columns:
                connection.execute("ALTER TABLE assets ADD COLUMN file_identity TEXT NOT NULL DEFAULT ''")
            connection.commit()

    def _connect(self):
        self.root.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.database, timeout=5)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        return {
            "asset_id": row["asset_id"], "category": row["category"], "relative_path": row["relative_path"],
            "file_type": row["file_type"], "duration_seconds": row["duration"], "width": row["width"],
            "height": row["height"], "file_size": row["file_size"], "tags": json.loads(row["tags_json"]),
            "description": row["description"], "provenance": row["provenance"],
            "rights_status": row["rights_status"], "license_name": row["license_name"],
            "restrictions": row["restrictions"], "approved_for_use": bool(row["approved_for_use"]),
        }

    @staticmethod
    def _probe(path: Path, category: AssetCategory) -> tuple[float | None, int | None, int | None]:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type,width,height,duration", "-of", "json", str(path)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, check=False, shell=False,
        )
        if result.returncode != 0 or len(result.stdout) > 128 * 1024:
            raise ValueError("Asset media could not be inspected.")
        data = json.loads(result.stdout)
        streams = data.get("streams", [])
        video = next((stream for stream in streams if stream.get("codec_type") == "video"), None)
        audio = any(stream.get("codec_type") == "audio" for stream in streams)
        if (category == "footage" and video is None) or (category != "footage" and not audio):
            raise ValueError("Asset does not contain the required media stream.")
        raw_duration = float(data.get("format", {}).get("duration") or (video or {}).get("duration") or 0)
        if not math.isfinite(raw_duration) or raw_duration <= 0 or raw_duration > 7200:
            raise ValueError("Asset duration is outside supported bounds.")
        width = int(video["width"]) if video else None
        height = int(video["height"]) if video else None
        if (width is not None and not 1 <= width <= 16384) or (height is not None and not 1 <= height <= 16384):
            raise ValueError("Asset dimensions are outside supported bounds.")
        return raw_duration, width, height

    def scan(self, category: AssetCategory | None = None) -> dict:
        self._prepare()
        categories = [category] if category else list(SUPPORTED)
        with closing(self._connect()) as connection:
            count = int(connection.execute("SELECT COUNT(*) FROM assets").fetchone()[0])
            added = updated = rejected = 0
            visited = 0
            for kind in categories:
                folder = self.root / kind
                for path in sorted(folder.rglob("*")):
                    if path.is_dir() and not path.is_symlink():
                        continue
                    visited += 1
                    if visited > MAX_ASSETS_PER_SCAN:
                        raise ValueError("A scan is limited to 100 files; scan one category or reduce the folder contents.")
                    if path.suffix.lower() not in SUPPORTED[kind] or not _is_safe_regular_file(path, folder):
                        rejected += 1
                        continue
                    relative_path = path.relative_to(self.root).as_posix()
                    file_stat = path.stat()
                    file_identity = f"{file_stat.st_dev}:{file_stat.st_ino}:{file_stat.st_size}:{file_stat.st_mtime_ns}"
                    existing = connection.execute("SELECT asset_id,file_size,file_identity FROM assets WHERE relative_path=?", (relative_path,)).fetchone()
                    try:
                        duration, width, height = self._probe(path, kind)
                        if self._identity(path) != file_identity:
                            rejected += 1
                            continue
                    except (OSError, ValueError, TypeError, OverflowError, json.JSONDecodeError, subprocess.SubprocessError):
                        rejected += 1
                        continue
                    if existing is None and count >= MAX_CATALOG_ASSETS:
                        rejected += 1
                        continue
                    if existing is None:
                        connection.execute("INSERT INTO assets(asset_id,category,relative_path,file_type,duration,width,height,file_size,modified_ns,file_identity) VALUES(?,?,?,?,?,?,?,?,?,?)",
                                            (uuid4().hex, kind, relative_path, path.suffix.lower(), duration, width, height, file_stat.st_size, file_stat.st_mtime_ns, file_identity))
                        added += 1
                        count += 1
                    else:
                        changed = existing["file_identity"] != file_identity
                        connection.execute("UPDATE assets SET category=?,file_type=?,duration=?,width=?,height=?,file_size=?,modified_ns=?,file_identity=?,rights_status=CASE WHEN ? THEN 'unverified' ELSE rights_status END,approved_for_use=CASE WHEN ? THEN 0 ELSE approved_for_use END,indexed_at=CURRENT_TIMESTAMP WHERE asset_id=?",
                                            (kind, path.suffix.lower(), duration, width, height, file_stat.st_size, file_stat.st_mtime_ns, file_identity, int(changed), int(changed), existing["asset_id"]))
                        updated += 1
            connection.commit()
            return {"indexed": added, "updated": updated, "rejected": rejected, "limit": MAX_ASSETS_PER_SCAN}

    def list_assets(self, category: AssetCategory | None = None, limit: int = 200) -> list[dict]:
        self._prepare()
        with closing(self._connect()) as connection:
            if category:
                rows = connection.execute("SELECT * FROM assets WHERE category=? ORDER BY relative_path LIMIT ?", (category, min(limit, 500)))
            else:
                rows = connection.execute("SELECT * FROM assets ORDER BY category,relative_path LIMIT ?", (min(limit, 500),))
            return [self._row(row) for row in rows]

    def available_approved_assets(self, limit: int = 500) -> list[dict]:
        self._prepare()
        with closing(self._connect()) as connection:
            rows = connection.execute("SELECT * FROM assets WHERE approved_for_use=1 AND rights_status NOT IN ('unverified','prohibited') ORDER BY category,relative_path LIMIT ?", (min(limit, 500),))
            assets = [(self._row(row), row["file_identity"]) for row in rows]
        available = []
        for asset, identity in assets:
            relative = Path(asset["relative_path"])
            if relative.is_absolute() or ".." in relative.parts or not relative.parts or relative.parts[0] != asset["category"]:
                continue
            file_path = self.root / relative
            folder = self.root / asset["category"]
            if _is_safe_regular_file(file_path, folder) and self._identity(file_path) == identity:
                available.append(asset)
        return available

    @staticmethod
    def _identity(path: Path) -> str:
        info = path.stat()
        return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"

    def _stored_identity(self, asset_id: str) -> str:
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT file_identity FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
            return row[0] if row else ""

    def get_asset(self, asset_id: str) -> dict | None:
        self._prepare()
        with closing(self._connect()) as connection:
            row = connection.execute("SELECT * FROM assets WHERE asset_id=?", (asset_id,)).fetchone()
            return self._row(row) if row else None

    def update_metadata(self, asset_id: str, metadata: AssetMetadataUpdate) -> dict | None:
        self._prepare()
        tags = [tag.strip().lower() for tag in metadata.tags]
        if any(not tag or len(tag) > 48 for tag in tags) or len(set(tags)) != len(tags):
            raise ValueError("Tags must be unique, non-empty values of at most 48 characters.")
        if metadata.rights_status in {"unverified", "prohibited"} and metadata.approved_for_use:
            raise ValueError("Unverified or prohibited assets cannot be approved for use.")
        if metadata.approved_for_use and not metadata.provenance.strip():
            raise ValueError("Provenance is required before approving an asset.")
        local_path_pattern = re.compile(r"(?:[A-Za-z]:\\|\\\\[^\\]+\\|(?:^|\s)/(?:[^\s/]+/)+[^\s]+)")
        if any(local_path_pattern.search(value) for value in (metadata.description, metadata.provenance, metadata.restrictions)):
            raise ValueError("Metadata must not contain absolute local paths.")
        if metadata.rights_status in {"commercial", "personal_noncommercial", "restricted"} and metadata.approved_for_use and not metadata.license_name.strip():
            raise ValueError("A license name is required before approving a licensed asset.")
        if metadata.rights_status == "restricted" and metadata.approved_for_use and not metadata.restrictions.strip():
            raise ValueError("Explicit restrictions are required for a restricted license.")
        with closing(self._connect()) as connection:
            connection.execute("UPDATE assets SET tags_json=?,description=?,provenance=?,rights_status=?,license_name=?,restrictions=?,approved_for_use=? WHERE asset_id=?",
                               (json.dumps(tags), metadata.description.strip(), metadata.provenance.strip(), metadata.rights_status,
                                metadata.license_name.strip(), metadata.restrictions.strip(), int(metadata.approved_for_use), asset_id))
            connection.commit()
        return self.get_asset(asset_id)

    def resolve_approved_path(self, asset_id: str, categories: set[str] | None = None) -> tuple[dict, Path]:
        asset = self.get_asset(asset_id)
        if not asset or not asset["approved_for_use"] or asset["rights_status"] in {"unverified", "prohibited"}:
            raise ValueError("Asset is unavailable for automatic use.")
        if categories and asset["category"] not in categories:
            raise ValueError("Asset category is not valid for this operation.")
        relative_path = Path(asset["relative_path"])
        if relative_path.is_absolute() or ".." in relative_path.parts or relative_path.parts[0] != asset["category"]:
            raise ValueError("Asset reference is invalid.")
        path = self.root / relative_path
        folder = self.root / asset["category"]
        if not _is_safe_regular_file(path, folder) or self._identity(path) != self._stored_identity(asset_id):
            raise ValueError("Asset file is unavailable or changed; rescan the library.")
        return asset, path

