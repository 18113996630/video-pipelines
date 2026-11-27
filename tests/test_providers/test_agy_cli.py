import json
import os
import stat
import sys
from pathlib import Path

import pytest

from app.core.config import ModelPrice, PricingConfig, ProvidersConfig, Settings
from app.core.errors import ProviderConfigError, ProviderError, ProviderOutputError, ProviderTimeoutError
from app.core.pricing import PricingTable
from app.providers.agy_cli.provider import AgyCliLLMProvider
from app.providers.registry import ProviderRegistry
from app.providers.runtime import CallContext
from app.storage.blob_store import BlobStore
from app.storage.db import Database

FAKE_SCRIPT = """
import json, os, sys, time
record_path = os.environ["AGY_FAKE_RECORD"]
mode = os.environ.get("AGY_FAKE_MODE", "success")
argv = sys.argv[1:]
stdin_text = sys.stdin.read()
schema_content = None
if "--json-schema" in argv:
    schema_path = argv[argv.index("--json-schema") + 1]
    with open(schema_path, encoding="utf-8") as handle:
        schema_content = json.load(handle)
with open(record_path, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv, "stdin": stdin_text, "schema": schema_content}) + "\\n")
if mode == "sleep":
    time.sleep(5)
    sys.exit(0)
if mode == "exit1":
    sys.stderr.write("hard failure api_key=sk-secret1234567890")
    sys.exit(1)
print(json.dumps({"event": "init", "init": {"model": "test-model"}}))
if mode == "error":
    envelope = {"status": "ERROR", "response": "", "error": "upstream failed api_key=sk-secret1234567890", "usage": {}}
elif mode == "text_json":
    envelope = {"status": "SUCCESS", "response": "{\\"answer\\":\\"ok\\"}", "usage": {"input_tokens": 100, "output_tokens": 50}}
elif mode == "bad_text":
    envelope = {"status": "SUCCESS", "response": "not json at all", "usage": {}}
elif mode == "null_usage":
    envelope = {"status": "SUCCESS", "response": "{\\"answer\\":\\"ok\\"}", "structured_output": {"answer": "ok"}, "usage": None}
elif mode == "null_response":
    envelope = {"status": "SUCCESS", "response": None, "usage": {}}
else:
    envelope = {"status": "SUCCESS", "response": "{\\"answer\\":\\"ok\\"}", "structured_output": {"answer": "ok"}, "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 200}}
print(json.dumps({"event": "result", "result": envelope}))
"""

SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]}


@pytest.fixture()
def fake_agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    script = tmp_path / "agy-fake"
    script.write_text(f"#!{sys.executable}\n" + FAKE_SCRIPT, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("AGY_FAKE_RECORD", str(tmp_path / "record.jsonl"))
    monkeypatch.setenv("AGY_FAKE_MODE", "success")
    return script


def make_pricing() -> PricingTable:
    return PricingTable(
        PricingConfig(models={"test-model": ModelPrice(input_cny_per_mtok=10.0, output_cny_per_mtok=20.0, cache_read_cny_per_mtok=1.0)})
    )


def read_records(tmp_path: Path) -> list[dict]:
    record = tmp_path / "record.jsonl"
    if not record.exists():
        return []
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()]


def test_success_parses_envelope_and_argv(fake_agy: Path, tmp_path: Path) -> None:
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy), timeout_s=5.0)
    response = provider.complete("提示词全文内容", SCHEMA, {"effort": "low"})
    assert response.parsed == {"answer": "ok"}
    assert response.model_version == "test-model"
    assert response.usage["input_tokens"] == 100
    expected_cost = 100 / 1e6 * 10.0 + 50 / 1e6 * 20.0 + 200 / 1e6 * 1.0
    assert response.cost_cny == pytest.approx(expected_cost)
    assert response.raw["status"] == "SUCCESS"
    records = read_records(tmp_path)
    assert len(records) == 1
    argv = records[0]["argv"]
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--model") + 1] == "test-model"
    assert argv[argv.index("--print-timeout") + 1] == "5s"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[-2:] == ["--print", ""]
    assert records[0]["schema"] == SCHEMA
    stdin_message = json.loads(records[0]["stdin"].strip())
    assert stdin_message["event"] == "user"
    assert stdin_message["message"]["content"][0]["text"] == "提示词全文内容"


