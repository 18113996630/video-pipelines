from __future__ import annotations

import hashlib
from pathlib import Path

from app.core.ffmpeg import resolve_ffmpeg
from app.core.media import run_media_tool
from app.providers.base import VideoCandidate


class MockVideoGen:
    """Offline video generation: pure lavfi gradient clips, never UI-like imagery."""

    provider_name = "mock"
    model = "mock-video"
    impl_version = "1"

    def __init__(self, work_dir: Path, ffmpeg_binary: str = "auto") -> None:
        self._work_dir = work_dir
        self._ffmpeg = ffmpeg_binary
        self._work_dir.mkdir(parents=True, exist_ok=True)

    def generate(
        self, prompt: str, duration_s: float, resolution: tuple[int, int], seed: int, count: int
    ) -> list[VideoCandidate]:
        width, height = resolution
        candidates: list[VideoCandidate] = []
        request_digest = hashlib.sha256(
            f"{prompt}|{duration_s:.3f}|{width}x{height}|{seed}".encode("utf-8")
        ).hexdigest()[:16]
        for candidate_idx in range(count):
            candidate_seed = seed + candidate_idx
            digest = hashlib.sha256(str(candidate_seed).encode("utf-8")).hexdigest()
            color_first = f"0x{digest[:6]}"
            color_second = f"0x{digest[6:12]}"
            target = self._work_dir / f"mockgen_{request_digest}_{candidate_idx}.mp4"
            run_media_tool(
                [
                    resolve_ffmpeg(self._ffmpeg),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    (
                        f"gradients=s={width}x{height}:c0={color_first}:c1={color_second}"
                        f":d={duration_s:.3f}:r=30:speed=0:seed={candidate_seed}"
                    ),
                    "-t",
                    f"{duration_s:.3f}",
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-fflags",
                    "+bitexact",
                    "-flags:v",
                    "+bitexact",
                    "-map_metadata",
                    "-1",
                    "-movflags",
                    "+faststart",
                    str(target),
                ],
                timeout_s=600.0,
            )
            candidates.append(
                VideoCandidate(path=target, duration_s=duration_s, resolution=resolution, seed=candidate_seed)
            )
        return candidates
