from __future__ import annotations

import json
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.config import load_settings
from app.core.events import EventType
from app.core.state_machine import RejectReasonCode, StageStatus
from app.orchestrator import QueueExecutor
from app.stages.models import (
    AudioMixSpec,
    ComposedVideo,
    ComposePlan,
    Cta,
    Hook,
    QCCheckResult,
    QCReport,
    Script,
    ScriptSegment,
    Shot,
    Storyboard,
    TimelineItem,
    VideoSpecs,
)
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import (
    EventRepo,
    ModelCallRepo,
    ProjectRepo,
    ReviewRepo,
    RunRepo,
    StageRunRepo,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def reset_registry() -> None:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture()
def cli_env(tmp_path: Path, runner: CliRunner) -> tuple[Path, Path, str, Database]:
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
    init_res = runner.invoke(app, ["--config", str(config_file), "init"])
    assert init_res.exit_code == 0, init_res.output

    db = Database(data_dir / "pipeline.db")
    prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return config_file, data_dir, prj_id, db


def _seed_exportable_run(
    tmp_path: Path,
    config_file: Path,
    db: Database,
    prj_id: str,
    *,
    auto_advance: bool = False,
) -> tuple[str, ArtifactStore, BlobStore]:
    settings = load_settings(config_file)
    blobs = BlobStore(settings.data_path("blobs"))
    store = ArtifactStore(db, settings.data_path("artifacts"), blobs)

    run_id = RunRepo(db).create(prj_id, auto_advance=auto_advance)
    sr_repo = StageRunRepo(db)

    s0_sr = sr_repo.create(run_id, "S0", 1, "tr_s0")
    sr_repo.update_status(s0_sr, StageStatus.APPROVED.value, finished=True)
    s0_art = store.create_artifact(run_id, "S0", "brief", "brief")
    store.add_json_version(
        s0_art,
        {
            "product_name": "FlowNote",
            "platform": "douyin",
            "goal": "install",
            "audience_ref": "asset:audience:pm",
            "primary_selling_point_refs": ["sp_1"],
        },
        "human",
        "owner",
        stage_run_id=s0_sr,
    )

    s2_sr = sr_repo.create(run_id, "S2", 1, "tr_s2")
    sr_repo.update_status(s2_sr, StageStatus.APPROVED.value, finished=True)
    script = Script(
        total_duration_s=6.0,
        hook=Hook(lines=["三秒抓住你"], subtitle="三秒抓住你", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["开会来不及记重点"],
                subtitle="开会来不及记重点",
                selling_point_ref="sp_1",
                duration_s=2.0,
            )
        ],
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
                description="office desk",
                shot_type="b_roll",
                source_type="ai_generated",
                ui_visible=False,
                gen_prompt="office desk close up",
                subtitle_segment_idx=0,
            )
        ]
    )
    s3_art = store.create_artifact(run_id, "S3", "storyboard", "storyboard")
    store.add_json_version(s3_art, storyboard.model_dump(mode="json"), "ai", "mock", stage_run_id=s3_sr)

    video_path = tmp_path / "composed_final.mp4"
    video_path.write_bytes(b"fake-final-video-bytes-for-cli-test")
    video_sha = blobs.put_file(video_path)

    s5_sr = sr_repo.create(run_id, "S5", 1, "tr_s5")
    sr_repo.update_status(s5_sr, StageStatus.APPROVED.value, finished=True)
    composed = ComposedVideo(
        preview_path=str(video_path),
        preview_blob_sha=video_sha,
        final_path=str(video_path),
        final_blob_sha=video_sha,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=3.0,
            bitrate_kbps=1500.0,
            size_bytes=video_path.stat().st_size,
            video_codec="libx264",
            audio_codec="aac",
        ),
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=3.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_1",
                    segment_idx=0,
                    source_path=str(video_path),
                    resolved_source_type="ai_generated",
                    ui_visible=False,
                    source_duration_s=3.0,
                    target_duration_s=3.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=3.0,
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

    return run_id, store, blobs


