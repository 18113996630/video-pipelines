from __future__ import annotations

import os
import tomllib
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.core.errors import ConfigError


class PathsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    data_dir: Path = Path("data")
    assets_dir: Path = Path("assets")
    prompts_dir: Path = Path("prompts")
    templates_dir: Path = Path("templates")
    schemas_dir: Path = Path("schemas")


class OutputSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    width: int = 1080
    height: int = 1920
    fps: int = 30
    target_duration_s: float = 30.0
    min_duration_s: float = 15.0
    max_duration_s: float = 45.0
    video_codec: str = "libx264"
    audio_codec: str = "aac"
    crf_preview: int = 28
    crf_final: int = 20
    bitrate_target_mbps: float = 8.0
    max_file_mb: float = 100.0


class GenerationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    creative_options_n: int = 3
    candidates_k: int = 2
    shot_min_s: float = 2.0
    shot_max_s: float = 4.0
    hook_max_s: float = 3.0
    duration_tolerance_pct: float = 10.0


class RetryConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_attempts: int = 3
    backoff_base_s: float = 1.0
    llm_timeout_s: float = 120.0
    video_timeout_s: float = 600.0
    tts_timeout_s: float = 60.0
    aux_timeout_s: float = 60.0


class AgyCliConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = "claude-sonnet-4-6"
    binary: str = "agy"


class EdgeTtsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    voice: str = "zh-CN-XiaoxiaoNeural"
    rate: str = "+0%"
    volume: str = "+0%"


class ComposeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str = "vertical_9x16"
    bgm_volume: float = 0.25
    ducking_threshold: float = 0.03
    ducking_ratio: float = 6.0
    ducking_attack_ms: int = 20
    ducking_release_ms: int = 250
    loudnorm_i: float = -16.0
    xfade_duration_s: float = 0.3
    preview_watermark_text: str = "预览 PREVIEW"
    cta_duration_s: float = 3.0


class QCConfig(BaseModel):
    """Configuration for quality control checks, cover extraction, and background worker polling."""

    model_config = ConfigDict(extra="forbid")

    sample_frame_count: int = Field(default=5, ge=1)
    vlm_fail_score: float = Field(default=0.6, ge=0.0, le=1.0)
    vlm_warn_score: float = Field(default=0.8, ge=0.0, le=1.0)
    asr_fail_similarity: float = Field(default=0.5, ge=0.0, le=1.0)
    asr_warn_similarity: float = Field(default=0.85, ge=0.0, le=1.0)
    max_subtitle_lines: int = Field(default=2, ge=1)
    cover_fractions: list[float] = Field(default_factory=lambda: [0.1, 0.5, 0.85])
    worker_poll_interval_s: float = Field(default=1.0, gt=0.0)
    lease_ttl_s: int = Field(default=300, ge=10)


class ProvidersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    llm: str = "mock"
    video_gen: str = "mock"
    tts: str = "mock"
    vlm: str = "mock"
    asr: str = "mock"
    ocr: str = "mock"
    overrides: dict[str, dict[str, str]] = Field(default_factory=dict)
    agy_cli: AgyCliConfig = Field(default_factory=AgyCliConfig)
    edge_tts: EdgeTtsConfig = Field(default_factory=EdgeTtsConfig)


class ModelPrice(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_cny_per_mtok: float = 0.0
    output_cny_per_mtok: float = 0.0
    cache_read_cny_per_mtok: float = 0.0
    thinking_cny_per_mtok: float = 0.0
    per_call_cny: float = 0.0
    per_second_cny: float = 0.0


class PricingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: dict[str, ModelPrice] = Field(default_factory=dict)


class PipelineConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stages: list[str] = Field(
        default_factory=lambda: ["S0", "S1", "S2", "S3", "S4", "S5", "S6", "S7", "S8"]
    )


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: str = "INFO"


class FfmpegConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    binary: str = "auto"
    probe_binary: str = "auto"


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    actor: str = "owner"
    paths: PathsConfig = Field(default_factory=PathsConfig)
    output: OutputSpec = Field(default_factory=OutputSpec)
    generation: GenerationConfig = Field(default_factory=GenerationConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    providers: ProvidersConfig = Field(default_factory=ProvidersConfig)
    pipeline: PipelineConfig = Field(default_factory=PipelineConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    ffmpeg: FfmpegConfig = Field(default_factory=FfmpegConfig)
    compose: ComposeConfig = Field(default_factory=ComposeConfig)
    qc: QCConfig = Field(default_factory=QCConfig)
    pricing: PricingConfig = Field(default_factory=PricingConfig)

    @model_validator(mode="after")
    def provider_overrides_valid(self) -> Settings:
        capabilities = {"llm", "video_gen", "tts", "vlm", "asr", "ocr"}
        for stage_key, overrides in self.providers.overrides.items():
            if stage_key not in self.pipeline.stages:
                raise ValueError(f"provider override for unknown stage: {stage_key!r}")
            for capability in overrides:
                if capability not in capabilities:
                    raise ValueError(f"provider override for unknown capability: {capability!r}")
        return self

    def data_path(self, *parts: str) -> Path:
        return self.paths.data_dir.joinpath(*parts)


def load_settings(config_path: Path | None = None) -> Settings:
    path = config_path or Path(os.environ.get("VP_CONFIG", "config.toml"))
    raw: dict[str, Any] = {}
    if path.exists():
        with path.open("rb") as handle:
            raw = tomllib.load(handle)
    local_path = path.parent / "config.local.toml"
    if local_path.exists():
        with local_path.open("rb") as handle:
            raw = _deep_merge(raw, tomllib.load(handle))
    _load_dotenv(path.parent / ".env")
    env_data_dir = os.environ.get("VP_DATA_DIR")
    if env_data_dir:
        raw.setdefault("paths", {})["data_dir"] = env_data_dir
    try:
        return Settings.model_validate(raw)
    except Exception as exc:
        raise ConfigError(f"invalid config {path}: {exc}") from exc


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
