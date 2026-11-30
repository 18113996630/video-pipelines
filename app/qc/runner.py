from __future__ import annotations

from pathlib import Path
from typing import Sequence

from app.core.errors import NotFoundError
from app.core.events import EventRecorder, EventType
from app.core.ids import new_trace_id
from app.core.media import extract_frame
from app.core.prompts import PromptManager
from app.qc.base import QCContext
from app.qc.registry import QCRegistry
from app.stages.base import StageContext
from app.stages.models import (
    AssetBundle,
    Brief,
    ComposedVideo,
    QCCheckResult,
    QCReport,
    Script,
    Storyboard,
)
from app.storage.repositories import StageRunRepo


def extract_sample_frames(
    video_path: Path,
    target_dir: Path,
    count: int,
    duration_s: float,
    ffmpeg_binary: str = "auto",
) -> list[Path]:
    """Extract evenly spaced sample frames at (i + 0.5) / count * duration_s as frame_<t>.png."""
    if count <= 0:
        raise ValueError(f"sample frame count must be positive, got {count}")
    if duration_s <= 0:
        raise ValueError(f"duration_s must be positive, got {duration_s}")
    target_dir.mkdir(parents=True, exist_ok=True)
    frames: list[Path] = []
    for index in range(count):
        t_s = ((index + 0.5) / count) * duration_s
        target = target_dir / f"frame_{t_s:.3f}.png"
        frames.append(extract_frame(video_path, t_s, target, ffmpeg_binary=ffmpeg_binary))
    return frames


def _resolve_trace_id(ctx: StageContext) -> str:
    try:
        row = StageRunRepo(ctx.db).get(ctx.stage_run_id)
        trace_id = row["trace_id"]
        if isinstance(trace_id, str) and trace_id:
            return trace_id
    except NotFoundError:
        pass
    return new_trace_id()


def run_qc(ctx: StageContext, check_ids: Sequence[str] | None = None) -> QCReport:
    """Load upstream S5/S2/S3/S4/S0 artifacts, sample frames, run QC plugins, and emit QC_EXECUTED."""
    composed = ComposedVideo.model_validate(ctx.read_upstream_json("S5", "composed_video"))
    script = Script.model_validate(ctx.read_upstream_json("S2", "script"))
    storyboard = Storyboard.model_validate(ctx.read_upstream_json("S3", "storyboard"))
    bundle = AssetBundle.model_validate(ctx.read_upstream_json("S4", "asset_bundle"))
    brief = Brief.model_validate(ctx.read_upstream_json("S0", "brief"))
    library = ctx.get_project_asset_library()

    trace_id = _resolve_trace_id(ctx)
    frames_dir = ctx.settings.data_path("media", ctx.run_id, "s6", f"frames_a{ctx.attempt}")
    frames = extract_sample_frames(
        video_path=Path(composed.final_path),
        target_dir=frames_dir,
        count=ctx.settings.qc.sample_frame_count,
        duration_s=composed.specs.duration_s,
        ffmpeg_binary=ctx.settings.ffmpeg.binary,
    )

    qc_ctx = QCContext(
        run_id=ctx.run_id,
        stage_run_id=ctx.stage_run_id,
        attempt=ctx.attempt,
        trace_id=trace_id,
        settings=ctx.settings,
        db=ctx.db,
        artifact_store=ctx.artifact_store,
        blobs=ctx.blobs,
        composed=composed,
        script=script,
        storyboard=storyboard,
        bundle=bundle,
        brief=brief,
        library=library,
        frames=frames,
        prompts=PromptManager(ctx.settings.paths.prompts_dir),
    )

    QCRegistry.discover()
    if check_ids is None:
        checks = QCRegistry.list_checks()
    else:
        checks = [QCRegistry.get(cid) for cid in check_ids]

    results: list[QCCheckResult] = []
    for check_def in checks:
        if check_def.runner is None:
            raise ValueError(f"QC check {check_def.check_id!r} has no runner")
        results.append(check_def.runner(qc_ctx))

    report = QCReport(
        video_path=composed.final_path,
        video_blob_sha=composed.final_blob_sha,
        extracted_frames=[str(frame) for frame in frames],
        checks=results,
    )

    EventRecorder(ctx.db, actor=ctx.settings.actor).record(
        EventType.QC_EXECUTED,
        run_id=ctx.run_id,
        stage_run_id=ctx.stage_run_id,
        trace_id=trace_id,
        payload={
            "video_path": composed.final_path,
            "video_blob_sha": composed.final_blob_sha,
            "overall": report.overall,
            "summary": report.summary,
            "check_ids": [check.check_id for check in checks],
            "frame_count": len(frames),
        },
    )

    return report
