from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from app.core.config import Settings
from app.core.errors import ProviderConfigError
from app.core.events import EventRecorder
from app.core.pricing import PricingTable
from app.core.prompts import PromptManager
from app.providers.base import CAPABILITIES
from app.providers.mock.asr import MockASR
from app.providers.mock.llm import MockLLM
from app.providers.mock.ocr import MockOCR
from app.providers.mock.tts import MockTTS
from app.providers.mock.video import MockVideoGen
from app.providers.mock.vlm import MockVLM
from app.providers.runtime import WRAPPED_CLASS, ProviderRuntime
from app.storage.blob_store import BlobStore
from app.storage.cache import CacheStore
from app.storage.db import Database


@dataclass
class ProviderContext:
    settings: Settings
    prompts: PromptManager
    work_dir: Path
    pricing: PricingTable


ProviderFactory = Callable[[ProviderContext], Any]

_FACTORIES: dict[str, dict[str, ProviderFactory]] = {capability: {} for capability in CAPABILITIES}


def register_provider(capability: str, name: str, factory: ProviderFactory) -> None:
    if capability not in _FACTORIES:
        raise ProviderConfigError(f"unknown capability: {capability}")
    _FACTORIES[capability][name] = factory


register_provider("llm", "mock", lambda ctx: MockLLM(ctx.prompts))
register_provider("video_gen", "mock", lambda ctx: MockVideoGen(ctx.work_dir, ctx.settings.ffmpeg.binary))
register_provider("tts", "mock", lambda ctx: MockTTS(ctx.work_dir, ctx.settings.ffmpeg.binary))
register_provider("vlm", "mock", lambda ctx: MockVLM())
register_provider("asr", "mock", lambda ctx: MockASR())
register_provider("ocr", "mock", lambda ctx: MockOCR())


def _agy_cli_factory(ctx: ProviderContext) -> Any:
    from app.providers.agy_cli.provider import AgyCliLLMProvider

    return AgyCliLLMProvider(
        model=ctx.settings.providers.agy_cli.model,
        pricing=ctx.pricing,
        binary=ctx.settings.providers.agy_cli.binary,
        timeout_s=ctx.settings.retry.llm_timeout_s,
    )


register_provider("llm", "agy_cli", _agy_cli_factory)


def _edge_tts_factory(ctx: ProviderContext) -> Any:
    from app.providers.edge_tts.provider import EdgeTTSProvider

    return EdgeTTSProvider(
        work_dir=ctx.work_dir,
        default_voice=ctx.settings.providers.edge_tts.voice,
        rate=ctx.settings.providers.edge_tts.rate,
        volume=ctx.settings.providers.edge_tts.volume,
        ffmpeg_binary=ctx.settings.ffmpeg.binary,
        ffprobe_binary=ctx.settings.ffmpeg.probe_binary,
    )


register_provider("tts", "edge_tts", _edge_tts_factory)


class ProviderRegistry:
    """Resolve capability providers from config (with per-stage overrides) and wrap them uniformly."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        blobs: BlobStore,
        work_dir: Path,
        prompts: PromptManager | None = None,
    ) -> None:
        self._settings = settings
        self._pricing = PricingTable(settings.pricing)
        self._context = ProviderContext(
            settings=settings,
            prompts=prompts or PromptManager(settings.paths.prompts_dir),
            work_dir=work_dir,
            pricing=self._pricing,
        )
        self._runtime = ProviderRuntime(
            settings=settings,
            db=db,
            blobs=blobs,
            cache=CacheStore(db, blobs),
            events=EventRecorder(db, settings.actor),
            work_dir=work_dir,
            pricing=self._pricing,
        )
        self._instances: dict[tuple[str, str], Any] = {}

    def get(self, capability: str, stage_key: str | None = None) -> Any:
        if capability not in _FACTORIES:
            raise ProviderConfigError(f"unknown capability: {capability}")
        name = getattr(self._settings.providers, capability)
        if stage_key is not None:
            name = self._settings.providers.overrides.get(stage_key, {}).get(capability, name)
        factory = _FACTORIES[capability].get(name)
        if factory is None:
            raise ProviderConfigError(f"unknown provider {name!r} for capability {capability!r}")
        cache_key = (capability, name)
        if cache_key not in self._instances:
            provider = factory(self._context)
            self._instances[cache_key] = WRAPPED_CLASS[capability](provider, self._runtime)
        return self._instances[cache_key]
