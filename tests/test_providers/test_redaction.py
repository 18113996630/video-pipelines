import json
import logging
from pathlib import Path

import pytest

from app.core.logging import configure_logging, get_logger
from app.core.redaction import REDACTED, redact_obj, redact_text
from app.storage.db import Database
from app.storage.repositories import EventRepo


def test_sk_token_masked() -> None:
    text = "call failed with key sk-abcdef1234567890XYZ end"
    assert "sk-abcdef1234567890XYZ" not in redact_text(text)
    assert REDACTED in redact_text(text)


def test_bearer_token_masked() -> None:
    text = "Authorization: Bearer abc123def456ghi789"
    redacted = redact_text(text)
    assert "abc123def456ghi789" not in redacted
    assert "Bearer" in redacted


def test_assignment_patterns_masked_keep_key_name() -> None:
    for text in ("api_key=supersecret123", "token: abcdef9999", "PASSWORD = hunter2hunter2"):
        redacted = redact_text(text)
        assert REDACTED in redacted
    assert "supersecret123" not in redact_text("api_key=supersecret123")
    assert "api_key" in redact_text("api_key=supersecret123")


def test_json_style_assignment_masked() -> None:
    text = '{"api_key": "sk-live-abcdef123456", "model": "m"}'
    redacted = redact_text(text)
    assert "sk-live-abcdef123456" not in redacted
    assert '"model": "m"' in redacted


def test_env_secret_value_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_SERVICE_API_KEY", "env-secret-value-123456")
    text = "upstream said env-secret-value-123456 is invalid"
    assert "env-secret-value-123456" not in redact_text(text)


def test_short_env_value_not_replaced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MY_TOKEN", "short")
    assert redact_text("the word short stays") == "the word short stays"


def test_normal_text_untouched() -> None:
    text = "模型调用成功，耗时 120ms，输出 42 tokens"
    assert redact_text(text) == text


def test_redact_obj_recursive() -> None:
    payload = {
        "error": "Bearer abcdef123456789",
        "nested": [{"api_key": "sk-abcdef1234567890"}],
        "usage": {"input_tokens": 100, "output_tokens": 50},
        "count": 3,
    }
    redacted = redact_obj(payload)
    serialized = json.dumps(redacted, ensure_ascii=False)
    assert "abcdef123456789" not in serialized
    assert "sk-abcdef1234567890" not in serialized
    assert redacted["usage"] == {"input_tokens": 100, "output_tokens": 50}
    assert redacted["count"] == 3


def test_redact_obj_masks_secret_named_string_values() -> None:
    payload = {"api_key": "plainvalue", "token": "anothervalue", "safe": "plainvalue"}
    redacted = redact_obj(payload)
    assert redacted["api_key"] == REDACTED
    assert redacted["token"] == REDACTED
    assert redacted["safe"] == "plainvalue"


def test_bare_key_assignment_and_access_key_masked() -> None:
    assert "abc123def456" not in redact_text("key=abc123def456")
    assert redact_obj({"access_key": "plainaccess"})["access_key"] == REDACTED


def test_nested_secret_dict_leaves_masked() -> None:
    payload = {"authorization": {"value": "nested-secret", "scheme": "Bearer"}, "usage": {"input_tokens": 10}}
    redacted = redact_obj(payload)
    serialized = json.dumps(redacted)
    assert "nested-secret" not in serialized
    assert redacted["usage"] == {"input_tokens": 10}


def test_token_count_keys_not_masked() -> None:
    payload = {"input_tokens": 100, "cache_read_tokens": 50, "output_tokens": 25}
    assert redact_obj(payload) == payload
    assert redact_obj({"max_tokens": 512}) == {"max_tokens": 512}
    assert redact_obj({"tokens": "plainsecretvalue"})["tokens"] == REDACTED


def test_compound_token_assignments_masked() -> None:
    for text in (
        "upstream rejected access_token=abc123def456ghi789",
        "refresh_token: abc123def456ghi789",
        "id_token=abc123def456ghi789",
        "client_secret=abc123def456ghi789",
        "x-api-key: abc123def456ghi789",
    ):
        redacted = redact_text(text)
        assert "abc123def456ghi789" not in redacted, text
        assert REDACTED in redacted, text
    assert "access_token" in redact_text("access_token=abc123def456ghi789")


def test_bare_tokens_assignment_masked_but_counts_kept() -> None:
    assert "plainsecretvalue" not in redact_text('{"tokens": "plainsecretvalue"}')
    assert "plainsecretvalue" not in redact_text("tokens=plainsecretvalue")
    assert redact_text("input_tokens=100 max_tokens: 512") == "input_tokens=100 max_tokens: 512"


def test_monkey_assignment_not_masked() -> None:
    assert redact_text("monkey=banana12345") == "monkey=banana12345"
    assert redact_text("donkey=banana12345") == "donkey=banana12345"


def test_event_payload_redacted_before_storage(db: Database) -> None:
    repo = EventRepo(db)
    event_id = repo.append("model_call", "owner", payload={"api_key": "sk-abcdef1234567890", "ok": True})
    row = db.query_one("SELECT payload FROM event WHERE id=?", (event_id,))
    assert "sk-abcdef1234567890" not in row["payload"]
    assert REDACTED in row["payload"]


def test_log_output_redacted(tmp_path: Path) -> None:
    configure_logging(tmp_path / "logs", "INFO")
    logger = get_logger("test.redaction")
    logger.info("provider failed", error="Bearer abc123def456ghi789", api_key="sk-abcdef1234567890")
    for handler in logging.getLogger().handlers:
        handler.flush()
    content = (tmp_path / "logs" / "app.jsonl").read_text(encoding="utf-8")
    assert "abc123def456ghi789" not in content
    assert "sk-abcdef1234567890" not in content
    assert REDACTED in content
