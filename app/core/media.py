from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from pydantic import BaseModel

from app.core.errors import ProviderError
from app.core.ffmpeg import resolve_ffmpeg, resolve_ffprobe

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


def probe_media(path: Path, ffprobe_binary: str = "auto") -> MediaInfo:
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
    payload = json.loads(completed.stdout)
    duration = float(payload.get("format", {}).get("duration", 0.0))
    video_stream = next(
        (stream for stream in payload.get("streams", []) if stream.get("codec_type") == "video"),
        None,
    )
    audio_stream = next(
        (stream for stream in payload.get("streams", []) if stream.get("codec_type") == "audio"),
        None,
    )
    width = int(video_stream["width"]) if video_stream else None
    height = int(video_stream["height"]) if video_stream else None
    codec = None
    if video_stream:
        codec = video_stream.get("codec_name")
    elif audio_stream:
        codec = audio_stream.get("codec_name")
    return MediaInfo(duration_s=duration, width=width, height=height, codec=codec)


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
