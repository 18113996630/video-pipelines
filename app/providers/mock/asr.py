from __future__ import annotations

from pathlib import Path

from app.core.media import probe_media
from app.providers.base import Transcript, TranscriptSegment


class MockASR:
    """Offline ASR: echoes a reference transcript or fabricates deterministic segments from real audio length."""

    provider_name = "mock"
    model = "mock-asr"
    impl_version = "1"

    def __init__(self, reference: Transcript | None = None, inject_errors: bool = False) -> None:
        self._reference = reference
        self._inject_errors = inject_errors

    def transcribe(self, audio_path: Path) -> Transcript:
        if self._reference is not None:
            transcript = self._reference.model_copy(deep=True)
            if self._inject_errors and transcript.segments:
                first = transcript.segments[0]
                first.text = first.text[:-1]
            return transcript
        duration = probe_media(audio_path).duration_s
        midpoint = round(duration / 2, 3)
        return Transcript(
            segments=[
                TranscriptSegment(start_s=0.0, end_s=midpoint, text="模拟转写段落一"),
                TranscriptSegment(start_s=midpoint, end_s=round(duration, 3), text="模拟转写段落二"),
            ]
        )
