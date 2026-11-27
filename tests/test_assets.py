import hashlib
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.assetlib.loader import import_library, load_library, validate_library
from app.assetlib.models import MediaAsset, ProductProfile, SellingPoint
from app.core.errors import AssetValidationError
from app.storage.blob_store import BlobStore
from app.storage.db import Database


def _copy_with_files(product_dir: Path, tmp_path: Path) -> Path:
    target = tmp_path / "flownote"
    target.mkdir()
    for yaml_file in product_dir.glob("*.yaml"):
        shutil.copy(yaml_file, target / yaml_file.name)
    library = load_library(target)
    for item in library.media:
        file_path = target / item.file_ref
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(b"placeholder")
    return target


def test_sample_library_loads(product_dir: Path) -> None:
    library = load_library(product_dir)
    assert library.product.name == "FlowNote 流记"
    assert len(library.media) >= 5
    assert any(not point.claimable for point in library.product.selling_points)


def test_missing_yaml_rejected(tmp_path: Path) -> None:
    with pytest.raises(AssetValidationError):
        load_library(tmp_path)


def test_validate_clean(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    issues = validate_library(load_library(target), target)
    assert [issue for issue in issues if issue.severity == "error"] == []


def test_broken_logo_ref_error(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    library = load_library(target)
    library.brand.logo_asset_ref = "missing_media"
    issues = validate_library(library, target)
    assert any(issue.code == "logo_ref_missing" and issue.severity == "error" for issue in issues)


def test_missing_media_file_error(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    library = load_library(target)
    (target / library.media[0].file_ref).unlink()
    issues = validate_library(library, target)
    assert any(issue.code == "media_file_missing" and issue.severity == "error" for issue in issues)


def test_unknown_license_warning(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    library = load_library(target)
    library.media[0].license_status = "unknown"
    issues = validate_library(library, target)
    assert any(issue.code == "license_unknown" and issue.severity == "warning" for issue in issues)


def test_missing_evidence_rejected() -> None:
    with pytest.raises(ValidationError):
        SellingPoint(id="sp", description="d", evidence="", evidence_source="s")


def test_duplicate_selling_point_ids_rejected() -> None:
    point = SellingPoint(id="sp", description="d", evidence="e", evidence_source="s")
    with pytest.raises(ValidationError):
        ProductProfile(name="n", tagline="t", audience_desc="a", selling_points=[point, point])


def test_import_idempotent(db: Database, project_id: str, product_dir: Path, tmp_path: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    library = load_library(target)
    blobs = BlobStore(tmp_path / "blobs")
    first = import_library(db, project_id, library, target, blobs)
    assert first.total > 0
    assert first.unchanged == 0
    assert first.new_assets == first.total
    second = import_library(db, project_id, library, target, blobs)
    assert second.unchanged == second.total
    assert second.new_versions == 0
    library.reviews[0].text += "！"
    third = import_library(db, project_id, library, target, blobs)
    assert third.new_versions == 1


def test_empty_yaml_rejected(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    (target / "media.yaml").write_text("", encoding="utf-8")
    with pytest.raises(AssetValidationError):
        load_library(target)


def test_list_root_yaml_rejected(tmp_path: Path, product_dir: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    (target / "media.yaml").write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(AssetValidationError):
        load_library(target)


def test_whitespace_evidence_rejected() -> None:
    with pytest.raises(ValidationError):
        SellingPoint(id="sp", description="d", evidence="   ", evidence_source="s")


def test_import_snapshots_media_blobs(db: Database, project_id: str, product_dir: Path, tmp_path: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    blobs = BlobStore(tmp_path / "blobs")
    library = load_library(target)
    import_library(db, project_id, library, target, blobs)
    for item in library.media:
        file_sha = hashlib.sha256((target / item.file_ref).read_bytes()).hexdigest()
        assert blobs.exists(file_sha)
    old_sha = hashlib.sha256((target / library.media[0].file_ref).read_bytes()).hexdigest()
    (target / library.media[0].file_ref).write_bytes(b"changed content")
    result = import_library(db, project_id, library, target, blobs)
    assert result.new_versions == 1
    assert blobs.exists(old_sha)
    assert blobs.exists(hashlib.sha256(b"changed content").hexdigest())


def test_import_missing_media_file_rejected(db: Database, project_id: str, product_dir: Path, tmp_path: Path) -> None:
    target = _copy_with_files(product_dir, tmp_path)
    library = load_library(target)
    (target / library.media[0].file_ref).unlink()
    with pytest.raises(AssetValidationError):
        import_library(db, project_id, library, target, BlobStore(tmp_path / "blobs"))


def test_media_file_ref_traversal_rejected() -> None:
    with pytest.raises(ValidationError):
        MediaAsset(id="m", kind="image", file_ref="../x.png", license_status="owned")
    with pytest.raises(ValidationError):
        MediaAsset(id="m", kind="image", file_ref="/abs/x.png", license_status="owned")