def test_error_envelope_redacted(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "error")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    with pytest.raises(ProviderError) as excinfo:
        provider.complete("p", SCHEMA)
    assert "sk-secret1234567890" not in str(excinfo.value)


def test_null_usage_normalized_to_empty(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "null_usage")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    response = provider.complete("p", SCHEMA)
    assert response.parsed == {"answer": "ok"}
    assert response.usage == {}
    assert response.cost_cny == 0.0


def test_null_response_with_schema_raises_output_error(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "null_response")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    with pytest.raises(ProviderOutputError):
        provider.complete("p", SCHEMA)


def test_nonzero_exit_raises(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "exit1")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    with pytest.raises(ProviderError) as excinfo:
        provider.complete("p", SCHEMA)
    assert "sk-secret1234567890" not in str(excinfo.value)


def test_timeout_raises(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "sleep")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy), timeout_s=0.2)
    with pytest.raises(ProviderTimeoutError):
        provider.complete("p", SCHEMA)


def test_missing_binary_is_config_error(tmp_path: Path) -> None:
    provider = AgyCliLLMProvider(model="m", pricing=make_pricing(), binary=str(tmp_path / "nope"))
    with pytest.raises(ProviderConfigError):
        provider.complete("p", SCHEMA)


def test_text_json_fallback_and_bad_text(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    monkeypatch.setenv("AGY_FAKE_MODE", "text_json")
    assert provider.complete("p", SCHEMA).parsed == {"answer": "ok"}
    monkeypatch.setenv("AGY_FAKE_MODE", "bad_text")
    with pytest.raises(ProviderOutputError):
        provider.complete("p", SCHEMA)


def test_schemaless_plain_text_returns_parsed_none(fake_agy: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGY_FAKE_MODE", "bad_text")
    provider = AgyCliLLMProvider(model="test-model", pricing=make_pricing(), binary=str(fake_agy))
    response = provider.complete("p")
    assert response.parsed is None
    assert response.text == "not json at all"


def test_registry_integration_cache_hit(fake_agy: Path, db: Database, tmp_path: Path, run_id: str) -> None:
    settings = Settings(
        providers=ProvidersConfig(llm="agy_cli", agy_cli={"model": "test-model", "binary": str(fake_agy)}),
        pricing=PricingConfig(models={"test-model": ModelPrice(input_cny_per_mtok=10.0, output_cny_per_mtok=20.0)}),
    )
    registry = ProviderRegistry(settings, db, BlobStore(tmp_path / "blobs"), tmp_path / "work")
    db.execute(
        "INSERT INTO stage_run(id, run_id, stage_key, attempt, status, trace_id) VALUES (?,?,?,?,?,?)",
        ("sr_agy", run_id, "S2", 1, "running", "trace_agy"),
    )
    wrapped = registry.get("llm")
    context = CallContext(stage_key="S2", stage_run_id="sr_agy")
    first = wrapped.complete("同样的提示词", SCHEMA, context=context)
    second = wrapped.complete("同样的提示词", SCHEMA, context=context)
    assert first.parsed == second.parsed == {"answer": "ok"}
    assert second.cost_cny == 0.0
    assert len(read_records(tmp_path)) == 1
    rows = db.query("SELECT cache_hit, cost_cny FROM model_call WHERE stage_run_id='sr_agy' ORDER BY rowid")
    assert rows[0]["cache_hit"] == 0 and rows[0]["cost_cny"] > 0
    assert rows[1]["cache_hit"] == 1 and rows[1]["cost_cny"] == 0.0
