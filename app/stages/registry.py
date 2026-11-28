from __future__ import annotations

from typing import Any, Callable

from app.core.errors import NotFoundError
from app.stages.base import StageDef, StageRunner


class StageRegistry:
    _stages: dict[str, StageDef] = {}
    _builtins_loaded: bool = False

    @classmethod
    def _ensure_builtins(cls) -> None:
        if not cls._builtins_loaded:
            cls._builtins_loaded = True
            import app.stages.builtins  # noqa: F401

    @classmethod
    def register(cls, stage_def: StageDef) -> StageDef:
        cls._stages[stage_def.key] = stage_def
        return stage_def

    @classmethod
    def get(cls, key: str) -> StageDef:
        cls._ensure_builtins()
        if key not in cls._stages:
            raise NotFoundError(f"stage not found: {key}")
        return cls._stages[key]

    @classmethod
    def list_pipeline(cls) -> list[StageDef]:
        cls._ensure_builtins()
        return sorted(cls._stages.values(), key=lambda s: s.order)

    @classmethod
    def get_downstream_keys(cls, key: str) -> list[str]:
        cls._ensure_builtins()
        if key not in cls._stages:
            raise NotFoundError(f"stage not found: {key}")

        adj: dict[str, list[str]] = {k: [] for k in cls._stages}
        for s in cls._stages.values():
            for inp in s.input_keys:
                if inp in adj:
                    adj[inp].append(s.key)

        visited: set[str] = set()
        queue = list(adj.get(key, []))
        downstream: list[str] = []

        while queue:
            curr = queue.pop(0)
            if curr not in visited:
                visited.add(curr)
                downstream.append(curr)
                for nxt in adj.get(curr, []):
                    if nxt not in visited:
                        queue.append(nxt)

        downstream.sort(key=lambda k: cls._stages[k].order)
        return downstream

    @classmethod
    def reset(cls) -> None:
        cls._stages.clear()
        from app.stages.builtins import BUILTIN_STAGES

        for stage in BUILTIN_STAGES:
            cls._stages[stage.key] = stage
        cls._builtins_loaded = True


def register_stage(
    stage_def_or_callable: StageDef | Callable[..., Any] | None = None,
    **kwargs: Any,
) -> Any:
    if stage_def_or_callable is not None:
        if isinstance(stage_def_or_callable, StageDef):
            StageRegistry.register(stage_def_or_callable)
            return stage_def_or_callable
        if callable(stage_def_or_callable):
            if isinstance(stage_def_or_callable, type) and issubclass(stage_def_or_callable, StageDef):
                instance = stage_def_or_callable(**kwargs)
                return StageRegistry.register(instance)
            res = stage_def_or_callable()
            if isinstance(res, StageDef):
                return StageRegistry.register(res)
            return res

    if kwargs:
        def decorator(runner: StageRunner) -> StageDef:
            stage_def = StageDef(runner=runner, **kwargs)
            return StageRegistry.register(stage_def)

        return decorator

    def generic_decorator(target: Any) -> Any:
        if isinstance(target, StageDef):
            return StageRegistry.register(target)
        if callable(target):
            res = target()
            if isinstance(res, StageDef):
                return StageRegistry.register(res)
        return target

    return generic_decorator
