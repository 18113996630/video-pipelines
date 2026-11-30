from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from app.assetlib.loader import load_library
from app.compose.subtitles import build_ass_subtitles, resolve_subtitle_style_for_plan
from app.core.config import PathsConfig, Settings
from app.core.errors import IllegalTransitionError
from app.core.events import EventType
from app.core.media import MediaInfo
from app.core.state_machine import StageStatus
from app.qc.registry import QCRegistry
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.stages.base import StageContext, StageDef, StageResult
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    Brief,
    ComposedVideo,
    ComposePlan,
    Cta,
    Hook,
    OverlaySpec,
    QCReport,
    Script,
    ScriptSegment,
    SegmentTiming,
    Shot,
    ShotSelection,
    SourceRef,
    Storyboard,
    TimelineItem,
    VideoSpecs,
    VoiceoverTrack,
)
from app.stages.registry import StageRegistry
from app.stages.s6_qc import s6_qc_runner
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def reset_registries() -> Any:
    QCRegistry.reset()
    StageRegistry.reset()
    for stage_def in BUILTIN_STAGES:
        StageRegistry.register(stage_def)
    yield
    QCRegistry.reset()
    StageRegistry.reset()


def _seed_upstreams(
    tmp_path: Path,
    db: Database,
    store: ArtifactStore,
    blobs: BlobStore,
    run_id: str,
    *,
    ai_label_declared: bool = True,
) -> ComposedVideo:
    lib = load_library(REPO_ROOT / "assets" / "flownote")
    video_path = tmp_path / "final_a1.mp4"
    video_path.write_bytes(b"fake-final-video-bytes")
    final_sha = blobs.put_file(video_path)
    preview_path = tmp_path / "preview_a1.mp4"
    preview_path.write_bytes(b"fake-preview-bytes")
    preview_sha = blobs.put_file(preview_path)
    vo_path = tmp_path / "vo.wav"
    vo_path.write_bytes(b"fake-vo-wav")
    vo_sha = blobs.put_file(vo_path)

    sp = lib.product.selling_points[0]
    brief = Brief(
        goal="conversion",
        audience_ref=lib.audiences[0].id,
        primary_selling_point_refs=[sp.id],
        duration_target_s=15.0,
        platform="douyin",
    )
    script = Script(
        hook=Hook(lines=["三秒抓住注意力"], subtitle="三秒抓住注意力", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["快速记录每一个灵感"],
                subtitle="快速记录每一个灵感",
                duration_s=5.0,
                selling_point_ref=sp.id,
                source_ref=[SourceRef(asset_id="product", asset_version=1, field=f"selling_points.{sp.id}")],
            ),
            ScriptSegment(
                idx=1,
                lines=["自动整理重点并导出"],
                subtitle="自动整理重点并导出",
                duration_s=5.0,
                selling_point_ref=sp.id,
                source_ref=[SourceRef(asset_id="product", asset_version=1, field=f"selling_points.{sp.id}")],
            ),
        ],
        cta=Cta(lines=["立即下载体验"], subtitle="立即下载体验", duration_s=3.0),
        total_duration_s=15.0,
    )
    media_id = lib.media[0].id
    storyboard = Storyboard(
        shots=[
            Shot(
                id="shot_1",
                order=0,
                duration_s=7.5,
                description="功能演示一",
                shot_type="screen_demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id=media_id,
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_2",
                order=1,
                duration_s=7.5,
                description="功能演示二",
                shot_type="screen_demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id=media_id,
                subtitle_segment_idx=1,
            ),
        ]
    )
    timings = [
        SegmentTiming(
            segment_idx=0,
            text="快速记录每一个灵感",
            start_s=0.0,
            end_s=7.5,
            duration_s=7.5,
            audio_path=str(vo_path),
        ),
        SegmentTiming(
            segment_idx=1,
            text="自动整理重点并导出",
            start_s=7.5,
            end_s=15.0,
            duration_s=7.5,
            audio_path=str(vo_path),
        ),
    ]
    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha=vo_sha,
            audio_path=str(vo_path),
            duration_s=15.0,
            segment_timings=timings,
        ),
        selections={
            "shot_1": ShotSelection(
                shot_id="shot_1",
                resolved_source_type="real_recording",
                asset_ref=media_id,
                blob_sha=final_sha,
                media_path=str(video_path),
                duration_s=7.5,
            ),
            "shot_2": ShotSelection(
                shot_id="shot_2",
                resolved_source_type="real_recording",
                asset_ref=media_id,
                blob_sha=final_sha,
                media_path=str(video_path),
                duration_s=7.5,
            ),
        },
    )

    ass_path = tmp_path / "subs_a1.ass"
    plan = ComposePlan(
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
                source_path=str(video_path),
                resolved_source_type="real_recording",
                ui_visible=True,
                source_duration_s=7.5,
                target_duration_s=7.5,
                fit_mode="trim",
                transition="cut",
                start_s=0.0,
                end_s=7.5,
            ),
            TimelineItem(
                shot_id="shot_2",
                segment_idx=1,
                source_path=str(video_path),
                resolved_source_type="real_recording",
                ui_visible=True,
                source_duration_s=7.5,
                target_duration_s=7.5,
                fit_mode="trim",
                transition="cut",
                start_s=7.5,
                end_s=15.0,
            ),
        ],
        subtitle_ass_path=str(ass_path),
        overlays=[
            OverlaySpec(
                kind="cta",
                text="立即下载体验",
                x=60,
                y=1472,
                width=960,
                height=128,
                start_s=12.0,
                end_s=15.0,
            )
        ],
        audio_mix=AudioMixSpec(voiceover_path=str(vo_path)),
        ai_label_declared=ai_label_declared,
    )
    eff_style = resolve_subtitle_style_for_plan(lib.brand.subtitle_style, plan)
    ass_path.write_text(build_ass_subtitles(timings, eff_style, 1080, 1920), encoding="utf-8")

    composed = ComposedVideo(
        compose_plan=plan,
        preview_path=str(preview_path),
        preview_blob_sha=preview_sha,
        final_path=str(video_path),
        final_blob_sha=final_sha,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=15.0,
            bitrate_kbps=4000.0,
            size_bytes=2 * 1024 * 1024,
            video_codec="h264",
            audio_codec="aac",
        ),
    )

    for stage_key, slot, payload in (
        ("S0", "brief", brief.model_dump(mode="json")),
        ("S2", "script", script.model_dump(mode="json")),
        ("S3", "storyboard", storyboard.model_dump(mode="json")),
        ("S4", "asset_bundle", bundle.model_dump(mode="json")),
        ("S5", "composed_video", composed.model_dump(mode="json")),
    ):
        art_id = store.create_artifact(run_id, stage_key, slot, slot)
        store.add_json_version(art_id, payload, "system", "test")

    return composed


