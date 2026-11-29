from __future__ import annotations

from app.core.errors import NotFoundError
from app.stages.base import StageContext, StageResult
from app.stages.models import AssetBundle, ComposedVideo, Script, Storyboard


def s5_compose_runner(ctx: StageContext) -> StageResult:
    """Deterministic S5 video composition runner."""
    from app.compose.ffmpeg_builder import execute_compose
    from app.compose.planner import build_compose_plan
    from app.compose.subtitles import build_ass_subtitles, resolve_subtitle_style_for_plan
    from app.compose.templates import load_compose_template
    from app.core.events import EventRecorder
    from app.core.media import probe_video_specs
    from app.storage.repositories import StageRunRepo

    bundle = AssetBundle.model_validate(ctx.read_upstream_json("S4", "asset_bundle"))
    storyboard = Storyboard.model_validate(ctx.read_upstream_json("S3", "storyboard"))
    script = Script.model_validate(ctx.read_upstream_json("S2", "script"))

    if bundle.voiceover is None:
        raise NotFoundError("AssetBundle is missing voiceover track")

    product_dir = ctx.get_project_asset_dir()
    library = ctx.get_project_asset_library()
    template = load_compose_template(ctx.settings.paths.templates_dir, ctx.settings.compose.template)

    media_dir = ctx.settings.data_path("media", ctx.run_id, "s5")
    media_dir.mkdir(parents=True, exist_ok=True)

    subtitle_ass_path = media_dir / f"subtitles_a{ctx.attempt}.ass"
    plan = build_compose_plan(
        bundle=bundle,
        storyboard=storyboard,
        script=script,
        library=library,
        product_dir=product_dir,
        template=template,
        settings=ctx.settings,
        subtitle_ass_path=subtitle_ass_path,
    )
    effective_style = resolve_subtitle_style_for_plan(library.brand.subtitle_style, plan)
    ass_content = build_ass_subtitles(
        timings=bundle.voiceover.segment_timings,
        style=effective_style,
        width=ctx.settings.output.width,
        height=ctx.settings.output.height,
    )
    subtitle_ass_path.write_text(ass_content, encoding="utf-8")

    preview_path = media_dir / f"preview_a{ctx.attempt}.mp4"
    final_path = media_dir / f"final_a{ctx.attempt}.mp4"

    trace_id: str | None = None
    try:
        sr_row = StageRunRepo(ctx.db).get(ctx.stage_run_id)
        trace_id = sr_row["trace_id"]
    except NotFoundError:
        trace_id = None

    events = EventRecorder(ctx.db, actor=ctx.settings.actor)
    execute_compose(
        plan=plan,
        preview_path=preview_path,
        final_path=final_path,
        settings=ctx.settings,
        events=events,
        run_id=ctx.run_id,
        stage_run_id=ctx.stage_run_id,
        trace_id=trace_id,
    )

    preview_blob_sha = ctx.blobs.put_file(preview_path)
    final_blob_sha = ctx.blobs.put_file(final_path)
    specs = probe_video_specs(final_path, ffprobe_binary=ctx.settings.ffmpeg.probe_binary)

    composed = ComposedVideo(
        compose_plan=plan,
        preview_path=str(preview_path),
        preview_blob_sha=preview_blob_sha,
        final_path=str(final_path),
        final_blob_sha=final_blob_sha,
        specs=specs,
    )
    return StageResult(output_payloads={"composed_video": composed.model_dump(mode="json")})
