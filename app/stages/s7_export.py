from __future__ import annotations

from app.stages.base import StageContext, StageResult


def s7_export_runner(ctx: StageContext) -> StageResult:
    """Execute S7 export service and emit final_video and manifest payloads."""
    from app.services.export import ExportService

    service = ExportService(
        settings=ctx.settings,
        db=ctx.db,
        artifact_store=ctx.artifact_store,
        blobs=ctx.blobs,
        actor=ctx.settings.actor,
    )
    bundle, manifest = service.export_run(ctx.run_id)
    return StageResult(
        output_payloads={
            "final_video": bundle.model_dump(mode="json"),
            "manifest": manifest.model_dump(mode="json"),
        }
    )
