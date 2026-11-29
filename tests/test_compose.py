from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.assetlib.loader import load_library
from app.assetlib.models import AssetLibrary, SubtitleStyle
from app.compose.ffmpeg_builder import build_ffmpeg_args, execute_compose
from app.compose.planner import build_compose_plan
from app.compose.subtitles import build_ass_subtitles, hex_to_ass_color, wrap_subtitle_lines
from app.compose.templates import ComposeTemplate, load_compose_template
from app.core.config import Settings
from app.core.errors import NotFoundError, PipelineError, ProviderError
from app.core.events import EventRecorder, EventType
from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import extract_frame, probe_video_specs
from app.stages.base import StageContext
from app.stages.models import (
    AssetBundle,
    ComposedVideo,
    Cta,
    Hook,
    Script,
    ScriptSegment,
    SegmentTiming,
    Shot,
    ShotSelection,
    SourceRef,
    SourceSpan,
    Storyboard,
    VideoSpecs,
    VoiceoverTrack,
)
from app.stages.s5_compose import s5_compose_runner
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ProjectRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_settings(tmp_path: Path) -> Settings:
    return Settings(
        paths={
            "data_dir": tmp_path / "data",
            "assets_dir": REPO_ROOT / "assets",
            "prompts_dir": REPO_ROOT / "prompts",
            "templates_dir": REPO_ROOT / "templates",
            "schemas_dir": REPO_ROOT / "schemas",
        }
    )


def _load_flownote(tmp_path: Path) -> tuple[AssetLibrary, Path]:
    product_dir = REPO_ROOT / "assets" / "flownote"
    lib = load_library(product_dir)
    return lib, product_dir


def _make_script(seg_count: int = 2) -> Script:
    segments = [
        ScriptSegment(
            idx=i,
            lines=[f"第{i + 1}段台词文本"],
            subtitle=f"第{i + 1}段字幕文本",
            duration_s=4.0,
            selling_point_ref="sp_quick_capture",
            source_ref=[SourceRef(asset_id="product", asset_version=1, field="selling_points.sp_quick_capture")],
        )
        for i in range(seg_count)
    ]
    total = 2.0 + sum(s.duration_s for s in segments) + 2.0
    return Script(
        hook=Hook(lines=["开场痛点"], subtitle="开场痛点", duration_s=2.0),
        segments=segments,
        cta=Cta(lines=["立即下载 FlowNote"], subtitle="立即下载 FlowNote", duration_s=2.0),
        total_duration_s=total,
    )


def _touch(path: Path, content: bytes = b"MEDIA") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _make_shot(
    shot_id: str,
    order: int,
    duration_s: float,
    seg_idx: int,
    *,
    source_type: str = "real_recording",
    ui_visible: bool = True,
    transition: str = "cut",
) -> Shot:
    if source_type == "ai_generated":
        return Shot(
            id=shot_id,
            order=order,
            duration_s=duration_s,
            description=f"AI镜头 {shot_id}",
            shot_type="broll",
            source_type="ai_generated",
            ui_visible=False,
            asset_id=None,
            gen_prompt="抽象光影流动 禁止出现任何APP界面",
            transition=transition,  # type: ignore[arg-type]
            subtitle_segment_idx=seg_idx,
        )
    return Shot(
        id=shot_id,
        order=order,
        duration_s=duration_s,
        description=f"录屏镜头 {shot_id}",
        shot_type="demo",
        source_type=source_type,  # type: ignore[arg-type]
        ui_visible=ui_visible,
        asset_id="rec_quick_capture",
        source_span=SourceSpan(start_s=0.0, end_s=min(duration_s, 3.0)),
        transition=transition,  # type: ignore[arg-type]
        subtitle_segment_idx=seg_idx,
    )


# ---------------------------------------------------------------------------
# 1. Template loading
# ---------------------------------------------------------------------------


def test_load_compose_template_and_missing_error() -> None:
    tpl = load_compose_template(REPO_ROOT / "templates", "vertical_9x16")
    assert isinstance(tpl, ComposeTemplate)
    assert tpl.id == "vertical_9x16"
    assert tpl.canvas.width == 1080
    assert tpl.canvas.height == 1920
    assert tpl.phone_frame.enabled is True

    with pytest.raises(NotFoundError):
        load_compose_template(REPO_ROOT / "templates", "nonexistent_tpl")


# ---------------------------------------------------------------------------
# 2. ComposePlanner: 1:n timeline alignment, fit_mode, xfade, preflight
# ---------------------------------------------------------------------------


