from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core import media
from app.core.errors import ProviderError
from app.qc.base import QCContext
from app.qc.checks._common import aggregate_status
from app.qc.registry import register_check
from app.stages.models import QCCheckResult, QCEvidence

_CODEC_ALIASES: dict[str, str] = {
    "libx264": "h264",
    "h264_videotoolbox": "h264",
    "h264_nvenc": "h264",
    "h264": "h264",
    "avc1": "h264",
    "libx265": "hevc",
    "hevc_videotoolbox": "hevc",
    "hevc_nvenc": "hevc",
    "hevc": "hevc",
    "h265": "hevc",
    "libvpx-vp9": "vp9",
    "vp9": "vp9",
    "libvpx": "vp8",
    "vp8": "vp8",
    "aac": "aac",
    "libmp3lame": "mp3",
    "mp3": "mp3",
}


def _normalize_codec(codec: str) -> str:
    lowered = codec.strip().lower()
    return _CODEC_ALIASES.get(lowered, lowered)


def _parse_aspect_ratio(raw: str) -> float | None:
    if ":" not in raw:
        return None
    w_str, h_str = raw.split(":", 1)
    try:
        w = float(w_str.strip())
        h = float(h_str.strip())
    except ValueError:
        return None
    if w <= 0 or h <= 0:
        return None
    return w / h


@register_check(
    check_id="specs",
    category="specs",
    description="校验输出视频分辨率、比例、FPS、编码、文件大小及平台时长范围",
)
def check_specs(ctx: QCContext) -> QCCheckResult:
    """Validate probed output video specs against platform profile and output settings."""
    video_path = Path(ctx.composed.final_path)
    try:
        specs = media.probe_video_specs(video_path, ffprobe_binary=ctx.settings.ffmpeg.probe_binary)
    except (OSError, ProviderError) as exc:
        return QCCheckResult(
            check_id="specs",
            category="specs",
            status="fail",
            score=0.0,
            message=f"视频规格探测失败: {exc}",
            evidence=[QCEvidence(detail={"field": "probe", "path": str(video_path), "error": str(exc)})],
        )

    output = ctx.settings.output
    profile = ctx.library.compliance.platform_profiles.get(ctx.brief.platform)
    evidence: list[QCEvidence] = []
    fail_reasons: list[str] = []
    warn_reasons: list[str] = []

    def _record(severity: str, reason: str, detail: dict[str, Any]) -> None:
        evidence.append(QCEvidence(detail={"severity": severity, **detail}))
        if severity == "fail":
            fail_reasons.append(reason)
        else:
            warn_reasons.append(reason)

    if specs.width != output.width or specs.height != output.height:
        _record(
            "fail",
            f"分辨率不匹配({specs.width}x{specs.height}!={output.width}x{output.height})",
            {
                "field": "resolution",
                "actual": [specs.width, specs.height],
                "expected": [output.width, output.height],
            },
        )

    if profile is not None:
        expected_ratio = _parse_aspect_ratio(profile.aspect_ratio)
        actual_ratio = specs.width / specs.height
        if expected_ratio is not None and abs(actual_ratio - expected_ratio) > 0.02:
            _record(
                "fail",
                f"画幅比例不符合平台要求({profile.aspect_ratio})",
                {
                    "field": "aspect_ratio",
                    "actual": f"{specs.width}:{specs.height}",
                    "expected": profile.aspect_ratio,
                },
            )

    if specs.fps <= 0:
        _record(
            "fail",
            f"无效帧率({specs.fps})",
            {"field": "fps", "actual": specs.fps, "expected": output.fps},
        )
    elif abs(specs.fps - output.fps) > 1.0:
        _record(
            "warn",
            f"帧率偏差({specs.fps:.2f} vs {output.fps})",
            {"field": "fps", "actual": specs.fps, "expected": output.fps},
        )

    if _normalize_codec(specs.video_codec) != _normalize_codec(output.video_codec):
        _record(
            "fail",
            f"视频编码不匹配({specs.video_codec}!={output.video_codec})",
            {
                "field": "video_codec",
                "actual": specs.video_codec,
                "expected": output.video_codec,
            },
        )

    if output.audio_codec:
        if specs.audio_codec is None or _normalize_codec(specs.audio_codec) != _normalize_codec(output.audio_codec):
            _record(
                "fail",
                f"音频编码不匹配({specs.audio_codec}!={output.audio_codec})",
                {
                    "field": "audio_codec",
                    "actual": specs.audio_codec,
                    "expected": output.audio_codec,
                },
            )

    max_file_mb = min(output.max_file_mb, profile.max_file_mb) if profile is not None else output.max_file_mb
    actual_mb = specs.size_bytes / (1024.0 * 1024.0)
    if actual_mb > max_file_mb:
        _record(
            "fail",
            f"文件体积超限({actual_mb:.2f}MB>{max_file_mb:.2f}MB)",
            {
                "field": "max_file_mb",
                "actual_mb": round(actual_mb, 3),
                "max_file_mb": max_file_mb,
                "actual_bytes": specs.size_bytes,
            },
        )

    min_dur = profile.min_duration_s if profile is not None else output.min_duration_s
    max_dur = profile.max_duration_s if profile is not None else output.max_duration_s
    if specs.duration_s < min_dur or specs.duration_s > max_dur:
        _record(
            "fail",
            f"时长超出平台范围({specs.duration_s:.2f}s not in [{min_dur}, {max_dur}])",
            {
                "field": "duration_range",
                "actual_s": specs.duration_s,
                "min_s": min_dur,
                "max_s": max_dur,
            },
        )

    if ctx.brief.duration_target_s > 0:
        tol_pct = ctx.settings.generation.duration_tolerance_pct
        deviation = abs(specs.duration_s - ctx.brief.duration_target_s) / ctx.brief.duration_target_s
        if deviation > (tol_pct / 100.0):
            _record(
                "warn",
                f"总时长偏离目标({specs.duration_s:.2f}s vs {ctx.brief.duration_target_s:.2f}s)",
                {
                    "field": "duration_target_s",
                    "actual_s": specs.duration_s,
                    "target_s": ctx.brief.duration_target_s,
                    "deviation_pct": round(deviation * 100.0, 2),
                    "tolerance_pct": tol_pct,
                },
            )

    status, score = aggregate_status(bool(fail_reasons), bool(warn_reasons))
    if status == "pass":
        message = (
            f"视频规格校验通过 ({specs.width}x{specs.height}, {specs.fps:.1f}fps, "
            f"{specs.duration_s:.2f}s, {actual_mb:.2f}MB)"
        )
    else:
        issues = fail_reasons + warn_reasons
        message = "；".join(issues)

    return QCCheckResult(
        check_id="specs",
        category="specs",
        status=status,
        score=score,
        message=message,
        evidence=evidence,
    )
