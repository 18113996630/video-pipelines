from pathlib import Path

import pytest

from app.core.media import probe_media
from app.providers.mock.tts import MockTTS
from app.providers.mock.video import MockVideoGen


def test_video_candidates_real_mp4_with_requested_specs(tmp_path: Path) -> None:
    provider = MockVideoGen(tmp_path)
    candidates = provider.generate("抽象渐变背景", duration_s=3.0, resolution=(540, 960), seed=7, count=2)
    assert len(candidates) == 2
    for candidate in candidates:
        assert candidate.path.exists()
        info = probe_media(candidate.path)
        assert info.duration_s == pytest.approx(3.0, abs=0.15)
        assert (info.width, info.height) == (540, 960)
        assert info.codec == "h264"
        assert candidate.resolution == (540, 960)
    assert candidates[0].path.read_bytes() != candidates[1].path.read_bytes()
    assert candidates[0].seed != candidates[1].seed


def test_video_same_seed_byte_identical(tmp_path: Path) -> None:
    provider = MockVideoGen(tmp_path)
    first = provider.generate("抽象渐变背景", duration_s=1.0, resolution=(320, 480), seed=11, count=1)
    first_bytes = first[0].path.read_bytes()
    second = provider.generate("抽象渐变背景", duration_s=1.0, resolution=(320, 480), seed=11, count=1)
    assert second[0].path.read_bytes() == first_bytes


def test_video_same_seed_different_specs_keeps_distinct_files(tmp_path: Path) -> None:
    provider = MockVideoGen(tmp_path)
    short = provider.generate("抽象渐变背景", duration_s=1.0, resolution=(320, 480), seed=11, count=1)[0]
    short_bytes = short.path.read_bytes()
    long = provider.generate("抽象渐变背景", duration_s=2.0, resolution=(320, 480), seed=11, count=1)[0]
    assert long.path != short.path
    assert short.path.read_bytes() == short_bytes
    assert probe_media(short.path).duration_s == pytest.approx(1.0, abs=0.15)
    assert probe_media(long.path).duration_s == pytest.approx(2.0, abs=0.15)
    other_prompt = provider.generate("另一段描述", duration_s=1.0, resolution=(320, 480), seed=11, count=1)[0]
    assert other_prompt.path != short.path
    assert short.path.read_bytes() == short_bytes


def test_tts_duration_follows_chinese_speech_rate(tmp_path: Path) -> None:
    provider = MockTTS(tmp_path)
    text = "你好世界" * 5
    result = provider.synthesize(text, voice="zh-CN-female", speed=1.0)
    assert result.path.exists()
    expected = len(text) / 4.5
    assert result.duration_s == pytest.approx(expected, abs=0.01)
    info = probe_media(result.path)
    assert info.duration_s == pytest.approx(expected, abs=0.1)
    faster = provider.synthesize(text, voice="zh-CN-female", speed=2.0)
    assert faster.duration_s == pytest.approx(expected / 2, abs=0.01)
    assert probe_media(faster.path).duration_s == pytest.approx(expected / 2, abs=0.1)


def test_tts_minimum_duration_for_short_text(tmp_path: Path) -> None:
    provider = MockTTS(tmp_path)
    result = provider.synthesize("好", voice="zh-CN-male", speed=1.0)
    assert result.duration_s == 0.5
    assert probe_media(result.path).duration_s == pytest.approx(0.5, abs=0.1)
