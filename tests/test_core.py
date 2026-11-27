import json
import logging
import os
from pathlib import Path

import pytest

from app.core.config import Settings, load_settings
from app.core.errors import ConfigError
from app.core.ffmpeg import resolve_ffmpeg
from app.core.ids import new_id, new_trace_id
from app.core.logging import bind_context, clear_context, configure_logging, get_logger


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
