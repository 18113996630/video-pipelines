from __future__ import annotations

import json
import math
import re
import subprocess
from fractions import Fraction
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from app.core.errors import ProviderError
from app.core.ffmpeg import resolve_ffmpeg, resolve_ffprobe
from app.stages.models import VideoSpecs

FRAME_NAME_PATTERN = re.compile(r"^frame_(\d+(?:\.\d+)?)\.png$")


class MediaInfo(BaseModel):
    duration_s: float
    width: int | None = None
    height: int | None = None
    codec: str | None = None


def run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s, check=False)
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"{argv[0]} timed out after {timeout_s}s") from exc
    if completed.returncode != 0:
        raise ProviderError(f"{argv[0]} exited {completed.returncode}: {completed.stderr[-2000:]}")
    return completed


def _probe_ffprobe_payload(path: Path, ffprobe_binary: str = "auto") -> dict[str, Any]:
    completed = run_media_tool(
        [
            resolve_ffprobe(ffprobe_binary),
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ],
        timeout_s=60.0,
    )
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"invalid ffprobe JSON for {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ProviderError(f"unexpected ffprobe payload type for {path}: {type(payload).__name__}")
    return payload


def _parse_optional_float(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or stripped.upper() == "N/A":
            return None
        raw = stripped
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _try_parse_frame_rate(raw: Any) -> float | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        rate = float(raw)
        return rate if math.isfinite(rate) and rate > 0 else None
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped or stripped.upper() == "N/A":
        return None
    try:
        rate = float(Fraction(stripped))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


def probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
    payload = _probe_ffprobe_payload(path, ffprobe_binary=ffprobe_binary)
    fmt = payload.get("format") or {}
    streams = payload.get("streams") or []
    duration = _parse_optional_float(fmt.get("duration")) or 0.0
    video_stream = next(
        (stream for stream in streams if isinstance(stream, dict) and stream.get("codec_type") == "video"),
        None,
    )
    audio_stream = next(
        (stream for stream in streams if isinstance(stream, dict) and stream.get("codec_type") == "audio"),
        None,
    )
    width = int(video_stream["width"]) if video_stream and "width" in video_stream else None
    height = int(video_stream["height"]) if video_stream and "height" in video_stream else None
    codec = None
    if video_stream:
        codec = video_stream.get("codec_name")
    elif audio_stream:
        codec = audio_stream.get("codec_name")
    return MediaInfo(duration_s=duration, width=width, height=height, codec=codec)


def probe_video_specs(path: Path, ffprobe_binary: str = "auto") -> VideoSpecs:
    """Probe detailed video stream and container specs using ffprobe."""
    payload = _probe_ffprobe_payload(path, ffprobe_binary=ffprobe_binary)
    streams = payload.get("streams") or []
    if not isinstance(streams, list):
        raise ProviderError(f"invalid ffprobe streams payload for {path}")
    video_stream = next(
        (stream for stream in streams if isinstance(stream, dict) and stream.get("codec_type") == "video"),
        None,
    )
    if video_stream is None:
        raise ProviderError(f"no video stream found in {path}")
    audio_stream = next(
        (stream for stream in streams if isinstance(stream, dict) and stream.get("codec_type") == "audio"),
        None,
    )

    fmt = payload.get("format") or {}
    if not isinstance(fmt, dict):
        fmt = {}

    fps = _try_parse_frame_rate(video_stream.get("r_frame_rate"))
    if fps is None:
        fps = _try_parse_frame_rate(video_stream.get("avg_frame_rate"))
    if fps is None:
        raise ProviderError(f"invalid or missing video frame rate in {path}")

    duration = _parse_optional_float(fmt.get("duration"))
    if duration is None or duration <= 0:
        duration = _parse_optional_float(video_stream.get("duration"))
    if duration is None or duration <= 0:
        raise ProviderError(f"invalid or missing video duration in {path}")

    bit_rate = _parse_optional_float(fmt.get("bit_rate"))
    if bit_rate is None or bit_rate < 0:
        bit_rate = _parse_optional_float(video_stream.get("bit_rate"))
    if bit_rate is None or bit_rate < 0:
        bit_rate = 0.0

    try:
        return VideoSpecs(
            width=int(video_stream["width"]),
            height=int(video_stream["height"]),
            fps=fps,
            duration_s=duration,
            bitrate_kbps=bit_rate / 1000.0,
            size_bytes=path.stat().st_size,
            video_codec=str(video_stream.get("codec_name") or "unknown"),
            audio_codec=audio_stream.get("codec_name") if audio_stream else None,
        )
    except (KeyError, TypeError, ValueError, OSError, ValidationError) as exc:
        raise ProviderError(f"failed to parse video specs for {path}: {exc}") from exc


def extract_frame(video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto") -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    run_media_tool(
        [
            resolve_ffmpeg(ffmpeg_binary),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            f"{t_s:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            str(target),
        ],
        timeout_s=120.0,
    )
    if not target.exists():
        raise ProviderError(f"frame extraction produced no file: {target}")
    return target


def frame_timestamp(path: Path) -> float | None:
    match = FRAME_NAME_PATTERN.match(path.name)
    if match is None:
        return None
    return float(match.group(1))
