from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from app.core.errors import NotFoundError
from app.stages import (
    BUILTIN_STAGES,
    StageContext,
    StageDef,
    StageRegistry,
    StageResult,
    register_stage,
)


@pytest.fixture(autouse=True)
def reset_registry() -> None:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


def _dummy_context(stage_key: str = "S0") -> StageContext:
    return StageContext(
        run_id="run_test_001",
        stage_run_id="srun_test_001",
        stage_key=stage_key,
        attempt=1,
        settings=MagicMock(),
        db=MagicMock(),
        artifact_store=MagicMock(),
        blobs=MagicMock(),
        feedback_text=None,
    )


def test_registry_loads_all_nine_builtins_in_order() -> None:
    pipeline = StageRegistry.list_pipeline()
    assert len(pipeline) == 9
    expected_keys = [f"S{i}" for i in range(9)]
    assert [stage.key for stage in pipeline] == expected_keys
    assert [stage.order for stage in pipeline] == list(range(9))


def test_builtin_stage_properties() -> None:
    expected_props = {
        "S0": {
            "order": 0,
            "name": "需求与事实源输入",
            "gate_required": False,
            "optional": False,
            "input_keys": [],
            "output_slots": ["brief"],
        },
        "S1": {
            "order": 1,
            "name": "创意方向",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S0"],
            "output_slots": ["creative_angles"],
        },
        "S2": {
            "order": 2,
            "name": "分镜脚本",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S1"],
            "output_slots": ["script", "fact_check_report"],
        },
        "S3": {
            "order": 3,
            "name": "分镜设计",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S2"],
            "output_slots": ["storyboard"],
        },
        "S4": {
            "order": 4,
            "name": "素材准备与配音",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S3"],
            "output_slots": ["asset_bundle"],
        },
        "S5": {
            "order": 5,
            "name": "视频合成",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S4"],
            "output_slots": ["composed_video"],
        },
        "S6": {
            "order": 6,
            "name": "自动质检",
            "gate_required": True,
            "optional": False,
            "input_keys": ["S5"],
            "output_slots": ["qc_report"],
        },
        "S7": {
            "order": 7,
            "name": "导出与交付",
            "gate_required": False,
            "optional": False,
            "input_keys": ["S6"],
            "output_slots": ["final_video", "manifest"],
        },
        "S8": {
            "order": 8,
            "name": "效果数据追踪",
            "gate_required": False,
            "optional": True,
            "input_keys": ["S7"],
            "output_slots": ["metrics_data"],
        },
    }

    for key, expected in expected_props.items():
        stage = StageRegistry.get(key)
        assert stage.key == key
        assert stage.order == expected["order"]
        assert stage.name == expected["name"]
        assert stage.gate_required == expected["gate_required"]
        assert stage.optional == expected["optional"]
        assert stage.input_keys == expected["input_keys"]
        assert stage.output_slots == expected["output_slots"]
        assert callable(stage.runner)


def test_get_downstream_keys() -> None:
    assert StageRegistry.get_downstream_keys("S0") == [
        "S1",
        "S2",
        "S3",
        "S4",
        "S5",
        "S6",
        "S7",
        "S8",
    ]
    assert StageRegistry.get_downstream_keys("S3") == ["S4", "S5", "S6", "S7", "S8"]
    assert StageRegistry.get_downstream_keys("S7") == ["S8"]
    assert StageRegistry.get_downstream_keys("S8") == []


def test_get_unknown_stage_raises_not_found_error() -> None:
    with pytest.raises(NotFoundError, match="stage not found: UNKNOWN"):
        StageRegistry.get("UNKNOWN")

    with pytest.raises(NotFoundError, match="stage not found: UNKNOWN"):
        StageRegistry.get_downstream_keys("UNKNOWN")


def test_all_builtin_stages_wire_real_runners() -> None:
    from app.stages.s0_brief import s0_brief_runner
    from app.stages.s1_creative import s1_creative_runner
    from app.stages.s2_script import s2_script_runner
    from app.stages.s3_storyboard import s3_storyboard_runner
    from app.stages.s4_assets import s4_assets_runner
    from app.stages.s5_compose import s5_compose_runner
    from app.stages.s6_qc import s6_qc_runner
    from app.stages.s7_export import s7_export_runner
    from app.stages.s8_metrics import s8_metrics_runner

    expected_runners = {
        "S0": s0_brief_runner,
        "S1": s1_creative_runner,
        "S2": s2_script_runner,
        "S3": s3_storyboard_runner,
        "S4": s4_assets_runner,
        "S5": s5_compose_runner,
        "S6": s6_qc_runner,
        "S7": s7_export_runner,
        "S8": s8_metrics_runner,
    }
    for stage in BUILTIN_STAGES:
        assert stage.runner is expected_runners[stage.key]
        assert stage.runner.__name__ != "_runner"


