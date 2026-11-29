from __future__ import annotations

import json
from pathlib import Path
import pytest

from app.core.config import Settings
from app.core.state_machine import StageStatus
from app.services.lineage import LineageService
from app.services.orchestrator import PipelineOrchestrator
from app.services.review import ReviewService
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import CreativeDirections
from app.stages.registry import StageRegistry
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
def variant_test_env(tmp_path: Path) -> tuple[PipelineOrchestrator, ReviewService, Database, str, ArtifactStore]:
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
    lineage = LineageService(db, store)
    review = ReviewService(db=db, artifact_store=store, lineage=lineage, actor="test_reviewer")
    orch = PipelineOrchestrator(
        settings=settings,
        db=db,
        artifact_store=store,
        blobs=blobs,
        review=review,
        lineage=lineage,
    )
    prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return orch, review, db, prj_id, store


def test_select_single_creative_option(
    variant_test_env: tuple[PipelineOrchestrator, ReviewService, Database, str, ArtifactStore]
) -> None:
    orch, review, db, prj_id, store = variant_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    # Check S1 is awaiting_review
    s1_sr = db.query_one("SELECT * FROM stage_run WHERE run_id = ? AND stage_key = 'S1'", (run_id,))
    assert s1_sr["status"] == StageStatus.AWAITING_REVIEW.value

    # Single select option "opt_1"
    run_ids = review.select_creative_option(run_id, ["opt_1"])
    assert run_ids == [run_id]

    # Verify S1 approved and selected_option_ids updated
    s1_art = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
        (run_id,),
    )
    payload = store.read_json(s1_art["id"], int(s1_art["active_version"]))
    dirs = CreativeDirections.model_validate(payload)
    assert dirs.selected_option_ids == ["opt_1"]

    # Verify pipeline auto-advances to S2
    orch.advance_run(run_id)
    s2_sr = db.query_one("SELECT * FROM stage_run WHERE run_id = ? AND stage_key = 'S2'", (run_id,))
    assert s2_sr is not None
    assert s2_sr["status"] in (StageStatus.AWAITING_REVIEW.value, StageStatus.RUNNING.value)


def test_select_dual_creative_options_forks_variant_run(
    variant_test_env: tuple[PipelineOrchestrator, ReviewService, Database, str, ArtifactStore]
) -> None:
    orch, review, db, prj_id, store = variant_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)

    # Select two options: ["opt_1", "opt_2"]
    run_ids = review.select_creative_option(run_id, ["opt_1", "opt_2"])
    assert len(run_ids) == 2
    run_a_id, run_b_id = run_ids
    assert run_a_id == run_id
    assert run_b_id != run_id

    # 1. Verify Run B metadata
    run_repo = RunRepo(db)
    run_b = run_repo.get(run_b_id)
    assert run_b["variant_of_run_id"] == run_a_id

    # 2. Verify selected option on Run A vs Run B
    s1_art_a = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
        (run_a_id,),
    )
    s1_art_b = db.query_one(
        "SELECT id, active_version FROM artifact WHERE run_id = ? AND stage_key = 'S1' AND slot = 'creative_angles'",
        (run_b_id,),
    )
    payload_a = store.read_json(s1_art_a["id"], int(s1_art_a["active_version"]))
    payload_b = store.read_json(s1_art_b["id"], int(s1_art_b["active_version"]))
    assert CreativeDirections.model_validate(payload_a).selected_option_ids == ["opt_1"]
    assert CreativeDirections.model_validate(payload_b).selected_option_ids == ["opt_2"]

    # 3. Verify cross-run lineage edge
    upstream_b = store.trace_upstream(s1_art_b["id"], int(s1_art_b["active_version"]))
    parent_ids = {p.parent_id for p in upstream_b}
    assert s1_art_a["id"] in parent_ids

    # 4. Verify Run B can advance independently to S2
    orch.advance_run(run_b_id)
    s2_sr_b = db.query_one("SELECT * FROM stage_run WHERE run_id = ? AND stage_key = 'S2'", (run_b_id,))
    assert s2_sr_b is not None
    assert s2_sr_b["status"] == StageStatus.AWAITING_REVIEW.value


def test_cli_review_select_command(
    tmp_path: Path,
) -> None:
    from typer.testing import CliRunner
    from app.cli.main import app

    runner = CliRunner()
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{data_dir}"
assets_dir = "{REPO_ROOT / 'assets'}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"
""",
        encoding="utf-8",
    )
    init_res = runner.invoke(app, ["--config", str(config_file), "init"])
    assert init_res.exit_code == 0

    db = Database(data_dir / "pipeline.db")
    prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")

    brief_file = tmp_path / "brief.json"
    brief_file.write_text(
        json.dumps({
            "goal": "conversion",
            "audience_ref": "aud_pro",
            "primary_selling_point_refs": ["sp_quick_capture"],
        }),
        encoding="utf-8",
    )
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0
    run_id = [line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line][0]

    # CLI select single option
    res_select = runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S1", "--option", "opt_1"],
    )
    assert res_select.exit_code == 0
    assert "selected option opt_1" in res_select.output


def test_select_duplicate_options_rejected(
    variant_test_env: tuple[PipelineOrchestrator, ReviewService, Database, str, ArtifactStore]
) -> None:
    orch, review, db, prj_id, store = variant_test_env
    user_brief = {
        "goal": "conversion",
        "audience_ref": "aud_pro",
        "primary_selling_point_refs": ["sp_quick_capture"],
        "duration_target_s": 30.0,
    }
    run_id = orch.create_run(prj_id, brief=user_brief, auto_advance=True)
    with pytest.raises(ValueError, match="Duplicate option IDs"):
        review.select_creative_option(run_id, ["opt_1", "opt_1"])
