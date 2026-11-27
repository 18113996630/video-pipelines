import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from app.core.config import RetryConfig, Settings
from app.core.errors import ProviderConfigError, ProviderError, ProviderTimeoutError
from app.core.events import EventRecorder
from app.core.prompts import RenderedPrompt
from app.core.util import utc_now_iso
from app.providers.base import AudioResult, FrameText, Transcript, TranscriptSegment, VideoCandidate, VLMResult
from app.providers.runtime import CallContext, ProviderRuntime, WrappedLLM
from app.storage.blob_store import BlobStore
from app.storage.cache import CacheStore
from app.storage.db import Database
from app.storage.repositories import ModelCallRepo


class ZeroPricing:
    def estimate_cost_cny(self, model: str, usage: dict[str, Any]) -> float:
        return 0.0


class FakeLLM:
    provider_name = "fake"
    model = "fake-llm"
    impl_version = "1"

    def __init__(self, fail_times: int = 0, sleep_s: float = 0.0, config_error: bool = False) -> None:
        self.calls = 0
        self._fail_times = fail_times
        self._sleep_s = sleep_s
        self._config_error = config_error

    def complete(self, prompt: str, json_schema: dict | None = None, params: dict | None = None) -> Any:
        self.calls += 1
        if self._config_error:
            raise ProviderConfigError("binary missing")
        if self.calls <= self._fail_times:
            raise ProviderError("upstream boom api_key=sk-secret1234567890")
        if self._sleep_s:
            threading.Event().wait(self._sleep_s)
        from app.providers.base import LLMResponse

        return LLMResponse(
            text='{"answer":"ok"}',
            parsed={"answer": "ok"},
            usage={"input_tokens": 10, "output_tokens": 5},
            cost_cny=0.5,
            model_version="fake-v1",
            raw={"envelope": True},
        )


class FakeVideoGen:
    provider_name = "fake"
    model = "fake-video"
    impl_version = "1"

    def __init__(self, work_dir: Path) -> None:
        self.calls = 0
        self._work_dir = work_dir

    def generate(self, prompt: str, duration_s: float, resolution: tuple[int, int], seed: int, count: int) -> list[VideoCandidate]:
        self.calls += 1
        candidates = []
        for candidate_idx in range(count):
            target = self._work_dir / f"fake_{seed}_{candidate_idx}.mp4"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fake-mp4-bytes-" + str(seed + candidate_idx).encode())
            candidates.append(VideoCandidate(path=target, duration_s=duration_s, resolution=resolution, seed=seed + candidate_idx))
        return candidates


class FakeTTS:
    provider_name = "fake"
    model = "fake-tts"
    impl_version = "1"

    def __init__(self, work_dir: Path) -> None:
        self.calls = 0
        self._work_dir = work_dir

    def synthesize(self, text: str, voice: str, speed: float) -> AudioResult:
        self.calls += 1
        target = self._work_dir / "fake.wav"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake-wav-bytes")
        return AudioResult(path=target, duration_s=2.0)


class FakeASR:
    provider_name = "fake"
    model = "fake-asr"
    impl_version = "1"

    def __init__(self) -> None:
        self.calls = 0

    def transcribe(self, audio_path: Path) -> Transcript:
        self.calls += 1
        return Transcript(segments=[TranscriptSegment(start_s=0.0, end_s=1.0, text="你好")])


class FakeVLM:
    provider_name = "fake"
    model = "fake-vlm"
    impl_version = "1"

    def __init__(self) -> None:
        self.calls = 0

    def inspect(self, frame_paths: list[Path], question: str, json_schema: dict | None = None) -> VLMResult:
        self.calls += 1
        return VLMResult(score=0.9, issues=[])


class FakeOCR:
    provider_name = "fake"
    model = "fake-ocr"
    impl_version = "1"

    def __init__(self) -> None:
        self.calls = 0

    def read(self, frame_paths: list[Path]) -> list[FrameText]:
        self.calls += 1
        return [FrameText(t_s=0.5, texts=["你好"], boxes=[(1, 2, 3, 4)])]


