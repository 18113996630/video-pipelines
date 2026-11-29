from __future__ import annotations

from app.stages.base import StageContext, StageResult
from app.stages.models import Script, Storyboard


def s4_assets_runner(ctx: StageContext) -> StageResult:
    from app.services.s4_assets import AssetBundleService

    storyboard_data = ctx.read_upstream_json("S3", "storyboard")
    storyboard = Storyboard.model_validate(storyboard_data)

    script_data = ctx.read_upstream_json("S2", "script")
    script = Script.model_validate(script_data)

    product_dir = ctx.get_project_asset_dir()
    library = ctx.get_project_asset_library()

    service = AssetBundleService(
        settings=ctx.settings,
        db=ctx.db,
        artifact_store=ctx.artifact_store,
        blobs=ctx.blobs,
        actor=ctx.settings.actor,
    )
    bundle = service.run_full(
        ctx=ctx,
        storyboard=storyboard,
        script=script,
        library=library,
        product_dir=product_dir,
    )
    return StageResult(output_payloads={"asset_bundle": bundle.model_dump(mode="json")})
