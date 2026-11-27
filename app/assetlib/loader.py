from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import ValidationError

from app.assetlib.models import AssetLibrary
from app.core.errors import AssetValidationError
from app.core.util import canonical_json_bytes
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import AssetRepo


def _read_yaml(path: Path) -> Any:
    if not path.exists():
        raise AssetValidationError(f"missing asset file: {path}")
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise AssetValidationError(f"invalid YAML {path}: {exc}") from exc


def _read_mapping(path: Path) -> dict[str, Any]:
    data = _read_yaml(path)
    if not isinstance(data, dict):
        raise AssetValidationError(f"asset file root must be a mapping: {path}")
    return data


def _read_list_section(path: Path, key: str) -> list[Any]:
    entries = _read_mapping(path).get(key, [])
    if not isinstance(entries, list):
        raise AssetValidationError(f"'{key}' must be a list in {path}")
    return entries


def load_library(product_dir: Path) -> AssetLibrary:
    try:
        data = {
            "product": _read_mapping(product_dir / "profile.yaml"),
            "brand": _read_mapping(product_dir / "brand.yaml"),
            "media": _read_list_section(product_dir / "media.yaml", "media"),
            "reviews": _read_list_section(product_dir / "reviews.yaml", "reviews"),
            "audiences": _read_list_section(product_dir / "audiences.yaml", "audiences"),
            "compliance": _read_mapping(product_dir / "compliance.yaml"),
        }
        return AssetLibrary.model_validate(data)
    except ValidationError as exc:
        raise AssetValidationError(str(exc)) from exc


@dataclass(frozen=True)
class ValidationIssue:
    severity: str
    code: str
    message: str
    location: str


def validate_library(library: AssetLibrary, product_dir: Path) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    media_ids = {item.id for item in library.media}
    if library.brand.logo_asset_ref not in media_ids:
        issues.append(
            ValidationIssue(
                "error", "logo_ref_missing",
                f"logo_asset_ref '{library.brand.logo_asset_ref}' 不在素材库中", "brand.yaml",
            )
        )
    for item in library.media:
        if not (product_dir / item.file_ref).exists():
            issues.append(
                ValidationIssue("error", "media_file_missing", f"素材文件缺失: {item.file_ref}", f"media.yaml:{item.id}")
            )
        if item.license_status == "unknown":
            issues.append(
                ValidationIssue("warning", "license_unknown", f"素材 {item.id} 版权状态未知，禁止进入分镜", f"media.yaml:{item.id}")
            )
    for review in library.reviews:
        if review.authorization_status == "none":
            issues.append(
                ValidationIssue("warning", "review_unauthorized", f"评价 {review.id} 未授权，不得用于脚本", f"reviews.yaml:{review.id}")
            )
    if not library.compliance.platform_profiles:
        issues.append(ValidationIssue("warning", "no_platform_profiles", "未配置平台合规 profile", "compliance.yaml"))
    return issues


def _entry_hash(payload: dict[str, Any], file_bytes: bytes | None) -> str:
    digest = hashlib.sha256(canonical_json_bytes(payload))
    if file_bytes is not None:
        digest.update(file_bytes)
    return digest.hexdigest()


@dataclass
class ImportResult:
    total: int = 0
    new_assets: int = 0
    new_versions: int = 0
    unchanged: int = 0
    entries: list[tuple[str, str, int, bool]] = field(default_factory=list)


def import_library(
    db: Database, project_id: str, library: AssetLibrary, product_dir: Path, blobs: BlobStore
) -> ImportResult:
    repo = AssetRepo(db)
    result = ImportResult()
    entries: list[tuple[str, str, dict[str, Any], Path | None]] = [
        ("product", "profile", library.product.model_dump(), None),
        ("brand", "brand", library.brand.model_dump(), None),
    ]
    for item in library.media:
        entries.append(("media", item.id, item.model_dump(), product_dir / item.file_ref))
    for review in library.reviews:
        entries.append(("review", review.id, review.model_dump(), None))
    for audience in library.audiences:
        entries.append(("audience", audience.id, audience.model_dump(), None))
    entries.append(("compliance", "rules", library.compliance.model_dump(), None))
    for kind, key, payload, file_path in entries:
        blob_sha = None
        file_bytes = None
        if file_path is not None:
            resolved = file_path.resolve()
            if not resolved.is_relative_to(product_dir.resolve()):
                raise AssetValidationError(f"file_ref escapes product directory: {file_path}")
            if not resolved.exists():
                raise AssetValidationError(f"media file missing: {file_path}")
            file_bytes = resolved.read_bytes()
            blob_sha = blobs.put(file_bytes)
        content_hash = _entry_hash(payload, file_bytes)
        file_ref = str(file_path.relative_to(product_dir)) if file_path is not None else None
        _, version, changed = repo.upsert(project_id, kind, key, payload, content_hash, file_ref, blob_sha)
        result.total += 1
        if changed:
            result.new_versions += 1
            if version == 1:
                result.new_assets += 1
        else:
            result.unchanged += 1
        result.entries.append((kind, key, version, changed))
    return result