@pytest.fixture()
def stage_run_id(db: Database, run_id: str) -> str:
    db.execute(
        "INSERT INTO stage_run(id, run_id, stage_key, attempt, status, trace_id) VALUES (?,?,?,?,?,?)",
        ("sr_test", run_id, "S2", 1, "running", "trace_test"),
    )
    return "sr_test"


@pytest.fixture()
def blobs(tmp_path: Path) -> BlobStore:
    return BlobStore(tmp_path / "blobs")


def make_runtime(db: Database, blobs: BlobStore, tmp_path: Path, settings: Settings | None = None) -> ProviderRuntime:
    return ProviderRuntime(
        settings=settings or Settings(),
        db=db,
        blobs=blobs,
        cache=CacheStore(db, blobs),
        events=EventRecorder(db),
        work_dir=tmp_path / "runtime_work",
        pricing=ZeroPricing(),
    )


def make_context(stage_run_id: str, **overrides: Any) -> CallContext:
    prompt = RenderedPrompt(
        template_id="s2.script",
        template_version="v1",
        template_hash="tmplhash",
        text="渲染后的完整提示词文本",
        prompt_hash="unused-recomputed",
    )
    defaults: dict[str, Any] = {
        "stage_key": "S2",
        "run_id": None,
        "stage_run_id": stage_run_id,
        "artifact_id": None,
        "trace_id": "trace_test",
        "input_shas": ["inputsha1"],
        "asset_hashes": ["assetsha1"],
        "prompt": prompt,
    }
    defaults.update(overrides)
    return CallContext(**defaults)


def test_success_records_full_model_call_row(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    result = wrapped.complete("渲染后的完整提示词文本", {"title": "X"}, {"temperature": 0.2}, context=context)
    assert result.cost_cny == 0.5
    rows = ModelCallRepo(db).list_for_stage(stage_run_id)
    assert len(rows) == 1
    row = rows[0]
    assert row["provider"] == "fake"
    assert row["model"] == "fake-llm"
    assert row["model_version"] == "fake-v1"
    recorded_params = json.loads(row["params"])
    assert recorded_params["temperature"] == 0.2
    assert "json_schema_sha256" in recorded_params
    assert row["prompt_template_id"] == "s2.script"
    assert row["prompt_template_version"] == "v1"
    assert row["prompt_template_hash"] == "tmplhash"
    assert blobs.get_path(row["rendered_prompt_blob"]).read_text(encoding="utf-8") == "渲染后的完整提示词文本"
    assert json.loads(row["usage"]) == {"input_tokens": 10, "output_tokens": 5}
    assert row["cost_cny"] == 0.5
    assert row["duration_ms"] is not None
    assert row["cache_hit"] == 0
    assert row["error"] is None
    assert row["input_digest"]
    assert row["output_digest"]
    assert result.raw_ref is not None
    assert blobs.exists(result.raw_ref)
    events = db.query("SELECT type FROM event WHERE stage_run_id=?", (stage_run_id,))
    assert "model_call" in [event["type"] for event in events]


def test_cache_hit_reuses_blob_zero_cost(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    first = wrapped.complete("渲染后的完整提示词文本", None, {"temperature": 0.2}, context=context)
    second = wrapped.complete("渲染后的完整提示词文本", None, {"temperature": 0.2}, context=context)
    assert provider.calls == 1
    assert second.parsed == first.parsed
    assert second.cost_cny == 0.0
    assert second.raw_ref is not None and blobs.exists(second.raw_ref)
    rows = ModelCallRepo(db).list_for_stage(stage_run_id)
    assert len(rows) == 2
    hit_row = rows[1]
    assert hit_row["cache_hit"] == 1
    assert hit_row["cost_cny"] == 0.0
    assert hit_row["output_digest"] == rows[0]["output_digest"]
    events = [event["type"] for event in db.query("SELECT type FROM event WHERE stage_run_id=?", (stage_run_id,))]
    assert "cache_hit" in events


def test_input_change_invalidates_cache(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id))
    wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id, input_shas=["different"]))
    assert provider.calls == 2


