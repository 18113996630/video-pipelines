from __future__ import annotations

from typing import Protocol, runtime_checkable

from app.core.errors import NotFoundError
from app.core.events import EventRecorder, EventType
from app.services.orchestrator import PipelineOrchestrator
from app.stages.registry import StageRegistry
from app.storage.db import Database
from app.storage.repositories import JobRepo, RunRepo


@runtime_checkable
class Executor(Protocol):
    """Execution abstraction for advancing or rerunning a pipeline run."""

    def submit_advance(self, run_id: str) -> str: ...

    def submit_rerun(self, run_id: str, from_stage_key: str) -> str: ...


class SyncExecutor:
    """In-process synchronous executor delegating directly to PipelineOrchestrator."""

    def __init__(self, orchestrator: PipelineOrchestrator, actor: str = "owner") -> None:
        self._orchestrator = orchestrator
        self._actor = actor

    def submit_advance(self, run_id: str) -> str:
        self._orchestrator.advance_run(run_id, ignore_auto_advance=True)
        return run_id

    def submit_rerun(self, run_id: str, from_stage_key: str) -> str:
        self._orchestrator.rerun_from(
            run_id,
            from_stage_key=from_stage_key,
            actor=self._actor,
            ignore_auto_advance=True,
        )
        return run_id


class QueueExecutor:
    """SQLite-backed asynchronous executor enqueuing pipeline jobs into the job table."""

    def __init__(self, db: Database, actor: str = "owner") -> None:
        self._db = db
        self._actor = actor
        self._run_repo = RunRepo(db)
        self._job_repo = JobRepo(db)
        self._events = EventRecorder(db, actor=actor)

    def _enqueue_pipeline_job(self, run_id: str, sub_key: str) -> str:
        self._run_repo.get(run_id)
        with self._db.transaction() as conn:
            sr_row = conn.execute(
                "SELECT id FROM stage_run WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
            if sr_row is None:
                raise NotFoundError(f"no stage_run found for run: {run_id}")
            stage_run_id = sr_row["id"]
            job_id = self._job_repo.enqueue(stage_run_id, sub_key=sub_key)
            self._events.record(
                EventType.JOB_ENQUEUED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                actor=self._actor,
                payload={"job_id": job_id, "sub_key": sub_key},
            )
            return job_id

    def submit_advance(self, run_id: str) -> str:
        return self._enqueue_pipeline_job(run_id, "__advance__")

    def submit_rerun(self, run_id: str, from_stage_key: str) -> str:
        StageRegistry.get(from_stage_key)
        return self._enqueue_pipeline_job(run_id, f"__rerun__:{from_stage_key}")