def _patch_media(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_extract_frame(video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto") -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(MINIMAL_PNG)
        return target

    def fake_probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs:
        return VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=15.0,
            bitrate_kbps=4000.0,
            size_bytes=2 * 1024 * 1024,
            video_codec="h264",
            audio_codec="aac",
        )

    def fake_probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
        return MediaInfo(duration_s=15.0, width=1080, height=1920, codec="h264")

    monkeypatch.setattr("app.qc.runner.extract_frame", fake_extract_frame)
    monkeypatch.setattr("app.core.media.probe_video_specs", fake_probe_video_specs)
    monkeypatch.setattr("app.providers.mock.asr.probe_media", fake_probe_media)


def test_s6_qc_runner_produces_complete_report_and_real_png_frames(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_media(monkeypatch)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    settings = Settings(
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            assets_dir=REPO_ROOT / "assets",
            prompts_dir=REPO_ROOT / "prompts",
            templates_dir=REPO_ROOT / "templates",
            schemas_dir=REPO_ROOT / "schemas",
        )
    )
    composed = _seed_upstreams(tmp_path, db, store, blobs, run_id)
    sr_id = StageRunRepo(db).create(run_id, "S6", attempt=1, trace_id="tr_s6_runner")

    ctx = StageContext(
        run_id=run_id,
        stage_run_id=sr_id,
        stage_key="S6",
        attempt=1,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
    )

    result = s6_qc_runner(ctx)
    assert isinstance(result, StageResult)
    assert "qc_report" in result.output_payloads

    report = QCReport.model_validate(result.output_payloads["qc_report"])
    assert report.video_path == composed.final_path
    assert {c.check_id for c in report.checks} == {
        "specs",
        "subtitle_asr",
        "subtitle_style",
        "frame_ocr",
        "visual_vlm",
        "compliance",
    }
    assert report.overall in ("pass", "warn")
    assert len(report.extracted_frames) == settings.qc.sample_frame_count
    for frame_str in report.extracted_frames:
        frame_path = Path(frame_str)
        assert frame_path.is_file()
        assert frame_path.read_bytes().startswith(b"\x89PNG")

    for check in report.checks:
        for ev in check.evidence:
            if ev.frame_path is not None:
                assert Path(ev.frame_path).is_file()

    qc_events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.QC_EXECUTED]
    assert len(qc_events) == 1


def test_s6_orchestrator_pauses_and_gates_fail_without_force(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_media(monkeypatch)
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    settings = Settings(
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            assets_dir=REPO_ROOT / "assets",
            prompts_dir=REPO_ROOT / "prompts",
            templates_dir=REPO_ROOT / "templates",
            schemas_dir=REPO_ROOT / "schemas",
        )
    )
    # ai_label_declared=False triggers compliance fail -> overall == "fail"
    _seed_upstreams(tmp_path, db, store, blobs, run_id, ai_label_declared=False)

    sr_repo = StageRunRepo(db)
    for st in ("S0", "S1", "S2", "S3", "S4", "S5"):
        sr_id = sr_repo.create(run_id, st, attempt=1, trace_id=f"tr_{st}")
        sr_repo.update_status(sr_id, StageStatus.APPROVED.value, finished=True)

    # Replace S7/S8 with harmless stubs so approving S6 can advance without failing S7
    for sdef in BUILTIN_STAGES:
        if sdef.key in ("S7", "S8"):
            StageRegistry.register(
                StageDef(
                    key=sdef.key,
                    order=sdef.order,
                    name=sdef.name,
                    gate_required=sdef.gate_required,
                    optional=sdef.optional,
                    input_keys=sdef.input_keys,
                    output_slots=sdef.output_slots,
                    runner=lambda c, slots=sdef.output_slots: StageResult(
                        output_payloads={slot: {"ok": True} for slot in slots}
                    ),
                )
            )

    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="reviewer")
    orchestrator = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
    )

    s6_sr_id = orchestrator.run_stage(run_id, "S6")
    s6_row = sr_repo.get(s6_sr_id)
    assert s6_row["status"] == StageStatus.AWAITING_REVIEW.value

    qc_art = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S6' AND slot = 'qc_report'",
        (run_id,),
    )
    assert qc_art is not None
    report = QCReport.model_validate(store.read_json(qc_art["id"], int(qc_art["active_version"])))
    assert report.overall == "fail"

    with pytest.raises(IllegalTransitionError, match="force=True"):
        orchestrator.approve(s6_sr_id)

    res = orchestrator.approve(s6_sr_id, note="force pass for test", force=True)
    assert res.new_status == StageStatus.APPROVED
    force_events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.QC_FORCE_APPROVED]
    assert len(force_events) == 1
