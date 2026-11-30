from __future__ import annotations

import pytest

from app.core.ids import new_trace_id
from app.core.state_machine import RejectReasonCode, RunStatus, StageStatus
from app.services.dashboard import DashboardService
from app.services.metrics import MetricsService
from app.stages.models import MetricEntry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ModelCallRepo, ProjectRepo, ReviewRepo, RunRepo, StageRunRepo


def _setup(tmp_path):
    db = Database(tmp_path / "pipeline.db")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    return db, blobs, store


def _set_stage_times(db: Database, stage_run_id: str, started_at: str, finished_at: str) -> None:
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ? WHERE id = ?",
        (started_at, finished_at, stage_run_id),
    )


def test_dashboard_empty_database(tmp_path) -> None:
    db, _, store = _setup(tmp_path)
    summary = DashboardService(db, store).get_summary()
    assert summary["most_expensive_stage"] is None
    assert summary["slowest_stage"] is None
    assert summary["most_rejected_stage"] is None
    assert summary["top_rejection_reason"] is None
    assert summary["stage_costs"] == []
    assert summary["stage_durations"] == []
    assert summary["stage_quality"] == []
    assert summary["rejection_reasons"] == []
    assert summary["qc_checks"] == []
    assert summary["runs"] == []
    assert summary["metrics_summary"] == []


