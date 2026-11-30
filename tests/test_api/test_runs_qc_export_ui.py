from __future__ import annotations

import html
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.core.config import Settings, load_settings
from app.core.media import MediaInfo
from app.core.state_machine import StageStatus
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    ComposedVideo,
    ComposePlan,
    Cta,
    ExportManifest,
    ExportVideoBundle,
    Hook,
    QCCheckResult,
    QCEvidence,
    QCReport,
    Script,
    ScriptSegment,
    Shot,
    ShotCandidate,
    ShotSelection,
    Storyboard,
    TimelineItem,
    VideoSpecs,
    VoiceoverTrack,
    SegmentTiming,
)
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ModelCallRepo, ProjectRepo, RunRepo, StageRunRepo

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


def _make_settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{data_dir}"
assets_dir = "{REPO_ROOT / 'assets'}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
templates_dir = "{REPO_ROOT / 'templates'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"
""",
        encoding="utf-8",
    )
    return load_settings(config_file)


@pytest.fixture()
def fake_media_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolve_ffmpeg(configured: str = "auto") -> str:
        return "ffmpeg"

    def fake_resolve_ffprobe(configured: str = "auto") -> str:
        return "ffprobe"

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        target = Path(argv[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"FAKE_MEDIA_PAYLOAD")
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    def fake_probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
        if path.suffix.lower() in {".wav", ".mp3", ".m4a"}:
            return MediaInfo(duration_s=2.5, width=None, height=None, codec="pcm_s16le")
        return MediaInfo(duration_s=3.0, width=1080, height=1920, codec="h264")

    monkeypatch.setattr("app.core.ffmpeg.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.core.ffmpeg.resolve_ffprobe", fake_resolve_ffprobe)
    monkeypatch.setattr("app.core.media.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.core.media.probe_media", fake_probe_media)
    monkeypatch.setattr("app.providers.mock.video.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.video.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.providers.mock.tts.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.tts.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.services.s4_assets.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.probe_media", fake_probe_media)


@pytest.fixture()
def ui_env(tmp_path: Path) -> tuple[Settings, str, TestClient]:
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, enable_worker=False)
    with TestClient(app) as client:
        db: Database = app.state.db
        prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
        yield settings, prj_id, client


def test_root_redirect_and_offline_static_assets(ui_env: tuple[Settings, str, TestClient]) -> None:
    _, _, client = ui_env
    res_root = client.get("/", follow_redirects=False)
    assert res_root.status_code in (302, 303, 307)
    assert res_root.headers["location"] == "/runs"

    res_htmx = client.get("/static/htmx.min.js")
    assert res_htmx.status_code == 200
    assert "htmx" in res_htmx.text.lower()

    res_css = client.get("/static/style.css")
    assert res_css.status_code == 200

    res_runs = client.get("/runs")
    assert res_runs.status_code == 200
    assert "/static/htmx.min.js" in res_runs.text
    assert "unpkg.com" not in res_runs.text
    assert "cdn.jsdelivr" not in res_runs.text
    assert "https://" not in res_runs.text


def test_runs_create_detail_and_htmx_partial(ui_env: tuple[Settings, str, TestClient]) -> None:
    settings, prj_id, client = ui_env

    res_list = client.get("/runs")
    assert res_list.status_code == 200
    assert "FlowNote" in res_list.text

    res_create = client.post(
        "/runs",
        data={
            "project_id": prj_id,
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture", "sp_ai_organize"],
            "duration_target_s": "30",
            "platform": "douyin",
            "auto_advance": "true",
        },
        follow_redirects=False,
    )
    assert res_create.status_code in (302, 303)
    location = res_create.headers["location"]
    assert location.startswith("/runs/")
    run_id = location.rsplit("/", 1)[-1]

    # SyncExecutor should have auto-advanced S0 -> S1 (awaiting_review)
    res_detail = client.get(f"/runs/{run_id}")
    assert res_detail.status_code == 200
    assert f'hx-get="/runs/{run_id}/partial"' in res_detail.text
    assert 'hx-trigger="every 5s"' in res_detail.text
    assert 'hx-swap="outerHTML"' in res_detail.text
    assert "status-approved" in res_detail.text
    assert "status-awaiting_review" in res_detail.text
    assert "status-pending" in res_detail.text

    res_partial = client.get(f"/runs/{run_id}/partial")
    assert res_partial.status_code == 200
    assert 'hx-trigger="every 5s"' in res_partial.text
    assert "S0" in res_partial.text
    assert "S1" in res_partial.text
    assert "CNY" in res_partial.text


def test_runs_create_with_unchecked_auto_advance_sets_zero(
    ui_env: tuple[Settings, str, TestClient],
) -> None:
    _, prj_id, client = ui_env
    res = client.post(
        "/runs",
        data={
            "project_id": prj_id,
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture"],
            "duration_target_s": "30",
            "platform": "douyin",
        },
        follow_redirects=False,
    )
    assert res.status_code in (302, 303)
    run_id = res.headers["location"].rsplit("/", 1)[-1]
    db: Database = client.app.state.db
    run_row = RunRepo(db).get(run_id)
    assert int(run_row["auto_advance"]) == 0
    s0_sr = StageRunRepo(db).get_latest(run_id, "S0")
    assert s0_sr is not None and s0_sr["status"] == StageStatus.PENDING.value


def test_runs_create_with_queue_executor_enqueues_job(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    # Create app with worker enabled, verify POST /runs enqueues __advance__ job
    app = create_app(settings=settings, enable_worker=True)
    with TestClient(app) as client:
        db: Database = app.state.db
        prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
        res = client.post(
            "/runs",
            data={
                "project_id": prj_id,
                "goal": "awareness",
                "audience_ref": "audience_office",
                "primary_selling_point_refs": ["sp_sync"],
                "duration_target_s": "30",
                "platform": "douyin",
                "auto_advance": "true",
            },
            follow_redirects=False,
        )
        assert res.status_code in (302, 303)
        run_id = res.headers["location"].rsplit("/", 1)[-1]
        jobs = db.query(
            """SELECT j.* FROM job j
               JOIN stage_run sr ON sr.id = j.stage_run_id
               WHERE sr.run_id = ? AND j.sub_key = '__advance__'""",
            (run_id,),
        )
        assert len(jobs) == 1


def test_s1_dual_select_creates_variant_run_and_links(ui_env: tuple[Settings, str, TestClient]) -> None:
    _, prj_id, client = ui_env
    res_create = client.post(
        "/runs",
        data={
            "project_id": prj_id,
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture"],
            "duration_target_s": "30",
            "platform": "douyin",
            "auto_advance": "true",
        },
        follow_redirects=False,
    )
    run_id = res_create.headers["location"].rsplit("/", 1)[-1]

    res_s1 = client.get(f"/runs/{run_id}/stages/S1")
    assert res_s1.status_code == 200
    assert "opt_1" in res_s1.text
    assert "opt_2" in res_s1.text

    res_select = client.post(
        f"/runs/{run_id}/s1/select",
        data={"option_ids": ["opt_1", "opt_2"]},
        follow_redirects=True,
    )
    assert res_select.status_code == 200

    db: Database = client.app.state.db
    variants = db.query("SELECT id FROM run WHERE variant_of_run_id = ?", (run_id,))
    assert len(variants) == 1
    variant_run_id = variants[0]["id"]
    assert variant_run_id in res_select.text
    assert f"/runs/{variant_run_id}" in res_select.text

    # Both main and variant should have advanced S2 to awaiting_review via SyncExecutor
    sr_repo = StageRunRepo(db)
    s2_main = sr_repo.get_latest(run_id, "S2")
    s2_var = sr_repo.get_latest(variant_run_id, "S2")
    assert s2_main is not None and s2_main["status"] == StageStatus.AWAITING_REVIEW.value
    assert s2_var is not None and s2_var["status"] == StageStatus.AWAITING_REVIEW.value


def test_s2_script_edit_fact_check_prompt_diff_and_rollback(ui_env: tuple[Settings, str, TestClient]) -> None:
    _, prj_id, client = ui_env
    res_create = client.post(
        "/runs",
        data={
            "project_id": prj_id,
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture"],
            "duration_target_s": "30",
            "platform": "douyin",
            "auto_advance": "true",
        },
        follow_redirects=False,
    )
    run_id = res_create.headers["location"].rsplit("/", 1)[-1]
    client.post(f"/runs/{run_id}/s1/select", data={"option_ids": ["opt_1"]}, follow_redirects=False)

    res_s2 = client.get(f"/runs/{run_id}/stages/S2")
    assert res_s2.status_code == 200
    # Model call & rendered prompt from blob should be shown
    assert "mock" in res_s2.text.lower()
    assert "s2.script" in res_s2.text

    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    script_art = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'",
        (run_id,),
    )
    assert script_art is not None
    orig_script = Script.model_validate(store.read_json(script_art["id"], int(script_art["active_version"])))

    # Submit per-segment edit introducing a banned word so FactCheckReport catches it inline
    form_data: dict[str, Any] = {
        "hook_lines": "\n".join(orig_script.hook.lines),
        "hook_subtitle": orig_script.hook.subtitle,
        "hook_duration_s": str(orig_script.hook.duration_s),
        "cta_lines": "\n".join(orig_script.cta.lines),
        "cta_subtitle": orig_script.cta.subtitle,
        "cta_duration_s": str(orig_script.cta.duration_s),
        "note": "manual line tweak",
    }
    for seg in orig_script.segments:
        if seg.idx == 0:
            form_data[f"seg_{seg.idx}_lines"] = "第一品牌好用神器"
            form_data[f"seg_{seg.idx}_subtitle"] = "第一品牌好用神器"
        else:
            form_data[f"seg_{seg.idx}_lines"] = "\n".join(seg.lines)
            form_data[f"seg_{seg.idx}_subtitle"] = seg.subtitle
        form_data[f"seg_{seg.idx}_duration_s"] = str(seg.duration_s)
        form_data[f"seg_{seg.idx}_selling_point_ref"] = seg.selling_point_ref or ""
        form_data[f"seg_{seg.idx}_visual_hint"] = seg.visual_hint

    res_edit = client.post(f"/runs/{run_id}/stages/S2/edit-script", data=form_data, follow_redirects=True)
    assert res_edit.status_code == 200
    assert "v2" in res_edit.text
    assert "COMPLIANCE_BANNED_WORD" in res_edit.text
    assert "第一品牌" in res_edit.text

    # Single atomic transaction: 1 review row, 1 STAGE_EDITED event, both S2 slots at v2
    s2_sr = StageRunRepo(db).get_latest(run_id, "S2")
    assert s2_sr is not None
    edit_reviews = db.query(
        "SELECT * FROM review WHERE stage_run_id = ? AND action = 'edit'",
        (s2_sr["id"],),
    )
    assert len(edit_reviews) == 1
    edit_events = db.query(
        "SELECT * FROM event WHERE run_id = ? AND stage_run_id = ? AND type = 'stage_edited'",
        (run_id, s2_sr["id"]),
    )
    assert len(edit_events) == 1
    fc_art = db.query_one(
        "SELECT active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'fact_check_report'",
        (run_id,),
    )
    assert fc_art is not None and int(fc_art["active_version"]) == 2

    # Check unified diff viewer renders diff between v1 and v2
    assert "--- v1" in res_edit.text
    assert "+++ v2" in res_edit.text

    # Rollback to v1
    res_rb = client.post(
        f"/runs/{run_id}/stages/S2/rollback",
        data={"slot": "script", "target_version": "1", "note": "revert banned word"},
        follow_redirects=True,
    )
    assert res_rb.status_code == 200
    updated_art = store.get_artifact(script_art["id"])
    assert int(updated_art["active_version"]) == 1

    # Raw JSON validation error returns 422
    res_bad_json = client.post(
        f"/runs/{run_id}/stages/S2/edit",
        data={"slot": "script", "payload_json": '{"bad": true}', "note": "bad"},
    )
    assert res_bad_json.status_code == 422


def test_s4_select_upload_and_partial_regen(
    ui_env: tuple[Settings, str, TestClient],
    fake_media_tools: None,
) -> None:
    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    blobs: BlobStore = client.app.state.blobs

    run_id = RunRepo(db).create(prj_id, auto_advance=False)
    sr_repo = StageRunRepo(db)

    # Seed S2 script & S3 storyboard & S4 asset_bundle in awaiting_review
    s2_sr = sr_repo.create(run_id, "S2", 1, "tr_s2")
    sr_repo.update_status(s2_sr, StageStatus.APPROVED.value, finished=True)
    script = Script(
        total_duration_s=6.0,
        hook=Hook(lines=["三秒记录"], subtitle="三秒记录", duration_s=2.0),
        segments=[ScriptSegment(idx=0, lines=["AI 自动整理"], subtitle="AI 自动整理", duration_s=2.0)],
        cta=Cta(lines=["立即下载"], subtitle="立即下载", duration_s=2.0),
    )
    s2_art = store.create_artifact(run_id, "S2", "script", "script")
    store.add_json_version(s2_art, script.model_dump(mode="json"), "ai", "mock", stage_run_id=s2_sr)

    s3_sr = sr_repo.create(run_id, "S3", 1, "tr_s3")
    sr_repo.update_status(s3_sr, StageStatus.APPROVED.value, finished=True)
    storyboard = Storyboard(
        shots=[
            Shot(
                id="shot_1",
                order=0,
                duration_s=3.0,
                description="AI desk scene",
                shot_type="b_roll",
                source_type="ai_generated",
                ui_visible=False,
                gen_prompt="warm office desk",
                subtitle_segment_idx=0,
            )
        ]
    )
    s3_art = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    store.add_json_version(s3_art, storyboard.model_dump(mode="json"), "ai", "mock", stage_run_id=s3_sr)

    media_dir = settings.data_path("media", run_id, "s4")
    media_dir.mkdir(parents=True, exist_ok=True)
    cand0 = media_dir / "shot_1_cand_0.mp4"
    cand1 = media_dir / "shot_1_cand_1.mp4"
    sample_mp4 = REPO_ROOT / "assets" / "flownote" / "files" / "rec_quick_capture.mp4"
    cand0.write_bytes(sample_mp4.read_bytes())
    cand1.write_bytes(sample_mp4.read_bytes())
    vo_file = media_dir / "vo_v1.wav"
    vo_file.write_bytes(b"RIFF....WAVEfmt ")

    s4_sr = sr_repo.create(run_id, "S4", 1, "tr_s4")
    sr_repo.update_status(s4_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    bundle = AssetBundle(
        candidates={
            "shot_1": [
                ShotCandidate(
                    candidate_idx=0,
                    provider="mock",
                    model="mock-video",
                    params={},
                    seed=100,
                    blob_sha=blobs.put_file(cand0),
                    video_path=str(cand0),
                    duration_s=3.0,
                    resolution=(1080, 1920),
                ),
                ShotCandidate(
                    candidate_idx=1,
                    provider="mock",
                    model="mock-video",
                    params={},
                    seed=101,
                    blob_sha=blobs.put_file(cand1),
                    video_path=str(cand1),
                    duration_s=3.0,
                    resolution=(1080, 1920),
                ),
            ]
        },
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha=blobs.put_file(vo_file),
            audio_path=str(vo_file),
            duration_s=6.0,
            segment_timings=[
                SegmentTiming(
                    segment_idx=0,
                    text="AI 自动整理",
                    start_s=0.0,
                    end_s=2.0,
                    duration_s=2.0,
                    audio_path=str(vo_file),
                )
            ],
        ),
    )
    s4_art = store.create_artifact(run_id, "S4", "asset_bundle", "asset_bundle")
    store.add_json_version(s4_art, bundle.model_dump(mode="json"), "ai", "mock", stage_run_id=s4_sr)

    res_s4 = client.get(f"/runs/{run_id}/stages/S4")
    assert res_s4.status_code == 200
    assert f"/media/media/{run_id}/s4/shot_1_cand_0.mp4" in res_s4.text
    assert f"/media/media/{run_id}/s4/vo_v1.wav" in res_s4.text

    # Select candidate 1
    res_sel = client.post(
        f"/runs/{run_id}/s4/select",
        data={"shot_id": "shot_1", "candidate_idx": "1"},
        follow_redirects=True,
    )
    assert res_sel.status_code == 200
    b_after_sel = AssetBundle.model_validate(store.read_json(s4_art, int(store.get_artifact(s4_art)["active_version"])))
    assert b_after_sel.selections["shot_1"].candidate_idx == 1

    # Disallowed upload extensions (.svg / .html) are rejected cleanly with 422
    res_svg = client.post(
        f"/runs/{run_id}/s4/upload",
        data={"shot_id": "shot_1", "note": "bad svg"},
        files={"file": ("evil.svg", b"<svg onload=alert(1)></svg>", "image/svg+xml")},
    )
    assert res_svg.status_code == 422
    assert "unsupported file extension" in res_svg.text.lower()

    res_html = client.post(
        f"/runs/{run_id}/s4/upload",
        data={"shot_id": "shot_1", "note": "bad html"},
        files={"file": ("evil.html", b"<script>alert(1)</script>", "text/html")},
    )
    assert res_html.status_code == 422

    # Upload replacement video
    res_up = client.post(
        f"/runs/{run_id}/s4/upload",
        data={"shot_id": "shot_1", "note": "replace with real clip"},
        files={"file": ("custom.mp4", sample_mp4.read_bytes(), "video/mp4")},
        follow_redirects=True,
    )
    assert res_up.status_code == 200
    b_after_up = AssetBundle.model_validate(store.read_json(s4_art, int(store.get_artifact(s4_art)["active_version"])))
    assert b_after_up.selections["shot_1"].is_manual_upload is True

    # Regen shot & regen voiceover
    res_rs = client.post(
        f"/runs/{run_id}/s4/regen-shot",
        data={"shot_id": "shot_1", "feedback_text": "brighter"},
        follow_redirects=True,
    )
    assert res_rs.status_code == 200
    res_rv = client.post(
        f"/runs/{run_id}/s4/regen-voiceover",
        data={"voice": "zh-CN-YunxiNeural", "speed": "1.1"},
        follow_redirects=True,
    )
    assert res_rv.status_code == 200
    b_after_rv = AssetBundle.model_validate(store.read_json(s4_art, int(store.get_artifact(s4_art)["active_version"])))
    assert b_after_rv.voiceover is not None
    assert b_after_rv.voiceover.voice == "zh-CN-YunxiNeural"


def test_qc_export_and_secure_media_range(ui_env: tuple[Settings, str, TestClient]) -> None:
    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    blobs: BlobStore = client.app.state.blobs

    run_id = RunRepo(db).create(prj_id, auto_advance=False)
    sr_repo = StageRunRepo(db)

    export_dir = settings.data_path("exports", run_id)
    export_dir.mkdir(parents=True, exist_ok=True)
    covers_dir = export_dir / "covers"
    covers_dir.mkdir(parents=True, exist_ok=True)
    final_video = export_dir / "final.mp4"
    video_bytes = b"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    final_video.write_bytes(video_bytes)
    video_sha = blobs.put_file(final_video)

    frames_dir = settings.data_path("media", run_id, "qc_frames")
    frames_dir.mkdir(parents=True, exist_ok=True)
    frame_1 = frames_dir / "frame_1.5.png"
    frame_1.write_bytes(MINIMAL_PNG)

    cover_paths: list[str] = []
    for i in range(1, 4):
        cp = covers_dir / f"cover_{i}.png"
        cp.write_bytes(MINIMAL_PNG)
        cover_paths.append(str(cp))

    manifest_file = export_dir / "manifest.json"
    manifest = ExportManifest(
        run_id=run_id,
        project_id=prj_id,
        project_name="FlowNote",
        exported_at="2026-11-30T00:00:00Z",
        ai_label_declared=True,
        platform="douyin",
        video_path=str(final_video),
        video_blob_sha=video_sha,
        cover_candidates=cover_paths,
        script_version=1,
        storyboard_version=1,
        total_cost_cny=0.12,
    )
    manifest_file.write_text(json.dumps(manifest.model_dump(mode="json"), indent=2), encoding="utf-8")

    # S5 composed_video
    s5_sr = sr_repo.create(run_id, "S5", 1, "tr_s5")
    sr_repo.update_status(s5_sr, StageStatus.APPROVED.value, finished=True)
    specs = VideoSpecs(
        width=1080,
        height=1920,
        fps=30.0,
        duration_s=15.0,
        bitrate_kbps=4000.0,
        size_bytes=len(video_bytes),
        video_codec="libx264",
        audio_codec="aac",
    )
    composed = ComposedVideo(
        preview_path=str(final_video),
        preview_blob_sha=video_sha,
        final_path=str(final_video),
        final_blob_sha=video_sha,
        specs=specs,
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=15.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_1",
                    segment_idx=0,
                    source_path=str(final_video),
                    resolved_source_type="ai_generated",
                    ui_visible=False,
                    source_duration_s=15.0,
                    target_duration_s=15.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=15.0,
                )
            ],
            subtitle_ass_path="sub.ass",
            overlays=[],
            audio_mix=AudioMixSpec(voiceover_path="vo.wav"),
            ai_label_declared=True,
        ),
    )
    s5_art = store.create_artifact(run_id, "S5", "composed_video", "composed_video")
    store.add_json_version(s5_art, composed.model_dump(mode="json"), "system", "compose", stage_run_id=s5_sr)

    # S5 stage detail shows side-by-side players & VideoSpecs
    res_s5 = client.get(f"/runs/{run_id}/stages/S5")
    assert res_s5.status_code == 200
    assert f"/media/exports/{run_id}/final.mp4" in res_s5.text
    assert "1080" in res_s5.text

    # S6 qc_report (overall fail)
    s6_sr = sr_repo.create(run_id, "S6", 1, "tr_s6")
    sr_repo.update_status(s6_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    qc_report = QCReport(
        video_path=str(final_video),
        video_blob_sha=video_sha,
        extracted_frames=[str(frame_1)],
        checks=[
            QCCheckResult(
                check_id="qc_specs",
                category="specs",
                status="pass",
                score=1.0,
                message="Resolution and codec match spec",
            ),
            QCCheckResult(
                check_id="qc_visual_vlm",
                category="visual",
                status="fail",
                score=0.4,
                message="Artifacting detected at 1.5s",
                evidence=[QCEvidence(t_s=1.5, frame_path=str(frame_1), detail={"note": "blur"})],
            ),
        ],
    )
    s6_art = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    store.add_json_version(s6_art, qc_report.model_dump(mode="json"), "system", "qc", stage_run_id=s6_sr)

    res_qc = client.get(f"/runs/{run_id}/qc")
    assert res_qc.status_code == 200
    assert 'id="qc-video"' in res_qc.text
    assert "qc_specs" in res_qc.text
    assert "qc_visual_vlm" in res_qc.text
    assert 'data-seek-ts="1.5"' in res_qc.text
    assert f"/media/media/{run_id}/qc_frames/frame_1.5.png" in res_qc.text
    assert 'name="force"' in res_qc.text

    # Approving S6 without force is blocked
    res_block = client.post(
        f"/runs/{run_id}/stages/S6/approve",
        data={"note": "try approve", "next": f"/runs/{run_id}/qc", "source": "qc"},
    )
    assert res_block.status_code == 422
    assert "force" in res_block.text.lower()
    assert sr_repo.get(s6_sr)["status"] == StageStatus.AWAITING_REVIEW.value

    # Rejecting S6 with invalid reason stays on QC report page with error banner
    res_rej_bad = client.post(
        f"/runs/{run_id}/stages/S6/reject",
        data={
            "rollback_to": "S5",
            "reason_code": "nonexistent_code",
            "reason_text": "bad",
            "next": f"/runs/{run_id}",
            "source": "qc",
        },
    )
    assert res_rej_bad.status_code == 422
    assert "Quality Control Report" in res_rej_bad.text

    # Approving S6 with force succeeds and advances S7 -> export
    res_force = client.post(
        f"/runs/{run_id}/stages/S6/approve",
        data={"note": "override ok", "force": "true", "next": f"/runs/{run_id}/qc"},
        follow_redirects=False,
    )
    assert res_force.status_code in (302, 303)
    assert sr_repo.get(s6_sr)["status"] == StageStatus.APPROVED.value

    # Seed S7 export artifacts directly to test /export rendering deterministically
    s7_sr = sr_repo.create(run_id, "S7", 1, "tr_s7")
    sr_repo.update_status(s7_sr, StageStatus.APPROVED.value, finished=True)
    bundle = ExportVideoBundle(
        export_dir=str(export_dir),
        video_path=str(final_video),
        video_blob_sha=video_sha,
        cover_candidates=cover_paths,
        manifest_path=str(manifest_file),
        specs=specs,
    )
    s7_vid_art = store.create_artifact(run_id, "S7", "final_video", "final_video")
    store.add_json_version(s7_vid_art, bundle.model_dump(mode="json"), "system", "export", stage_run_id=s7_sr)
    s7_man_art = store.create_artifact(run_id, "S7", "manifest", "manifest")
    store.add_json_version(s7_man_art, manifest.model_dump(mode="json"), "system", "export", stage_run_id=s7_sr)

    res_export = client.get(f"/runs/{run_id}/export")
    assert res_export.status_code == 200
    assert f"/media/exports/{run_id}/final.mp4" in res_export.text
    for i in range(1, 4):
        assert f"/media/exports/{run_id}/covers/cover_{i}.png" in res_export.text
    assert "manifest.json" in res_export.text
    assert '"ai_label_declared": true' in html.unescape(res_export.text)

    # Secure media route: path traversal attempts must be rejected (403/404)
    res_trav1 = client.get("/media/exports/../../etc/passwd")
    assert res_trav1.status_code in (403, 404)
    res_trav2 = client.get("/media/exports/..%2F..%2Fetc%2Fpasswd")
    assert res_trav2.status_code in (403, 404)
    res_bad_scope = client.get("/media/secret/foo.txt")
    assert res_bad_scope.status_code in (403, 404)

    # HTTP Range 206 Partial Content support
    res_range = client.get(
        f"/media/exports/{run_id}/final.mp4",
        headers={"Range": "bytes=0-15"},
    )
    assert res_range.status_code == 206
    assert res_range.headers["content-range"] == f"bytes 0-15/{len(video_bytes)}"
    assert res_range.content == video_bytes[:16]
    assert res_range.headers.get("x-content-type-options") == "nosniff"

    # Media route never serves active browser script/markup MIME types
    evil_html = export_dir / "snippet.html"
    evil_html.write_text("<script>alert(1)</script>", encoding="utf-8")
    res_evil_media = client.get(f"/media/exports/{run_id}/snippet.html")
    assert res_evil_media.status_code == 200
    assert res_evil_media.headers["content-type"].startswith("application/octet-stream")
    assert res_evil_media.headers.get("x-content-type-options") == "nosniff"

    evil_svg = export_dir / "icon.svg"
    evil_svg.write_text("<svg></svg>", encoding="utf-8")
    res_svg_media = client.get(f"/media/exports/{run_id}/icon.svg")
    assert res_svg_media.status_code == 200
    assert res_svg_media.headers["content-type"].startswith("application/octet-stream")


def test_s0_s3_structured_edit_reject_regenerate_and_confirm_reuse(
    ui_env: tuple[Settings, str, TestClient],
) -> None:
    _, prj_id, client = ui_env
    res_create = client.post(
        "/runs",
        data={
            "project_id": prj_id,
            "goal": "conversion",
            "audience_ref": "audience_students",
            "primary_selling_point_refs": ["sp_quick_capture"],
            "duration_target_s": "30",
            "platform": "douyin",
            "auto_advance": "true",
        },
        follow_redirects=False,
    )
    run_id = res_create.headers["location"].rsplit("/", 1)[-1]
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    sr_repo = StageRunRepo(db)

    # S1 -> S2 -> approve S2 -> S3 awaiting_review
    client.post(f"/runs/{run_id}/s1/select", data={"option_ids": ["opt_1"]}, follow_redirects=False)
    client.post(f"/runs/{run_id}/stages/S2/approve", data={"note": "ok"}, follow_redirects=False)
    s3_sr = sr_repo.get_latest(run_id, "S3")
    assert s3_sr is not None and s3_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # S3 structured storyboard edit (valid + invalid ui_visible/ai_generated)
    sb_art = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
        (run_id,),
    )
    assert sb_art is not None
    sb = Storyboard.model_validate(store.read_json(sb_art["id"], int(sb_art["active_version"])))

    sb_form: dict[str, Any] = {"bgm_ref": sb.bgm_ref or "", "note": "tweak shot prompt"}
    for idx, shot in enumerate(sb.shots):
        sb_form[f"shot_{idx}_source_type"] = shot.source_type
        sb_form[f"shot_{idx}_asset_id"] = shot.asset_id or ""
        sb_form[f"shot_{idx}_gen_prompt"] = (shot.gen_prompt or "updated prompt") + " v2"
        sb_form[f"shot_{idx}_description"] = shot.description
        sb_form[f"shot_{idx}_duration_s"] = str(shot.duration_s)
        sb_form[f"shot_{idx}_transition"] = shot.transition
        if shot.ui_visible:
            sb_form[f"shot_{idx}_ui_visible"] = "true"
        if shot.source_span:
            sb_form[f"shot_{idx}_span_start_s"] = str(shot.source_span.start_s)
            sb_form[f"shot_{idx}_span_end_s"] = str(shot.source_span.end_s)
            sb_form[f"shot_{idx}_span_speed"] = str(shot.source_span.speed)

    res_sb_edit = client.post(
        f"/runs/{run_id}/stages/S3/edit-storyboard",
        data=sb_form,
        follow_redirects=True,
    )
    assert res_sb_edit.status_code == 200
    assert int(store.get_artifact(sb_art["id"])["active_version"]) == 2

    # Invalid constraint: ai_generated with ui_visible=true -> 422
    bad_sb_form = dict(sb_form)
    bad_sb_form["shot_0_source_type"] = "ai_generated"
    bad_sb_form["shot_0_ui_visible"] = "true"
    res_sb_bad = client.post(f"/runs/{run_id}/stages/S3/edit-storyboard", data=bad_sb_form)
    assert res_sb_bad.status_code == 422

    # Reject S3 rolling back to S2 -> SyncExecutor advances S2 to awaiting_review
    res_rej = client.post(
        f"/runs/{run_id}/stages/S3/reject",
        data={
            "rollback_to": "S2",
            "reason_code": "script_quality",
            "reason_text": "needs punchier hook",
        },
        follow_redirects=False,
    )
    assert res_rej.status_code in (302, 303)
    s2_latest = sr_repo.get_latest(run_id, "S2")
    assert s2_latest is not None
    assert s2_latest["attempt"] == 2
    assert s2_latest["status"] == StageStatus.AWAITING_REVIEW.value

    # Regenerate S2 with feedback -> attempt 3 awaiting_review
    res_regen = client.post(
        f"/runs/{run_id}/stages/S2/regenerate",
        data={"feedback_text": "shorter cta"},
        follow_redirects=False,
    )
    assert res_regen.status_code in (302, 303)
    s2_after_regen = sr_repo.get_latest(run_id, "S2")
    assert s2_after_regen is not None
    assert s2_after_regen["attempt"] == 3
    assert s2_after_regen["status"] == StageStatus.AWAITING_REVIEW.value

    # S0 structured brief edit marks S1/S2 stale; with auto_advance disabled, approve S0 then confirm-reuse S1
    db.execute("UPDATE run SET auto_advance = 0 WHERE id = ?", (run_id,))
    res_s0 = client.post(
        f"/runs/{run_id}/stages/S0/edit-brief",
        data={
            "goal": "awareness",
            "audience_ref": "audience_office",
            "primary_selling_point_refs_text": "sp_sync",
            "duration_target_s": "30",
            "platform": "douyin",
            "language": "zh-CN",
            "note": "switch to sync",
        },
        follow_redirects=True,
    )
    assert res_s0.status_code == 200
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.STALE.value

    res_app_s0 = client.post(f"/runs/{run_id}/stages/S0/approve", data={"note": "s0 ok"}, follow_redirects=False)
    assert res_app_s0.status_code in (302, 303)
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.STALE.value

    res_reuse_s1 = client.post(
        f"/runs/{run_id}/stages/S1/confirm-reuse",
        data={"note": "reuse s1"},
        follow_redirects=True,
    )
    assert res_reuse_s1.status_code == 200
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.APPROVED.value

    # Rerun from S1 via POST /runs/{run_id}/rerun
    res_rerun = client.post(
        f"/runs/{run_id}/rerun",
        data={"from_stage": "S1"},
        follow_redirects=False,
    )
    assert res_rerun.status_code in (302, 303)
    assert sr_repo.get_latest(run_id, "S1")["attempt"] == 2
    assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.AWAITING_REVIEW.value


def test_upload_max_size_and_safe_redirect_target(
    ui_env: tuple[Settings, str, TestClient],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.deps import safe_redirect_target

    assert safe_redirect_target("/runs/123", "/runs") == "/runs/123"
    assert safe_redirect_target("//evil.com", "/runs") == "/runs"
    assert safe_redirect_target("/\\evil.com", "/runs") == "/runs"
    assert safe_redirect_target("https://evil.com", "/runs") == "/runs"

    settings, prj_id, client = ui_env
    db: Database = client.app.state.db
    store: ArtifactStore = client.app.state.store
    run_id = RunRepo(db).create(prj_id, auto_advance=False)
    s4_sr = StageRunRepo(db).create(run_id, "S4", 1, "tr_s4_size")
    StageRunRepo(db).update_status(s4_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    s4_art = store.create_artifact(run_id, "S4", "asset_bundle", "asset_bundle")
    store.add_json_version(s4_art, AssetBundle().model_dump(mode="json"), "ai", "mock", stage_run_id=s4_sr)

    monkeypatch.setattr(settings.output, "max_file_mb", 0.0001)
    res_large = client.post(
        f"/runs/{run_id}/s4/upload",
        data={"shot_id": "shot_1", "note": "too big"},
        files={"file": ("big.mp4", b"0" * 512, "video/mp4")},
    )
    assert res_large.status_code == 413
    assert "exceeds max size" in res_large.text.lower()
