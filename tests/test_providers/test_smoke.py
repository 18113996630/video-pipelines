import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from app.cli.main import app
from app.core.media import probe_media
from app.storage.db import Database

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

PRICING_BLOCK = """
[pricing.models."mock-llm"]
input_cny_per_mtok = 0.0
output_cny_per_mtok = 0.0
[pricing.models."mock-video"]
per_second_cny = 0.0
[pricing.models."mock-tts"]
per_second_cny = 0.0
[pricing.models."mock-vlm"]
per_call_cny = 0.0
[pricing.models."mock-asr"]
per_second_cny = 0.0
[pricing.models."mock-ocr"]
per_call_cny = 0.0
"""


@pytest.fixture()
def smoke_config(tmp_path: Path) -> Path:
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        f"""[paths]
data_dir = "{tmp_path / 'data'}"
assets_dir = "{REPO_ROOT / 'assets'}"
prompts_dir = "{REPO_ROOT / 'prompts'}"
schemas_dir = "{REPO_ROOT / 'schemas'}"

[output]
width = 540
height = 960
"""
        + PRICING_BLOCK,
        encoding="utf-8",
    )
    return config_file


def test_provider_smoke_end_to_end(smoke_config: Path, tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["--config", str(smoke_config), "provider", "smoke"])
    assert result.exit_code == 0, result.output + str(result.exception)
    smoke_dir = tmp_path / "data" / "provider-smoke"
    for name in (
        "script.json",
        "storyboard.json",
        "shot_cand_0.mp4",
        "shot_cand_1.mp4",
        "voiceover.wav",
        "frame_1.500.png",
    ):
        assert (smoke_dir / name).exists(), f"缺少 {name}"
    script = json.loads((smoke_dir / "script.json").read_text(encoding="utf-8"))
    assert script["segments"]
    video_info = probe_media(smoke_dir / "shot_cand_0.mp4")
    assert video_info.duration_s == pytest.approx(3.0, abs=0.15)
    assert (video_info.width, video_info.height) == (540, 960)
    audio_info = probe_media(smoke_dir / "voiceover.wav")
    assert audio_info.duration_s > 0.4
    database = Database(tmp_path / "data" / "pipeline.db")
    try:
        rows = database.query("SELECT cache_hit, cost_cny FROM model_call")
        assert len(rows) >= 7
        assert any(row["cache_hit"] == 1 for row in rows)
        assert all(row["cost_cny"] == 0.0 for row in rows)
        vlm_row = database.query_one(
            "SELECT prompt_template_id, prompt_template_version, prompt_template_hash"
            " FROM model_call WHERE model='mock-vlm'"
        )
        assert vlm_row["prompt_template_id"] == "common.vlm_question"
        assert vlm_row["prompt_template_version"] == "v1"
        assert vlm_row["prompt_template_hash"]
    finally:
        database.close()
