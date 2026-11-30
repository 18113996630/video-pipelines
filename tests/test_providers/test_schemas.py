import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    Brief,
    ComposedVideo,
    ComposePlan,
    CreativeDirections,
    CreativeOption,
    Cta,
    ExportManifest,
    ExportVideoBundle,
    FactCheckIssue,
    FactCheckReport,
    Hook,
    MetricEntry,
    MetricsBatch,
    OverlaySpec,
    QCCheckResult,
    QCEvidence,
    QCReport,
    RecordingClip,
    Script,
    ScriptSegment,
    SegmentTiming,
    Shot,
    ShotCandidate,
    ShotSelection,
    SourceRef,
    Storyboard,
    TimelineItem,
    VideoSpecs,
    VoiceoverTrack,
)
from scripts.export_schemas import export_schemas


def make_source_ref(selling_point_id: str = "sp_quick_capture") -> SourceRef:
    return SourceRef(asset_id="asset_demo_product", asset_version=1, field=f"selling_points.{selling_point_id}")


def make_script() -> Script:
    return Script(
        hook=Hook(lines=["灵感总是溜走？"], subtitle="灵感总是溜走？", duration_s=2.5),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["语音/文字 3 秒快速记录"],
                subtitle="3 秒快速记录",
                duration_s=12.0,
                selling_point_ref="sp_quick_capture",
                source_ref=[make_source_ref()],
                visual_hint="真实录屏：快速记录",
            ),
            ScriptSegment(
                idx=1,
                lines=["AI 自动归类与摘要"],
                subtitle="AI 自动整理",
                duration_s=12.5,
                selling_point_ref="sp_ai_organize",
                source_ref=[make_source_ref("sp_ai_organize")],
                visual_hint="真实录屏：AI 整理",
            ),
        ],
        cta=Cta(lines=["现在下载试试"], subtitle="现在下载试试", duration_s=3.0, source_ref=None),
        total_duration_s=30.0,
    )


def make_storyboard() -> Storyboard:
    return Storyboard(
        shots=[
            Shot(
                id="shot_01",
                order=0,
                duration_s=3.0,
                description="打开 APP 快速记录",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="asset_demo_rec_capture",
                source_span={"start_s": 0.0, "end_s": 3.0},
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_02",
                order=1,
                duration_s=3.0,
                description="抽象渐变背景过渡",
                shot_type="broll",
                source_type="ai_generated",
                ui_visible=False,
                gen_prompt="柔和渐变背景。禁止出现任何 APP 界面/屏幕/UI 文字。",
                subtitle_segment_idx=1,
            ),
        ],
        bgm_ref="asset_demo_bgm",
    )


def test_script_round_trip() -> None:
    script = make_script()
    restored = Script.model_validate(json.loads(script.model_dump_json()))
    assert restored == script


def test_storyboard_round_trip() -> None:
    storyboard = make_storyboard()
    restored = Storyboard.model_validate(json.loads(storyboard.model_dump_json()))
    assert restored == storyboard


def test_script_total_duration_mismatch_rejected() -> None:
    payload = make_script().model_dump()
    payload["total_duration_s"] = 40.0
    with pytest.raises(ValidationError):
        Script.model_validate(payload)


def test_script_segment_idx_gap_rejected() -> None:
    payload = make_script().model_dump()
    payload["segments"][1]["idx"] = 5
    with pytest.raises(ValidationError):
        Script.model_validate(payload)


def test_hook_over_three_seconds_rejected() -> None:
    payload = make_script().model_dump()
    payload["hook"]["duration_s"] = 3.5
    with pytest.raises(ValidationError):
        Script.model_validate(payload)


def test_ui_visible_ai_generated_rejected() -> None:
    payload = make_storyboard().model_dump()
    payload["shots"][1]["ui_visible"] = True
    with pytest.raises(ValidationError):
        Storyboard.model_validate(payload)


def test_ai_generated_without_gen_prompt_rejected() -> None:
    payload = make_storyboard().model_dump()
    payload["shots"][1]["gen_prompt"] = None
    with pytest.raises(ValidationError):
        Storyboard.model_validate(payload)


def test_real_recording_without_asset_id_rejected() -> None:
    payload = make_storyboard().model_dump()
    payload["shots"][0]["asset_id"] = None
    with pytest.raises(ValidationError):
        Storyboard.model_validate(payload)


def test_storyboard_segment_coverage_gap_rejected() -> None:
    payload = make_storyboard().model_dump()
    payload["shots"][1]["subtitle_segment_idx"] = 2
    with pytest.raises(ValidationError):
        Storyboard.model_validate(payload)


