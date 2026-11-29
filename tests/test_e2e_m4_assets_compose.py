from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.events import EventType
from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import MediaInfo, extract_frame, probe_video_specs
from app.core.state_machine import StageStatus
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import AssetBundle, Brief, ComposedVideo, Storyboard, VideoSpecs
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, JobRepo, ProjectRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def setup_builtin_stages() -> None:
    StageRegistry.reset()
    for stage_def in BUILTIN_STAGES:
        StageRegistry.register(stage_def)
    yield
    StageRegistry.reset()


def _write_cli_config(tmp_path: Path, data_dir: Path) -> Path:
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
    return config_file


def _parse_run_id(output: str) -> str:
    for line in output.splitlines():
        if "run created:" in line:
            return line.split("run created:")[1].strip().split()[0]
    raise AssertionError(f"Could not parse run_id from output:\n{output}")


def _setup_fake_media(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_resolve_ffmpeg(configured: str = "auto") -> str:
        return "ffmpeg"

    def fake_resolve_ffprobe(configured: str = "auto") -> str:
        return "ffprobe"

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        target = Path(argv[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        sig = "|".join(str(x) for x in argv[:-1]).encode("utf-8")
        target.write_bytes(b"FAKE_MEDIA:" + sig)
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    def fake_probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
        if path.suffix.lower() in {".wav", ".mp3", ".m4a"}:
            return MediaInfo(duration_s=2.5, width=None, height=None, codec="pcm_s16le")
        return MediaInfo(duration_s=3.0, width=1080, height=1920, codec="h264")

    def fake_probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs:
        return VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=10.0,
            bitrate_kbps=2400.0,
            size_bytes=path.stat().st_size,
            video_codec="h264",
            audio_codec="aac",
        )

    monkeypatch.setattr("app.core.ffmpeg.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.core.ffmpeg.resolve_ffprobe", fake_resolve_ffprobe)
    monkeypatch.setattr("app.core.media.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.core.media.probe_media", fake_probe_media)
    monkeypatch.setattr("app.core.media.probe_video_specs", fake_probe_video_specs)
    monkeypatch.setattr("app.providers.mock.video.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.video.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.providers.mock.tts.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.tts.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.services.s4_assets.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.probe_media", fake_probe_media)
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.compose.ffmpeg_builder.run_media_tool", fake_run_media_tool)
    return calls


def test_e2e_m4_cli_s0_to_s5_and_lineage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _setup_fake_media(monkeypatch)
    runner = CliRunner()
    data_dir = tmp_path / "data"
    config_file = _write_cli_config(tmp_path, data_dir)

    res_init = runner.invoke(app, ["--config", str(config_file), "init"])
    assert res_init.exit_code == 0, res_init.output

    db = Database(data_dir / "pipeline.db")
    ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")

    brief_file = tmp_path / "brief.json"
    brief_file.write_text(
        json.dumps({
            "goal": "conversion",
            "audience_ref": "aud_pro",
            "primary_selling_point_refs": ["sp_quick_capture", "sp_ai_organize"],
            "duration_target_s": 30.0,
        }),
        encoding="utf-8",
    )

    # 1. vp run create -> S0 auto-approved, S1 awaiting_review
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0, res_create.output
    run_id = _parse_run_id(res_create.output)

    res_s0 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S0"])
    assert res_s0.exit_code == 0, res_s0.output
    Brief.model_validate_json(res_s0.output)

    # 2. S1 select -> S2 awaiting_review
    res_s1 = runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S1", "--option", "opt_1"],
    )
    assert res_s1.exit_code == 0, res_s1.output
    assert "selected option opt_1" in res_s1.output

    # 3. S2 approve -> S3 awaiting_review
    res_s2 = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S2", "--note", "script ok"],
    )
    assert res_s2.exit_code == 0, res_s2.output
    assert "auto advanced stages: S3" in res_s2.output

    res_s3_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S3"])
    assert res_s3_show.exit_code == 0, res_s3_show.output
    storyboard = Storyboard.model_validate_json(res_s3_show.output)
    ai_shots = [s for s in storyboard.shots if s.source_type == "ai_generated"]
    rec_shots = [s for s in storyboard.shots if s.source_type == "real_recording"]
    assert len(ai_shots) >= 2
    assert len(rec_shots) >= 1

    # 4. S3 approve -> advances to S4 awaiting_review
    res_s3_app = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S3", "--note", "storyboard ok"],
    )
    assert res_s3_app.exit_code == 0, res_s3_app.output
    assert "auto advanced stages: S4" in res_s3_app.output

    res_s4_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    assert res_s4_show.exit_code == 0, res_s4_show.output
    bundle_v1 = AssetBundle.model_validate_json(res_s4_show.output)
    assert bundle_v1.voiceover is not None
    for shot in rec_shots:
        assert shot.id in bundle_v1.selections
    for shot in ai_shots:
        assert shot.id not in bundle_v1.selections
        assert len(bundle_v1.candidates[shot.id]) == 2

    # 5. Approve S4 before selecting ai_generated shots MUST fail cleanly
    res_s4_blocked = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S4"],
    )
    assert res_s4_blocked.exit_code == 1
    assert "unselected" in res_s4_blocked.output
    assert "Traceback (most recent call last)" not in res_s4_blocked.output

    # Verify CLI parameter validation errors exit cleanly without traceback
    manual_mp4 = tmp_path / "manual_upload.mp4"
    manual_mp4.write_bytes(b"FAKE_UPLOAD_MP4")
    for bad_args in [
        ["review", "select", run_id, "S2", "--option", "opt_1"],
        ["review", "select", run_id, "S4", "--pick", "badformat"],
        ["review", "select", run_id, "S4", "--shot", ai_shots[0].id],
        ["review", "upload", run_id, "S3", "--shot", rec_shots[0].id, "--file", str(manual_mp4)],
        ["review", "regenerate", run_id, "S2"],
    ]:
        bad_res = runner.invoke(app, ["--config", str(config_file), *bad_args])
        assert bad_res.exit_code == 1, f"Expected failure for {bad_args}, got: {bad_res.output}"
        assert "Traceback (most recent call last)" not in bad_res.output

    # 6. Select first AI shot with --shot + --candidate
    shot_a, shot_b = ai_shots[0], ai_shots[1]
    res_sel_a = runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S4", "--shot", shot_a.id, "--candidate", "0"],
    )
    assert res_sel_a.exit_code == 0, res_sel_a.output

    res_after_sel_a = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    bundle_after_sel_a = AssetBundle.model_validate_json(res_after_sel_a.output)
    sel_a_before = bundle_after_sel_a.selections[shot_a.id]
    rec_sels_before = {s.id: bundle_after_sel_a.selections[s.id] for s in rec_shots}

    # 7. Local shot regeneration preserves other selections and keeps StageRun.attempt == 1
    s4_sr_before = StageRunRepo(db).get_latest(run_id, "S4")
    assert s4_sr_before is not None
    assert int(s4_sr_before["attempt"]) == 1

    res_regen_shot = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "regenerate",
            run_id,
            "S4",
            "--shot",
            shot_b.id,
            "--feedback",
            "more warm sunset light",
        ],
    )
    assert res_regen_shot.exit_code == 0, res_regen_shot.output

    s4_sr_after_regen = StageRunRepo(db).get_latest(run_id, "S4")
    assert s4_sr_after_regen is not None
    assert int(s4_sr_after_regen["attempt"]) == 1
    assert s4_sr_after_regen["status"] == StageStatus.AWAITING_REVIEW.value
    assert StageRunRepo(db).get_latest(run_id, "S5") is None

    res_after_regen = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    bundle_after_regen = AssetBundle.model_validate_json(res_after_regen.output)
    assert bundle_after_regen.selections[shot_a.id] == sel_a_before
    for s in rec_shots:
        assert bundle_after_regen.selections[s.id] == rec_sels_before[s.id]
    shot_b_jobs = [
        j for j in JobRepo(db).list_for_stage_run(s4_sr_before["id"]) if j["sub_key"] == f"shot:{shot_b.id}"
    ]
    assert len(shot_b_jobs) == 2

    # 8. Local voiceover regeneration keeps selections and attempt == 1
    res_regen_vo = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "regenerate",
            run_id,
            "S4",
            "--voiceover",
            "--voice",
            "zh-CN-YunxiNeural",
            "--speed",
            "1.1",
        ],
    )
    assert res_regen_vo.exit_code == 0, res_regen_vo.output
    s4_sr_after_vo = StageRunRepo(db).get_latest(run_id, "S4")
    assert s4_sr_after_vo is not None
    assert int(s4_sr_after_vo["attempt"]) == 1

    res_after_vo = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    bundle_after_vo = AssetBundle.model_validate_json(res_after_vo.output)
    assert bundle_after_vo.voiceover is not None
    assert bundle_after_vo.voiceover.voice == "zh-CN-YunxiNeural"
    assert bundle_after_vo.voiceover.speed == pytest.approx(1.1)
    assert bundle_after_vo.selections[shot_a.id] == sel_a_before

    # 9. Batch --pick + vp review upload replacement
    batch_picks: list[str] = ["--pick", f"{shot_a.id}=1"]
    for s in ai_shots[1:]:
        batch_picks.extend(["--pick", f"{s.id}=0"])
    res_batch = runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S4", *batch_picks],
    )
    assert res_batch.exit_code == 0, res_batch.output

    res_upload = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "upload",
            run_id,
            "S4",
            "--shot",
            shot_b.id,
            "--file",
            str(manual_mp4),
            "--note",
            "manual replacement clip",
        ],
    )
    assert res_upload.exit_code == 0, res_upload.output

    res_after_upload = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    bundle_ready = AssetBundle.model_validate_json(res_after_upload.output)
    assert bundle_ready.selections[shot_a.id].candidate_idx == 1
    assert bundle_ready.selections[shot_b.id].is_manual_upload is True
    assert bundle_ready.selections[shot_b.id].resolved_source_type == "manual_upload"

    # S3 storyboard remains untouched
    s3_art_row = db.query_one(
        "SELECT id, active_version, is_stale FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
        (run_id,),
    )
    assert s3_art_row is not None
    assert int(s3_art_row["active_version"]) == 1
    assert int(s3_art_row["is_stale"]) == 0

    # 10. Approve S4 -> auto-advances S5 and pauses at awaiting_review
    res_s4_app = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S4", "--note", "assets ready"],
    )
    assert res_s4_app.exit_code == 0, res_s4_app.output
    assert "approved stage S4" in res_s4_app.output
    assert "auto advanced stages: S5" in res_s4_app.output

    s5_sr = StageRunRepo(db).get_latest(run_id, "S5")
    assert s5_sr is not None
    assert s5_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # 11. Verify S5 ComposedVideo output, files, blobs, events, and specs
    res_s5_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S5"])
    assert res_s5_show.exit_code == 0, res_s5_show.output
    composed = ComposedVideo.model_validate_json(res_s5_show.output)
    assert Path(composed.preview_path).is_file()
    assert Path(composed.final_path).is_file()
    assert Path(composed.compose_plan.subtitle_ass_path).is_file()
    assert len(composed.compose_plan.timeline) == len(storyboard.shots)

    blobs = BlobStore(data_dir / "blobs")
    assert blobs.exists(composed.preview_blob_sha)
    assert blobs.exists(composed.final_blob_sha)
    assert composed.specs.width == 1080
    assert composed.specs.height == 1920
    assert composed.specs.video_codec == "h264"
    assert composed.specs.audio_codec == "aac"
    assert composed.specs.duration_s > 0

    compose_events = [
        e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.COMPOSE_EXECUTED
    ]
    assert {json.loads(e["payload"])["variant"] for e in compose_events} == {"final", "preview"}
    assert len(calls) >= 2

    # 12. Verify full lineage from S5 back through S4 -> S3 -> S2 -> S1 -> S0
    store = ArtifactStore(db, data_dir / "artifacts", blobs)
    s5_art = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S5' AND slot = 'composed_video'",
        (run_id,),
    )
    assert s5_art is not None
    upstream = store.trace_upstream(s5_art["id"], int(s5_art["active_version"]))
    upstream_ids = {p.parent_id for p in upstream}

    for stage_key, slot in [
        ("S0", "brief"),
        ("S1", "creative_angles"),
        ("S2", "script"),
        ("S3", "storyboard"),
        ("S4", "asset_bundle"),
    ]:
        art = db.query_one(
            "SELECT id FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (run_id, stage_key, slot),
        )
        assert art is not None
        assert art["id"] in upstream_ids