def test_planner_one_to_n_alignment_absorbs_rounding(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    script = _make_script(seg_count=2)

    # Segment 0 split into 3 shots (planned: 1.0, 1.0, 1.0) against real timing 1.0s
    # so 1/3 cannot be represented exactly in decimal -> last shot absorbs error.
    # Segment 1 has 1 shot against timing 3.5s.
    storyboard = Storyboard(
        shots=[
            _make_shot("s1", 0, 1.0, 0, source_type="ai_generated", ui_visible=False),
            _make_shot("s2", 1, 1.0, 0, source_type="ai_generated", ui_visible=False),
            _make_shot("s3", 2, 1.0, 0, source_type="ai_generated", ui_visible=False),
            _make_shot("s4", 3, 2.5, 1, source_type="ai_generated", ui_visible=False),
        ],
        bgm_ref=None,
    )

    vo_path = _touch(tmp_path / "vo.wav", b"RIFF")
    seg0_audio = _touch(tmp_path / "seg0.wav", b"RIFF")
    seg1_audio = _touch(tmp_path / "seg1.wav", b"RIFF")
    media_files = {sid: _touch(tmp_path / f"{sid}.mp4") for sid in ("s1", "s2", "s3", "s4")}

    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=4.5,
            segment_timings=[
                SegmentTiming(segment_idx=0, text="段一", start_s=0.0, end_s=1.0, duration_s=1.0, audio_path=str(seg0_audio)),
                SegmentTiming(segment_idx=1, text="段二", start_s=1.0, end_s=4.5, duration_s=3.5, audio_path=str(seg1_audio)),
            ],
        ),
        selections={
            sid: ShotSelection(
                shot_id=sid,
                resolved_source_type="ai_generated",
                candidate_idx=0,
                blob_sha="b" * 64,
                media_path=str(path),
                duration_s=2.0,
            )
            for sid, path in media_files.items()
        },
    )

    plan = build_compose_plan(
        bundle=bundle,
        storyboard=storyboard,
        script=script,
        library=lib,
        product_dir=product_dir,
        template=tpl,
        settings=settings,
        subtitle_ass_path=tmp_path / "sub.ass",
    )

    seg0_items = [item for item in plan.timeline if item.segment_idx == 0]
    seg1_items = [item for item in plan.timeline if item.segment_idx == 1]
    assert len(seg0_items) == 3
    assert sum(item.target_duration_s for item in seg0_items) == pytest.approx(1.0, abs=1e-9)
    assert seg0_items[0].target_duration_s == pytest.approx(seg0_items[1].target_duration_s, abs=1e-4)
    assert sum(item.target_duration_s for item in seg1_items) == pytest.approx(3.5, abs=1e-9)
    assert plan.total_duration_s == pytest.approx(4.5, abs=1e-9)
    assert plan.timeline[0].start_s == 0.0
    assert plan.timeline[-1].end_s == pytest.approx(4.5, abs=1e-9)


def test_planner_fit_modes_and_ui_visible_resolution(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    script = _make_script(seg_count=4)

    # Targets from segment_timings:
    # seg 0: target=2.0, source=3.0 -> trim
    # seg 1: target=2.8, source=2.0 -> ratio=1.4 <= 1.5 -> slow
    # seg 2: target=4.0, source=2.0 -> ratio=2.0 > 1.5 -> loop (mp4)
    # seg 3: target=4.0, source=2.0 -> ratio=2.0 > 1.5 -> freeze (png)
    # Also test ui_visible ruling: seg 0 is storyboard ui_visible=True + real_recording,
    # while seg 1 is storyboard ui_visible=True but manual_upload -> resolved ui_visible=False!
    storyboard = Storyboard(
        shots=[
            _make_shot("s0", 0, 2.0, 0, source_type="real_recording", ui_visible=True),
            _make_shot("s1", 1, 2.8, 1, source_type="real_recording", ui_visible=True),
            _make_shot("s2", 2, 4.0, 2, source_type="ai_generated", ui_visible=False),
            _make_shot("s3", 3, 4.0, 3, source_type="template", ui_visible=True),
        ],
        bgm_ref="bgm_upbeat",
    )

    vo_path = _touch(tmp_path / "vo.wav", b"RIFF")
    s0_mp4 = _touch(tmp_path / "s0.mp4")
    s1_mp4 = _touch(tmp_path / "s1.mp4")
    s2_mp4 = _touch(tmp_path / "s2.mp4")
    s3_png = _touch(tmp_path / "s3.png")

    timings = [
        SegmentTiming(segment_idx=0, text="a", start_s=0.0, end_s=2.0, duration_s=2.0, audio_path=str(vo_path)),
        SegmentTiming(segment_idx=1, text="b", start_s=2.0, end_s=4.8, duration_s=2.8, audio_path=str(vo_path)),
        SegmentTiming(segment_idx=2, text="c", start_s=4.8, end_s=8.8, duration_s=4.0, audio_path=str(vo_path)),
        SegmentTiming(segment_idx=3, text="d", start_s=8.8, end_s=12.8, duration_s=4.0, audio_path=str(vo_path)),
    ]

    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="v",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=12.8,
            segment_timings=timings,
        ),
        selections={
            "s0": ShotSelection(shot_id="s0", resolved_source_type="real_recording", blob_sha="0" * 64, media_path=str(s0_mp4), duration_s=3.0),
            "s1": ShotSelection(shot_id="s1", resolved_source_type="manual_upload", blob_sha="1" * 64, media_path=str(s1_mp4), duration_s=2.0, is_manual_upload=True),
            "s2": ShotSelection(shot_id="s2", resolved_source_type="ai_generated", candidate_idx=0, blob_sha="2" * 64, media_path=str(s2_mp4), duration_s=2.0),
            "s3": ShotSelection(shot_id="s3", resolved_source_type="template", blob_sha="3" * 64, media_path=str(s3_png), duration_s=2.0),
        },
    )

    plan = build_compose_plan(
        bundle=bundle,
        storyboard=storyboard,
        script=script,
        library=lib,
        product_dir=product_dir,
        template=tpl,
        settings=settings,
        subtitle_ass_path=tmp_path / "sub.ass",
    )

    assert [item.fit_mode for item in plan.timeline] == ["trim", "slow", "loop", "freeze"]
    assert plan.timeline[0].ui_visible is True
    assert plan.timeline[1].ui_visible is False  # manual_upload overrides storyboard ui_visible=True
    assert plan.timeline[2].ui_visible is False
    assert plan.timeline[3].ui_visible is True
    assert plan.audio_mix.bgm_path is not None
    assert Path(plan.audio_mix.bgm_path).name == "bgm_upbeat.m4a"
    overlay_kinds = {o.kind for o in plan.overlays}
    assert {"phone_frame", "logo", "cta"}.issubset(overlay_kinds)


