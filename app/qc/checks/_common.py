from __future__ import annotations

from typing import Literal

from app.qc.base import QCContext

QCStatus = Literal["pass", "warn", "fail"]


def closest_frame_str(ctx: QCContext, t_s: float) -> str | None:
    """Return string path to the sampled frame closest to t_s, if available."""
    frame = ctx.closest_frame(t_s)
    return str(frame) if frame is not None else None


def find_garbled_marker(text: str) -> str | None:
    """Detect common mojibake, replacement, or unexpected control markers in text."""
    if "???" in text:
        return "???"
    if "\ufffd" in text:
        return "\ufffd"
    if "□□□" in text:
        return "□□□"
    for ch in text:
        code = ord(ch)
        if (code < 32 and ch not in "\r\n\t") or code == 0x7F:
            return "control_char"
    return None


def aggregate_status(has_fail: bool, has_warn: bool) -> tuple[QCStatus, float]:
    """Compute overall check status and default score from fail/warn flags."""
    if has_fail:
        return "fail", 0.0
    if has_warn:
        return "warn", 0.7
    return "pass", 1.0
