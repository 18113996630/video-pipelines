from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.errors import NotFoundError
from app.core.ids import new_id, new_trace_id
from app.core.redaction import redact_obj
from app.core.util import canonical_json_bytes, utc_now_iso
from app.storage.db import Database


def _parse_iso(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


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

    def get(self, run_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM run WHERE id=?", (run_id,))
        if row is None:
            raise NotFoundError(f"run not found: {run_id}")
        return row

    def list(self, limit: int = 50) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM run ORDER BY created_at DESC LIMIT ?", (limit,))

    def update_status(self, run_id: str, status: str) -> None:
        cursor = self._db.execute("UPDATE run SET status=? WHERE id=?", (status, run_id))
        if cursor.rowcount == 0:
            raise NotFoundError(f"run not found: {run_id}")


class StageRunRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        run_id: str,
        stage_key: str,
        attempt: int = 1,
        trace_id: str | None = None,
        input_refs: list[str] | None = None,
        feedback_text: str | None = None,
        output_artifact_ids: list[str] | None = None,
    ) -> str:
        stage_run_id = new_id("sr")
        effective_trace_id = trace_id or new_trace_id()
        self._db.execute(
            """INSERT INTO stage_run(
                id, run_id, stage_key, attempt, status, input_refs, output_artifact_ids,
                feedback_text, error, lease_owner, lease_expires_at, started_at, finished_at, trace_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                stage_run_id,
                run_id,
                stage_key,
                attempt,
                "pending",
                json.dumps(input_refs or [], ensure_ascii=False),
                json.dumps(output_artifact_ids or [], ensure_ascii=False),
                feedback_text,
                None,
                None,
                None,
                None,
                None,
                effective_trace_id,
            ),
        )
        return stage_run_id

    def get(self, stage_run_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM stage_run WHERE id=?", (stage_run_id,))
        if row is None:
            raise NotFoundError(f"stage_run not found: {stage_run_id}")
        return row

    def get_latest(self, run_id: str, stage_key: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM stage_run WHERE run_id=? AND stage_key=? ORDER BY attempt DESC LIMIT 1",
            (run_id, stage_key),
        )

    def list_for_run(self, run_id: str) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM stage_run WHERE run_id=? ORDER BY rowid", (run_id,))

    def update_status(
        self,
        stage_run_id: str,
        status: str,
        error: str | None = None,
        finished: bool = False,
    ) -> None:
        now = utc_now_iso()
        updates = ["status = ?"]
        params: list[Any] = [status]
        if status == "running":
            updates.append("started_at = COALESCE(started_at, ?)")
            params.append(now)
        if finished:
            updates.append("finished_at = ?")
            params.append(now)
        if error is not None:
            updates.append("error = ?")
            params.append(error)
        params.append(stage_run_id)
        sql = f"UPDATE stage_run SET {', '.join(updates)} WHERE id = ?"
        cursor = self._db.execute(sql, params)
        if cursor.rowcount == 0:
            raise NotFoundError(f"stage_run not found: {stage_run_id}")

    def create_next_attempt(
        self,
        run_id: str,
        stage_key: str,
        trace_id: str,
        feedback_text: str | None = None,
    ) -> tuple[str, int]:
        latest = self.get_latest(run_id, stage_key)
        attempt = (int(latest["attempt"]) + 1) if latest is not None else 1
        input_refs: list[str] = []
        if latest is not None and latest["input_refs"]:
            input_refs = json.loads(latest["input_refs"])
        stage_run_id = self.create(
            run_id=run_id,
            stage_key=stage_key,
            attempt=attempt,
            trace_id=trace_id,
            input_refs=input_refs,
            feedback_text=feedback_text,
        )
        return stage_run_id, attempt

    def acquire_lease(self, stage_run_id: str, owner: str, ttl_s: int) -> bool:
        """Acquire or renew an exclusive lease on a stage_run for ``owner``."""
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(seconds=ttl_s)).isoformat()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, lease_owner, lease_expires_at FROM stage_run WHERE id=?",
                (stage_run_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {stage_run_id}")
            current_owner = row["lease_owner"]
            current_expires = row["lease_expires_at"]
            if (
                current_owner is not None
                and current_owner != owner
                and current_expires is not None
                and _parse_iso(current_expires) > now_dt
            ):
                return False
            conn.execute(
                "UPDATE stage_run SET lease_owner=?, lease_expires_at=? WHERE id=?",
                (owner, expires_at, stage_run_id),
            )
            return True

    def release_lease(self, stage_run_id: str, owner: str | None = None) -> None:
        """Release the lease on a stage_run, optionally checking ``owner``."""
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT id, lease_owner FROM stage_run WHERE id=?",
                (stage_run_id,),
            ).fetchone()
            if row is None:
                raise NotFoundError(f"stage_run not found: {stage_run_id}")
            if owner is None or row["lease_owner"] == owner:
                conn.execute(
                    "UPDATE stage_run SET lease_owner=NULL, lease_expires_at=NULL WHERE id=?",
                    (stage_run_id,),
                )

    def list_expired_running(self, now: str | None = None) -> list[sqlite3.Row]:
        """List all stage_runs in 'running' state whose lease_expires_at <= now."""
        now_dt = _parse_iso(now) if now is not None else datetime.now(timezone.utc)
        rows = self._db.query(
            "SELECT * FROM stage_run WHERE status = 'running' AND lease_expires_at IS NOT NULL ORDER BY rowid"
        )
        return [row for row in rows if _parse_iso(row["lease_expires_at"]) <= now_dt]


class ReviewRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def create(
        self,
        stage_run_id: str,
        actor: str,
        action: str,
        reason_code: str | None = None,
        reason_text: str | None = None,
        rollback_to: str | None = None,
        before_ref: str | None = None,
        after_ref: str | None = None,
        note: str | None = None,
        artifact_id: str | None = None,
        artifact_version: int | None = None,
    ) -> str:
        review_id = new_id("rev")
        self._db.execute(
            """INSERT INTO review(
                id, stage_run_id, artifact_id, artifact_version, actor, action,
                reason_code, reason_text, rollback_to, before_ref, after_ref, note, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                review_id,
                stage_run_id,
                artifact_id,
                artifact_version,
                actor,
                action,
                reason_code,
                reason_text,
                rollback_to,
                before_ref,
                after_ref,
                note,
                utc_now_iso(),
            ),
        )
        return review_id

    def get(self, review_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM review WHERE id=?", (review_id,))
        if row is None:
            raise NotFoundError(f"review not found: {review_id}")
        return row

    def list_for_stage_run(self, stage_run_id: str) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM review WHERE stage_run_id=? ORDER BY rowid", (stage_run_id,))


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


class JobRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def enqueue(self, stage_run_id: str, sub_key: str | None = None) -> str:
        job_id = new_id("job")
        self._db.execute(
            "INSERT INTO job(id, stage_run_id, sub_key, state, available_at, attempts) VALUES (?,?,?,?,?,?)",
            (job_id, stage_run_id, sub_key, "queued", utc_now_iso(), 0),
        )
        return job_id

    def lease(self, job_id: str) -> sqlite3.Row:
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE job SET state='leased', attempts = attempts + 1 WHERE id=?",
                (job_id,),
            )
            if cursor.rowcount == 0:
                raise NotFoundError(f"job not found: {job_id}")
            row = conn.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
            assert row is not None
            return row

    def mark_done(self, job_id: str) -> None:
        cursor = self._db.execute("UPDATE job SET state='done' WHERE id=?", (job_id,))
        if cursor.rowcount == 0:
            raise NotFoundError(f"job not found: {job_id}")

    def mark_failed(self, job_id: str, available_at: str | None = None) -> None:
        if available_at is None:
            cursor = self._db.execute("UPDATE job SET state='failed' WHERE id=?", (job_id,))
        else:
            cursor = self._db.execute(
                "UPDATE job SET state='failed', available_at=? WHERE id=?",
                (available_at, job_id),
            )
        if cursor.rowcount == 0:
            raise NotFoundError(f"job not found: {job_id}")

    def get(self, job_id: str) -> sqlite3.Row:
        row = self._db.query_one("SELECT * FROM job WHERE id=?", (job_id,))
        if row is None:
            raise NotFoundError(f"job not found: {job_id}")
        return row

    def list_for_stage_run(self, stage_run_id: str) -> list[sqlite3.Row]:
        return self._db.query("SELECT * FROM job WHERE stage_run_id=? ORDER BY rowid", (stage_run_id,))

    def get_latest_by_sub_key(self, stage_run_id: str, sub_key: str) -> sqlite3.Row | None:
        return self._db.query_one(
            "SELECT * FROM job WHERE stage_run_id=? AND sub_key=? ORDER BY rowid DESC LIMIT 1",
            (stage_run_id, sub_key),
        )

    def claim_next_pipeline_job(self, now: str | None = None) -> sqlite3.Row | None:
        """Atomically claim the next ready pipeline job (__advance__ or __rerun__:*)."""
        now_dt = _parse_iso(now) if now is not None else datetime.now(timezone.utc)
        with self._db.transaction() as conn:
            candidates = conn.execute(
                """SELECT * FROM job
                   WHERE state = 'queued'
                     AND (sub_key = '__advance__' OR sub_key LIKE '__rerun__:%')
                   ORDER BY available_at ASC, rowid ASC"""
            ).fetchall()
            target_id: str | None = None
            for row in candidates:
                if _parse_iso(row["available_at"]) <= now_dt:
                    target_id = row["id"]
                    break
            if target_id is None:
                return None
            conn.execute(
                "UPDATE job SET state='leased', attempts = attempts + 1 WHERE id=?",
                (target_id,),
            )
            claimed = conn.execute("SELECT * FROM job WHERE id=?", (target_id,)).fetchone()
            assert claimed is not None
            return claimed

    def requeue_with_backoff(
        self,
        job_id: str,
        delay_s: float = 0.0,
        *,
        available_at: str | None = None,
    ) -> sqlite3.Row:
        """Return a leased/failed job to 'queued' with a delayed available_at timestamp."""
        next_available = (
            available_at
            if available_at is not None
            else (datetime.now(timezone.utc) + timedelta(seconds=delay_s)).isoformat()
        )
        with self._db.transaction() as conn:
            cursor = conn.execute(
                "UPDATE job SET state='queued', available_at=? WHERE id=?",
                (next_available, job_id),
            )
            if cursor.rowcount == 0:
                raise NotFoundError(f"job not found: {job_id}")
            row = conn.execute("SELECT * FROM job WHERE id=?", (job_id,)).fetchone()
            assert row is not None
            return row

    def requeue_orphaned_pipeline_jobs_for_run(self, run_id: str, now: str | None = None) -> int:
        """Reset leased pipeline jobs for a run to queued when no active running lease remains."""
        now_dt = _parse_iso(now) if now is not None else datetime.now(timezone.utc)
        now_iso = now_dt.isoformat()
        with self._db.transaction() as conn:
            running_rows = conn.execute(
                "SELECT id, lease_expires_at FROM stage_run WHERE run_id = ? AND status = 'running'",
                (run_id,),
            ).fetchall()
            for sr_row in running_rows:
                expires_at = sr_row["lease_expires_at"]
                if expires_at is None or _parse_iso(expires_at) > now_dt:
                    return 0
            cursor = conn.execute(
                """UPDATE job
                   SET state = 'queued', available_at = ?
                   WHERE state = 'leased'
                     AND (sub_key = '__advance__' OR sub_key LIKE '__rerun__:%')
                     AND stage_run_id IN (SELECT id FROM stage_run WHERE run_id = ?)""",
                (now_iso, run_id),
            )
            return int(cursor.rowcount)
