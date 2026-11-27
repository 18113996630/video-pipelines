from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from app.core.ffmpeg import resolve_ffmpeg

FILES_DIR = Path(__file__).resolve().parent.parent / "assets" / "flownote" / "files"
FONT = "/System/Library/Fonts/Supplemental/Arial.ttf"


def run_ffmpeg(args: list[str]) -> None:
    subprocess.run(
        [resolve_ffmpeg(), "-y", "-hide_banner", "-loglevel", "error", *args], check=True
    )


def make_recording(name: str, seconds: int, color_a: str, color_b: str, label: str) -> None:
    run_ffmpeg(
        [
            "-f", "lavfi",
            "-i", f"gradients=s=1080x1920:d={seconds}:c0={color_a}:c1={color_b}:speed=0.03",
            "-vf", f"drawtext=fontfile={FONT}:text='{label}':fontsize=52:fontcolor=white:x=(w-tw)/2:y=h*0.12",
            "-c:v", "libx264", "-pix_fmt", "yuv420p", "-r", "30",
            str(FILES_DIR / name),
        ]
    )


def make_logo() -> None:
    run_ffmpeg(
        [
            "-f", "lavfi", "-i", "color=c=0x2F6BFF:s=512x512:d=1",
            "-vf", f"drawtext=fontfile={FONT}:text='FlowNote':fontsize=88:fontcolor=white:x=(w-tw)/2:y=(h-th)/2",
            "-frames:v", "1", str(FILES_DIR / "logo.png"),
        ]
    )


def make_phone_frame() -> None:
    run_ffmpeg(
        [
            "-f", "lavfi", "-i", "color=c=black@0.0:s=1120x1960:d=1",
            "-vf", "format=rgba,drawbox=x=0:y=0:w=1120:h=1960:color=0x111111@1.0:t=24",
            "-frames:v", "1", str(FILES_DIR / "phone_frame.png"),
        ]
    )


def make_bgm() -> None:
    run_ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
            "-f", "lavfi", "-i", "sine=frequency=660:duration=30",
            "-filter_complex", "amix=inputs=2:duration=longest,volume=0.25",
            "-c:a", "aac", str(FILES_DIR / "bgm_upbeat.m4a"),
        ]
    )


def main() -> None:
    try:
        resolve_ffmpeg()
    except Exception as exc:
        sys.exit(str(exc))
    force = "--force" in sys.argv
    FILES_DIR.mkdir(parents=True, exist_ok=True)
    jobs: list[tuple[str, Callable[[], None]]] = [
        ("rec_quick_capture.mp4", lambda: make_recording("rec_quick_capture.mp4", 8, "0x2F6BFF", "0x0B1220", "FlowNote PLACEHOLDER - quick capture")),
        ("rec_ai_organize.mp4", lambda: make_recording("rec_ai_organize.mp4", 10, "0x12B886", "0x0B1220", "FlowNote PLACEHOLDER - AI organize")),
        ("rec_sync.mp4", lambda: make_recording("rec_sync.mp4", 6, "0xF59F00", "0x0B1220", "FlowNote PLACEHOLDER - sync")),
        ("logo.png", make_logo),
        ("phone_frame.png", make_phone_frame),
        ("bgm_upbeat.m4a", make_bgm),
    ]
    for name, builder in jobs:
        target = FILES_DIR / name
        if target.exists() and not force:
            print(f"skip (exists): {name}")
            continue
        builder()
        print(f"created: {name}")


if __name__ == "__main__":
    main()
