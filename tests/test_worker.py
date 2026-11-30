from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.errors import NotFoundError
from app.core.events import EventType
from app.core.state_machine import StageStatus
from app.orchestrator import Executor, QueueExecutor, SQLiteWorker, SyncExecutor
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.stages.base import StageContext, StageDef, StageResult
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, JobRepo, StageRunRepo


@pytest.fixture(autouse=True)
def reset_registry() -> None:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


@pytest.fixture()
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


@pytest.fixture()
def settings() -> Settings:
    return Settings()


@pytest.fixture()
def orchestrator(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
) -> PipelineOrchestrator:
    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="reviewer")
    return PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
        actor="orchestrator",
    )


def test_queue_executor_enqueues_advance_and_rerun_with_events(
    db: Database,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    executor = QueueExecutor(db, actor="api")
    assert isinstance(executor, Executor)

    adv_job_id = executor.submit_advance(run_id)
    adv_job = JobRepo(db).get(adv_job_id)
    assert adv_job["sub_key"] == "__advance__"
    assert adv_job["state"] == "queued"
    assert adv_job["attempts"] == 0

    s0_sr = StageRunRepo(db).get_latest(run_id, "S0")
    assert s0_sr is not None
    assert adv_job["stage_run_id"] == s0_sr["id"]

    rerun_job_id = executor.submit_rerun(run_id, "S1")
    rerun_job = JobRepo(db).get(rerun_job_id)
    assert rerun_job["sub_key"] == "__rerun__:S1"
    assert rerun_job["state"] == "queued"

    events = EventRepo(db).list_for_run(run_id)
    enqueued_events = [e for e in events if e["type"] == EventType.JOB_ENQUEUED]
    assert len(enqueued_events) == 2
    payloads = [json.loads(e["payload"]) for e in enqueued_events]
    assert payloads[0]["job_id"] == adv_job_id
    assert payloads[0]["sub_key"] == "__advance__"
    assert payloads[1]["job_id"] == rerun_job_id
    assert payloads[1]["sub_key"] == "__rerun__:S1"


def test_sqlite_worker_run_once_advances_to_awaiting_review_and_marks_done(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    job_id = QueueExecutor(db).submit_advance(run_id)

    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs)
    assert worker.run_once() is True

    sr_repo = StageRunRepo(db)
    s0_sr = sr_repo.get_latest(run_id, "S0")
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s0_sr is not None and s0_sr["status"] == StageStatus.APPROVED.value
    assert s1_sr is not None and s1_sr["status"] == StageStatus.AWAITING_REVIEW.value
    assert s1_sr["lease_owner"] is None
    assert s1_sr["lease_expires_at"] is None

    job = JobRepo(db).get(job_id)
    assert job["state"] == "done"
    assert job["attempts"] == 1

    # Queue is now empty
    assert worker.run_once() is False


def test_claim_next_pipeline_job_ignores_shot_subjobs(
    db: Database,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    s0_sr = StageRunRepo(db).get_latest(run_id, "S0")
    assert s0_sr is not None

    job_repo = JobRepo(db)
    shot_job_id = job_repo.enqueue(s0_sr["id"], sub_key="shot:shot_01")
    assert job_repo.claim_next_pipeline_job() is None

    adv_job_id = QueueExecutor(db).submit_advance(run_id)
    claimed = job_repo.claim_next_pipeline_job()
    assert claimed is not None
    assert claimed["id"] == adv_job_id
    assert job_repo.get(shot_job_id)["state"] == "queued"


def test_recover_expired_leases_restores_pending_and_records_event(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    sr_repo = StageRunRepo(db)
    expired_sr_id = sr_repo.create(run_id, "S1")
    sr_repo.update_status(expired_sr_id, StageStatus.RUNNING.value)
    expired_ts = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    db.execute(
        "UPDATE stage_run SET lease_owner = ?, lease_expires_at = ? WHERE id = ?",
        ("dead-worker", expired_ts, expired_sr_id),
    )

    # Also create an active non-expired lease on another run to ensure it is untouched
    other_run_id = orchestrator.create_run(project_id, {"product_name": "Other"}, auto_advance=False)
    active_sr_id = sr_repo.get_latest(other_run_id, "S0")["id"]
    sr_repo.update_status(active_sr_id, StageStatus.RUNNING.value)
    assert sr_repo.acquire_lease(active_sr_id, owner="live-worker", ttl_s=300) is True

    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs, worker_id="recovery-w")
    recovered = worker.recover_expired_leases()
    assert recovered == 1

    recovered_sr = sr_repo.get(expired_sr_id)
    assert recovered_sr["status"] == StageStatus.PENDING.value
    assert recovered_sr["lease_owner"] is None
    assert recovered_sr["lease_expires_at"] is None

    # Active lease remains intact
    active_sr = sr_repo.get(active_sr_id)
    assert active_sr["status"] == StageStatus.RUNNING.value
    assert active_sr["lease_owner"] == "live-worker"

    events = EventRepo(db).list_for_run(run_id)
    recovered_events = [e for e in events if e["type"] == EventType.JOB_RECOVERED]
    assert len(recovered_events) == 1
    assert recovered_events[0]["stage_run_id"] == expired_sr_id

    # Now enqueue advance and verify worker completes S1
    QueueExecutor(db).submit_advance(run_id)
    assert worker.run_once() is True
    latest_s1 = sr_repo.get_latest(run_id, "S1")
    assert latest_s1 is not None
    assert latest_s1["status"] == StageStatus.AWAITING_REVIEW.value


def test_failed_job_retries_with_exponential_backoff_and_fails_when_exhausted(
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    settings = Settings()
    settings.retry.max_attempts = 3
    settings.retry.backoff_base_s = 10.0

    def failing_s1_runner(ctx: StageContext) -> StageResult:
        raise RuntimeError("transient model outage")

    StageRegistry.register(
        StageDef(
            key="S1",
            order=1,
            name="Failing S1",
            gate_required=True,
            optional=False,
            input_keys=["S0"],
            output_slots=["creative_angles"],
            runner=failing_s1_runner,
        )
    )

    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    job_id = QueueExecutor(db).submit_advance(run_id)
    job_repo = JobRepo(db)
    initial_available = datetime.fromisoformat(job_repo.get(job_id)["available_at"])

    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs)

    # Attempt 1 fails -> requeued with ~10s backoff
    assert worker.run_once() is True
    job_1 = job_repo.get(job_id)
    assert job_1["state"] == "queued"
    assert job_1["attempts"] == 1
    avail_1 = datetime.fromisoformat(job_1["available_at"])
    delay_1 = (avail_1 - initial_available).total_seconds()
    assert delay_1 >= 9.0

    # Immediate poll should not claim job before available_at
    assert worker.run_once() is False

    # Fast-forward available_at for Attempt 2 -> fails -> requeued with ~20s backoff
    past_ts = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    db.execute("UPDATE job SET available_at = ? WHERE id = ?", (past_ts, job_id))
    assert worker.run_once() is True
    job_2 = job_repo.get(job_id)
    assert job_2["state"] == "queued"
    assert job_2["attempts"] == 2
    avail_2 = datetime.fromisoformat(job_2["available_at"])
    delay_2 = (avail_2 - datetime.fromisoformat(past_ts)).total_seconds()
    assert delay_2 >= 19.0

    # Fast-forward available_at for Attempt 3 -> fails -> exhausted -> state='failed'
    db.execute("UPDATE job SET available_at = ? WHERE id = ?", (past_ts, job_id))
    assert worker.run_once() is True
    job_3 = job_repo.get(job_id)
    assert job_3["state"] == "failed"
    assert job_3["attempts"] == 3


def test_sync_executor_and_background_worker(
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    sync_exec = SyncExecutor(orchestrator, actor="tester")
    assert isinstance(sync_exec, Executor)

    run_sync = orchestrator.create_run(project_id, {"product_name": "SyncApp"}, auto_advance=False)
    sync_exec.submit_advance(run_sync)
    s1_sync = StageRunRepo(db).get_latest(run_sync, "S1")
    assert s1_sync is not None
    assert s1_sync["status"] == StageStatus.AWAITING_REVIEW.value

    sync_exec.submit_rerun(run_sync, "S1")
    s1_rerun = StageRunRepo(db).get_latest(run_sync, "S1")
    assert s1_rerun is not None
    assert s1_rerun["attempt"] == 2
    assert s1_rerun["status"] == StageStatus.AWAITING_REVIEW.value

    # Background worker test
    settings = Settings()
    settings.qc.worker_poll_interval_s = 0.05
    run_bg = orchestrator.create_run(project_id, {"product_name": "BgApp"}, auto_advance=False)
    job_id = QueueExecutor(db).submit_advance(run_bg)

    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs, worker_id="bg-1")
    thread = worker.start_background()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if JobRepo(db).get(job_id)["state"] == "done":
                break
            time.sleep(0.05)
        assert JobRepo(db).get(job_id)["state"] == "done"
        s1_bg = StageRunRepo(db).get_latest(run_bg, "S1")
        assert s1_bg is not None
        assert s1_bg["status"] == StageStatus.AWAITING_REVIEW.value
    finally:
        worker.stop(timeout_s=5.0)
        assert not thread.is_alive()


def test_stage_run_repo_lease_operations(
    db: Database,
    run_id: str,
) -> None:
    sr_repo = StageRunRepo(db)
    sr_id = sr_repo.create(run_id, "S1")

    assert sr_repo.acquire_lease(sr_id, owner="worker-a", ttl_s=60) is True
    # Another worker cannot acquire active lease
    assert sr_repo.acquire_lease(sr_id, owner="worker-b", ttl_s=60) is False
    # Same worker can renew lease
    assert sr_repo.acquire_lease(sr_id, owner="worker-a", ttl_s=120) is True

    # Release by wrong owner leaves lease intact
    sr_repo.release_lease(sr_id, owner="worker-b")
    assert sr_repo.get(sr_id)["lease_owner"] == "worker-a"

    # Release by owner clears lease
    sr_repo.release_lease(sr_id, owner="worker-a")
    row = sr_repo.get(sr_id)
    assert row["lease_owner"] is None
    assert row["lease_expires_at"] is None

    with pytest.raises(NotFoundError):
        sr_repo.acquire_lease("sr_missing", owner="w", ttl_s=60)
    with pytest.raises(NotFoundError):
        sr_repo.release_lease("sr_missing")


def test_sqlite_worker_rerun_job_and_active_lease_during_execution(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    observed_leases: list[tuple[str | None, str | None]] = []
    original_s1 = StageRegistry.get("S1")

    def inspecting_s1_runner(ctx: StageContext) -> StageResult:
        row = StageRunRepo(ctx.db).get(ctx.stage_run_id)
        observed_leases.append((row["lease_owner"], row["lease_expires_at"]))
        assert original_s1.runner is not None
        return original_s1.runner(ctx)

    StageRegistry.register(
        StageDef(
            key=original_s1.key,
            order=original_s1.order,
            name=original_s1.name,
            gate_required=original_s1.gate_required,
            optional=original_s1.optional,
            input_keys=original_s1.input_keys,
            output_slots=original_s1.output_slots,
            runner=inspecting_s1_runner,
        )
    )

    run_id = orchestrator.create_run(project_id, {"product_name": "LeaseCheck"}, auto_advance=False)
    executor = QueueExecutor(db)
    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs, worker_id="worker-lease")

    adv_job_id = executor.submit_advance(run_id)
    assert worker.run_once() is True
    assert JobRepo(db).get(adv_job_id)["state"] == "done"
    assert len(observed_leases) == 1
    assert observed_leases[0][0] == "worker-lease"
    assert observed_leases[0][1] is not None

    sr_repo = StageRunRepo(db)
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    assert s1_sr["lease_owner"] is None
    assert s1_sr["lease_expires_at"] is None

    # Approve S1, advance to S2, then submit rerun from S1 via QueueExecutor
    ReviewService(db=db, artifact_store=store, lineage=LineageService(db, store), actor="rev").approve(s1_sr["id"])
    executor.submit_advance(run_id)
    assert worker.run_once() is True
    assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.AWAITING_REVIEW.value

    rerun_job_id = executor.submit_rerun(run_id, "S1")
    assert worker.run_once() is True
    assert JobRepo(db).get(rerun_job_id)["state"] == "done"
    s1_attempt2 = sr_repo.get_latest(run_id, "S1")
    assert s1_attempt2 is not None
    assert s1_attempt2["attempt"] == 2
    assert s1_attempt2["status"] == StageStatus.AWAITING_REVIEW.value
    assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.STALE.value


def test_recover_expired_leases_requeues_orphaned_pipeline_job_and_advances(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    project_id: str,
    orchestrator: PipelineOrchestrator,
) -> None:
    run_id = orchestrator.create_run(project_id, {"product_name": "FlowNote"}, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    sr_repo = StageRunRepo(db)
    job_repo = JobRepo(db)
    s0_sr = sr_repo.get_latest(run_id, "S0")
    assert s0_sr is not None

    # Simulate a crashed worker that claimed the __advance__ job (attached to S0) and expired on S1
    stranded_job_id = QueueExecutor(db).submit_advance(run_id)
    job_repo.lease(stranded_job_id)
    shot_job_id = job_repo.enqueue(s0_sr["id"], sub_key="shot:shot_01")
    job_repo.lease(shot_job_id)

    expired_sr_id = sr_repo.create(run_id, "S1")
    sr_repo.update_status(expired_sr_id, StageStatus.RUNNING.value)
    expired_ts = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    db.execute(
        "UPDATE stage_run SET lease_owner = ?, lease_expires_at = ? WHERE id = ?",
        ("dead-worker", expired_ts, expired_sr_id),
    )

    # Another run with an active non-expired lease and a leased job must stay untouched
    other_run_id = orchestrator.create_run(project_id, {"product_name": "ActiveRun"}, auto_advance=False)
    other_job_id = QueueExecutor(db).submit_advance(other_run_id)
    job_repo.lease(other_job_id)
    active_sr_id = sr_repo.get_latest(other_run_id, "S0")["id"]
    sr_repo.update_status(active_sr_id, StageStatus.RUNNING.value)
    assert sr_repo.acquire_lease(active_sr_id, owner="live-worker", ttl_s=300) is True

    worker = SQLiteWorker(settings=settings, db=db, artifact_store=store, blobs=blobs, worker_id="recovery-w")
    recovered = worker.recover_expired_leases()
    assert recovered == 1

    # Orphaned pipeline job is requeued and ready for immediate claim; non-pipeline/other jobs untouched
    requeued_job = job_repo.get(stranded_job_id)
    assert requeued_job["state"] == "queued"
    assert job_repo.get(shot_job_id)["state"] == "leased"
    assert job_repo.get(other_job_id)["state"] == "leased"

    # Worker advances the recovered run without manual re-submit
    assert worker.run_once() is True
    latest_s1 = sr_repo.get_latest(run_id, "S1")
    assert latest_s1 is not None
    assert latest_s1["status"] == StageStatus.AWAITING_REVIEW.value
    done_job = job_repo.get(stranded_job_id)
    assert done_job["state"] == "done"
    assert done_job["attempts"] == 2
