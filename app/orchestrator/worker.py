from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone

from app.core.config import Settings
from app.core.events import EventRecorder, EventType
from app.core.state_machine import StageStatus, validate_transition
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import JobRepo, StageRunRepo, _parse_iso

logger = logging.getLogger(__name__)


class SQLiteWorker:
    """Background worker consuming queued pipeline jobs and recovering expired stage leases."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        artifact_store: ArtifactStore,
        blobs: BlobStore,
        worker_id: str = "worker-1",
    ) -> None:
        self._settings = settings
        self._db = db
        self._store = artifact_store
        self._blobs = blobs
        self._worker_id = worker_id

        self._sr_repo = StageRunRepo(db)
        self._job_repo = JobRepo(db)
        self._events = EventRecorder(db, actor=worker_id)

        lineage = LineageService(db, artifact_store)
        review = ReviewService(db=db, artifact_store=artifact_store, lineage=lineage, actor=worker_id)
        self._orchestrator = PipelineOrchestrator(
            settings=settings,
            db=db,
            artifact_store=artifact_store,
            blobs=blobs,
            review=review,
            lineage=lineage,
            actor=worker_id,
            lease_owner=worker_id,
            lease_ttl_s=settings.qc.lease_ttl_s,
        )

        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def recover_expired_leases(self) -> int:
        """Recover running stage_runs whose lease_expires_at has passed back to pending."""
        now_dt = datetime.now(timezone.utc)
        expired_rows = self._sr_repo.list_expired_running(now=now_dt.isoformat())
        recovered = 0
        recovered_run_ids: set[str] = set()
        for row in expired_rows:
            with self._db.transaction():
                current = self._sr_repo.get(row["id"])
                if current["status"] != StageStatus.RUNNING.value:
                    continue
                expires_at = current["lease_expires_at"]
                if expires_at is None or _parse_iso(expires_at) > now_dt:
                    continue
                validate_transition(StageStatus.RUNNING, StageStatus.PENDING, "lease_expired")
                self._sr_repo.update_status(current["id"], StageStatus.PENDING.value)
                self._sr_repo.release_lease(current["id"])
                self._events.record(
                    EventType.JOB_RECOVERED,
                    run_id=current["run_id"],
                    stage_run_id=current["id"],
                    trace_id=current["trace_id"],
                    actor=self._worker_id,
                    payload={
                        "stage_key": current["stage_key"],
                        "previous_lease_owner": current["lease_owner"],
                        "lease_expires_at": expires_at,
                    },
                )
                recovered += 1
                recovered_run_ids.add(current["run_id"])
        for run_id in sorted(recovered_run_ids):
            self._job_repo.requeue_orphaned_pipeline_jobs_for_run(run_id)
        return recovered

    def run_once(self) -> bool:
        """Recover expired leases, claim up to one ready pipeline job, and execute it."""
        self.recover_expired_leases()
        job = self._job_repo.claim_next_pipeline_job()
        if job is None:
            return False

        stage_run_id = job["stage_run_id"]
        sr = self._sr_repo.get(stage_run_id)
        run_id = sr["run_id"]
        sub_key = job["sub_key"] or ""

        try:
            if sub_key == "__advance__":
                self._orchestrator.advance_run(
                    run_id,
                    raise_on_error=True,
                    retry_failed=True,
                    ignore_auto_advance=True,
                )
            elif sub_key.startswith("__rerun__:"):
                from_stage_key = sub_key.split(":", 1)[1]
                self._orchestrator.rerun_from(
                    run_id,
                    from_stage_key=from_stage_key,
                    actor=self._worker_id,
                    raise_on_error=True,
                    retry_failed=True,
                    ignore_auto_advance=True,
                )
            else:
                raise ValueError(f"unsupported pipeline job sub_key: {sub_key!r}")
            self._job_repo.mark_done(job["id"])
        except Exception as exc:
            attempts = int(job["attempts"])
            max_attempts = self._settings.retry.max_attempts
            if attempts < max_attempts:
                delay_s = self._settings.retry.backoff_base_s * (2 ** max(0, attempts - 1))
                self._job_repo.requeue_with_backoff(job["id"], delay_s=delay_s)
            else:
                self._job_repo.mark_failed(job["id"])
            self._events.record(
                EventType.ERROR,
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=sr["trace_id"],
                actor=self._worker_id,
                payload={
                    "job_id": job["id"],
                    "sub_key": sub_key,
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                    "error": str(exc),
                },
            )
        return True

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                did_work = self.run_once()
            except Exception:
                logger.exception("SQLiteWorker %s encountered an unexpected error", self._worker_id)
                did_work = False
            if not did_work:
                self._stop_event.wait(timeout=self._settings.qc.worker_poll_interval_s)

    def start_background(self) -> threading.Thread:
        """Start the worker polling loop in a daemon background thread."""
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_event.clear()
        thread = threading.Thread(
            target=self._run_loop,
            name=f"sqlite-worker-{self._worker_id}",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        return thread

    def stop(self, timeout_s: float = 5.0) -> None:
        """Signal the background worker to stop and wait up to timeout_s for exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout_s)
            if not self._thread.is_alive():
                self._thread = None
