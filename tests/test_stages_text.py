from __future__ import annotations

import json
from pathlib import Path
import pytest

from app.core.config import Settings
from app.core.prompts import PromptManager
from app.providers.mock.llm import MockLLM
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.stages.base import StageContext
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import Brief, CreativeDirections, FactCheckReport, Script, Storyboard
from app.stages.registry import StageRegistry
from app.stages.s0_brief import s0_brief_runner
from app.stages.s1_creative import s1_creative_runner
from app.stages.s2_script import s2_script_runner
from app.stages.s3_storyboard import s3_storyboard_runner
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def setup_builtin_stages() -> None:
    StageRegistry.reset()
    for stage_def in BUILTIN_STAGES:
        StageRegistry.register(stage_def)
    yield
    StageRegistry.reset()


@pytest.fixture()
def stage_test_env(tmp_path: Path) -> tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]:
    data_dir = tmp_path / "data"
    blobs_dir = data_dir / "blobs"
    artifacts_dir = data_dir / "artifacts"
    data_dir.mkdir(parents=True)
    db = Database(data_dir / "pipeline.db")
    db.migrate()
    blobs = BlobStore(blobs_dir)
    store = ArtifactStore(db, artifacts_dir, blobs)
    settings = Settings(
        paths={
            "data_dir": data_dir,
            "assets_dir": REPO_ROOT / "assets",
            "prompts_dir": REPO_ROOT / "prompts",
            "templates_dir": REPO_ROOT / "templates",
            "schemas_dir": REPO_ROOT / "schemas",
        }
    )
    lineage_svc = LineageService(db, store)
    review_svc = ReviewService(db=db, artifact_store=store, lineage=lineage_svc, actor="reviewer")
    orch = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review_svc,
        lineage=lineage_svc,
    )
    project_repo = ProjectRepo(db)
    prj_id = project_repo.create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return orch, db, prj_id, settings, store


def test_s0_brief_runner_autocompletes_missing_fields(
    stage_test_env: tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]
) -> None:
    orch, db, prj_id, settings, store = stage_test_env
    # User provides only minimal brief missing tone/language
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=False)
    # Execute S0
    orch.run_stage(run_id, "S0")

    # Read S0 output artifact
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S0' AND slot = 'brief'",
        (run_id,),
    )
    assert row is not None
    brief_data = store.read_json(row["id"], int(row["active_version"]))
    brief = Brief.model_validate(brief_data)
    assert brief.goal == "conversion"
    assert brief.language == "zh-CN"
    assert brief.duration_target_s == 30.0
    # suggested_fields should record fields filled automatically
    assert len(brief.suggested_fields) >= 1


def test_s1_creative_runner_generates_three_options(
    stage_test_env: tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]
) -> None:
    orch, db, prj_id, settings, store = stage_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    # S0 completes, S1 advances and pauses at awaiting_review
    row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
        (run_id,),
    )
    assert row is not None
    angles_data = store.read_json(row["id"], int(row["active_version"]))
    directions = CreativeDirections.model_validate(angles_data)
    assert len(directions.options) == 3
    hook_types = [opt.hook_type for opt in directions.options]
    assert len(set(hook_types)) >= 2


def test_s2_script_runner_and_retry_loop(
    stage_test_env: tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]
) -> None:
    orch, db, prj_id, settings, store = stage_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    # Approve S1 to advance to S2
    s1_sr = db.query_one(
        "SELECT id FROM stage_run WHERE run_id = ? AND stage_key = 'S1' ORDER BY attempt DESC LIMIT 1",
        (run_id,),
    )
    orch.approve(s1_sr["id"])

    # Verify S2 output slots: script and fact_check_report
    script_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'script'",
        (run_id,),
    )
    report_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S2' AND slot = 'fact_check_report'",
        (run_id,),
    )
    assert script_row is not None
    assert report_row is not None
    script_data = store.read_json(script_row["id"], int(script_row["active_version"]))
    report_data = store.read_json(report_row["id"], int(report_row["active_version"]))
    script = Script.model_validate(script_data)
    report = FactCheckReport.model_validate(report_data)
    assert report.passed is True
    assert script.total_duration_s > 0


def test_s2_script_runner_with_violation_injection_self_corrects(
    stage_test_env: tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]
) -> None:
    orch, db, prj_id, settings, store = stage_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    s1_sr = db.query_one("SELECT id FROM stage_run WHERE run_id = ? AND stage_key = 'S1'", (run_id,))
    assert s1_sr is not None

    # Disable auto_advance so approving S1 does not immediately run S2 with default LLM
    db.execute("UPDATE run SET auto_advance = 0 WHERE id = ?", (run_id,))
    orch.approve(s1_sr["id"])

    s2_sr_id = orch._sr_repo.create(run_id=run_id, stage_key="S2", attempt=1)

    pm = PromptManager(settings.paths.prompts_dir)
    violation_llm = MockLLM(pm, inject_violations=True)

    ctx = StageContext(
        run_id=run_id,
        stage_run_id=s2_sr_id,
        stage_key="S2",
        attempt=1,
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=orch._blobs,
        feedback_text=None,
    )
    ctx.get_provider = lambda capability: violation_llm if capability == "llm" else ctx.get_provider(capability)

    result = s2_script_runner(ctx)
    assert "script" in result.output_payloads
    assert "fact_check_report" in result.output_payloads

    report = FactCheckReport.model_validate(result.output_payloads["fact_check_report"])
    assert report.passed is True
    script = Script.model_validate(result.output_payloads["script"])
    assert script.segments
    for seg in script.segments:
        assert not any("全网最快" in line for line in seg.lines)


def test_s3_storyboard_runner_generates_valid_storyboard(
    stage_test_env: tuple[PipelineOrchestrator, Database, str, Settings, ArtifactStore]
) -> None:
    orch, db, prj_id, settings, store = stage_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    # Approve S1
    s1_sr = db.query_one(
        "SELECT id FROM stage_run WHERE run_id = ? AND stage_key = 'S1' ORDER BY attempt DESC LIMIT 1",
        (run_id,),
    )
    orch.approve(s1_sr["id"])

    # Approve S2
    s2_sr = db.query_one(
        "SELECT id FROM stage_run WHERE run_id = ? AND stage_key = 'S2' ORDER BY attempt DESC LIMIT 1",
        (run_id,),
    )
    orch.approve(s2_sr["id"])

    # Verify S3 output
    sb_row = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S3' AND slot = 'storyboard'",
        (run_id,),
    )
    assert sb_row is not None
    sb_data = store.read_json(sb_row["id"], int(sb_row["active_version"]))
    storyboard = Storyboard.model_validate(sb_data)
    assert len(storyboard.shots) >= 2
    # Verify AI shots have negative prompt appended
    for shot in storyboard.shots:
        if shot.source_type == "ai_generated":
            assert shot.ui_visible is False
            assert "禁止出现任何 APP 界面/屏幕/UI 文字。" in shot.gen_prompt
