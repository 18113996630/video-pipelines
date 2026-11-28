from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.config import Settings
from app.core.state_machine import RejectReasonCode, StageStatus
from app.stages.registry import StageRegistry
from app.storage.db import Database
from app.storage.repositories import ProjectRepo, RunRepo, StageRunRepo

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def reset_registry() -> None:
    StageRegistry.reset()
    yield
    StageRegistry.reset()


@pytest.fixture()
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture()
def cli_env(tmp_path: Path, runner: CliRunner) -> tuple[Path, str, Database]:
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
    project_repo = ProjectRepo(db)
    prj_id = project_repo.create("FlowNote", "asset:product:profile", "asset:brand:brand")
    return config_file, prj_id, db


def test_run_create_and_list_and_status(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, db = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "FlowNote", "goal": "user_growth"}), encoding="utf-8")

    # 1. Create run by project name with auto-advance (default)
    res = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "FlowNote", "--brief", str(brief_file)],
    )
    assert res.exit_code == 0, res.output
    assert "run created" in res.output
    # Parse run_id from output
    run_id = None
    for line in res.output.splitlines():
        if "run created:" in line:
            run_id = line.split("run created:")[1].strip().split()[0]
            break
    assert run_id is not None
    assert run_id.startswith("run_")

    # S0 auto-advances to S1 awaiting_review
    assert "S0" in res.output

    # 2. Create another run by project ID with --no-auto-advance
    res_no_auto = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "run",
            "create",
            "--project",
            prj_id,
            "--brief",
            str(brief_file),
            "--no-auto-advance",
        ],
    )
    assert res_no_auto.exit_code == 0
    assert "auto_advance=False" in res_no_auto.output

    # 3. List runs
    res_list = runner.invoke(app, ["--config", str(config_file), "run", "list"])
    assert res_list.exit_code == 0
    assert run_id in res_list.output
    assert prj_id in res_list.output

    # 4. Run status
    res_status = runner.invoke(app, ["--config", str(config_file), "run", "status", run_id])
    assert res_status.exit_code == 0
    assert run_id in res_status.output
    assert "S0" in res_status.output
    assert "S1" in res_status.output
    assert "awaiting_review" in res_status.output


def test_run_create_error_handling(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, _ = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text("{}", encoding="utf-8")

    # Non-existent project
    res_prj = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", "non_existent_prj", "--brief", str(brief_file)],
    )
    assert res_prj.exit_code != 0
    assert "项目不存在" in res_prj.output or "not found" in res_prj.output

    # Non-existent brief file
    res_file = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(tmp_path / "missing.json")],
    )
    assert res_file.exit_code != 0

    # Invalid JSON brief file
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{invalid json", encoding="utf-8")
    res_bad = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(bad_json)],
    )
    assert res_bad.exit_code != 0


def test_stage_show_and_diff(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, _ = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "FlowNote"}), encoding="utf-8")

    # Create run with auto-advance=False
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(brief_file), "--no-auto-advance"],
    )
    assert res_create.exit_code == 0
    run_id = [line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line][0]

    # Show S0 brief
    res_show = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S0"])
    assert res_show.exit_code == 0
    assert "FlowNote" in res_show.output

    # Run S0 and S1
    runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S0"])
    res_run_s1 = runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S1"])
    assert res_run_s1.exit_code == 0

    # Show S1 primary slot
    res_show_s1 = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S1"])
    assert res_show_s1.exit_code == 0
    assert "creative_angles" in res_show_s1.output

    # Edit S1 to create version 2
    edit_file = tmp_path / "edited_angles.json"
    edit_file.write_text(json.dumps({"status": "ok", "stage": "S1", "slot": "creative_angles", "edited": True}), encoding="utf-8")
    res_edit = runner.invoke(
        app,
        ["--config", str(config_file), "review", "edit", run_id, "S1", "--file", str(edit_file)],
    )
    assert res_edit.exit_code == 0

    # Diff S1
    res_diff = runner.invoke(app, ["--config", str(config_file), "stage", "diff", run_id, "S1"])
    assert res_diff.exit_code == 0
    assert "+  \"edited\": true" in res_diff.output or "+  \"edited\": True" in res_diff.output or "edited" in res_diff.output


