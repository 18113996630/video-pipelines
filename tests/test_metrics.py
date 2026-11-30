from __future__ import annotations

import pytest

from app.core.errors import NotFoundError
from app.core.events import EventType
from app.core.ids import new_trace_id
from app.core.state_machine import RunStatus, StageStatus
from app.services.metrics import CsvValidationError, MetricsService
from app.stages.base import StageContext
from app.stages.models import MetricEntry, MetricsBatch
from app.stages.s8_metrics import s8_metrics_runner
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ProjectRepo, RunRepo, StageRunRepo


def _setup_store(tmp_path):
    db = Database(tmp_path / "pipeline.db")
    db.migrate()
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    return db, blobs, store


def _seed_run_with_artifacts(
    db: Database,
    store: ArtifactStore,
    *,
    project_name: str = "DemoApp",
    include_s7: bool = True,
    include_s5: bool = True,
    complete_run: bool = True,
    s8_status: str | None = None,
) -> tuple[str, dict[str, str]]:
    project_repo = ProjectRepo(db)
    existing_prj = project_repo.get_by_name(project_name)
    project_id = (
        existing_prj["id"]
        if existing_prj is not None
        else project_repo.create(project_name, "asset:product_profile:main", "asset:brand_kit:main")
    )
    run_id = RunRepo(db).create(project_id=project_id, auto_advance=True)
    sr_repo = StageRunRepo(db)
    art_ids: dict[str, str] = {}

    # S0 brief
    s0_art = store.create_artifact(run_id, "S0", "brief", "brief")
    store.add_json_version(
        s0_art,
        {
            "goal": "conversion",
            "audience_ref": "aud_commuter",
            "primary_selling_point_refs": ["sp_fast_sync", "sp_offline"],
            "duration_target_s": 30.0,
            "platform": "douyin",
            "language": "zh-CN",
        },
        created_by_type="human",
        created_by="owner",
    )
    art_ids["S0.brief"] = s0_art

    # S1 creative_angles
    s1_art = store.create_artifact(run_id, "S1", "creative_angles", "creative_angles")
    store.add_json_version(
        s1_art,
        {
            "slot": "creative_angles",
            "options": [
                {
                    "id": "opt_1",
                    "hook_type": "pain_point",
                    "narrative_structure": "problem-solution",
                    "target_emotion": "relief",
                    "selling_point_refs": ["sp_fast_sync"],
                    "scene_ref": "scene_subway",
                },
                {
                    "id": "opt_2",
                    "hook_type": "curiosity",
                    "narrative_structure": "mystery-reveal",
                    "target_emotion": "curiosity",
                    "selling_point_refs": ["sp_offline"],
                    "scene_ref": "scene_cafe",
                },
            ],
            "selected_option_ids": ["opt_2"],
        },
        created_by_type="agent",
        created_by="S1",
    )
    art_ids["S1.creative_angles"] = s1_art

    # S2 script
    s2_art = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(
        s2_art,
        {
            "hook": {"lines": ["还在手动整理笔记？"], "subtitle": "还在手动整理笔记？", "duration_s": 2.5},
            "segments": [
                {
                    "idx": 0,
                    "lines": ["离线也能秒记"],
                    "subtitle": "离线也能秒记",
                    "duration_s": 10.0,
                    "selling_point_ref": "sp_offline",
                },
                {
                    "idx": 1,
                    "lines": ["多端同步零延迟"],
                    "subtitle": "多端同步零延迟",
                    "duration_s": 12.5,
                    "selling_point_ref": "sp_fast_sync",
                },
            ],
            "cta": {"lines": ["立即下载体验"], "subtitle": "立即下载体验", "duration_s": 5.0},
            "total_duration_s": 30.0,
        },
        created_by_type="agent",
        created_by="S2",
    )
    art_ids["S2.script"] = s2_art

    if include_s5:
        s5_art = store.create_artifact(run_id, "S5", "composed_video", "composed_video")
        store.add_json_version(
            s5_art,
            {"final_path": "/tmp/composed.mp4", "final_blob_sha": "abc"},
            created_by_type="agent",
            created_by="S5",
        )
        art_ids["S5.composed_video"] = s5_art

    if include_s7:
        s7_video = store.create_artifact(run_id, "S7", "final_video", "final_video")
        store.add_json_version(
            s7_video,
            {"video_path": "/tmp/final.mp4", "video_blob_sha": "def"},
            created_by_type="agent",
            created_by="S7",
        )
        s7_manifest = store.create_artifact(run_id, "S7", "manifest", "manifest")
        store.add_json_version(
            s7_manifest,
            {"run_id": run_id, "platform": "douyin"},
            created_by_type="agent",
            created_by="S7",
        )
        art_ids["S7.final_video"] = s7_video
        art_ids["S7.manifest"] = s7_manifest

    if s8_status is not None:
        s8_sr = sr_repo.create(run_id, "S8", attempt=1, trace_id=new_trace_id())
        sr_repo.update_status(s8_sr, s8_status, finished=True)
        if s8_status in (StageStatus.APPROVED.value, StageStatus.SKIPPED.value):
            s8_art = store.create_artifact(run_id, "S8", "metrics_data", "metrics_data")
            store.add_json_version(
                s8_art,
                {"total_records": 0, "records": []},
                created_by_type="agent",
                created_by="S8",
                stage_run_id=s8_sr,
            )
            art_ids["S8.metrics_data"] = s8_art

    if complete_run:
        RunRepo(db).update_status(run_id, RunStatus.COMPLETED.value)

    return run_id, art_ids


