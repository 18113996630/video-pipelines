from __future__ import annotations

import json
from pathlib import Path
import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.state_machine import StageStatus
from app.stages.builtins import BUILTIN_STAGES
from app.stages.models import Brief, CreativeDirections, FactCheckReport, Script, Storyboard
from app.stages.registry import StageRegistry
from app.storage.artifact_store import ArtifactStore
from app.storage.blob_store import BlobStore
from app.storage.db import Database
from app.storage.repositories import ProjectRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def setup_builtin_stages() -> None:
    StageRegistry.reset()
    for stage_def in BUILTIN_STAGES:
        StageRegistry.register(stage_def)
    yield
    StageRegistry.reset()


def test_e2e_stages_text_cli_walkthrough(tmp_path: Path) -> None:
    runner = CliRunner()
    data_dir = tmp_path / "data"
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{data_dir}"
assets_dir = "{REPO_ROOT / 'assets'}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
templates_dir = "{REPO_ROOT / 'templates'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"
""",
        encoding="utf-8",
    )
    init_res = runner.invoke(app, ["--config", str(config_file), "init"])
    assert init_res.exit_code == 0

    db = Database(data_dir / "pipeline.db")
    prj_id = ProjectRepo(db).create("FlowNote", "asset:product:profile", "asset:brand:brand")

    # 1. vp run create with brief.json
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
    assert res_create.exit_code == 0, res_create.output
    run_id = [
        line.split("run created:")[1].strip().split()[0]
        for line in res_create.output.splitlines()
        if "run created:" in line
    ][0]

    # 2. Check S0 output
    res_s0 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S0", "--slot", "brief"])
    assert res_s0.exit_code == 0
    s0_brief = Brief.model_validate_json(res_s0.output)
    assert s0_brief.language == "zh-CN"
    assert s0_brief.duration_target_s == 30.0

    # 3. Check S1 generated 3 creative options and paused at awaiting_review
    res_status_s1 = runner.invoke(app, ["--config", str(config_file), "run", "status", run_id])
    assert res_status_s1.exit_code == 0
    assert "awaiting_review" in res_status_s1.output

    res_s1 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S1", "--slot", "creative_angles"])
    assert res_s1.exit_code == 0
    creative_dirs = CreativeDirections.model_validate_json(res_s1.output)
    assert len(creative_dirs.options) == 3

    # 4. Use vp review select to pick opt_1 and advance
    res_select = runner.invoke(
        app,
        ["--config", str(config_file), "review", "select", run_id, "S1", "--option", "opt_1"],
    )
    assert res_select.exit_code == 0, res_select.output
    assert "selected option opt_1" in res_select.output

    # 5. S2 generated script and fact check report, paused at awaiting_review
    res_script = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S2", "--slot", "script"])
    assert res_script.exit_code == 0
    script = Script.model_validate_json(res_script.output)
    assert script.total_duration_s > 0

    res_report = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S2", "--slot", "fact_check_report"])
    assert res_report.exit_code == 0
    report = FactCheckReport.model_validate_json(res_report.output)
    assert report.passed is True

    # 6. Test editing S2 script to create v2
    script_dict = script.model_dump(mode="json")
    script_dict["hook"]["lines"] = ["【全新灵感开场】记录如此简单！"]
    modified_file = tmp_path / "modified_script.json"
    modified_file.write_text(json.dumps(script_dict, ensure_ascii=False), encoding="utf-8")

    res_edit = runner.invoke(
        app,
        ["--config", str(config_file), "review", "edit", run_id, "S2", "--slot", "script", "--file", str(modified_file)],
    )
    assert res_edit.exit_code == 0, res_edit.output
    assert "new active version v2" in res_edit.output

    # 7. Test stage diff comparing v1 and v2
    res_diff = runner.invoke(
        app,
        ["--config", str(config_file), "stage", "diff", run_id, "S2", "--slot", "script", "--v1", "1", "--v2", "2"],
    )
    assert res_diff.exit_code == 0, res_diff.output
    assert "【全新灵感开场】" in res_diff.output

    # 8. Approve S2 to advance to S3
    res_app_s2 = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S2", "--note", "Script v2 approved"],
    )
    assert res_app_s2.exit_code == 0, res_app_s2.output

    # 9. Verify S3 storyboard
    res_sb = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S3", "--slot", "storyboard"])
    assert res_sb.exit_code == 0, res_sb.output
    storyboard = Storyboard.model_validate_json(res_sb.output)
    assert len(storyboard.shots) >= 2
    for shot in storyboard.shots:
        if shot.source_type == "ai_generated":
            assert shot.ui_visible is False
            assert "禁止出现任何 APP 界面/屏幕/UI 文字。" in shot.gen_prompt
