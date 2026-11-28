from __future__ import annotations

from dataclasses import dataclass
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
