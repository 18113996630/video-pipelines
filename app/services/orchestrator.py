from __future__ import annotations

import json
from typing import Any

from app.core.config import Settings
from app.core.errors import IllegalTransitionError, NotFoundError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_trace_id
from app.core.state_machine import (
    RunStatus,
    StageStatus,
    TransitionContext,
    validate_transition,
)
from app.services.lineage import LineageService
from app.services.review import ReviewResult, ReviewService
from app.stages.base import StageContext, StageDef
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo


class PipelineOrchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        artifact_store: ArtifactStore,
        blobs: BlobStore,
        review: ReviewService,
        lineage: LineageService,
        actor: str = "orchestrator",
        lease_owner: str | None = None,
        lease_ttl_s: int | None = None,
    ) -> None:
        self._settings = settings
        self._db = db
        self._store = artifact_store
        self._blobs = blobs
        self._review = review
        self._lineage = lineage
        self._actor = actor
        self._lease_owner = lease_owner
        self._lease_ttl_s = lease_ttl_s
        self._project_repo = ProjectRepo(db)
        self._run_repo = RunRepo(db)
        self._sr_repo = StageRunRepo(db)
        self._event_recorder = EventRecorder(db, actor=actor)

    def _validate_transition_and_record(
        self,
        current: StageStatus | str,
        target: StageStatus | str,
        trigger: str,
        ctx: TransitionContext | None = None,
        run_id: str | None = None,
        stage_run_id: str | None = None,
        trace_id: str | None = None,
    ) -> None:
        try:
            validate_transition(current, target, trigger, ctx)
        except IllegalTransitionError as exc:
            self._event_recorder.record(
                EventType.ILLEGAL_TRANSITION,
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=trace_id or new_trace_id(),
                actor=self._actor,
                payload={
                    "current": exc.current,
                    "target": exc.target,
                    "trigger": exc.trigger,
                    "message": str(exc),
                },
            )
            raise

    def create_run(
        self,
        project_id: str,
        brief: dict[str, Any],
        auto_advance: bool = True,
        defer_advance: bool = False,
    ) -> str:
        self._project_repo.get(project_id)

        with self._db.transaction():
            run_id = self._run_repo.create(project_id=project_id, auto_advance=auto_advance)
            artifact_id = self._store.create_artifact(
                run_id=run_id,
                stage_key="S0",
                slot="brief",
                kind="brief",
            )
            self._store.add_json_version(
                artifact_id=artifact_id,
                payload=brief,
                created_by_type="human",
                created_by="user",
            )
            sr_id = self._sr_repo.create(
                run_id=run_id,
                stage_key="S0",
                attempt=1,
                trace_id=new_trace_id(),
                output_artifact_ids=[artifact_id],
            )
            self._event_recorder.record(
                EventType.RUN_CREATED,
                run_id=run_id,
                stage_run_id=sr_id,
                actor=self._actor,
                payload={"auto_advance": auto_advance},
            )

        if auto_advance and not defer_advance:
            self.advance_run(run_id)

        return run_id

    def _is_upstream_ready(self, run_id: str, stage_def: StageDef) -> bool:
        for input_key in stage_def.input_keys:
            latest = self._sr_repo.get_latest(run_id, input_key)
            if latest is None or latest["status"] != StageStatus.APPROVED.value:
                return False

            stale_art = self._db.query_one(
                "SELECT 1 FROM artifact WHERE run_id = ? AND stage_key = ? AND is_stale = 1",
                (run_id, input_key),
            )
            if stale_art is not None:
                return False
        return True

    def run_stage(self, run_id: str, stage_key: str) -> str:
        self._run_repo.get(run_id)
        stage_def = StageRegistry.get(stage_key)

        if not self._is_upstream_ready(run_id, stage_def):
            latest = self._sr_repo.get_latest(run_id, stage_key)
            current_status = latest["status"] if latest else stage_key
            exc = IllegalTransitionError(
                "upstream not approved or stale",
                current=current_status,
                target=StageStatus.RUNNING.value,
                trigger="start",
            )
            self._event_recorder.record(
                EventType.ILLEGAL_TRANSITION,
                run_id=run_id,
                stage_run_id=latest["id"] if latest else None,
                trace_id=latest["trace_id"] if latest else new_trace_id(),
                actor=self._actor,
                payload={
                    "current": exc.current,
                    "target": exc.target,
                    "trigger": exc.trigger,
                    "message": str(exc),
                },
            )
            raise exc

        latest = self._sr_repo.get_latest(run_id, stage_key)
        if latest is None:
            stage_run_id = self._sr_repo.create(
                run_id=run_id,
                stage_key=stage_key,
                attempt=1,
                trace_id=new_trace_id(),
            )
            latest = self._sr_repo.get(stage_run_id)
        elif latest["status"] in (StageStatus.STALE.value, StageStatus.REJECTED.value, StageStatus.FAILED.value):
            if latest["status"] == StageStatus.FAILED.value:
                self._validate_transition_and_record(
                    StageStatus.FAILED,
                    StageStatus.PENDING,
                    "retry",
                    run_id=run_id,
                    stage_run_id=latest["id"],
                    trace_id=latest["trace_id"],
                )
            stage_run_id, _ = self._sr_repo.create_next_attempt(
                run_id,
                stage_key,
                trace_id=new_trace_id(),
            )
            latest = self._sr_repo.get(stage_run_id)
        else:
            stage_run_id = latest["id"]

        attempt = int(latest["attempt"])
        trace_id = latest["trace_id"]
        current_status = latest["status"]

        self._validate_transition_and_record(
            current_status,
            StageStatus.RUNNING,
            "start",
            TransitionContext(upstream_all_approved=True, upstream_has_stale=False),
            run_id=run_id,
            stage_run_id=stage_run_id,
            trace_id=trace_id,
        )

        with self._db.transaction():
            if self._lease_owner is not None:
                ttl_s = (
                    self._lease_ttl_s
                    if self._lease_ttl_s is not None
                    else self._settings.qc.lease_ttl_s
                )
                if not self._sr_repo.acquire_lease(stage_run_id, owner=self._lease_owner, ttl_s=ttl_s):
                    raise RuntimeError(f"stage_run {stage_run_id} is already leased by another worker")
            self._sr_repo.update_status(stage_run_id, StageStatus.RUNNING.value)
            self._event_recorder.record(
                EventType.STAGE_STATUS_CHANGED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=trace_id,
                actor=self._actor,
                payload={
                    "old_status": current_status,
                    "new_status": StageStatus.RUNNING.value,
                },
            )

        ctx = StageContext(
            run_id=run_id,
            stage_run_id=stage_run_id,
            stage_key=stage_key,
            attempt=attempt,
            settings=self._settings,
            db=self._db,
            artifact_store=self._store,
            blobs=self._blobs,
            feedback_text=latest["feedback_text"],
        )

        try:
            if stage_def.runner is None:
                raise RuntimeError(f"No runner registered for stage '{stage_key}'")
            res = stage_def.runner(ctx)

            parent_refs: list[ParentRef] = []
            if stage_def.input_keys:
                placeholders = ",".join("?" for _ in stage_def.input_keys)
                rows = self._db.query(
                    f"SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key IN ({placeholders}) AND active_version > 0",
                    [run_id, *stage_def.input_keys],
                )
                parent_refs = [
                    ParentRef(
                        parent_type="artifact",
                        parent_id=r["id"],
                        parent_version=int(r["active_version"]),
                    )
                    for r in rows
                ]

            with self._db.transaction():
                output_artifact_ids: list[str] = []
                for slot, payload in res.output_payloads.items():
                    row = self._db.query_one(
                        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
                        (run_id, stage_key, slot),
                    )
                    if row is not None:
                        artifact_id = row["id"]
                        if stage_key == "S0" and int(row["active_version"]) > 0:
                            existing = self._store.read_json(artifact_id, int(row["active_version"]))
                            if existing == payload:
                                output_artifact_ids.append(artifact_id)
                                continue
                    else:
                        artifact_id = self._store.create_artifact(
                            run_id=run_id,
                            stage_key=stage_key,
                            slot=slot,
                            kind=slot,
                        )
                    output_artifact_ids.append(artifact_id)
                    self._store.add_json_version(
                        artifact_id=artifact_id,
                        payload=payload,
                        created_by_type="agent",
                        created_by=stage_key,
                        stage_run_id=stage_run_id,
                        parents=parent_refs,
                    )
                    self._event_recorder.record(
                        EventType.ARTIFACT_CREATED,
                        run_id=run_id,
                        stage_run_id=stage_run_id,
                        artifact_id=artifact_id,
                        trace_id=trace_id,
                        actor=self._actor,
                        payload={"slot": slot},
                    )

                self._db.execute(
                    "UPDATE stage_run SET output_artifact_ids = ? WHERE id = ?",
                    (json.dumps(output_artifact_ids), stage_run_id),
                )

                if stage_def.gate_required:
                    self._validate_transition_and_record(
                        StageStatus.RUNNING,
                        StageStatus.AWAITING_REVIEW,
                        "succeed",
                        run_id=run_id,
                        stage_run_id=stage_run_id,
                        trace_id=trace_id,
                    )
                    self._sr_repo.update_status(
                        stage_run_id,
                        StageStatus.AWAITING_REVIEW.value,
                        finished=True,
                    )
                    self._event_recorder.record(
                        EventType.STAGE_STATUS_CHANGED,
                        run_id=run_id,
                        stage_run_id=stage_run_id,
                        trace_id=trace_id,
                        actor=self._actor,
                        payload={
                            "old_status": StageStatus.RUNNING.value,
                            "new_status": StageStatus.AWAITING_REVIEW.value,
                        },
                    )
                else:
                    self._validate_transition_and_record(
                        StageStatus.RUNNING,
                        StageStatus.AWAITING_REVIEW,
                        "succeed",
                        run_id=run_id,
                        stage_run_id=stage_run_id,
                        trace_id=trace_id,
                    )
                    self._sr_repo.update_status(
                        stage_run_id,
                        StageStatus.AWAITING_REVIEW.value,
                    )
                    self._event_recorder.record(
                        EventType.STAGE_STATUS_CHANGED,
                        run_id=run_id,
                        stage_run_id=stage_run_id,
                        trace_id=trace_id,
                        actor=self._actor,
                        payload={
                            "old_status": StageStatus.RUNNING.value,
                            "new_status": StageStatus.AWAITING_REVIEW.value,
                        },
                    )
                    self._review.approve(stage_run_id, note="auto-approved (no gate)")
        except Exception as exc:
            with self._db.transaction():
                validate_transition(StageStatus.RUNNING, StageStatus.FAILED, "fail")
                self._sr_repo.update_status(
                    stage_run_id,
                    StageStatus.FAILED.value,
                    error=str(exc),
                    finished=True,
                )
                if self._lease_owner is not None:
                    self._sr_repo.release_lease(stage_run_id, owner=self._lease_owner)
                self._event_recorder.record(
                    EventType.STAGE_STATUS_CHANGED,
                    run_id=run_id,
                    stage_run_id=stage_run_id,
                    trace_id=trace_id,
                    actor=self._actor,
                    payload={
                        "old_status": StageStatus.RUNNING.value,
                        "new_status": StageStatus.FAILED.value,
                        "error": str(exc),
                    },
                )
            raise
        finally:
            if self._lease_owner is not None:
                self._sr_repo.release_lease(stage_run_id, owner=self._lease_owner)

        return stage_run_id

    def advance_run(
        self,
        run_id: str,
        *,
        raise_on_error: bool = False,
        retry_failed: bool = False,
        ignore_auto_advance: bool = False,
    ) -> list[str]:
        run = self._run_repo.get(run_id)
        if not ignore_auto_advance and not bool(run["auto_advance"]):
            return []

        executed: list[str] = []
        pipeline_stages = StageRegistry.list_pipeline()

        runnable_statuses = [
            StageStatus.PENDING.value,
            StageStatus.STALE.value,
            StageStatus.REJECTED.value,
        ]
        if retry_failed:
            runnable_statuses.append(StageStatus.FAILED.value)

        for stage in pipeline_stages:
            latest = self._sr_repo.get_latest(run_id, stage.key)
            if latest is None:
                if self._is_upstream_ready(run_id, stage):
                    sr_id = self._sr_repo.create(
                        run_id=run_id,
                        stage_key=stage.key,
                        attempt=1,
                        trace_id=new_trace_id(),
                    )
                    latest = self._sr_repo.get(sr_id)
                else:
                    break

            status = latest["status"]
            if status == StageStatus.APPROVED.value:
                continue
            if status == StageStatus.SKIPPED.value and stage.optional:
                continue

            if status in runnable_statuses:
                if not self._is_upstream_ready(run_id, stage):
                    break
                try:
                    self.run_stage(run_id, stage.key)
                    executed.append(stage.key)
                except Exception:
                    if raise_on_error:
                        raise
                    break

                latest_after = self._sr_repo.get_latest(run_id, stage.key)
                if latest_after is not None and latest_after["status"] == StageStatus.AWAITING_REVIEW.value:
                    break
                if latest_after is None or latest_after["status"] != StageStatus.APPROVED.value:
                    break
            elif status in (
                StageStatus.AWAITING_REVIEW.value,
                StageStatus.FAILED.value,
            ):
                break
            else:
                break

        all_approved = True
        for stage in pipeline_stages:
            sr = self._sr_repo.get_latest(run_id, stage.key)
            if sr is None or sr["status"] not in (
                StageStatus.APPROVED.value,
                StageStatus.SKIPPED.value,
            ):
                all_approved = False
                break

        if all_approved:
            run_current = self._run_repo.get(run_id)
            if run_current["status"] != RunStatus.COMPLETED.value:
                with self._db.transaction():
                    self._run_repo.update_status(run_id, RunStatus.COMPLETED.value)
                    self._event_recorder.record(
                        EventType.RUN_COMPLETED,
                        run_id=run_id,
                        actor=self._actor,
                        payload={"stages_count": len(pipeline_stages)},
                    )

        return executed

    def rerun_from(
        self,
        run_id: str,
        from_stage_key: str,
        actor: str,
        *,
        raise_on_error: bool = False,
        retry_failed: bool = False,
        ignore_auto_advance: bool = False,
    ) -> list[str]:
        StageRegistry.get(from_stage_key)
        self._lineage.cascade_stale(run_id, source_stage_key=from_stage_key, actor=actor)

        with self._db.transaction():
            run = self._run_repo.get(run_id)
            if run["status"] == RunStatus.COMPLETED.value:
                self._run_repo.update_status(run_id, RunStatus.ACTIVE.value)
            self._sr_repo.create_next_attempt(run_id, from_stage_key, trace_id=new_trace_id())

        if ignore_auto_advance or bool(run["auto_advance"]):
            return self.advance_run(
                run_id,
                raise_on_error=raise_on_error,
                retry_failed=retry_failed,
                ignore_auto_advance=ignore_auto_advance,
            )
        return []

    def approve(self, stage_run_id: str, note: str = "", force: bool = False) -> ReviewResult:
        res = self._review.approve(stage_run_id, note=note, force=force)
        sr = self._sr_repo.get(stage_run_id)
        run = self._run_repo.get(sr["run_id"])
        if bool(run["auto_advance"]):
            self.advance_run(sr["run_id"])
        return res
