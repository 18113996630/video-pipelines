import hashlib
from pathlib import Path

import pytest

from app.core.errors import PromptError
from app.core.prompts import PromptManager

PROMPTS_DIR = Path(__file__).resolve().parent.parent.parent / "prompts"


@pytest.fixture()
def manager() -> PromptManager:
    return PromptManager(PROMPTS_DIR)


def test_render_ui_negative_text_and_hashes(manager: PromptManager) -> None:
    rendered = manager.render("s3.ui_negative", "v1", {})
    assert rendered.text == "禁止出现任何 APP 界面/屏幕/UI 文字。"
    assert rendered.template_id == "s3.ui_negative"
    assert rendered.template_version == "v1"
    file_bytes = (PROMPTS_DIR / "s3" / "ui_negative" / "v1.md").read_bytes()
    assert rendered.template_hash == hashlib.sha256(file_bytes).hexdigest()
    assert rendered.prompt_hash == hashlib.sha256(rendered.text.encode("utf-8")).hexdigest()


def test_render_injects_context_json(manager: PromptManager) -> None:
    rendered = manager.render(
        "s2.script",
        "v1",
        {"context_json": '{"brief":{"duration_target_s":30}}', "feedback_text": ""},
    )
    assert '{"brief":{"duration_target_s":30}}' in rendered.text
    assert "```json" in rendered.text


def test_missing_declared_variable_raises(manager: PromptManager) -> None:
    with pytest.raises(PromptError):
        manager.render("s2.script", "v1", {})


def test_extra_variable_raises(manager: PromptManager) -> None:
    with pytest.raises(PromptError):
        manager.render("s3.ui_negative", "v1", {"unexpected": 1})


def test_unknown_template_raises(manager: PromptManager) -> None:
    with pytest.raises(PromptError):
        manager.render("s9.nope", "v1", {})


def test_unknown_version_raises(manager: PromptManager) -> None:
    with pytest.raises(PromptError):
        manager.render("s3.ui_negative", "v9", {})


def test_path_traversal_version_rejected(manager: PromptManager) -> None:
    with pytest.raises(PromptError):
        manager.render("s3.ui_negative", "../../../etc", {})
    with pytest.raises(PromptError):
        manager.render("s3../evil", "v1", {})


def _write_template(root: Path, body: str, frontmatter: str) -> None:
    target = root / "sX" / "demo" / "v1.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")


def test_frontmatter_missing_fields_raises(tmp_path: Path) -> None:
    _write_template(tmp_path, "你好 {{ name }}", "id: sX.demo\nversion: v1")
    with pytest.raises(PromptError):
        PromptManager(tmp_path).render("sX.demo", "v1", {"name": "甲"})


def test_frontmatter_id_mismatch_raises(tmp_path: Path) -> None:
    _write_template(tmp_path, "你好", "id: other.id\nversion: v1\nvariables: []")
    with pytest.raises(PromptError):
        PromptManager(tmp_path).render("sX.demo", "v1", {})


def test_undeclared_jinja_variable_raises(tmp_path: Path) -> None:
    _write_template(tmp_path, "值={{ ghost }}", "id: sX.demo\nversion: v1\nvariables: []")
    with pytest.raises(PromptError):
        PromptManager(tmp_path).render("sX.demo", "v1", {})


def test_load_exposes_metadata(manager: PromptManager) -> None:
    template = manager.load("common.system", "v1")
    assert template.template_id == "common.system"
    assert template.version == "v1"
    assert template.variables == ("product_name",)
    rendered = manager.render("common.system", "v1", {"product_name": "FlowNote 流记"})
    assert "FlowNote 流记" in rendered.text
