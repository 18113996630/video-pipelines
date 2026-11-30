from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from app.core.config import PathsConfig, Settings
from app.core.errors import NotFoundError
from app.core.events import EventType
from app.core.prompts import PromptManager
from app.providers.base import FrameText, Transcript, TranscriptSegment, VLMIssue, VLMResult
from app.qc.base import CheckDef, QCContext
from app.qc.registry import QCRegistry, register_check
from app.qc.runner import extract_sample_frames, run_qc
from app.stages.base import StageContext
from app.stages.models import (
    AssetBundle,
    AudioMixSpec,
    Brief,
    ComposedVideo,
    ComposePlan,
    Cta,
    Hook,
    QCCheckResult,
    QCReport,
    Script,
    ScriptSegment,
    Shot,
    Storyboard,
    TimelineItem,
    VideoSpecs,
)
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import EventRepo, ProjectRepo, RunRepo, StageRunRepo


@pytest.fixture(autouse=True)
def clean_qc_registry() -> Any:
    QCRegistry.reset()
    yield
    QCRegistry.reset()


def _make_sample_composed(tmp_path: Path, blobs: BlobStore) -> ComposedVideo:
    video_path = tmp_path / "final_a1.mp4"
    video_path.write_bytes(b"fake-mp4-video-bytes")
    final_sha = blobs.put_file(video_path)
    preview_path = tmp_path / "preview_a1.mp4"
    preview_path.write_bytes(b"fake-preview-bytes")
    preview_sha = blobs.put_file(preview_path)
    return ComposedVideo(
        compose_plan=ComposePlan(
            template_id="vertical_9x16",
            template_version="v1",
            width=1080,
            height=1920,
            fps=30,
            total_duration_s=10.0,
            timeline=[
                TimelineItem(
                    shot_id="shot_1",
                    segment_idx=0,
                    source_path=str(tmp_path / "shot1.mp4"),
                    resolved_source_type="real_recording",
                    ui_visible=True,
                    source_duration_s=10.0,
                    target_duration_s=10.0,
                    fit_mode="trim",
                    transition="cut",
                    start_s=0.0,
                    end_s=10.0,
                )
            ],
            subtitle_ass_path=str(tmp_path / "subs.ass"),
            overlays=[],
            audio_mix=AudioMixSpec(voiceover_path=str(tmp_path / "vo.wav")),
            ai_label_declared=True,
        ),
        preview_path=str(preview_path),
        preview_blob_sha=preview_sha,
        final_path=str(video_path),
        final_blob_sha=final_sha,
        specs=VideoSpecs(
            width=1080,
            height=1920,
            fps=30.0,
            duration_s=10.0,
            bitrate_kbps=8000.0,
            size_bytes=len(b"fake-mp4-video-bytes"),
            video_codec="h264",
            audio_codec="aac",
        ),
    )


def _make_sample_script() -> Script:
    return Script(
        hook=Hook(lines=["三秒抓住注意力"], subtitle="三秒抓住注意力", duration_s=2.0),
        segments=[
            ScriptSegment(
                idx=0,
                lines=["核心功能展示"],
                subtitle="核心功能展示",
                duration_s=5.0,
                selling_point_ref="sp_fast_capture",
            )
        ],
        cta=Cta(lines=["立即下载体验"], subtitle="立即下载体验", duration_s=3.0),
        total_duration_s=10.0,
    )


def _make_sample_storyboard() -> Storyboard:
    return Storyboard(
        shots=[
            Shot(
                id="shot_1",
                order=0,
                duration_s=10.0,
                description="产品录屏演示",
                shot_type="screen_demo",
                source_type="real_recording",
                ui_visible=True,
                asset_id="rec_demo",
                subtitle_segment_idx=0,
            )
        ]
    )


def _make_sample_brief() -> Brief:
    return Brief(
        goal="conversion",
        audience_ref="aud_commuter",
        primary_selling_point_refs=["sp_fast_capture"],
        duration_target_s=10.0,
        platform="douyin",
    )


