import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.stages.models import (
    Brief,
    CreativeDirections,
    CreativeOption,
    Cta,
    FactCheckIssue,
    FactCheckReport,
    Hook,
    Script,
    ScriptSegment,
    Shot,
    SourceRef,
    Storyboard,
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
        "brief",
        "creative_directions",
        "fact_check_report",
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

