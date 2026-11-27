from pathlib import Path

import pytest

from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.cache import CacheHit, CacheKeyParts, CacheStore, compute_cache_key
from app.storage.db import Database


def make_parts(**overrides: object) -> CacheKeyParts:
    defaults: dict[str, object] = {
        "stage_key": "S2",
        "provider": "mock",
        "model": "mock-llm",
        "params": {"temperature": 0.2},
        "prompt_template_id": "s2.script",
        "prompt_template_hash": "tmplhash",
        "rendered_prompt_hash": "prompthash",
        "input_shas": ["aaa", "bbb"],
        "asset_hashes": ["ccc", "ddd"],
        "provider_impl_version": "1",
    }
    defaults.update(overrides)
    return CacheKeyParts(**defaults)


def test_same_parts_same_key() -> None:
    assert compute_cache_key(make_parts()) == compute_cache_key(make_parts())


def test_input_and_asset_order_insensitive() -> None:
    reordered = make_parts(input_shas=["bbb", "aaa"], asset_hashes=["ddd", "ccc"])
    assert compute_cache_key(reordered) == compute_cache_key(make_parts())


def test_params_key_order_insensitive() -> None:
    reordered = make_parts(params={"top_p": 0.9, "temperature": 0.2})
    baseline = make_parts(params={"temperature": 0.2, "top_p": 0.9})
    assert compute_cache_key(reordered) == compute_cache_key(baseline)


@pytest.mark.parametrize(
    "overrides",
    [
        {"stage_key": "S3"},
        {"provider": "agy_cli"},
        {"model": "other-model"},
        {"params": {"temperature": 0.9}},
        {"prompt_template_id": "s3.storyboard"},
        {"prompt_template_hash": "otherhash"},
        {"rendered_prompt_hash": "otherprompt"},
        {"input_shas": ["aaa", "zzz"]},
        {"asset_hashes": ["ccc", "zzz"]},
        {"provider_impl_version": "2"},
    ],
)
def test_any_field_change_changes_key(overrides: dict[str, object]) -> None:
    assert compute_cache_key(make_parts(**overrides)) != compute_cache_key(make_parts())


def test_cross_run_same_content_hits_same_key(db: Database, store: ArtifactStore, run_id: str) -> None:
    from app.storage.repositories import RunRepo

    other_run = RunRepo(db).create(db.query_one("SELECT project_id FROM run WHERE id=?", (run_id,))["project_id"])
    payload = {"text": "同一份输入内容"}
    first_artifact = store.create_artifact(run_id, "S1", "creative", "json")
    second_artifact = store.create_artifact(other_run, "S1", "creative", "json")
    first_version = store.add_json_version(first_artifact, payload, "model", "mock")
    second_version = store.add_json_version(second_artifact, payload, "model", "mock")
    assert first_version.artifact_id != second_version.artifact_id
    assert first_version.sha256 == second_version.sha256
    key_first = compute_cache_key(make_parts(input_shas=[first_version.sha256]))
    key_second = compute_cache_key(make_parts(input_shas=[second_version.sha256]))
    assert key_first == key_second


def test_cache_store_round_trip_and_hit_count(db: Database, tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    cache = CacheStore(db, blobs)
    blob_sha = blobs.put(b'{"answer":"ok"}')
    key = compute_cache_key(make_parts())
    assert cache.get(key) is None
    cache.put(key, blob_sha, {"kind": "llm"})
    hit = cache.get(key)
    assert isinstance(hit, CacheHit)
    assert hit.blob_sha == blob_sha
    assert hit.payload_meta == {"kind": "llm"}
    assert cache.blob_bytes(hit) == b'{"answer":"ok"}'
    cache.get(key)
    row = db.query_one("SELECT hit_count FROM cache_entry WHERE key=?", (key,))
    assert row["hit_count"] == 2


def test_cache_put_idempotent_keeps_hit_count(db: Database, tmp_path: Path) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    cache = CacheStore(db, blobs)
    blob_sha = blobs.put(b"payload")
    key = compute_cache_key(make_parts())
    cache.put(key, blob_sha, {"kind": "llm"})
    cache.get(key)
    cache.put(key, blob_sha, {"kind": "llm"})
    row = db.query_one("SELECT hit_count FROM cache_entry WHERE key=?", (key,))
    assert row["hit_count"] == 1
