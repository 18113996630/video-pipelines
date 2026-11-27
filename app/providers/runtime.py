from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, Sequence

from app.core.config import Settings
from app.core.errors import ProviderConfigError, ProviderError, ProviderTimeoutError
from app.core.events import EventRecorder, EventType
from app.core.logging import get_logger
from app.core.prompts import RenderedPrompt
from app.core.redaction import redact_obj, redact_text
from app.core.util import canonical_json_bytes
from app.providers.base import (
    CAPABILITY_METHOD,
    AudioResult,
    FrameText,
    LLMResponse,
    Transcript,
    VideoCandidate,
    VLMResult,
)
from app.storage.blob_store import BlobStore
from app.storage.cache import CacheHit, CacheKeyParts, CacheStore, compute_cache_key
from app.storage.db import Database
from app.storage.repositories import ModelCallRepo

logger = get_logger(__name__)


class PricingLike(Protocol):
    def estimate_cost_cny(self, model: str, usage: dict[str, Any]) -> float: ...


@dataclass
class CallContext:
    stage_key: str | None = None
    run_id: str | None = None
    stage_run_id: str | None = None
    artifact_id: str | None = None
    trace_id: str | None = None
    input_shas: Sequence[str] = ()
    asset_hashes: Sequence[str] = ()
    prompt: RenderedPrompt | None = None


def _sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


