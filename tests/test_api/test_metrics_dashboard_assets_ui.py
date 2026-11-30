from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.assetlib.loader import import_library, load_library
from app.core.config import Settings, load_settings
from app.core.events import EventType
from app.core.state_machine import StageStatus
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    ComposedVideo,
    ComposePlan,
    QCCheckResult,
    QCReport,
    TimelineItem,
    VideoSpecs,
)
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore, ParentRef
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import AssetRepo, EventRepo, ModelCallRepo, ProjectRepo, ReviewRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def reset_registry() -> Any:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


def _make_isolated_settings(tmp_path: Path) -> Settings:
    assets_dir = tmp_path / "assets"
    shutil.copytree(REPO_ROOT / "assets", assets_dir)
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{data_dir}"
assets_dir = "{assets_dir}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
templates_dir = "{REPO_ROOT / 'templates'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"
""",
        encoding="utf-8",
    )
    return load_settings(config_file)


@pytest.fixture()
def ui_env(tmp_path: Path) -> tuple[Settings, str, TestClient]:
    settings = _make_isolated_settings(tmp_path)
    app = create_app(settings=settings, enable_worker=False)
    with TestClient(app) as client:
        db: Database = app.state.db
        blobs: BlobStore = app.state.blobs
        product_dir = Path(settings.paths.assets_dir) / "flownote"
        library = load_library(product_dir)
        prj_id = ProjectRepo(db).create(
            library.product.name, "asset:product:profile", "asset:brand:brand"
        )
        import_library(db, prj_id, library, product_dir, blobs)
        yield settings, prj_id, client


def _seed_run_with_video(db: Database, store: ArtifactStore, blobs: BlobStore, project_id: str) -> str:
    run_id = RunRepo(db).create(project_id, auto_advance=False)
    s0_sr = StageRunRepo(db).create(run_id, "S0", 1, "tr_s0")
    StageRunRepo(db).update_status(s0_sr, StageStatus.APPROVED.value, finished=True)
    s0_art = store.create_artifact(run_id, "S0", "brief", "brief")
    store.add_json_version(
        s0_art,
        {
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture"],
            "duration_target_s": 30.0,
            "platform": "douyin",
        },
        "human",
        "owner",
        stage_run_id=s0_sr,
    )

    s7_sr = StageRunRepo(db).create(run_id, "S7", 1, "tr_s7")
    StageRunRepo(db).update_status(s7_sr, StageStatus.APPROVED.value, finished=True)
    video_sha = blobs.put(b"FAKE_FINAL_VIDEO")
    s7_art = store.create_artifact(run_id, "S7", "final_video", "final_video")
    store.add_json_version(
        s7_art,
        {
            "export_dir": f"/tmp/{run_id}",
            "video_path": f"/tmp/{run_id}/final.mp4",
            "video_blob_sha": video_sha,
            "cover_candidates": [],
            "manifest_path": f"/tmp/{run_id}/manifest.json",
            "specs": {
                "width": 1080,
                "height": 1920,
                "fps": 30.0,
                "duration_s": 30.0,
                "bitrate_kbps": 2000.0,
                "size_bytes": 16,
                "video_codec": "h264",
                "audio_codec": "aac",
            },
        },
        "agent",
        "S7",
        stage_run_id=s7_sr,
    )
    return run_id


def test_metrics_page_manual_ingest_and_validation_errors(
    ui_env: tuple[Settings, str, TestClient],
) -> None:
    _, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    blobs: BlobStore = client.app.state.blobs
    run_id = _seed_run_with_video(db, store, blobs, prj_id)

    res_get = client.get("/metrics")
    assert res_get.status_code == 200
    assert run_id in res_get.text
    assert 'action="/metrics"' in res_get.text
    assert 'action="/metrics/csv"' in res_get.text

    # Valid manual form entry -> redirects /metrics and persists record + S8 artifact
    res_post = client.post(
        "/metrics",
        data={
            "run_id": run_id,
            "platform": "douyin",
            "date": "2026-11-30",
            "impressions": "12500",
            "play_3s_rate": "0.62",
            "completion_rate": "0.35",
            "ctr": "0.048",
            "conversions": "42",
            "spend_cny": "188.5",
        },
        follow_redirects=False,
    )
    assert res_post.status_code in (302, 303)
    assert res_post.headers["location"] == "/metrics"

    res_after = client.get("/metrics")
    assert res_after.status_code == 200
    assert "12500" in res_after.text
    assert "2026-11-30" in res_after.text
    assert "188.5" in res_after.text

    rows = db.query("SELECT * FROM metric_record WHERE run_id = ?", (run_id,))
    assert len(rows) == 1
    events = EventRepo(db).list_for_run(run_id)
    assert any(e["type"] == EventType.METRIC_INGEST for e in events)

    # Invalid rate (> 1.0) -> 422 inline error, zero extra DB writes
    res_bad_rate = client.post(
        "/metrics",
        data={
            "run_id": run_id,
            "platform": "douyin",
            "date": "2026-11-30",
            "play_3s_rate": "1.5",
        },
    )
    assert res_bad_rate.status_code == 422
    assert len(db.query("SELECT * FROM metric_record")) == 1

    # Unknown run_id -> 422 inline error
    res_bad_run = client.post(
        "/metrics",
        data={
            "run_id": "run_does_not_exist",
            "platform": "douyin",
            "date": "2026-11-30",
        },
    )
    assert res_bad_run.status_code == 422
    assert len(db.query("SELECT * FROM metric_record")) == 1


def test_metrics_csv_upload_atomic_validation_and_success(
    ui_env: tuple[Settings, str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    blobs: BlobStore = client.app.state.blobs
    run_id = _seed_run_with_video(db, store, blobs, prj_id)

    # Invalid CSV with multiple row/column errors -> 422 listing every row error, 0 DB writes
    bad_csv = (
        "run_id,platform,date,impressions,play_3s_rate,completion_rate,ctr,conversions,spend_cny\n"
        f"{run_id},douyin,2026-99-99,100,0.5,0.2,1.25,3,10.0\n"
        "run_unknown,xhs,2026-11-30,-5,0.4,0.2,0.03,1,5.0\n"
    ).encode("utf-8")
    res_bad_csv = client.post(
        "/metrics/csv",
        files={"file": ("bad_metrics.csv", bad_csv, "text/csv")},
    )
    assert res_bad_csv.status_code == 422
    # Must show row numbers, columns, and messages for both bad rows
    assert "2" in res_bad_csv.text and "3" in res_bad_csv.text
    assert "date" in res_bad_csv.text
    assert "ctr" in res_bad_csv.text
    assert "run_id" in res_bad_csv.text
    assert "impressions" in res_bad_csv.text
    assert len(db.query("SELECT * FROM metric_record")) == 0

    # Non-UTF8 payload -> 422, 0 DB writes
    res_bad_enc = client.post(
        "/metrics/csv",
        files={"file": ("binary.csv", b"\xff\xfe\x00\x80", "text/csv")},
    )
    assert res_bad_enc.status_code == 422
    assert len(db.query("SELECT * FROM metric_record")) == 0

    # Valid CSV -> 303 redirect and all rows persisted
    good_csv = (
        "run_id,platform,date,impressions,play_3s_rate,completion_rate,ctr,conversions,spend_cny\n"
        f"{run_id},douyin,2026-11-28,5000,55%,0.30,0.05,20,80.0\n"
        f"{run_id},xhs,2026-11-29,3200,0.48,0.25,4.5%,12,45.5\n"
    ).encode("utf-8")
    res_good_csv = client.post(
        "/metrics/csv",
        files={"file": ("metrics.csv", good_csv, "text/csv")},
        follow_redirects=False,
    )
    assert res_good_csv.status_code in (302, 303)
    assert res_good_csv.headers["location"] == "/metrics"
    assert len(db.query("SELECT * FROM metric_record WHERE run_id = ?", (run_id,))) == 2

    res_list = client.get("/metrics")
    assert res_list.status_code == 200
    assert "5000" in res_list.text
    assert "3200" in res_list.text

    # Oversized CSV -> 413
    monkeypatch.setattr(settings.output, "max_file_mb", 0.0001)
    res_big_csv = client.post(
        "/metrics/csv",
        files={"file": ("big.csv", b"a" * 512, "text/csv")},
    )
    assert res_big_csv.status_code == 413


def test_dashboard_renders_four_headline_questions_and_tables(
    ui_env: tuple[Settings, str, TestClient],
) -> None:
    _, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    blobs: BlobStore = client.app.state.blobs

    # Empty dashboard renders cleanly with 200
    res_empty = client.get("/dashboard")
    assert res_empty.status_code == 200
    assert "最费钱阶段" in res_empty.text
    assert "最耗时阶段" in res_empty.text
    assert "最常被驳回阶段" in res_empty.text
    assert "驳回主因" in res_empty.text

    run_id = _seed_run_with_video(db, store, blobs, prj_id)
    sr_repo = StageRunRepo(db)
    mc_repo = ModelCallRepo(db)
    rev_repo = ReviewRepo(db)

    s2_sr = sr_repo.create(run_id, "S2", 1, "tr_s2")
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ?, status = ? WHERE id = ?",
        ("2026-11-30T00:00:00+00:00", "2026-11-30T00:00:05+00:00", StageStatus.REJECTED.value, s2_sr),
    )
    mc_repo.create(stage_run_id=s2_sr, provider="mock", model="mock-llm", cost_cny=1.25, duration_ms=500)
    rev_repo.create(
        s2_sr,
        actor="owner",
        action="reject",
        reason_code="script_quality",
        reason_text="hook weak",
        rollback_to="S1",
    )

    s4_sr = sr_repo.create(run_id, "S4", 1, "tr_s4")
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ?, status = ? WHERE id = ?",
        ("2026-11-30T00:00:10+00:00", "2026-11-30T00:00:35+00:00", StageStatus.APPROVED.value, s4_sr),
    )
    mc_repo.create(stage_run_id=s4_sr, provider="mock", model="mock-video", cost_cny=4.80, duration_ms=3000)

    s6_sr = sr_repo.create(run_id, "S6", 1, "tr_s6")
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ?, status = ? WHERE id = ?",
        ("2026-11-30T00:01:00+00:00", "2026-11-30T00:01:03+00:00", StageStatus.APPROVED.value, s6_sr),
    )
    qc_report = QCReport(
        video_path="/tmp/final.mp4",
        video_blob_sha="abc",
        checks=[
            QCCheckResult(check_id="specs", category="specs", status="pass", score=1.0, message="ok"),
            QCCheckResult(check_id="visual_vlm", category="visual", status="fail", score=0.4, message="blur"),
        ],
    )
    s6_art = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    store.add_json_version(s6_art, qc_report.model_dump(mode="json"), "agent", "S6", stage_run_id=s6_sr)

    client.post(
        "/metrics",
        data={
            "run_id": run_id,
            "platform": "douyin",
            "date": "2026-11-30",
            "impressions": "9800",
            "ctr": "0.06",
            "conversions": "31",
            "spend_cny": "120.0",
        },
        follow_redirects=False,
    )

    res = client.get("/dashboard")
    assert res.status_code == 200
    assert "最费钱阶段" in res.text
    assert "最耗时阶段" in res.text
    assert "最常被驳回阶段" in res.text
    assert "驳回主因" in res.text
    assert "S4" in res.text
    assert "4.80" in res.text
    assert "25.00" in res.text or "25.0" in res.text
    assert "S2" in res.text
    assert "script_quality" in res.text
    assert "visual_vlm" in res.text
    assert run_id in res.text
    assert "9800" in res.text


def test_assets_browse_and_upload_updates_yaml_db_and_propagates_stale(
    ui_env: tuple[Settings, str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    product_dir = Path(settings.paths.assets_dir) / "flownote"

    res_get = client.get("/assets")
    assert res_get.status_code == 200
    assert "FlowNote" in res_get.text
    assert "media_logo" in res_get.text
    assert "rec_quick_capture" in res_get.text
    assert "/media/assets/flownote/files/logo.png" in res_get.text

    # Media endpoint serves asset preview cleanly
    res_logo = client.get("/media/assets/flownote/files/logo.png")
    assert res_logo.status_code == 200

    # Invalid asset ID (path traversal) -> 422
    res_bad_id = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "../evil",
            "kind": "image",
            "license_status": "owned",
        },
        files={"file": ("evil.png", MINIMAL_PNG, "image/png")},
    )
    assert res_bad_id.status_code == 422

    # Extension / MediaKind mismatch -> 422
    res_bad_kind = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "bad_kind_asset",
            "kind": "image",
            "license_status": "owned",
        },
        files={"file": ("audio.mp3", b"ID3...", "audio/mpeg")},
    )
    assert res_bad_kind.status_code == 422

    # Disallowed extension -> 422
    res_bad_ext = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "bad_ext_asset",
            "kind": "image",
            "license_status": "owned",
        },
        files={"file": ("bad.svg", b"<svg></svg>", "image/svg+xml")},
    )
    assert res_bad_ext.status_code == 422

    # Upload new recording asset -> updates media.yaml, creates DB asset_version v1, records ASSET_UPLOADED
    res_new = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "rec_new_demo",
            "kind": "recording",
            "license_status": "licensed",
            "tags": "新素材, 实拍演示",
            "authorization_note": "已获内部实拍授权",
        },
        files={"file": ("demo_clip.mp4", b"NEW_MP4_BYTES_V1", "video/mp4")},
        follow_redirects=False,
    )
    assert res_new.status_code in (302, 303)
    assert (product_dir / "files" / "rec_new_demo.mp4").read_bytes() == b"NEW_MP4_BYTES_V1"

    media_yaml = yaml.safe_load((product_dir / "media.yaml").read_text(encoding="utf-8"))
    new_items = [m for m in media_yaml["media"] if m["id"] == "rec_new_demo"]
    assert len(new_items) == 1
    assert new_items[0]["file_ref"] == "files/rec_new_demo.mp4"
    assert new_items[0]["license_status"] == "licensed"

    new_asset_row = AssetRepo(db).get_by_key(prj_id, "media", "rec_new_demo")
    assert new_asset_row is not None
    new_ver = db.query_one(
        "SELECT MAX(version) AS v FROM asset_version WHERE asset_id = ?", (new_asset_row["id"],)
    )
    assert int(new_ver["v"]) == 1

    res_after_new = client.get("/assets?project=flownote")
    assert res_after_new.status_code == 200
    assert "rec_new_demo" in res_after_new.text
    assert "/media/assets/flownote/files/rec_new_demo.mp4" in res_after_new.text

    # Seed downstream S4 (approved) -> S5 (awaiting_review) depending on rec_quick_capture (v1)
    existing_asset = AssetRepo(db).get_by_key(prj_id, "media", "rec_quick_capture")
    assert existing_asset is not None
    run_id = RunRepo(db).create(prj_id, auto_advance=False)
    sr_repo = StageRunRepo(db)
    s4_sr = sr_repo.create(run_id, "S4", 1, "tr_s4_asset")
    sr_repo.update_status(s4_sr, StageStatus.APPROVED.value, finished=True)
    s4_art = store.create_artifact(run_id, "S4", "asset_bundle", "asset_bundle")
    s4_ver = store.add_json_version(
        s4_art,
        AssetBundle().model_dump(mode="json"),
        "agent",
        "S4",
        stage_run_id=s4_sr,
        parents=[ParentRef("asset", existing_asset["id"], 1)],
    )

    s5_sr = sr_repo.create(run_id, "S5", 1, "tr_s5_asset")
    sr_repo.update_status(s5_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    s5_art = store.create_artifact(run_id, "S5", "composed_video", "composed_video")
    composed = ComposedVideo(
        preview_path="/tmp/p.mp4",
        preview_blob_sha="sha_p",
        final_path="/tmp/f.mp4",
        final_blob_sha="sha_f",
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=10.0,
            bitrate_kbps=2000.0,
            size_bytes=100,
            video_codec="h264",
            audio_codec="aac",
        ),
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=10.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_1",
                    segment_idx=0,
                    source_path="/tmp/p.mp4",
                    resolved_source_type="real_recording",
                    ui_visible=True,
                    source_duration_s=10.0,
                    target_duration_s=10.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=10.0,
                )
            ],
            subtitle_ass_path="sub.ass",
            overlays=[],
            audio_mix=AudioMixSpec(voiceover_path="vo.wav"),
            ai_label_declared=True,
        ),
    )
    store.add_json_version(
        s5_art,
        composed.model_dump(mode="json"),
        "agent",
        "S5",
        stage_run_id=s5_sr,
        parents=[ParentRef("artifact", s4_art, s4_ver.version)],
    )

    # Re-upload rec_quick_capture -> asset_version v2 + ASSET_UPLOADED + downstream S4 & S5 STALE
    res_update = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "rec_quick_capture",
            "kind": "recording",
            "license_status": "owned",
            "tags": "快速记录, 更新版",
            "authorization_note": "已替换为真机录屏",
        },
        files={"file": ("rec_quick_capture_v2.mp4", b"UPDATED_REAL_RECORDING_V2", "video/mp4")},
        follow_redirects=False,
    )
    assert res_update.status_code in (302, 303)

    ver_after = db.query_one(
        "SELECT MAX(version) AS v FROM asset_version WHERE asset_id = ?", (existing_asset["id"],)
    )
    assert int(ver_after["v"]) == 2
    assert bool(store.get_artifact(s4_art)["is_stale"]) is True
    assert bool(store.get_artifact(s5_art)["is_stale"]) is True
    assert sr_repo.get(s4_sr)["status"] == StageStatus.STALE.value
    assert sr_repo.get(s5_sr)["status"] == StageStatus.STALE.value

    all_events = db.query("SELECT * FROM event ORDER BY ts, rowid")
    assert any(e["type"] == EventType.ASSET_UPLOADED for e in all_events)
    stale_events = [e for e in all_events if e["type"] == EventType.STALE_MARKED and e["run_id"] == run_id]
    assert len(stale_events) >= 2

    # Oversized upload -> 413
    monkeypatch.setattr(settings.output, "max_file_mb", 0.0001)
    res_big = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "too_big_img",
            "kind": "image",
            "license_status": "owned",
        },
        files={"file": ("big.png", MINIMAL_PNG + b"0" * 512, "image/png")},
    )
    assert res_big.status_code == 413


def test_assets_rejects_escaping_or_unknown_project(
    ui_env: tuple[Settings, str, TestClient],
) -> None:
    settings, _, client = ui_env
    assets_dir = Path(settings.paths.assets_dir)
    flownote_dir = assets_dir / "flownote"
    outside_dir = assets_dir.parent / "outside"
    outside_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(flownote_dir / "profile.yaml", outside_dir / "profile.yaml")
    shutil.copy2(flownote_dir / "media.yaml", outside_dir / "media.yaml")

    before_media = (flownote_dir / "media.yaml").read_bytes()
    before_files = sorted(p.name for p in (flownote_dir / "files").iterdir())

    for bad_project in ("../outside", "nonexistent"):
        res_get = client.get(f"/assets?project={bad_project}")
        assert res_get.status_code in (404, 422)

        res_post = client.post(
            "/assets/upload",
            data={
                "project": bad_project,
                "id": "should_not_exist",
                "kind": "image",
                "license_status": "owned",
            },
            files={"file": ("hack.png", MINIMAL_PNG, "image/png")},
        )
        assert res_post.status_code in (404, 422)

    assert (flownote_dir / "media.yaml").read_bytes() == before_media
    assert sorted(p.name for p in (flownote_dir / "files").iterdir()) == before_files
    assert not (outside_dir / "files" / "should_not_exist.png").exists()


def test_assets_upload_rolls_back_filesystem_and_db_on_failure(
    ui_env: tuple[Settings, str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    product_dir = Path(settings.paths.assets_dir) / "flownote"
    media_yaml_path = product_dir / "media.yaml"

    # 1. Validation failure after writing media.yaml + file -> 422, FS & DB rolled back
    orig_brand = (product_dir / "brand.yaml").read_text(encoding="utf-8")
    broken_brand = orig_brand.replace("logo_asset_ref: media_logo", "logo_asset_ref: missing_logo")
    (product_dir / "brand.yaml").write_text(broken_brand, encoding="utf-8")

    before_media_bytes = media_yaml_path.read_bytes()
    before_ver_count = int(db.query_one("SELECT COUNT(*) AS c FROM asset_version")["c"])
    before_evt_count = int(db.query_one("SELECT COUNT(*) AS c FROM event")["c"])
    new_target = product_dir / "files" / "rollback_new_img.png"

    try:
        res_val_fail = client.post(
            "/assets/upload",
            data={
                "project": "flownote",
                "id": "rollback_new_img",
                "kind": "image",
                "license_status": "owned",
            },
            files={"file": ("rollback_new_img.png", MINIMAL_PNG, "image/png")},
        )
        assert res_val_fail.status_code == 422
        assert media_yaml_path.read_bytes() == before_media_bytes
        assert not new_target.exists()
        assert int(db.query_one("SELECT COUNT(*) AS c FROM asset_version")["c"]) == before_ver_count
        assert int(db.query_one("SELECT COUNT(*) AS c FROM event")["c"]) == before_evt_count
    finally:
        (product_dir / "brand.yaml").write_text(orig_brand, encoding="utf-8")

    # 2. Mid-transaction DB/service failure on existing asset -> 500, FS & DB rolled back atomically
    existing_asset = AssetRepo(db).get_by_key(prj_id, "media", "rec_quick_capture")
    assert existing_asset is not None
    existing_file = product_dir / "files" / "rec_quick_capture.mp4"
    before_existing_bytes = existing_file.read_bytes()
    before_media_bytes = media_yaml_path.read_bytes()

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("simulated mid-transaction failure")

    monkeypatch.setattr("app.api.routes.assets.EventRecorder.record", boom)

    res_tx_fail = client.post(
        "/assets/upload",
        data={
            "project": "flownote",
            "id": "rec_quick_capture",
            "kind": "recording",
            "license_status": "owned",
            "tags": "should_rollback",
        },
        files={"file": ("rec_v2.mp4", b"NEW_CORRUPT_V2_BYTES", "video/mp4")},
    )
    assert res_tx_fail.status_code == 500
    assert media_yaml_path.read_bytes() == before_media_bytes
    assert existing_file.read_bytes() == before_existing_bytes
    ver_row = db.query_one(
        "SELECT MAX(version) AS v FROM asset_version WHERE asset_id = ?", (existing_asset["id"],)
    )
    assert int(ver_row["v"]) == 1
    assert int(db.query_one("SELECT COUNT(*) AS c FROM asset_version")["c"]) == before_ver_count
    assert int(db.query_one("SELECT COUNT(*) AS c FROM event")["c"]) == before_evt_count

