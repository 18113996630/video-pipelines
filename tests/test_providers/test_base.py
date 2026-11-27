import subprocess
from pathlib import Path

import pytest

from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import extract_frame, frame_timestamp, probe_media
from app.providers.base import (
    ASRProvider,
    AudioResult,
    FrameText,
    LLMProvider,
    LLMResponse,
    OCRProvider,
    Transcript,
    TranscriptSegment,
    TTSProvider,
    VideoCandidate,
    VideoGenProvider,
    VLMProvider,
    VLMResult,
)


class DummyProvider:
    provider_name = "dummy"
    model = "dummy-model"
    impl_version = "1"

    def complete(self, prompt: str, json_schema: dict | None = None, params: dict | None = None) -> LLMResponse:
        return LLMResponse(text="{}", usage={})

    def generate(self, prompt: str, duration_s: float, resolution: tuple[int, int], seed: int, count: int) -> list[VideoCandidate]:
        return []

    def synthesize(self, text: str, voice: str, speed: float) -> AudioResult:
        return AudioResult(path=Path("x.wav"), duration_s=1.0)

    def inspect(self, frame_paths: list[Path], question: str, json_schema: dict | None = None) -> VLMResult:
        return VLMResult(score=1.0, issues=[])

    def transcribe(self, audio_path: Path) -> Transcript:
        return Transcript(segments=[TranscriptSegment(start_s=0.0, end_s=1.0, text="x")])

    def read(self, frame_paths: list[Path]) -> list[FrameText]:
        return []


def test_dummy_satisfies_all_protocols() -> None:
    dummy = DummyProvider()
    assert isinstance(dummy, LLMProvider)
    assert isinstance(dummy, VideoGenProvider)
    assert isinstance(dummy, TTSProvider)
    assert isinstance(dummy, VLMProvider)
    assert isinstance(dummy, ASRProvider)
    assert isinstance(dummy, OCRProvider)

@pytest.fixture()
def tiny_mp4(tmp_path: Path) -> Path:
    target = tmp_path / "tiny.mp4"
    subprocess.run(
        [
            resolve_ffmpeg(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x240:d=1:r=15",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            str(target),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return target


def test_probe_media_reports_duration_and_size(tiny_mp4: Path) -> None:
    info = probe_media(tiny_mp4)
    assert info.duration_s == pytest.approx(1.0, abs=0.1)
    assert info.width == 320
    assert info.height == 240
    assert info.codec == "h264"


def test_extract_frame_writes_real_png(tiny_mp4: Path, tmp_path: Path) -> None:
    target = tmp_path / "frame_0.500.png"
    result = extract_frame(tiny_mp4, 0.5, target)
    assert result == target
    assert target.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert frame_timestamp(target) == pytest.approx(0.5)


def test_frame_timestamp_rejects_other_names(tmp_path: Path) -> None:
    assert frame_timestamp(tmp_path / "cover.png") is None
    assert frame_timestamp(tmp_path / "frame_abc.png") is None
