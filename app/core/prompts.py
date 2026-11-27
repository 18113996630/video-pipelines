from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jinja2 import Environment, StrictUndefined, TemplateError

from app.core.errors import PromptError

SAFE_PATH_COMPONENT = re.compile(r"^[A-Za-z0-9_-]+$")


@dataclass(frozen=True)
class PromptTemplate:
    template_id: str
    version: str
    variables: tuple[str, ...]
    body: str
    file_hash: str
    path: Path


@dataclass(frozen=True)
class RenderedPrompt:
    template_id: str
    template_version: str
    template_hash: str
    text: str
    prompt_hash: str


class PromptManager:
    """Load versioned prompt templates (YAML front matter + Jinja2 body) and render them strictly."""

    def __init__(self, prompts_dir: Path) -> None:
        self._root = prompts_dir
        self._env = Environment(undefined=StrictUndefined, keep_trailing_newline=True)

    def _path_for(self, template_id: str, version: str) -> Path:
        parts = template_id.split(".")
        if len(parts) != 2 or not all(SAFE_PATH_COMPONENT.match(part) for part in parts):
            raise PromptError(f"invalid template id: {template_id!r}")
        if not SAFE_PATH_COMPONENT.match(version):
            raise PromptError(f"invalid template id/version: {template_id!r}/{version!r}")
        return self._root / parts[0] / parts[1] / f"{version}.md"

    def load(self, template_id: str, version: str) -> PromptTemplate:
        path = self._path_for(template_id, version)
        if not path.exists():
            raise PromptError(f"prompt template not found: {path}")
        raw = path.read_bytes()
        content = raw.decode("utf-8")
        if not content.startswith("---\n"):
            raise PromptError(f"prompt template missing front matter: {path}")
        try:
            _, frontmatter, body = content.split("---", 2)
        except ValueError as exc:
            raise PromptError(f"malformed front matter: {path}") from exc
        try:
            meta = yaml.safe_load(frontmatter)
        except yaml.YAMLError as exc:
            raise PromptError(f"invalid front matter yaml: {path}: {exc}") from exc
        if not isinstance(meta, dict):
            raise PromptError(f"front matter must be a mapping: {path}")
        for field in ("id", "version", "variables"):
            if field not in meta:
                raise PromptError(f"front matter missing {field!r}: {path}")
        if meta["id"] != template_id or meta["version"] != version:
            raise PromptError(f"front matter id/version mismatch: {path}")
        variables = meta["variables"]
        if not isinstance(variables, list) or not all(isinstance(name, str) for name in variables):
            raise PromptError(f"front matter variables must be a list of names: {path}")
        return PromptTemplate(
            template_id=template_id,
            version=version,
            variables=tuple(variables),
            body=body.strip("\n"),
            file_hash=hashlib.sha256(raw).hexdigest(),
            path=path,
        )

    def render(self, template_id: str, version: str, variables: dict[str, Any]) -> RenderedPrompt:
        template = self.load(template_id, version)
        declared = set(template.variables)
        provided = set(variables)
        missing = declared - provided
        extra = provided - declared
        if missing:
            raise PromptError(f"missing variables for {template_id}@{version}: {sorted(missing)}")
        if extra:
            raise PromptError(f"undeclared variables for {template_id}@{version}: {sorted(extra)}")
        try:
            text = self._env.from_string(template.body).render(**variables)
        except TemplateError as exc:
            raise PromptError(f"render failed for {template_id}@{version}: {exc}") from exc
        return RenderedPrompt(
            template_id=template_id,
            template_version=version,
            template_hash=template.file_hash,
            text=text,
            prompt_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        )
