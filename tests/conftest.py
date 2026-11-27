from pathlib import Path

import pytest

from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo


@pytest.fixture()
def db(tmp_path: Path):
    database = Database(tmp_path / "test.db")
    database.migrate()
    yield database
    database.close()


@pytest.fixture()
def project_id(db: Database) -> str:
    return ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")


@pytest.fixture()
def run_id(db: Database, project_id: str) -> str:
    return RunRepo(db).create(project_id)


@pytest.fixture()
def store(tmp_path: Path, db: Database) -> ArtifactStore:
    return ArtifactStore(db, tmp_path / "artifacts", BlobStore(tmp_path / "blobs"))


@pytest.fixture()
def product_dir() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "flownote"
