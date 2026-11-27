from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, Sequence, runtime_checkable

from pydantic import BaseModel, Field


class LLMResponse(BaseModel):
    text: str
    parsed: dict[str, Any] | None = None
    usage: dict[str, Any] = Field(default_factory=dict)
    cost_cny: float = 0.0
    model_version: str | None = None
    raw: dict[str, Any] | None = None
    raw_ref: str | None = None


class VideoCandidate(BaseModel):
    path: Path
    duration_s: float
    resolution: tuple[int, int]
    seed: int


class AudioResult(BaseModel):
    path: Path
    duration_s: float


class VLMIssue(BaseModel):
    t_s: float
    desc: str


class VLMResult(BaseModel):
    score: float = Field(ge=0.0, le=1.0)
    issues: list[VLMIssue] = Field(default_factory=list)


class TranscriptSegment(BaseModel):
    start_s: float
    end_s: float
    text: str


class Transcript(BaseModel):
    segments: list[TranscriptSegment] = Field(default_factory=list)


class FrameText(BaseModel):
    t_s: float
    texts: list[str] = Field(default_factory=list)
    boxes: list[tuple[int, int, int, int]] = Field(default_factory=list)


@runtime_checkable
class LLMProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def complete(
        self, prompt: str, json_schema: dict[str, Any] | None = None, params: dict[str, Any] | None = None
    ) -> LLMResponse: ...


@runtime_checkable
class VideoGenProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def generate(
        self, prompt: str, duration_s: float, resolution: tuple[int, int], seed: int, count: int
    ) -> list[VideoCandidate]: ...


@runtime_checkable
class TTSProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def synthesize(self, text: str, voice: str, speed: float) -> AudioResult: ...


@runtime_checkable
class VLMProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def inspect(
        self, frame_paths: Sequence[Path], question: str, json_schema: dict[str, Any] | None = None
    ) -> VLMResult: ...


@runtime_checkable
class ASRProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def transcribe(self, audio_path: Path) -> Transcript: ...


@runtime_checkable
class OCRProvider(Protocol):
    provider_name: str
    model: str
    impl_version: str

    def read(self, frame_paths: Sequence[Path]) -> list[FrameText]: ...


CAPABILITIES: tuple[str, ...] = ("llm", "video_gen", "tts", "vlm", "asr", "ocr")

CAPABILITY_METHOD: dict[str, str] = {
    "llm": "complete",
    "video_gen": "generate",
    "tts": "synthesize",
    "vlm": "inspect",
    "asr": "transcribe",
    "ocr": "read",
}

CAPABILITY_PROTOCOL: dict[str, type] = {
    "llm": LLMProvider,
    "video_gen": VideoGenProvider,
    "tts": TTSProvider,
    "vlm": VLMProvider,
    "asr": ASRProvider,
    "ocr": OCRProvider,
}
