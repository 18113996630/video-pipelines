from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Sequence

from app.core.errors import StorageError

MIGRATIONS: dict[int, list[str]] = {
    1: [
        """CREATE TABLE project(
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            product_profile_ref TEXT NOT NULL,
            brand_kit_ref TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE run(
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES project(id),
            status TEXT NOT NULL DEFAULT 'active',
            auto_advance INTEGER NOT NULL DEFAULT 1,
            variant_of_run_id TEXT REFERENCES run(id),
            variables_snapshot TEXT,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE stage_run(
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES run(id),
            stage_key TEXT NOT NULL,
            attempt INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            input_refs TEXT NOT NULL DEFAULT '[]',
            output_artifact_ids TEXT NOT NULL DEFAULT '[]',
            feedback_text TEXT,
            error TEXT,
            lease_owner TEXT,
            lease_expires_at TEXT,
            started_at TEXT,
            finished_at TEXT,
            trace_id TEXT NOT NULL,
            UNIQUE(run_id, stage_key, attempt)
        )""",
        """CREATE TABLE artifact(
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES run(id),
            stage_key TEXT NOT NULL,
            slot TEXT NOT NULL,
            kind TEXT NOT NULL,
            active_version INTEGER NOT NULL DEFAULT 0,
            is_stale INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            UNIQUE(run_id, stage_key, slot)
        )""",
        """CREATE TABLE artifact_version(
            artifact_id TEXT NOT NULL REFERENCES artifact(id),
            version INTEGER NOT NULL,
            payload_path TEXT NOT NULL,
            sha256 TEXT NOT NULL,
            created_by_type TEXT NOT NULL,
            created_by TEXT NOT NULL,
            stage_run_id TEXT REFERENCES stage_run(id),
            created_at TEXT NOT NULL,
            PRIMARY KEY(artifact_id, version)
        )""",
        """CREATE TABLE lineage_edge(
            parent_type TEXT NOT NULL,
            parent_id TEXT NOT NULL,
            parent_version INTEGER NOT NULL,
            child_artifact_id TEXT NOT NULL REFERENCES artifact(id),
            child_version INTEGER NOT NULL
        )""",
        """CREATE TABLE review(
            id TEXT PRIMARY KEY,
            stage_run_id TEXT NOT NULL REFERENCES stage_run(id),
            artifact_id TEXT,
            artifact_version INTEGER,
            actor TEXT NOT NULL,
            action TEXT NOT NULL,
            reason_code TEXT,
            reason_text TEXT,
            rollback_to TEXT,
            before_ref TEXT,
            after_ref TEXT,
            note TEXT,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE model_call(
            id TEXT PRIMARY KEY,
            stage_run_id TEXT REFERENCES stage_run(id),
            artifact_id TEXT,
            provider TEXT NOT NULL,
            model TEXT NOT NULL,
            model_version TEXT,
            params TEXT NOT NULL DEFAULT '{}',
            prompt_template_id TEXT,
            prompt_template_version TEXT,
            prompt_template_hash TEXT,
            rendered_prompt_blob TEXT,
            input_digest TEXT,
            output_digest TEXT,
            usage TEXT,
            cost_cny REAL NOT NULL DEFAULT 0,
            duration_ms INTEGER,
            cache_hit INTEGER NOT NULL DEFAULT 0,
            error TEXT,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE event(
            id TEXT PRIMARY KEY,
            ts TEXT NOT NULL,
            type TEXT NOT NULL,
            run_id TEXT,
            stage_run_id TEXT,
            artifact_id TEXT,
            trace_id TEXT,
            actor TEXT NOT NULL,
            payload TEXT NOT NULL DEFAULT '{}'
        )""",
        """CREATE TABLE cache_entry(
            key TEXT PRIMARY KEY,
            blob_sha TEXT NOT NULL,
            payload_meta TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL,
            hit_count INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE asset(
            id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL REFERENCES project(id),
            kind TEXT NOT NULL,
            key TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE(project_id, kind, key)
        )""",
        """CREATE TABLE asset_version(
            asset_id TEXT NOT NULL REFERENCES asset(id),
            version INTEGER NOT NULL,
            content_hash TEXT NOT NULL,
            payload TEXT NOT NULL,
            file_ref TEXT,
            created_at TEXT NOT NULL,
            PRIMARY KEY(asset_id, version)
        )""",
        """CREATE TABLE metric_record(
            id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL REFERENCES run(id),
            video_artifact_id TEXT NOT NULL,
            video_version INTEGER NOT NULL,
            platform TEXT NOT NULL,
            date TEXT NOT NULL,
            impressions INTEGER,
            play_3s_rate REAL,
            completion_rate REAL,
            ctr REAL,
            conversions INTEGER,
            spend_cny REAL,
            variables_snapshot TEXT NOT NULL DEFAULT '{}'
        )""",
        """CREATE TABLE job(
            id TEXT PRIMARY KEY,
            stage_run_id TEXT NOT NULL REFERENCES stage_run(id),
            sub_key TEXT,
            state TEXT NOT NULL DEFAULT 'queued',
            available_at TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0
        )""",
        "CREATE INDEX idx_event_run ON event(run_id, ts)",
        "CREATE INDEX idx_stage_run_run ON stage_run(run_id, stage_key)",
        "CREATE INDEX idx_lineage_child ON lineage_edge(child_artifact_id, child_version)",
        "CREATE INDEX idx_lineage_parent ON lineage_edge(parent_type, parent_id)",
        "CREATE INDEX idx_model_call_stage ON model_call(stage_run_id)",
        """CREATE TRIGGER artifact_version_no_update BEFORE UPDATE ON artifact_version
            BEGIN SELECT RAISE(ABORT, 'artifact_version is immutable'); END""",
        """CREATE TRIGGER artifact_version_no_delete BEFORE DELETE ON artifact_version
            BEGIN SELECT RAISE(ABORT, 'artifact_version is immutable'); END""",
        """CREATE TRIGGER event_no_update BEFORE UPDATE ON event
            BEGIN SELECT RAISE(ABORT, 'event is append-only'); END""",
        """CREATE TRIGGER event_no_delete BEFORE DELETE ON event
            BEGIN SELECT RAISE(ABORT, 'event is append-only'); END""",
    ],
    2: [
        "ALTER TABLE asset_version ADD COLUMN blob_sha TEXT",
        "CREATE UNIQUE INDEX idx_project_name ON project(name)",
    ],
}


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._tx_depth = 0
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            try:
                cursor = self._conn.execute(sql, params)
                if self._tx_depth == 0:
                    self._conn.commit()
                return cursor
            except sqlite3.Error as exc:
                if self._tx_depth == 0:
                    self._conn.rollback()
                raise StorageError(str(exc)) from exc

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            try:
                return list(self._conn.execute(sql, params).fetchall())
            except sqlite3.Error as exc:
                raise StorageError(str(exc)) from exc

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            try:
                return self._conn.execute(sql, params).fetchone()
            except sqlite3.Error as exc:
                raise StorageError(str(exc)) from exc

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            depth = self._tx_depth
            sp_name = f"sp_{depth}"
            try:
                if depth == 0:
                    self._conn.execute("BEGIN IMMEDIATE")
                else:
                    self._conn.execute(f"SAVEPOINT {sp_name}")
            except sqlite3.Error as exc:
                raise StorageError(str(exc)) from exc

            self._tx_depth += 1
            try:
                yield self._conn
                try:
                    if depth == 0:
                        self._conn.commit()
                    else:
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except sqlite3.Error as exc:
                    raise StorageError(str(exc)) from exc
            except sqlite3.Error as exc:
                try:
                    if depth == 0:
                        self._conn.rollback()
                    else:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass
                raise StorageError(str(exc)) from exc
            except Exception:
                try:
                    if depth == 0:
                        self._conn.rollback()
                    else:
                        self._conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                        self._conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                except Exception:
                    pass
                raise
            finally:
                self._tx_depth -= 1

    def migrate(self) -> int:
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_version(version INTEGER NOT NULL)"
            )
            self._conn.commit()
            row = self._conn.execute("SELECT MAX(version) AS version FROM schema_version").fetchone()
            current = int(row["version"] or 0)
            for version in sorted(MIGRATIONS):
                if version <= current:
                    continue
                try:
                    with self.transaction() as conn:
                        for statement in MIGRATIONS[version]:
                            conn.execute(statement)
                        conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
                except StorageError as exc:
                    raise StorageError(f"migration {version} failed: {exc}") from exc
            return max(MIGRATIONS)

    def close(self) -> None:
        with self._lock:
            self._conn.close()