def test_review_approve_force_and_confirm_reuse(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    tmp_path: Path,
) -> None:
    config_file, _, prj_id, db = cli_env
    run_id, store, _ = _seed_exportable_run(tmp_path, config_file, db, prj_id, auto_advance=False)
    sr_repo = StageRunRepo(db)

    # S6 awaiting_review with failing QC report
    s6_sr = sr_repo.create(run_id, "S6", 1, "tr_s6")
    sr_repo.update_status(s6_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    qc_report = QCReport(
        video_path="composed_final.mp4",
        video_blob_sha="sha_test",
        overall="fail",
        checks=[
            QCCheckResult(
                check_id="qc_specs_check",
                category="specs",
                status="fail",
                message="bitrate too low",
            )
        ],
    )
    s6_art = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    store.add_json_version(s6_art, qc_report.model_dump(mode="json"), "system", "qc", stage_run_id=s6_sr)

    # Without --force, S6 fail report blocks approval
    res_blocked = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S6", "--note", "try"],
    )
    assert res_blocked.exit_code == 1
    assert "force" in res_blocked.output.lower()

    # With --force, S6 approval succeeds and records qc_force_approved
    res_forced = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S6", "--force", "--note", "accepted risk"],
    )
    assert res_forced.exit_code == 0, res_forced.output
    assert "approved stage S6" in res_forced.output
    assert sr_repo.get(s6_sr)["status"] == StageStatus.APPROVED.value
    events = EventRepo(db).list_for_run(run_id)
    assert any(e["type"] == EventType.QC_FORCE_APPROVED for e in events)

    # confirm-reuse on stale S2 when S1 is approved & clean
    run_reuse = RunRepo(db).create(prj_id, auto_advance=False)
    s1_sr = sr_repo.create(run_reuse, "S1", 1, "tr_r1")
    sr_repo.update_status(s1_sr, StageStatus.APPROVED.value, finished=True)
    s1_art = store.create_artifact(run_reuse, "S1", "creative_angles", "creative_angles")
    store.add_json_version(s1_art, {"options": []}, "ai", "mock", stage_run_id=s1_sr)

    s2_sr = sr_repo.create(run_reuse, "S2", 1, "tr_r2")
    sr_repo.update_status(s2_sr, StageStatus.STALE.value, finished=True)
    s2_art = store.create_artifact(run_reuse, "S2", "script", "script")
    store.add_json_version(s2_art, {"title": "ok"}, "ai", "mock", stage_run_id=s2_sr)
    store.mark_stale(s2_art, True)

    res_reuse = runner.invoke(
        app,
        ["--config", str(config_file), "review", "confirm-reuse", run_reuse, "S2", "--note", "still matches"],
    )
    assert res_reuse.exit_code == 0, res_reuse.output
    assert "confirmed reuse for stage S2" in res_reuse.output
    assert sr_repo.get(s2_sr)["status"] == StageStatus.APPROVED.value
    assert store.get_artifact(s2_art)["is_stale"] == 0

    # confirm-reuse error case on non-existent stage
    res_reuse_bad = runner.invoke(
        app,
        ["--config", str(config_file), "review", "confirm-reuse", run_reuse, "S8"],
    )
    assert res_reuse_bad.exit_code == 1


def test_export_command(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_file, _, prj_id, db = cli_env
    run_id, _, _ = _seed_exportable_run(tmp_path, config_file, db, prj_id)

    def fake_extract_frame(
        video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto"
    ) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(MINIMAL_PNG)
        return target

    monkeypatch.setattr("app.services.export.extract_frame", fake_extract_frame)

    out_dir = tmp_path / "custom_export"
    res = runner.invoke(
        app,
        ["--config", str(config_file), "export", run_id, "--out", str(out_dir)],
    )
    assert res.exit_code == 0, res.output
    assert str(out_dir) in res.output
    assert "final.mp4" in res.output
    assert "covers: 3" in res.output
    assert "manifest.json" in res.output
    assert (out_dir / "final.mp4").is_file()
    assert (out_dir / "manifest.json").is_file()
    assert (out_dir / "covers" / "cover_1.png").is_file()

    # Error case: missing run
    res_bad = runner.invoke(app, ["--config", str(config_file), "export", "run_missing"])
    assert res_bad.exit_code == 1


def test_metrics_import_and_add_commands(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    tmp_path: Path,
) -> None:
    config_file, _, prj_id, db = cli_env
    run_id, _, _ = _seed_exportable_run(tmp_path, config_file, db, prj_id)

    good_csv = tmp_path / "metrics_good.csv"
    good_csv.write_text(
        f"run_id,platform,date,impressions,play_3s_rate,completion_rate,ctr,conversions,spend_cny\n"
        f"{run_id},douyin,2026-11-01,1000,0.45,0.20,0.035,12,120.5\n"
        f"{run_id},kuaishou,2026-11-02,800,40%,15%,2.5%,5,60.0\n",
        encoding="utf-8",
    )
    res_imp = runner.invoke(app, ["--config", str(config_file), "metrics", "import", str(good_csv)])
    assert res_imp.exit_code == 0, res_imp.output
    assert "2" in res_imp.output
    rows = db.query("SELECT * FROM metric_record WHERE run_id = ?", (run_id,))
    assert len(rows) == 2

    # Invalid CSV -> exit 1, prints row/column/message, inserts 0 new rows
    bad_csv = tmp_path / "metrics_bad.csv"
    bad_csv.write_text(
        f"run_id,platform,date,impressions,ctr\n"
        f"{run_id},douyin,2026-13-40,-10,1.5\n",
        encoding="utf-8",
    )
    res_bad_imp = runner.invoke(app, ["--config", str(config_file), "metrics", "import", str(bad_csv)])
    assert res_bad_imp.exit_code == 1
    assert "row 2" in res_bad_imp.output
    assert "[date]" in res_bad_imp.output
    assert "[impressions]" in res_bad_imp.output
    assert "[ctr]" in res_bad_imp.output
    rows_after = db.query("SELECT * FROM metric_record WHERE run_id = ?", (run_id,))
    assert len(rows_after) == 2

    # metrics add valid
    res_add = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "metrics",
            "add",
            run_id,
            "--platform",
            "douyin",
            "--date",
            "2026-11-03",
            "--impressions",
            "500",
            "--play-3s-rate",
            "0.5",
            "--completion-rate",
            "0.25",
            "--ctr",
            "0.04",
            "--conversions",
            "8",
            "--spend-cny",
            "45.0",
        ],
    )
    assert res_add.exit_code == 0, res_add.output
    assert "added metric record" in res_add.output
    assert len(db.query("SELECT * FROM metric_record WHERE run_id = ?", (run_id,))) == 3

    # metrics add invalid ctr (> 1.0)
    res_add_bad = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "metrics",
            "add",
            run_id,
            "--platform",
            "douyin",
            "--date",
            "2026-11-04",
            "--ctr",
            "1.5",
        ],
    )
    assert res_add_bad.exit_code == 1