def test_planner_xfade_overlap_compensation_preserves_total_duration(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.compose.xfade_duration_s = 0.4
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    script = _make_script(seg_count=3)

    # Transitions: s0 -> crossfade -> s1 -> slide -> s2
    storyboard = Storyboard(
        shots=[
            _make_shot("s0", 0, 3.0, 0, source_type="ai_generated", ui_visible=False, transition="crossfade"),
            _make_shot("s1", 1, 3.0, 1, source_type="ai_generated", ui_visible=False, transition="slide"),
            _make_shot("s2", 2, 3.0, 2, source_type="ai_generated", ui_visible=False, transition="cut"),
        ],
        bgm_ref=None,
    )
    vo_path = _touch(tmp_path / "vo.wav", b"RIFF")
    timings = [
        SegmentTiming(segment_idx=0, text="a", start_s=0.0, end_s=3.0, duration_s=3.0, audio_path=str(vo_path)),
        SegmentTiming(segment_idx=1, text="b", start_s=3.0, end_s=6.0, duration_s=3.0, audio_path=str(vo_path)),
        SegmentTiming(segment_idx=2, text="c", start_s=6.0, end_s=9.0, duration_s=3.0, audio_path=str(vo_path)),
    ]
    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="v",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=9.0,
            segment_timings=timings,
        ),
        selections={
            f"s{i}": ShotSelection(
                shot_id=f"s{i}",
                resolved_source_type="ai_generated",
                candidate_idx=0,
                blob_sha=str(i) * 64,
                media_path=str(_touch(tmp_path / f"s{i}.mp4")),
                duration_s=4.0,
            )
            for i in range(3)
        },
    )

    plan = build_compose_plan(
        bundle=bundle,
        storyboard=storyboard,
        script=script,
        library=lib,
        product_dir=product_dir,
        template=tpl,
        settings=settings,
        subtitle_ass_path=tmp_path / "sub.ass",
    )

    # s0 gets +0.2 -> 3.2; s1 gets +0.2+0.2 -> 3.4; s2 gets +0.2 -> 3.2
    assert plan.timeline[0].target_duration_s == pytest.approx(3.2, abs=1e-6)
    assert plan.timeline[1].target_duration_s == pytest.approx(3.4, abs=1e-6)
    assert plan.timeline[2].target_duration_s == pytest.approx(3.2, abs=1e-6)
    # Overlaps between adjacent items match xfade_duration_s = 0.4
    assert plan.timeline[0].end_s - plan.timeline[1].start_s == pytest.approx(0.4, abs=1e-6)
    assert plan.timeline[1].end_s - plan.timeline[2].start_s == pytest.approx(0.4, abs=1e-6)
    # Final composed timeline ends cleanly at voiceover total (9.0s)
    assert plan.timeline[-1].end_s == pytest.approx(9.0, abs=1e-6)
    assert plan.total_duration_s == pytest.approx(9.0, abs=1e-6)


