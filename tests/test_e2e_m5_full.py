from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.api.app import create_app
from app.assetlib.loader import import_library, load_library
from app.core.config import Settings, load_settings
from app.core.events import EventType
from app.core.media import MediaInfo
from app.core.state_machine import RunStatus, StageStatus
from app.services.dashboard import DashboardService
from app.stages.models import (
    AssetBundle,
    ExportManifest,
    ExportVideoBundle,
    QCReport,
    VideoSpecs,
)
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ProjectRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)
MINIMAL_WAV = (
    b"RIFF$\x00\x00\x00WAVEfmt \x10\x00\x00\x00\x01\x00\x01\x00"
    b"\x80>\x00\x00\x00}\x00\x00\x02\x00\x10\x00data\x00\x00\x00\x00"
)
MINIMAL_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isomFAKE_VIDEO_PAYLOAD"


@pytest.fixture(autouse=True)
def reset_registry() -> Any:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


def _make_settings(tmp_path: Path) -> Settings:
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
def fake_media_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_resolve_ffmpeg(configured: str = "auto") -> str:
        return "ffmpeg"

    def fake_resolve_ffprobe(configured: str = "auto") -> str:
        return "ffprobe"

    def _payload_for_target(target: Path, tag: str) -> bytes:
        suf = target.suffix.lower()
        if suf == ".png":
            return MINIMAL_PNG
        if suf in {".wav", ".mp3", ".m4a"}:
            return MINIMAL_WAV
        return MINIMAL_MP4 + b":" + tag.encode("utf-8")

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        target = Path(argv[-1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(_payload_for_target(target, "|".join(str(x) for x in argv[:-1])))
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
            duration_s=30.0,
            bitrate_kbps=2400.0,
            size_bytes=path.stat().st_size,
            video_codec="h264",
            audio_codec="aac",
        )

    def fake_extract_frame(
        video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto"
    ) -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(MINIMAL_PNG)
        return target

    monkeypatch.setattr("app.core.ffmpeg.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.core.ffmpeg.resolve_ffprobe", fake_resolve_ffprobe)
    monkeypatch.setattr("app.core.media.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.core.media.probe_media", fake_probe_media)
    monkeypatch.setattr("app.core.media.probe_video_specs", fake_probe_video_specs)
    monkeypatch.setattr("app.core.media.extract_frame", fake_extract_frame)
    monkeypatch.setattr("app.providers.mock.video.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.video.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.providers.mock.tts.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.providers.mock.tts.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.providers.mock.asr.probe_media", fake_probe_media)
    monkeypatch.setattr("app.services.s4_assets.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.services.s4_assets.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.services.s4_assets.probe_media", fake_probe_media)
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", fake_resolve_ffmpeg)
    monkeypatch.setattr("app.compose.ffmpeg_builder.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.qc.runner.extract_frame", fake_extract_frame)
    monkeypatch.setattr("app.services.export.extract_frame", fake_extract_frame)


def test_e2e_m5_full_offline_loop_and_web_ui(
    tmp_path: Path,
    fake_media_tools: None,
) -> None:
    """Full offline Mock S0 -> S8 + Web UI + Export + CSV + Dashboard E2E loop."""
    settings = _make_settings(tmp_path)
    app = create_app(settings=settings, enable_worker=False)

    with TestClient(app) as client:
        db: Database = app.state.db
        store: ArtifactStore = app.state.store
        blobs: BlobStore = app.state.blobs
        sr_repo = StageRunRepo(db)

        # 0. Import FlowNote asset library
        product_dir = Path(settings.paths.assets_dir) / "flownote"
        library = load_library(product_dir)
        prj_id = ProjectRepo(db).create(
            library.product.name, "asset:product:profile", "asset:brand:brand"
        )
        import_library(db, prj_id, library, product_dir, blobs)

        # 1. Create Run via Web UI (S0 auto-approved -> S1 awaiting_review)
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
        run_id = res_create.headers["location"].rsplit("/", 1)[-1]
        assert sr_repo.get_latest(run_id, "S0")["status"] == StageStatus.APPROVED.value
        assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.AWAITING_REVIEW.value

        # 2. S1 select creative option -> S2 awaiting_review
        res_s1 = client.post(
            f"/runs/{run_id}/s1/select",
            data={"option_ids": ["opt_1"]},
            follow_redirects=False,
        )
        assert res_s1.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.AWAITING_REVIEW.value

        # 3. Reject S2 -> rollback S1 (verifies rollback & populates Dashboard rejection stats), then re-approve S1/S2 -> S3
        res_s2_rej = client.post(
            f"/runs/{run_id}/stages/S2/reject",
            data={
                "rollback_to": "S1",
                "reason_code": "creative_weak",
                "reason_text": "Try sharper opening angle",
            },
            follow_redirects=False,
        )
        assert res_s2_rej.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S1")["status"] == StageStatus.AWAITING_REVIEW.value

        res_s1_re = client.post(
            f"/runs/{run_id}/s1/select",
            data={"option_ids": ["opt_1"]},
            follow_redirects=False,
        )
        assert res_s1_re.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S2")["status"] == StageStatus.AWAITING_REVIEW.value

        # Approve S2 -> S3 awaiting_review
        res_s2 = client.post(
            f"/runs/{run_id}/stages/S2/approve",
            data={"note": "script approved"},
            follow_redirects=False,
        )
        assert res_s2.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S3")["status"] == StageStatus.AWAITING_REVIEW.value

        # 4. S3 approve -> S4 awaiting_review
        res_s3 = client.post(
            f"/runs/{run_id}/stages/S3/approve",
            data={"note": "storyboard approved"},
            follow_redirects=False,
        )
        assert res_s3.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S4")["status"] == StageStatus.AWAITING_REVIEW.value

        # 5. S4 select candidate 0 for any unselected shots, then approve -> S5 awaiting_review
        s4_art = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S4' AND slot = 'asset_bundle'",
            (run_id,),
        )
        assert s4_art is not None
        bundle = AssetBundle.model_validate(
            store.read_json(s4_art["id"], int(s4_art["active_version"]))
        )
        for shot_id, candidates in bundle.candidates.items():
            if shot_id not in bundle.selections and candidates:
                res_sel = client.post(
                    f"/runs/{run_id}/s4/select",
                    data={"shot_id": shot_id, "candidate_idx": "0"},
                    follow_redirects=False,
                )
                assert res_sel.status_code in (302, 303)

        res_s4 = client.post(
            f"/runs/{run_id}/stages/S4/approve",
            data={"note": "assets ready"},
            follow_redirects=False,
        )
        assert res_s4.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S5")["status"] == StageStatus.AWAITING_REVIEW.value

        # 6. S5 approve -> S6 awaiting_review (runs real S6 QC runner with mock providers)
        res_s5 = client.post(
            f"/runs/{run_id}/stages/S5/approve",
            data={"note": "compose ready"},
            follow_redirects=False,
        )
        assert res_s5.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S6")["status"] == StageStatus.AWAITING_REVIEW.value

        # Assert S6 QCReport and evidence screenshots exist on disk
        s6_art = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S6' AND slot = 'qc_report'",
            (run_id,),
        )
        assert s6_art is not None
        qc_report = QCReport.model_validate(
            store.read_json(s6_art["id"], int(s6_art["active_version"]))
        )
        assert len(qc_report.checks) >= 6
        assert len(qc_report.extracted_frames) >= 1
        for frame_str in qc_report.extracted_frames:
            frame_p = Path(frame_str)
            assert frame_p.is_file()
            assert frame_p.read_bytes().startswith(b"\x89PNG")

        # 7. S6 approve -> auto-advances S7 & S8 -> Run completed!
        assert qc_report.overall != "fail", f"Expected mock QC not to fail: {qc_report.checks}"
        approve_data: dict[str, str] = {"note": "qc passed", "next": f"/runs/{run_id}/qc", "source": "qc"}
        res_s6 = client.post(
            f"/runs/{run_id}/stages/S6/approve",
            data=approve_data,
            follow_redirects=False,
        )
        assert res_s6.status_code in (302, 303)
        assert sr_repo.get_latest(run_id, "S6")["status"] == StageStatus.APPROVED.value
        assert sr_repo.get_latest(run_id, "S7")["status"] == StageStatus.APPROVED.value
        assert sr_repo.get_latest(run_id, "S8")["status"] == StageStatus.APPROVED.value
        assert RunRepo(db).get(run_id)["status"] == RunStatus.COMPLETED.value

        # Assert S7 ExportVideoBundle and manifest.json full lineage connectivity (S7 -> ... -> S0)
        s7_vid_art = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S7' AND slot = 'final_video'",
            (run_id,),
        )
        s7_man_art = db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S7' AND slot = 'manifest'",
            (run_id,),
        )
        assert s7_vid_art is not None and s7_man_art is not None
        export_bundle = ExportVideoBundle.model_validate(
            store.read_json(s7_vid_art["id"], int(s7_vid_art["active_version"]))
        )
        assert Path(export_bundle.video_path).is_file()
        assert Path(export_bundle.manifest_path).is_file()
        assert len(export_bundle.cover_candidates) >= 1
        for cover in export_bundle.cover_candidates:
            assert Path(cover).is_file()

        manifest = ExportManifest.model_validate_json(
            Path(export_bundle.manifest_path).read_text(encoding="utf-8")
        )
        assert manifest.run_id == run_id

        # Walk lineage_tree to verify connected stage keys from S5 back to S0
        seen_stages: set[str] = set()

        def _collect_stages(node: dict[str, Any]) -> None:
            if node.get("type") == "artifact" and node.get("stage_key"):
                seen_stages.add(str(node["stage_key"]))
            for parent in node.get("parents", []):
                _collect_stages(parent)

        _collect_stages(manifest.lineage_tree)
        assert {"S0", "S1", "S2", "S3", "S4", "S5"}.issubset(seen_stages)

        # 8. Post-publish S8 CSV backfill via Web UI
        csv_bytes = (
            "run_id,platform,date,impressions,play_3s_rate,completion_rate,ctr,conversions,spend_cny\n"
            f"{run_id},douyin,2026-11-30,15000,0.68,0.41,0.055,64,210.0\n"
        ).encode("utf-8")
        res_csv = client.post(
            "/metrics/csv",
            files={"file": ("e2e_metrics.csv", csv_bytes, "text/csv")},
            follow_redirects=False,
        )
        assert res_csv.status_code in (302, 303)
        events = EventRepo(db).list_for_run(run_id)
        assert any(e["type"] == EventType.EXPORT for e in events)
        assert any(e["type"] == EventType.METRIC_INGEST for e in events)
        assert any(e["type"] == EventType.RUN_COMPLETED for e in events)

        # 9. Verify DashboardService four headline answers are populated
        summary = DashboardService(db, store).get_summary()
        assert summary["most_expensive_stage"] is not None
        assert summary["slowest_stage"] is not None
        assert summary["most_rejected_stage"] is not None
        assert summary["top_rejection_reason"] is not None
        assert summary["top_rejection_reason"]["reason_code"] == "creative_weak"
        assert len(summary["qc_checks"]) >= 6
        assert len(summary["runs"]) == 1
        assert summary["runs"][0]["exported"] is True
        assert len(summary["metrics_summary"]) == 1
        assert summary["metrics_summary"][0]["impressions"] == 15000

        # 10. Inspect all Web UI pages return HTTP 200
        pages = [
            "/runs",
            f"/runs/{run_id}",
            f"/runs/{run_id}/partial",
            *[f"/runs/{run_id}/stages/S{i}" for i in range(9)],
            f"/runs/{run_id}/qc",
            f"/runs/{run_id}/export",
            "/metrics",
            "/dashboard",
            "/assets",
        ]
        for url in pages:
            resp = client.get(url)
            assert resp.status_code == 200, f"GET {url} returned {resp.status_code}"
