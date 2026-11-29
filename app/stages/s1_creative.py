from __future__ import annotations

import json

from app.core.prompts import PromptManager
from app.providers.runtime import CallContext
from app.stages.base import StageContext, StageResult
from app.stages.models import CreativeDirections


def s1_creative_runner(ctx: StageContext) -> StageResult:
    brief_data = ctx.read_upstream_json("S0", "brief")
    lib = ctx.get_project_asset_library()

    context_data = {
        "brief": brief_data,
        "product": lib.product.model_dump(mode="json"),
        "selling_points": [sp.model_dump(mode="json") for sp in lib.product.selling_points],
        "audiences": [a.model_dump(mode="json") for a in lib.audiences],
    }
    pm = PromptManager(ctx.settings.paths.prompts_dir)
    rendered = pm.render(
        "s1.creative_directions",
        "v1",
        {"context_json": json.dumps(context_data, ensure_ascii=False)},
    )
    llm = ctx.get_provider("llm")
    call_ctx = CallContext(
        stage_key="S1",
        run_id=ctx.run_id,
        stage_run_id=ctx.stage_run_id,
        prompt=rendered,
    )
    resp = llm.complete(
        prompt=rendered.text,
        json_schema=CreativeDirections.model_json_schema(),
        context=call_ctx,
    )
    if not isinstance(resp.parsed, dict):
        raise ValueError("LLM failed to return valid CreativeDirections JSON")
    validated = CreativeDirections.model_validate(resp.parsed)

    return StageResult(output_payloads={"creative_angles": validated.model_dump(mode="json")})
