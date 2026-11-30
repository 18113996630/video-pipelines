from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.assetlib.loader import load_library
from app.assetlib.models import AssetLibrary, MediaAsset, PlatformProfile, SellingPoint
from app.compose.subtitles import build_ass_subtitles, resolve_subtitle_style_for_plan
from app.core.config import PathsConfig, Settings
from app.core.prompts import PromptManager
from app.providers.base import FrameText, Transcript, TranscriptSegment, VLMIssue, VLMResult
from app.qc.base import QCContext
from app.qc.registry import QCRegistry
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    Brief,
    ComposedVideo,
    ComposePlan,
    Cta,
    Hook,
    OverlaySpec,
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
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
MINIMAL_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.fixture(autouse=True)
def reset_qc_registry() -> Any:
    QCRegistry.reset()
    yield
    QCRegistry.reset()


def _build_qc_context(
    tmp_path: Path,
    db: Database,
    run_id: str,
    *,
    specs: VideoSpecs | None = None,
    brief: Brief | None = None,
    script: Script | None = None,
    storyboard: Storyboard | None = None,
    bundle: AssetBundle | None = None,
    library: AssetLibrary | None = None,
    overlays: list[OverlaySpec] | None = None,
    ai_label_declared: bool = True,
    ass_content: str | None = None,
    settings: Settings | None = None,
) -> QCContext:
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    lib = library or load_library(REPO_ROOT / "assets" / "flownote")
    cfg = settings or Settings(
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            assets_dir=REPO_ROOT / "assets",
            prompts_dir=REPO_ROOT / "prompts",
            templates_dir=REPO_ROOT / "templates",
            schemas_dir=REPO_ROOT / "schemas",
        )
    )
    prompts = PromptManager(cfg.paths.prompts_dir)

    final_path = tmp_path / "final_a1.mp4"
    if not final_path.exists():
        final_path.write_bytes(b"fake-mp4-video-bytes")
    final_sha = blobs.put_file(final_path)
    preview_path = tmp_path / "preview_a1.mp4"
    preview_path.write_bytes(b"fake-preview-bytes")
    preview_sha = blobs.put_file(preview_path)

    vo_path = tmp_path / "vo.wav"
    vo_path.write_bytes(b"fake-wav")

    scr = script or Script(
        hook=Hook(lines=["三秒抓住注意力"], subtitle="三秒抓住注意力", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["快速记录每一个灵感"],
                subtitle="快速记录每一个灵感",
                duration_s=5.0,
                selling_point_ref=lib.product.selling_points[0].id,
                source_ref=[
                    SourceRef(
                        asset_id="product",
                        asset_version=1,
                        field=f"selling_points.{lib.product.selling_points[0].id}",
                    )
                ],
            ),
            ScriptSegment(
                idx=1,
                lines=["自动整理重点并导出"],
                subtitle="自动整理重点并导出",
                duration_s=5.0,
                selling_point_ref=lib.product.selling_points[0].id,
                source_ref=[
                    SourceRef(
                        asset_id="product",
                        asset_version=1,
                        field=f"selling_points.{lib.product.selling_points[0].id}",
                    )
                ],
            ),
        ],
        cta=Cta(lines=["立即下载体验"], subtitle="立即下载体验", duration_s=3.0),
        total_duration_s=15.0,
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

    bnd = bundle or AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha=blobs.put_file(vo_path),
            audio_path=str(vo_path),
            duration_s=15.0,
            segment_timings=timings,
        ),
        selections={
            "shot_1": ShotSelection(
                shot_id="shot_1",
                resolved_source_type="real_recording",
                asset_ref=lib.media[0].id if lib.media else None,
                blob_sha=final_sha,
                media_path=str(final_path),
                duration_s=7.5,
            ),
            "shot_2": ShotSelection(
                shot_id="shot_2",
                resolved_source_type="real_recording",
                asset_ref=lib.media[0].id if lib.media else None,
                blob_sha=final_sha,
                media_path=str(final_path),
                duration_s=7.5,
            ),
        },
    )

    sb = storyboard or Storyboard(
        shots=[
            Shot(
                id="shot_1",
                order=0,
                duration_s=7.5,
                description="功能演示一",
                shot_type="screen_demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id=lib.media[0].id if lib.media else "rec_demo",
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
                asset_id=lib.media[0].id if lib.media else "rec_demo",
                subtitle_segment_idx=1,
            ),
        ],
        bgm_ref=next((m.id for m in lib.media if m.kind == "audio_bgm" and m.license_status != "unknown"), None),
    )

    br = brief or Brief(
        goal="conversion",
        audience_ref=lib.audiences[0].id,
        primary_selling_point_refs=[lib.product.selling_points[0].id],
        duration_target_s=15.0,
        platform="douyin",
    )

    ass_path = tmp_path / "subtitles.ass"
    plan_overlays = list(overlays) if overlays is not None else [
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
    ]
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
                source_path=str(final_path),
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
                source_path=str(final_path),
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
        overlays=plan_overlays,
        audio_mix=AudioMixSpec(voiceover_path=str(vo_path)),
        ai_label_declared=ai_label_declared,
    )

    if ass_content is None:
        effective_style = resolve_subtitle_style_for_plan(lib.brand.subtitle_style, plan)
        ass_text = build_ass_subtitles(timings, effective_style, 1080, 1920)
    else:
        ass_text = ass_content
    ass_path.write_text(ass_text, encoding="utf-8")

    sp = specs or VideoSpecs(
        width=1080,
        height=1920,
        fps=30.0,
        duration_s=15.0,
        bitrate_kbps=4000.0,
        size_bytes=5_000_000,
        video_codec="h264",
        audio_codec="aac",
    )
    composed = ComposedVideo(
        compose_plan=plan,
        preview_path=str(preview_path),
        preview_blob_sha=preview_sha,
        final_path=str(final_path),
        final_blob_sha=final_sha,
        specs=sp,
    )

    frames_dir = tmp_path / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    frames = []
    for t_s in (1.5, 4.5, 7.5, 10.5, 13.5):
        fp = frames_dir / f"frame_{t_s:.3f}.png"
        fp.write_bytes(MINIMAL_PNG)
        frames.append(fp)

    sr_repo = StageRunRepo(db)
    existing_sr = sr_repo.get_latest(run_id, "S6")
    sr_id = (
        existing_sr["id"]
        if existing_sr is not None
        else sr_repo.create(run_id, "S6", attempt=1, trace_id="tr_qc_check_test")
    )
    return QCContext(
        run_id=run_id,
        stage_run_id=sr_id,
        attempt=1,
        trace_id="tr_qc_check_test",
        settings=cfg,
        db=db,
        artifact_store=store,
        blobs=blobs,
        composed=composed,
        script=scr,
        storyboard=sb,
        bundle=bnd,
        brief=br,
        library=lib,
        frames=frames,
        prompts=prompts,
    )


