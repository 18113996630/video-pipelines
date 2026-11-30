from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal

from app.assetlib.models import AssetLibrary
from app.core.config import Settings
from app.core.media import frame_timestamp
from app.core.prompts import PromptManager, RenderedPrompt
from app.providers.base import FrameText, Transcript, VLMResult
from app.providers.runtime import CallContext
from app.stages.models import (
    AssetBundle,
    Brief,
    ComposedVideo,
    QCCheckResult,
    Script,
    Storyboard,
)
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database

CheckCategory = Literal["specs", "subtitle", "visual", "compliance"]


@dataclass
class QCContext:
    """Shared execution context and lazy-cached provider helpers for S6 QC checks."""

    run_id: str
    stage_run_id: str
    attempt: int
    trace_id: str
    settings: Settings
    db: Database
    artifact_store: ArtifactStore
    blobs: BlobStore
    composed: ComposedVideo
    script: Script
    storyboard: Storyboard
    bundle: AssetBundle
    brief: Brief
    library: AssetLibrary
    frames: list[Path]
    prompts: PromptManager
    _transcript_cache: Transcript | None = field(default=None, init=False, repr=False)
    _ocr_cache: list[FrameText] | None = field(default=None, init=False, repr=False)
    _provider_registry: Any = field(default=None, init=False, repr=False)

    def _get_provider(self, capability: str) -> Any:
        if self._provider_registry is None:
            from app.providers.registry import ProviderRegistry

            self._provider_registry = ProviderRegistry(
                settings=self.settings,
                db=self.db,
                blobs=self.blobs,
                work_dir=self.settings.paths.data_dir / "work",
                prompts=self.prompts,
            )
        return self._provider_registry.get(capability, stage_key="S6")

    def _call_context(self, *, prompt: RenderedPrompt | None = None) -> CallContext:
        return CallContext(
            stage_key="S6",
            run_id=self.run_id,
            stage_run_id=self.stage_run_id,
            trace_id=self.trace_id,
            input_shas=[self.composed.final_blob_sha],
            prompt=prompt,
        )

    def get_transcript(self) -> Transcript:
        """Transcribe the composed video via ASRProvider and cache for the QC run."""
        if self._transcript_cache is None:
            asr = self._get_provider("asr")
            self._transcript_cache = asr.transcribe(
                Path(self.composed.final_path),
                context=self._call_context(),
            )
        return self._transcript_cache

    def get_ocr_texts(self) -> list[FrameText]:
        """Run OCRProvider on sampled frames and cache for the QC run."""
        if self._ocr_cache is None:
            ocr = self._get_provider("ocr")
            self._ocr_cache = ocr.read(
                self.frames,
                context=self._call_context(),
            )
        return self._ocr_cache

    def inspect_vlm(self, question: RenderedPrompt) -> VLMResult:
        """Inspect sampled frames with VLMProvider using a rendered prompt template."""
        vlm = self._get_provider("vlm")
        return vlm.inspect(
            self.frames,
            question.text,
            context=self._call_context(prompt=question),
        )

    def closest_frame(self, t_s: float) -> Path | None:
        """Return the sampled frame whose timestamp is nearest to t_s, or None if unavailable."""
        best_frame: Path | None = None
        best_delta: float | None = None
        for frame in self.frames:
            ts = frame_timestamp(frame)
            if ts is None:
                continue
            delta = abs(ts - t_s)
            if best_delta is None or delta < best_delta:
                best_delta = delta
                best_frame = frame
        return best_frame


CheckRunner = Callable[[QCContext], QCCheckResult]


@dataclass
class CheckDef:
    """Plugin definition for a single S6 quality control check."""

    check_id: str
    category: CheckCategory
    description: str
    runner: CheckRunner | None = None

    def __call__(self, runner: CheckRunner) -> CheckDef:
        self.runner = runner
        return self