def test_planner_preflight_errors_on_missing_files(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    script = _make_script(seg_count=1)
    storyboard = Storyboard(
        shots=[_make_shot("s0", 0, 3.0, 0, source_type="real_recording", ui_visible=True)],
        bgm_ref=None,
    )
    vo_path = _touch(tmp_path / "vo.wav", b"RIFF")
    s0_mp4 = _touch(tmp_path / "s0.mp4")

    # 1. Missing shot selection
    bundle_no_sel = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="v",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=3.0,
            segment_timings=[SegmentTiming(segment_idx=0, text="x", start_s=0.0, end_s=3.0, duration_s=3.0, audio_path=str(vo_path))],
        ),
        selections={},
    )
    with pytest.raises(NotFoundError):
        build_compose_plan(bundle_no_sel, storyboard, script, lib, product_dir, tpl, settings, tmp_path / "sub.ass")

    # 2. Missing shot media file on disk
    bundle_missing_file = bundle_no_sel.model_copy(
        update={
            "selections": {
                "s0": ShotSelection(
                    shot_id="s0",
                    resolved_source_type="real_recording",
                    blob_sha="0" * 64,
                    media_path=str(tmp_path / "does_not_exist.mp4"),
                    duration_s=3.0,
                )
            }
        }
    )
    with pytest.raises(NotFoundError):
        build_compose_plan(bundle_missing_file, storyboard, script, lib, product_dir, tpl, settings, tmp_path / "sub.ass")

    # 3. Missing phone_frame asset when ui_visible=True and phone_frame.enabled=True
    lib_no_frame = lib.model_copy(update={"media": [m for m in lib.media if m.kind != "frame_overlay"]})
    bundle_ok = bundle_no_sel.model_copy(
        update={
            "selections": {
                "s0": ShotSelection(
                    shot_id="s0",
                    resolved_source_type="real_recording",
                    blob_sha="0" * 64,
                    media_path=str(s0_mp4),
                    duration_s=3.0,
                )
            }
        }
    )
    with pytest.raises(PipelineError):
        build_compose_plan(bundle_ok, storyboard, script, lib_no_frame, product_dir, tpl, settings, tmp_path / "sub.ass")

    # 4. Missing BGM ref
    sb_bad_bgm = storyboard.model_copy(update={"bgm_ref": "bgm_missing"})
    with pytest.raises(NotFoundError):
        build_compose_plan(bundle_ok, sb_bad_bgm, script, lib, product_dir, tpl, settings, tmp_path / "sub.ass")

    # 5. Unreferenced segment_timing (storyboard omits segment 1 present in voiceover)
    bundle_extra_timing = bundle_ok.model_copy(
        update={
            "voiceover": bundle_ok.voiceover.model_copy(
                update={
                    "duration_s": 6.0,
                    "segment_timings": [
                        SegmentTiming(segment_idx=0, text="x", start_s=0.0, end_s=3.0, duration_s=3.0, audio_path=str(vo_path)),
                        SegmentTiming(segment_idx=1, text="y", start_s=3.0, end_s=6.0, duration_s=3.0, audio_path=str(vo_path)),
                    ],
                }
            )
        }
    )
    with pytest.raises(PipelineError, match="missing segment_idx=\\[1\\]"):
        build_compose_plan(bundle_extra_timing, storyboard, script, lib, product_dir, tpl, settings, tmp_path / "sub.ass")

    # 6. Empty storyboard.shots
    empty_sb = Storyboard.model_construct(shots=[], bgm_ref=None)
    with pytest.raises(PipelineError, match="no shots"):
        build_compose_plan(bundle_ok, empty_sb, script, lib, product_dir, tpl, settings, tmp_path / "sub.ass")


# ---------------------------------------------------------------------------
# 3. ASS subtitles
# ---------------------------------------------------------------------------


def test_ass_subtitles_colors_wrapping_styles_and_timings() -> None:
    assert hex_to_ass_color("#2F6BFF") == "&H00FF6B2F"
    assert hex_to_ass_color("#FFFFFF") == "&H00FFFFFF"
    assert hex_to_ass_color("#000000") == "&H00000000"

    wrapped = wrap_subtitle_lines("一二三四五六七八九十甲乙丙丁", max_chars_per_line=6)
    assert wrapped == "一二三四五六\\N七八九十甲乙\\N丙丁"

    style = SubtitleStyle(
        font="Hiragino Sans GB",
        size=64,
        color="#2F6BFF",
        outline_color="#112233",
        outline=4,
        margin_v=320,
        max_chars_per_line=8,
    )
    timings = [
        SegmentTiming(segment_idx=0, text="一二三四五六七八九十", start_s=0.0, end_s=2.35, duration_s=2.35, audio_path="a.wav"),
        SegmentTiming(segment_idx=1, text="第二段字幕", start_s=2.35, end_s=5.999, duration_s=3.649, audio_path="b.wav"),
    ]
    ass = build_ass_subtitles(timings, style, 1080, 1920)

    assert "PlayResX: 1080" in ass
    assert "PlayResY: 1920" in ass
    assert "Style: Default,Hiragino Sans GB,64,&H00FF6B2F,&H00FF6B2F,&H00332211," in ass
    assert ",4,0,2,40,40,320,1" in ass
    assert "Dialogue: 0,0:00:00.00,0:00:02.35,Default,,0,0,0,,一二三四五六七八\\N九十" in ass
    assert "Dialogue: 0,0:00:02.35,0:00:06.00,Default,,0,0,0,,第二段字幕" in ass


def test_resolve_subtitle_style_for_plan_avoids_cta_overlap(tmp_path: Path) -> None:
    from app.compose.subtitles import resolve_subtitle_style_for_plan

    _, plan = _build_sample_plan(tmp_path, with_bgm=False, with_phone_frame=False)
    lib, _ = _load_flownote(tmp_path)
    style = lib.brand.subtitle_style
    cta_ov = next(ov for ov in plan.overlays if ov.kind == "cta")

    resolved = resolve_subtitle_style_for_plan(style, plan)
    assert plan.height - resolved.margin_v <= cta_ov.y - 32

    plan_no_cta = plan.model_copy(update={"overlays": [ov for ov in plan.overlays if ov.kind != "cta"]})
    unchanged = resolve_subtitle_style_for_plan(style, plan_no_cta)
    assert unchanged.margin_v == style.margin_v


# ---------------------------------------------------------------------------
# 4. FFmpegBuilder compliance & filter assertions
# ---------------------------------------------------------------------------


