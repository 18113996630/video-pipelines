"""Stage definitions, registry, models and execution infrastructure."""
from __future__ import annotations

from app.stages.base import StageContext, StageDef, StageResult, StageRunner
from app.stages.builtins import BUILTIN_STAGES
from app.stages.registry import StageRegistry, register_stage

__all__ = [
    "BUILTIN_STAGES",
    "StageContext",
    "StageDef",
    "StageRegistry",
    "StageResult",
    "StageRunner",
    "register_stage",
]