def test_dashboard_summary_aggregations_and_four_questions(tmp_path) -> None:
    db, _, store = _setup(tmp_path)
    prj_repo = ProjectRepo(db)
    run_repo = RunRepo(db)
    sr_repo = StageRunRepo(db)
    mc_repo = ModelCallRepo(db)
    rev_repo = ReviewRepo(db)

    p1 = prj_repo.create("NoteFlow", "asset:product_profile:main", "asset:brand_kit:main")
    p2 = prj_repo.create("FocusTimer", "asset:product_profile:main", "asset:brand_kit:main")

    # Run 1: completed & exported
    r1 = run_repo.create(p1)
    run_repo.update_status(r1, RunStatus.COMPLETED.value)
    r1_s2_a1 = sr_repo.create(r1, "S2", attempt=1, trace_id=new_trace_id())
    sr_repo.update_status(r1_s2_a1, StageStatus.REJECTED.value, finished=True)
    _set_stage_times(db, r1_s2_a1, "2026-11-30T10:00:00+00:00", "2026-11-30T10:00:10+00:00")
    rev_repo.create(
        r1_s2_a1,
        actor="owner",
        action="reject",
        reason_code=RejectReasonCode.FACT_ERROR.value,
        reason_text="claim unsupported",
        rollback_to="S1",
    )

    r1_s2_a2 = sr_repo.create(r1, "S2", attempt=2, trace_id=new_trace_id())
    sr_repo.update_status(r1_s2_a2, StageStatus.APPROVED.value, finished=True)
    _set_stage_times(db, r1_s2_a2, "2026-11-30T10:01:00+00:00", "2026-11-30T10:01:20+00:00")
    rev_repo.create(r1_s2_a2, actor="owner", action="approve")

    r1_s5_a1 = sr_repo.create(r1, "S5", attempt=1, trace_id=new_trace_id())
    sr_repo.update_status(r1_s5_a1, StageStatus.APPROVED.value, finished=True)
    _set_stage_times(db, r1_s5_a1, "2026-11-30T10:02:00+00:00", "2026-11-30T10:03:00+00:00")  # 60s
    rev_repo.create(r1_s5_a1, actor="owner", action="approve")

    # Exported artifact for Run 1
    r1_s7 = store.create_artifact(r1, "S7", "final_video", "final_video")
    store.add_json_version(r1_s7, {"video_path": "/tmp/r1.mp4"}, created_by_type="agent", created_by="S7")

    # QC report for Run 1 (v1 failed -> v2 passed after fix, should only count v2)
    r1_qc = store.create_artifact(r1, "S6", "qc_report", "qc_report")
    store.add_json_version(
        r1_qc,
        {
            "video_path": "/tmp/r1_v1.mp4",
            "video_blob_sha": "sha1",
            "checks": [
                {"check_id": "specs", "category": "specs", "status": "fail", "message": "bad"},
                {"check_id": "subtitle_asr", "category": "subtitle", "status": "fail", "message": "bad"},
            ],
            "overall": "fail",
        },
        created_by_type="agent",
        created_by="S6",
    )
    store.add_json_version(
        r1_qc,
        {
            "video_path": "/tmp/r1_v2.mp4",
            "video_blob_sha": "sha2",
            "checks": [
                {"check_id": "specs", "category": "specs", "status": "pass", "message": "ok"},
                {"check_id": "subtitle_asr", "category": "subtitle", "status": "warn", "message": "minor lag"},
            ],
            "overall": "warn",
        },
        created_by_type="agent",
        created_by="S6",
    )

    # Model calls for Run 1
    mc_repo.create(provider="agy", model="gemini", stage_run_id=r1_s2_a1, cost_cny=1.2, cache_hit=False)
    mc_repo.create(provider="agy", model="gemini", stage_run_id=r1_s2_a2, cost_cny=0.0, cache_hit=True)
    mc_repo.create(provider="video", model="kling", stage_run_id=r1_s5_a1, cost_cny=8.5, cache_hit=False)

    # Run 2: active & unexported, S2 rejected twice (once fact_error, once script_quality), S4 approved first try
    r2 = run_repo.create(p2)
    r2_s2_a1 = sr_repo.create(r2, "S2", attempt=1, trace_id=new_trace_id())
    sr_repo.update_status(r2_s2_a1, StageStatus.REJECTED.value, finished=True)
    _set_stage_times(db, r2_s2_a1, "2026-11-30T11:00:00+00:00", "2026-11-30T11:00:15+00:00")
    rev_repo.create(
        r2_s2_a1,
        actor="owner",
        action="reject",
        reason_code=RejectReasonCode.FACT_ERROR.value,
        reason_text="wrong price",
        rollback_to="S0",
    )

    r2_s2_a2 = sr_repo.create(r2, "S2", attempt=2, trace_id=new_trace_id())
    sr_repo.update_status(r2_s2_a2, StageStatus.REJECTED.value, finished=True)
    _set_stage_times(db, r2_s2_a2, "2026-11-30T11:01:00+00:00", "2026-11-30T11:01:15+00:00")
    rev_repo.create(
        r2_s2_a2,
        actor="owner",
        action="reject",
        reason_code=RejectReasonCode.SCRIPT_QUALITY.value,
        reason_text="hook weak",
        rollback_to="S1",
    )

    r2_s4_a1 = sr_repo.create(r2, "S4", attempt=1, trace_id=new_trace_id())
    sr_repo.update_status(r2_s4_a1, StageStatus.APPROVED.value, finished=True)
    _set_stage_times(db, r2_s4_a1, "2026-11-30T11:02:00+00:00", "2026-11-30T11:02:30+00:00")
    rev_repo.create(r2_s4_a1, actor="owner", action="approve")

    # S5 artifact (unexported run) and QC report for Run 2
    r2_s5_art = store.create_artifact(r2, "S5", "composed_video", "composed_video")
    store.add_json_version(r2_s5_art, {"final_path": "/tmp/r2.mp4"}, created_by_type="agent", created_by="S5")

    r2_qc = store.create_artifact(r2, "S6", "qc_report", "qc_report")
    store.add_json_version(
        r2_qc,
        {
            "video_path": "/tmp/r2.mp4",
            "video_blob_sha": "sha3",
            "checks": [
                {"check_id": "specs", "category": "specs", "status": "pass", "message": "ok"},
                {"check_id": "subtitle_asr", "category": "subtitle", "status": "fail", "message": "missing subs"},
            ],
            "overall": "fail",
        },
        created_by_type="agent",
        created_by="S6",
    )

    mc_repo.create(provider="agy", model="gemini", stage_run_id=r2_s2_a1, cost_cny=1.8, cache_hit=False)
    mc_repo.create(provider="tts", model="edge", stage_run_id=r2_s4_a1, cost_cny=2.0, cache_hit=False)

    # Metrics for Run 1 (douyin x2, kuaishou x1) and Run 2 (douyin x1)
    metrics_svc = MetricsService(db, store)
    metrics_svc.ingest_entry(
        MetricEntry(
            run_id=r1,
            platform="douyin",
            date="2026-11-28",
            impressions=1000,
            ctr=0.04,
            completion_rate=0.20,
            conversions=10,
            spend_cny=50.0,
        )
    )
    metrics_svc.ingest_entry(
        MetricEntry(
            run_id=r1,
            platform="douyin",
            date="2026-11-29",
            impressions=2000,
            ctr=0.06,
            completion_rate=0.30,
            conversions=30,
            spend_cny=100.0,
        )
    )
    metrics_svc.ingest_entry(
        MetricEntry(
            run_id=r2,
            platform="kuaishou",
            date="2026-11-30",
            impressions=500,
            ctr=0.02,
            completion_rate=0.10,
            conversions=5,
            spend_cny=25.0,
        )
    )

    summary = DashboardService(db, store).get_summary()

    # 1. Four questions
    assert summary["most_expensive_stage"]["stage_key"] == "S5"
    assert summary["most_expensive_stage"]["total_cost_cny"] == pytest.approx(8.5)

    assert summary["slowest_stage"]["stage_key"] == "S5"
    assert summary["slowest_stage"]["avg_duration_s"] == pytest.approx(60.0, abs=0.01)

    assert summary["most_rejected_stage"]["stage_key"] == "S2"
    assert summary["most_rejected_stage"]["reject_count"] == 3

    assert summary["top_rejection_reason"]["reason_code"] == "fact_error"
    assert summary["top_rejection_reason"]["count"] == 2

    # 2. stage_costs
    costs_by_stage = {row["stage_key"]: row for row in summary["stage_costs"]}
    assert costs_by_stage["S2"]["total_cost_cny"] == pytest.approx(3.0)
    assert costs_by_stage["S2"]["call_count"] == 3
    assert costs_by_stage["S2"]["cache_hits"] == 1
    assert costs_by_stage["S4"]["total_cost_cny"] == pytest.approx(2.0)

    # 3. stage_durations
    dur_by_stage = {row["stage_key"]: row for row in summary["stage_durations"]}
    # S2 attempts: 10s, 20s, 15s, 15s -> avg 15s
    assert dur_by_stage["S2"]["avg_duration_s"] == pytest.approx(15.0, abs=0.01)
    assert dur_by_stage["S2"]["max_duration_s"] == pytest.approx(20.0, abs=0.01)

    # 4. stage_quality
    qual_by_stage = {row["stage_key"]: row for row in summary["stage_quality"]}
    assert qual_by_stage["S2"]["runs_reached"] == 2
    assert qual_by_stage["S2"]["first_pass_rate"] == pytest.approx(0.0)
    assert qual_by_stage["S2"]["reject_count"] == 3
    assert qual_by_stage["S2"]["reject_rate"] == pytest.approx(0.75)
    assert qual_by_stage["S2"]["rerun_count"] == 2

    assert qual_by_stage["S5"]["first_pass_rate"] == pytest.approx(1.0)
    assert qual_by_stage["S5"]["reject_rate"] == pytest.approx(0.0)
    assert qual_by_stage["S5"]["rerun_count"] == 0

    # 5. rejection_reasons
    reasons = {row["reason_code"]: row["count"] for row in summary["rejection_reasons"]}
    assert reasons == {"fact_error": 2, "script_quality": 1}

    # 6. qc_checks (only latest active qc_report per run: specs=2 pass, subtitle_asr=1 warn + 1 fail)
    qc_by_id = {row["check_id"]: row for row in summary["qc_checks"]}
    assert qc_by_id["specs"]["pass_count"] == 2
    assert qc_by_id["specs"]["warn_count"] == 0
    assert qc_by_id["specs"]["fail_count"] == 0
    assert qc_by_id["specs"]["fail_rate"] == pytest.approx(0.0)

    assert qc_by_id["subtitle_asr"]["pass_count"] == 0
    assert qc_by_id["subtitle_asr"]["warn_count"] == 1
    assert qc_by_id["subtitle_asr"]["fail_count"] == 1
    assert qc_by_id["subtitle_asr"]["fail_rate"] == pytest.approx(0.5)

    # 7. runs
    runs_by_id = {row["run_id"]: row for row in summary["runs"]}
    assert runs_by_id[r1]["project_name"] == "NoteFlow"
    assert runs_by_id[r1]["status"] == "completed"
    assert runs_by_id[r1]["total_cost_cny"] == pytest.approx(9.7)
    assert runs_by_id[r1]["total_duration_s"] == pytest.approx(90.0, abs=0.05)
    assert runs_by_id[r1]["exported"] is True

    assert runs_by_id[r2]["project_name"] == "FocusTimer"
    assert runs_by_id[r2]["status"] == "active"
    assert runs_by_id[r2]["total_cost_cny"] == pytest.approx(3.8)
    assert runs_by_id[r2]["total_duration_s"] == pytest.approx(60.0, abs=0.05)
    assert runs_by_id[r2]["exported"] is False

    # 8. metrics_summary
    metrics_by_key = {(row["run_id"], row["platform"]): row for row in summary["metrics_summary"]}
    m_r1 = metrics_by_key[(r1, "douyin")]
    assert m_r1["impressions"] == 3000
    assert m_r1["conversions"] == 40
    assert m_r1["spend_cny"] == pytest.approx(150.0)
    assert m_r1["avg_ctr"] == pytest.approx(0.05)
    assert m_r1["avg_completion_rate"] == pytest.approx(0.25)

    m_r2 = metrics_by_key[(r2, "kuaishou")]
    assert m_r2["impressions"] == 500
    assert m_r2["conversions"] == 5
    assert m_r2["spend_cny"] == pytest.approx(25.0)
    assert m_r2["avg_ctr"] == pytest.approx(0.02)
    assert m_r2["avg_completion_rate"] == pytest.approx(0.10)