def _build_sample_plan(
    tmp_path: Path,
    *,
    with_bgm: bool = True,
    with_phone_frame: bool = True,
    transition: str = "cut",
    ass_name: str = "subtitles'colon:1.ass",
) -> tuple[Settings, Any]:
    settings = _make_settings(tmp_path)
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    script = _make_script(seg_count=2)

    storyboard = Storyboard(
        shots=[
            _make_shot("s0", 0, 3.0, 0, source_type="real_recording", ui_visible=with_phone_frame, transition=transition),
            _make_shot("s1", 1, 3.0, 1, source_type="ai_generated", ui_visible=False, transition="cut"),
        ],
        bgm_ref="bgm_upbeat" if with_bgm else None,
    )
    vo_path = _touch(tmp_path / "vo.wav", b"RIFF")
    s0_mp4 = _touch(tmp_path / "s0.mp4")
    s1_mp4 = _touch(tmp_path / "s1.mp4")

    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="v",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=6.0,
            segment_timings=[
                SegmentTiming(segment_idx=0, text="第一段", start_s=0.0, end_s=3.0, duration_s=3.0, audio_path=str(vo_path)),
                SegmentTiming(segment_idx=1, text="第二段", start_s=3.0, end_s=6.0, duration_s=3.0, audio_path=str(vo_path)),
            ],
        ),
        selections={
            "s0": ShotSelection(
                shot_id="s0",
                resolved_source_type="real_recording" if with_phone_frame else "manual_upload",
                blob_sha="0" * 64,
                media_path=str(s0_mp4),
                duration_s=5.0,
            ),
            "s1": ShotSelection(
                shot_id="s1",
                resolved_source_type="ai_generated",
                candidate_idx=0,
                blob_sha="1" * 64,
                media_path=str(s1_mp4),
                duration_s=1.5,  # triggers loop
            ),
        },
    )
    ass_path = tmp_path / ass_name
    ass_path.write_text(
        build_ass_subtitles(bundle.voiceover.segment_timings, lib.brand.subtitle_style, 1080, 1920),
        encoding="utf-8",
    )
    plan = build_compose_plan(bundle, storyboard, script, lib, product_dir, tpl, settings, ass_path)
    return settings, plan


def test_ffmpeg_builder_final_vs_preview_and_filters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")
    settings, plan = _build_sample_plan(tmp_path, with_bgm=True, with_phone_frame=True, transition="crossfade")

    final_args = build_ffmpeg_args(
        plan,
        tmp_path / "final.mp4",
        crf=settings.output.crf_final,
        watermark_text=None,
        settings=settings,
    )
    preview_args = build_ffmpeg_args(
        plan,
        tmp_path / "preview.mp4",
        crf=settings.output.crf_preview,
        watermark_text=settings.compose.preview_watermark_text,
        settings=settings,
    )

    final_str = " ".join(final_args)
    preview_str = " ".join(preview_args)

    # Final version compliance: no watermark, no visible AI label, crf_final, metadata declaration
    assert settings.compose.preview_watermark_text not in final_str
    assert "AI生成" not in final_str
    assert "AI 生成" not in final_str
    assert ["-crf", str(settings.output.crf_final)] == final_args[final_args.index("-crf") : final_args.index("-crf") + 2]
    assert "comment=ai_label_declared=true" in final_args

    # Preview version: contains preview watermark & crf_preview
    assert settings.compose.preview_watermark_text in preview_str
    assert ["-crf", str(settings.output.crf_preview)] == preview_args[preview_args.index("-crf") : preview_args.index("-crf") + 2]

    # Filter graph assertions
    fc_final = final_args[final_args.index("-filter_complex") + 1]
    assert "sidechaincompress=" in fc_final
    assert "amix=inputs=2:duration=first:normalize=0" in fc_final
    assert "loudnorm=" in fc_final
    assert "xfade=transition=fade:" in fc_final
    assert "overlay=" in fc_final
    assert "phone_frame.png" in final_str
    assert "logo.png" in final_str
    assert "drawbox=" in fc_final
    assert "drawtext=" in fc_final  # CTA drawtext
    assert "between(t," in fc_final
    assert "-stream_loop" in final_args  # loop for s1 & bgm
    assert "ass=filename=" in fc_final
    # Two-pass FFmpeg single-quoted escaping: \\ -> \\\\, : -> \\:, ' -> '\\\\\\''
    assert "subtitles'\\\\\\''colon\\:1.ass'" in fc_final


def _av_get_token(buf: str, start: int, term: str) -> tuple[str, int]:
    """Faithful Python port of FFmpeg libavutil/avstring.c av_get_token."""
    out: list[str] = []
    in_single_quote = False
    i = start
    while i < len(buf):
        ch = buf[i]
        if ch == "'":
            in_single_quote = not in_single_quote
            i += 1
        elif not in_single_quote and ch == "\\" and i + 1 < len(buf):
            out.append(buf[i + 1])
            i += 2
        elif not in_single_quote and ch in term:
            break
        else:
            out.append(ch)
            i += 1
    assert not in_single_quote, f"Unclosed single quote in FFmpeg token: {buf[start:]!r}"
    return "".join(out), i


