from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.core.config import Settings
from app.core.errors import IllegalTransitionError, NotFoundError
from app.core.events import EventType
from app.core.state_machine import RejectReasonCode, StageStatus
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewResult, ReviewService
from app.stages.models import QCCheckResult, QCReport
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ReviewRepo, RunRepo, StageRunRepo


@pytest.fixture()
def review_svc(db: Database, store: ArtifactStore) -> ReviewService:
    lineage = LineageService(db, store)
    return ReviewService(db=db, artifact_store=store, lineage=lineage, actor="reviewer_alice")


def test_approve_success(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    event_repo = EventRepo(db)

    art_id = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art_id, {"angles": ["angle 1"]}, "system", "test")

    sr_id = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr_id, StageStatus.AWAITING_REVIEW.value)

    res = review_svc.approve(sr_id, note="all good")
    assert isinstance(res, ReviewResult)
    assert res.success is True
    assert res.stage_run_id == sr_id
    assert res.new_status == StageStatus.APPROVED
    assert res.new_version is None
    assert res.new_stage_run_id is None

    sr = sr_repo.get(sr_id)
    assert sr["status"] == StageStatus.APPROVED.value
    assert sr["finished_at"] is not None

    reviews = review_repo.list_for_stage_run(sr_id)
    assert len(reviews) == 1
    rev = reviews[0]
    assert rev["action"] == "approve"
    assert rev["actor"] == "reviewer_alice"
    assert rev["note"] == "all good"

    events = event_repo.list_for_run(run_id)
    app_events = [e for e in events if e["type"] == EventType.STAGE_APPROVED]
    assert len(app_events) == 1
    assert app_events[0]["stage_run_id"] == sr_id
    assert app_events[0]["actor"] == "reviewer_alice"


def test_approve_fails_without_active_version(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)

    # Case A: artifact exists but active_version is 0 (no version added)
    store.create_artifact(run_id, "S1", "creative_angles", "creative")
    sr_id = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr_id, StageStatus.AWAITING_REVIEW.value)

    with pytest.raises(IllegalTransitionError) as exc_info:
        review_svc.approve(sr_id)
    assert "active version" in str(exc_info.value)
    assert sr_repo.get(sr_id)["status"] == StageStatus.AWAITING_REVIEW.value

    # Case B: no artifact exists for stage
    sr2_id = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2_id, StageStatus.AWAITING_REVIEW.value)
    with pytest.raises(IllegalTransitionError) as exc_info:
        review_svc.approve(sr2_id)
    assert "active version" in str(exc_info.value)


def test_approve_fails_on_illegal_status(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    art_id = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art_id, {"angles": ["angle 1"]}, "system", "test")

    sr_id = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr_id, StageStatus.RUNNING.value)

    with pytest.raises(IllegalTransitionError):
        review_svc.approve(sr_id)


