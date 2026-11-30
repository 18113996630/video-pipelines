from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.services.lineage import LineageService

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

    def _record_illegal_transition(
        self,
        exc: IllegalTransitionError,
        run_id: str,
        stage_run_id: str,
        trace_id: str,
    ) -> None:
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
            self._record_illegal_transition(exc, run_id, stage_run_id, trace_id)
            raise

    def _get_artifact_by_slot(self, run_id: str, stage_key: str, slot: str) -> sqlite3.Row:
        row = self._db.query_one(
            "SELECT * FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        if row is None:
            raise NotFoundError(
                f"artifact not found for run={run_id}, stage={stage_key}, slot={slot}"
            )
        return row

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

    def _validate_s6_ready(self, sr: sqlite3.Row, force: bool) -> bool:
        """Return True when S6 has failed QC checks and force=True overrides the block."""
        qc_art = self._db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S6' AND slot = 'qc_report'",
            (sr["run_id"],),
        )
        if qc_art is None or int(qc_art["active_version"]) <= 0:
            return False
        payload = self._store.read_json(qc_art["id"], int(qc_art["active_version"]))
        if payload.get("overall") == "fail":
            if not force:
                raise IllegalTransitionError(
                    "S6 QC report has fail checks; pass force=True to override",
                    current=sr["status"],
                    target=StageStatus.APPROVED.value,
                    trigger="approve",
                )
            return True
        return False

    def approve(self, stage_run_id: str, note: str = "", force: bool = False) -> ReviewResult:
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
                force_override = False
                if sr["stage_key"] == "S4":
                    self._validate_s4_ready(sr)
                elif sr["stage_key"] == "S6":
                    force_override = self._validate_s6_ready(sr, force=force)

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
                if force_override:
                    self._event_recorder.record(
                        EventType.QC_FORCE_APPROVED,
                        run_id=sr["run_id"],
                        stage_run_id=stage_run_id,
                        artifact_id=artifact_id,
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
                self._record_illegal_transition(exc, *illegal_ctx)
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

    def _finalize_stage_edit(
        self,
        *,
        sr: sqlite3.Row,
        slot: str,
        artifact_id: str,
        old_version: int,
        new_version: int,
        action: str,
        note: str,
    ) -> ReviewResult:
        run_id = sr["run_id"]
        stage_run_id = sr["id"]
        self._sr_repo.update_status(
            stage_run_id,
            StageStatus.AWAITING_REVIEW.value,
        )
        self._review_repo.create(
            stage_run_id=stage_run_id,
            actor=self._actor,
            action=action,
            artifact_id=artifact_id,
            artifact_version=new_version,
            before_ref=f"v{old_version}",
            after_ref=f"v{new_version}",
            note=note or None,
        )
        event_payload: dict[str, Any] = {
            "slot": slot,
            "before_version": old_version,
            "after_version": new_version,
            "note": note,
        }
        if action != "edit":
            event_payload["action"] = action
        self._event_recorder.record(
            EventType.STAGE_EDITED,
            run_id=run_id,
            stage_run_id=stage_run_id,
            artifact_id=artifact_id,
            trace_id=sr["trace_id"],
            actor=self._actor,
            payload=event_payload,
        )
        return ReviewResult(
            success=True,
            stage_run_id=stage_run_id,
            new_status=StageStatus.AWAITING_REVIEW,
            new_version=new_version,
        )

    def edit_payloads(
        self,
        stage_run_id: str,
        payloads_by_slot: dict[str, dict[str, Any]],
        note: str = "",
    ) -> ReviewResult:
        """Atomically edit one or more artifact slots for a stage run and cascade stale once."""
        if not payloads_by_slot:
            raise ValueError("payloads_by_slot must not be empty")
        for slot, payload in payloads_by_slot.items():
            if not isinstance(payload, dict):
                raise StorageError(f"payload JSON for slot '{slot}' must be a dict, got {type(payload).__name__}")

        illegal_ctx: tuple[str, str, str] | None = None
        try:
            with self._db.transaction():
                sr = self._sr_repo.get(stage_run_id)
                run_id = sr["run_id"]
                stage_key = sr["stage_key"]
                illegal_ctx = (run_id, stage_run_id, sr["trace_id"])

                validate_transition(
                    sr["status"],
                    StageStatus.AWAITING_REVIEW,
                    "edit",
                )

                slot_entries: list[tuple[str, str, int, list[ParentRef], dict[str, Any]]] = []
                for slot, payload in payloads_by_slot.items():
                    row = self._get_artifact_by_slot(run_id, stage_key, slot)
                    artifact_id = row["id"]
                    old_version = int(row["active_version"])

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
                    slot_entries.append((slot, artifact_id, old_version, direct_parents, payload))

                # Trace and mark downstream stale BEFORE mutating artifact.active_version.
                self._lineage.cascade_stale(
                    run_id,
                    source_stage_key=stage_key,
                    actor=self._actor,
                )

                primary_meta: tuple[str, str, int, int] | None = None
                for slot, artifact_id, old_version, direct_parents, payload in slot_entries:
                    version_ref = self._store.add_json_version(
                        artifact_id=artifact_id,
                        payload=payload,
                        created_by_type="human",
                        created_by=self._actor,
                        stage_run_id=stage_run_id,
                        parents=direct_parents,
                    )
                    if primary_meta is None:
                        primary_meta = (slot, artifact_id, old_version, version_ref.version)

                assert primary_meta is not None
                p_slot, p_art_id, p_old_ver, p_new_ver = primary_meta
                return self._finalize_stage_edit(
                    sr=sr,
                    slot=p_slot,
                    artifact_id=p_art_id,
                    old_version=p_old_ver,
                    new_version=p_new_ver,
                    action="edit",
                    note=note,
                )
        except IllegalTransitionError as exc:
            if illegal_ctx is not None:
                self._record_illegal_transition(exc, *illegal_ctx)
            raise

    def edit_payload(
        self,
        stage_run_id: str,
        slot: str,
        payload: dict[str, Any],
        note: str = "",
    ) -> ReviewResult:
        """Apply an in-memory JSON payload edit to an artifact slot and cascade stale downstream."""
        return self.edit_payloads(stage_run_id, {slot: payload}, note=note)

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

        return self.edit_payload(
            stage_run_id=stage_run_id,
            slot=slot,
            payload=payload,
            note=note,
        )

    def rollback_version(
        self,
        stage_run_id: str,
        slot: str,
        target_version: int,
        note: str = "",
    ) -> ReviewResult:
        """Roll back an artifact slot's active version and cascade stale downstream."""
        illegal_ctx: tuple[str, str, str] | None = None
        try:
            with self._db.transaction():
                sr = self._sr_repo.get(stage_run_id)
                run_id = sr["run_id"]
                stage_key = sr["stage_key"]
                illegal_ctx = (run_id, stage_run_id, sr["trace_id"])

                row = self._get_artifact_by_slot(run_id, stage_key, slot)
                artifact_id = row["id"]
                old_version = int(row["active_version"])

                trigger = (
                    "reopen"
                    if sr["status"] == StageStatus.APPROVED.value
                    else "rollback_version"
                )
                validate_transition(
                    sr["status"],
                    StageStatus.AWAITING_REVIEW,
                    trigger,
                )

                # Trace and mark downstream stale BEFORE mutating artifact.active_version.
                self._lineage.cascade_stale(
                    run_id,
                    source_stage_key=stage_key,
                    actor=self._actor,
                )
                self._store.set_active_version(artifact_id, target_version)
                self._store.mark_stale(artifact_id, False)
                return self._finalize_stage_edit(
                    sr=sr,
                    slot=slot,
                    artifact_id=artifact_id,
                    old_version=old_version,
                    new_version=target_version,
                    action="rollback",
                    note=note,
                )
        except IllegalTransitionError as exc:
            if illegal_ctx is not None:
                self._record_illegal_transition(exc, *illegal_ctx)
            raise

    def _check_upstream_reuse_ready(self, run_id: str, stage_key: str) -> tuple[bool, bool]:
        stage_def = StageRegistry.get(stage_key)
        upstream_all_approved = True
        upstream_has_stale = False
        for input_key in stage_def.input_keys:
            latest = self._sr_repo.get_latest(run_id, input_key)
            if latest is None or latest["status"] != StageStatus.APPROVED.value:
                upstream_all_approved = False
            stale_art = self._db.query_one(
                "SELECT 1 FROM artifact WHERE run_id = ? AND stage_key = ? AND is_stale = 1",
                (run_id, input_key),
            )
            if stale_art is not None:
                upstream_has_stale = True
        return upstream_all_approved, upstream_has_stale

    def confirm_reuse(self, stage_run_id: str, note: str = "") -> ReviewResult:
        """Confirm reuse of a stale stage output after upstream stages are approved and clean."""
        illegal_ctx: tuple[str, str, str] | None = None
        try:
            with self._db.transaction():
                sr = self._sr_repo.get(stage_run_id)
                run_id = sr["run_id"]
                illegal_ctx = (run_id, stage_run_id, sr["trace_id"])

                upstream_all_approved, upstream_has_stale = self._check_upstream_reuse_ready(
                    run_id, sr["stage_key"]
                )
                validate_transition(
                    sr["status"],
                    StageStatus.APPROVED,
                    "reuse",
                    TransitionContext(
                        upstream_all_approved=upstream_all_approved,
                        upstream_has_stale=upstream_has_stale,
                    ),
                )

                artifacts = self._get_stage_artifacts(sr)
                for art in artifacts:
                    self._store.mark_stale(art["id"], False)

                self._sr_repo.update_status(
                    stage_run_id,
                    StageStatus.APPROVED.value,
                    finished=True,
                )
                artifact_id: str | None = None
                artifact_version: int | None = None
                if artifacts:
                    artifact_id = artifacts[0]["id"]
                    artifact_version = int(artifacts[0]["active_version"])

                self._review_repo.create(
                    stage_run_id=stage_run_id,
                    actor=self._actor,
                    action="confirm_reuse",
                    artifact_id=artifact_id,
                    artifact_version=artifact_version,
                    note=note or None,
                )
                event_payload: dict[str, Any] = {"action": "confirm_reuse"}
                if note:
                    event_payload["note"] = note
                self._event_recorder.record(
                    EventType.STAGE_APPROVED,
                    run_id=run_id,
                    stage_run_id=stage_run_id,
                    artifact_id=artifact_id,
                    trace_id=sr["trace_id"],
                    actor=self._actor,
                    payload=event_payload,
                )

                return ReviewResult(
                    success=True,
                    stage_run_id=stage_run_id,
                    new_status=StageStatus.APPROVED,
                )
        except IllegalTransitionError as exc:
            if illegal_ctx is not None:
                self._record_illegal_transition(exc, *illegal_ctx)
            raise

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