def test_register_custom_qc_check_via_decorator() -> None:
    @register_check(
        check_id="custom_loudness",
        category="specs",
        description="Custom check plugin",
    )
    def check_loudness(ctx: QCContext) -> QCCheckResult:
        return QCCheckResult(
            check_id="custom_loudness",
            category="specs",
            status="pass",
            message="ok",
        )

    found = QCRegistry.get("custom_loudness")
    assert found.check_id == "custom_loudness"
    assert found.category == "specs"
    assert found.description == "Custom check plugin"
    assert callable(found.runner)
    assert any(c.check_id == "custom_loudness" for c in QCRegistry.list_checks())


def test_register_via_check_def_decorator_and_direct_call() -> None:
    @register_check(
        CheckDef(
            check_id="decorator_obj_check",
            category="subtitle",
            description="Decorated via CheckDef",
        )
    )
    def _decorated(ctx: QCContext) -> QCCheckResult:
        return QCCheckResult(
            check_id="decorator_obj_check",
            category="subtitle",
            status="pass",
            message="ok",
        )

    def _direct_runner(ctx: QCContext) -> QCCheckResult:
        return QCCheckResult(
            check_id="direct_obj_check",
            category="compliance",
            status="pass",
            message="ok",
        )

    direct = register_check(
        CheckDef(
            check_id="direct_obj_check",
            category="compliance",
            description="Direct CheckDef",
            runner=_direct_runner,
        )
    )

    assert QCRegistry.get("decorator_obj_check") is _decorated
    assert callable(_decorated.runner)
    assert QCRegistry.get("direct_obj_check") is direct


def test_register_check_def_object_and_duplicate_raises() -> None:
    def _runner(ctx: QCContext) -> QCCheckResult:
        return QCCheckResult(check_id="dup_check", category="visual", status="pass", message="ok")

    QCRegistry.register(CheckDef(check_id="dup_check", category="visual", description="d", runner=_runner))
    with pytest.raises(ValueError, match="already registered"):
        QCRegistry.register(CheckDef(check_id="dup_check", category="visual", description="d", runner=_runner))


def test_get_unknown_check_raises_not_found_error() -> None:
    with pytest.raises(NotFoundError, match="missing_check"):
        QCRegistry.get("missing_check")


def test_discover_checks_via_pkgutil_and_reset_reloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pkg_dir = tmp_path / "tmp_qc_plugins"
    pkg_dir.mkdir()
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (pkg_dir / "alpha.py").write_text(
        """from app.qc.base import QCContext
from app.qc.registry import register_check
from app.stages.models import QCCheckResult

@register_check(check_id="alpha_check", category="specs", description="Alpha")
def check_alpha(ctx: QCContext) -> QCCheckResult:
    return QCCheckResult(check_id="alpha_check", category="specs", status="pass", message="ok")
""",
        encoding="utf-8",
    )
    (pkg_dir / "beta.py").write_text(
        """from app.qc.base import QCContext
from app.qc.registry import register_check
from app.stages.models import QCCheckResult

@register_check(check_id="beta_check", category="visual", description="Beta")
def check_beta(ctx: QCContext) -> QCCheckResult:
    return QCCheckResult(check_id="beta_check", category="visual", status="pass", message="ok")
""",
        encoding="utf-8",
    )

    monkeypatch.syspath_prepend(str(tmp_path))
    try:
        discovered = QCRegistry.discover("tmp_qc_plugins")
        assert {c.check_id for c in discovered} == {"alpha_check", "beta_check"}

        # Idempotent second call without reset
        discovered_again = QCRegistry.discover("tmp_qc_plugins")
        assert {c.check_id for c in discovered_again} == {"alpha_check", "beta_check"}

        # Reset clears registry; calling discover again reloads modules and re-registers
        QCRegistry.reset()
        assert QCRegistry.list_checks() == []

        rediscovered = QCRegistry.discover("tmp_qc_plugins")
        assert {c.check_id for c in rediscovered} == {"alpha_check", "beta_check"}
    finally:
        for mod_name in list(sys.modules):
            if mod_name == "tmp_qc_plugins" or mod_name.startswith("tmp_qc_plugins."):
                sys.modules.pop(mod_name, None)


