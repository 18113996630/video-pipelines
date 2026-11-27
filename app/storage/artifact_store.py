from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Sequence

from app.core.errors import NotFoundError, StorageError
from app.core.ids import new_id
from app.core.util import canonical_json_bytes, utc_now_iso
from app.storage.blob_store import BlobStore
from app.storage.db import Database


@dataclass(frozen=True)
class ParentRef:
    parent_type: str
    parent_id: str
    parent_version: int


@dataclass(frozen=True)
class VersionRef:
    artifact_id: str
    version: int
    sha256: str
    payload_path: Path


class ArtifactStore:
    def __init__(self, db: Database, artifacts_root: Path, blobs: BlobStore) -> None:
        self._db = db
        self._root = artifacts_root
        self._blobs = blobs
        self._root.mkdir(parents=True, exist_ok=True)

    def create_artifact(self, run_id: str, stage_key: str, slot: str, kind: str) -> str:
        artifact_id = new_id("art")
        self._db.execute(
            "INSERT INTO artifact(id, run_id, stage_key, slot, kind, created_at) VALUES (?,?,?,?,?,?)",
            (artifact_id, run_id, stage_key, slot, kind, utc_now_iso()),
        )
        return artifact_id

    def get_artifact(self, artifact_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM artifact WHERE id=?", (artifact_id,))
        if row is None:
            raise NotFoundError(f"artifact not found: {artifact_id}")
        return row

    def add_version(
        self,
        artifact_id: str,
        payload: bytes,
        filename: str,
        created_by_type: str,
        created_by: str,
        stage_run_id: str | None = None,
        parents: Sequence[ParentRef] = (),
    ) -> VersionRef:
        """Write a new immutable version; callers (M2 review service) must record events."""
        candidate = PurePosixPath(filename)
        if not filename or candidate.is_absolute() or len(candidate.parts) != 1 or filename in {".", ".."}:
            raise StorageError(f"invalid version filename: {filename!r}")
        self.get_artifact(artifact_id)
        digest = self._blobs.put(payload)
        target: Path | None = None
        wrote_file = False
        try:
            with self._db.transaction() as conn:
                row = conn.execute(
                    "SELECT COALESCE(MAX(version), 0) + 1 AS next_version FROM artifact_version WHERE artifact_id=?",
                    (artifact_id,),
                ).fetchone()
                version = int(row["next_version"])
                target_dir = self._root / artifact_id / f"v{version}"
                target_dir.mkdir(parents=True, exist_ok=True)
                target = target_dir / filename
                committed = conn.execute(
                    "SELECT 1 FROM artifact_version WHERE artifact_id=? AND version=?",
                    (artifact_id, version),
                ).fetchone()
                if target.exists() and committed is not None:
                    raise StorageError(f"version file conflict: {target}")
                wrote_file = not target.exists()
                target.write_bytes(payload)
                conn.execute(
                    "INSERT INTO artifact_version(artifact_id, version, payload_path, sha256, created_by_type, created_by, stage_run_id, created_at) VALUES (?,?,?,?,?,?,?,?)",
                    (artifact_id, version, str(target.relative_to(self._root)), digest, created_by_type, created_by, stage_run_id, utc_now_iso()),
                )
                conn.execute(
                    "UPDATE artifact SET active_version=?, is_stale=0 WHERE id=?",
                    (version, artifact_id),
                )
                for parent in parents:
                    conn.execute(
                        "INSERT INTO lineage_edge(parent_type, parent_id, parent_version, child_artifact_id, child_version) VALUES (?,?,?,?,?)",
                        (parent.parent_type, parent.parent_id, parent.parent_version, artifact_id, version),
                    )
        except Exception:
            if wrote_file and target is not None:
                target.unlink(missing_ok=True)
            raise
        return VersionRef(artifact_id, version, digest, target)

    def add_json_version(
        self,
        artifact_id: str,
        payload: dict[str, Any],
        created_by_type: str,
        created_by: str,
        stage_run_id: str | None = None,
        parents: Sequence[ParentRef] = (),
    ) -> VersionRef:
        return self.add_version(
            artifact_id,
            canonical_json_bytes(payload),
            "payload.json",
            created_by_type,
            created_by,
            stage_run_id,
            parents,
        )

    def _version_row(self, artifact_id: str, version: int) -> sqlite3.Row:
        row = self._db.query_one(
            "SELECT * FROM artifact_version WHERE artifact_id=? AND version=?",
            (artifact_id, version),
        )
        if row is None:
            raise NotFoundError(f"version not found: {artifact_id} v{version}")
        return row

    def _resolve_path(self, row: sqlite3.Row) -> Path:
        stored = Path(row["payload_path"])
        return stored if stored.is_absolute() else self._root / stored

    def get_active_version(self, artifact_id: str) -> VersionRef:
        artifact = self.get_artifact(artifact_id)
        version = int(artifact["active_version"])
        if version == 0:
            raise StorageError(f"artifact has no versions: {artifact_id}")
        row = self._version_row(artifact_id, version)
        return VersionRef(artifact_id, version, row["sha256"], self._resolve_path(row))

    def read_payload(self, artifact_id: str, version: int) -> bytes:
        row = self._version_row(artifact_id, version)
        path = self._resolve_path(row)
        if not path.exists():
            raise NotFoundError(f"payload file missing: {path}")
        return path.read_bytes()

    def read_json(self, artifact_id: str, version: int) -> dict[str, Any]:
        return json.loads(self.read_payload(artifact_id, version).decode("utf-8"))

    def list_versions(self, artifact_id: str) -> list[VersionRef]:
        rows = self._db.query(
            "SELECT * FROM artifact_version WHERE artifact_id=? ORDER BY version",
            (artifact_id,),
        )
        return [
            VersionRef(artifact_id, int(row["version"]), row["sha256"], self._resolve_path(row))
            for row in rows
        ]

    def set_active_version(self, artifact_id: str, version: int) -> None:
        """Move the active pointer; callers (M2 review service) must record events."""
        self._version_row(artifact_id, version)
        self._db.execute(
            "UPDATE artifact SET active_version=? WHERE id=?", (version, artifact_id)
        )

    def mark_stale(self, artifact_id: str, stale: bool) -> None:
        self.get_artifact(artifact_id)
        self._db.execute(
            "UPDATE artifact SET is_stale=? WHERE id=?", (int(stale), artifact_id)
        )

    def trace_upstream(self, artifact_id: str, version: int) -> list[ParentRef]:
        rows = self._db.query(
            """WITH RECURSIVE upstream(parent_type, parent_id, parent_version) AS (
                SELECT parent_type, parent_id, parent_version FROM lineage_edge
                WHERE child_artifact_id=? AND child_version=?
                UNION
                SELECT le.parent_type, le.parent_id, le.parent_version FROM lineage_edge le
                JOIN upstream up ON le.child_artifact_id = up.parent_id AND le.child_version = up.parent_version
                WHERE up.parent_type = 'artifact'
            )
            SELECT DISTINCT parent_type, parent_id, parent_version FROM upstream""",
            (artifact_id, version),
        )
        return [
            ParentRef(row["parent_type"], row["parent_id"], int(row["parent_version"]))
            for row in rows
        ]