def test_export_schemas_writes_all_models(tmp_path: Path) -> None:
    written = export_schemas(tmp_path)
    names = {path.stem for path in written}
    assert names == {
        "asset_bundle",
        "brief",
        "composed_video",
        "creative_directions",
        "export_manifest",
        "export_video_bundle",
        "fact_check_report",
        "metrics_batch",
        "qc_report",
        "script",
        "storyboard",
        "product_profile",
        "brand_kit",
        "media_asset",
        "user_review",
        "audience_scene",
        "compliance_rules",
    }
    script_schema = json.loads((tmp_path / "script.json").read_text(encoding="utf-8"))
    assert script_schema["title"] == "Script"
    assert {"hook", "segments", "cta", "total_duration_s"} <= set(script_schema["properties"])
    storyboard_schema = json.loads((tmp_path / "storyboard.json").read_text(encoding="utf-8"))
    assert "shots" in storyboard_schema["properties"]


def test_brief_validation() -> None:
    valid_brief = Brief(
        goal="awareness",
        audience_ref="aud_pro",
        primary_selling_point_refs=["sp_quick_capture"],
        duration_target_s=30.0,
        platform="douyin",
    )
    assert valid_brief.goal == "awareness"
    assert valid_brief.language == "zh-CN"

    # Invalid: empty primary_selling_point_refs
    with pytest.raises(ValidationError):
        Brief(
            goal="conversion",
            audience_ref="aud_pro",
            primary_selling_point_refs=[],
        )

    # Invalid: > 3 selling points
    with pytest.raises(ValidationError):
        Brief(
            goal="conversion",
            audience_ref="aud_pro",
            primary_selling_point_refs=["sp1", "sp2", "sp3", "sp4"],
        )

    # Invalid: duration <= 0
    with pytest.raises(ValidationError):
        Brief(
            goal="conversion",
            audience_ref="aud_pro",
            primary_selling_point_refs=["sp1"],
            duration_target_s=0,
        )


def test_creative_directions_validation() -> None:
    valid_directions = CreativeDirections(
        options=[
            CreativeOption(
                id="opt_1",
                hook_type="pain_point",
                narrative_structure="痛点-方案-号召",
                target_emotion="共鸣",
                selling_point_refs=["sp_quick_capture"],
            )
        ]
    )
    assert len(valid_directions.options) == 1
    assert valid_directions.selected_option_ids == []

    # Invalid: empty options
    with pytest.raises(ValidationError):
        CreativeDirections(options=[])

    # Invalid: empty selling_point_refs in option
    with pytest.raises(ValidationError):
        CreativeOption(
            id="opt_invalid",
            hook_type="pain_point",
            narrative_structure="结构",
            target_emotion="共鸣",
            selling_point_refs=[],
        )


def test_fact_check_report_summary() -> None:
    # Passed with no issues
    empty_report = FactCheckReport()
    assert empty_report.passed is True
    assert empty_report.total_errors == 0
    assert empty_report.total_warnings == 0

    # With warning only -> still passed
    warn_report = FactCheckReport(
        issues=[
            FactCheckIssue(
                severity="warn",
                segment_idx=0,
                rule_id="duration_deviation",
                message="Duration deviation > 10%",
            )
        ]
    )
    assert warn_report.passed is True
    assert warn_report.total_warnings == 1
    assert warn_report.total_errors == 0

    # With error -> passed is False
    err_report = FactCheckReport(
        issues=[
            FactCheckIssue(
                severity="error",
                segment_idx=0,
                rule_id="banned_word",
                message="Found banned word",
            )
        ]
    )
    assert err_report.passed is False
    assert err_report.total_errors == 1


def test_asset_bundle_and_composed_video_round_trip() -> None:
    bundle = AssetBundle(
        candidates={
            "shot_02": [
                ShotCandidate(
                    candidate_idx=0,
                    provider="mock",
                    model="mock-video",
                    params={"seed": 100},
                    seed=100,
                    blob_sha="a" * 64,
                    video_path="/tmp/cand_0.mp4",
                    duration_s=3.0,
                    resolution=(1080, 1920),
                    cost_cny=0.0,
                )
            ]
        },
        clips={
            "shot_01": RecordingClip(
                shot_id="shot_01",
                source_type="real_recording",
                asset_id="rec_quick_capture",
                blob_sha="b" * 64,
                preview_path="/tmp/clip_01.mp4",
                duration_s=3.0,
                resolution=(1080, 1920),
            )
        },
        voiceover=VoiceoverTrack(
            script_version_ref=1,
            voice="mock-zh-female",
            speed=1.0,
            provider="mock",
            blob_sha="c" * 64,
            audio_path="/tmp/vo.wav",
            duration_s=6.0,
            segment_timings=[
                SegmentTiming(
                    segment_idx=0,
                    text="3 秒快速记录",
                    start_s=0.0,
                    end_s=3.0,
                    duration_s=3.0,
                    audio_path="/tmp/vo_0.wav",
                ),
                SegmentTiming(
                    segment_idx=1,
                    text="AI 自动整理",
                    start_s=3.0,
                    end_s=6.0,
                    duration_s=3.0,
                    audio_path="/tmp/vo_1.wav",
                ),
            ],
        ),
        selections={
            "shot_01": ShotSelection(
                shot_id="shot_01",
                resolved_source_type="real_recording",
                asset_ref="rec_quick_capture",
                blob_sha="b" * 64,
                media_path="/tmp/clip_01.mp4",
                duration_s=3.0,
            )
        },
    )
    restored_bundle = AssetBundle.model_validate(json.loads(bundle.model_dump_json()))
    assert restored_bundle == bundle

    composed = ComposedVideo(
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=6.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_01",
                    segment_idx=0,
                    source_path="/tmp/clip_01.mp4",
                    resolved_source_type="real_recording",
                    ui_visible=True,
                    source_duration_s=3.0,
                    target_duration_s=3.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=3.0,
                )
            ],
            subtitle_ass_path="/tmp/subtitles.ass",
            overlays=[OverlaySpec(kind="logo", asset_path="/tmp/logo.png", x=60, y=120, width=120, height=120)],
            audio_mix=AudioMixSpec(voiceover_path="/tmp/vo.wav"),
            ai_label_declared=True,
        ),
        preview_path="/tmp/preview.mp4",
        preview_blob_sha="d" * 64,
        final_path="/tmp/final.mp4",
        final_blob_sha="e" * 64,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=6.0,
            bitrate_kbps=6500.0,
            size_bytes=4800000,
            video_codec="h264",
            audio_codec="aac",
        ),
    )
    restored_composed = ComposedVideo.model_validate(json.loads(composed.model_dump_json()))
    assert restored_composed == composed


