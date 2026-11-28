import json
from pathlib import Path
from typing import Any

import pytest

from app.core.prompts import PromptManager
from app.providers.mock.llm import MockLLM
from app.stages.models import Script, Storyboard

PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts"


def script_context() -> dict[str, Any]:
    return {
        "product": {"name": "FlowNote 流记"},
        "brief": {"duration_target_s": 30.0},
        "audience": {"pains": ["灵感总是记不下来"]},
        "selling_points": [
            {
                "asset_id": "asset_demo_product",
                "asset_version": 1,
                "id": "sp_quick_capture",
                "description": "语音/文字 3 秒快速记录",
                "claimable": True,
                "forbidden_phrases": ["全网最快"],
            },
            {
                "asset_id": "asset_demo_product",
                "asset_version": 1,
                "id": "sp_ai_organize",
                "description": "AI 自动归类与摘要",
                "claimable": True,
                "forbidden_phrases": ["100% 准确"],
            },
            {
                "asset_id": "asset_demo_product",
                "asset_version": 1,
                "id": "sp_user_count",
                "description": "注册用户 500 万",
                "claimable": False,
                "forbidden_phrases": ["千万用户"],
            },
        ],
        "compliance": {"banned_words": ["全网最快", "国家级"]},
    }


def storyboard_context(script: Script) -> dict[str, Any]:
    return {
        "script": script.model_dump(),
        "media": [
            {
                "asset_id": "asset_demo_rec_capture",
                "asset_version": 1,
                "id": "rec_capture",
                "kind": "recording",
                "duration_s": 8.0,
                "license_status": "owned",
            },
            {
                "asset_id": "asset_demo_rec_unknown",
                "asset_version": 1,
                "id": "rec_unknown",
                "kind": "recording",
                "duration_s": 5.0,
                "license_status": "unknown",
            },
        ],
        "shot_min_s": 2.0,
        "shot_max_s": 4.0,
    }


@pytest.fixture()
def manager() -> PromptManager:
    return PromptManager(PROMPTS_DIR)


def render_script_prompt(manager: PromptManager, context: dict[str, Any], feedback_text: str = "") -> str:
    return manager.render(
        "s2.script",
        "v1",
        {
            "context_json": json.dumps(context, ensure_ascii=False),
            "feedback_text": feedback_text,
        },
    ).text


def render_storyboard_prompt(manager: PromptManager, context: dict[str, Any], feedback_text: str = "") -> str:
    return manager.render(
        "s3.storyboard",
        "v1",
        {
            "context_json": json.dumps(context, ensure_ascii=False),
            "feedback_text": feedback_text,
        },
    ).text


def test_deterministic_for_same_input(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    prompt = render_script_prompt(manager, script_context())
    schema = Script.model_json_schema()
    first = mock.complete(prompt, schema, {"temperature": 0.2})
    second = mock.complete(prompt, schema, {"temperature": 0.2})
    assert first == second
    whitespace_variant = mock.complete(prompt + " ", schema, {"temperature": 0.2})
    assert whitespace_variant.parsed == first.parsed
    changed_context = script_context()
    changed_context["selling_points"] = changed_context["selling_points"][:1]
    other = mock.complete(render_script_prompt(manager, changed_context), schema, {"temperature": 0.2})
    assert other.text != first.text


def test_script_output_valid_with_claimable_source_refs(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    context = script_context()
    response = mock.complete(render_script_prompt(manager, context), Script.model_json_schema())
    script = Script.model_validate(response.parsed)
    assert response.cost_cny == 0.0
    assert response.usage["input_tokens"] > 0
    claimable_ids = {point["id"] for point in context["selling_points"] if point["claimable"]}
    assert script.segments
    for segment in script.segments:
        assert segment.selling_point_ref in claimable_ids
        assert segment.source_ref
        for ref in segment.source_ref:
            assert ref.asset_id == "asset_demo_product"
            assert ref.asset_version == 1
            assert ref.field == f"selling_points.{segment.selling_point_ref}"


def test_violation_injection_targets_non_claimable_and_banned_word(manager: PromptManager) -> None:
    mock = MockLLM(manager, inject_violations=True)
    response = mock.complete(render_script_prompt(manager, script_context()), Script.model_json_schema())
    script = Script.model_validate(response.parsed)
    first = script.segments[0]
    assert first.selling_point_ref == "sp_user_count"
    assert any(ref.field == "selling_points.sp_user_count" for ref in first.source_ref)
    assert any("全网最快" in line for line in first.lines)


def test_storyboard_mixed_sources_pass_structural_constraints(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    script = Script.model_validate(
        mock.complete(render_script_prompt(manager, script_context()), Script.model_json_schema()).parsed
    )
    context = storyboard_context(script)
    response = mock.complete(render_storyboard_prompt(manager, context), Storyboard.model_json_schema())
    storyboard = Storyboard.model_validate(response.parsed)
    assert len(storyboard.shots) >= len(script.segments)
    real_shots = [shot for shot in storyboard.shots if shot.source_type == "real_recording"]
    ai_shots = [shot for shot in storyboard.shots if shot.source_type == "ai_generated"]
    assert real_shots and ai_shots
    for shot in real_shots:
        assert shot.ui_visible
        assert shot.asset_id == "asset_demo_rec_capture"
        assert shot.source_span is not None
    for shot in ai_shots:
        assert not shot.ui_visible
        assert shot.gen_prompt is not None
        assert "禁止出现任何 APP 界面/屏幕/UI 文字。" in shot.gen_prompt


def test_storyboard_without_media_all_ai_generated(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    script = Script.model_validate(
        mock.complete(render_script_prompt(manager, script_context()), Script.model_json_schema()).parsed
    )
    context = storyboard_context(script)
    context["media"] = []
    response = mock.complete(render_storyboard_prompt(manager, context), Storyboard.model_json_schema())
    storyboard = Storyboard.model_validate(response.parsed)
    assert all(shot.source_type == "ai_generated" and not shot.ui_visible for shot in storyboard.shots)


def test_storyboard_audio_only_media_all_ai_generated(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    script = Script.model_validate(
        mock.complete(render_script_prompt(manager, script_context()), Script.model_json_schema()).parsed
    )
    context = storyboard_context(script)
    context["media"] = [
        {
            "asset_id": "asset_demo_bgm",
            "asset_version": 1,
            "id": "bgm_1",
            "kind": "audio_bgm",
            "duration_s": 30.0,
            "license_status": "owned",
        }
    ]
    response = mock.complete(render_storyboard_prompt(manager, context), Storyboard.model_json_schema())
    storyboard = Storyboard.model_validate(response.parsed)
    assert all(shot.source_type == "ai_generated" and not shot.ui_visible for shot in storyboard.shots)
    assert storyboard.bgm_ref == "asset_demo_bgm"


def test_generic_schema_filled_deterministically(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    schema = {
        "title": "Unknown",
        "type": "object",
        "properties": {"answer": {"type": "string"}, "count": {"type": "integer"}},
        "required": ["answer", "count"],
    }
    first = mock.complete("任意输入", schema)
    second = mock.complete("任意输入", schema)
    assert first.parsed == second.parsed
    assert isinstance(first.parsed["answer"], str)
    assert first.parsed["count"] == 0


def test_script_without_json_block_still_valid(manager: PromptManager) -> None:
    mock = MockLLM(manager)
    response = mock.complete("没有结构化上下文的输入", Script.model_json_schema())
    script = Script.model_validate(response.parsed)
    assert script.segments