def test_review_approve_reject_regenerate(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, db = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "FlowNote"}), encoding="utf-8")

    # Create run with auto_advance=True
    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(brief_file)],
    )
    assert res_create.exit_code == 0
    run_id = [line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line][0]

    # S1 is awaiting_review. Approve it with note. Since auto_advance=True, S2 should execute and pause at awaiting_review!
    res_app = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S1", "--note", "looks good"],
    )
    assert res_app.exit_code == 0
    assert "approved" in res_app.output
    assert "S2" in res_app.output

    # Regenerate S2
    res_regen = runner.invoke(
        app,
        ["--config", str(config_file), "review", "regenerate", run_id, "S2", "--feedback", "Make script funnier"],
    )
    assert res_regen.exit_code == 0
    assert "regenerate" in res_regen.output
    # Because auto_advance=True, S2 attempt 2 is advanced and runs to awaiting_review!

    # Reject S2 and rollback to S1
    res_rej = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "reject",
            run_id,
            "S2",
            "--rollback-to",
            "S1",
            "--reason-code",
            "fact_error",
            "--reason",
            "Fact error found in script",
        ],
    )
    assert res_rej.exit_code == 0
    assert "rejected" in res_rej.output
    assert "rollback to S1" in res_rej.output

    # Test invalid reason code
    res_bad_code = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "reject",
            run_id,
            "S2",
            "--rollback-to",
            "S1",
            "--reason-code",
            "not_a_valid_code",
            "--reason",
            "Test",
        ],
    )
    assert res_bad_code.exit_code != 0


def test_rerun_from(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, db = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "FlowNote"}), encoding="utf-8")

    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(brief_file)],
    )
    run_id = [line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line][0]

    # Rerun from S0
    res_rerun = runner.invoke(app, ["--config", str(config_file), "rerun", run_id, "--from", "S0"])
    assert res_rerun.exit_code == 0
    assert "rerun" in res_rerun.output.lower() or "S0" in res_rerun.output


def test_cli_additional_error_cases(
    runner: CliRunner, cli_env: tuple[Path, str, Database], tmp_path: Path
) -> None:
    config_file, prj_id, db = cli_env
    brief_file = tmp_path / "brief.json"
    brief_file.write_text(json.dumps({"product_name": "FlowNote"}), encoding="utf-8")

    res_create = runner.invoke(
        app,
        ["--config", str(config_file), "run", "create", "--project", prj_id, "--brief", str(brief_file), "--no-auto-advance"],
    )
    assert res_create.exit_code == 0
    run_id = [line.split("run created:")[1].strip().split()[0] for line in res_create.output.splitlines() if "run created:" in line][0]

    # 1. run status non-existent
    res_status = runner.invoke(app, ["--config", str(config_file), "run", "status", "run_nonexistent"])
    assert res_status.exit_code != 0

    # 2. stage run non-existent run or stage
    res_sr_bad_run = runner.invoke(app, ["--config", str(config_file), "stage", "run", "run_nonexistent", "S0"])
    assert res_sr_bad_run.exit_code != 0
    res_sr_bad_stage = runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S999"])
    assert res_sr_bad_stage.exit_code != 0

    # 3. stage show non-existent artifact
    res_show_bad = runner.invoke(app, ["--config", str(config_file), "stage", "show", run_id, "S8"])
    assert res_show_bad.exit_code != 0

    # 4. stage diff invalid v1
    runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S0"])
    res_diff_bad_v1 = runner.invoke(
        app,
        ["--config", str(config_file), "stage", "diff", run_id, "S0", "--v1", "0"],
    )
    assert res_diff_bad_v1.exit_code != 0

    # 5. stage diff identical versions
    res_diff_ident = runner.invoke(
        app,
        ["--config", str(config_file), "stage", "diff", run_id, "S0", "--v1", "1", "--v2", "1"],
    )
    assert res_diff_ident.exit_code == 0
    assert "identical" in res_diff_ident.output

    # 6. review approve non-existent stage
    res_app_bad = runner.invoke(
        app,
        ["--config", str(config_file), "review", "approve", run_id, "S999"],
    )
    assert res_app_bad.exit_code != 0

    # 7. review edit missing file
    res_edit_missing = runner.invoke(
        app,
        ["--config", str(config_file), "review", "edit", run_id, "S0", "--file", str(tmp_path / "nonexistent.json")],
    )
    assert res_edit_missing.exit_code != 0

    # 8. review reject forward rollback
    runner.invoke(app, ["--config", str(config_file), "stage", "run", run_id, "S1"])
    res_rej_fwd = runner.invoke(
        app,
        [
            "--config",
            str(config_file),
            "review",
            "reject",
            run_id,
            "S1",
            "--rollback-to",
            "S2",
            "--reason-code",
            "fact_error",
            "--reason",
            "Forward rollback",
        ],
    )
    assert res_rej_fwd.exit_code != 0

    # 9. rerun bad run or bad stage
    res_rerun_bad_run = runner.invoke(app, ["--config", str(config_file), "rerun", "run_bad", "--from", "S0"])
    assert res_rerun_bad_run.exit_code != 0
    res_rerun_bad_stage = runner.invoke(app, ["--config", str(config_file), "rerun", run_id, "--from", "S999"])
    assert res_rerun_bad_stage.exit_code != 0

    # 10. run list with limit
    res_list_lim = runner.invoke(app, ["--config", str(config_file), "run", "list", "--limit", "1"])
    assert res_list_lim.exit_code == 0

