from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.assetlib.models import (
    AudienceScene,
    BrandKit,
    ComplianceRules,
    MediaAsset,
    ProductProfile,
    UserReview,
)


class SourceRef(BaseModel):
    asset_id: str
    asset_version: int = Field(ge=1)
    field: str


class Hook(BaseModel):
    lines: list[str] = Field(min_length=1)
    subtitle: str
    duration_s: float = Field(gt=0, le=3.0)
    source_ref: SourceRef | None = None


class ScriptSegment(BaseModel):
    idx: int = Field(ge=0)
    lines: list[str] = Field(min_length=1)
    subtitle: str
    duration_s: float = Field(gt=0)
    selling_point_ref: str | None = None
    source_ref: list[SourceRef] = Field(default_factory=list)
    visual_hint: str = ""


class Cta(BaseModel):
    lines: list[str] = Field(min_length=1)
    subtitle: str
    duration_s: float = Field(gt=0)
    style_ref: str | None = None
    source_ref: SourceRef | None = None


class Script(BaseModel):
    hook: Hook
    segments: list[ScriptSegment] = Field(min_length=1)
    cta: Cta
    total_duration_s: float = Field(gt=0)

    @model_validator(mode="after")
    def durations_and_index_consistent(self) -> Script:
        expected = self.hook.duration_s + sum(segment.duration_s for segment in self.segments) + self.cta.duration_s
        if abs(expected - self.total_duration_s) > 0.01:
            raise ValueError(
                f"total_duration_s {self.total_duration_s} != hook+segments+cta {expected:.3f}"
            )
        for position, segment in enumerate(self.segments):
            if segment.idx != position:
                raise ValueError(f"segment idx must be contiguous from 0; got {segment.idx} at position {position}")
        return self


class SourceSpan(BaseModel):
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    speed: float = Field(gt=0, default=1.0)

    @model_validator(mode="after")
    def span_ordered(self) -> SourceSpan:
        if self.end_s <= self.start_s:
            raise ValueError("source_span end_s must be greater than start_s")
        return self


class ShotAudio(BaseModel):
    voiceover: bool = True
    sfx_ref: str | None = None


SourceType = Literal["real_recording", "ai_generated", "template", "stock"]


class Shot(BaseModel):
    id: str
    order: int = Field(ge=0)
    duration_s: float = Field(gt=0)
    description: str
    shot_type: str
    source_type: SourceType
    ui_visible: bool
    asset_id: str | None = None
    source_span: SourceSpan | None = None
    gen_prompt: str | None = None
    transition: Literal["cut", "crossfade", "slide"] = "cut"
    subtitle_segment_idx: int = Field(ge=0)
    audio: ShotAudio = Field(default_factory=ShotAudio)

    @model_validator(mode="after")
    def source_constraints(self) -> Shot:
        if self.ui_visible and self.source_type not in {"real_recording", "template"}:
            raise ValueError("ui_visible=true requires source_type real_recording or template")
        if self.source_type == "ai_generated":
            if self.ui_visible:
                raise ValueError("ai_generated shots must have ui_visible=false")
            if not self.gen_prompt or not self.gen_prompt.strip():
                raise ValueError("ai_generated shots require gen_prompt")
        if self.source_type in {"real_recording", "stock"} and not self.asset_id:
            raise ValueError(f"{self.source_type} shots require asset_id")
        return self


class Storyboard(BaseModel):
    shots: list[Shot] = Field(min_length=1)
    bgm_ref: str | None = None

    @model_validator(mode="after")
    def order_and_segment_coverage(self) -> Storyboard:
        previous_segment = -1
        for position, shot in enumerate(self.shots):
            if shot.order != position:
                raise ValueError(f"shot order must be contiguous from 0; got {shot.order} at position {position}")
            if shot.subtitle_segment_idx < previous_segment:
                raise ValueError("subtitle_segment_idx must be non-decreasing in shot order")
            previous_segment = shot.subtitle_segment_idx
        covered = {shot.subtitle_segment_idx for shot in self.shots}
        if covered != set(range(max(covered) + 1)):
            raise ValueError("every script segment index in range must be covered by at least one shot")
        ids = [shot.id for shot in self.shots]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate shot ids")
        return self


class Brief(BaseModel):
    goal: Literal["awareness", "conversion", "retention", "event_promo"]
    audience_ref: str
    primary_selling_point_refs: list[str] = Field(min_length=1, max_length=3)
    duration_target_s: float = Field(default=30.0, gt=0)
    platform: str = "douyin"
    tone: str | None = None
    must_include: list[str] = Field(default_factory=list)
    must_avoid: list[str] = Field(default_factory=list)
    language: str = "zh-CN"
    suggested_fields: list[str] = Field(default_factory=list)