def test_e2e_m4_real_ffmpeg_s0_to_s5(tmp_path: Path) -> None:
    """Real unmocked S0 -> S5 CLI walkthrough with ffprobe spec verification (requires working ffmpeg-full)."""
    runner = CliRunner()
    data_dir = tmp_path / "data"
    config_file = _write_cli_config(tmp_path, data_dir)

    res_init = runner.invoke(app, ["--config", str(config_file), "init"])
    assert res_init.exit_code == 0, res_init.output

    db = Database(data_dir / "pipeline.db")
    ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")

    brief_file = tmp_path / "brief.json"
    brief_file.write_text(
        json.dumps({
            "goal": "conversion",
            "audience_ref": "aud_pro",
            "primary_selling_point_refs": ["sp_quick_capture", "sp_ai_organize"],
            "duration_target_s": 16.0,
        }),
        encoding="utf-8",
    )

    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0, res_create.output
    run_id = _parse_run_id(res_create.output)

    assert runner.invoke(
        app, ["--config", str(config_file), "review", "select", run_id, "S1", "--option", "opt_1"]
    ).exit_code == 0
    assert runner.invoke(
        app, ["--config", str(config_file), "review", "approve", run_id, "S2"]
    ).exit_code == 0
    assert runner.invoke(
        app, ["--config", str(config_file), "review", "approve", run_id, "S3"]
    ).exit_code == 0

    res_s4_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S4"])
    assert res_s4_show.exit_code == 0, res_s4_show.output
    bundle = AssetBundle.model_validate_json(res_s4_show.output)
    missing_ai = [sid for sid in bundle.candidates if sid not in bundle.selections]
    assert len(missing_ai) >= 2

    # Pick first AI shot from candidates and upload a real lavfi mp4 for remaining AI shots
    assert runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S4", "--shot", missing_ai[0], "--candidate", "0"],
    ).exit_code == 0

    ffmpeg_bin = resolve_ffmpeg("auto")
    real_upload = tmp_path / "real_upload.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=0x10B981:s=1080x1920:r=30:d=2.0",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(real_upload),
        ],
        check=True,
        capture_output=True,
    )
    for sid in missing_ai[1:]:
        assert runner.invoke(
            app,
            [
                "--config",
                str(config_file),
                "review",
                "upload",
                run_id,
                "S4",
                "--shot",
                sid,
                "--file",
                str(real_upload),
                "--note",
                "real lavfi upload",
            ],
        ).exit_code == 0

    res_s4_app = runner.invoke(
        app, ["--config", str(config_file), "review", "approve", run_id, "S4"]
    )
    assert res_s4_app.exit_code == 0, res_s4_app.output
    assert "auto advanced stages: S5" in res_s4_app.output

    res_s5_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S5"])
    assert res_s5_show.exit_code == 0, res_s5_show.output
    composed = ComposedVideo.model_validate_json(res_s5_show.output)

    preview_path = Path(composed.preview_path)
    final_path = Path(composed.final_path)
    assert preview_path.is_file() and preview_path.stat().st_size > 0
    assert final_path.is_file() and final_path.stat().st_size > 0

    real_specs = probe_video_specs(final_path)
    assert real_specs.width == 1080
    assert real_specs.height == 1920
    assert real_specs.video_codec == "h264"
    assert real_specs.audio_codec == "aac"
    assert real_specs.fps == pytest.approx(30.0)
    assert real_specs.duration_s == pytest.approx(composed.specs.duration_s, abs=0.1)
    assert abs(real_specs.duration_s - composed.compose_plan.total_duration_s) <= 0.5

    preview_specs = probe_video_specs(preview_path)
    assert preview_specs.width == 1080
    assert preview_specs.height == 1920
    assert preview_specs.video_codec == "h264"

    frame = extract_frame(final_path, 0.5, tmp_path / "final_frame.png", ffmpeg_binary=ffmpeg_bin)
    assert frame.is_file() and frame.stat().st_size > 0


