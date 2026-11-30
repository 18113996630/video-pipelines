import json
import logging
import os
import subprocess
from pathlib import Path

import pytest

from app.core.config import Settings, load_settings
from app.core.errors import ConfigError, ProviderError
from app.core.events import EventType
from app.core.ffmpeg import resolve_ffmpeg, resolve_ffprobe
from app.core.ids import new_id, new_trace_id
from app.core.logging import bind_context, clear_context, configure_logging, get_logger
from app.core.media import probe_video_specs


def test_new_id_prefix_and_unique() -> None:
    values = {new_id("run") for _ in range(500)}
    assert len(values) == 500
    assert all(value.startswith("run_") for value in values)
    assert new_trace_id().startswith("trace_")


def test_settings_defaults() -> None:
    settings = Settings()
    assert settings.output.width == 1080
    assert settings.output.height == 1920
    assert settings.providers.llm == "mock"
    assert settings.pipeline.stages[0] == "S0"
    assert settings.actor == "owner"


def test_load_settings_toml_override(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("[output]\nwidth = 720\n", encoding="utf-8")
    settings = load_settings(config)
    assert settings.output.width == 720
    assert settings.output.height == 1920


def test_load_settings_env_override(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("VP_DATA_DIR", str(tmp_path / "custom"))
    settings = load_settings(tmp_path / "missing.toml")
    assert settings.paths.data_dir == tmp_path / "custom"


def test_logging_jsonl_context(tmp_path: Path) -> None:
    configure_logging(tmp_path, "INFO")
    try:
        bind_context(run_id="run_1", trace_id="trace_1")
        get_logger("test").info("你好", artifact_id="art_1")
        for handler in logging.getLogger().handlers:
            handler.flush()
        lines = (tmp_path / "app.jsonl").read_text(encoding="utf-8").strip().splitlines()
        record = json.loads(lines[-1])
        assert record["run_id"] == "run_1"
        assert record["trace_id"] == "trace_1"
        assert record["artifact_id"] == "art_1"
        assert record["event"] == "你好"
    finally:
        clear_context()
        logging.getLogger().handlers.clear()


def test_ffmpeg_resolver_override(monkeypatch) -> None:
    assert resolve_ffmpeg("/custom/ffmpeg") == "/custom/ffmpeg"
    monkeypatch.setenv("VP_FFMPEG", "/env/ffmpeg")
    assert resolve_ffmpeg() == "/env/ffmpeg"


def test_config_local_override(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text("[output]\nwidth = 1080\n", encoding="utf-8")
    (tmp_path / "config.local.toml").write_text(
        '[output]\nwidth = 720\n[providers]\nllm = "agy_cli"\n', encoding="utf-8"
    )
    settings = load_settings(tmp_path / "config.toml")
    assert settings.output.width == 720
    assert settings.output.height == 1920
    assert settings.providers.llm == "agy_cli"


def test_dotenv_loaded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("VP_TEST_KEY", raising=False)
    (tmp_path / ".env").write_text("VP_TEST_KEY=secret123\n", encoding="utf-8")
    load_settings(tmp_path / "config.toml")
    assert os.environ["VP_TEST_KEY"] == "secret123"


def test_config_unknown_key_rejected(tmp_path: Path) -> None:
    config = tmp_path / "config.toml"
    config.write_text("[outpt]\nwidth = 720\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config)


def test_load_settings_repo_config_m4_sections() -> None:
    repo_config = Path(__file__).resolve().parent.parent / "config.toml"
    settings = load_settings(repo_config)
    assert settings.providers.edge_tts.voice == "zh-CN-XiaoxiaoNeural"
    assert settings.providers.edge_tts.rate == "+0%"
    assert settings.providers.edge_tts.volume == "+0%"
    assert settings.compose.template == "vertical_9x16"
    assert settings.compose.bgm_volume == 0.25
    assert settings.compose.ducking_threshold == 0.03
    assert settings.compose.ducking_ratio == 6.0
    assert settings.compose.ducking_attack_ms == 20
    assert settings.compose.ducking_release_ms == 250
    assert settings.compose.loudnorm_i == -16.0
    assert settings.compose.xfade_duration_s == 0.3
    assert settings.compose.preview_watermark_text == "预览 PREVIEW"
    assert settings.compose.cta_duration_s == 3.0
    assert "edge-tts" in settings.pricing.models
    assert EventType.SUBJOB_FAILED == "subjob_failed"
    assert EventType.SHOT_SELECTED == "shot_selected"
    assert EventType.ASSET_UPLOADED == "asset_uploaded"
    assert EventType.COMPOSE_EXECUTED == "compose_executed"


def test_probe_video_specs_parses_ffprobe_output(tmp_path: Path, monkeypatch) -> None:
    video_file = tmp_path / "sample.mp4"
    video_file.write_bytes(b"\x00" * 4800)

    ffprobe_payload = {
        "format": {
            "duration": "6.500000",
            "bit_rate": "6500000",
        },
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "width": 1080,
                "height": 1920,
                "r_frame_rate": "30000/1001",
            },
            {
                "codec_type": "audio",
                "codec_name": "aac",
            },
        ],
    }

    def fake_run_media_tool(argv: list[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        assert "-show_format" in argv
        assert "-show_streams" in argv
        assert str(video_file) in argv
        return subprocess.CompletedProcess(
            args=argv,
            returncode=0,
            stdout=json.dumps(ffprobe_payload),
            stderr="",
        )

    monkeypatch.setattr("app.core.media.resolve_ffprobe", lambda _binary=None: "ffprobe")
    monkeypatch.setattr("app.core.media.run_media_tool", fake_run_media_tool)
    specs = probe_video_specs(video_file)
    assert specs.width == 1080
    assert specs.height == 1920
    assert specs.fps == pytest.approx(30000 / 1001)
    assert specs.duration_s == 6.5
    assert specs.bitrate_kbps == 6500.0
    assert specs.size_bytes == 4800
    assert specs.video_codec == "h264"
    assert specs.audio_codec == "aac"


def test_probe_video_specs_fallbacks_na_bitrate_zero_r_frame_rate_no_audio(tmp_path: Path, monkeypatch) -> None:
    video_file = tmp_path / "fallback.mp4"
    video_file.write_bytes(b"\x00" * 1234)

    ffprobe_payload = {
        "format": {
            "duration": "N/A",
            "bit_rate": "N/A",
        },
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 720,
                "height": 1280,
                "r_frame_rate": "0/1",
                "avg_frame_rate": "25/1",
                "duration": "4.25",
            }
        ],
    }

    monkeypatch.setattr("app.core.media.resolve_ffprobe", lambda _binary=None: "ffprobe")
    monkeypatch.setattr(
        "app.core.media.run_media_tool",
        lambda argv, timeout_s: subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=json.dumps(ffprobe_payload), stderr=""
        ),
    )
    specs = probe_video_specs(video_file)
    assert specs.width == 720
    assert specs.height == 1280
    assert specs.fps == 25.0
    assert specs.duration_s == 4.25
    assert specs.bitrate_kbps == 0.0
    assert specs.size_bytes == 1234
    assert specs.video_codec == "hevc"
    assert specs.audio_codec is None


@pytest.mark.parametrize(
    "stdout",
    [
        "{not-json",
        json.dumps({"format": {"duration": "0.0"}, "streams": [{"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1"}]}),
        json.dumps({"format": {"duration": "N/A"}, "streams": [{"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "30/1"}]}),
        json.dumps({"format": {"duration": "3.0"}, "streams": [{"codec_type": "video", "width": 1080, "height": 1920, "r_frame_rate": "0/1", "avg_frame_rate": "0/0"}]}),
        json.dumps({"format": {"duration": "3.0"}, "streams": [{"codec_type": "video", "r_frame_rate": "30/1"}]}),
        json.dumps({"format": {"duration": "3.0"}, "streams": [{"codec_type": "audio", "codec_name": "aac"}]}),
    ],
)
def test_probe_video_specs_invalid_payloads_raise_provider_error(
    tmp_path: Path, monkeypatch, stdout: str
) -> None:
    video_file = tmp_path / "broken.mp4"
    video_file.write_bytes(b"\x00" * 100)
    monkeypatch.setattr("app.core.media.resolve_ffprobe", lambda _binary=None: "ffprobe")
    monkeypatch.setattr(
        "app.core.media.run_media_tool",
        lambda argv, timeout_s: subprocess.CompletedProcess(
            args=argv, returncode=0, stdout=stdout, stderr=""
        ),
    )
    with pytest.raises(ProviderError):
        probe_video_specs(video_file)


def test_resolve_ffprobe_missing_raises_config_error(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("VP_FFPROBE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("app.core.ffmpeg.FULL_BIN_DIR", tmp_path / "missing-ffmpeg-full")
    with pytest.raises(ConfigError, match="ffprobe not found"):
        resolve_ffprobe()


def test_load_settings_repo_config_m5_sections() -> None:
    repo_config = Path(__file__).resolve().parent.parent / "config.toml"
    settings = load_settings(repo_config)
    assert settings.qc.sample_frame_count == 5
    assert settings.qc.vlm_fail_score == 0.6
    assert settings.qc.vlm_warn_score == 0.8
    assert settings.qc.asr_fail_similarity == 0.5
    assert settings.qc.asr_warn_similarity == 0.85
    assert settings.qc.max_subtitle_lines == 2
    assert settings.qc.cover_fractions == [0.1, 0.5, 0.85]
    assert settings.qc.worker_poll_interval_s == 1.0
    assert settings.qc.lease_ttl_s == 300
    assert EventType.QC_EXECUTED == "qc_executed"
    assert EventType.QC_FORCE_APPROVED == "qc_force_approved"
    assert EventType.JOB_ENQUEUED == "job_enqueued"
    assert EventType.JOB_RECOVERED == "job_recovered"
