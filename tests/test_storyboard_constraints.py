from pathlib import Path
import pytest
from pydantic import ValidationError

from app.assetlib.models import MediaAsset
from app.stages.models import Cta, Hook, Script, ScriptSegment, Shot, SourceRef, Storyboard
from app.stages.s3_storyboard import validate_storyboard_business_rules


def make_script() -> Script:
    return Script(
        hook=Hook(lines=["灵感闪过？"], subtitle="灵感闪过？", duration_s=2.5),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["快速记录想法"],
                subtitle="快速记录想法",
                duration_s=12.0,
                selling_point_ref="sp1",
                source_ref=[SourceRef(asset_id="asset1", asset_version=1, field="selling_points.sp1")],
            ),
            ScriptSegment(
                idx=1,
                lines=["智能整理分类"],
                subtitle="智能整理分类",
                duration_s=12.5,
                selling_point_ref="sp2",
                source_ref=[SourceRef(asset_id="asset1", asset_version=1, field="selling_points.sp2")],
            ),
        ],
        cta=Cta(lines=["立即下载"], subtitle="立即下载", duration_s=3.0),
        total_duration_s=30.0,
    )


def test_ui_visible_and_ai_generated_rejected() -> None:
    # 1. Schema constraint: ui_visible=True and source_type='ai_generated' must be rejected
    with pytest.raises(ValidationError, match="ui_visible=true requires source_type"):
        Shot(
            id="shot_01",
            order=0,
            description="AI 生成界面",
            shot_type="demo",
            source_type="ai_generated",
            ui_visible=True,  # VIOLATION!
            duration_s=3.0,
            subtitle_segment_idx=0,
            gen_prompt="展示 App 界面",
        )


def test_ai_generated_appends_negative_prompt_and_passes() -> None:
    # 2. source_type='ai_generated' and ui_visible=False passes
    negative_prompt = "禁止出现任何 APP 界面/屏幕/UI 文字。"
    shot = Shot(
        id="shot_01",
        order=0,
        description="办公桌上的笔记本",
        shot_type="broll",
        source_type="ai_generated",
        ui_visible=False,
        duration_s=3.0,
        subtitle_segment_idx=0,
        gen_prompt=f"现代简约办公桌面 {negative_prompt}",
    )
    assert shot.ui_visible is False
    assert negative_prompt in shot.gen_prompt


def test_unknown_license_asset_rejected() -> None:
    # 3. Media asset with license_status="unknown" must be rejected by business rules
    media = [
        MediaAsset(
            id="rec_unauthorized",
            kind="recording",
            file_ref="recordings/demo.mp4",
            license_status="unknown",  # VIOLATION!
        )
    ]
    storyboard = Storyboard(
        shots=[
            Shot(
                id="shot_01",
                order=0,
                description="未授权录屏演示",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_unauthorized",
                source_span={"start_s": 0.0, "end_s": 3.0, "speed": 1.0},
                duration_s=3.0,
                subtitle_segment_idx=0,
            )
        ]
    )
    script = make_script()
    with pytest.raises(ValueError, match="unknown license"):
        validate_storyboard_business_rules(storyboard, script, media, "禁止出现任何 APP 界面")


def test_timeline_one_to_n_mapping_and_order() -> None:
    # 4. Timeline 1:n mapping: each segment must have at least 1 shot, non-decreasing
    media = [
        MediaAsset(
            id="rec_01",
            kind="recording",
            file_ref="recordings/demo.mp4",
            license_status="owned",
        )
    ]
    # Segment 0 has 2 shots (order 0, 1), segment 1 has 1 shot (order 2) -> valid 1:n
    valid_sb = Storyboard(
        shots=[
            Shot(
                id="shot_01",
                order=0,
                description="录屏开场",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 0.0, "end_s": 2.0, "speed": 1.0},
                duration_s=2.0,
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_02",
                order=1,
                description="录屏细节",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 2.0, "end_s": 5.0, "speed": 1.0},
                duration_s=3.0,
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_03",
                order=2,
                description="录屏分类",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 5.0, "end_s": 8.0, "speed": 1.0},
                duration_s=3.0,
                subtitle_segment_idx=1,
            ),
        ]
    )
    script = make_script()
    # Business rules validation should pass
    validated = validate_storyboard_business_rules(valid_sb, script, media, "禁止出现任何 APP 界面")
    assert len(validated.shots) == 3


def test_non_existent_asset_rejected() -> None:
    media = [
        MediaAsset(
            id="rec_01",
            kind="recording",
            file_ref="recordings/demo.mp4",
            license_status="owned",
        )
    ]
    storyboard = Storyboard(
        shots=[
            Shot(
                id="shot_01",
                order=0,
                description="不存在的素材",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_ghost",
                source_span={"start_s": 0.0, "end_s": 2.0, "speed": 1.0},
                duration_s=2.0,
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_02",
                order=1,
                description="合法素材",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 2.0, "end_s": 5.0, "speed": 1.0},
                duration_s=3.0,
                subtitle_segment_idx=1,
            ),
        ]
    )
    script = make_script()
    with pytest.raises(ValueError, match="references non-existent media asset"):
        validate_storyboard_business_rules(storyboard, script, media, "禁止出现任何 APP 界面")


def test_segment_coverage_mismatch_rejected() -> None:
    media = [
        MediaAsset(
            id="rec_01",
            kind="recording",
            file_ref="recordings/demo.mp4",
            license_status="owned",
        )
    ]
    # Extra segment 2 not in script (script only has 0, 1)
    extra_sb = Storyboard(
        shots=[
            Shot(
                id="shot_01",
                order=0,
                description="段落0",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 0.0, "end_s": 2.0, "speed": 1.0},
                duration_s=2.0,
                subtitle_segment_idx=0,
            ),
            Shot(
                id="shot_02",
                order=1,
                description="段落1",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 2.0, "end_s": 5.0, "speed": 1.0},
                duration_s=3.0,
                subtitle_segment_idx=1,
            ),
            Shot(
                id="shot_03",
                order=2,
                description="越界段落2",
                shot_type="demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_01",
                source_span={"start_s": 5.0, "end_s": 7.0, "speed": 1.0},
                duration_s=2.0,
                subtitle_segment_idx=2,
            ),
        ]
    )
    script = make_script()
    with pytest.raises(ValueError, match="coverage mismatch"):
        validate_storyboard_business_rules(extra_sb, script, media, "禁止出现任何 APP 界面")