def _patch_providers(
    qc_ctx: QCContext,
    *,
    transcript: Transcript | None = None,
    ocr_texts: list[FrameText] | None = None,
    vlm_result: VLMResult | None = None,
) -> tuple[MagicMock, MagicMock, MagicMock]:
    mock_asr = MagicMock()
    mock_asr.transcribe.return_value = transcript or Transcript(
        segments=[
            TranscriptSegment(start_s=0.0, end_s=7.5, text="模拟转写段落一"),
            TranscriptSegment(start_s=7.5, end_s=15.0, text="模拟转写段落二"),
        ]
    )
    mock_ocr = MagicMock()
    mock_ocr.read.return_value = ocr_texts if ocr_texts is not None else [
        FrameText(t_s=1.5, texts=["快速记录每一个灵感"], boxes=[(60, 1400, 960, 80)]),
        FrameText(t_s=10.5, texts=["自动整理重点并导出"], boxes=[(60, 1400, 960, 80)]),
    ]
    mock_vlm = MagicMock()
    mock_vlm.inspect.return_value = vlm_result or VLMResult(score=0.92, issues=[])

    class _StubRegistry:
        def get(self, capability: str, stage_key: str | None = None) -> Any:
            return {"asr": mock_asr, "ocr": mock_ocr, "vlm": mock_vlm}[capability]

    qc_ctx._provider_registry = _StubRegistry()
    return mock_asr, mock_ocr, mock_vlm


