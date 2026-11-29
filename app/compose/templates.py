from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError

from app.core.errors import ConfigError, NotFoundError


class CanvasTemplateConfig(BaseModel):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    bg_color: str = "#0B1220"


class PhoneFrameTemplateConfig(BaseModel):
    enabled: bool = True
    asset_kind: str = "frame_overlay"
    box_width: int = Field(gt=0)
    box_height: int = Field(gt=0)
    screen_width: int = Field(gt=0)
    screen_height: int = Field(gt=0)
    x: int = 0
    y: int = 0


class LogoTemplateConfig(BaseModel):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    margin_x: int = 0
    margin_y: int = 0


class CtaTemplateConfig(BaseModel):
    height: int = Field(gt=0)
    padding_x: int = Field(ge=0)
    font_size: int = Field(gt=0)
    bottom_offset: int = Field(ge=0)


class WatermarkTemplateConfig(BaseModel):
    font_size: int = Field(gt=0)
    x: int = 0
    y: int = 0
    alpha: float = Field(gt=0.0, le=1.0)


class ComposeTemplate(BaseModel):
    id: str
    version: str
    canvas: CanvasTemplateConfig
    phone_frame: PhoneFrameTemplateConfig
    logo: LogoTemplateConfig
    cta: CtaTemplateConfig
    watermark: WatermarkTemplateConfig


def load_compose_template(templates_dir: Path, name: str) -> ComposeTemplate:
    """Load and validate a compose template JSON from `<templates_dir>/compose/<name>.json`."""
    path = templates_dir / "compose" / f"{name}.json"
    if not path.is_file():
        raise NotFoundError(f"Compose template not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return ComposeTemplate.model_validate(raw)
    except (json.JSONDecodeError, ValidationError, OSError) as exc:
        raise ConfigError(f"Invalid compose template '{path}': {exc}") from exc
