from __future__ import annotations

import json
from typing import Any

from app.assetlib.models import MediaAsset
from app.core.prompts import PromptManager
from app.providers.runtime import CallContext
from app.stages.base import StageContext, StageResult
from app.stages.models import Script, Storyboard


def validate_storyboard_business_rules(
    storyboard: Storyboard,
    script: Script,
    media_assets: list[MediaAsset],
    negative_prompt: str,
) -> Storyboard:
    media_by_id = {item.id: item for item in media_assets}
    for shot in storyboard.shots:
        if shot.asset_id:
            asset = media_by_id.get(shot.asset_id)
            if asset is not None and asset.license_status == "unknown":
                raise ValueError(
                    f"Shot {shot.id} references asset {shot.asset_id} with unknown license status"
                )

        if shot.source_type == "ai_generated":
            current_prompt = shot.gen_prompt or ""
            if negative_prompt not in current_prompt:
                shot.gen_prompt = f"{current_prompt.strip()} {negative_prompt}".strip()

    script_seg_indices = {seg.idx for seg in script.segments}
    covered = {shot.subtitle_segment_idx for shot in storyboard.shots}
    if not script_seg_indices.issubset(covered):
        missing = sorted(script_seg_indices - covered)
        raise ValueError(
            f"Script segments {missing} not covered by any shot in storyboard"
        )

    prev_idx = -1
    for shot in storyboard.shots:
        if shot.subtitle_segment_idx < prev_idx:
            raise ValueError("subtitle_segment_idx must be non-decreasing in shot order")
        prev_idx = shot.subtitle_segment_idx

    return storyboard


def s3_storyboard_runner(ctx: StageContext) -> StageResult:
    script_data = ctx.read_upstream_json("S2", "script")
    script = Script.model_validate(script_data)

    lib = ctx.get_project_asset_library()
    pm = PromptManager(ctx.settings.paths.prompts_dir)
    negative_prompt = pm.render("s3.ui_negative", "v1", {}).text.strip()

    context_data = {
        "script": script_data,
        "media": [m.model_dump(mode="json") for m in lib.media],
        "brand": lib.brand.model_dump(mode="json"),
        "shot_min_s": ctx.settings.generation.shot_min_s,
        "shot_max_s": ctx.settings.generation.shot_max_s,
    }
    rendered = pm.render(
        "s3.storyboard",
        "v1",
        {
            "context_json": json.dumps(context_data, ensure_ascii=False),
            "feedback_text": ctx.feedback_text or "",
        },
    )
    llm = ctx.get_provider("llm")
    call_ctx = CallContext(
        stage_key="S3",
        run_id=ctx.run_id,
        stage_run_id=ctx.stage_run_id,
        prompt=rendered,
    )
    resp = llm.complete(
        prompt=rendered.text,
        json_schema=Storyboard.model_json_schema(),
        context=call_ctx,
    )
    storyboard = Storyboard.model_validate(resp.parsed)
    validated = validate_storyboard_business_rules(
        storyboard,
        script,
        lib.media,
        negative_prompt,
    )

    return StageResult(output_payloads={"storyboard": validated.model_dump(mode="json")})