def test_qc_context_lazy_caches_asr_ocr_inspects_vlm_and_closest_frame(
    tmp_path: Path,
    db: Database,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    composed = _make_sample_composed(tmp_path, blobs)
    frame_a = tmp_path / "frame_0.500.png"
    frame_b = tmp_path / "frame_2.000.png"
    frame_c = tmp_path / "frame_4.500.png"
    for frame in (frame_a, frame_b, frame_c):
        frame.write_bytes(b"png-bytes")

    prompts_dir = tmp_path / "prompts"
    (prompts_dir / "s6" / "vlm_test").mkdir(parents=True)
    (prompts_dir / "s6" / "vlm_test" / "v1.md").write_text(
        "---\nid: s6.vlm_test\nversion: v1\nvariables:\n  - target\n---\nInspect {{ target }}\n",
        encoding="utf-8",
    )
    prompts = PromptManager(prompts_dir)
    rendered = prompts.render("s6.vlm_test", "v1", {"target": "frames"})

    mock_asr = MagicMock()
    mock_asr.transcribe.return_value = Transcript(
        segments=[TranscriptSegment(start_s=0.0, end_s=2.0, text="你好世界")]
    )
    mock_ocr = MagicMock()
    mock_ocr.read.return_value = [
        FrameText(t_s=0.5, texts=["标题"], boxes=[(0, 0, 100, 50)])
    ]
    mock_vlm = MagicMock()
    mock_vlm.inspect.return_value = VLMResult(
        score=0.92,
        issues=[VLMIssue(t_s=2.0, desc="minor issue")],
    )

    class FakeProviderRegistry:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        def get(self, capability: str, stage_key: str | None = None) -> Any:
            assert stage_key == "S6"
            return {"asr": mock_asr, "ocr": mock_ocr, "vlm": mock_vlm}[capability]

    monkeypatch.setattr("app.providers.registry.ProviderRegistry", FakeProviderRegistry)

    from app.assetlib.loader import load_library

    library = load_library(Path(__file__).resolve().parent.parent.parent / "assets" / "flownote")
    settings = Settings(paths=PathsConfig(data_dir=tmp_path / "data", prompts_dir=prompts_dir))

    qc_ctx = QCContext(
        run_id="run_1",
        stage_run_id="sr_1",
        attempt=1,
        trace_id="tr_1",
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        composed=composed,
        script=_make_sample_script(),
        storyboard=_make_sample_storyboard(),
        bundle=AssetBundle(),
        brief=_make_sample_brief(),
        library=library,
        frames=[frame_a, frame_b, frame_c],
        prompts=prompts,
    )

    # closest_frame
    assert qc_ctx.closest_frame(1.8) == frame_b
    assert qc_ctx.closest_frame(0.1) == frame_a
    assert qc_ctx.closest_frame(4.4) == frame_c

    # Lazy cached ASR
    tr1 = qc_ctx.get_transcript()
    tr2 = qc_ctx.get_transcript()
    assert tr1 is tr2
    assert mock_asr.transcribe.call_count == 1
    asr_args, asr_kwargs = mock_asr.transcribe.call_args
    assert asr_args[0] == Path(composed.final_path)
    assert asr_kwargs["context"].stage_key == "S6"
    assert asr_kwargs["context"].trace_id == "tr_1"
    assert list(asr_kwargs["context"].input_shas) == [composed.final_blob_sha]

    # Lazy cached OCR
    ocr1 = qc_ctx.get_ocr_texts()
    ocr2 = qc_ctx.get_ocr_texts()
    assert ocr1 is ocr2
    assert mock_ocr.read.call_count == 1
    ocr_args, ocr_kwargs = mock_ocr.read.call_args
    assert ocr_args[0] == [frame_a, frame_b, frame_c]
    assert ocr_kwargs["context"].stage_key == "S6"
    assert list(ocr_kwargs["context"].input_shas) == [composed.final_blob_sha]

    # VLM inspection with RenderedPrompt
    vlm_res = qc_ctx.inspect_vlm(rendered)
    assert vlm_res.score == 0.92
    assert mock_vlm.inspect.call_count == 1
    vlm_args, vlm_kwargs = mock_vlm.inspect.call_args
    assert vlm_args[0] == [frame_a, frame_b, frame_c]
    assert vlm_args[1] == rendered.text
    assert vlm_kwargs["context"].prompt is rendered
    assert vlm_kwargs["context"].stage_key == "S6"

    # closest_frame edge case with empty/unmatched frames
    qc_ctx.frames = [tmp_path / "not_a_frame.png"]
    assert qc_ctx.closest_frame(1.0) is None
    qc_ctx.frames = []
    assert qc_ctx.closest_frame(1.0) is None


def test_extract_sample_frames_uniform_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[Path, float, Path, str]] = []

    def fake_extract_frame(video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto") -> Path:
        calls.append((video_path, t_s, target, ffmpeg_binary))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"png")
        return target

    monkeypatch.setattr("app.qc.runner.extract_frame", fake_extract_frame)

    video = tmp_path / "video.mp4"
    video.write_bytes(b"mp4")
    frames_dir = tmp_path / "frames"

    frames = extract_sample_frames(video, frames_dir, count=4, duration_s=10.0, ffmpeg_binary="ffmpeg")
    assert [f.name for f in frames] == [
        "frame_1.250.png",
        "frame_3.750.png",
        "frame_6.250.png",
        "frame_8.750.png",
    ]
    assert [round(c[1], 3) for c in calls] == [1.25, 3.75, 6.25, 8.75]
    assert all(c[3] == "ffmpeg" for c in calls)

    with pytest.raises(ValueError):
        extract_sample_frames(video, frames_dir, count=0, duration_s=10.0)
    with pytest.raises(ValueError):
        extract_sample_frames(video, frames_dir, count=2, duration_s=0.0)


