from __future__ import annotations

from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator


class SellingPoint(BaseModel):
    id: str
    description: str
    evidence: str = Field(min_length=1)
    evidence_source: str
    claimable: bool = True
    forbidden_phrases: list[str] = Field(default_factory=list)

    @field_validator("evidence")
    @classmethod
    def evidence_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("evidence must not be blank")
        return value.strip()


class ProductProfile(BaseModel):
    name: str
    tagline: str
    audience_desc: str
    selling_points: list[SellingPoint] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_selling_point_ids(self) -> ProductProfile:
        ids = [point.id for point in self.selling_points]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate selling point ids")
        return self


class SubtitleStyle(BaseModel):
    font: str = "Hiragino Sans GB"
    size: int = 64
    color: str = "#FFFFFF"
    outline_color: str = "#000000"
    outline: int = 3
    margin_v: int = 320
    max_chars_per_line: int = 16


class CtaStyle(BaseModel):
    bg: str
    text_color: str
    shape: str = "rounded_rect"


class SafeArea(BaseModel):
    top: int = 120
    bottom: int = 320
    left: int = 60
    right: int = 60


class BrandKit(BaseModel):
    logo_asset_ref: str
    primary_color: str
    secondary_colors: list[str] = Field(default_factory=list)
    font_family: str = "Hiragino Sans GB"
    subtitle_style: SubtitleStyle = Field(default_factory=SubtitleStyle)
    cta_style: CtaStyle
    safe_area: SafeArea = Field(default_factory=SafeArea)


MediaKind = Literal["recording", "screenshot", "image", "audio_bgm", "audio_sfx", "frame_overlay"]
LicenseStatus = Literal["owned", "licensed", "cc0", "unknown"]


class MediaAsset(BaseModel):
    id: str
    kind: MediaKind
    file_ref: str
    tags: list[str] = Field(default_factory=list)
    duration_s: float | None = None
    resolution: str | None = None
    license_status: LicenseStatus
    authorization_note: str | None = None

    @field_validator("file_ref")
    @classmethod
    def file_ref_inside_product(cls, value: str) -> str:
        path = PurePosixPath(value)
        if not value or path.is_absolute() or ".." in path.parts:
            raise ValueError("file_ref must be a relative path inside the product directory")
        return value


class UserReview(BaseModel):
    id: str
    text: str
    author_alias: str
    rating: int | None = Field(default=None, ge=1, le=5)
    authorization_status: Literal["authorized", "anonymized", "none"]
    source: str


class Scene(BaseModel):
    id: str
    desc: str
    time: str | None = None
    place: str | None = None


class AudienceScene(BaseModel):
    id: str
    persona: str
    pains: list[str] = Field(min_length=1)
    scenes: list[Scene] = Field(min_length=1)


class PlatformProfile(BaseModel):
    ai_label_visible: bool = False
    ai_label_metadata: bool = True
    max_duration_s: float = 60.0
    min_duration_s: float = 5.0
    aspect_ratio: str = "9:16"
    max_file_mb: float = 100.0


class ComplianceRules(BaseModel):
    banned_words: list[str] = Field(default_factory=list)
    exaggeration_words: list[str] = Field(default_factory=list)
    category_rules: list[str] = Field(default_factory=list)
    platform_profiles: dict[str, PlatformProfile] = Field(default_factory=dict)


class AssetLibrary(BaseModel):
    product: ProductProfile
    brand: BrandKit
    media: list[MediaAsset] = Field(default_factory=list)
    reviews: list[UserReview] = Field(default_factory=list)
    audiences: list[AudienceScene] = Field(default_factory=list)
    compliance: ComplianceRules

    @model_validator(mode="after")
    def unique_entry_ids(self) -> AssetLibrary:
        for label, entries in (
            ("media", [item.id for item in self.media]),
            ("reviews", [item.id for item in self.reviews]),
            ("audiences", [item.id for item in self.audiences]),
        ):
            if len(entries) != len(set(entries)):
                raise ValueError(f"duplicate {label} ids")
        return self