def test_ingest_entry_populates_video_variables_artifact_and_event(tmp_path) -> None:
    db, _, store = _setup_store(tmp_path)
    run_id, art_ids = _seed_run_with_artifacts(
        db, store, include_s7=True, complete_run=True, s8_status=StageStatus.APPROVED.value
    )
    svc = MetricsService(db, store, actor="analyst")

    entry = MetricEntry(
        run_id=run_id,
        platform="douyin",
        date="2026-11-30",
        impressions=12000,
        play_3s_rate=0.42,
        completion_rate=0.18,
        ctr=0.035,
        conversions=45,
        spend_cny=320.5,
    )
    record_id = svc.ingest_entry(entry)
    assert record_id.startswith("met_")

    rows = svc.list_records(run_id=run_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == record_id
    assert row["video_artifact_id"] == art_ids["S7.final_video"]
    assert row["video_version"] == 1
    assert row["impressions"] == 12000
    assert row["ctr"] == pytest.approx(0.035)
    assert row["variables_snapshot"]["hook_type"] == "curiosity"
    assert row["variables_snapshot"]["audience_ref"] == "aud_commuter"
    assert row["variables_snapshot"]["scene_ref"] == "scene_cafe"
    assert row["variables_snapshot"]["selling_point_refs"] == ["sp_offline"]
    assert row["variables_snapshot"]["platform"] == "douyin"
    assert row["variables_snapshot"]["goal"] == "conversion"

    # Appended a new immutable version to S8 metrics_data (v1 -> v2) with lineage to S7
    s8_art_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S8' AND slot = 'metrics_data'",
        (run_id,),
    )
    assert s8_art_row is not None
    assert int(s8_art_row["active_version"]) == 2
    batch = MetricsBatch.model_validate(store.read_json(s8_art_row["id"], 2))
    assert batch.total_records == 1
    assert batch.records[0].id == record_id

    parents = store.trace_upstream(s8_art_row["id"], 2)
    parent_ids = {(p.parent_type, p.parent_id, p.parent_version) for p in parents}
    assert ("artifact", art_ids["S7.final_video"], 1) in parent_ids
    assert ("artifact", art_ids["S7.manifest"], 1) in parent_ids

    events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.METRIC_INGEST]
    assert len(events) == 1
    assert events[0]["actor"] == "analyst"


def test_ingest_entry_falls_back_to_s5_and_creates_s8_artifact_when_skipped(tmp_path) -> None:
    db, _, store = _setup_store(tmp_path)
    run_id, art_ids = _seed_run_with_artifacts(
        db, store, include_s7=False, include_s5=True, complete_run=True, s8_status=None
    )
    svc = MetricsService(db, store)

    record_id = svc.ingest_entry(
        MetricEntry(
            run_id=run_id,
            platform="kuaishou",
            date="2026-11-29",
            impressions=500,
        )
    )
    rows = svc.list_records(run_id=run_id)
    assert len(rows) == 1
    assert rows[0]["id"] == record_id
    assert rows[0]["video_artifact_id"] == art_ids["S5.composed_video"]
    assert rows[0]["video_version"] == 1

    s8_art_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S8' AND slot = 'metrics_data'",
        (run_id,),
    )
    assert s8_art_row is not None
    assert int(s8_art_row["active_version"]) == 1