def test_segment_timing_invalid_range_rejected() -> None:
    with pytest.raises(ValidationError):
        SegmentTiming(
            segment_idx=0,
            text="test",
            start_s=3.0,
            end_s=3.0,
            duration_s=1.0,
            audio_path="/tmp/vo_0.wav",
        )
    with pytest.raises(ValidationError):
        TimelineItem(
            shot_id="shot_01",
            segment_idx=0,
            source_path="/tmp/clip_01.mp4",
            resolved_source_type="real_recording",
            ui_visible=True,
            source_duration_s=3.0,
            target_duration_s=3.0,
            fit_mode="trim",
            transition="cut",
            start_s=4.0,
            end_s=3.0,
        )


def test_audio_mix_spec_rejects_zero_attack_and_release() -> None:
    with pytest.raises(ValidationError):
        AudioMixSpec(voiceover_path="/tmp/vo.wav", ducking_attack_ms=0)
    with pytest.raises(ValidationError):
        AudioMixSpec(voiceover_path="/tmp/vo.wav", ducking_release_ms=0)
    valid = AudioMixSpec(voiceover_path="/tmp/vo.wav", ducking_attack_ms=1, ducking_release_ms=1)
    assert valid.ducking_attack_ms == 1
    assert valid.ducking_release_ms == 1


def test_qc_report_and_export_and_metrics_models() -> None:
    report = QCReport(
        video_path="/tmp/final.mp4",
        video_blob_sha="a" * 64,
        extracted_frames=["/tmp/frame_1.000.png"],
        checks=[
            QCCheckResult(
                check_id="specs",
                category="specs",
                status="pass",
                message="Specs within target",
                evidence=[QCEvidence(detail={"width": 1080, "height": 1920})],
            ),
            QCCheckResult(
                check_id="visual_vlm",
                category="visual",
                status="warn",
                score=0.78,
                message="Minor jitter",
                evidence=[QCEvidence(t_s=1.0, frame_path="/tmp/frame_1.000.png")],
            ),
        ],
    )
    assert report.overall == "warn"
    assert report.summary == {"pass": 1, "warn": 1, "fail": 0}

    bundle = ExportVideoBundle(
        export_dir="/tmp/exports/run_1",
        video_path="/tmp/exports/run_1/final.mp4",
        video_blob_sha="b" * 64,
        cover_candidates=["/tmp/exports/run_1/covers/cover_1.png"],
        manifest_path="/tmp/exports/run_1/manifest.json",
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=30.0,
            bitrate_kbps=8000.0,
            size_bytes=1024000,
            video_codec="h264",
            audio_codec="aac",
        ),
    )
    manifest = ExportManifest(
        run_id="run_1",
        project_id="prj_1",
        project_name="FlowNote",
        exported_at="2026-11-30T00:00:00Z",
        platform="douyin",
        video_path=bundle.video_path,
        video_blob_sha=bundle.video_blob_sha,
        cover_candidates=bundle.cover_candidates,
        script_version=1,
        storyboard_version=1,
    )
    batch = MetricsBatch(
        total_records=1,
        records=[
            MetricEntry(
                run_id="run_1",
                platform="douyin",
                date="2026-11-30",
                impressions=1000,
                play_3s_rate=0.42,
                completion_rate=0.18,
                ctr=0.035,
                conversions=12,
                spend_cny=120.5,
            )
        ],
    )
    assert QCReport.model_validate_json(report.model_dump_json()) == report
    assert ExportVideoBundle.model_validate_json(bundle.model_dump_json()) == bundle
    assert ExportManifest.model_validate_json(manifest.model_dump_json()) == manifest
    assert MetricsBatch.model_validate_json(batch.model_dump_json()) == batch

    with pytest.raises(ValidationError):
        MetricEntry(run_id="run_1", platform="douyin", date="2026-11-30", ctr=1.5)