def _parse_two_pass_filter_options(fc: str, prefix: str) -> dict[str, str]:
    """Run Pass 1 (parse_filter) and Pass 2 (av_opt_set_from_string) on a filter node."""
    start = fc.index(prefix)
    # Advance past leading [input_pad] labels so Pass 1 reads `<filter_name>=<args>`.
    while start < len(fc) and fc[start] == "[":
        start = fc.index("]", start) + 1
    # Pass 1: parse_filter splits on [],;\n
    pass1_filter, end_idx = _av_get_token(fc, start, "[],;\n")
    assert end_idx == len(fc) or fc[end_idx] in "[],;\n"
    _, _, args_str = pass1_filter.partition("=")

    # Pass 2: av_opt_set_from_string splits key=val on :
    options: dict[str, str] = {}
    i = 0
    while i < len(args_str):
        key, i = _av_get_token(args_str, i, "=:")
        assert i < len(args_str) and args_str[i] == "=", f"Expected '=' after option key {key!r} in {args_str!r}"
        val, i = _av_get_token(args_str, i + 1, ":")
        options[key] = val
        if i < len(args_str):
            assert args_str[i] == ":"
            i += 1
    return options


def test_ffmpeg_builder_apostrophe_escaping_in_ass_cta_font_and_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")
    ass_name = "sub'title: [1], a;b.ass"
    settings, plan = _build_sample_plan(
        tmp_path, with_bgm=False, with_phone_frame=False, transition="cut", ass_name=ass_name
    )

    cta_text = "Try FlowNote's AI: 100% [fast], a\\b; ok"
    font_name = "Brand'Sans: Bold"
    wm_text = "User's PREVIEW: [v1], a\\b; ok"

    updated_overlays = []
    for ov in plan.overlays:
        if ov.kind == "cta":
            updated_overlays.append(
                ov.model_copy(update={"text": cta_text, "style": {**ov.style, "font": font_name}})
            )
        elif ov.kind == "watermark":
            updated_overlays.append(
                ov.model_copy(update={"style": {**ov.style, "font": font_name}})
            )
        else:
            updated_overlays.append(ov)
    plan_mod = plan.model_copy(update={"overlays": updated_overlays})

    args = build_ffmpeg_args(
        plan_mod,
        tmp_path / "preview.mp4",
        crf=settings.output.crf_preview,
        watermark_text=wm_text,
        settings=settings,
    )
    fc = args[args.index("-filter_complex") + 1]

    ass_opts = _parse_two_pass_filter_options(fc, "ass=filename=")
    assert ass_opts["filename"] == plan_mod.subtitle_ass_path

    cta_opts = _parse_two_pass_filter_options(fc, "[v_ctabox]drawtext=")[
        "text"
    ], _parse_two_pass_filter_options(fc, "[v_ctabox]drawtext=")["font"]
    assert cta_opts == (cta_text, font_name)

    wm_prefix = "[v_cta]drawtext="
    wm_opts = _parse_two_pass_filter_options(fc, wm_prefix)
    assert wm_opts["text"] == wm_text
    assert wm_opts["font"] == font_name


