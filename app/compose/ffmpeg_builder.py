from __future__ import annotations

import shlex
from pathlib import Path

from app.compose.planner import IMAGE_EXTENSIONS
from app.core.config import Settings
from app.core.errors import ProviderError
from app.core.events import EventRecorder, EventType
from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import run_media_tool
from app.stages.models import ComposePlan, OverlaySpec, TimelineItem


def _escape_filter_value(value: str) -> str:
    """Escape a value for two-pass FFmpeg `-filter_complex` single-quoted `'...'` options.

    Pass 1 (`parse_filter`) strips outer `'...'` while treating `\\` literally, and
    evaluates `\\\\` / `\\'` outside `'...'`. Pass 2 (`av_opt_set_from_string`)
    parses options with `av_get_token(..., ":")`, where `\\`, `:`, and `'` are
    special. Escaping `\\` -> `\\\\`, `:` -> `\\:`, and `'` -> `'\\\\\\''` produces
    exact round-trips across both passes.
    """
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "'\\\\\\''")


def _find_overlay(plan: ComposePlan, kind: str) -> OverlaySpec | None:
    for overlay in plan.overlays:
        if overlay.kind == kind:
            return overlay
    return None


def _build_fit_filters(item: TimelineItem, is_image: bool) -> list[str]:
    dur = item.target_duration_s
    if item.fit_mode == "slow":
        factor = dur / item.source_duration_s
        return [
            f"setpts={factor:.6f}*(PTS-STARTPTS)",
            f"trim=duration={dur:.6f}",
            "setpts=PTS-STARTPTS",
        ]
    if item.fit_mode == "freeze" and not is_image:
        pad_dur = max(0.0, dur - item.source_duration_s) + 0.5
        return [
            f"tpad=stop_mode=clone:stop_duration={pad_dur:.6f}",
            f"trim=duration={dur:.6f}",
            "setpts=PTS-STARTPTS",
        ]
    # "trim", "loop", or image input with -loop 1 -t
    return [f"trim=duration={dur:.6f}", "setpts=PTS-STARTPTS"]


