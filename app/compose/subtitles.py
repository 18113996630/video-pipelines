from __future__ import annotations

import re

from app.assetlib.models import SubtitleStyle
from app.stages.models import ComposePlan, SegmentTiming

HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def hex_to_ass_color(hex_color: str) -> str:
    """Convert `#RRGGBB` hex color string into ASS `&H00BBGGRR` format."""
    match = HEX_COLOR_RE.match(hex_color.strip())
    if not match:
        raise ValueError(f"Invalid hex color for ASS conversion: {hex_color!r}")
    rgb = match.group(1).upper()
    rr, gg, bb = rgb[0:2], rgb[2:4], rgb[4:6]
    return f"&H00{bb}{gg}{rr}"


def _wrap_paragraph(paragraph: str, max_chars_per_line: int) -> list[str]:
    if not paragraph:
        return []
    if max_chars_per_line <= 0 or len(paragraph) <= max_chars_per_line:
        return [paragraph]

    lines: list[str] = []
    remaining = paragraph
    while len(remaining) > max_chars_per_line:
        split_at = max_chars_per_line
        # Avoid breaking mid-word on ASCII space-delimited runs when possible.
        if remaining[split_at].isascii() and remaining[split_at].isalnum():
            space_idx = remaining.rfind(" ", 1, split_at + 1)
            if space_idx > 0:
                split_at = space_idx
        chunk = remaining[:split_at].rstrip()
        if chunk:
            lines.append(chunk)
        remaining = remaining[split_at:].lstrip()
    if remaining:
        lines.append(remaining)
    return lines


def wrap_subtitle_lines(text: str, max_chars_per_line: int) -> str:
    """Wrap subtitle text cleanly by character budget using ASS `\\N` line breaks."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not normalized:
        return ""
    wrapped_lines: list[str] = []
    for raw_para in normalized.split("\n"):
        para = " ".join(raw_para.split())
        if para:
            wrapped_lines.extend(_wrap_paragraph(para, max_chars_per_line))
    return "\\N".join(wrapped_lines)


def _format_ass_time(seconds: float) -> str:
    total_cs = max(0, round(seconds * 100))
    cs = total_cs % 100
    total_s = total_cs // 100
    sec = total_s % 60
    total_m = total_s // 60
    minute = total_m % 60
    hour = total_m // 60
    return f"{hour}:{minute:02d}:{sec:02d}.{cs:02d}"


def resolve_subtitle_style_for_plan(
    style: SubtitleStyle,
    plan: ComposePlan,
    gap: int = 32,
) -> SubtitleStyle:
    """Lift bottom-aligned subtitle margin_v above any CTA overlay to prevent overlap."""
    cta_overlays = [ov for ov in plan.overlays if ov.kind == "cta" and ov.height is not None]
    if not cta_overlays:
        return style
    min_margin_v = max(
        style.margin_v,
        *(plan.height - ov.y + gap for ov in cta_overlays),
    )
    return style.model_copy(update={"margin_v": min_margin_v})


def build_ass_subtitles(
    timings: list[SegmentTiming],
    style: SubtitleStyle,
    width: int,
    height: int,
) -> str:
    """Render an ASS subtitle document aligned to SegmentTiming entries."""
    primary = hex_to_ass_color(style.color)
    outline = hex_to_ass_color(style.outline_color)

    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Default,{style.font},{style.size},{primary},{primary},"
            f"{outline},&H80000000,0,0,0,0,100,100,0,0,1,{style.outline},0,"
            f"2,40,40,{style.margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for timing in timings:
        start = _format_ass_time(timing.start_s)
        end = _format_ass_time(timing.end_s)
        wrapped = wrap_subtitle_lines(timing.text, style.max_chars_per_line)
        lines.append(f"Dialogue: 0,{start},{end},Default,,0,0,0,,{wrapped}")

    return "\n".join(lines) + "\n"
