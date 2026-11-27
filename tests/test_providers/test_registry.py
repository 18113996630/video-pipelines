from pathlib import Path

import pytest

from app.core.config import ProvidersConfig, Settings, load_settings
from app.core.errors import ProviderConfigError
from app.core.pricing import PricingTable
from app.providers.base import ASRProvider, LLMProvider, OCRProvider, TTSProvider, VideoGenProvider, VLMProvider
from app.providers.registry import ProviderContext, ProviderRegistry, register_provider
from app.providers.runtime import CallContext
from app.storage.blob_store import BlobStore
from app.storage.db import Database


def test_token_usage_cost_estimation() -> None:
    settings = load_settings(Path("config.toml"))
    table = PricingTable(settings.pricing)
    usage = {"input_tokens": 1000, "output_tokens": 500, "cache_read_tokens": 2000}
    expected = 1000 / 1e6 * 21.6 + 500 / 1e6 * 108.0 + 2000 / 1e6 * 2.16
    assert table.estimate_cost_cny("claude-sonnet-4-6", usage) == pytest.approx(expected)


def test_mock_models_cost_zero() -> None:
    settings = load_settings(Path("config.toml"))
    table = PricingTable(settings.pricing)
    for model in ("mock-llm", "mock-video", "mock-tts", "mock-vlm", "mock-asr", "mock-ocr"):
        assert table.estimate_cost_cny(model, {"input_tokens": 999999, "duration_s": 100}) == 0.0


def test_unknown_model_cost_zero() -> None:
    settings = load_settings(Path("config.toml"))
    table = PricingTable(settings.pricing)
    assert table.estimate_cost_cny("no-such-model", {"input_tokens": 1000}) == 0.0


def test_per_second_and_per_call_pricing(tmp_path: Path) -> None:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[pricing.models."video-x"]\nper_second_cny = 0.5\n'
        '[pricing.models."call-x"]\nper_call_cny = 0.1\n',
        encoding="utf-8",
    )
    table = PricingTable(load_settings(config_file).pricing)
    assert table.estimate_cost_cny("video-x", {"duration_s": 10}) == pytest.approx(5.0)
    assert table.estimate_cost_cny("video-x", {"seconds": 2}) == pytest.approx(1.0)
    assert table.estimate_cost_cny("call-x", {"frames": 3}) == pytest.approx(0.1)


def test_config_defaults_and_toml_overrides(tmp_path: Path) -> None:
    defaults = Settings()
    assert defaults.providers.overrides == {}
    assert defaults.providers.agy_cli.model == "claude-sonnet-4-6"
    assert defaults.providers.agy_cli.binary == "agy"
    assert defaults.retry.aux_timeout_s == 60.0
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        '[providers.overrides.S2]\nllm = "agy_cli"\n'
        '[providers.agy_cli]\nmodel = "other-model"\n',
        encoding="utf-8",
    )
    loaded = load_settings(config_file)
    assert loaded.providers.overrides == {"S2": {"llm": "agy_cli"}}
    assert loaded.providers.agy_cli.model == "other-model"


def test_override_typos_rejected(tmp_path: Path) -> None:
    from app.core.errors import ConfigError

    unknown_stage = tmp_path / "bad_stage.toml"
    unknown_stage.write_text('[providers.overrides.S9]\nllm = "mock"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(unknown_stage)
    unknown_capability = tmp_path / "bad_cap.toml"
    unknown_capability.write_text('[providers.overrides.S2]\nllm_typo = "mock"\n', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(unknown_capability)


def test_thinking_tokens_priced_at_configured_rate() -> None:
    settings = load_settings(Path("config.toml"))
    table = PricingTable(settings.pricing)
    usage = {"input_tokens": 0, "output_tokens": 0, "thinking_tokens": 1000}
    assert table.estimate_cost_cny("claude-sonnet-4-6", usage) == pytest.approx(1000 / 1e6 * 108.0)


class FakeRegisteredLLM:
    provider_name = "fake_registered"
    model = "fake-registered-llm"
    impl_version = "1"

    def complete(self, prompt: str, json_schema: dict | None = None, params: dict | None = None):
        from app.providers.base import LLMResponse

        return LLMResponse(text="{}", usage={})


def make_registry(db: Database, tmp_path: Path, settings: Settings | None = None) -> ProviderRegistry:
    return ProviderRegistry(
        settings=settings or Settings(),
        db=db,
        blobs=BlobStore(tmp_path / "blobs"),
        work_dir=tmp_path / "work",
    )


def test_registry_resolves_all_mock_capabilities(db: Database, tmp_path: Path) -> None:
    registry = make_registry(db, tmp_path)
    protocols = {
        "llm": LLMProvider,
        "video_gen": VideoGenProvider,
        "tts": TTSProvider,
        "vlm": VLMProvider,
        "asr": ASRProvider,
        "ocr": OCRProvider,
    }
    for capability, protocol in protocols.items():
        wrapped = registry.get(capability)
        assert isinstance(wrapped, protocol)
        assert wrapped.provider_name == "mock"


def test_stage_override_and_instance_reuse(db: Database, tmp_path: Path) -> None:
    register_provider("llm", "fake_registered", lambda ctx: FakeRegisteredLLM())
    settings = Settings(providers=ProvidersConfig(overrides={"S2": {"llm": "fake_registered"}}))
    registry = make_registry(db, tmp_path, settings)
    assert registry.get("llm", "S2").provider_name == "fake_registered"
    assert registry.get("llm").provider_name == "mock"
    assert registry.get("llm") is registry.get("llm")


def test_unknown_provider_or_capability_raises(db: Database, tmp_path: Path) -> None:
    registry = make_registry(db, tmp_path)
    with pytest.raises(ProviderConfigError):
        registry.get("no_such_capability")
    settings = Settings(providers=ProvidersConfig(llm="no_such_provider"))
    other = make_registry(db, tmp_path, settings)
    with pytest.raises(ProviderConfigError):
        other.get("llm")


def test_registry_end_to_end_mock_llm_cache(db: Database, tmp_path: Path, run_id: str) -> None:
    registry = make_registry(db, tmp_path)
    db.execute(
        "INSERT INTO stage_run(id, run_id, stage_key, attempt, status, trace_id) VALUES (?,?,?,?,?,?)",
        ("sr_reg", run_id, "S2", 1, "running", "trace_reg"),
    )
    wrapped = registry.get("llm")
    context = CallContext(stage_key="S2", stage_run_id="sr_reg", trace_id="trace_reg")
    first = wrapped.complete("上下文无关输入", {"title": "Unknown", "type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}, context=context)
    second = wrapped.complete("上下文无关输入", {"title": "Unknown", "type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}, context=context)
    assert first.parsed == second.parsed
    assert second.cost_cny == 0.0
    rows = db.query("SELECT cache_hit FROM model_call WHERE stage_run_id='sr_reg' ORDER BY rowid")
    assert [row["cache_hit"] for row in rows] == [0, 1]