def test_reject_success(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    event_repo = EventRepo(db)

    # Setup S1 (approved) -> S2 (awaiting_review) -> S3 (awaiting_review)
    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    ref1 = store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value, finished=True)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    ref2 = store.add_json_version(
        art2, {"script": "v1"}, "system", "test", parents=[ParentRef("artifact", art1, ref1.version)]
    )
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    art3 = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    store.add_json_version(
        art3, {"story": "v1"}, "system", "test", parents=[ParentRef("artifact", art2, ref2.version)]
    )
    sr3 = sr_repo.create(run_id, "S3", 1)
    sr_repo.update_status(sr3, StageStatus.AWAITING_REVIEW.value)

    # Reject S2, rollback to S1
    res = review_svc.reject(
        stage_run_id=sr2,
        rollback_to="S1",
        reason_code=RejectReasonCode.FACT_ERROR,
        reason_text="Brand facts incorrect in angle",
    )

    assert res.success is True
    assert res.stage_run_id == sr2
    assert res.new_status == StageStatus.REJECTED

    # S2 current attempt should be rejected with error and finished_at
    row_sr2 = sr_repo.get(sr2)
    assert row_sr2["status"] == StageStatus.REJECTED.value
    assert row_sr2["error"] == "Brand facts incorrect in angle"
    assert row_sr2["finished_at"] is not None

    # S1 should have attempt 2 created in pending status
    latest_s1 = sr_repo.get_latest(run_id, "S1")
    assert latest_s1 is not None
    assert latest_s1["attempt"] == 2
    assert latest_s1["status"] == StageStatus.PENDING.value
    assert latest_s1["feedback_text"] == "Brand facts incorrect in angle"
    assert res.new_stage_run_id == latest_s1["id"]

    # Downstream S3 should be cascaded to stale
    row_sr3 = sr_repo.get(sr3)
    assert row_sr3["status"] == StageStatus.STALE.value
    assert store.get_artifact(art3)["is_stale"] == 1

    # Review table has reject record
    reviews = review_repo.list_for_stage_run(sr2)
    assert len(reviews) == 1
    rev = reviews[0]
    assert rev["action"] == "reject"
    assert rev["rollback_to"] == "S1"
    assert rev["reason_code"] == RejectReasonCode.FACT_ERROR.value
    assert rev["reason_text"] == "Brand facts incorrect in angle"
    assert rev["actor"] == "reviewer_alice"

    # Event table has STAGE_REJECTED
    events = event_repo.list_for_run(run_id)
    rej_events = [e for e in events if e["type"] == EventType.STAGE_REJECTED]
    assert len(rej_events) == 1
    assert rej_events[0]["stage_run_id"] == sr2


