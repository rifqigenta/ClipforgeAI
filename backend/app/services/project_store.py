"""Small SQLite store for durable ClipForge projects and pipeline stages.

The store uses only the Python standard library and keeps all paths supplied by
the application relative to its configured workspace. Schema changes are
versioned and additive so existing local media is never touched by migration.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Iterator
from uuid import uuid4


SCHEMA_VERSION = 1
STAGE_STATES = {"queued", "running", "completed", "failed", "cancelled", "waiting_for_approval"}
PIPELINE_STAGES = ("download", "transcribe", "analyze", "render", "approval", "upload")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class ProjectStore:
    """Durable project metadata; media remains in the existing media stores."""

    def __init__(self, database_path: str | Path):
        self.path = Path(database_path)
        self._lock = RLock()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def migrate(self) -> None:
        """Create or upgrade the schema transactionally and idempotently."""
        with self._lock, self._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
            row = db.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
            current = int(row[0]) if row else 0
            if current > SCHEMA_VERSION:
                raise RuntimeError("Project database was created by a newer ClipForge version.")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY, source_url TEXT NOT NULL, source_key TEXT NOT NULL,
                    title TEXT, options_json TEXT NOT NULL, created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS projects_source_key_idx ON projects(source_key);
                CREATE TABLE IF NOT EXISTS stages (
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    name TEXT NOT NULL, status TEXT NOT NULL, input_json TEXT NOT NULL,
                    output_json TEXT, error TEXT, started_at TEXT, finished_at TEXT,
                    updated_at TEXT NOT NULL, PRIMARY KEY(project_id, name)
                );
                CREATE TABLE IF NOT EXISTS candidates (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    start_seconds REAL NOT NULL, end_seconds REAL NOT NULL,
                    score REAL NOT NULL, data_json TEXT NOT NULL, selected INTEGER NOT NULL DEFAULT 0,
                    CHECK(end_seconds > start_seconds), CHECK(score >= 0 AND score <= 100)
                );
                CREATE TABLE IF NOT EXISTS renders (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    candidate_id TEXT REFERENCES candidates(id), output_ref TEXT NOT NULL,
                    status TEXT NOT NULL, metadata_json TEXT NOT NULL, created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS uploads (
                    id TEXT PRIMARY KEY, render_id TEXT NOT NULL REFERENCES renders(id),
                    status TEXT NOT NULL, metadata_json TEXT NOT NULL, remote_id TEXT,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
            """)
            db.execute("DELETE FROM schema_version")
            db.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))

    def create_project(self, source_url: str, source_key: str, options: dict, title: str | None = None) -> dict:
        if not source_url or len(source_url) > 2048 or not source_key or len(source_key) > 256:
            raise ValueError("Project source reference is invalid.")
        now, project_id = _now(), str(uuid4())
        with self._lock, self._connection() as db:
            db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (project_id, source_url, source_key, title, json.dumps(options, ensure_ascii=False), now, now))
            for stage in PIPELINE_STAGES:
                status = "queued" if stage == "download" else "queued"
                db.execute("INSERT INTO stages(project_id,name,status,input_json,updated_at) VALUES (?,?,?,?,?)",
                           (project_id, stage, status, "{}", now))
        return self.get_project(project_id)  # type: ignore[return-value]

    def get_project(self, project_id: str) -> dict | None:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["options"] = json.loads(result.pop("options_json"))
            result["stages"] = [dict(stage) for stage in db.execute(
                "SELECT * FROM stages WHERE project_id=? ORDER BY rowid", (project_id,))]
            for stage in result["stages"]:
                stage["input"] = json.loads(stage.pop("input_json"))
                stage["output"] = json.loads(stage.pop("output_json")) if stage["output_json"] else None
            return result

    def find_by_source(self, source_key: str) -> list[dict]:
        with self._lock, self._connection() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM projects WHERE source_key=? ORDER BY created_at DESC", (source_key,))]
        return [project for project_id in ids if (project := self.get_project(project_id)) is not None]

    def update_stage(self, project_id: str, name: str, status: str, *, inputs: dict | None = None,
                     output: dict | None = None, error: str | None = None) -> None:
        if name not in PIPELINE_STAGES or status not in STAGE_STATES:
            raise ValueError("Pipeline stage or status is invalid.")
        now = _now()
        with self._lock, self._connection() as db:
            prior = db.execute("SELECT status FROM stages WHERE project_id=? AND name=?", (project_id, name)).fetchone()
            if prior is None:
                raise KeyError("Project or pipeline stage was not found.")
            started = now if status == "running" else None
            finished = now if status in {"completed", "failed", "cancelled", "waiting_for_approval"} else None
            db.execute("""UPDATE stages SET status=?, input_json=COALESCE(?,input_json),
                       output_json=COALESCE(?,output_json), error=?,
                       started_at=COALESCE(?,started_at), finished_at=?, updated_at=?
                       WHERE project_id=? AND name=?""",
                       (status, json.dumps(inputs, ensure_ascii=False) if inputs is not None else None,
                        json.dumps(output, ensure_ascii=False) if output is not None else None,
                        error, started, finished, now, project_id, name))
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (now, project_id))

