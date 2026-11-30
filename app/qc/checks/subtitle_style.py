from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from app.qc.base import QCContext
from app.qc.checks._common import aggregate_status, closest_frame_str, find_garbled_marker
from app.qc.registry import register_check
from app.stages.models import OverlaySpec, QCCheckResult, QCEvidence

_OVERRIDE_TAG_RE = re.compile(r"\{[^}]*\}")
_LINE_BREAK_RE = re.compile(r"\\[Nn]|\n")


@dataclass
class _AssStyle:
    name: str
    alignment: int = 2
    margin_l: int = 0
    margin_r: int = 0
    margin_v: int = 0


@dataclass
class _AssDialogue:
    start_s: float
    end_s: float
    style_name: str
    margin_v: int
    raw_text: str


def _parse_ass_time(raw: str) -> float:
    parts = raw.strip().split(":")
    if len(parts) != 3:
        return 0.0
    try:
        hours = int(parts[0])
        minutes = int(parts[1])
        seconds = float(parts[2])
        return max(0.0, hours * 3600.0 + minutes * 60.0 + seconds)
    except ValueError:
        return 0.0


def _parse_int(raw: str, default: int = 0) -> int:
    try:
        return int(float(raw.strip()))
    except ValueError:
        return default


def _parse_ass_document(content: str, fallback_w: int, fallback_h: int) -> tuple[int, int, dict[str, _AssStyle], list[_AssDialogue]]:
    play_res_x = fallback_w
    play_res_y = fallback_h
    styles: dict[str, _AssStyle] = {}
    dialogues: list[_AssDialogue] = []

    section = ""
    style_cols: list[str] = []
    event_cols: list[str] = []

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line.lower()
            continue

        if section == "[script info]":
            if line.lower().startswith("playresx:"):
                play_res_x = _parse_int(line.split(":", 1)[1], fallback_w)
            elif line.lower().startswith("playresy:"):
                play_res_y = _parse_int(line.split(":", 1)[1], fallback_h)
            continue

        if section == "[v4+ styles]":
            if line.lower().startswith("format:"):
                style_cols = [c.strip().lower() for c in line.split(":", 1)[1].split(",")]
            elif line.lower().startswith("style:"):
                values = [v.strip() for v in line.split(":", 1)[1].split(",")]
                col_map = dict(zip(style_cols, values)) if style_cols else {}
                name = col_map.get("name") or (values[0] if values else "Default")
                alignment = _parse_int(col_map.get("alignment", values[18] if len(values) > 18 else "2"), 2)
                margin_l = _parse_int(col_map.get("marginl", values[19] if len(values) > 19 else "0"), 0)
                margin_r = _parse_int(col_map.get("marginr", values[20] if len(values) > 20 else "0"), 0)
                margin_v = _parse_int(col_map.get("marginv", values[21] if len(values) > 21 else "0"), 0)
                styles[name] = _AssStyle(
                    name=name,
                    alignment=alignment,
                    margin_l=margin_l,
                    margin_r=margin_r,
                    margin_v=margin_v,
                )
            continue

        if section == "[events]":
            if line.lower().startswith("format:"):
                event_cols = [c.strip().lower() for c in line.split(":", 1)[1].split(",")]
            elif line.lower().startswith("dialogue:"):
                body = line.split(":", 1)[1].lstrip()
                maxsplit = max(0, len(event_cols) - 1) if event_cols else 9
                values = body.split(",", maxsplit)
                col_map = dict(zip(event_cols, values)) if event_cols else {}
                start_raw = col_map.get("start", values[1] if len(values) > 1 else "0:00:00.00")
                end_raw = col_map.get("end", values[2] if len(values) > 2 else "0:00:00.00")
                style_name = (col_map.get("style") or (values[3] if len(values) > 3 else "Default")).strip()
                margin_v = _parse_int(col_map.get("marginv", values[7] if len(values) > 7 else "0"), 0)
                raw_text = col_map.get("text", values[9] if len(values) > 9 else "")
                dialogues.append(
                    _AssDialogue(
                        start_s=_parse_ass_time(start_raw),
                        end_s=_parse_ass_time(end_raw),
                        style_name=style_name,
                        margin_v=margin_v,
                        raw_text=raw_text,
                    )
                )

    return play_res_x, play_res_y, styles, dialogues


def _overlaps_cta(dlg: _AssDialogue, cta_overlays: list[OverlaySpec]) -> list[OverlaySpec]:
    hits: list[OverlaySpec] = []
    for ov in cta_overlays:
        ov_end = ov.end_s if ov.end_s is not None else float("inf")
        if dlg.end_s > ov.start_s and dlg.start_s < ov_end:
            hits.append(ov)
    return hits


