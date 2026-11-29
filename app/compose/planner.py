from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from app.assetlib.models import AssetLibrary, MediaAsset
from app.compose.templates import ComposeTemplate
from app.core.config import Settings
from app.core.errors import NotFoundError, PipelineError
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    ComposePlan,
    OverlaySpec,
    Script,
    SegmentTiming,
    Shot,
    ShotSelection,
    Storyboard,
    TimelineItem,
)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
UI_OVERLAY_SOURCE_TYPES = {"real_recording", "template"}


def _find_media_by_id(library: AssetLibrary, asset_id: str) -> MediaAsset:
    for item in library.media:
        if item.id == asset_id:
            return item
    raise NotFoundError(f"Media asset '{asset_id}' not found in asset library")


def _find_media_by_kind(library: AssetLibrary, kind: str) -> MediaAsset:
    for item in library.media:
        if item.kind == kind:
            return item
    raise NotFoundError(f"Media asset of kind '{kind}' not found in asset library")


def _resolve_existing_file(path: Path, label: str) -> Path:
    if not path.is_file():
        raise NotFoundError(f"{label} file not found: {path}")
    return path


def _allocate_nominal_durations(
    ordered_shots: list[Shot],
    timing_by_idx: dict[int, SegmentTiming],
) -> list[float]:
    if not ordered_shots:
        raise PipelineError("Storyboard contains no shots")

    shots_by_seg: dict[int, list[tuple[int, Shot]]] = defaultdict(list)
    for pos, shot in enumerate(ordered_shots):
        if shot.subtitle_segment_idx not in timing_by_idx:
            raise NotFoundError(
                f"Voiceover segment timing missing for segment_idx={shot.subtitle_segment_idx}"
            )
        shots_by_seg[shot.subtitle_segment_idx].append((pos, shot))

    missing_from_shots = sorted(set(timing_by_idx) - set(shots_by_seg))
    if missing_from_shots:
        raise PipelineError(
            f"Storyboard shots do not cover voiceover segment_timings: missing segment_idx={missing_from_shots}"
        )

    nominal = [0.0] * len(ordered_shots)
    for seg_idx, entries in shots_by_seg.items():
        seg_duration = timing_by_idx[seg_idx].duration_s
        planned_sum = sum(shot.duration_s for _, shot in entries)
        allocated = 0.0
        for idx_in_seg, (pos, shot) in enumerate(entries):
            if idx_in_seg < len(entries) - 1:
                dur = round(seg_duration * (shot.duration_s / planned_sum), 6)
                nominal[pos] = dur
                allocated += dur
            else:
                nominal[pos] = round(seg_duration - allocated, 6)
    return nominal


def _determine_fit_mode(
    source_duration_s: float,
    target_duration_s: float,
    selection: ShotSelection,
) -> str:
    if source_duration_s >= target_duration_s:
        return "trim"
    ratio = target_duration_s / source_duration_s
    if ratio <= 1.5:
        return "slow"
    is_still = (
        Path(selection.media_path).suffix.lower() in IMAGE_EXTENSIONS
        or selection.resolved_source_type == "template"
    )
    return "freeze" if is_still else "loop"


