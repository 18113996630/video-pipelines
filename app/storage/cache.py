from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Sequence

from app.core.util import canonical_json_bytes, utc_now_iso
from app.storage.blob_store import BlobStore
from app.storage.db import Database


@dataclass(frozen=True)
class CacheKeyParts:
    """Identity of a capability call per design §5.3; deliberately excludes artifact_id."""

    stage_key: str | None
    provider: str
    model: str
    params: dict[str, Any] = field(default_factory=dict)
    prompt_template_id: str | None = None
    prompt_template_hash: str | None = None
    rendered_prompt_hash: str | None = None
    input_shas: Sequence[str] = ()
    asset_hashes: Sequence[str] = ()
    provider_impl_version: str = "1"


def compute_cache_key(parts: CacheKeyParts) -> str:
    payload = {
        "stage_key": parts.stage_key,
        "provider": parts.provider,
        "model": parts.model,
        "params": parts.params,
        "prompt_template_id": parts.prompt_template_id,
        "prompt_template_hash": parts.prompt_template_hash,
        "rendered_prompt_hash": parts.rendered_prompt_hash,
        "input_shas": sorted(parts.input_shas),
        "asset_hashes": sorted(parts.asset_hashes),
        "provider_impl_version": parts.provider_impl_version,
    }
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


@dataclass(frozen=True)
class CacheHit:
    blob_sha: str
    payload_meta: dict[str, Any]


class CacheStore:
    def __init__(self, db: Database, blobs: BlobStore) -> None:
        self._db = db
        self._blobs = blobs

    def get(self, key: str) -> CacheHit | None:
        row = self._db.query_one("SELECT * FROM cache_entry WHERE key=?", (key,))
        if row is None:
            return None
        self._db.execute("UPDATE cache_entry SET hit_count = hit_count + 1 WHERE key=?", (key,))
        return CacheHit(blob_sha=row["blob_sha"], payload_meta=json.loads(row["payload_meta"]))

    def put(self, key: str, blob_sha: str, payload_meta: dict[str, Any]) -> None:
        self._db.execute(
            "INSERT OR IGNORE INTO cache_entry(key, blob_sha, payload_meta, created_at) VALUES (?,?,?,?)",
            (key, blob_sha, canonical_json_bytes(payload_meta).decode("utf-8"), utc_now_iso()),
        )

    def delete(self, key: str) -> None:
        self._db.execute("DELETE FROM cache_entry WHERE key=?", (key,))

    def blob_bytes(self, hit: CacheHit) -> bytes:
        return self._blobs.get_path(hit.blob_sha).read_bytes()
