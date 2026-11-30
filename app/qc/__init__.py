"""Plugin-based quality control framework for S6."""
from __future__ import annotations

from app.qc.base import CheckCategory, CheckDef, CheckRunner, QCContext
from app.qc.registry import QCRegistry, register_check
from app.qc.runner import extract_sample_frames, run_qc

__all__ = [
    "CheckCategory",
    "CheckDef",
    "CheckRunner",
    "QCContext",
    "QCRegistry",
    "extract_sample_frames",
    "register_check",
    "run_qc",
]
