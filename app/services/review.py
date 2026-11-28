from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.core.errors import IllegalTransitionError, NotFoundError, StorageError
from app.core.events import EventRecorder, EventType
from app.core.state_machine import (
    RejectReasonCode,
    StageStatus,
    TransitionContext,
    validate_transition,
)
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.db import Database
from app.storage.repositories import ReviewRepo, StageRunRepo


@dataclass(frozen=True)
class ReviewResult:
    success: bool
    stage_run_id: str
    new_status: StageStatus
    new_version: int | None = None
    new_stage_run_id: str | None = None


class ReviewService:
    def __init__(
        self,
        db: Database,
        artifact_store: ArtifactStore,
        lineage: LineageService,
        actor: str = "owner",
    ) -> None:
        self._db = db
        self._store = artifact_store
        self._lineage = lineage
        self._actor = actor
        self._sr_repo = StageRunRepo(db)
        self._review_repo = ReviewRepo(db)
        self._event_recorder = EventRecorder(db, actor=actor)

    def _get_stage_artifacts(self, sr: sqlite3.Row) -> list[sqlite3.Row]:
        output_ids: list[str] = []
        if sr["output_artifact_ids"]:
            try:
                output_ids = json.loads(sr["output_artifact_ids"])
            except Exception:
                pass
        if output_ids:
            placeholders = ",".join("?" for _ in output_ids)
            rows = self._db.query(
                f"SELECT * FROM artifact WHERE id IN ({placeholders})",
                output_ids,
            )
            if rows:
                return rows
        return self._db.query(
            "SELECT * FROM artifact WHERE run_id = ? AND stage_key = ?",
            (sr["run_id"], sr["stage_key"]),
        )

    def _has_active_version(self, sr: sqlite3.Row) -> bool:
        artifacts = self._get_stage_artifacts(sr)
        return bool(artifacts) and all(int(a["active_version"]) > 0 for a in artifacts)

    def _validate_transition_and_record(
        self,
        current: StageStatus | str,
        target: StageStatus | str,
        trigger: str,
        run_id: str,
        stage_run_id: str,
        trace_id: str,
        ctx: TransitionContext | None = None,
    ) -> None:
        try:
            validate_transition(current, target, trigger, ctx)
        except IllegalTransitionError as exc:
            self._event_recorder.record(
                EventType.ILLEGAL_TRANSITION,
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=trace_id,
                actor=self._actor,
                payload={
                    "current": exc.current,
                    "target": exc.target,
                    "trigger": exc.trigger,
                    "message": str(exc),
                },
            )
            raise

    def approve(self, stage_run_id: str, note: str = "") -> ReviewResult:
        with self._db.transaction():
            sr = self._sr_repo.get(stage_run_id)
            has_active = self._has_active_version(sr)

            self._validate_transition_and_record(
                sr["status"],
                StageStatus.APPROVED,
                "approve",
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                ctx=TransitionContext(has_active_version=has_active),
            )

            self._sr_repo.update_status(stage_run_id, StageStatus.APPROVED.value, finished=True)
            artifacts = self._get_stage_artifacts(sr)
            artifact_id: str | None = None
            artifact_version: int | None = None
            if artifacts:
                artifact_id = artifacts[0]["id"]
                artifact_version = int(artifacts[0]["active_version"])

            self._review_repo.create(
                stage_run_id=stage_run_id,
                actor=self._actor,
                action="approve",
                artifact_id=artifact_id,
                artifact_version=artifact_version,
                note=note or None,
            )
            self._event_recorder.record(
                EventType.STAGE_APPROVED,
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                actor=self._actor,
                payload={"note": note} if note else {},
            )

            return ReviewResult(
                success=True,
                stage_run_id=stage_run_id,
                new_status=StageStatus.APPROVED,
            )

    def reject(
        self,
        stage_run_id: str,
        rollback_to: str,
        reason_code: RejectReasonCode | str,
        reason_text: str,
    ) -> ReviewResult:
        with self._db.transaction():
            sr = self._sr_repo.get(stage_run_id)
            current_stage_key = sr["stage_key"]

            if isinstance(reason_code, str):
                try:
                    code_enum = RejectReasonCode(reason_code)
                except ValueError as err:
                    exc = IllegalTransitionError(
                        f"Invalid reason code '{reason_code}'",
                        current=sr["status"],
                        target=StageStatus.REJECTED.value,
                        trigger="reject",
                    )
                    self._event_recorder.record(
                        EventType.ILLEGAL_TRANSITION,
                        run_id=sr["run_id"],
                        stage_run_id=stage_run_id,
                        trace_id=sr["trace_id"],
                        actor=self._actor,
                        payload={
                            "current": exc.current,
                            "target": exc.target,
                            "trigger": exc.trigger,
                            "message": str(exc),
                        },
                    )
                    raise exc from err
            else:
                code_enum = reason_code

            try:
                current_def = StageRegistry.get(current_stage_key)
                target_def = StageRegistry.get(rollback_to)
            except NotFoundError as err:
                exc = IllegalTransitionError(
                    f"Invalid stage key for rollback: {err}",
                    current=sr["status"],
                    target=StageStatus.REJECTED.value,
                    trigger="reject",
                )
                self._event_recorder.record(
                    EventType.ILLEGAL_TRANSITION,
                    run_id=sr["run_id"],
                    stage_run_id=stage_run_id,
                    trace_id=sr["trace_id"],
                    actor=self._actor,
                    payload={
                        "current": exc.current,
                        "target": exc.target,
                        "trigger": exc.trigger,
                        "message": str(exc),
                    },
                )
                raise exc from err

            if target_def.order >= current_def.order:
                exc = IllegalTransitionError(
                    f"Cannot rollback to stage '{rollback_to}' (order {target_def.order} >= {current_def.order})",
                    current=sr["status"],
                    target=StageStatus.REJECTED.value,
                    trigger="reject",
                )
                self._event_recorder.record(
                    EventType.ILLEGAL_TRANSITION,
                    run_id=sr["run_id"],
                    stage_run_id=stage_run_id,
                    trace_id=sr["trace_id"],
                    actor=self._actor,
                    payload={
                        "current": exc.current,
                        "target": exc.target,
                        "trigger": exc.trigger,
                        "message": str(exc),
                    },
                )
                raise exc

            self._validate_transition_and_record(
                sr["status"],
                StageStatus.REJECTED,
                "reject",
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                ctx=TransitionContext(rollback_to=rollback_to, reason_code=code_enum),
            )

            code_val = code_enum.value

            self._sr_repo.update_status(
                stage_run_id,
                StageStatus.REJECTED.value,
                error=reason_text,
                finished=True,
            )
            self._review_repo.create(
                stage_run_id=stage_run_id,
                actor=self._actor,
                action="reject",
                rollback_to=rollback_to,
                reason_code=code_val,
                reason_text=reason_text,
            )
            self._event_recorder.record(
                EventType.STAGE_REJECTED,
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                actor=self._actor,
                payload={
                    "rollback_to": rollback_to,
                    "reason_code": code_val,
                    "reason_text": reason_text,
                },
            )
            self._lineage.cascade_stale(
                sr["run_id"],
                source_stage_key=rollback_to,
                actor=self._actor,
            )
            new_sr_id, _ = self._sr_repo.create_next_attempt(
                sr["run_id"],
                rollback_to,
                sr["trace_id"],
                feedback_text=reason_text,
            )

            return ReviewResult(
                success=True,
                stage_run_id=stage_run_id,
                new_status=StageStatus.REJECTED,
                new_stage_run_id=new_sr_id,
            )

    def edit(
        self,
        stage_run_id: str,
        slot: str,
        new_payload_path: Path,
        note: str = "",
    ) -> ReviewResult:
        if not new_payload_path.is_file():
            raise NotFoundError(f"payload file not found: {new_payload_path}")

        try:
            payload = json.loads(new_payload_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise StorageError(f"invalid JSON payload in {new_payload_path}: {exc}") from exc

        if not isinstance(payload, dict):
            raise StorageError(f"payload JSON must be a dict, got {type(payload).__name__}")

        with self._db.transaction():
            sr = self._sr_repo.get(stage_run_id)
            run_id = sr["run_id"]
            stage_key = sr["stage_key"]

            row = self._db.query_one(
                "SELECT * FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
                (run_id, stage_key, slot),
            )
            if row is None:
                raise NotFoundError(
                    f"artifact not found for run={run_id}, stage={stage_key}, slot={slot}"
                )

            artifact_id = row["id"]
            old_version = int(row["active_version"])

            self._validate_transition_and_record(
                sr["status"],
                StageStatus.AWAITING_REVIEW,
                "edit",
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
            )

            parent_rows = self._db.query(
                "SELECT parent_type, parent_id, parent_version FROM lineage_edge WHERE child_artifact_id = ? AND child_version = ?",
                (artifact_id, old_version),
            )
            direct_parents = [
                ParentRef(
                    parent_type=p["parent_type"],
                    parent_id=p["parent_id"],
                    parent_version=int(p["parent_version"]),
                )
                for p in parent_rows
            ]

            version_ref = self._store.add_json_version(
                artifact_id=artifact_id,
                payload=payload,
                created_by_type="human",
                created_by=self._actor,
                stage_run_id=stage_run_id,
                parents=direct_parents,
            )
            new_version = version_ref.version

            self._lineage.cascade_stale(
                run_id,
                source_stage_key=stage_key,
                actor=self._actor,
            )
            self._sr_repo.update_status(
                stage_run_id,
                StageStatus.AWAITING_REVIEW.value,
            )
            self._review_repo.create(
                stage_run_id=stage_run_id,
                actor=self._actor,
                action="edit",
                artifact_id=artifact_id,
                artifact_version=new_version,
                before_ref=f"v{old_version}",
                after_ref=f"v{new_version}",
                note=note or None,
            )
            self._event_recorder.record(
                EventType.STAGE_EDITED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                artifact_id=artifact_id,
                trace_id=sr["trace_id"],
                actor=self._actor,
                payload={
                    "slot": slot,
                    "before_version": old_version,
                    "after_version": new_version,
                    "note": note,
                },
            )

            return ReviewResult(
                success=True,
                stage_run_id=stage_run_id,
                new_status=StageStatus.AWAITING_REVIEW,
                new_version=new_version,
            )

    def regenerate(self, stage_run_id: str, feedback_text: str) -> ReviewResult:
        with self._db.transaction():
            sr = self._sr_repo.get(stage_run_id)
            stage_key = sr["stage_key"]

            self._validate_transition_and_record(
                sr["status"],
                StageStatus.REJECTED,
                "regenerate_requested",
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                ctx=TransitionContext(reason_code=RejectReasonCode.REGENERATE_REQUESTED),
            )

            self._sr_repo.update_status(
                stage_run_id,
                StageStatus.REJECTED.value,
                error=feedback_text,
                finished=True,
            )
            self._review_repo.create(
                stage_run_id=stage_run_id,
                actor=self._actor,
                action="regenerate",
                reason_code=RejectReasonCode.REGENERATE_REQUESTED.value,
                reason_text=feedback_text,
            )
            self._event_recorder.record(
                EventType.STAGE_REGENERATE_REQUESTED,
                run_id=sr["run_id"],
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                actor=self._actor,
                payload={"feedback_text": feedback_text},
            )
            new_sr_id, _ = self._sr_repo.create_next_attempt(
                sr["run_id"],
                stage_key,
                sr["trace_id"],
                feedback_text=feedback_text,
            )
            self._lineage.cascade_stale(
                sr["run_id"],
                source_stage_key=stage_key,
                actor=self._actor,
            )

            return ReviewResult(
                success=True,
                stage_run_id=stage_run_id,
                new_status=StageStatus.REJECTED,
                new_stage_run_id=new_sr_id,
            )