def build_compose_plan(
    bundle: AssetBundle,
    storyboard: Storyboard,
    script: Script,
    library: AssetLibrary,
    product_dir: Path,
    template: ComposeTemplate,
    settings: Settings,
    subtitle_ass_path: Path,
) -> ComposePlan:
    """Validate inputs and deterministically compile a ComposePlan aligned to voiceover timings."""
    if bundle.voiceover is None:
        raise NotFoundError("AssetBundle is missing voiceover track")
    _resolve_existing_file(Path(bundle.voiceover.audio_path), "Voiceover audio")

    timing_by_idx = {t.segment_idx: t for t in bundle.voiceover.segment_timings}
    ordered_shots = sorted(storyboard.shots, key=lambda s: s.order)
    if not ordered_shots:
        raise PipelineError("Storyboard contains no shots")

    selections_for_shots: list[ShotSelection] = []
    effective_ui_flags: list[bool] = []
    for shot in ordered_shots:
        selection = bundle.selections.get(shot.id)
        if selection is None:
            raise NotFoundError(f"Missing ShotSelection for shot '{shot.id}'")
        _resolve_existing_file(Path(selection.media_path), f"Shot '{shot.id}' media")
        selections_for_shots.append(selection)
        effective_ui_flags.append(
            bool(shot.ui_visible and selection.resolved_source_type in UI_OVERLAY_SOURCE_TYPES)
        )

    logo_asset = _find_media_by_id(library, library.brand.logo_asset_ref)
    logo_path = _resolve_existing_file(product_dir / logo_asset.file_ref, "Brand logo")

    phone_frame_path: Path | None = None
    if template.phone_frame.enabled and any(effective_ui_flags):
        pf_asset = _find_media_by_kind(library, template.phone_frame.asset_kind)
        phone_frame_path = _resolve_existing_file(product_dir / pf_asset.file_ref, "Phone frame overlay")

    bgm_path: str | None = None
    if storyboard.bgm_ref:
        bgm_asset = _find_media_by_id(library, storyboard.bgm_ref)
        bgm_file = _resolve_existing_file(product_dir / bgm_asset.file_ref, "BGM audio")
        bgm_path = str(bgm_file)

    nominal_durations = _allocate_nominal_durations(ordered_shots, timing_by_idx)
    total_duration_s = round(sum(nominal_durations), 6)

    # Compute xfade overlaps between adjacent shots so total timeline equals sum(nominal_durations).
    overlaps: list[float] = []
    for i in range(len(ordered_shots) - 1):
        trans = ordered_shots[i].transition
        if trans in {"crossfade", "slide"} and settings.compose.xfade_duration_s > 0:
            max_safe = round(min(nominal_durations[i], nominal_durations[i + 1]) * 0.4, 6)
            d = min(settings.compose.xfade_duration_s, max_safe)
            overlaps.append(d if d > 0.01 else 0.0)
        else:
            overlaps.append(0.0)

    rendered_durations = list(nominal_durations)
    for i, d in enumerate(overlaps):
        if d > 0.0:
            left_add = round(d / 2.0, 6)
            right_add = round(d - left_add, 6)
            rendered_durations[i] = round(rendered_durations[i] + left_add, 6)
            rendered_durations[i + 1] = round(rendered_durations[i + 1] + right_add, 6)

    timeline: list[TimelineItem] = []
    cursor_s = 0.0
    for i, shot in enumerate(ordered_shots):
        selection = selections_for_shots[i]
        target_dur = rendered_durations[i]
        start_s = cursor_s
        end_s = round(start_s + target_dur, 6)
        fit_mode = _determine_fit_mode(selection.duration_s, target_dur, selection)
        timeline.append(
            TimelineItem(
                shot_id=shot.id,
                segment_idx=shot.subtitle_segment_idx,
                source_path=selection.media_path,
                resolved_source_type=selection.resolved_source_type,
                ui_visible=effective_ui_flags[i],
                source_duration_s=selection.duration_s,
                target_duration_s=target_dur,
                fit_mode=fit_mode,  # type: ignore[arg-type]
                transition=shot.transition,
                start_s=start_s,
                end_s=end_s,
            )
        )
        if i < len(overlaps):
            cursor_s = round(end_s - overlaps[i], 6)

    plan_width = settings.output.width
    plan_height = settings.output.height

    overlays: list[OverlaySpec] = []
    if phone_frame_path is not None:
        overlays.append(
            OverlaySpec(
                kind="phone_frame",
                asset_path=str(phone_frame_path),
                x=template.phone_frame.x,
                y=template.phone_frame.y,
                width=template.phone_frame.box_width,
                height=template.phone_frame.box_height,
                start_s=0.0,
                end_s=total_duration_s,
                style={
                    "screen_width": template.phone_frame.screen_width,
                    "screen_height": template.phone_frame.screen_height,
                    "bg_color": template.canvas.bg_color,
                },
            )
        )

    safe_area = library.brand.safe_area
    logo_x = max(0, plan_width - safe_area.right - template.logo.width - template.logo.margin_x)
    logo_y = max(0, safe_area.top + template.logo.margin_y)
    overlays.append(
        OverlaySpec(
            kind="logo",
            asset_path=str(logo_path),
            x=logo_x,
            y=logo_y,
            width=template.logo.width,
            height=template.logo.height,
            start_s=0.0,
            end_s=total_duration_s,
        )
    )

    cta_text = script.cta.subtitle.strip() or " ".join(line.strip() for line in script.cta.lines if line.strip())
    if cta_text and total_duration_s > 0:
        cta_dur = min(settings.compose.cta_duration_s, total_duration_s)
        cta_start = max(0.0, round(total_duration_s - cta_dur, 6))
        if total_duration_s > cta_start:
            cta_w = max(100, plan_width - safe_area.left - safe_area.right)
            cta_y = max(
                safe_area.top,
                plan_height - max(safe_area.bottom, template.cta.bottom_offset) - template.cta.height,
            )
            overlays.append(
                OverlaySpec(
                    kind="cta",
                    text=cta_text,
                    x=safe_area.left,
                    y=cta_y,
                    width=cta_w,
                    height=template.cta.height,
                    start_s=cta_start,
                    end_s=total_duration_s,
                    style={
                        "bg": library.brand.cta_style.bg,
                        "text_color": library.brand.cta_style.text_color,
                        "shape": library.brand.cta_style.shape,
                        "font": library.brand.font_family,
                        "font_size": template.cta.font_size,
                        "padding_x": template.cta.padding_x,
                    },
                )
            )

    overlays.append(
        OverlaySpec(
            kind="watermark",
            text=settings.compose.preview_watermark_text,
            x=template.watermark.x,
            y=template.watermark.y,
            start_s=0.0,
            end_s=total_duration_s,
            style={
                "font_size": template.watermark.font_size,
                "alpha": template.watermark.alpha,
                "font": library.brand.font_family,
            },
        )
    )

    audio_mix = AudioMixSpec(
        voiceover_path=bundle.voiceover.audio_path,
        bgm_path=bgm_path,
        bgm_volume=settings.compose.bgm_volume,
        ducking_threshold=settings.compose.ducking_threshold,
        ducking_ratio=settings.compose.ducking_ratio,
        ducking_attack_ms=settings.compose.ducking_attack_ms,
        ducking_release_ms=settings.compose.ducking_release_ms,
        loudnorm_i=settings.compose.loudnorm_i,
    )

    return ComposePlan(
        template_id=template.id,
        template_version=template.version,
        width=plan_width,
        height=plan_height,
        fps=settings.output.fps,
        total_duration_s=total_duration_s,
        timeline=timeline,
        subtitle_ass_path=str(subtitle_ass_path),
        overlays=overlays,
        audio_mix=audio_mix,
        ai_label_declared=True,
    )
