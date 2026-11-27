from __future__ import annotations

import json
import sqlite3
from typing import Any

from app.core.errors import NotFoundError
from app.core.ids import new_id
from app.core.redaction import redact_obj
from app.core.util import canonical_json_bytes, utc_now_iso
from app.storage.db import Database


class ProjectRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(self, name: str, product_profile_ref: str, brand_kit_ref: str) -> str:
        """Refs use the logical convention asset:<kind>:<key>, resolved via AssetRepo.get_by_key."""
        project_id = new_id("prj")
        self._db.execute(
            "INSERT INTO project(id, name, product_profile_ref, brand_kit_ref, created_at) VALUES (?,?,?,?,?)",
            (project_id, name, product_profile_ref, brand_kit_ref, utc_now_iso()),
        )
        return project_id

    def get(self, project_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM project WHERE id=?", (project_id,))
        if row is None:
            raise NotFoundError(f"project not found: {project_id}")
        return row

    def get_by_name(self, name: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM project WHERE name=? ORDER BY created_at DESC LIMIT 1", (name,)
        )


class RunRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        project_id: str,
        auto_advance: bool = True,
        variant_of_run_id: str | None = None,
        variables_snapshot: dict[str, Any] | None = None,
    ) -> str:
        run_id = new_id("run")
        self._db.execute(
            "INSERT INTO run(id, project_id, auto_advance, variant_of_run_id, variables_snapshot, created_at) VALUES (?,?,?,?,?,?)",
            (
                run_id,
                project_id,
                int(auto_advance),
                variant_of_run_id,
                json.dumps(variables_snapshot, ensure_ascii=False) if variables_snapshot else None,
                utc_now_iso(),
            ),
        )
        return run_id


class EventRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def append(
        self,
        event_type: str,
        actor: str,
        run_id: str | None = None,
        stage_run_id: str | None = None,
        artifact_id: str | None = None,
        trace_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        event_id = new_id("evt")
        self._db.execute(
            "INSERT INTO event(id, ts, type, run_id, stage_run_id, artifact_id, trace_id, actor, payload) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                event_id,
                utc_now_iso(),
                event_type,
                run_id,
                stage_run_id,
                artifact_id,
                trace_id,
                actor,
                json.dumps(redact_obj(payload or {}), ensure_ascii=False),
            ),
        )
        return event_id

    def list_for_run(self, run_id: str) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM event WHERE run_id=? ORDER BY ts", (run_id,))


class ModelCallRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        *,
        provider: str,
        model: str,
        model_version: str | None = None,
        params: dict[str, Any] | None = None,
        prompt_template_id: str | None = None,
        prompt_template_version: str | None = None,
        prompt_template_hash: str | None = None,
        rendered_prompt_blob: str | None = None,
        input_digest: str | None = None,
        output_digest: str | None = None,
        usage: dict[str, Any] | None = None,
        cost_cny: float = 0.0,
        duration_ms: int | None = None,
        cache_hit: bool = False,
        error: dict[str, Any] | None = None,
        stage_run_id: str | None = None,
        artifact_id: str | None = None,
    ) -> str:
        call_id = new_id("mc")
        self._db.execute(
            """INSERT INTO model_call(id, stage_run_id, artifact_id, provider, model, model_version,
               params, prompt_template_id, prompt_template_version, prompt_template_hash,
               rendered_prompt_blob, input_digest, output_digest, usage, cost_cny, duration_ms,
               cache_hit, error, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                call_id,
                stage_run_id,
                artifact_id,
                provider,
                model,
                model_version,
                json.dumps(redact_obj(params or {}), ensure_ascii=False),
                prompt_template_id,
                prompt_template_version,
                prompt_template_hash,
                rendered_prompt_blob,
                input_digest,
                output_digest,
                json.dumps(redact_obj(usage), ensure_ascii=False) if usage is not None else None,
                cost_cny,
                duration_ms,
                int(cache_hit),
                json.dumps(redact_obj(error), ensure_ascii=False) if error is not None else None,
                utc_now_iso(),
            ),
        )
        return call_id

    def list_for_stage(self, stage_run_id: str) -> list[sqlite3.Row]:
        return self._db.query(
            "SELECT * FROM model_call WHERE stage_run_id=? ORDER BY rowid", (stage_run_id,)
        )

    def get(self, call_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM model_call WHERE id=?", (call_id,))
        if row is None:
            raise NotFoundError(f"model_call not found: {call_id}")
        return row


class AssetRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get_by_key(self, project_id: str, kind: str, key: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM asset WHERE project_id=? AND kind=? AND key=?",
            (project_id, kind, key),
        )

    def upsert(
        self,
        project_id: str,
        kind: str,
        key: str,
        payload: dict[str, Any],
        content_hash: str,
        file_ref: str | None = None,
        blob_sha: str | None = None,
    ) -> tuple[str, int, bool]:
        payload_json = canonical_json_bytes(payload).decode("utf-8")
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM asset WHERE project_id=? AND kind=? AND key=?",
                (project_id, kind, key),
            ).fetchone()
            if existing is None:
                asset_id = new_id("asset")
                conn.execute(
                    "INSERT INTO asset(id, project_id, kind, key, created_at) VALUES (?,?,?,?,?)",
                    (asset_id, project_id, kind, key, utc_now_iso()),
                )
                conn.execute(
                    "INSERT INTO asset_version(asset_id, version, content_hash, payload, file_ref, blob_sha, created_at) VALUES (?,?,?,?,?,?,?)",
                    (asset_id, 1, content_hash, payload_json, file_ref, blob_sha, utc_now_iso()),
                )
                return asset_id, 1, True
            asset_id = existing["id"]
            latest = conn.execute(
                "SELECT * FROM asset_version WHERE asset_id=? ORDER BY version DESC LIMIT 1",
                (asset_id,),
            ).fetchone()
            if latest["content_hash"] == content_hash:
                return asset_id, int(latest["version"]), False
            version = int(latest["version"]) + 1
            conn.execute(
                "INSERT INTO asset_version(asset_id, version, content_hash, payload, file_ref, blob_sha, created_at) VALUES (?,?,?,?,?,?,?)",
                (asset_id, version, content_hash, payload_json, file_ref, blob_sha, utc_now_iso()),
            )
            return asset_id, version, True

    def list_for_project(self, project_id: str) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM asset WHERE project_id=? ORDER BY kind, key", (project_id,))