# ==================== 1. specs ====================


def test_qc_registry_discovers_all_six_builtin_checks() -> None:
    discovered = QCRegistry.discover()
    assert {c.check_id for c in discovered} == {
        "specs",
        "subtitle_asr",
        "subtitle_style",
        "frame_ocr",
        "visual_vlm",
        "compliance",
    }


def test_specs_check_pass_warn_and_fail(
    tmp_path: Path, db: Database, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.qc.checks.specs import check_specs

    assert check_specs.runner is not None
    qc_ctx = _build_qc_context(tmp_path, db, run_id)

    # Normal specs -> pass
    probed = VideoSpecs(
        width=1080,
        height=1920,
        fps=30.0,
        duration_s=15.5,
        bitrate_kbps=4000.0,
        size_bytes=5 * 1024 * 1024,
        video_codec="h264",
        audio_codec="aac",
    )
    monkeypatch.setattr("app.core.media.probe_video_specs", lambda *a, **kw: probed)
    res_pass = check_specs.runner(qc_ctx)
    assert res_pass.check_id == "specs"
    assert res_pass.category == "specs"
    assert res_pass.status == "pass"

    # Duration deviates > ±10% from duration_target_s (15s -> 18.5s = +23.3%), still within [5, 60] -> warn
    probed_warn = probed.model_copy(update={"duration_s": 18.5})
    monkeypatch.setattr("app.core.media.probe_video_specs", lambda *a, **kw: probed_warn)
    res_warn = check_specs.runner(qc_ctx)
    assert res_warn.status == "warn"
    assert any(ev.detail.get("actual_s") == 18.5 and ev.detail.get("target_s") == 15.0 for ev in res_warn.evidence)

    # Resolution mismatch -> fail with actual & expected
    probed_bad_res = probed.model_copy(update={"width": 720, "height": 1280})
    monkeypatch.setattr("app.core.media.probe_video_specs", lambda *a, **kw: probed_bad_res)
    res_bad_res = check_specs.runner(qc_ctx)
    assert res_bad_res.status == "fail"
    assert any(
        ev.detail.get("field") == "resolution"
        and ev.detail.get("actual") == [720, 1280]
        and ev.detail.get("expected") == [1080, 1920]
        for ev in res_bad_res.evidence
    )

    # Exceeds max_file_mb -> fail with actual_mb & max_file_mb
    probed_big = probed.model_copy(update={"size_bytes": 120 * 1024 * 1024})
    monkeypatch.setattr("app.core.media.probe_video_specs", lambda *a, **kw: probed_big)
    res_big = check_specs.runner(qc_ctx)
    assert res_big.status == "fail"
    assert any(
        ev.detail.get("field") == "max_file_mb"
        and ev.detail.get("actual_mb", 0) > 100.0
        and ev.detail.get("max_file_mb") == 100.0
        for ev in res_big.evidence
    )


# ==================== 2. subtitle_asr ====================


def test_subtitle_asr_mock_placeholder_and_similarity(
    tmp_path: Path, db: Database, run_id: str
) -> None:
    from app.qc.checks.subtitle_asr import check_subtitle_asr

    assert check_subtitle_asr.runner is not None
    # Default MockASR synthetic placeholder -> pass
    qc_ctx = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(qc_ctx)
    res_mock = check_subtitle_asr.runner(qc_ctx)
    assert res_mock.check_id == "subtitle_asr"
    assert res_mock.category == "subtitle"
    assert res_mock.status == "pass"

    # Exact reference match -> pass
    qc_ctx_match = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(
        qc_ctx_match,
        transcript=Transcript(
            segments=[
                TranscriptSegment(start_s=0.0, end_s=7.5, text="快速记录每一个灵感"),
                TranscriptSegment(start_s=7.5, end_s=15.0, text="自动整理重点并导出"),
            ]
        ),
    )
    assert check_subtitle_asr.runner(qc_ctx_match).status == "pass"

    # Low similarity (< 0.5) -> fail with mismatched segment & t_s
    qc_ctx_fail = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(
        qc_ctx_fail,
        transcript=Transcript(
            segments=[
                TranscriptSegment(start_s=0.0, end_s=7.5, text="完全无关的错误识别台词"),
                TranscriptSegment(start_s=7.5, end_s=15.0, text="另一段毫无关系的乱讲"),
            ]
        ),
    )
    res_fail = check_subtitle_asr.runner(qc_ctx_fail)
    assert res_fail.status == "fail"
    assert res_fail.score is not None and res_fail.score < 0.5
    assert len(res_fail.evidence) >= 1
    assert any(ev.t_s is not None and "expected" in ev.detail and "actual" in ev.detail for ev in res_fail.evidence)


# ==================== 3. subtitle_style ====================


def test_subtitle_style_pass_warn_and_fail(
    tmp_path: Path, db: Database, run_id: str
) -> None:
    from app.qc.checks.subtitle_style import check_subtitle_style

    assert check_subtitle_style.runner is not None
    # Normal ASS produced with CTA margin lift -> pass
    qc_ctx = _build_qc_context(tmp_path, db, run_id)
    assert check_subtitle_style.runner(qc_ctx).status == "pass"

    # Too many lines (3 > 2) and line length > 16 -> warn + closest frame
    long_ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Hiragino Sans GB,64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,0,2,40,40,480,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:01.00,0:00:05.00,Default,,0,0,0,,第一行超过了十六个字的限制长度啊\\N第二行正常\\N第三行超行数
"""
    qc_ctx_warn = _build_qc_context(tmp_path, db, run_id, ass_content=long_ass)
    res_warn = check_subtitle_style.runner(qc_ctx_warn)
    assert res_warn.status == "warn"
    assert any(ev.frame_path is not None and Path(ev.frame_path).is_file() for ev in res_warn.evidence)

    # MarginV inside bottom safe area (< 320) -> fail + closest frame
    low_margin_ass = long_ass.replace(",480,1", ",100,1").replace(
        "第一行超过了十六个字的限制长度啊\\N第二行正常\\N第三行超行数", "正常短句"
    )
    qc_ctx_safe = _build_qc_context(tmp_path, db, run_id, ass_content=low_margin_ass)
    res_safe = check_subtitle_style.runner(qc_ctx_safe)
    assert res_safe.status == "fail"
    assert any(ev.frame_path is not None and Path(ev.frame_path).is_file() for ev in res_safe.evidence)

    # MarginV=350 passes safe area (320), but overlaps CTA (y=1472 -> 1920-1472=448) during [12, 15] -> fail
    cta_overlap_ass = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Hiragino Sans GB,64,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,3,0,2,40,40,350,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:12.50,0:00:14.50,Default,,0,0,0,,结尾号召字幕
"""
    qc_ctx_cta = _build_qc_context(tmp_path, db, run_id, ass_content=cta_overlap_ass)
    res_cta = check_subtitle_style.runner(qc_ctx_cta)
    assert res_cta.status == "fail"
    assert any(ev.frame_path is not None and Path(ev.frame_path).is_file() for ev in res_cta.evidence)


# ==================== 4. frame_ocr ====================


def test_frame_ocr_pass_and_fail_with_garbled_markers(
    tmp_path: Path, db: Database, run_id: str
) -> None:
    from app.qc.checks.frame_ocr import check_frame_ocr

    assert check_frame_ocr.runner is not None
    qc_ctx = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(qc_ctx)
    res_pass = check_frame_ocr.runner(qc_ctx)
    assert res_pass.check_id == "frame_ocr"
    assert res_pass.category == "visual"
    assert res_pass.status == "pass"

    qc_ctx_bad = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(
        qc_ctx_bad,
        ocr_texts=[
            FrameText(t_s=1.5, texts=["正常文字"], boxes=[(0, 0, 100, 40)]),
            FrameText(t_s=4.5, texts=["出现乱码???文本"], boxes=[(0, 0, 100, 40)]),
            FrameText(t_s=10.5, texts=["编码错误\ufffd占位"], boxes=[(0, 0, 100, 40)]),
        ],
    )
    res_fail = check_frame_ocr.runner(qc_ctx_bad)
    assert res_fail.status == "fail"
    assert len(res_fail.evidence) == 2
    for ev in res_fail.evidence:
        assert ev.t_s in (4.5, 10.5)
        assert ev.frame_path is not None
        assert Path(ev.frame_path).is_file()


# ==================== 5. visual_vlm ====================


def test_visual_vlm_pass_warn_and_fail(
    tmp_path: Path, db: Database, run_id: str
) -> None:
    from app.qc.checks.visual_vlm import check_visual_vlm

    assert check_visual_vlm.runner is not None
    # High score, no issues -> pass
    qc_ctx_pass = _build_qc_context(tmp_path, db, run_id)
    _, _, mock_vlm = _patch_providers(qc_ctx_pass, vlm_result=VLMResult(score=0.92, issues=[]))
    res_pass = check_visual_vlm.runner(qc_ctx_pass)
    assert res_pass.check_id == "visual_vlm"
    assert res_pass.category == "visual"
    assert res_pass.status == "pass"
    assert res_pass.score == 0.92
    assert mock_vlm.inspect.call_count == 1

    # 0.6 <= score < 0.8 or with issues -> warn + real frame_path
    qc_ctx_warn = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(
        qc_ctx_warn,
        vlm_result=VLMResult(score=0.75, issues=[VLMIssue(t_s=4.4, desc="轻微抖动")]),
    )
    res_warn = check_visual_vlm.runner(qc_ctx_warn)
    assert res_warn.status == "warn"
    assert len(res_warn.evidence) == 1
    assert res_warn.evidence[0].frame_path is not None
    assert Path(res_warn.evidence[0].frame_path).is_file()
    assert res_warn.evidence[0].frame_path.endswith("frame_4.500.png")

    # score < 0.6 -> fail
    qc_ctx_fail = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(
        qc_ctx_fail,
        vlm_result=VLMResult(score=0.45, issues=[VLMIssue(t_s=10.2, desc="人物畸变")]),
    )
    res_fail = check_visual_vlm.runner(qc_ctx_fail)
    assert res_fail.status == "fail"
    assert len(res_fail.evidence) == 1
    assert res_fail.evidence[0].frame_path is not None
    assert Path(res_fail.evidence[0].frame_path).is_file()


# ==================== 6. compliance ====================


def test_compliance_rules_licenses_and_ai_labels(
    tmp_path: Path, db: Database, run_id: str
) -> None:
    from app.qc.checks.compliance import check_compliance

    assert check_compliance.runner is not None
    # Clean -> pass (default ai_label_visible=False requires no visible AI overlay)
    qc_ctx = _build_qc_context(tmp_path, db, run_id)
    _patch_providers(qc_ctx)
    res_pass = check_compliance.runner(qc_ctx)
    assert res_pass.check_id == "compliance"
    assert res_pass.category == "compliance"
    assert res_pass.status == "pass"

    # Exaggeration word -> warn
    lib_base = load_library(REPO_ROOT / "assets" / "flownote")
    exag_word = lib_base.compliance.exaggeration_words[0]
    scr_warn = qc_ctx.script.model_copy(
        update={
            "hook": qc_ctx.script.hook.model_copy(update={"lines": [f"这是{exag_word}好用的软件"]})
        }
    )
    qc_ctx_warn = _build_qc_context(tmp_path, db, run_id, script=scr_warn)
    _patch_providers(qc_ctx_warn)
    assert check_compliance.runner(qc_ctx_warn).status == "warn"

    # Banned word -> fail
    banned_word = lib_base.compliance.banned_words[0]
    scr_banned = qc_ctx.script.model_copy(
        update={
            "hook": qc_ctx.script.hook.model_copy(update={"lines": [f"行业{banned_word}应用"]})
        }
    )
    qc_ctx_banned = _build_qc_context(tmp_path, db, run_id, script=scr_banned)
    _patch_providers(qc_ctx_banned)
    assert check_compliance.runner(qc_ctx_banned).status == "fail"

    # Unknown license on media selection -> fail
    unknown_media = MediaAsset(
        id="unknown_clip",
        kind="recording",
        file_ref="media/unknown.mp4",
        license_status="unknown",
    )
    lib_unknown = lib_base.model_copy(update={"media": [*lib_base.media, unknown_media]})
    bnd_unknown = qc_ctx.bundle.model_copy(
        update={
            "selections": {
                **qc_ctx.bundle.selections,
                "shot_1": qc_ctx.bundle.selections["shot_1"].model_copy(update={"asset_ref": "unknown_clip"}),
            }
        }
    )
    qc_ctx_lic = _build_qc_context(tmp_path, db, run_id, library=lib_unknown, bundle=bnd_unknown)
    _patch_providers(qc_ctx_lic)
    assert check_compliance.runner(qc_ctx_lic).status == "fail"

    # ai_label_declared=False when platform requires metadata -> fail
    qc_ctx_no_ai = _build_qc_context(tmp_path, db, run_id, ai_label_declared=False)
    _patch_providers(qc_ctx_no_ai)
    assert check_compliance.runner(qc_ctx_no_ai).status == "fail"

    # ai_label_visible=True without visible AI overlay -> fail; with AI overlay -> pass
    lib_vis = lib_base.model_copy(
        update={
            "compliance": lib_base.compliance.model_copy(
                update={
                    "platform_profiles": {
                        **lib_base.compliance.platform_profiles,
                        "douyin": PlatformProfile(
                            ai_label_visible=True,
                            ai_label_metadata=True,
                            max_duration_s=60.0,
                            min_duration_s=5.0,
                            aspect_ratio="9:16",
                            max_file_mb=100.0,
                        ),
                    }
                }
            )
        }
    )
    qc_ctx_vis_fail = _build_qc_context(tmp_path, db, run_id, library=lib_vis)
    _patch_providers(qc_ctx_vis_fail)
    assert check_compliance.runner(qc_ctx_vis_fail).status == "fail"

    qc_ctx_vis_ok = _build_qc_context(
        tmp_path,
        db,
        run_id,
        library=lib_vis,
        overlays=[
            *qc_ctx.composed.compose_plan.overlays,
            OverlaySpec(kind="watermark", text="AI生成", x=40, y=40, start_s=0.0, end_s=15.0),
        ],
    )
    _patch_providers(qc_ctx_vis_ok)
    assert check_compliance.runner(qc_ctx_vis_ok).status == "pass"

    # Selling point forbidden_phrases -> fail
    sp_with_forbid = SellingPoint(
        id="sp_forbid",
        description="安全记录",
        evidence="本地加密",
        evidence_source="docs",
        claimable=True,
        forbidden_phrases=["绝不丢失"],
    )
    lib_forbid = lib_base.model_copy(
        update={
            "product": lib_base.product.model_copy(
                update={"selling_points": [sp_with_forbid, *lib_base.product.selling_points]}
            )
        }
    )
    scr_forbid = qc_ctx.script.model_copy(
        update={
            "segments": [
                ScriptSegment(
                    idx=0,
                    lines=["数据绝不丢失"],
                    subtitle="数据绝不丢失",
                    duration_s=10.0,
                    selling_point_ref="sp_forbid",
                )
            ],
            "total_duration_s": 15.0,
        }
    )
    qc_ctx_forbid = _build_qc_context(tmp_path, db, run_id, library=lib_forbid, script=scr_forbid)
    _patch_providers(qc_ctx_forbid)
    assert check_compliance.runner(qc_ctx_forbid).status == "fail"