def test_ffmpeg_builder_no_bgm_no_phone_frame(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")
    settings, plan = _build_sample_plan(tmp_path, with_bgm=False, with_phone_frame=False, transition="cut", ass_name="sub.ass")

    args = build_ffmpeg_args(
        plan,
        tmp_path / "final.mp4",
        crf=settings.output.crf_final,
        watermark_text=None,
        settings=settings,
    )
    fc = args[args.index("-filter_complex") + 1]
    assert "sidechaincompress" not in fc
    assert "amix" not in fc
    assert "loudnorm=" in fc
    assert "concat=n=2:v=1:a=0" in fc
    assert "phone_frame.png" not in " ".join(args)


def test_ffmpeg_builder_slow_freeze_slide_and_builtin_s5(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.stages.builtins import BUILTIN_STAGES

    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")
    settings, plan = _build_sample_plan(tmp_path, with_bgm=False, with_phone_frame=False, transition="slide", ass_name="sub.ass")

    # Mutate plan timeline items to explicitly exercise slow, freeze on video, and slide xfade
    t0 = plan.timeline[0].model_copy(
        update={
            "fit_mode": "slow",
            "source_duration_s": 2.5,
            "target_duration_s": 3.15,
            "start_s": 0.0,
            "end_s": 3.15,
            "transition": "slide",
        }
    )
    t1 = plan.timeline[1].model_copy(
        update={
            "fit_mode": "freeze",
            "source_duration_s": 1.0,
            "target_duration_s": 3.15,
            "start_s": 2.85,
            "end_s": 6.0,
            "transition": "cut",
        }
    )
    plan_mod = plan.model_copy(update={"timeline": [t0, t1]})
    args = build_ffmpeg_args(plan_mod, tmp_path / "final.mp4", crf=20, watermark_text=None, settings=settings)
    fc = args[args.index("-filter_complex") + 1]

    assert "setpts=1.260000*(PTS-STARTPTS)" in fc
    assert "tpad=stop_mode=clone:stop_duration=" in fc
    assert "xfade=transition=slideleft:" in fc

    s5_def = next(s for s in BUILTIN_STAGES if s.key == "S5")
    assert s5_def.output_slots == ["composed_video"]
    assert s5_def.runner is s5_compose_runner


# ---------------------------------------------------------------------------
# 5. execute_compose & s5_compose_runner (mocked media tools)
# ---------------------------------------------------------------------------


def test_execute_compose_and_s5_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _make_settings(tmp_path)
    data_dir = settings.paths.data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    db = Database(data_dir / "pipeline.db")
    db.migrate()
    blobs = BlobStore(data_dir / "blobs")
    store = ArtifactStore(db, data_dir / "artifacts", blobs)
    project_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
    run_id = RunRepo(db).create(project_id=project_id, auto_advance=False)

    script = _make_script(seg_count=2)
    storyboard = Storyboard(
        shots=[
            _make_shot("s0", 0, 3.0, 0, source_type="real_recording", ui_visible=True, transition="crossfade"),
            _make_shot("s1", 1, 3.0, 1, source_type="ai_generated", ui_visible=False, transition="cut"),
        ],
        bgm_ref="bgm_upbeat",
    )
    vo_path = _touch(tmp_path / "vo.wav", b"RIFFVO")
    s0_mp4 = _touch(tmp_path / "s0.mp4", b"MP4_0")
    s1_mp4 = _touch(tmp_path / "s1.mp4", b"MP4_1")
    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="v",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_path),
            duration_s=6.0,
            segment_timings=[
                SegmentTiming(segment_idx=0, text="第一段台词", start_s=0.0, end_s=3.0, duration_s=3.0, audio_path=str(vo_path)),
                SegmentTiming(segment_idx=1, text="第二段台词", start_s=3.0, end_s=6.0, duration_s=3.0, audio_path=str(vo_path)),
            ],
        ),
        selections={
            "s0": ShotSelection(shot_id="s0", resolved_source_type="real_recording", blob_sha="0" * 64, media_path=str(s0_mp4), duration_s=4.0),
            "s1": ShotSelection(shot_id="s1", resolved_source_type="ai_generated", candidate_idx=0, blob_sha="1" * 64, media_path=str(s1_mp4), duration_s=3.0),
        },
    )

    for stage_key, slot, payload in [
        ("S2", "script", script.model_dump(mode="json")),
        ("S3", "storyboard", storyboard.model_dump(mode="json")),
        ("S4", "asset_bundle", bundle.model_dump(mode="json")),
    ]:
        art_id = store.create_artifact(run_id, stage_key, slot, slot)
        store.add_json_version(art_id, payload, created_by_type="agent", created_by=stage_key)

    sr_id = StageRunRepo(db).create(run_id=run_id, stage_key="S5", attempt=1)

    recorded_cmds: list[list[str]] = []

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(argv))
        out = Path(argv[-1])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"MP4:" + out.name.encode("utf-8"))
        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")

    def fake_probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs:
        return VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=6.0,
            bitrate_kbps=2500.0,
            size_bytes=path.stat().st_size,
            video_codec="h264",
            audio_codec="aac",
        )

    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")
    monkeypatch.setattr("app.compose.ffmpeg_builder.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr("app.core.media.probe_video_specs", fake_probe_video_specs)

    ctx = StageContext(
        run_id=run_id,
        stage_run_id=sr_id,
        stage_key="S5",
        attempt=1,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
    )
    res = s5_compose_runner(ctx)
    assert "composed_video" in res.output_payloads

    composed = ComposedVideo.model_validate(res.output_payloads["composed_video"])
    assert Path(composed.final_path).is_file()
    assert Path(composed.preview_path).is_file()
    assert Path(composed.compose_plan.subtitle_ass_path).is_file()
    assert blobs.exists(composed.final_blob_sha)
    assert blobs.exists(composed.preview_blob_sha)
    assert composed.specs.video_codec == "h264"
    assert composed.specs.audio_codec == "aac"
    assert len(recorded_cmds) == 2

    ass_text = Path(composed.compose_plan.subtitle_ass_path).read_text(encoding="utf-8")
    style_match = re.search(r"^Style:\s*Default,.*,(\d+),1$", ass_text, flags=re.MULTILINE)
    assert style_match is not None
    ass_margin_v = int(style_match.group(1))
    cta_ov = next(ov for ov in composed.compose_plan.overlays if ov.kind == "cta")
    assert composed.compose_plan.height - ass_margin_v < cta_ov.y
    assert composed.compose_plan.height - ass_margin_v <= cta_ov.y - 32

    events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.COMPOSE_EXECUTED]
    assert len(events) == 2
    variants = {json.loads(e["payload"])["variant"] for e in events}
    assert variants == {"final", "preview"}


