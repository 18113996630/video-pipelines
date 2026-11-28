import ast
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
PROMPT_MARKERS = ["你是", "你的任务", "根据以下资料", "请输出", "禁止出现任何", "You are", "Your task"]
EXPECTED_TEMPLATES = [
    ("common", "system", "v1"),
    ("s0", "brief_complete", "v1"),
    ("s1", "creative_directions", "v1"),
    ("s2", "script", "v1"),
    ("s3", "storyboard", "v1"),
    ("s3", "ui_negative", "v1"),
]


def test_no_hardcoded_prompt_markers_in_app_code() -> None:
    offenders: list[str] = []
    for source_path in sorted((REPO_ROOT / "app").rglob("*.py")):
        tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for marker in PROMPT_MARKERS:
                    if marker in node.value:
                        offenders.append(f"{source_path.relative_to(REPO_ROOT)}:{node.lineno} 含 {marker!r}")
    assert offenders == [], "提示词疑似硬编码在代码里:\n" + "\n".join(offenders)


def test_expected_templates_exist_with_valid_frontmatter() -> None:
    for stage, name, version in EXPECTED_TEMPLATES:
        path = REPO_ROOT / "prompts" / stage / name / f"{version}.md"
        assert path.exists(), f"缺少模板 {path}"
        content = path.read_text(encoding="utf-8")
        assert content.startswith("---\n"), f"{path} 缺 front matter"
        _, frontmatter, body = content.split("---", 2)
        meta = yaml.safe_load(frontmatter)
        assert meta["id"] == f"{stage}.{name}"
        assert meta["version"] == version
        assert isinstance(meta["variables"], list)
        assert body.strip(), f"{path} 正文为空"
