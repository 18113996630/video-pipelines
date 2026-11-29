from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from app.core.errors import PipelineError, ProviderConfigError, ProviderError
from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import probe_media, run_media_tool
from app.providers.base import AudioResult


class EdgeTTSProvider:
    """Optional TTS adapter using edge-tts; converts output MP3 to 44.1kHz mono pcm_s16le WAV."""

    provider_name = "edge_tts"
    model = "edge-tts"
    impl_version = "1"

    def __init__(
        self,
        work_dir: Path,
        default_voice: str = "zh-CN-XiaoxiaoNeural",
        rate: str = "+0%",
        volume: str = "+0%",
        ffmpeg_binary: str = "auto",
        ffprobe_binary: str = "auto",
    ) -> None:
        self._work_dir = work_dir
        self._default_voice = default_voice
        self._rate = rate
        self._volume = volume
        self._ffmpeg = ffmpeg_binary
        self._ffprobe = ffprobe_binary
        self._work_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(self, text: str, voice: str, speed: float) -> AudioResult:
        try:
            import edge_tts
        except ImportError as exc:
            raise ProviderConfigError("edge-tts is not installed; run: uv sync --extra tts") from exc

        if speed <= 0:
            raise ProviderConfigError(f"tts speed must be > 0, got {speed}")

        target_voice = voice.strip() if voice and voice.strip() else self._default_voice
        effective_rate = self._rate if speed == 1.0 else f"{round((speed - 1.0) * 100):+d}%"
        request_digest = hashlib.sha256(
            f"{text}|{target_voice}|{effective_rate}|{self._volume}".encode("utf-8")
        ).hexdigest()[:16]
        mp3_path = self._work_dir / f"edgetts_{request_digest}.mp3"
        wav_path = self._work_dir / f"edgetts_{request_digest}.wav"

        communicate = edge_tts.Communicate(
            text=text,
            voice=target_voice,
            rate=effective_rate,
            volume=self._volume,
        )
        try:
            try:
                asyncio.run(communicate.save(str(mp3_path)))
            except PipelineError:
                raise
            except Exception as exc:
                raise ProviderError(f"edge_tts synthesis failed: {exc}") from exc

            run_media_tool(
                [
                    resolve_ffmpeg(self._ffmpeg),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-i",
                    str(mp3_path),
                    "-ar",
                    "44100",
                    "-ac",
                    "1",
                    "-c:a",
                    "pcm_s16le",
                    "-map_metadata",
                    "-1",
                    str(wav_path),
                ],
                timeout_s=60.0,
            )
        finally:
            mp3_path.unlink(missing_ok=True)

        info = probe_media(wav_path, self._ffprobe)
        return AudioResult(path=wav_path, duration_s=info.duration_s)
