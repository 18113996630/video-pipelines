from __future__ import annotations

import json
from typing import Any

from app.core.prompts import PromptManager
from app.providers.runtime import CallContext
from app.stages.base import StageContext, StageResult
from app.stages.models import Brief


def s0_brief_runner(ctx: StageContext) -> StageResult:
    # 1. Read existing raw brief from S0 artifact if present
    raw_brief: dict[str, Any] = {}
    row = ctx.db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
        (ctx.run_id,),
    )
    if row is not None and int(row["active_version"]) > 0:
        existing = ctx.artifact_store.read_json(row["id"], int(row["active_version"]))
        if isinstance(existing, dict):
            raw_brief = existing

    # 2. Check if essential fields need autocomplete
    valid_goals = {"awareness", "conversion", "retention", "event_promo"}
    has_sp = bool(raw_brief.get("primary_selling_point_refs"))
    has_aud = bool(raw_brief.get("audience_ref"))
    has_lang = bool(raw_brief.get("language"))
    has_platform = bool(raw_brief.get("platform"))
    has_goal = raw_brief.get("goal") in valid_goals

    lib = ctx.get_project_asset_library()

    if not (has_sp and has_aud and has_lang and has_platform and has_goal):
        context_data = {
            "brief": raw_brief,
            "product": lib.product.model_dump(mode="json"),
            "selling_points": [sp.model_dump(mode="json") for sp in lib.product.selling_points],
            "audiences": [a.model_dump(mode="json") for a in lib.audiences],
        }
        pm = PromptManager(ctx.settings.paths.prompts_dir)
        rendered = pm.render(
            "s0.brief_complete",
            "v1",
            {"context_json": json.dumps(context_data, ensure_ascii=False)},
        )
        llm = ctx.get_provider("llm")
        call_ctx = CallContext(
            stage_key="S0",
            run_id=ctx.run_id,
            stage_run_id=ctx.stage_run_id,
            prompt=rendered,
        )
        resp = llm.complete(
            prompt=rendered.text,
            json_schema=Brief.model_json_schema(),
            context=call_ctx,
        )
        if not isinstance(resp.parsed, dict):
            raise ValueError("LLM failed to return a valid Brief JSON object")
        completed = Brief.model_validate(resp.parsed).model_dump(mode="json")
    else:
        completed = Brief.model_validate(raw_brief).model_dump(mode="json")

    return StageResult(output_payloads={"brief": completed})
