from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.core.config import Settings
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database


@dataclass
class StageContext:
    run_id: str
    stage_run_id: str
    stage_key: str
    attempt: int
    settings: Settings
    db: Database
    artifact_store: ArtifactStore
    blobs: BlobStore
    feedback_text: str | None = None

    def read_upstream_json(self, stage_key: str, slot: str) -> dict[str, Any]:
        row = self.db.query_one(
            "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = ? AND slot = ?",
            (self.run_id, stage_key, slot),
        )
        if row is None or int(row["active_version"]) <= 0:
            raise KeyError(f"Artifact not found for stage {stage_key}, slot {slot}")
        data = self.artifact_store.read_json(row["id"], int(row["active_version"]))
        if not isinstance(data, dict):
            raise ValueError(f"Artifact {row['id']} version {row['active_version']} is not a dict")
        return data

    def get_project_asset_dir(self) -> Path:
        row = self.db.query_one("SELECT project_id FROM run WHERE id = ?", (self.run_id,))
        if row is None:
            raise ValueError(f"Run {self.run_id} not found")
        project_id = row["project_id"]
        prow = self.db.query_one("SELECT name FROM project WHERE id = ?", (project_id,))
        if prow is None:
            raise ValueError(f"Project {project_id} not found")

        candidates = [
            Path(self.settings.paths.assets_dir) / prow["name"].lower(),
            Path(self.settings.paths.assets_dir) / prow["name"],
            Path(self.settings.paths.assets_dir) / "products" / prow["name"].lower(),
            Path(self.settings.paths.assets_dir) / "products" / prow["name"],
        ]
        for candidate in candidates:
            if candidate.exists() and (candidate / "profile.yaml").exists():
                return candidate
        fallback = Path(self.settings.paths.assets_dir) / "flownote"
        if fallback.exists() and (fallback / "profile.yaml").exists():
            return fallback
        raise FileNotFoundError(f"Asset library not found for project {prow['name']} in {candidates}")

    def get_project_asset_library(self) -> Any:
        from app.assetlib.loader import load_library

        return load_library(self.get_project_asset_dir())

    def get_provider(self, capability: str) -> Any:
        from app.providers.registry import ProviderRegistry

        work_dir = self.settings.paths.data_dir / "work"
        registry = ProviderRegistry(
            settings=self.settings,
            db=self.db,
            blobs=self.blobs,
            work_dir=work_dir,
        )
        return registry.get(capability, stage_key=self.stage_key)


@dataclass
class StageResult:
    output_payloads: dict[str, Any]


StageRunner = Callable[[StageContext], StageResult]


@dataclass
class StageDef:
    key: str
    order: int
    name: str
    gate_required: bool
    optional: bool
    input_keys: list[str]
    output_slots: list[str]
    runner: StageRunner | None = None

    def __call__(self, runner: StageRunner) -> StageDef:
        self.runner = runner
        return self
