from __future__ import annotations

from typing import Any

from app.storage.db import Database
from app.storage.repositories import EventRepo


class EventType:
    INIT = "init"
    STATE_CHANGE = "state_change"
    STAGE_STATUS_CHANGED = "stage_status_changed"
    STAGE_APPROVED = "stage_approved"
    STAGE_REJECTED = "stage_rejected"
    STAGE_EDITED = "stage_edited"
    STAGE_REGENERATE_REQUESTED = "stage_regenerate_requested"
    MODEL_CALL = "model_call"
    HUMAN_ACTION = "human_action"
    ARTIFACT_CREATED = "artifact_created"
    ARTIFACT_EDITED = "artifact_edited"
    STALE_MARKED = "stale_marked"
    CACHE_HIT = "cache_hit"
    ILLEGAL_TRANSITION = "illegal_transition"
    ERROR = "error"
    EXPORT = "export"
    METRIC_INGEST = "metric_ingest"
    ASSET_IMPORTED = "asset_imported"
    ASSET_UPLOADED = "asset_uploaded"
    SHOT_SELECTED = "shot_selected"
    SUBJOB_FAILED = "subjob_failed"
    COMPOSE_EXECUTED = "compose_executed"
    QC_EXECUTED = "qc_executed"
    QC_FORCE_APPROVED = "qc_force_approved"
    JOB_ENQUEUED = "job_enqueued"
    JOB_RECOVERED = "job_recovered"
    RUN_CREATED = "run_created"
    RUN_COMPLETED = "run_completed"


class EventRecorder:
    def __init__(self, db: Database, actor: str = "owner") -> None:
        self._repo = EventRepo(db)
        self._actor = actor

    def record(
        self,
        event_type: str,
        *,
        run_id: str | None = None,
        stage_run_id: str | None = None,
        artifact_id: str | None = None,
        trace_id: str | None = None,
        actor: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> str:
        return self._repo.append(
            event_type=event_type,
            actor=actor or self._actor,
            run_id=run_id,
            stage_run_id=stage_run_id,
            artifact_id=artifact_id,
            trace_id=trace_id,
            payload=payload or {},
        )
