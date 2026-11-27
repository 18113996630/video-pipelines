from __future__ import annotations

import os
import shutil
from pathlib import Path

from app.core.errors import ConfigError

FULL_BIN_DIR = Path("/opt/homebrew/opt/ffmpeg-full/bin")


def _resolve(configured: str, env_var: str, tool: str) -> str:
    if configured != "auto":
        return configured
    env_value = os.environ.get(env_var)
    if env_value:
        return env_value
    candidate = FULL_BIN_DIR / tool
    if candidate.exists():
        return str(candidate)
    found = shutil.which(tool)
    if found:
        return found
    raise ConfigError(f"{tool} not found; run: brew install ffmpeg-full")


def resolve_ffmpeg(configured: str = "auto") -> str:
    return _resolve(configured, "VP_FFMPEG", "ffmpeg")


def resolve_ffprobe(configured: str = "auto") -> str:
    return _resolve(configured, "VP_FFPROBE", "ffprobe")