def test_schema_change_invalidates_cache(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    wrapped.complete("渲染后的完整提示词文本", {"title": "Script"}, {}, context=context)
    wrapped.complete("渲染后的完整提示词文本", {"title": "Storyboard"}, {}, context=context)
    assert provider.calls == 2
    wrapped.complete("渲染后的完整提示词文本", {"title": "Storyboard"}, {}, context=context)
    assert provider.calls == 2


def test_vlm_schema_change_invalidates_cache(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    from app.providers.runtime import WrappedVLM

    frame = tmp_path / "frame_0.500.png"
    frame.write_bytes(b"frame")
    provider = FakeVLM()
    wrapped = WrappedVLM(provider, runtime)
    context = make_context(stage_run_id, prompt=None)
    wrapped.inspect([frame], "问题", {"title": "A"}, context=context)
    wrapped.inspect([frame], "问题", {"title": "B"}, context=context)
    assert provider.calls == 2


def test_vlm_usage_counts_real_frames(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    from app.providers.runtime import WrappedVLM

    frames = []
    for position in range(3):
        frame = tmp_path / f"frame_{position}.500.png"
        frame.write_bytes(f"frame-{position}".encode())
        frames.append(frame)
    wrapped = WrappedVLM(FakeVLM(), runtime)
    wrapped.inspect(frames, "问题", context=make_context(stage_run_id, prompt=None))
    row = ModelCallRepo(db).list_for_stage(stage_run_id)[0]
    assert json.loads(row["usage"]) == {"frames": 3}


def test_corrupt_cache_blob_falls_back_to_provider(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    wrapped.complete("渲染后的完整提示词文本", None, {}, context=context)
    row = ModelCallRepo(db).list_for_stage(stage_run_id)[0]
    blobs.get_path(row["output_digest"]).unlink()
    result = wrapped.complete("渲染后的完整提示词文本", None, {}, context=context)
    assert provider.calls == 2
    assert result.parsed == {"answer": "ok"}


class ChangingLLM:
    provider_name = "fake"
    model = "changing-llm"
    impl_version = "1"

    def __init__(self) -> None:
        self.calls = 0

    def complete(self, prompt: str, json_schema: dict | None = None, params: dict | None = None) -> Any:
        from app.providers.base import LLMResponse

        self.calls += 1
        return LLMResponse(text=f'{{"n":{self.calls}}}', parsed={"n": self.calls}, usage={})


def test_poisoned_cache_entry_self_heals_for_changing_provider(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = ChangingLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    wrapped.complete("渲染后的完整提示词文本", None, {}, context=context)
    row = ModelCallRepo(db).list_for_stage(stage_run_id)[0]
    blobs.get_path(row["output_digest"]).unlink()
    second = wrapped.complete("渲染后的完整提示词文本", None, {}, context=context)
    assert second.parsed == {"n": 2}
    third = wrapped.complete("渲染后的完整提示词文本", None, {}, context=context)
    assert provider.calls == 2
    assert third.parsed == {"n": 2}
    assert third.cost_cny == 0.0


def test_retry_backoff_and_error_rows(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    delays: list[float] = []
    monkeypatch.setattr("app.providers.runtime.time.sleep", lambda seconds: delays.append(seconds))
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM(fail_times=2)
    wrapped = WrappedLLM(provider, runtime)
    result = wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id))
    assert result.parsed == {"answer": "ok"}
    assert provider.calls == 3
    assert delays == [1.0, 4.0]
    rows = ModelCallRepo(db).list_for_stage(stage_run_id)
    assert len(rows) == 3
    for row in rows[:2]:
        assert row["error"] is not None
        assert "sk-secret1234567890" not in row["error"]
    assert rows[2]["error"] is None


def test_exhausted_retries_raise_and_skip_cache(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.providers.runtime.time.sleep", lambda seconds: None)
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM(fail_times=99)
    wrapped = WrappedLLM(provider, runtime)
    with pytest.raises(ProviderError):
        wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id))
    assert provider.calls == 3
    rows = ModelCallRepo(db).list_for_stage(stage_run_id)
    assert len(rows) == 3
    assert all(row["error"] is not None for row in rows)
    assert db.query("SELECT * FROM cache_entry") == []


def test_timeout_recorded_and_not_retried(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("app.providers.runtime.time.sleep", lambda seconds: None)
    settings = Settings(retry=RetryConfig(max_attempts=2, backoff_base_s=0.01, llm_timeout_s=0.05))
    runtime = make_runtime(db, blobs, tmp_path, settings)
    provider = FakeLLM(sleep_s=0.5)
    wrapped = WrappedLLM(provider, runtime)
    with pytest.raises(ProviderTimeoutError):
        wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id))
    rows = ModelCallRepo(db).list_for_stage(stage_run_id)
    assert len(rows) == 1
    assert "ProviderTimeoutError" in rows[0]["error"]
    assert provider.calls == 1


def test_config_error_not_retried(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM(config_error=True)
    wrapped = WrappedLLM(provider, runtime)
    with pytest.raises(ProviderConfigError):
        wrapped.complete("渲染后的完整提示词文本", None, {}, context=make_context(stage_run_id))
    assert provider.calls == 1
    assert len(ModelCallRepo(db).list_for_stage(stage_run_id)) == 1


def test_video_cache_hit_materializes_identical_files(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeVideoGen(tmp_path / "provider_work")
    from app.providers.runtime import WrappedVideoGen

    wrapped = WrappedVideoGen(provider, runtime)
    context = make_context(stage_run_id, prompt=None)
    first = wrapped.generate("渐变背景", 3.0, (540, 960), 7, 2, context=context)
    second = wrapped.generate("渐变背景", 3.0, (540, 960), 7, 2, context=context)
    assert provider.calls == 1
    for original, cached in zip(first, second):
        assert cached.path.exists()
        assert cached.path.read_bytes() == original.path.read_bytes()
        assert cached.seed == original.seed
        assert cached.duration_s == original.duration_s


def test_tts_cache_hit_materializes_file(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeTTS(tmp_path / "provider_work")
    from app.providers.runtime import WrappedTTS

    wrapped = WrappedTTS(provider, runtime)
    context = make_context(stage_run_id, prompt=None)
    first = wrapped.synthesize("你好世界", "zh-CN-female", 1.0, context=context)
    second = wrapped.synthesize("你好世界", "zh-CN-female", 1.0, context=context)
    assert provider.calls == 1
    assert second.path.read_bytes() == first.path.read_bytes()
    assert second.duration_s == first.duration_s


def test_av_codecs_round_trip_on_cache_hit(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    from app.providers.runtime import WrappedASR, WrappedOCR, WrappedVLM

    audio = tmp_path / "audio.wav"
    audio.write_bytes(b"audio")
    frame = tmp_path / "frame_0.500.png"
    frame.write_bytes(b"frame")
    context = make_context(stage_run_id, prompt=None)
    asr = FakeASR()
    wrapped_asr = WrappedASR(asr, runtime)
    assert wrapped_asr.transcribe(audio, context=context) == wrapped_asr.transcribe(audio, context=context)
    assert asr.calls == 1
    vlm = FakeVLM()
    wrapped_vlm = WrappedVLM(vlm, runtime)
    assert wrapped_vlm.inspect([frame], "问题", context=context) == wrapped_vlm.inspect([frame], "问题", context=context)
    assert vlm.calls == 1
    ocr = FakeOCR()
    wrapped_ocr = WrappedOCR(ocr, runtime)
    assert wrapped_ocr.read([frame], context=context) == wrapped_ocr.read([frame], context=context)
    assert ocr.calls == 1


def test_usage_redacted_before_storage(db: Database) -> None:
    call_id = ModelCallRepo(db).create(
        provider="fake",
        model="fake-llm",
        usage={"api_key": "sk-abcdef1234567890", "input_tokens": 7},
    )
    row = ModelCallRepo(db).get(call_id)
    stored_usage = json.loads(row["usage"])
    assert "sk-abcdef1234567890" not in row["usage"]
    assert stored_usage["input_tokens"] == 7


def test_prompt_mismatch_between_kwargs_and_context_raises(
    db: Database, blobs: BlobStore, tmp_path: Path, stage_run_id: str
) -> None:
    runtime = make_runtime(db, blobs, tmp_path)
    provider = FakeLLM()
    wrapped = WrappedLLM(provider, runtime)
    context = make_context(stage_run_id)
    with pytest.raises(ProviderConfigError):
        wrapped.complete("与模板渲染不一致的文本", context=context)
    assert provider.calls == 0
    assert ModelCallRepo(db).list_for_stage(stage_run_id) == []