def test_dashboard_command(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    tmp_path: Path,
) -> None:
    config_file, _, prj_id, db = cli_env

    # Empty DB still works cleanly
    res_empty = runner.invoke(app, ["--config", str(config_file), "dashboard"])
    assert res_empty.exit_code == 0, res_empty.output
    assert "N/A" in res_empty.output

    # Populated DB
    run_id, store, _ = _seed_exportable_run(tmp_path, config_file, db, prj_id)
    sr_repo = StageRunRepo(db)
    s2_sr = sr_repo.get_latest(run_id, "S2")
    s5_sr = sr_repo.get_latest(run_id, "S5")
    assert s2_sr is not None and s5_sr is not None

    # Set deterministic durations so S5 is slowest
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ? WHERE id = ?",
        ("2026-11-01T00:00:00+00:00", "2026-11-01T00:00:02+00:00", s2_sr["id"]),
    )
    db.execute(
        "UPDATE stage_run SET started_at = ?, finished_at = ? WHERE id = ?",
        ("2026-11-01T00:00:00+00:00", "2026-11-01T00:00:15+00:00", s5_sr["id"]),
    )
    mc_repo = ModelCallRepo(db)
    mc_repo.create(
        stage_run_id=s2_sr["id"],
        provider="mock",
        model="mock-llm",
        input_digest="h1",
        cache_hit=False,
        cost_cny=1.25,
    )
    ReviewRepo(db).create(
        stage_run_id=s2_sr["id"],
        actor="owner",
        action="reject",
        reason_code=RejectReasonCode.FACT_ERROR.value,
        reason_text="wrong claim",
    )
    s6_sr = sr_repo.create(run_id, "S6", 1, "tr_s6")
    sr_repo.update_status(s6_sr, StageStatus.AWAITING_REVIEW.value, finished=True)
    qc_art = store.create_artifact(run_id, "S6", "qc_report", "qc_report")
    store.add_json_version(
        qc_art,
        QCReport(
            video_path="composed_final.mp4",
            video_blob_sha="sha_test",
            overall="fail",
            checks=[
                QCCheckResult(check_id="qc_subtitle_overlap", category="subtitle", status="fail", message="overlap")
            ],
        ).model_dump(mode="json"),
        "system",
        "qc",
        stage_run_id=s6_sr,
    )
    runner.invoke(
        app,
        ["--config", str(config_file), "metrics", "add", run_id, "--platform", "douyin", "--date", "2026-11-01", "--impressions", "1000", "--conversions", "10", "--spend-cny", "50"],
    )

    res = runner.invoke(app, ["--config", str(config_file), "dashboard"])
    assert res.exit_code == 0, res.output
    assert "S2" in res.output
    assert "S5" in res.output
    assert "fact_error" in res.output
    assert "qc_subtitle_overlap" in res.output
    assert run_id in res.output
    assert "douyin" in res.output

    res_json = runner.invoke(app, ["--config", str(config_file), "dashboard", "--json"])
    assert res_json.exit_code == 0, res_json.output
    parsed_json = json.loads(res_json.output)
    assert parsed_json["most_expensive_stage"]["stage_key"] == "S2"
    assert parsed_json["slowest_stage"]["stage_key"] == "S5"
    assert parsed_json["most_rejected_stage"]["stage_key"] == "S2"
    assert parsed_json["top_rejection_reason"]["reason_code"] == "fact_error"