def test_s8_stage_wires_real_metrics_runner() -> None:
    from app.stages.s8_metrics import s8_metrics_runner

    stage = StageRegistry.get("S8")
    assert stage.runner is s8_metrics_runner
    assert stage.gate_required is False
    assert stage.optional is True
    assert stage.input_keys == ["S7"]
    assert stage.output_slots == ["metrics_data"]


def test_s6_stage_wires_real_qc_runner() -> None:
    from app.stages.s6_qc import s6_qc_runner

    stage = StageRegistry.get("S6")
    assert stage.runner is s6_qc_runner
    assert stage.gate_required is True
    assert stage.input_keys == ["S5"]
    assert stage.output_slots == ["qc_report"]


def test_s7_stage_wires_real_export_runner() -> None:
    from app.stages.s7_export import s7_export_runner

    stage = StageRegistry.get("S7")
    assert stage.runner is s7_export_runner
    assert stage.gate_required is False
    assert stage.optional is False
    assert stage.input_keys == ["S6"]
    assert stage.output_slots == ["final_video", "manifest"]


def test_register_custom_stage() -> None:
    def custom_runner(ctx: StageContext) -> StageResult:
        return StageResult(output_payloads={"custom_out": {"status": "ok"}})

    custom_stage = StageDef(
        key="S2_CUSTOM",
        order=25,
        name="自定义分镜增强",
        gate_required=True,
        optional=False,
        input_keys=["S2"],
        output_slots=["custom_out"],
        runner=custom_runner,
    )

    registered = register_stage(custom_stage)
    assert registered.key == "S2_CUSTOM"
    assert StageRegistry.get("S2_CUSTOM") == custom_stage

    downstream_s2 = StageRegistry.get_downstream_keys("S2")
    assert "S2_CUSTOM" in downstream_s2

    pipeline = StageRegistry.list_pipeline()
    keys = [s.key for s in pipeline]
    assert "S2_CUSTOM" in keys


def test_register_stage_decorator() -> None:
    @register_stage(
        StageDef(
            key="S9_EXTRA",
            order=90,
            name="额外扩展",
            gate_required=False,
            optional=True,
            input_keys=["S8"],
            output_slots=["extra_data"],
        )
    )
    def extra_runner(ctx: StageContext) -> StageResult:
        return StageResult(output_payloads={"extra_data": {"extra": True}})

    stage = StageRegistry.get("S9_EXTRA")
    assert stage.key == "S9_EXTRA"
    assert StageRegistry.get_downstream_keys("S8") == ["S9_EXTRA"]

    ctx = _dummy_context("S9_EXTRA")
    res = stage.runner(ctx)
    assert res.output_payloads["extra_data"] == {"extra": True}


def test_register_stage_decorator_kwargs() -> None:
    @register_stage(
        key="S10_CUSTOM",
        order=100,
        name="自定义十",
        gate_required=True,
        optional=False,
        input_keys=["S8"],
        output_slots=["custom_data"],
    )
    def s10_runner(ctx: StageContext) -> StageResult:
        return StageResult(output_payloads={"custom_data": {"val": 42}})

    stage = StageRegistry.get("S10_CUSTOM")
    assert stage.key == "S10_CUSTOM"
    assert stage.order == 100
    assert "S10_CUSTOM" in StageRegistry.get_downstream_keys("S8")

    ctx = _dummy_context("S10_CUSTOM")
    res = stage.runner(ctx)
    assert res.output_payloads["custom_data"] == {"val": 42}


def test_stage_context_and_result_dataclass() -> None:
    ctx = _dummy_context("S0")
    assert ctx.run_id == "run_test_001"
    assert ctx.stage_run_id == "srun_test_001"
    assert ctx.attempt == 1
    assert ctx.feedback_text is None

    res = StageResult(output_payloads={"test": {"foo": "bar"}})
    assert res.output_payloads["test"]["foo"] == "bar"