def test_execute_compose_propagates_ffmpeg_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.compose.ffmpeg_builder.resolve_ffmpeg", lambda _: "ffmpeg")

    def failing_run(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        raise ProviderError("ffmpeg exited 1: simulated error")

    monkeypatch.setattr("app.compose.ffmpeg_builder.run_media_tool", failing_run)
    settings, plan = _build_sample_plan(tmp_path, with_bgm=False, with_phone_frame=False)

    with pytest.raises(ProviderError, match="simulated error"):
        execute_compose(plan, tmp_path / "preview.mp4", tmp_path / "final.mp4", settings)


# ---------------------------------------------------------------------------
# 6. Real FFmpeg / ffprobe end-to-end integration test (no silent skipif)
# ---------------------------------------------------------------------------


def test_compose_real_ffmpeg_end_to_end(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    settings.output.width = 540
    settings.output.height = 960
    settings.output.fps = 24
    settings.compose.xfade_duration_s = 0.3

    ffmpeg_bin = resolve_ffmpeg(settings.ffmpeg.binary)
    lib, product_dir = _load_flownote(tmp_path)
    tpl = load_compose_template(settings.paths.templates_dir, "vertical_9x16")
    # Scale template geometry cleanly to 540x960 for fast integration encoding
    tpl = tpl.model_copy(
        update={
            "canvas": {"width": 540, "height": 960, "bg_color": "#0B1220"},
            "phone_frame": {
                "enabled": True,
                "asset_kind": "frame_overlay",
                "box_width": 430,
                "box_height": 750,
                "screen_width": 408,
                "screen_height": 728,
                "x": 55,
                "y": 75,
            },
            "logo": {"width": 60, "height": 60, "margin_x": 0, "margin_y": 0},
            "cta": {"height": 64, "padding_x": 24, "font_size": 24, "bottom_offset": 90},
            "watermark": {"font_size": 20, "x": 30, "y": 130, "alpha": 0.45},
        }
    )

    clip1 = tmp_path / "clip1.mp4"
    clip2 = tmp_path / "clip2.mp4"
    vo_wav = tmp_path / "vo.wav"
    seg1_wav = tmp_path / "seg1.wav"
    seg2_wav = tmp_path / "seg2.wav"

    for path, color, dur in [(clip1, "0x2F6BFF", "2.0"), (clip2, "0x10B981", "1.5")]:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=540x960:r=24:d={dur}",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                str(path),
            ],
            check=True,
            capture_output=True,
        )

    for path, freq, dur in [(seg1_wav, "440", "1.5"), (seg2_wav, "550", "1.5"), (vo_wav, "440", "3.0")]:
        subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={freq}:sample_rate=44100:duration={dur}",
                "-c:a",
                "pcm_s16le",
                str(path),
            ],
            check=True,
            capture_output=True,
        )

    script = _make_script(seg_count=2)
    storyboard = Storyboard(
        shots=[
            _make_shot("s0", 0, 1.5, 0, source_type="real_recording", ui_visible=True, transition="crossfade"),
            _make_shot("s1", 1, 1.5, 1, source_type="ai_generated", ui_visible=False, transition="cut"),
        ],
        bgm_ref="bgm_upbeat",
    )
    bundle = AssetBundle(
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="zh-CN-XiaoxiaoNeural",
            speed=1.0,
            provider="mock",
            blob_sha="a" * 64,
            audio_path=str(vo_wav),
            duration_s=3.0,
            segment_timings=[
                SegmentTiming(segment_idx=0, text="快速记录每条灵感", start_s=0.0, end_s=1.5, duration_s=1.5, audio_path=str(seg1_wav)),
                SegmentTiming(segment_idx=1, text="智能整理更高效", start_s=1.5, end_s=3.0, duration_s=1.5, audio_path=str(seg2_wav)),
            ],
        ),
        selections={
            "s0": ShotSelection(shot_id="s0", resolved_source_type="real_recording", blob_sha="0" * 64, media_path=str(clip1), duration_s=2.0),
            "s1": ShotSelection(shot_id="s1", resolved_source_type="ai_generated", candidate_idx=0, blob_sha="1" * 64, media_path=str(clip2), duration_s=1.5),
        },
    )

    ass_path = tmp_path / "subtitles.ass"
    ass_path.write_text(
        build_ass_subtitles(bundle.voiceover.segment_timings, lib.brand.subtitle_style, settings.output.width, settings.output.height),
        encoding="utf-8",
    )
    plan = build_compose_plan(bundle, storyboard, script, lib, product_dir, tpl, settings, ass_path)

    preview_path = tmp_path / "out" / "preview.mp4"
    final_path = tmp_path / "out" / "final.mp4"
    execute_compose(plan, preview_path, final_path, settings)

    assert preview_path.is_file() and preview_path.stat().st_size > 0
    assert final_path.is_file() and final_path.stat().st_size > 0

    specs = probe_video_specs(final_path, ffprobe_binary=settings.ffmpeg.probe_binary)
    assert specs.width == 540
    assert specs.height == 960
    assert specs.video_codec == "h264"
    assert specs.audio_codec == "aac"
    assert abs(specs.duration_s - bundle.voiceover.duration_s) <= 0.5

    preview_frame = extract_frame(preview_path, 0.5, tmp_path / "frames" / "preview.png", ffmpeg_binary=ffmpeg_bin)
    final_frame = extract_frame(final_path, 0.5, tmp_path / "frames" / "final.png", ffmpeg_binary=ffmpeg_bin)
    assert preview_frame.is_file() and preview_frame.stat().st_size > 0
    assert final_frame.is_file() and final_frame.stat().st_size > 0
