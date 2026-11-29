from __future__ import annotations

import json
from typing import Any

from app.core.prompts import PromptManager
from app.providers.runtime import CallContext
from app.stages.base import StageContext, StageResult
from app.stages.fact_check import check_script_facts
from app.stages.models import Brief, Script


def s2_script_runner(ctx: StageContext) -> StageResult:
    brief_data = ctx.read_upstream_json("S0", "brief")
    brief = Brief.model_validate(brief_data)

    creative_data = ctx.read_upstream_json("S1", "creative_angles")
    options = creative_data.get("options", [])
    selected_ids = creative_data.get("selected_option_ids", [])
    chosen_option = next((opt for opt in options if opt.get("id") in selected_ids), options[0] if options else {})

    lib = ctx.get_project_asset_library()
    pm = PromptManager(ctx.settings.paths.prompts_dir)
    llm = ctx.get_provider("llm")

    feedback_text = ctx.feedback_text or ""
    final_script_dict: dict[str, Any] = {}
    final_report_dict: dict[str, Any] = {}

    max_attempts = 3
    for attempt_idx in range(max_attempts):
        context_data = {
            "brief": brief.model_dump(mode="json"),
            "selected_creative_option": chosen_option,
            "product": lib.product.model_dump(mode="json"),
            "selling_points": [
                {**sp.model_dump(mode="json"), "asset_id": "asset_demo_product", "asset_version": 1}
                for sp in lib.product.selling_points
            ],
            "audience": lib.audiences[0].model_dump(mode="json") if lib.audiences else {},
            "compliance": lib.compliance.model_dump(mode="json"),
        }
        rendered = pm.render(
            "s2.script",
            "v1",
            {
                "context_json": json.dumps(context_data, ensure_ascii=False),
                "feedback_text": feedback_text,
            },
        )
        call_ctx = CallContext(
            stage_key="S2",
            run_id=ctx.run_id,
            stage_run_id=ctx.stage_run_id,
            prompt=rendered,
        )
        resp = llm.complete(
            prompt=rendered.text,
            json_schema=Script.model_json_schema(),
            context=call_ctx,
        )
        try:
            if not isinstance(resp.parsed, dict):
                raise ValueError("LLM failed to return a JSON object")
            script = Script.model_validate(resp.parsed)
        except Exception as exc:
            if attempt_idx < max_attempts - 1:
                schema_err = f"- [SCHEMA ERROR] 脚本数据结构校验失败: {exc}"
                base_feedback = f"{ctx.feedback_text}\n" if ctx.feedback_text else ""
                feedback_text = base_feedback + schema_err
                continue
            raise

        report = check_script_facts(script, brief, lib.product, lib.compliance)

        final_script_dict = script.model_dump(mode="json")
        final_report_dict = report.model_dump(mode="json")

        if report.passed:
            break

        if attempt_idx < max_attempts - 1:
            err_lines = [
                f"- [ERROR] 段落 {iss.segment_idx}: {iss.message}"
                for iss in report.issues
                if iss.severity == "error"
            ]
            base_feedback = f"{ctx.feedback_text}\n" if ctx.feedback_text else ""
            feedback_text = base_feedback + "\n".join(err_lines)
        else:
            break

    return StageResult(
        output_payloads={
            "script": final_script_dict,
            "fact_check_report": final_report_dict,
        }
    )