def test_run_qc_loads_upstreams_runs_checks_and_records_event(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    repo_root = Path(__file__).resolve().parent.parent.parent
    settings = Settings(
        paths=PathsConfig(
            data_dir=tmp_path / "data",
            assets_dir=repo_root / "assets",
            prompts_dir=repo_root / "prompts",
            templates_dir=repo_root / "templates",
            schemas_dir=repo_root / "schemas",
        )
    )

    composed = _make_sample_composed(tmp_path, blobs)
    script = _make_sample_script()
    storyboard = _make_sample_storyboard()
    bundle = AssetBundle()
    brief = _make_sample_brief()

    for stage_key, slot, payload in (
        ("S0", "brief", brief.model_dump(mode="json")),
        ("S2", "script", script.model_dump(mode="json")),
        ("S3", "storyboard", storyboard.model_dump(mode="json")),
        ("S4", "asset_bundle", bundle.model_dump(mode="json")),
        ("S5", "composed_video", composed.model_dump(mode="json")),
    ):
        art_id = store.create_artifact(run_id, stage_key, slot, "json")
        store.add_json_version(art_id, payload, "system", "test")

    sr_repo = StageRunRepo(db)
    sr_id = sr_repo.create(run_id, "S6", attempt=1, trace_id="tr_s6_test")

    stage_ctx = StageContext(
        run_id=run_id,
        stage_run_id=sr_id,
        stage_key="S6",
        attempt=1,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
    )

    def fake_extract_frame(video_path: Path, t_s: float, target: Path, ffmpeg_binary: str = "auto") -> Path:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"png")
        return target

    monkeypatch.setattr("app.qc.runner.extract_frame", fake_extract_frame)
    monkeypatch.setattr(
        QCRegistry,
        "discover",
        classmethod(lambda cls, package_name="app.qc.checks": cls.list_checks()),
    )

    executed_order: list[str] = []

    @register_check(check_id="check_one", category="specs", description="First check")
    def _check_one(qc_ctx: QCContext) -> QCCheckResult:
        executed_order.append("check_one")
        assert qc_ctx.trace_id == "tr_s6_test"
        assert len(qc_ctx.frames) == settings.qc.sample_frame_count
        assert qc_ctx.brief.platform == "douyin"
        assert qc_ctx.library.product.name == "FlowNote 流记"
        return QCCheckResult(
            check_id="check_one",
            category="specs",
            status="pass",
            score=1.0,
            message="specs ok",
        )

    @register_check(check_id="check_two", category="visual", description="Second check")
    def _check_two(qc_ctx: QCContext) -> QCCheckResult:
        executed_order.append("check_two")
        return QCCheckResult(
            check_id="check_two",
            category="visual",
            status="warn",
            score=0.75,
            message="slight blur",
        )

    report = run_qc(stage_ctx)
    assert isinstance(report, QCReport)
    assert executed_order == ["check_one", "check_two"]
    assert report.overall == "warn"
    assert report.summary == {"pass": 1, "warn": 1, "fail": 0}
    assert report.video_path == composed.final_path
    assert report.video_blob_sha == composed.final_blob_sha
    assert len(report.extracted_frames) == settings.qc.sample_frame_count

    qc_events = [e for e in EventRepo(db).list_for_run(run_id) if e["type"] == EventType.QC_EXECUTED]
    assert len(qc_events) == 1
    payload = json.loads(qc_events[0]["payload"])
    assert payload["overall"] == "warn"
    assert payload["summary"] == {"pass": 1, "warn": 1, "fail": 0}
    assert payload["check_ids"] == ["check_one", "check_two"]
    assert payload["frame_count"] == settings.qc.sample_frame_count

    # Subset check_ids
    executed_order.clear()
    subset_report = run_qc(stage_ctx, check_ids=["check_two"])
    assert executed_order == ["check_two"]
    assert subset_report.overall == "warn"
    assert subset_report.summary == {"pass": 0, "warn": 1, "fail": 0}


