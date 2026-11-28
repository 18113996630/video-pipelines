from __future__ import annotations

import pytest

from app.core.errors import NotFoundError
from app.core.events import EventType
from app.core.state_machine import StageStatus
from app.services.lineage import LineageService
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.db import Database
from app.storage.repositories import EventRepo, StageRunRepo


def test_preview_stale_impact_read_only(db: Database, run_id: str, store: ArtifactStore) -> None:
    svc = LineageService(db, store)
    sr_repo = StageRunRepo(db)

    # Setup S0 -> S1 -> S2 pipeline
    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"title": "brief"}, "system", "test")

    sr0 = sr_repo.create(run_id, "S0", 1)
    sr_repo.update_status(sr0, StageStatus.APPROVED.value)

    art1 = store.create_artifact(run_id, "S1", "angles", "angles")
    ref1 = store.add_json_version(
        art1,
        {"angles": ["A"]},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )

    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        art2,
        {"script": "lines"},
        "system",
        "test",
        parents=[ParentRef("artifact", art1, ref1.version)],
    )

    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    # Call preview
    impacted = svc.preview_stale_impact(run_id, "S0")
    impacted_ids = [item.artifact_id for item in impacted]
    assert impacted_ids == [art1, art2]

    # Verify DB state is COMPLETELY UNTOUCHED (read-only)
    row_art1 = store.get_artifact(art1)
    row_art2 = store.get_artifact(art2)
    assert row_art1["is_stale"] == 0
    assert row_art2["is_stale"] == 0

    assert sr_repo.get(sr1)["status"] == StageStatus.APPROVED.value
    assert sr_repo.get(sr2)["status"] == StageStatus.AWAITING_REVIEW.value

    # Verify no events written
    events = EventRepo(db).list_for_run(run_id)
    assert len(events) == 0


def test_preview_stale_impact_not_found_or_no_artifacts(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)

    with pytest.raises(NotFoundError):
        svc.preview_stale_impact("nonexistent_run", "S0")

    assert svc.preview_stale_impact(run_id, "S0") == []


def test_cascade_stale_marks_artifacts_and_stage_runs(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)
    sr_repo = StageRunRepo(db)

    # S0 (approved) -> S1 (approved) -> S2 (awaiting_review)
    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"title": "brief"}, "system", "test")
    sr0 = sr_repo.create(run_id, "S0", 1)
    sr_repo.update_status(sr0, StageStatus.APPROVED.value)

    art1 = store.create_artifact(run_id, "S1", "angles", "angles")
    ref1 = store.add_json_version(
        art1,
        {"angles": ["A"]},
        "system",
        "test",
        parents=[ParentRef("artifact", art0, ref0.version)],
    )
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value)

    art2 = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        art2,
        {"script": "lines"},
        "system",
        "test",
        parents=[ParentRef("artifact", art1, ref1.version)],
    )
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    # Cascade stale from S0
    stale_stages = svc.cascade_stale(run_id, "S0", actor="owner")

    # S1 and S2 stage runs should have transitioned to stale
    assert set(stale_stages) == {"S1", "S2"}

    # Verify artifacts is_stale in DB
    assert store.get_artifact(art0)["is_stale"] == 0
    assert store.get_artifact(art1)["is_stale"] == 1
    assert store.get_artifact(art2)["is_stale"] == 1

    # Verify stage_run statuses in DB
    assert sr_repo.get(sr0)["status"] == StageStatus.APPROVED.value
    assert sr_repo.get(sr1)["status"] == StageStatus.STALE.value
    assert sr_repo.get(sr2)["status"] == StageStatus.STALE.value

    # Verify STALE_MARKED events
    events = EventRepo(db).list_for_run(run_id)
    stale_events = [e for e in events if e["type"] == EventType.STALE_MARKED]
    assert len(stale_events) == 2
    event_stage_runs = {e["stage_run_id"] for e in stale_events}
    assert event_stage_runs == {sr1, sr2}
    for e in stale_events:
        assert e["actor"] == "owner"