def test_worker_once_command(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
) -> None:
    config_file, _, prj_id, db = cli_env
    run_id = RunRepo(db).create(prj_id, auto_advance=True)
    sr_repo = StageRunRepo(db)
    s0_sr = sr_repo.create(run_id, "S0", 1, "tr_w1")

    # Seed expired lease on a separate run so recover_expired_leases is exercised too
    run_expired = RunRepo(db).create(prj_id, auto_advance=False)
    exp_sr = sr_repo.create(run_expired, "S0", 1, "tr_exp")
    sr_repo.update_status(exp_sr, StageStatus.RUNNING.value)
    past = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    db.execute(
        "UPDATE stage_run SET lease_owner = 'dead-worker', lease_expires_at = ? WHERE id = ?",
        (past, exp_sr),
    )

    QueueExecutor(db, actor="test").submit_advance(run_id)

    res = runner.invoke(app, ["--config", str(config_file), "worker", "--once"])
    assert res.exit_code == 0, res.output
    assert "recovered 1 expired lease" in res.output
    assert "processed=True" in res.output

    # Expired lease recovered back to pending
    assert sr_repo.get(exp_sr)["status"] == StageStatus.PENDING.value
    # Queued run advanced S0 -> S1 awaiting_review
    s1_sr = sr_repo.get_latest(run_id, "S1")
    assert s1_sr is not None
    assert s1_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Invalid poll interval
    res_bad = runner.invoke(app, ["--config", str(config_file), "worker", "--poll-interval", "0"])
    assert res_bad.exit_code == 1


def test_worker_polling_keyboard_interrupt_and_transient_error_recovery(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_file, _, _, _ = cli_env

    run_calls = 0
    sleep_calls: list[float] = []

    def fake_run_once(_self: Any) -> bool:
        nonlocal run_calls
        run_calls += 1
        if run_calls == 1:
            raise RuntimeError("transient sqlite busy")
        return False

    def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)
        if len(sleep_calls) >= 2:
            raise KeyboardInterrupt()

    monkeypatch.setattr("app.cli.main.SQLiteWorker.run_once", fake_run_once)
    monkeypatch.setattr("app.cli.main.time.sleep", fake_sleep)
    res = runner.invoke(app, ["--config", str(config_file), "worker", "--poll-interval", "0.05"])
    assert res.exit_code == 0, res.output
    assert run_calls == 2
    assert sleep_calls == [0.05, 0.05]
    assert "worker started" in res.output
    assert "worker polling error: transient sqlite busy" in res.output
    assert "worker stopped" in res.output


def test_serve_command_help_and_lazy_import(
    runner: CliRunner,
    cli_env: tuple[Path, Path, str, Database],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_file, _, _, _ = cli_env

    res_help = runner.invoke(app, ["serve", "--help"])
    assert res_help.exit_code == 0, res_help.output
    assert "--host" in res_help.output
    assert "--port" in res_help.output
    assert "--no-worker" in res_help.output

    captured: dict[str, Any] = {}
    fake_app_obj = object()

    fake_uvicorn = types.ModuleType("uvicorn")

    def fake_run(fastapi_app: Any, host: str, port: int) -> None:
        captured["app"] = fastapi_app
        captured["host"] = host
        captured["port"] = port

    fake_uvicorn.run = fake_run  # type: ignore[attr-defined]

    fake_api_pkg = types.ModuleType("app.api")
    fake_api_app = types.ModuleType("app.api.app")

    def fake_create_app(*, settings: Any = None, enable_worker: bool = True) -> Any:
        captured["settings"] = settings
        captured["enable_worker"] = enable_worker
        return fake_app_obj

    fake_api_app.create_app = fake_create_app  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "uvicorn", fake_uvicorn)
    monkeypatch.setitem(sys.modules, "app.api", fake_api_pkg)
    monkeypatch.setitem(sys.modules, "app.api.app", fake_api_app)

    res_serve = runner.invoke(
        app,
        ["--config", str(config_file), "serve", "--host", "0.0.0.0", "--port", "9001", "--no-worker"],
    )
    assert res_serve.exit_code == 0, res_serve.output
    assert captured["app"] is fake_app_obj
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 9001
    assert captured["enable_worker"] is False
    assert captured["settings"] is not None

    # Missing uvicorn / app.api.app yields exit code 1 cleanly
    monkeypatch.setitem(sys.modules, "uvicorn", None)  # type: ignore[arg-type]
    res_missing = runner.invoke(app, ["--config", str(config_file), "serve"])
    assert res_missing.exit_code == 1
