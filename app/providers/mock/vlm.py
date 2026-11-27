from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Sequence

from app.core.media import frame_timestamp
from app.providers.base import VLMIssue, VLMResult


class MockVLM:
    """Offline VLM: deterministic quality score; issue timestamps point at real extracted frames."""

    provider_name = "mock"
    model = "mock-vlm"
    impl_version = "1"

    def __init__(self, inject_issues: bool = False) -> None:
        self._inject_issues = inject_issues

    def inspect(
        self, frame_paths: Sequence[Path], question: str, json_schema: dict[str, Any] | None = None
    ) -> VLMResult:
        digest_source = question + "".join(
            hashlib.sha256(path.read_bytes()).hexdigest() for path in frame_paths
        )
        seed = hashlib.sha256(digest_source.encode("utf-8")).hexdigest()
        score = round(0.75 + (int(seed[:8], 16) % 25) / 100, 2)
        issues: list[VLMIssue] = []
        if frame_paths and (self._inject_issues or int(seed[:8], 16) % 2 == 0):
            timestamp = frame_timestamp(frame_paths[0])
            issues.append(
                VLMIssue(t_s=timestamp if timestamp is not None else 0.0, desc="模拟画面问题：轻微抖动")
            )
        return VLMResult(score=score, issues=issues)
