from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.errors import IllegalTransitionError, NotFoundError
from app.core.events import EventType
from app.core.state_machine import RunStatus, StageStatus
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.stages.base import StageContext, StageDef, StageResult
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ReviewRepo, RunRepo, StageRunRepo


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
def lineage_svc(db: Database, store: ArtifactStore) -> LineageService:
    return LineageService(db, store)


@pytest.fixture()
def review_svc(db: Database, store: ArtifactStore, lineage_svc: LineageService) -> ReviewService:
    return ReviewService(db=db, artifact_store=store, lineage=lineage_svc, actor="reviewer")


@pytest.fixture()
def orchestrator(
    settings: Settings,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    review_svc: ReviewService,
    lineage_svc: LineageService,
) -> PipelineOrchestrator:
    return PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review_svc,
        lineage=lineage_svc,
        actor="orchestrator",
    )


def test_create_run_without_auto_advance(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote", "target_audience": "students"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)

    run = RunRepo(db).get(run_id)
    assert run["project_id"] == project_id
    assert run["status"] == RunStatus.ACTIVE.value
    assert int(run["auto_advance"]) == 0

    art_row = db.query_one(
        "SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
        (run_id,),
    )
    assert art_row is not None
    assert art_row["kind"] == "brief"
    assert int(art_row["active_version"]) == 1

    loaded_brief = store.read_json(art_row["id"], 1)
    assert loaded_brief == brief

    sr = StageRunRepo(db).get_latest(run_id, "S0")
    assert sr is not None
    assert sr["attempt"] == 1
    assert sr["status"] == StageStatus.PENDING.value

    events = EventRepo(db).list_for_run(run_id)
    created_events = [e for e in events if e["type"] == EventType.RUN_CREATED]
    assert len(created_events) == 1
    assert created_events[0]["run_id"] == run_id


def test_run_stage_s0_auto_approves(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)

    sr_id = orchestrator.run_stage(run_id, "S0")
    assert sr_id is not None

    sr = StageRunRepo(db).get(sr_id)
    assert sr["status"] == StageStatus.APPROVED.value
    assert sr["finished_at"] is not None

    reviews = ReviewRepo(db).list_for_stage_run(sr_id)
    assert len(reviews) == 1
    assert reviews[0]["action"] == "approve"
    assert "auto-approved" in (reviews[0]["note"] or "")

    events = EventRepo(db).list_for_run(run_id)
    approved_events = [e for e in events if e["type"] == EventType.STAGE_APPROVED]
    assert len(approved_events) == 1
    assert approved_events[0]["stage_run_id"] == sr_id


def test_run_stage_s1_pauses_at_awaiting_review(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    s1_sr_id = orchestrator.run_stage(run_id, "S1")
    sr = StageRunRepo(db).get(s1_sr_id)
    assert sr["status"] == StageStatus.AWAITING_REVIEW.value
    assert sr["finished_at"] is not None

    art_row = db.query_one(
        "SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
        (run_id,),
    )
    assert art_row is not None
    assert int(art_row["active_version"]) == 1

    parents = store.trace_upstream(art_row["id"], 1)
    s0_art = db.query_one(
        "SELECT * FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
        (run_id,),
    )
    assert s0_art is not None
    assert any(p.parent_id == s0_art["id"] for p in parents)


def test_upstream_guard_fails_when_upstream_not_approved(
    orchestrator: PipelineOrchestrator,
    project_id: str,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")
    orchestrator.run_stage(run_id, "S1")

    # S1 is currently awaiting_review (not approved). Running S2 must fail.
    with pytest.raises(IllegalTransitionError) as exc_info:
        orchestrator.run_stage(run_id, "S2")
    assert "upstream not approved or stale" in str(exc_info.value)


def test_create_run_with_auto_advance_executes_s0_and_pauses_at_s1(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=True)

    sr_repo = StageRunRepo(db)
    s0_sr = sr_repo.get_latest(run_id, "S0")
    assert s0_sr is not None
    assert s0_sr["status"] == StageStatus.APPROVED.value

    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    assert s1_sr["status"] == StageStatus.AWAITING_REVIEW.value

    s2_sr = sr_repo.get_latest(run_id, "S2")
    assert s2_sr is None


def test_approving_s1_triggers_advance_run_which_runs_s2_and_pauses(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    review_svc: ReviewService,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=True)

    sr_repo = StageRunRepo(db)
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    assert s1_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Approve S1
    review_svc.approve(s1_sr["id"], note="approved S1")
    assert sr_repo.get(s1_sr["id"])["status"] == StageStatus.APPROVED.value

    # Now advance run
    executed = orchestrator.advance_run(run_id)
    assert executed == ["S2"]

    s2_sr = sr_repo.get_latest(run_id, "S2")
    assert s2_sr is not None
    assert s2_sr["status"] == StageStatus.AWAITING_REVIEW.value

    s3_sr = sr_repo.get_latest(run_id, "S3")
    assert s3_sr is None


def test_rerun_from_cascades_stale_and_auto_advances(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    review_svc: ReviewService,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=True)

    sr_repo = StageRunRepo(db)
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    review_svc.approve(s1_sr["id"])

    orchestrator.advance_run(run_id)
    s2_sr = sr_repo.get_latest(run_id, "S2")
    assert s2_sr is not None
    review_svc.approve(s2_sr["id"])

    orchestrator.advance_run(run_id)
    s3_sr = sr_repo.get_latest(run_id, "S3")
    assert s3_sr is not None
    assert s3_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Rerun from S1
    orchestrator.rerun_from(run_id, "S1", actor="alice")

    # Downstream S2 should be marked stale
    s2_latest = sr_repo.get_latest(run_id, "S2")
    assert s2_latest is not None
    assert s2_latest["status"] == StageStatus.STALE.value

    # S1 should have attempt 2, which ran and stopped at awaiting_review
    s1_latest = sr_repo.get_latest(run_id, "S1")
    assert s1_latest is not None
    assert s1_latest["attempt"] == 2
    assert s1_latest["status"] == StageStatus.AWAITING_REVIEW.value


def test_run_stage_fails_if_upstream_is_stale(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    review_svc: ReviewService,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=True)

    sr_repo = StageRunRepo(db)
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    review_svc.approve(s1_sr["id"])

    # Mark S1 artifact as stale manually
    art_row = db.query_one(
        "SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S1'",
        (run_id,),
    )
    assert art_row is not None
    store.mark_stale(art_row["id"], stale=True)

    with pytest.raises(IllegalTransitionError) as exc_info:
        orchestrator.run_stage(run_id, "S2")
    assert "upstream not approved or stale" in str(exc_info.value)


def test_advance_run_completes_when_all_stages_approved(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    review_svc: ReviewService,
    tmp_path: Path,
) -> None:
    from app.stages.builtins import BUILTIN_STAGES, _make_placeholder_runner
    from app.stages.models import AssetBundle, SegmentTiming, ShotSelection, Storyboard, VoiceoverTrack

    def _stub_s4_runner(ctx: StageContext) -> StageResult:
        sb = Storyboard.model_validate(ctx.read_upstream_json("S3", "storyboard"))
        media_dir = tmp_path / "stub_s4"
        media_dir.mkdir(parents=True, exist_ok=True)
        vo_path = media_dir / "vo.wav"
        vo_path.write_bytes(b"FAKE_WAV")
        shot_path = media_dir / "shot.mp4"
        shot_path.write_bytes(b"FAKE_MP4")
        bundle = AssetBundle(
            voiceover=VoiceoverTrack(
                script_version_ref=1,
                voice="mock",
                speed=1.0,
                provider="mock",
                blob_sha="a" * 64,
                audio_path=str(vo_path),
                duration_s=3.0,
                segment_timings=[
                    SegmentTiming(
                        segment_idx=0,
                        text="stub",
                        start_s=0.0,
                        end_s=3.0,
                        duration_s=3.0,
                        audio_path=str(vo_path),
                    )
                ],
            ),
            selections={
                shot.id: ShotSelection(
                    shot_id=shot.id,
                    resolved_source_type=shot.source_type,
                    blob_sha="b" * 64,
                    media_path=str(shot_path),
                    duration_s=shot.duration_s,
                )
                for shot in sb.shots
            },
        )
        return StageResult(output_payloads={"asset_bundle": bundle.model_dump(mode="json")})

    for stage_def in BUILTIN_STAGES:
        if stage_def.key == "S4":
            StageRegistry.register(
                StageDef(
                    key=stage_def.key,
                    order=stage_def.order,
                    name=stage_def.name,
                    gate_required=stage_def.gate_required,
                    optional=stage_def.optional,
                    input_keys=stage_def.input_keys,
                    output_slots=stage_def.output_slots,
                    runner=_stub_s4_runner,
                )
            )
        elif stage_def.key in ("S5", "S6", "S7", "S8"):
            StageRegistry.register(
                StageDef(
                    key=stage_def.key,
                    order=stage_def.order,
                    name=stage_def.name,
                    gate_required=stage_def.gate_required,
                    optional=stage_def.optional,
                    input_keys=stage_def.input_keys,
                    output_slots=stage_def.output_slots,
                    runner=_make_placeholder_runner(stage_def.key, stage_def.output_slots),
                )
            )

    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=True)
    sr_repo = StageRunRepo(db)

    stages = StageRegistry.list_pipeline()
    for stage in stages:
        sr = sr_repo.get_latest(run_id, stage.key)
        if sr is not None and sr["status"] == StageStatus.AWAITING_REVIEW.value:
            review_svc.approve(sr["id"])
            orchestrator.advance_run(run_id)

    run = RunRepo(db).get(run_id)
    assert run["status"] == RunStatus.COMPLETED.value

    events = EventRepo(db).list_for_run(run_id)
    completed_events = [e for e in events if e["type"] == EventType.RUN_COMPLETED]
    assert len(completed_events) == 1


def test_stage_execution_failure_sets_status_failed(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
) -> None:
    def broken_runner(ctx: StageContext) -> StageResult:
        raise RuntimeError("simulated model provider explosion")

    StageRegistry.register(
        StageDef(
            key="S1",
            order=1,
            name="Broken Stage",
            gate_required=True,
            optional=False,
            input_keys=["S0"],
            output_slots=["creative_angles"],
            runner=broken_runner,
        )
    )

    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    with pytest.raises(RuntimeError) as exc_info:
        orchestrator.run_stage(run_id, "S1")
    assert "simulated model provider explosion" in str(exc_info.value)

    sr = StageRunRepo(db).get_latest(run_id, "S1")
    assert sr is not None
    assert sr["status"] == StageStatus.FAILED.value
    assert "simulated model provider explosion" in (sr["error"] or "")


def test_run_stage_with_nonexistent_run_id_raises_not_found(
    orchestrator: PipelineOrchestrator,
) -> None:
    with pytest.raises(NotFoundError):
        orchestrator.run_stage("run_nonexistent", "S0")


def test_run_stage_on_stale_stage_creates_next_attempt(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    review_svc: ReviewService,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")
    s1_id = orchestrator.run_stage(run_id, "S1")
    review_svc.approve(s1_id)
    orchestrator.run_stage(run_id, "S2")

    # Mark S2 stale via rerun_from S1
    orchestrator.rerun_from(run_id, "S1", actor="test")

    sr_repo = StageRunRepo(db)
    s2_stale = sr_repo.get_latest(run_id, "S2")
    assert s2_stale is not None
    assert s2_stale["status"] == StageStatus.STALE.value
    assert s2_stale["attempt"] == 1

    # Run and approve attempt 2 of S1
    orchestrator.run_stage(run_id, "S1")
    s1_attempt2 = sr_repo.get_latest(run_id, "S1")
    assert s1_attempt2 is not None
    assert s1_attempt2["attempt"] == 2
    assert s1_attempt2["status"] == StageStatus.AWAITING_REVIEW.value
    review_svc.approve(s1_attempt2["id"])

    # Now run S2 manually
    s2_new_id = orchestrator.run_stage(run_id, "S2")
    s2_latest = sr_repo.get_latest(run_id, "S2")
    assert s2_latest is not None
    assert s2_latest["attempt"] == 2
    assert s2_latest["id"] == s2_new_id
    # Attempt 1 should still be preserved as stale
    s2_attempt1 = sr_repo.get(s2_stale["id"])
    assert s2_attempt1["status"] == StageStatus.STALE.value
    assert s2_attempt1["attempt"] == 1


def test_post_runner_persistence_failure_marks_stage_failed(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    # Mock add_json_version to raise an error during post-runner persistence
    from unittest.mock import patch

    with patch.object(store, "add_json_version", side_effect=RuntimeError("disk write failed")):
        with pytest.raises(RuntimeError, match="disk write failed"):
            orchestrator.run_stage(run_id, "S1")

    sr = StageRunRepo(db).get_latest(run_id, "S1")
    assert sr is not None
    assert sr["status"] == StageStatus.FAILED.value
    assert "disk write failed" in (sr["error"] or "")


def test_create_run_preserves_user_brief(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    user_brief = {
        "product_name": "FlowNote",
        "target_audience": "college students",
        "selling_points": ["voice transcription", "mind map summary"],
        "duration_target_s": 30,
    }
    run_id = orchestrator.create_run(project_id, user_brief, auto_advance=True)

    art_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
        (run_id,),
    )
    assert art_row is not None
    assert art_row["active_version"] in (1, 2)

    stored_brief = store.read_json(art_row["id"], 1)
    assert stored_brief == user_brief
    assert "status" not in stored_brief or stored_brief.get("product_name") == "FlowNote"


def test_failed_stage_retry_creates_next_attempt(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
    store: ArtifactStore,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)
    orchestrator.run_stage(run_id, "S0")

    from unittest.mock import patch

    with patch.object(store, "add_json_version", side_effect=RuntimeError("temporary outage")):
        with pytest.raises(RuntimeError):
            orchestrator.run_stage(run_id, "S1")

    sr_repo = StageRunRepo(db)
    attempt1 = sr_repo.get_latest(run_id, "S1")
    assert attempt1 is not None
    assert attempt1["status"] == StageStatus.FAILED.value
    assert attempt1["attempt"] == 1

    # Retry the failed stage via run_stage
    s1_new_id = orchestrator.run_stage(run_id, "S1")
    attempt2 = sr_repo.get_latest(run_id, "S1")
    assert attempt2 is not None
    assert attempt2["attempt"] == 2
    assert attempt2["id"] == s1_new_id
    assert attempt2["status"] == StageStatus.AWAITING_REVIEW.value


def test_illegal_transition_records_event(
    orchestrator: PipelineOrchestrator,
    project_id: str,
    db: Database,
) -> None:
    brief = {"product_name": "FlowNote"}
    run_id = orchestrator.create_run(project_id, brief, auto_advance=False)

    # Trying to run S2 directly before S0 or S1 are approved
    with pytest.raises(IllegalTransitionError):
        orchestrator.run_stage(run_id, "S2")

    events = EventRepo(db).list_for_run(run_id)
    illegal_events = [e for e in events if e["type"] == EventType.ILLEGAL_TRANSITION]
    assert len(illegal_events) >= 1
    payload = json.loads(illegal_events[0]["payload"])
    assert "current" in payload
    assert "target" in payload