def build_ffmpeg_args(
    plan: ComposePlan,
    output_path: Path,
    crf: int,
    watermark_text: str | None,
    settings: Settings,
) -> list[str]:
    """Build deterministic FFmpeg CLI argv for composing `plan` into `output_path`."""
    argv: list[str] = [
        resolve_ffmpeg(settings.ffmpeg.binary),
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
    ]

    phone_frame = _find_overlay(plan, "phone_frame")
    logo = _find_overlay(plan, "logo")
    cta = _find_overlay(plan, "cta")
    watermark = _find_overlay(plan, "watermark")

    needs_phone_frame = phone_frame is not None and any(item.ui_visible for item in plan.timeline)
    bg_color = str(phone_frame.style.get("bg_color", "#0B1220")) if phone_frame else "#0B1220"

    next_idx = 0
    shot_inputs: list[tuple[int, bool]] = []
    for item in plan.timeline:
        is_image = Path(item.source_path).suffix.lower() in IMAGE_EXTENSIONS
        if is_image:
            argv.extend(["-loop", "1", "-t", f"{item.target_duration_s:.6f}", "-i", item.source_path])
        elif item.fit_mode == "loop":
            argv.extend(["-stream_loop", "-1", "-i", item.source_path])
        else:
            argv.extend(["-i", item.source_path])
        shot_inputs.append((next_idx, is_image))
        next_idx += 1

    pf_idx: int | None = None
    if needs_phone_frame and phone_frame and phone_frame.asset_path:
        argv.extend(["-i", phone_frame.asset_path])
        pf_idx = next_idx
        next_idx += 1

    logo_idx: int | None = None
    if logo and logo.asset_path:
        argv.extend(["-i", logo.asset_path])
        logo_idx = next_idx
        next_idx += 1

    vo_idx = next_idx
    argv.extend(["-i", plan.audio_mix.voiceover_path])
    next_idx += 1

    bgm_idx: int | None = None
    if plan.audio_mix.bgm_path:
        argv.extend(["-stream_loop", "-1", "-i", plan.audio_mix.bgm_path])
        bgm_idx = next_idx
        next_idx += 1

    filters: list[str] = []

    ui_count = sum(1 for item in plan.timeline if item.ui_visible) if pf_idx is not None else 0
    if pf_idx is not None and phone_frame is not None and ui_count > 0:
        pf_w = int(phone_frame.width or plan.width)
        pf_h = int(phone_frame.height or plan.height)
        if ui_count == 1:
            filters.append(f"[{pf_idx}:v]scale={pf_w}:{pf_h},format=rgba[pf0]")
        else:
            pf_pads = "".join(f"[pf{k}]" for k in range(ui_count))
            filters.append(f"[{pf_idx}:v]scale={pf_w}:{pf_h},format=rgba,split={ui_count}{pf_pads}")

    pf_branch = 0
    for i, item in enumerate(plan.timeline):
        in_idx, is_image = shot_inputs[i]
        fit_parts = _build_fit_filters(item, is_image)

        if item.ui_visible and pf_idx is not None and phone_frame is not None:
            screen_w = int(phone_frame.style.get("screen_width", phone_frame.width or plan.width))
            screen_h = int(phone_frame.style.get("screen_height", phone_frame.height or plan.height))
            box_w = int(phone_frame.width or screen_w)
            box_h = int(phone_frame.height or screen_h)
            screen_x = phone_frame.x + max(0, (box_w - screen_w) // 2)
            screen_y = phone_frame.y + max(0, (box_h - screen_h) // 2)

            scr_chain = ",".join(
                fit_parts
                + [
                    f"scale={screen_w}:{screen_h}:force_original_aspect_ratio=decrease",
                    (
                        f"pad={plan.width}:{plan.height}:{screen_x}+({screen_w}-iw)/2:"
                        f"{screen_y}+({screen_h}-ih)/2:color={bg_color}"
                    ),
                    f"fps={plan.fps}",
                    "settb=AVTB",
                    "setsar=1",
                    "format=rgba",
                ]
            )
            filters.append(f"[{in_idx}:v]{scr_chain}[v{i}_scr]")
            filters.append(
                f"[v{i}_scr][pf{pf_branch}]overlay={phone_frame.x}:{phone_frame.y}:eof_action=repeat,"
                f"fps={plan.fps},settb=AVTB,setsar=1,format=yuv420p[v{i}]"
            )
            pf_branch += 1
        else:
            norm_chain = ",".join(
                fit_parts
                + [
                    f"scale={plan.width}:{plan.height}:force_original_aspect_ratio=decrease",
                    f"pad={plan.width}:{plan.height}:(ow-iw)/2:(oh-ih)/2:color={bg_color}",
                    f"fps={plan.fps}",
                    "settb=AVTB",
                    "setsar=1",
                    "format=yuv420p",
                ]
            )
            filters.append(f"[{in_idx}:v]{norm_chain}[v{i}]")

    # Assemble timeline with concat for cuts and xfade for crossfade/slide transitions.
    if len(plan.timeline) == 1:
        cur_v = "[v0]"
    else:
        pending_cuts: list[str] = ["[v0]"]
        cur_dur = plan.timeline[0].target_duration_s
        step_idx = 0

        for i in range(len(plan.timeline) - 1):
            curr_item = plan.timeline[i]
            next_item = plan.timeline[i + 1]
            overlap = round(curr_item.end_s - next_item.start_s, 6)

            if curr_item.transition in {"crossfade", "slide"} and overlap > 0.005:
                if len(pending_cuts) > 1:
                    concat_label = f"[vc{step_idx}]"
                    filters.append(f"{''.join(pending_cuts)}concat=n={len(pending_cuts)}:v=1:a=0{concat_label}")
                    step_idx += 1
                    cur_v = concat_label
                else:
                    cur_v = pending_cuts[0]

                xfade_type = "fade" if curr_item.transition == "crossfade" else "slideleft"
                offset = max(0.0, round(cur_dur - overlap, 6))
                xfade_label = f"[vx{step_idx}]"
                filters.append(
                    f"{cur_v}[v{i + 1}]xfade=transition={xfade_type}:duration={overlap:.6f}:offset={offset:.6f}{xfade_label}"
                )
                step_idx += 1
                cur_dur = round(cur_dur + next_item.target_duration_s - overlap, 6)
                pending_cuts = [xfade_label]
            else:
                pending_cuts.append(f"[v{i + 1}]")
                cur_dur = round(cur_dur + next_item.target_duration_s, 6)

        if len(pending_cuts) > 1:
            concat_label = f"[vc{step_idx}]"
            filters.append(f"{''.join(pending_cuts)}concat=n={len(pending_cuts)}:v=1:a=0{concat_label}")
            cur_v = concat_label
        else:
            cur_v = pending_cuts[0]

    # Hard subtitles
    escaped_ass = _escape_filter_value(plan.subtitle_ass_path)
    filters.append(f"{cur_v}ass=filename='{escaped_ass}'[v_sub]")
    cur_v = "[v_sub]"

    # Brand logo overlay
    if logo_idx is not None and logo is not None:
        logo_w = int(logo.width or 120)
        logo_h = int(logo.height or 120)
        filters.append(f"[{logo_idx}:v]scale={logo_w}:{logo_h},format=rgba[logo_scaled]")
        filters.append(f"{cur_v}[logo_scaled]overlay={logo.x}:{logo.y}:eof_action=repeat[v_logo]")
        cur_v = "[v_logo]"

    # Safe-area end CTA overlay
    if cta is not None and cta.text:
        bg = str(cta.style.get("bg", "#2F6BFF"))
        text_color = str(cta.style.get("text_color", "#FFFFFF"))
        font = _escape_filter_value(str(cta.style.get("font", "Hiragino Sans GB")))
        font_size = int(cta.style.get("font_size", 44))
        cta_w = int(cta.width or 400)
        cta_h = int(cta.height or 120)
        end_s = cta.end_s if cta.end_s is not None else plan.total_duration_s
        enable_expr = f"between(t,{cta.start_s:.3f},{end_s:.3f})"
        escaped_cta = _escape_filter_value(cta.text)

        filters.append(
            f"{cur_v}drawbox=x={cta.x}:y={cta.y}:w={cta_w}:h={cta_h}:"
            f"color={bg}@0.92:t=fill:enable='{enable_expr}'[v_ctabox]"
        )
        filters.append(
            f"[v_ctabox]drawtext=text='{escaped_cta}':font='{font}':fontsize={font_size}:"
            f"fontcolor={text_color}:x={cta.x}+({cta_w}-text_w)/2:y={cta.y}+({cta_h}-text_h)/2:"
            f"expansion=none:enable='{enable_expr}'[v_cta]"
        )
        cur_v = "[v_cta]"

    # Preview-only watermark (never emitted for final when watermark_text is None)
    if watermark_text:
        wm_style = watermark.style if watermark else {}
        wm_x = watermark.x if watermark else 60
        wm_y = watermark.y if watermark else 260
        wm_size = int(wm_style.get("font_size", 36))
        wm_alpha = float(wm_style.get("alpha", 0.45))
        wm_font = _escape_filter_value(str(wm_style.get("font", "Hiragino Sans GB")))
        escaped_wm = _escape_filter_value(watermark_text)
        filters.append(
            f"{cur_v}drawtext=text='{escaped_wm}':font='{wm_font}':fontsize={wm_size}:"
            f"fontcolor=white@{wm_alpha:.2f}:x={wm_x}:y={wm_y}:expansion=none,format=yuv420p[vout]"
        )
    else:
        filters.append(f"{cur_v}format=yuv420p[vout]")

    # Audio mix graph
    amix = plan.audio_mix
    if bgm_idx is not None:
        filters.append(f"[{vo_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[vo_sc][vo_mix]")
        filters.append(
            f"[{bgm_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,volume={amix.bgm_volume}[bgm_vol]"
        )
        filters.append(
            f"[bgm_vol][vo_sc]sidechaincompress=threshold={amix.ducking_threshold}:"
            f"ratio={amix.ducking_ratio}:attack={amix.ducking_attack_ms}:"
            f"release={amix.ducking_release_ms}[bgm_ducked]"
        )
        filters.append("[vo_mix][bgm_ducked]amix=inputs=2:duration=first:normalize=0[a_mixed]")
        filters.append(f"[a_mixed]loudnorm=I={amix.loudnorm_i}:TP=-1.5:LRA=11[aout]")
    else:
        filters.append(
            f"[{vo_idx}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"loudnorm=I={amix.loudnorm_i}:TP=-1.5:LRA=11[aout]"
        )

    argv.extend(
        [
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[vout]",
            "-map",
            "[aout]",
            "-c:v",
            settings.output.video_codec,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            settings.output.audio_codec,
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
        ]
    )
    if plan.ai_label_declared:
        argv.extend(["-metadata", "comment=ai_label_declared=true"])

    argv.append(str(output_path))
    return argv


def execute_compose(
    plan: ComposePlan,
    preview_path: Path,
    final_path: Path,
    settings: Settings,
    events: EventRecorder | None = None,
    run_id: str | None = None,
    stage_run_id: str | None = None,
    trace_id: str | None = None,
) -> tuple[Path, Path]:
    """Execute deterministic FFmpeg encoding for both `final` and `preview` outputs."""
    final_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.parent.mkdir(parents=True, exist_ok=True)

    runs = [
        ("final", final_path, settings.output.crf_final, None),
        ("preview", preview_path, settings.output.crf_preview, settings.compose.preview_watermark_text),
    ]
    for variant, target, crf, watermark in runs:
        argv = build_ffmpeg_args(
            plan=plan,
            output_path=target,
            crf=crf,
            watermark_text=watermark,
            settings=settings,
        )
        run_media_tool(argv, timeout_s=settings.retry.video_timeout_s)
        if not target.is_file():
            raise ProviderError(f"FFmpeg produced no {variant} output file: {target}")
        if events is not None:
            events.record(
                EventType.COMPOSE_EXECUTED,
                run_id=run_id,
                stage_run_id=stage_run_id,
                trace_id=trace_id,
                payload={
                    "variant": variant,
                    "output_path": str(target),
                    "crf": crf,
                    "argv": argv,
                    "command": shlex.join(argv),
                },
            )

    return preview_path, final_path
