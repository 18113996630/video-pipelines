import subprocess
from pathlib import Path

import pytest

from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import extract_frame
from app.providers.base import Transcript, TranscriptSegment
from app.providers.mock.asr import MockASR
from app.providers.mock.ocr import MockOCR
from app.providers.mock.tts import MockTTS
from app.providers.mock.vlm import MockVLM


@pytest.fixture()
def wav_file(tmp_path: Path) -> Path:
    return MockTTS(tmp_path).synthesize("你好世界，这是一段测试配音。", voice="zh-CN-female", speed=1.0).path


@pytest.fixture()
def real_frames(tmp_path: Path) -> list[Path]:
    video = tmp_path / "tiny.mp4"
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
            str(video),
        ],
        check=True,
        capture_output=True,
        timeout=60,
    )
    return [
        extract_frame(video, 0.2, tmp_path / "frame_0.200.png"),
        extract_frame(video, 0.6, tmp_path / "frame_0.600.png"),
    ]


def test_asr_returns_reference_transcript(wav_file: Path) -> None:
    reference = Transcript(
        segments=[
            TranscriptSegment(start_s=0.0, end_s=2.0, text="第一句台词"),
            TranscriptSegment(start_s=2.0, end_s=4.0, text="第二句台词"),
        ]
    )
    result = MockASR(reference=reference).transcribe(wav_file)
    assert result == reference


def test_asr_injection_drops_trailing_char(wav_file: Path) -> None:
    reference = Transcript(segments=[TranscriptSegment(start_s=0.0, end_s=2.0, text="第一句台词")])
    result = MockASR(reference=reference, inject_errors=True).transcribe(wav_file)
    assert result.segments[0].text == "第一句台"


def test_asr_without_reference_uses_real_duration(wav_file: Path) -> None:
    provider = MockASR()
    first = provider.transcribe(wav_file)
    second = provider.transcribe(wav_file)
    assert first == second
    assert len(first.segments) == 2
    assert first.segments[0].start_s == 0.0
    expected_duration = len("你好世界，这是一段测试配音。") / 4.5
    assert first.segments[-1].end_s == pytest.approx(expected_duration, abs=0.1)
    assert first.segments[0].end_s == pytest.approx(first.segments[1].start_s)


def test_vlm_deterministic_score(real_frames: list[Path]) -> None:
    provider = MockVLM()
    first = provider.inspect(real_frames, "画面是否存在畸变？")
    second = provider.inspect(real_frames, "画面是否存在畸变？")
    assert first == second
    assert 0.0 <= first.score <= 1.0


def test_vlm_injected_issue_points_at_real_frame(real_frames: list[Path]) -> None:
    result = MockVLM(inject_issues=True).inspect(real_frames, "画面是否存在畸变？")
    assert len(result.issues) == 1
    assert result.issues[0].t_s == pytest.approx(0.2)
    assert result.issues[0].desc


def test_ocr_echoes_known_overlay_texts(real_frames: list[Path]) -> None:
    provider = MockOCR(known_texts=["FlowNote 流记", "立即体验"])
    results = provider.read(real_frames)
    assert len(results) == 2
    assert results[0].t_s == pytest.approx(0.2)
    assert results[1].t_s == pytest.approx(0.6)
    assert results[0].texts == ["FlowNote 流记", "立即体验"]
    assert len(results[0].boxes) == 2


def test_ocr_empty_frames_and_garbled_injection(real_frames: list[Path]) -> None:
    assert MockOCR().read([]) == []
    garbled = MockOCR(known_texts=["立即体验"], inject_garbled=True).read(real_frames[:1])
    assert garbled[0].texts == ["立即体验", "???"]
