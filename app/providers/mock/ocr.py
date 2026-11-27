from __future__ import annotations

from pathlib import Path
from typing import Sequence

from app.core.media import frame_timestamp
from app.providers.base import FrameText


class MockOCR:
    """Offline OCR: echoes the overlay texts known from the compose plan; timestamps come from real frames."""

    provider_name = "mock"
    model = "mock-ocr"
    impl_version = "1"

    def __init__(self, known_texts: list[str] | None = None, inject_garbled: bool = False) -> None:
        self._known_texts = list(known_texts) if known_texts else []
        self._inject_garbled = inject_garbled

    def read(self, frame_paths: Sequence[Path]) -> list[FrameText]:
        results: list[FrameText] = []
        for position, path in enumerate(frame_paths):
            timestamp = frame_timestamp(path)
            texts = list(self._known_texts)
            if self._inject_garbled:
                texts.append("???")
            results.append(
                FrameText(
                    t_s=timestamp if timestamp is not None else float(position),
                    texts=texts,
                    boxes=[(60, 1600, 960, 120)] * len(texts),
                )
            )
        return results
