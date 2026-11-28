from __future__ import annotations

from app.stages.base import StageContext, StageDef, StageResult, StageRunner
from app.stages.registry import register_stage


def _make_placeholder_runner(stage_key: str, output_slots: list[str]) -> StageRunner:
    def _runner(ctx: StageContext) -> StageResult:
        if stage_key == "S0" and "brief" in output_slots:
            try:
                row = ctx.db.query_one(
                    "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
                    (ctx.run_id,),
                )
                if row is not None and int(row["active_version"]) > 0:
                    existing = ctx.artifact_store.read_json(row["id"], int(row["active_version"]))
                    if isinstance(existing, dict):
                        return StageResult(output_payloads={"brief": existing})
            except Exception:
                pass
        return StageResult(
            output_payloads={
                slot: {
                    "status": "ok",
                    "stage": stage_key,
                    "slot": slot,
                }
                for slot in output_slots
            }
        )

    return _runner


BUILTIN_STAGES: tuple[StageDef, ...] = (
    StageDef(
        key="S0",
        order=0,
        name="需求与事实源输入",
        gate_required=False,
        optional=False,
        input_keys=[],
        output_slots=["brief"],
        runner=_make_placeholder_runner("S0", ["brief"]),
    ),
    StageDef(
        key="S1",
        order=1,
        name="创意方向",
        gate_required=True,
        optional=False,
        input_keys=["S0"],
        output_slots=["creative_angles"],
        runner=_make_placeholder_runner("S1", ["creative_angles"]),
    ),
    StageDef(
        key="S2",
        order=2,
        name="分镜脚本",
        gate_required=True,
        optional=False,
        input_keys=["S1"],
        output_slots=["script"],
        runner=_make_placeholder_runner("S2", ["script"]),
    ),
    StageDef(
        key="S3",
        order=3,
        name="分镜设计",
        gate_required=True,
        optional=False,
        input_keys=["S2"],
        output_slots=["storyboard"],
        runner=_make_placeholder_runner("S3", ["storyboard"]),
    ),
    StageDef(
        key="S4",
        order=4,
        name="素材准备与配音",
        gate_required=True,
        optional=False,
        input_keys=["S3"],
        output_slots=["shot_clips", "voiceover"],
        runner=_make_placeholder_runner("S4", ["shot_clips", "voiceover"]),
    ),
    StageDef(
        key="S5",
        order=5,
        name="视频合成",
        gate_required=True,
        optional=False,
        input_keys=["S4"],
        output_slots=["draft_video", "cover_image"],
        runner=_make_placeholder_runner("S5", ["draft_video", "cover_image"]),
    ),
    StageDef(
        key="S6",
        order=6,
        name="自动质检",
        gate_required=True,
        optional=False,
        input_keys=["S5"],
        output_slots=["qc_report"],
        runner=_make_placeholder_runner("S6", ["qc_report"]),
    ),
    StageDef(
        key="S7",
        order=7,
        name="导出与交付",
        gate_required=False,
        optional=False,
        input_keys=["S6"],
        output_slots=["final_video", "manifest"],
        runner=_make_placeholder_runner("S7", ["final_video", "manifest"]),
    ),
    StageDef(
        key="S8",
        order=8,
        name="效果数据追踪",
        gate_required=False,
        optional=True,
        input_keys=["S7"],
        output_slots=["metrics_data"],
        runner=_make_placeholder_runner("S8", ["metrics_data"]),
    ),
)

for _stage in BUILTIN_STAGES:
    register_stage(_stage)