def test_cli_s4_local_regen_failure_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _setup_fake_media(monkeypatch)
    runner = CliRunner()
    data_dir = tmp_path / "data"
    config_file = _write_cli_config(tmp_path, data_dir)

    assert runner.invoke(app, ["--config", str(config_file), "init"]).exit_code == 0
    db = Database(data_dir / "pipeline.db")
    ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")

    brief_file = tmp_path / "brief.json"
    brief_file.write_text(
        json.dumps({
            "goal": "conversion",
            "audience_ref": "aud_pro",
            "primary_selling_point_refs": ["sp_quick_capture", "sp_ai_organize"],
            "duration_target_s": 16.0,
        }),
        encoding="utf-8",
    )
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0, res_create.output
    run_id = _parse_run_id(res_create.output)

    assert runner.invoke(
        app, ["--config", str(config_file), "review", "select", run_id, "S1", "--option", "opt_1"]
    ).exit_code == 0
    assert runner.invoke(
        app, ["--config", str(config_file), "review", "approve", run_id, "S2"]
    ).exit_code == 0
    assert runner.invoke(
        app, ["--config", str(config_file), "review", "approve", run_id, "S3"]
    ).exit_code == 0

    res_s3 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S3"])
    storyboard = Storyboard.model_validate_json(res_s3.output)
    ai_shot = next(s for s in storyboard.shots if s.source_type == "ai_generated")

    from app.providers.mock.tts import MockTTS
    from app.providers.mock.video import MockVideoGen

    def failing_video_gen(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("video gen outage during regen")

    def failing_tts(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("tts outage during regen")

    monkeypatch.setattr(MockVideoGen, "generate", failing_video_gen)
    res_shot_fail = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "regenerate",
            run_id,
            "S4",
            "--shot",
            ai_shot.id,
            "--feedback",
            "retry",
        ],
    )
    assert res_shot_fail.exit_code == 1
    assert "video gen outage during regen" in res_shot_fail.output
    assert "Traceback (most recent call last)" not in res_shot_fail.output

    monkeypatch.setattr(MockTTS, "synthesize", failing_tts)
    res_vo_fail = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "regenerate",
            run_id,
            "S4",
            "--voiceover",
            "--voice",
            "zh-CN-YunxiNeural",
        ],
    )
    assert res_vo_fail.exit_code == 1
    assert "tts outage during regen" in res_vo_fail.output
    assert "Traceback (most recent call last)" not in res_vo_fail.output
