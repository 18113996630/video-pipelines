from __future__ import annotations

from app.stages.base import StageContext, StageResult


def s6_qc_runner(ctx: StageContext) -> StageResult:
    """Execute S6 quality control checks and emit serialized qc_report payload."""
    from app.qc.runner import run_qc

    report = run_qc(ctx)
    return StageResult(output_payloads={"qc_report": report.model_dump(mode="json")})
