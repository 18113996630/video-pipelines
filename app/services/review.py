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
from app.stages.models import AssetBundle, Storyboard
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

    def _validate_s4_ready(self, sr: sqlite3.Row) -> None:
        run_id = sr["run_id"]
        bundle_art = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S4' AND slot = 'asset_bundle'",
            (run_id,),
        )
        if bundle_art is None or int(bundle_art["active_version"]) <= 0:
            raise IllegalTransitionError(
                "S4 asset_bundle artifact is missing or has no active version",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )
        bundle = AssetBundle.model_validate(
            self._store.read_json(bundle_art["id"], int(bundle_art["active_version"]))
        )

        sb_art = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
            (run_id,),
        )
        if sb_art is None or int(sb_art["active_version"]) <= 0:
            raise IllegalTransitionError(
                "S3 storyboard artifact is missing or has no active version",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )
        storyboard = Storyboard.model_validate(
            self._store.read_json(sb_art["id"], int(sb_art["active_version"]))
        )

        if bundle.voiceover_error:
            raise IllegalTransitionError(
                f"S4 voiceover failed: {bundle.voiceover_error}",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )
        if bundle.voiceover is None or not Path(bundle.voiceover.audio_path).is_file():
            raise IllegalTransitionError(
                "S4 voiceover track or audio file is missing",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )
        if bundle.shot_errors:
            failed_shots = ", ".join(sorted(bundle.shot_errors))
            raise IllegalTransitionError(
                f"S4 has failed shots: {failed_shots}",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )

        missing_shots: list[str] = []
        missing_files: list[str] = []
        for shot in storyboard.shots:
            selection = bundle.selections.get(shot.id)
            if selection is None:
                missing_shots.append(shot.id)
            elif not Path(selection.media_path).is_file():
                missing_files.append(f"{shot.id}:{selection.media_path}")
        if missing_shots:
            raise IllegalTransitionError(
                f"S4 has unselected shots: {', '.join(missing_shots)}",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )
        if missing_files:
            raise IllegalTransitionError(
                f"S4 selected media files missing: {', '.join(missing_files)}",
                current=sr["status"],
                target=StageStatus.APPROVED.value,
                trigger="approve",
            )

    def approve(self, stage_run_id: str, note: str = "") -> ReviewResult:
        illegal_ctx: tuple[str, str, str] | None = None
        try:
            with self._db.transaction():
                sr = self._sr_repo.get(stage_run_id)
                illegal_ctx = (sr["run_id"], stage_run_id, sr["trace_id"])
                has_active = self._has_active_version(sr)

                validate_transition(
                    sr["status"],
                    StageStatus.APPROVED,
                    "approve",
                    TransitionContext(has_active_version=has_active),
                )
                if sr["stage_key"] == "S4":
                    self._validate_s4_ready(sr)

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
        except IllegalTransitionError as exc:
            if illegal_ctx is not None:
                run_id, sr_id, trace_id = illegal_ctx
                self._event_recorder.record(
                    EventType.ILLEGAL_TRANSITION,
                    run_id=run_id,
                    stage_run_id=sr_id,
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

    def select_creative_option(self, run_id: str, selected_option_ids: list[str]) -> list[str]:
        if not selected_option_ids or len(selected_option_ids) > 2:
            raise ValueError("selected_option_ids must contain 1 or 2 option IDs")
        if len(set(selected_option_ids)) != len(selected_option_ids):
            raise ValueError("Duplicate option IDs provided in selected_option_ids")

        with self._db.transaction():
            s1_sr = self._sr_repo.get_latest(run_id, "S1")
            if s1_sr is None or s1_sr["status"] != StageStatus.AWAITING_REVIEW.value:
                curr_status = s1_sr["status"] if s1_sr else "none"
                raise IllegalTransitionError(
                    f"Stage S1 is not awaiting_review (current={curr_status})",
                    current=curr_status,
                    target=StageStatus.APPROVED.value,
                    trigger="select",
                )

            s1_art = self._db.query_one(
                "SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
                (run_id,),
            )
            if s1_art is None or int(s1_art["active_version"]) == 0:
                raise NotFoundError("Creative angles artifact not found for S1")

            old_version = int(s1_art["active_version"])
            payload = self._store.read_json(s1_art["id"], old_version)
            options = payload.get("options", [])
            avail_ids = [opt.get("id") for opt in options]
            for opt_id in selected_option_ids:
                if opt_id not in avail_ids:
                    raise ValueError(f"Option ID '{opt_id}' not found in creative options: {avail_ids}")

            parent_rows = self._db.query(
                "SELECT parent_type, parent_id, parent_version FROM lineage_edge WHERE child_artifact_id = ? AND child_version = ?",
                (s1_art["id"], old_version),
            )
            direct_parents = [
                ParentRef(
                    parent_type=p["parent_type"],
                    parent_id=p["parent_id"],
                    parent_version=int(p["parent_version"]),
                )
                for p in parent_rows
            ]

            # 1. Update main run S1 with option 0
            payload["selected_option_ids"] = [selected_option_ids[0]]
            self._store.add_json_version(
                artifact_id=s1_art["id"],
                payload=payload,
                created_by_type="human",
                created_by=self._actor,
                stage_run_id=s1_sr["id"],
                parents=direct_parents,
            )
            self.approve(s1_sr["id"], note=f"Selected creative option {selected_option_ids[0]}")

            if len(selected_option_ids) == 1:
                return [run_id]

            # 2. Dual select: Fork variant run B
            from app.core.ids import new_trace_id
            from app.storage.repositories import RunRepo

            run_row = self._db.query_one("SELECT * FROM run WHERE id = ?", (run_id,))
            run_repo = RunRepo(self._db)
            run_b_id = run_repo.create(
                project_id=run_row["project_id"],
                auto_advance=bool(run_row["auto_advance"]),
                variant_of_run_id=run_id,
            )

            # Copy S0 artifact to run B
            s0_art = self._db.query_one(
                "SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
                (run_id,),
            )
            s0_b_art_id = self._store.create_artifact(
                run_id=run_b_id,
                stage_key="S0",
                slot="brief",
                kind=s0_art["kind"],
            )
            s0_raw_bytes = self._store.read_payload(s0_art["id"], int(s0_art["active_version"]))
            self._store.add_version(
                artifact_id=s0_b_art_id,
                payload=s0_raw_bytes,
                filename="payload.json",
                created_by_type="system",
                created_by="variant_fork",
                parents=[ParentRef(parent_type="artifact", parent_id=s0_art["id"], parent_version=int(s0_art["active_version"]))],
            )
            sr_b_0 = self._sr_repo.create(
                run_id=run_b_id,
                stage_key="S0",
                attempt=1,
                trace_id=new_trace_id(),
                output_artifact_ids=[s0_b_art_id],
            )
            self._sr_repo.update_status(sr_b_0, StageStatus.APPROVED.value, finished=True)

            # Copy S1 artifact to run B with option 1
            s1_b_art_id = self._store.create_artifact(
                run_id=run_b_id,
                stage_key="S1",
                slot="creative_angles",
                kind=s1_art["kind"],
            )
            payload_b = dict(payload)
            payload_b["selected_option_ids"] = [selected_option_ids[1]]
            self._store.add_json_version(
                artifact_id=s1_b_art_id,
                payload=payload_b,
                created_by_type="system",
                created_by="variant_fork",
                parents=[ParentRef(parent_type="artifact", parent_id=s1_art["id"], parent_version=int(s1_art["active_version"]))],
            )
            sr_b_1 = self._sr_repo.create(
                run_id=run_b_id,
                stage_key="S1",
                attempt=1,
                trace_id=new_trace_id(),
                output_artifact_ids=[s1_b_art_id],
            )
            self._sr_repo.update_status(sr_b_1, StageStatus.APPROVED.value, finished=True)

            # Audit events
            self._event_recorder.record(
                EventType.RUN_CREATED,
                run_id=run_b_id,
                actor=self._actor,
                payload={"variant_of_run_id": run_id, "selected_option": selected_option_ids[1]},
            )

            return [run_id, run_b_id]
