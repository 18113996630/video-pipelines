from __future__ import annotations

import json
from pathlib import Path

from app.core.config import load_settings
from app.stages.models import EXPORT_MODELS


def export_schemas(out_dir: Path) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, model in EXPORT_MODELS.items():
        schema = model.model_json_schema()
        target = out_dir / f"{name}.json"
        target.write_text(
            json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        written.append(target)
    return written


if __name__ == "__main__":
    settings = load_settings()
    paths = export_schemas(settings.paths.schemas_dir)
    for path in paths:
        print(path)