def test_cascade_stale_skips_pending_failed_rejected_skipped(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)
    sr_repo = StageRunRepo(db)

    # Create root S0
    art0 = store.create_artifact(run_id, "S0", "brief", "brief")
    ref0 = store.add_json_version(art0, {"title": "brief"}, "system", "test")
    sr0 = sr_repo.create(run_id, "S0", 1)
    sr_repo.update_status(sr0, StageStatus.APPROVED.value)

    # Create S1 through S6 with different statuses
    # S1: approved
    art1 = store.create_artifact(run_id, "S1", "slot1", "kind")
    store.add_json_version(art1, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr1 = sr_repo.create(run_id, "S1", 1)
    sr_repo.update_status(sr1, StageStatus.APPROVED.value)

    # S2: awaiting_review
    art2 = store.create_artifact(run_id, "S2", "slot2", "kind")
    store.add_json_version(art2, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr2 = sr_repo.create(run_id, "S2", 1)
    sr_repo.update_status(sr2, StageStatus.AWAITING_REVIEW.value)

    # S3: pending
    art3 = store.create_artifact(run_id, "S3", "slot3", "kind")
    store.add_json_version(art3, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr3 = sr_repo.create(run_id, "S3", 1)
    # default status is pending

    # S4: failed
    art4 = store.create_artifact(run_id, "S4", "slot4", "kind")
    store.add_json_version(art4, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr4 = sr_repo.create(run_id, "S4", 1)
    sr_repo.update_status(sr4, StageStatus.FAILED.value)

    # S5: rejected
    art5 = store.create_artifact(run_id, "S5", "slot5", "kind")
    store.add_json_version(art5, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr5 = sr_repo.create(run_id, "S5", 1)
    sr_repo.update_status(sr5, StageStatus.REJECTED.value)

    # S6: skipped
    art6 = store.create_artifact(run_id, "S6", "slot6", "kind")
    store.add_json_version(art6, {}, "system", "test", parents=[ParentRef("artifact", art0, ref0.version)])
    sr6 = sr_repo.create(run_id, "S6", 1)
    sr_repo.update_status(sr6, StageStatus.SKIPPED.value)

    # Cascade stale from S0
    marked_stages = svc.cascade_stale(run_id, "S0", actor="tester")

    # Only approved (S1) and awaiting_review (S2) should be returned
    assert set(marked_stages) == {"S1", "S2"}

    # Verify stage statuses:
    assert sr_repo.get(sr1)["status"] == StageStatus.STALE.value
    assert sr_repo.get(sr2)["status"] == StageStatus.STALE.value
    assert sr_repo.get(sr3)["status"] == StageStatus.PENDING.value
    assert sr_repo.get(sr4)["status"] == StageStatus.FAILED.value
    assert sr_repo.get(sr5)["status"] == StageStatus.REJECTED.value
    assert sr_repo.get(sr6)["status"] == StageStatus.SKIPPED.value

    # All downstream artifacts should still be marked is_stale=1
    for art in (art1, art2, art3, art4, art5, art6):
        assert store.get_artifact(art)["is_stale"] == 1


def test_cascade_stale_multiple_source_artifacts(
    db: Database, run_id: str, store: ArtifactStore
) -> None:
    svc = LineageService(db, store)
    sr_repo = StageRunRepo(db)

    # S4 has two slots: shot_clips and voiceover
    art_shots = store.create_artifact(run_id, "S4", "shot_clips", "video")
    ref_shots = store.add_json_version(art_shots, {"clips": []}, "system", "test")

    art_vo = store.create_artifact(run_id, "S4", "voiceover", "audio")
    ref_vo = store.add_json_version(art_vo, {"audio": "track"}, "system", "test")

    sr4 = sr_repo.create(run_id, "S4", 1)
    sr_repo.update_status(sr4, StageStatus.APPROVED.value)

    # S5 depends on both S4 artifacts
    art5 = store.create_artifact(run_id, "S5", "draft_video", "video")
    store.add_json_version(
        art5,
        {"draft": "video"},
        "system",
        "test",
        parents=[
            ParentRef("artifact", art_shots, ref_shots.version),
            ParentRef("artifact", art_vo, ref_vo.version),
        ],
    )
    sr5 = sr_repo.create(run_id, "S5", 1)
    sr_repo.update_status(sr5, StageStatus.APPROVED.value)

    impacted = svc.preview_stale_impact(run_id, "S4")
    assert len(impacted) == 1
    assert impacted[0].artifact_id == art5

    marked = svc.cascade_stale(run_id, "S4", actor="owner")
    assert marked == ["S5"]
    assert store.get_artifact(art5)["is_stale"] == 1
    assert sr_repo.get(sr5)["status"] == StageStatus.STALE.value