class CreativeOption(BaseModel):
    id: str
    hook_type: Literal["pain_point", "curiosity", "contrast", "number_shock", "story", "demo_first"]
    narrative_structure: str
    target_emotion: str
    risk_notes: list[str] = Field(default_factory=list)
    selling_point_refs: list[str] = Field(min_length=1)
    scene_ref: str | None = None
    recommendation_reason: str = ""


class CreativeDirections(BaseModel):
    slot: str = "creative_angles"
    options: list[CreativeOption] = Field(min_length=1)
    selected_option_ids: list[str] = Field(default_factory=list)


class FactCheckIssue(BaseModel):
    severity: Literal["error", "warn"]
    segment_idx: int | None = None
    rule_id: str
    message: str
    evidence: str | None = None


class FactCheckReport(BaseModel):
    issues: list[FactCheckIssue] = Field(default_factory=list)
    passed: bool = True
    total_errors: int = 0
    total_warnings: int = 0

    @model_validator(mode="after")
    def compute_summary(self) -> FactCheckReport:
        errors = sum(1 for issue in self.issues if issue.severity == "error")
        warnings = sum(1 for issue in self.issues if issue.severity == "warn")
        self.total_errors = errors
        self.total_warnings = warnings
        self.passed = errors == 0
        return self


class ShotCandidate(BaseModel):
    candidate_idx: int = Field(ge=0)
    provider: str
    model: str
    params: dict[str, Any]
    seed: int
    blob_sha: str
    video_path: str
    duration_s: float = Field(gt=0)
    resolution: tuple[int, int]
    cost_cny: float = Field(default=0.0, ge=0.0)


class RecordingClip(BaseModel):
    shot_id: str
    source_type: SourceType
    asset_id: str | None = None
    span: SourceSpan | None = None
    blob_sha: str
    preview_path: str
    duration_s: float = Field(gt=0)
    resolution: tuple[int, int]


class SegmentTiming(BaseModel):
    segment_idx: int = Field(ge=0)
    text: str
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)
    duration_s: float = Field(gt=0)
    audio_path: str

    @model_validator(mode="after")
    def timing_ordered(self) -> SegmentTiming:
        if self.end_s <= self.start_s:
            raise ValueError("segment timing end_s must be greater than start_s")
        return self


class VoiceoverTrack(BaseModel):
    script_version_ref: int = Field(ge=1)
    voice: str
    speed: float = Field(gt=0)
    provider: str
    blob_sha: str
    audio_path: str
    duration_s: float = Field(gt=0)
    segment_timings: list[SegmentTiming]


class ShotSelection(BaseModel):
    shot_id: str
    resolved_source_type: Literal["real_recording", "ai_generated", "template", "stock", "manual_upload"]
    candidate_idx: int | None = None
    asset_ref: str | None = None
    blob_sha: str
    media_path: str
    duration_s: float = Field(gt=0)
    is_manual_upload: bool = False


class AssetBundle(BaseModel):
    candidates: dict[str, list[ShotCandidate]] = Field(default_factory=dict)
    clips: dict[str, RecordingClip] = Field(default_factory=dict)
    voiceover: VoiceoverTrack | None = None
    selections: dict[str, ShotSelection] = Field(default_factory=dict)
    shot_errors: dict[str, str] = Field(default_factory=dict)
    voiceover_error: str | None = None


class TimelineItem(BaseModel):
    shot_id: str
    segment_idx: int = Field(ge=0)
    source_path: str
    resolved_source_type: str
    ui_visible: bool
    source_duration_s: float = Field(gt=0)
    target_duration_s: float = Field(gt=0)
    fit_mode: Literal["trim", "slow", "loop", "freeze"]
    transition: Literal["cut", "crossfade", "slide"]
    start_s: float = Field(ge=0)
    end_s: float = Field(gt=0)

    @model_validator(mode="after")
    def span_ordered(self) -> TimelineItem:
        if self.end_s <= self.start_s:
            raise ValueError("timeline item end_s must be greater than start_s")
        return self


class OverlaySpec(BaseModel):
    kind: Literal["phone_frame", "logo", "cta", "watermark"]
    asset_path: str | None = None
    text: str | None = None
    x: int
    y: int
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    start_s: float = Field(default=0.0, ge=0)
    end_s: float | None = None
    style: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def overlay_span_ordered(self) -> OverlaySpec:
        if self.end_s is not None and self.end_s <= self.start_s:
            raise ValueError("overlay end_s must be greater than start_s")
        return self


class AudioMixSpec(BaseModel):
    voiceover_path: str
    bgm_path: str | None = None
    bgm_volume: float = Field(default=0.25, ge=0.0)
    ducking_threshold: float = Field(default=0.03, gt=0.0, le=1.0)
    ducking_ratio: float = Field(default=6.0, ge=1.0)
    ducking_attack_ms: int = Field(default=20, ge=1)
    ducking_release_ms: int = Field(default=250, ge=1)
    loudnorm_i: float = Field(default=-16.0, lt=0.0)


