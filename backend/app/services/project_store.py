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


SCHEMA_VERSION = 3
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
            connection.execute("PRAGMA busy_timeout=10000")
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
                    updated_at TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(project_id, name)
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
                CREATE TABLE IF NOT EXISTS render_requests (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    candidate_id TEXT NOT NULL REFERENCES candidates(id), template TEXT NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
                    metadata_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS render_requests_project_idx ON render_requests(project_id,created_at);
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(stages)")}
            if "attempts" not in columns:
                db.execute("ALTER TABLE stages ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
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

    def list_projects(self) -> list[dict]:
        with self._lock, self._connection() as db:
            ids = [row[0] for row in db.execute("SELECT id FROM projects ORDER BY updated_at DESC")]
        return [project for project_id in ids if (project := self.get_project(project_id)) is not None]

    def update_options(self, project_id: str, options: dict) -> None:
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            locked = db.execute("SELECT 1 FROM stages WHERE project_id=? AND name='analyze' AND status IN ('running','completed','waiting_for_approval')", (project_id,)).fetchone()
            if locked:
                raise ValueError("Project options are locked after analysis starts.")
            cursor = db.execute("UPDATE projects SET options_json=?,updated_at=? WHERE id=?", (json.dumps(options, ensure_ascii=False), _now(), project_id))
            if cursor.rowcount != 1:
                raise KeyError("Project not found.")

    def save_candidates(self, project_id: str, candidates: list[dict]) -> None:
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM candidates WHERE project_id=?", (project_id,))
            for candidate in candidates:
                db.execute("INSERT INTO candidates(id,project_id,start_seconds,end_seconds,score,data_json) VALUES(?,?,?,?,?,?)", (candidate["id"], project_id, candidate["start"], candidate["end"], candidate["score"], json.dumps(candidate, ensure_ascii=False)))

    def list_candidates(self, project_id: str) -> list[dict]:
        with self._lock, self._connection() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT data_json FROM candidates WHERE project_id=? ORDER BY score DESC,start_seconds", (project_id,))]

    def select_candidates(self, project_id: str, candidate_ids: list[str]) -> None:
        if len(candidate_ids) > 10 or len(set(candidate_ids)) != len(candidate_ids):
            raise ValueError("Select between zero and ten unique candidates.")
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            count = db.execute("SELECT COUNT(*) FROM candidates WHERE project_id=? AND id IN (%s)" % (",".join("?" for _ in candidate_ids) or "NULL"), [project_id, *candidate_ids]).fetchone()[0]
            if count != len(candidate_ids):
                raise ValueError("One or more candidates do not belong to this project.")
            db.execute("UPDATE candidates SET selected=0 WHERE project_id=?", (project_id,))
            for candidate_id in candidate_ids:
                db.execute("UPDATE candidates SET selected=1 WHERE id=? AND project_id=?", (candidate_id, project_id))

    def update_options(self, project_id: str, options: dict) -> None:
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            locked = db.execute("SELECT 1 FROM stages WHERE project_id=? AND name='analyze' AND status IN ('running','completed','waiting_for_approval')", (project_id,)).fetchone()
            if locked:
                raise ValueError("Project options are locked after analysis starts.")
            cursor = db.execute("UPDATE projects SET options_json=?,updated_at=? WHERE id=?", (json.dumps(options, ensure_ascii=False), _now(), project_id))
            if cursor.rowcount != 1:
                raise KeyError("Project not found.")

    def recover_interrupted(self) -> int:
        """Return all interrupted stages to queued; completed/failed work is preserved."""
        with self._lock, self._connection() as db:
            now = _now()
            cursor = db.execute("UPDATE stages SET status='queued', error='Previous run stopped before this stage completed.', finished_at=?, updated_at=? WHERE status='running'", (now, now))
            db.execute("UPDATE render_requests SET status='queued',error=NULL,updated_at=? WHERE status='running'", (now,))
            return cursor.rowcount

    def create_or_get(self, source_url: str, source_key: str, options: dict) -> tuple[dict, bool]:
        """Atomically deduplicate source identity while work is active or completed."""
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM projects WHERE source_key=? ORDER BY created_at DESC LIMIT 1", (source_key,)).fetchone()
            if row:
                existing = row[0]
            else:
                now, existing = _now(), str(uuid4())
                db.execute("INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?)", (existing, source_url, source_key, None, json.dumps(options), now, now))
                for stage in PIPELINE_STAGES:
                    db.execute("INSERT INTO stages(project_id,name,status,input_json,updated_at) VALUES (?,?,?,?,?)", (existing, stage, "queued", "{}", now))
        result = self.get_project(existing)
        assert result is not None
        return result, row is None

    def claim_next(self, supported_stages: tuple[str, ...] = PIPELINE_STAGES) -> dict | None:
        """Atomically claim oldest eligible queued work supported by this worker."""
        if not supported_stages or any(name not in PIPELINE_STAGES for name in supported_stages):
            raise ValueError("Supported pipeline stages are invalid.")
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in supported_stages)
            row = db.execute(f"""SELECT s.project_id,s.name FROM stages s JOIN projects p ON p.id=s.project_id
                WHERE s.status='queued' AND NOT EXISTS (
                  SELECT 1 FROM stages prior WHERE prior.project_id=s.project_id
                    AND prior.rowid < s.rowid AND prior.status!='completed')
                  AND (s.name!='render' OR EXISTS (SELECT 1 FROM render_requests r WHERE r.project_id=s.project_id AND r.status IN ('queued','running')))
                  AND s.name IN ({placeholders})
                ORDER BY s.updated_at,s.rowid LIMIT 1""", supported_stages).fetchone()
            if row is None:
                return None
            now = _now()
            cursor = db.execute("UPDATE stages SET status='running',attempts=attempts+1,error=NULL,started_at=?,finished_at=NULL,updated_at=? WHERE project_id=? AND name=? AND status='queued'", (now, now, row[0], row[1]))
            if cursor.rowcount != 1:
                return None
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (now, row[0]))
            if row[1] == "render":
                request = db.execute("SELECT id FROM render_requests WHERE project_id=? AND status='queued' ORDER BY created_at LIMIT 1", (row[0],)).fetchone()
                if request:
                    db.execute("UPDATE render_requests SET status='running',attempts=attempts+1,error=NULL,updated_at=? WHERE id=?", (now, request[0]))
                    db.execute("UPDATE stages SET input_json=? WHERE project_id=? AND name='render'", (json.dumps({"render_id": request[0]}), row[0]))
            result = db.execute("SELECT * FROM stages WHERE project_id=? AND name=?", (row[0], row[1])).fetchone()
            return dict(result)

    def create_render_request(self, project_id: str, candidate_id: str, template: str) -> tuple[dict, bool]:
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            candidate = db.execute("SELECT selected FROM candidates WHERE id=? AND project_id=?", (candidate_id, project_id)).fetchone()
            if not candidate:
                raise KeyError("Candidate not found in project.")
            if not candidate[0]:
                raise ValueError("Candidate must be selected before rendering.")
            row = db.execute("SELECT * FROM render_requests WHERE project_id=? AND candidate_id=? AND template=? ORDER BY created_at DESC LIMIT 1", (project_id,candidate_id,template)).fetchone()
            if row and row["status"] == "completed":
                return self._render_row(row), False
            if row and row["status"] in {"queued", "running"}:
                return self._render_row(row), False
            if row:
                db.execute("UPDATE render_requests SET status='queued',error=NULL,updated_at=? WHERE id=?", (_now(), row["id"]))
                db.execute("UPDATE stages SET status='queued',error=NULL,updated_at=? WHERE project_id=? AND name='render'", (_now(),project_id))
                row = db.execute("SELECT * FROM render_requests WHERE id=?", (row["id"],)).fetchone()
                return self._render_row(row), True
            request_id = str(uuid4()); now = _now()
            db.execute("INSERT INTO render_requests(id,project_id,candidate_id,template,status,metadata_json,created_at,updated_at) VALUES(?,?,?,?, 'queued','{}',?,?)", (request_id,project_id,candidate_id,template,now,now))
            db.execute("UPDATE stages SET status='queued',error=NULL,updated_at=? WHERE project_id=? AND name='render'", (now,project_id))
            row = db.execute("SELECT * FROM render_requests WHERE id=?", (request_id,)).fetchone()
            return self._render_row(row), True

    @staticmethod
    def _render_row(row):
        item = dict(row); item["metadata"] = json.loads(item.pop("metadata_json")); return item

    def list_renders(self, project_id: str) -> list[dict]:
        with self._lock, self._connection() as db:
            return [self._render_row(r) for r in db.execute("SELECT * FROM render_requests WHERE project_id=? ORDER BY created_at", (project_id,))]

    def get_render(self, render_id: str) -> dict | None:
        with self._lock, self._connection() as db:
            row = db.execute("SELECT * FROM render_requests WHERE id=?", (render_id,)).fetchone()
            return self._render_row(row) if row else None

    def finish_render(self, render_id: str, status: str, metadata: dict | None = None, error: str | None = None) -> None:
        if status not in {"completed", "failed"}:
            raise ValueError("Render result status is invalid.")
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT project_id FROM render_requests WHERE id=?", (render_id,)).fetchone()
            if row is None:
                raise KeyError("Render request was not found.")
            now = _now()
            db.execute("UPDATE render_requests SET status=?,metadata_json=COALESCE(?,metadata_json),error=?,updated_at=? WHERE id=?", (status,json.dumps(metadata) if metadata is not None else None,error,now,render_id))
            output = json.dumps({"render_id": render_id}) if status == "completed" else None
            db.execute("UPDATE stages SET status=?,output_json=COALESCE(?,output_json),error=?,finished_at=?,updated_at=? WHERE project_id=? AND name='render' AND status='running'", (status,output,error,now,now,row[0]))
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (now,row[0]))

    def transition_stage(self, project_id: str, name: str, new_status: str, *, output: dict | None = None, error: str | None = None) -> bool:
        """Apply only legal stage state transitions; return False for stale claims."""
        if new_status not in STAGE_STATES:
            raise ValueError("Pipeline stage status is invalid.")
        allowed = {"running": {"completed", "failed", "cancelled"}, "failed": {"queued"}, "cancelled": {"queued"}}
        with self._lock, self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM stages WHERE project_id=? AND name=?", (project_id, name)).fetchone()
            if row is None:
                raise KeyError("Project or pipeline stage was not found.")
            if new_status not in allowed.get(row[0], set()):
                raise ValueError(f"Invalid pipeline stage transition: {row[0]} -> {new_status}.")
            now = _now()
            cursor = db.execute("UPDATE stages SET status=?,output_json=COALESCE(?,output_json),error=?,finished_at=?,updated_at=? WHERE project_id=? AND name=? AND status=?", (new_status, json.dumps(output, ensure_ascii=False) if output is not None else None, error, now if new_status in {"completed", "failed", "cancelled"} else None, now, project_id, name, row[0]))
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (now, project_id))
            return cursor.rowcount == 1

    def retry_stage(self, project_id: str, name: str) -> None:
        self.transition_stage(project_id, name, "queued")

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