class ProviderRuntime:
    """Uniform wrapper around provider calls: cache, timeout, exponential backoff, recording, redaction."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        blobs: BlobStore,
        cache: CacheStore,
        events: EventRecorder,
        work_dir: Path,
        pricing: PricingLike,
    ) -> None:
        self._settings = settings
        self._blobs = blobs
        self._cache = cache
        self._events = events
        self._work_dir = work_dir
        self._pricing = pricing
        self._calls = ModelCallRepo(db)
        self._work_dir.mkdir(parents=True, exist_ok=True)

    def invoke(
        self, capability: str, provider: Any, kwargs: dict[str, Any], context: CallContext | None
    ) -> Any:
        context = context or CallContext()
        prompt_text = self._prompt_text(capability, kwargs, context)
        params = self._effective_params(capability, kwargs)
        template = context.prompt
        parts = CacheKeyParts(
            stage_key=context.stage_key,
            provider=provider.provider_name,
            model=provider.model,
            params=params,
            prompt_template_id=template.template_id if template else None,
            prompt_template_hash=template.template_hash if template else None,
            rendered_prompt_hash=_sha256_bytes(prompt_text.encode("utf-8")) if prompt_text is not None else None,
            input_shas=context.input_shas,
            asset_hashes=context.asset_hashes,
            provider_impl_version=provider.impl_version,
        )
        key = compute_cache_key(parts)
        input_digest = _sha256_bytes(
            canonical_json_bytes(
                {"input_shas": sorted(context.input_shas), "asset_hashes": sorted(context.asset_hashes)}
            )
        )
        rendered_blob = (
            self._blobs.put(prompt_text.encode("utf-8")) if prompt_text is not None else None
        )
        record_defaults = {
            "provider": provider.provider_name,
            "model": provider.model,
            "params": params,
            "prompt_template_id": template.template_id if template else None,
            "prompt_template_version": template.template_version if template else None,
            "prompt_template_hash": template.template_hash if template else None,
            "rendered_prompt_blob": rendered_blob,
            "input_digest": input_digest,
            "stage_run_id": context.stage_run_id,
            "artifact_id": context.artifact_id,
        }
        hit = self._cache.get(key)
        if hit is not None:
            started = time.perf_counter()
            try:
                result = self._decode(capability, hit, key)
            except Exception as exc:
                logger.warning("cache decode failed; treating as miss", key=key, error=str(exc))
                self._cache.delete(key)
            else:
                duration_ms = int((time.perf_counter() - started) * 1000)
                usage = hit.payload_meta.get("usage", {})
                call_id = self._calls.create(
                    **record_defaults,
                    model_version=hit.payload_meta.get("model_version"),
                    output_digest=hit.blob_sha,
                    usage=usage,
                    cost_cny=0.0,
                    duration_ms=duration_ms,
                    cache_hit=True,
                )
                self._record_events(context, call_id, provider, cache_hit=True, cost_cny=0.0, duration_ms=duration_ms)
                self._events.record(
                    EventType.CACHE_HIT,
                    run_id=context.run_id,
                    stage_run_id=context.stage_run_id,
                    artifact_id=context.artifact_id,
                    trace_id=context.trace_id,
                    payload={"key": key, "provider": provider.provider_name, "model": provider.model},
                )
                return result
        method = getattr(provider, CAPABILITY_METHOD[capability])
        timeout_s = self._timeout_for(capability)
        max_attempts = self._settings.retry.max_attempts
        backoff_base = self._settings.retry.backoff_base_s
        last_error: Exception | None = None
        for attempt in range(max_attempts):
            started = time.perf_counter()
            try:
                result = self._call_with_timeout(method, kwargs, timeout_s)
            except Exception as exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                error_payload = {"type": type(exc).__name__, "message": redact_text(str(exc))}
                call_id = self._calls.create(
                    **record_defaults,
                    duration_ms=duration_ms,
                    cache_hit=False,
                    error=error_payload,
                )
                self._record_events(
                    context, call_id, provider, cache_hit=False, cost_cny=0.0, duration_ms=duration_ms,
                    error_type=error_payload["type"],
                )
                if isinstance(exc, (ProviderConfigError, ProviderTimeoutError)):
                    raise
                last_error = exc
                if attempt + 1 < max_attempts:
                    time.sleep(backoff_base * (4 ** attempt))
                continue
            duration_ms = int((time.perf_counter() - started) * 1000)
            blob_sha, meta, usage, cost_cny, model_version = self._encode(capability, provider, result, kwargs)
            self._cache.put(key, blob_sha, meta)
            call_id = self._calls.create(
                **record_defaults,
                model_version=model_version,
                output_digest=blob_sha,
                usage=usage,
                cost_cny=cost_cny,
                duration_ms=duration_ms,
                cache_hit=False,
            )
            self._record_events(context, call_id, provider, cache_hit=False, cost_cny=cost_cny, duration_ms=duration_ms)
            return result
        raise last_error if last_error is not None else ProviderError(f"{capability} call failed")

    def _record_events(
        self,
        context: CallContext,
        call_id: str,
        provider: Any,
        *,
        cache_hit: bool,
        cost_cny: float,
        duration_ms: int,
        error_type: str | None = None,
    ) -> None:
        self._events.record(
            EventType.MODEL_CALL,
            run_id=context.run_id,
            stage_run_id=context.stage_run_id,
            artifact_id=context.artifact_id,
            trace_id=context.trace_id,
            payload={
                "model_call_id": call_id,
                "provider": provider.provider_name,
                "model": provider.model,
                "cache_hit": cache_hit,
                "cost_cny": cost_cny,
                "duration_ms": duration_ms,
                "error_type": error_type,
            },
        )

    def _timeout_for(self, capability: str) -> float:
        retry = self._settings.retry
        return {
            "llm": retry.llm_timeout_s,
            "video_gen": retry.video_timeout_s,
            "tts": retry.tts_timeout_s,
        }.get(capability, retry.aux_timeout_s)

    def _call_with_timeout(self, method: Any, kwargs: dict[str, Any], timeout_s: float) -> Any:
        """Run the provider in a daemon thread; on timeout the worker is abandoned (never retried
        concurrently) so it cannot race a retry or block interpreter exit."""
        outcome: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=1)

        def runner() -> None:
            try:
                outcome.put(("ok", method(**kwargs)))
            except BaseException as exc:
                outcome.put(("err", exc))

        worker = threading.Thread(target=runner, daemon=True, name="provider-call")
        worker.start()
        try:
            status, payload = outcome.get(timeout=timeout_s)
        except queue.Empty as exc:
            raise ProviderTimeoutError(f"provider call exceeded {timeout_s}s") from exc
        if status == "err":
            raise payload
        return payload

    def _prompt_text(
        self, capability: str, kwargs: dict[str, Any], context: CallContext
    ) -> str | None:
        prompt_kwarg = {"llm": "prompt", "video_gen": "prompt", "vlm": "question"}.get(capability)
        kwarg_text = kwargs.get(prompt_kwarg) if prompt_kwarg is not None else None
        if context.prompt is not None:
            if kwarg_text is not None and kwarg_text != context.prompt.text:
                raise ProviderConfigError("kwargs prompt does not match CallContext.prompt.text")
            return context.prompt.text
        return kwarg_text

    def _effective_params(self, capability: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        if capability == "llm":
            params = dict(kwargs.get("params") or {})
            if kwargs.get("json_schema") is not None:
                params["json_schema_sha256"] = _sha256_bytes(canonical_json_bytes(kwargs["json_schema"]))
            return params
        if capability == "video_gen":
            return {
                "duration_s": kwargs["duration_s"],
                "resolution": list(kwargs["resolution"]),
                "seed": kwargs["seed"],
                "count": kwargs["count"],
            }
        if capability == "tts":
            return {
                "voice": kwargs["voice"],
                "speed": kwargs["speed"],
                "text_sha256": _sha256_bytes(kwargs["text"].encode("utf-8")),
            }
        if capability == "asr":
            return {"audio_sha256": _sha256_bytes(Path(kwargs["audio_path"]).read_bytes())}
        if capability in {"vlm", "ocr"}:
            params = {
                "frame_sha256s": sorted(
                    _sha256_bytes(Path(path).read_bytes()) for path in kwargs["frame_paths"]
                )
            }
            if capability == "vlm" and kwargs.get("json_schema") is not None:
                params["json_schema_sha256"] = _sha256_bytes(canonical_json_bytes(kwargs["json_schema"]))
            return params
        return {}

    def _encode(
        self, capability: str, provider: Any, result: Any, kwargs: dict[str, Any]
    ) -> tuple[str, dict[str, Any], dict[str, Any], float, str | None]:
        if capability == "llm":
            response: LLMResponse = result
            if response.raw is not None:
                response.raw_ref = self._blobs.put(canonical_json_bytes(response.raw))
            blob = canonical_json_bytes(
                {
                    "text": response.text,
                    "parsed": response.parsed,
                    "usage": response.usage,
                    "model_version": response.model_version,
                    "raw": response.raw,
                }
            )
            blob_sha = self._blobs.put(blob)
            meta = {"kind": "llm", "usage": response.usage, "model_version": response.model_version}
            return blob_sha, meta, response.usage, response.cost_cny, response.model_version
        if capability == "video_gen":
            candidates: list[VideoCandidate] = result
            entries = []
            for candidate in candidates:
                entries.append(
                    {
                        "blob_sha": self._blobs.put_file(candidate.path),
                        "duration_s": candidate.duration_s,
                        "resolution": list(candidate.resolution),
                        "seed": candidate.seed,
                        "suffix": candidate.path.suffix,
                    }
                )
            blob_sha = self._blobs.put(canonical_json_bytes({"candidates": entries}))
            usage = {
                "candidates": len(candidates),
                "duration_s": round(sum(candidate.duration_s for candidate in candidates), 3),
            }
            meta = {"kind": "video_gen", "usage": usage, "model_version": None}
            return blob_sha, meta, usage, self._pricing.estimate_cost_cny(provider.model, usage), None
        if capability == "tts":
            audio: AudioResult = result
            blob_sha = self._blobs.put_file(audio.path)
            usage = {"duration_s": audio.duration_s}
            meta = {
                "kind": "tts",
                "usage": usage,
                "model_version": None,
                "duration_s": audio.duration_s,
                "suffix": audio.path.suffix,
            }
            return blob_sha, meta, usage, self._pricing.estimate_cost_cny(provider.model, usage), None
        if capability == "asr":
            transcript: Transcript = result
            blob_sha = self._blobs.put(canonical_json_bytes(transcript.model_dump(mode="json")))
            usage = {"segments": len(transcript.segments)}
            meta = {"kind": "asr", "usage": usage, "model_version": None}
            return blob_sha, meta, usage, self._pricing.estimate_cost_cny(provider.model, usage), None
        if capability == "vlm":
            vlm_result: VLMResult = result
            blob_sha = self._blobs.put(canonical_json_bytes(vlm_result.model_dump(mode="json")))
            usage = {"frames": len(kwargs["frame_paths"])}
            meta = {"kind": "vlm", "usage": usage, "model_version": None}
            return blob_sha, meta, usage, self._pricing.estimate_cost_cny(provider.model, usage), None
        frame_texts: list[FrameText] = result
        blob_sha = self._blobs.put(
            canonical_json_bytes([item.model_dump(mode="json") for item in frame_texts])
        )
        usage = {"frames": len(frame_texts)}
        meta = {"kind": "ocr", "usage": usage, "model_version": None}
        return blob_sha, meta, usage, self._pricing.estimate_cost_cny(provider.model, usage), None

    def _decode(self, capability: str, hit: CacheHit, key: str) -> Any:
        payload_bytes = self._cache.blob_bytes(hit)
        if capability == "llm":
            payload = json.loads(payload_bytes)
            raw_ref = None
            if payload.get("raw") is not None:
                raw_ref = self._blobs.put(canonical_json_bytes(payload["raw"]))
            return LLMResponse(
                text=payload["text"],
                parsed=payload.get("parsed"),
                usage=payload.get("usage", {}),
                cost_cny=0.0,
                model_version=payload.get("model_version"),
                raw=payload.get("raw"),
                raw_ref=raw_ref,
            )
        if capability == "video_gen":
            manifest = json.loads(payload_bytes)
            candidates = []
            for position, entry in enumerate(manifest["candidates"]):
                target = self._work_dir / f"cache_{key[:12]}_{position}{entry['suffix']}"
                target.write_bytes(self._blobs.get_path(entry["blob_sha"]).read_bytes())
                candidates.append(
                    VideoCandidate(
                        path=target,
                        duration_s=entry["duration_s"],
                        resolution=tuple(entry["resolution"]),
                        seed=entry["seed"],
                    )
                )
            return candidates
        if capability == "tts":
            target = self._work_dir / f"cache_{key[:12]}_0{hit.payload_meta['suffix']}"
            target.write_bytes(payload_bytes)
            return AudioResult(path=target, duration_s=hit.payload_meta["duration_s"])
        if capability == "asr":
            return Transcript.model_validate_json(payload_bytes)
        if capability == "vlm":
            return VLMResult.model_validate_json(payload_bytes)
        return [FrameText.model_validate(item) for item in json.loads(payload_bytes)]


class WrappedLLM:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def complete(
        self,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        *,
        context: CallContext | None = None,
    ) -> LLMResponse:
        return self._runtime.invoke(
            "llm", self._provider, {"prompt": prompt, "json_schema": json_schema, "params": params}, context
        )


class WrappedVideoGen:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def generate(
        self,
        prompt: str,
        duration_s: float,
        resolution: tuple[int, int],
        seed: int,
        count: int,
        *,
        context: CallContext | None = None,
    ) -> list[VideoCandidate]:
        return self._runtime.invoke(
            "video_gen",
            self._provider,
            {"prompt": prompt, "duration_s": duration_s, "resolution": resolution, "seed": seed, "count": count},
            context,
        )


class WrappedTTS:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def synthesize(
        self, text: str, voice: str, speed: float, *, context: CallContext | None = None
    ) -> AudioResult:
        return self._runtime.invoke(
            "tts", self._provider, {"text": text, "voice": voice, "speed": speed}, context
        )


class WrappedVLM:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def inspect(
        self,
        frame_paths: Sequence[Path],
        question: str,
        json_schema: dict[str, Any] | None = None,
        *,
        context: CallContext | None = None,
    ) -> VLMResult:
        return self._runtime.invoke(
            "vlm",
            self._provider,
            {"frame_paths": frame_paths, "question": question, "json_schema": json_schema},
            context,
        )


class WrappedASR:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def transcribe(self, audio_path: Path, *, context: CallContext | None = None) -> Transcript:
        return self._runtime.invoke("asr", self._provider, {"audio_path": audio_path}, context)


class WrappedOCR:
    def __init__(self, provider: Any, runtime: ProviderRuntime) -> None:
        self._provider = provider
        self._runtime = runtime

    @property
    def provider_name(self) -> str:
        return self._provider.provider_name

    @property
    def model(self) -> str:
        return self._provider.model

    @property
    def impl_version(self) -> str:
        return self._provider.impl_version

    def read(self, frame_paths: Sequence[Path], *, context: CallContext | None = None) -> list[FrameText]:
        return self._runtime.invoke("ocr", self._provider, {"frame_paths": frame_paths}, context)


WRAPPED_CLASS: dict[str, type] = {
    "llm": WrappedLLM,
    "video_gen": WrappedVideoGen,
    "tts": WrappedTTS,
    "vlm": WrappedVLM,
    "asr": WrappedASR,
    "ocr": WrappedOCR,
}