def test_qc_context_real_provider_runtime_ocr_and_vlm(
    tmp_path: Path,
    db: Database,
    project_id: str,
    run_id: str,
) -> None:
    blobs = BlobStore(tmp_path / "blobs")
    store = ArtifactStore(db, tmp_path / "artifacts", blobs)
    composed = _make_sample_composed(tmp_path, blobs)
    frame_a = tmp_path / "frame_1.000.png"
    frame_a.write_bytes(b"fake-png-content")

    prompts_dir = tmp_path / "prompts"
    (prompts_dir / "s6" / "vlm_real").mkdir(parents=True)
    (prompts_dir / "s6" / "vlm_real" / "v1.md").write_text(
        "---\nid: s6.vlm_real\nversion: v1\nvariables:\n  - scope\n---\nCheck {{ scope }}\n",
        encoding="utf-8",
    )
    prompts = PromptManager(prompts_dir)
    rendered = prompts.render("s6.vlm_real", "v1", {"scope": "visuals"})

    from app.assetlib.loader import load_library

    repo_root = Path(__file__).resolve().parent.parent.parent
    library = load_library(repo_root / "assets" / "flownote")
    settings = Settings(paths=PathsConfig(data_dir=tmp_path / "data", prompts_dir=prompts_dir))
    sr_id = StageRunRepo(db).create(run_id, "S6", attempt=1, trace_id="tr_real_rt")

    qc_ctx = QCContext(
        run_id=run_id,
        stage_run_id=sr_id,
        attempt=1,
        trace_id="tr_real_rt",
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        composed=composed,
        script=_make_sample_script(),
        storyboard=_make_sample_storyboard(),
        bundle=AssetBundle(),
        brief=_make_sample_brief(),
        library=library,
        frames=[frame_a],
        prompts=prompts,
    )

    ocr_texts = qc_ctx.get_ocr_texts()
    assert len(ocr_texts) == 1
    assert ocr_texts[0].t_s == 1.0

    vlm_result = qc_ctx.inspect_vlm(rendered)
    assert 0.0 <= vlm_result.score <= 1.0

    model_calls = db.query("SELECT provider, model FROM model_call WHERE stage_run_id = ?", (sr_id,))
    assert len(model_calls) == 2

