from __future__ import annotations

import hashlib
from pathlib import Path

from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import run_media_tool
from app.providers.base import AudioResult

CHARS_PER_SECOND = 4.5


class MockTTS:
    """Offline TTS: sine-wave audio whose length follows an approximate Chinese speech rate."""

    provider_name = "mock"
    model = "mock-tts"
    impl_version = "1"

    def __init__(self, work_dir: Path, ffmpeg_binary: str = "auto") -> None:
        self._work_dir = work_dir
        self._ffmpeg = ffmpeg_binary
        self._work_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(self, text: str, voice: str, speed: float) -> AudioResult:
        char_count = sum(1 for char in text if not char.isspace())
        duration = max(0.5, round(char_count / (CHARS_PER_SECOND * speed), 3))
        voice_digest = hashlib.sha256(voice.encode("utf-8")).hexdigest()
        frequency = 300 + int(voice_digest[:8], 16) % 300
        request_digest = hashlib.sha256(f"{text}|{voice}|{speed}".encode("utf-8")).hexdigest()[:16]
        target = self._work_dir / f"mocktts_{request_digest}.wav"
        fade_start = max(0.0, duration - 0.05)
        run_media_tool(
            [
                resolve_ffmpeg(self._ffmpeg),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"sine=frequency={frequency}:duration={duration:.3f}",
                "-af",
                f"afade=t=in:d=0.05,afade=t=out:st={fade_start:.3f}:d=0.05",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                "-map_metadata",
                "-1",
                "-fflags",
                "+bitexact",
                str(target),
            ],
            timeout_s=60.0,
        )
        return AudioResult(path=target, duration_s=duration)