def test_reject_invalid_rollback_target(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    # Cannot rollback to the same stage (order == order)
    with pytest.raises(IllegalTransitionError) as exc_info:
        review_svc.reject(
            stage_run_id=sr1,
            rollback_to="S1",
            reason_code=RejectReasonCode.CREATIVE_WEAK,
            reason_text="Same stage should use regenerate",
        )
    assert ">=" in str(exc_info.value)

    # Cannot rollback downstream (S1 -> S2)
    with pytest.raises(IllegalTransitionError) as exc_info:
        review_svc.reject(
            stage_run_id=sr1,
            rollback_to="S2",
            reason_code=RejectReasonCode.CREATIVE_WEAK,
            reason_text="Try next stage?",
        )
    assert ">=" in str(exc_info.value)

    # Cannot rollback to unknown stage
    with pytest.raises(IllegalTransitionError) as exc_info:
        review_svc.reject(
            stage_run_id=sr1,
            rollback_to="S999",
            reason_code=RejectReasonCode.CREATIVE_WEAK,
            reason_text="Unknown",
        )


def test_edit_from_awaiting_review(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    event_repo = EventRepo(db)

    # Setup S1 (awaiting_review) -> S2 (awaiting_review)
    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    ref1 = store.add_json_version(art1, {"angles": ["original"]}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        art2, {"script": "v1"}, "system", "test", parents=[ParentRef("artifact", art1, ref1.version)]
    )
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    new_file = tmp_path / "edited.json"
    new_file.write_text(json.dumps({"angles": ["manually fixed angle"]}), encoding="utf-8")

    res = review_svc.edit(
        stage_run_id=sr1,
        slot="creative_angles",
        new_payload_path=new_file,
        note="Polished hook",
    )

    assert res.success is True
    assert res.stage_run_id == sr1
    assert res.new_status == StageStatus.AWAITING_REVIEW
    assert res.new_version == 2

    # Artifact should have active_version 2
    art_row = store.get_artifact(art1)
    assert art_row["active_version"] == 2
    assert store.read_json(art1, 2) == {"angles": ["manually fixed angle"]}

    # S2 downstream should be marked stale (both stage_run and artifact)
    assert sr_repo.get(sr2)["status"] == StageStatus.STALE.value
    assert art_row["is_stale"] == 0
    assert store.get_artifact(art2)["is_stale"] == 1

    # Review record
    reviews = review_repo.list_for_stage_run(sr1)
    assert len(reviews) == 1
    rev = reviews[0]
    assert rev["action"] == "edit"
    assert rev["before_ref"] == "v1"
    assert rev["after_ref"] == "v2"
    assert rev["artifact_id"] == art1
    assert rev["artifact_version"] == 2
    assert rev["note"] == "Polished hook"

    # Event record
    events = event_repo.list_for_run(run_id)
    edit_events = [e for e in events if e["type"] == EventType.STAGE_EDITED]
    assert len(edit_events) == 1
    assert edit_events[0]["stage_run_id"] == sr1


def test_edit_preserves_upstream_lineage(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    sr_repo = StageRunRepo(db)

    # S0 -> S1
    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"title": "brief v1"}, "system", "test")

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(
        art1,
        {"angles": ["original"]},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    new_file = tmp_path / "edited.json"
    new_file.write_text(json.dumps({"angles": ["updated"]}), encoding="utf-8")

    res = review_svc.edit(sr1, "creative_angles", new_file, note="preserve lineage")
    assert res.new_version == 2

    # Check that lineage_edge contains art1 v2 with parent art0 v1
    edges = db.query(
        "SELECT * FROM lineage_edge WHERE child_artifact_id = ? AND child_version = ?",
        (art1, 2),
    )
    assert len(edges) == 1
    assert edges[0]["parent_type"] == "artifact"
    assert edges[0]["parent_id"] == art0
    assert edges[0]["parent_version"] == ref0.version


def test_edit_from_approved(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    sr_repo = StageRunRepo(db)

    # Setup S1 (approved)
    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angles": ["original"]}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value, finished=True)

    new_file = tmp_path / "edited.json"
    new_file.write_text(json.dumps({"angles": ["revised after approve"]}), encoding="utf-8")

    res = review_svc.edit(
        stage_run_id=sr1,
        slot="creative_angles",
        new_payload_path=new_file,
        note="Customer changed mind",
    )

    assert res.success is True
    assert res.new_status == StageStatus.AWAITING_REVIEW
    assert res.new_version == 2

    # S1 must be set back to awaiting_review
    assert sr_repo.get(sr1)["status"] == StageStatus.AWAITING_REVIEW.value


def test_edit_error_conditions(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    sr_repo = StageRunRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angles": ["original"]}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.RUNNING.value)

    valid_file = tmp_path / "valid.json"
    valid_file.write_text("{}", encoding="utf-8")

    # Cannot edit when status is running
    with pytest.raises(IllegalTransitionError):
        review_svc.edit(sr1, "creative_angles", valid_file)

    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    # Missing file
    missing_file = tmp_path / "nonexistent.json"
    with pytest.raises(NotFoundError):
        review_svc.edit(sr1, "creative_angles", missing_file)

    # Unknown slot
    with pytest.raises(NotFoundError):
        review_svc.edit(sr1, "unknown_slot", valid_file)


def test_regenerate_success(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    event_repo = EventRepo(db)

    # S1 (approved) -> S2 (awaiting_review) -> S3 (awaiting_review)
    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    ref1 = store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value, finished=True)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    ref2 = store.add_json_version(
        art2, {"script": "draft 1"}, "system", "test", parents=[ParentRef("artifact", art1, ref1.version)]
    )
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    art3 = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    store.add_json_version(
        art3, {"story": "draft 1"}, "system", "test", parents=[ParentRef("artifact", art2, ref2.version)]
    )
    sr3 = sr_repo.create(run_id, "S3", 1)
    sr_repo.update_status(sr3, StageStatus.AWAITING_REVIEW.value)

    res = review_svc.regenerate(stage_run_id=sr2, feedback_text="Make it more exciting and dramatic")

    assert res.success is True
    assert res.stage_run_id == sr2
    assert res.new_status == StageStatus.REJECTED
    assert res.new_version is None

    # Current attempt (sr2) should be rejected with reason=regenerate_requested
    row_sr2 = sr_repo.get(sr2)
    assert row_sr2["status"] == StageStatus.REJECTED.value
    assert row_sr2["error"] == "Make it more exciting and dramatic"
    assert row_sr2["finished_at"] is not None

    # Next attempt of S2 created in pending status
    latest_s2 = sr_repo.get_latest(run_id, "S2")
    assert latest_s2 is not None
    assert latest_s2["attempt"] == 2
    assert latest_s2["status"] == StageStatus.PENDING.value
    assert latest_s2["feedback_text"] == "Make it more exciting and dramatic"
    assert res.new_stage_run_id == latest_s2["id"]

    # Downstream S3 should be cascaded to stale
    row_sr3 = sr_repo.get(sr3)
    assert row_sr3["status"] == StageStatus.STALE.value

    # Review record
    reviews = review_repo.list_for_stage_run(sr2)
    assert len(reviews) == 1
    rev = reviews[0]
    assert rev["action"] == "regenerate"
    assert rev["reason_code"] == RejectReasonCode.REGENERATE_REQUESTED.value
    assert rev["reason_text"] == "Make it more exciting and dramatic"

    # Event record
    events = event_repo.list_for_run(run_id)
    regen_events = [e for e in events if e["type"] == EventType.STAGE_REGENERATE_REQUESTED]
    assert len(regen_events) == 1
    assert regen_events[0]["stage_run_id"] == sr2


def test_regenerate_fails_on_illegal_status(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value, finished=True)

    with pytest.raises(IllegalTransitionError):
        review_svc.regenerate(sr1, feedback_text="Regenerate already approved stage")


def test_reject_rollback_on_failure(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    event_repo = EventRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value, finished=True)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(art2, {"script": "v1"}, "system", "test")
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    # Fail during create_next_attempt
    with patch.object(sr_repo, "create_next_attempt", side_effect=RuntimeError("injected failure")):
        review_svc._sr_repo = sr_repo
        with pytest.raises(RuntimeError, match="injected failure"):
            review_svc.reject(sr2, rollback_to="S1", reason_code=RejectReasonCode.FACT_ERROR, reason_text="bad")

    # sr2 should NOT be rejected (remains awaiting_review)
    assert sr_repo.get(sr2)["status"] == StageStatus.AWAITING_REVIEW.value
    # No review record created
    assert len(review_repo.list_for_stage_run(sr2)) == 0
    # No STAGE_REJECTED event
    events = event_repo.list_for_run(run_id)
    assert not any(e["type"] == EventType.STAGE_REJECTED for e in events)
    # S1 has no attempt 2
    assert sr_repo.get_latest(run_id, "S1")["attempt"] == 1


def test_edit_rollback_on_failure(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angles": ["original"]}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    new_file = tmp_path / "edit.json"
    new_file.write_text(json.dumps({"angles": ["new"]}), encoding="utf-8")

    # Fail during event_recorder.record
    with patch.object(review_svc._event_recorder, "record", side_effect=RuntimeError("event record failure")):
        with pytest.raises(RuntimeError, match="event record failure"):
            review_svc.edit(sr1, "creative_angles", new_file, note="boom")

    # DB state rolled back: active_version is still 1
    art_row = store.get_artifact(art1)
    assert art_row["active_version"] == 1
    # Version 2 was not committed in artifact_version table
    versions = store.list_versions(art1)
    assert len(versions) == 1
    # No review record created
    assert len(review_repo.list_for_stage_run(sr1)) == 0


def test_regenerate_rollback_on_failure(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)

    art1 = store.create_artifact(run_id, "S1", "creative_angles", "creative")
    store.add_json_version(art1, {"angle": 1}, "system", "test")
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.AWAITING_REVIEW.value)

    # Fail during cascade_stale
    with patch.object(review_svc._lineage, "cascade_stale", side_effect=RuntimeError("cascade failure")):
        with pytest.raises(RuntimeError, match="cascade failure"):
            review_svc.regenerate(sr1, feedback_text="retry please")

    # sr1 status remains awaiting_review
    assert sr_repo.get(sr1)["status"] == StageStatus.AWAITING_REVIEW.value
    # No attempt 2 created
    assert sr_repo.get_latest(run_id, "S1")["attempt"] == 1
    # No review record
    assert len(review_repo.list_for_stage_run(sr1)) == 0


def test_approve_s6_fail_requires_force(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    art_id = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    report = QCReport(
        video_path="/tmp/final.mp4",
        video_blob_sha="a" * 64,
        checks=[QCCheckResult(check_id="specs", category="specs", status="fail", message="bad resolution")],
    )
    store.add_json_version(art_id, report.model_dump(mode="json"), "agent", "S6")
    sr_id = sr_repo.create(run_id, "S6", attempt=1, output_artifact_ids=[art_id])
    sr_repo.update_status(sr_id, StageStatus.AWAITING_REVIEW.value)

    with pytest.raises(IllegalTransitionError, match="force"):
        review_svc.approve(sr_id, note="try without force")

    res = review_svc.approve(sr_id, note="override allowed", force=True)
    assert res.new_status == StageStatus.APPROVED
    ev = db.query_one(
        "SELECT * FROM event WHERE stage_run_id=? AND type=?",
        (sr_id, EventType.QC_FORCE_APPROVED),
    )
    assert ev is not None


def test_approve_s6_warn_succeeds_without_force_event(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    art_id = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    report = QCReport(
        video_path="/tmp/final.mp4",
        video_blob_sha="b" * 64,
        checks=[QCCheckResult(check_id="subtitle", category="subtitle", status="warn", message="minor timing")],
    )
    store.add_json_version(art_id, report.model_dump(mode="json"), "agent", "S6")
    sr_id = sr_repo.create(run_id, "S6", attempt=1, output_artifact_ids=[art_id])
    sr_repo.update_status(sr_id, StageStatus.AWAITING_REVIEW.value)

    res = review_svc.approve(sr_id, note="warn is ok", force=True)
    assert res.new_status == StageStatus.APPROVED
    ev = db.query_one(
        "SELECT * FROM event WHERE stage_run_id=? AND type=?",
        (sr_id, EventType.QC_FORCE_APPROVED),
    )
    assert ev is None


def test_confirm_reuse_and_rollback_version_and_edit_payload(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    review_repo = ReviewRepo(db)
    s0_art = store.create_artifact(run_id, "S0", "brief", "brief")
    store.add_json_version(s0_art, {"goal": "awareness"}, "human", "owner")
    s0_sr = sr_repo.create(run_id, "S0", attempt=1, output_artifact_ids=[s0_art])
    sr_repo.update_status(s0_sr, StageStatus.APPROVED.value, finished=True)

    s1_art = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    store.add_json_version(s1_art, {"options": [{"id": "opt_1"}]}, "agent", "S1")
    s1_sr = sr_repo.create(run_id, "S1", attempt=1, output_artifact_ids=[s1_art])
    sr_repo.update_status(s1_sr, StageStatus.AWAITING_REVIEW.value)

    res_edit = review_svc.edit_payload(s1_sr, "creative_angles", {"options": [{"id": "opt_2"}]}, note="v2")
    assert res_edit.new_version == 2
    assert int(store.get_artifact(s1_art)["active_version"]) == 2

    res_rb = review_svc.rollback_version(s1_sr, "creative_angles", 1, note="back to v1")
    assert res_rb.new_version == 1
    assert res_rb.new_status == StageStatus.AWAITING_REVIEW
    assert int(store.get_artifact(s1_art)["active_version"]) == 1
    rb_reviews = [r for r in review_repo.list_for_stage_run(s1_sr) if r["action"] == "rollback"]
    assert len(rb_reviews) == 1
    assert rb_reviews[0]["before_ref"] == "v2"
    assert rb_reviews[0]["after_ref"] == "v1"

    # Simulate stale stage
    store.mark_stale(s1_art, True)
    sr_repo.update_status(s1_sr, StageStatus.STALE.value)
    res_reuse = review_svc.confirm_reuse(s1_sr, note="still valid")
    assert res_reuse.new_status == StageStatus.APPROVED
    assert int(store.get_artifact(s1_art)["is_stale"]) == 0
    reuse_reviews = [r for r in review_repo.list_for_stage_run(s1_sr) if r["action"] == "confirm_reuse"]
    assert len(reuse_reviews) == 1


def test_rollback_version_from_approved_reopens_and_cascades_stale(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    s1_art = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    store.add_json_version(s1_art, {"options": [{"id": "opt_1"}]}, "agent", "S1")
    ref2 = store.add_json_version(s1_art, {"options": [{"id": "opt_2"}]}, "human", "owner")
    s1_sr = sr_repo.create(run_id, "S1", attempt=1, output_artifact_ids=[s1_art])
    sr_repo.update_status(s1_sr, StageStatus.APPROVED.value, finished=True)

    s2_art = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        s2_art, {"script": "v1"}, "agent", "S2", parents=[ParentRef("artifact", s1_art, ref2.version)]
    )
    s2_sr = sr_repo.create(run_id, "S2", attempt=1, output_artifact_ids=[s2_art])
    sr_repo.update_status(s2_sr, StageStatus.AWAITING_REVIEW.value)

    res_rb = review_svc.rollback_version(s1_sr, "creative_angles", 1, note="reopen to v1")
    assert res_rb.new_status == StageStatus.AWAITING_REVIEW
    assert res_rb.new_version == 1
    assert sr_repo.get(s1_sr)["status"] == StageStatus.AWAITING_REVIEW.value
    assert sr_repo.get(s2_sr)["status"] == StageStatus.STALE.value
    assert store.get_artifact(s1_art)["is_stale"] == 0
    assert store.get_artifact(s2_art)["is_stale"] == 1


def test_edit_payload_and_rollback_version_mark_downstream_artifacts_stale(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)

    s1_art = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    ref_s1_v1 = store.add_json_version(s1_art, {"options": [{"id": "opt_1"}]}, "agent", "S1")
    s1_sr = sr_repo.create(run_id, "S1", attempt=1, output_artifact_ids=[s1_art])
    sr_repo.update_status(s1_sr, StageStatus.APPROVED.value, finished=True)

    s2_art = store.create_artifact(run_id, "S2", "script", "script")
    ref_s2_v1 = store.add_json_version(
        s2_art, {"script": "v1"}, "agent", "S2", parents=[ParentRef("artifact", s1_art, ref_s1_v1.version)]
    )
    s2_sr = sr_repo.create(run_id, "S2", attempt=1, output_artifact_ids=[s2_art])
    sr_repo.update_status(s2_sr, StageStatus.APPROVED.value, finished=True)

    s3_art = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    store.add_json_version(
        s3_art, {"shots": ["s1"]}, "agent", "S3", parents=[ParentRef("artifact", s2_art, ref_s2_v1.version)]
    )
    s3_sr = sr_repo.create(run_id, "S3", attempt=1, output_artifact_ids=[s3_art])
    sr_repo.update_status(s3_sr, StageStatus.AWAITING_REVIEW.value)

    # edit_payload on S1 v1 -> v2 must mark S2 & S3 artifacts stale while keeping S1 clean
    res_edit = review_svc.edit_payload(s1_sr, "creative_angles", {"options": [{"id": "opt_2"}]}, note="edit v2")
    assert res_edit.new_version == 2
    assert store.get_artifact(s1_art)["is_stale"] == 0
    assert store.get_artifact(s2_art)["is_stale"] == 1
    assert store.get_artifact(s3_art)["is_stale"] == 1
    assert sr_repo.get(s2_sr)["status"] == StageStatus.STALE.value
    assert sr_repo.get(s3_sr)["status"] == StageStatus.STALE.value

    # Re-create downstream dependency on S1 v2, then rollback_version to v1
    review_svc.approve(s1_sr, note="approve v2")
    ref_s2_v2 = store.add_json_version(
        s2_art, {"script": "v2"}, "agent", "S2", parents=[ParentRef("artifact", s1_art, 2)]
    )
    s2_sr_2 = sr_repo.create(run_id, "S2", attempt=2, output_artifact_ids=[s2_art])
    sr_repo.update_status(s2_sr_2, StageStatus.AWAITING_REVIEW.value)
    assert store.get_artifact(s2_art)["is_stale"] == 0
    assert ref_s2_v2.version == 2

    res_rb = review_svc.rollback_version(s1_sr, "creative_angles", 1, note="rollback to v1")
    assert res_rb.new_version == 1
    assert store.get_artifact(s1_art)["is_stale"] == 0
    assert store.get_artifact(s2_art)["is_stale"] == 1
    assert sr_repo.get(s2_sr_2)["status"] == StageStatus.STALE.value


def test_confirm_reuse_rejects_unready_upstream(
    db: Database, run_id: str, store: ArtifactStore, review_svc: ReviewService
) -> None:
    sr_repo = StageRunRepo(db)
    s0_art = store.create_artifact(run_id, "S0", "brief", "brief")
    store.add_json_version(s0_art, {"goal": "awareness"}, "human", "owner")
    s0_sr = sr_repo.create(run_id, "S0", attempt=1, output_artifact_ids=[s0_art])
    sr_repo.update_status(s0_sr, StageStatus.AWAITING_REVIEW.value)

    s1_art = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    store.add_json_version(s1_art, {"options": [{"id": "opt_1"}]}, "agent", "S1")
    s1_sr = sr_repo.create(run_id, "S1", attempt=1, output_artifact_ids=[s1_art])
    sr_repo.update_status(s1_sr, StageStatus.STALE.value)

    with pytest.raises(IllegalTransitionError, match="upstream"):
        review_svc.confirm_reuse(s1_sr, note="upstream not approved")

    sr_repo.update_status(s0_sr, StageStatus.APPROVED.value, finished=True)
    store.mark_stale(s0_art, True)
    with pytest.raises(IllegalTransitionError, match="stale"):
        review_svc.confirm_reuse(s1_sr, note="upstream has stale artifact")


def test_orchestrator_approve_forwards_force(
    db: Database, project_id: str, store: ArtifactStore, review_svc: ReviewService, tmp_path: Path
) -> None:
    run_id = RunRepo(db).create(project_id, auto_advance=False)
    sr_repo = StageRunRepo(db)
    art_id = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    report = QCReport(
        video_path="/tmp/final.mp4",
        video_blob_sha="c" * 64,
        checks=[QCCheckResult(check_id="specs", category="specs", status="fail", message="bad fps")],
    )
    store.add_json_version(art_id, report.model_dump(mode="json"), "agent", "S6")
    sr_id = sr_repo.create(run_id, "S6", attempt=1, output_artifact_ids=[art_id])
    sr_repo.update_status(sr_id, StageStatus.AWAITING_REVIEW.value)

    orch = PipelineOrchestrator(
        settings=Settings(),
        db=db,
        artifact_store=store,
        blobs=BlobStore(tmp_path / "blobs"),
        review=review_svc,
        lineage=LineageService(db, store),
    )

    with pytest.raises(IllegalTransitionError, match="force"):
        orch.approve(sr_id, note="blocked")

    res = orch.approve(sr_id, note="forced via orch", force=True)
    assert res.new_status == StageStatus.APPROVED
    ev = db.query_one(
        "SELECT * FROM event WHERE stage_run_id=? AND type=?",
        (sr_id, EventType.QC_FORCE_APPROVED),
    )
    assert ev is not None