class ComposePlan(BaseModel):
    template_id: str
    template_version: str
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: int = Field(gt=0)
    total_duration_s: float = Field(gt=0)
    timeline: list[TimelineItem] = Field(min_length=1)
    subtitle_ass_path: str
    overlays: list[OverlaySpec] = Field(default_factory=list)
    audio_mix: AudioMixSpec
    ai_label_declared: bool = True


class VideoSpecs(BaseModel):
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    fps: float = Field(gt=0)
    duration_s: float = Field(gt=0)
    bitrate_kbps: float = Field(ge=0)
    size_bytes: int = Field(ge=0)
    video_codec: str
    audio_codec: str | None = None


class ComposedVideo(BaseModel):
    compose_plan: ComposePlan
    preview_path: str
    preview_blob_sha: str
    final_path: str
    final_blob_sha: str
    specs: VideoSpecs


class QCEvidence(BaseModel):
    """Single evidence item supporting a QC check outcome."""

    t_s: float | None = Field(default=None, ge=0.0)
    frame_path: str | None = None
    detail: dict[str, Any] = Field(default_factory=dict)


class QCCheckResult(BaseModel):
    """Result of an individual S6 quality control check."""

    check_id: str
    category: Literal["specs", "subtitle", "visual", "compliance"]
    status: Literal["pass", "warn", "fail"]
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    message: str
    evidence: list[QCEvidence] = Field(default_factory=list)


class QCReport(BaseModel):
    """Aggregated S6 quality control report with computed summary and overall status."""

    video_path: str
    video_blob_sha: str
    extracted_frames: list[str] = Field(default_factory=list)
    checks: list[QCCheckResult] = Field(default_factory=list)
    overall: Literal["pass", "warn", "fail"] = "pass"
    summary: dict[str, int] = Field(default_factory=dict)

    @model_validator(mode="after")
    def compute_overall(self) -> QCReport:
        counts = {"pass": 0, "warn": 0, "fail": 0}
        for check in self.checks:
            counts[check.status] = counts.get(check.status, 0) + 1
        self.summary = counts
        if counts["fail"] > 0:
            self.overall = "fail"
        elif counts["warn"] > 0:
            self.overall = "warn"
        else:
            self.overall = "pass"
        return self


class ExportVideoBundle(BaseModel):
    """S7 exported video package metadata and technical specs."""

    export_dir: str
    video_path: str
    video_blob_sha: str
    cover_candidates: list[str] = Field(default_factory=list)
    manifest_path: str
    specs: VideoSpecs


class ExportManifest(BaseModel):
    """Full provenance, compliance, and cost manifest written alongside an exported video."""

    run_id: str
    project_id: str
    project_name: str
    exported_at: str
    ai_label_declared: bool = True
    platform: str
    video_path: str
    video_blob_sha: str
    cover_candidates: list[str] = Field(default_factory=list)
    script_version: int = Field(ge=1)
    storyboard_version: int = Field(ge=1)
    asset_sources: list[dict[str, Any]] = Field(default_factory=list)
    model_calls: list[dict[str, Any]] = Field(default_factory=list)
    reviews: list[dict[str, Any]] = Field(default_factory=list)
    lineage_tree: dict[str, Any] = Field(default_factory=dict)
    total_cost_cny: float = Field(default=0.0, ge=0.0)


class MetricEntry(BaseModel):
    """Single S8 post-publish performance record for a run/video."""

    id: str | None = None
    run_id: str
    video_artifact_id: str | None = None
    video_version: int | None = Field(default=None, ge=1)
    platform: str = Field(min_length=1)
    date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    impressions: int | None = Field(default=None, ge=0)
    play_3s_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    completion_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    ctr: float | None = Field(default=None, ge=0.0, le=1.0)
    conversions: int | None = Field(default=None, ge=0)
    spend_cny: float | None = Field(default=None, ge=0.0)
    variables_snapshot: dict[str, Any] = Field(default_factory=dict)


class MetricsBatch(BaseModel):
    """Batch container for S8 ingested performance metrics."""

    total_records: int = Field(default=0, ge=0)
    records: list[MetricEntry] = Field(default_factory=list)


EXPORT_MODELS: dict[str, type[BaseModel]] = {
    "brief": Brief,
    "creative_directions": CreativeDirections,
    "fact_check_report": FactCheckReport,
    "script": Script,
    "storyboard": Storyboard,
    "asset_bundle": AssetBundle,
    "composed_video": ComposedVideo,
    "qc_report": QCReport,
    "export_video_bundle": ExportVideoBundle,
    "export_manifest": ExportManifest,
    "metrics_batch": MetricsBatch,
    "product_profile": ProductProfile,
    "brand_kit": BrandKit,
    "media_asset": MediaAsset,
    "user_review": UserReview,
    "audience_scene": AudienceScene,
    "compliance_rules": ComplianceRules,
}
