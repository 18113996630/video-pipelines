import builtins
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core.config import EdgeTtsConfig, ProvidersConfig, Settings, load_settings
from app.core.errors import ProviderConfigError
from app.core.media import MediaInfo
from app.providers.base import AudioResult, TTSProvider
from app.providers.edge_tts.provider import EdgeTTSProvider
from app.providers.registry import ProviderRegistry
from app.providers.runtime import CallContext
from app.storage.blob_store import BlobStore
from app.storage.db import Database


def test_edge_tts_missing_dependency_raises_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "edge_tts", raising=False)
    real_import = builtins.__import__

    def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "edge_tts" or name.startswith("edge_tts."):
            raise ImportError("No module named 'edge_tts'")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", fake_import)

    provider = EdgeTTSProvider(work_dir=tmp_path / "tts")
    with pytest.raises(ProviderConfigError, match="uv sync --extra tts"):
        provider.synthesize("你好世界", voice="zh-CN-XiaoxiaoNeural", speed=1.0)


def test_edge_tts_synthesize_transcodes_wav_and_computes_rate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, str]] = []
    media_cmds: list[list[str]] = []

    class FakeCommunicate:
        def __init__(self, *, text: str, voice: str, rate: str, volume: str) -> None:
            calls.append({"text": text, "voice": voice, "rate": rate, "volume": volume})

        async def save(self, audio_fname: str) -> None:
            Path(audio_fname).write_bytes(b"fake-mp3-bytes")

    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    monkeypatch.setattr("app.providers.edge_tts.provider.resolve_ffmpeg", lambda binary: "ffmpeg")

    def fake_run_media_tool(argv: list[str], timeout_s: float):
        media_cmds.append(argv)
        Path(argv[-1]).write_bytes(b"RIFFfakewav")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("app.providers.edge_tts.provider.run_media_tool", fake_run_media_tool)
    monkeypatch.setattr(
        "app.providers.edge_tts.provider.probe_media",
        lambda path, ffprobe_binary="auto": MediaInfo(duration_s=2.34, codec="pcm_s16le"),
    )

    provider = EdgeTTSProvider(
        work_dir=tmp_path / "tts",
        default_voice="zh-CN-XiaoxiaoNeural",
        rate="+5%",
        volume="-10%",
    )
    assert isinstance(provider, TTSProvider)

    res_default = provider.synthesize("测试默认语速", voice="", speed=1.0)
    res_fast = provider.synthesize("测试加速", voice="zh-CN-YunxiNeural", speed=1.2)
    res_slow = provider.synthesize("测试减速", voice="zh-CN-YunxiNeural", speed=0.8)

    assert isinstance(res_default, AudioResult)
    assert res_default.path.suffix == ".wav"
    assert res_default.path.exists()
    assert res_default.duration_s == pytest.approx(2.34)
    assert list((tmp_path / "tts").glob("*.mp3")) == []

    assert calls == [
        {"text": "测试默认语速", "voice": "zh-CN-XiaoxiaoNeural", "rate": "+5%", "volume": "-10%"},
        {"text": "测试加速", "voice": "zh-CN-YunxiNeural", "rate": "+20%", "volume": "-10%"},
        {"text": "测试减速", "voice": "zh-CN-YunxiNeural", "rate": "-20%", "volume": "-10%"},
    ]

    first_cmd = media_cmds[0]
    assert first_cmd[0] == "ffmpeg"
    assert "-ar" in first_cmd and first_cmd[first_cmd.index("-ar") + 1] == "44100"
    assert "-ac" in first_cmd and first_cmd[first_cmd.index("-ac") + 1] == "1"
    assert "-c:a" in first_cmd and first_cmd[first_cmd.index("-c:a") + 1] == "pcm_s16le"
    assert "-map_metadata" in first_cmd and first_cmd[first_cmd.index("-map_metadata") + 1] == "-1"


def test_registry_default_mock_and_edge_tts_selection(
    db: Database, tmp_path: Path, run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    default_settings = load_settings(Path("config.toml"))
    default_registry = ProviderRegistry(
        settings=default_settings,
        db=db,
        blobs=BlobStore(tmp_path / "blobs_default"),
        work_dir=tmp_path / "work_default",
    )
    assert default_registry.get("tts").provider_name == "mock"

    class FakeCommunicate:
        def __init__(self, *, text: str, voice: str, rate: str, volume: str) -> None:
            self.voice = voice
            self.rate = rate
            self.volume = volume

        async def save(self, audio_fname: str) -> None:
            Path(audio_fname).write_bytes(b"mp3")

    monkeypatch.setitem(sys.modules, "edge_tts", SimpleNamespace(Communicate=FakeCommunicate))
    monkeypatch.setattr("app.providers.edge_tts.provider.resolve_ffmpeg", lambda binary: "ffmpeg")
    monkeypatch.setattr(
        "app.providers.edge_tts.provider.run_media_tool",
        lambda argv, timeout_s: Path(argv[-1]).write_bytes(b"wav"),
    )
    monkeypatch.setattr(
        "app.providers.edge_tts.provider.probe_media",
        lambda path, ffprobe_binary="auto": MediaInfo(duration_s=1.5, codec="pcm_s16le"),
    )

    edge_settings = Settings(
        providers=ProvidersConfig(
            tts="edge_tts",
            edge_tts=EdgeTtsConfig(voice="zh-CN-YunxiNeural", rate="+10%", volume="+0%"),
        )
    )
    edge_registry = ProviderRegistry(
        settings=edge_settings,
        db=db,
        blobs=BlobStore(tmp_path / "blobs_edge"),
        work_dir=tmp_path / "work_edge",
    )
    wrapped = edge_registry.get("tts")
    assert wrapped.provider_name == "edge_tts"
    assert wrapped.model == "edge-tts"

    db.execute(
        "INSERT INTO stage_run(id, run_id, stage_key, attempt, status, trace_id) VALUES (?,?,?,?,?,?)",
        ("sr_edge", run_id, "S4", 1, "running", "trace_edge"),
    )
    result = wrapped.synthesize(
        "你好",
        voice="zh-CN-YunxiNeural",
        speed=1.0,
        context=CallContext(stage_key="S4", stage_run_id="sr_edge", trace_id="trace_edge"),
    )
    assert result.path.suffix == ".wav"
    assert result.duration_s == pytest.approx(1.5)