@register_check(
    check_id="subtitle_style",
    category="subtitle",
    description="校验 ASS 字幕行数、单行字数、底部安全区/CTA 防遮挡及乱码",
)
def check_subtitle_style(ctx: QCContext) -> QCCheckResult:
    """Parse ASS subtitle file and validate layout, safe areas, CTA overlap, and text cleanliness."""
    plan = ctx.composed.compose_plan
    ass_path = Path(plan.subtitle_ass_path)
    if not ass_path.is_file():
        return QCCheckResult(
            check_id="subtitle_style",
            category="subtitle",
            status="fail",
            score=0.0,
            message=f"字幕文件不存在: {ass_path}",
            evidence=[QCEvidence(detail={"reason": "missing_ass_file", "path": str(ass_path)})],
        )

    content = ass_path.read_text(encoding="utf-8")
    _, play_res_y, styles, dialogues = _parse_ass_document(content, plan.width, plan.height)

    safe_area = ctx.library.brand.safe_area
    max_lines = ctx.settings.qc.max_subtitle_lines
    max_chars = ctx.library.brand.subtitle_style.max_chars_per_line
    cta_overlays = [ov for ov in plan.overlays if ov.kind == "cta"]

    evidence: list[QCEvidence] = []
    has_fail = False
    has_warn = False

    if not dialogues and ctx.script.segments:
        has_warn = True
        evidence.append(
            QCEvidence(
                t_s=0.0,
                frame_path=closest_frame_str(ctx, 0.0),
                detail={"reason": "no_dialogue_lines", "path": str(ass_path)},
            )
        )

    for dlg in dialogues:
        style = styles.get(dlg.style_name) or styles.get("Default") or _AssStyle(name=dlg.style_name)
        eff_margin_v = dlg.margin_v if dlg.margin_v > 0 else style.margin_v
        frame_path = closest_frame_str(ctx, dlg.start_s)

        plain_text = _OVERRIDE_TAG_RE.sub("", dlg.raw_text)
        garbled = find_garbled_marker(plain_text)
        if garbled is not None:
            has_fail = True
            evidence.append(
                QCEvidence(
                    t_s=dlg.start_s,
                    frame_path=frame_path,
                    detail={"reason": "garbled_subtitle", "marker": garbled, "text": plain_text},
                )
            )

        lines = [ln.strip() for ln in _LINE_BREAK_RE.split(plain_text) if ln.strip()]
        if len(lines) > max_lines:
            has_warn = True
            evidence.append(
                QCEvidence(
                    t_s=dlg.start_s,
                    frame_path=frame_path,
                    detail={
                        "reason": "too_many_lines",
                        "line_count": len(lines),
                        "max_lines": max_lines,
                        "text": plain_text,
                    },
                )
            )

        for line in lines:
            if len(line) > max_chars:
                has_warn = True
                evidence.append(
                    QCEvidence(
                        t_s=dlg.start_s,
                        frame_path=frame_path,
                        detail={
                            "reason": "line_too_long",
                            "char_count": len(line),
                            "max_chars_per_line": max_chars,
                            "line": line,
                        },
                    )
                )

        if style.alignment in (1, 2, 3):
            if eff_margin_v < safe_area.bottom:
                has_fail = True
                evidence.append(
                    QCEvidence(
                        t_s=dlg.start_s,
                        frame_path=frame_path,
                        detail={
                            "reason": "bottom_safe_area_violation",
                            "margin_v": eff_margin_v,
                            "safe_area_bottom": safe_area.bottom,
                        },
                    )
                )
            for cta in _overlaps_cta(dlg, cta_overlays):
                required_margin_v = play_res_y - cta.y
                if eff_margin_v < required_margin_v:
                    has_fail = True
                    evidence.append(
                        QCEvidence(
                            t_s=dlg.start_s,
                            frame_path=frame_path,
                            detail={
                                "reason": "cta_overlap",
                                "margin_v": eff_margin_v,
                                "required_margin_v": required_margin_v,
                                "cta_y": cta.y,
                            },
                        )
                    )
        elif style.alignment in (7, 8, 9) and eff_margin_v < safe_area.top:
            has_fail = True
            evidence.append(
                QCEvidence(
                    t_s=dlg.start_s,
                    frame_path=frame_path,
                    detail={
                        "reason": "top_safe_area_violation",
                        "margin_v": eff_margin_v,
                        "safe_area_top": safe_area.top,
                    },
                )
            )

    status, score = aggregate_status(has_fail, has_warn)
    if status == "pass":
        message = f"字幕样式校验通过 (共 {len(dialogues)} 条 Dialogue)"
    elif status == "warn":
        message = f"字幕排版超出建议阈值 (发现 {len(evidence)} 处告警)"
    else:
        message = f"字幕存在安全区/CTA遮挡或乱码问题 (发现 {len(evidence)} 处异常)"

    return QCCheckResult(
        check_id="subtitle_style",
        category="subtitle",
        status=status,
        score=score,
        message=message,
        evidence=evidence,
    )