def test_ingest_entry_unknown_run_raises_not_found(tmp_path) -> None:
    db, _, store = _setup_store(tmp_path)
    svc = MetricsService(db, store)
    with pytest.raises(NotFoundError, match="run not found"):
        svc.ingest_entry(MetricEntry(run_id="run_missing", platform="douyin", date="2026-11-30"))


def test_import_csv_valid_with_percentages_and_bom(tmp_path) -> None:
    db, _, store = _setup_store(tmp_path)
    run1, _ = _seed_run_with_artifacts(db, store, project_name="AppA")
    run2, _ = _seed_run_with_artifacts(db, store, project_name="AppB")
    svc = MetricsService(db, store)

    csv_text = (
        "\ufeff run_id , platform , date , impressions , play_3s_rate , completion_rate , ctr , conversions , spend_cny \n"
        f" {run1} , douyin , 2026-11-28 , 10000 , 45.5% , 22% , 3.5% , 30 , 150.25 \n"
        f" {run2} , xiaohongshu , 2026-11-29 , 5000 , 0.40 , 0.15 , 2.0% , , 80 \n"
    )
    batch = svc.import_csv(csv_text)
    assert batch.total_records == 2
    assert len(batch.records) == 2
    assert batch.records[0].play_3s_rate == pytest.approx(0.455)
    assert batch.records[0].completion_rate == pytest.approx(0.22)
    assert batch.records[0].ctr == pytest.approx(0.035)
    assert batch.records[1].conversions is None
    assert batch.records[1].ctr == pytest.approx(0.02)

    assert len(svc.list_records(run_id=run1)) == 1
    assert len(svc.list_records(run_id=run2)) == 1


def test_import_csv_validation_errors_are_atomic_with_exact_rows_and_columns(tmp_path) -> None:
    db, _, store = _setup_store(tmp_path)
    run1, _ = _seed_run_with_artifacts(db, store)
    svc = MetricsService(db, store)

    bad_csv = (
        "run_id,platform,date,impressions,play_3s_rate,completion_rate,ctr,conversions,spend_cny\n"
        f"{run1},douyin,2026-11-28,1000,40%,20%,3.5%,10,50.0\n"
        f"{run1},douyin,2026-02-30,-5,150%,0.2,0.03,5,10.0\n"
        "run_does_not_exist,kuaishou,2026-11-29,500,0.3,-0.1,1.2,abc,-2.5\n"
    )
    with pytest.raises(CsvValidationError) as exc_info:
        svc.import_csv(bad_csv)

    errors = exc_info.value.errors
    error_pairs = {(e.row_number, e.column) for e in errors}
    assert (3, "date") in error_pairs
    assert (3, "impressions") in error_pairs
    assert (3, "play_3s_rate") in error_pairs
    assert (4, "run_id") in error_pairs
    assert (4, "completion_rate") in error_pairs
    assert (4, "ctr") in error_pairs
    assert (4, "conversions") in error_pairs
    assert (4, "spend_cny") in error_pairs

    # Zero DB dirty writes (even row 2 which was valid must NOT be committed)
    assert svc.list_records() == []
    s8_art = db.query_one(
        "SELECT id FROM artifact WHERE run_id = ? AND stage_key = 'S8' AND slot = 'metrics_data'",
        (run1,),
    )
    assert s8_art is None
    events = [e for e in EventRepo(db).list_for_run(run1) if e["type"] == EventType.METRIC_INGEST]
    assert events == []


def test_s8_metrics_runner_reads_existing_records(tmp_path) -> None:
    from app.core.config import Settings

    db, blobs, store = _setup_store(tmp_path)
    run_id, _ = _seed_run_with_artifacts(db, store, complete_run=False)
    svc = MetricsService(db, store)
    svc.ingest_entry(MetricEntry(run_id=run_id, platform="douyin", date="2026-11-30", impressions=777))

    ctx = StageContext(
        run_id=run_id,
        stage_run_id="sr_s8_test",
        stage_key="S8",
        attempt=1,
        settings=Settings(paths={"data_dir": tmp_path}),
        db=db,
        artifact_store=store,
        blobs=blobs,
    )
    res = s8_metrics_runner(ctx)
    batch = MetricsBatch.model_validate(res.output_payloads["metrics_data"])
    assert batch.total_records == 1
    assert batch.records[0].impressions == 777
