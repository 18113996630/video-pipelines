from __future__ import annotations

import importlib
import pkgutil
import sys
from typing import Any, Callable, overload

from app.core.errors import NotFoundError
from app.qc.base import CheckCategory, CheckDef, CheckRunner


class QCRegistry:
    """Registry and plugin discovery hub for S6 quality control checks."""

    _checks: dict[str, CheckDef] = {}
    _discovered_packages: set[str] = set()
    _active_modules: set[str] = set()

    @classmethod
    def register(cls, check_def: CheckDef) -> CheckDef:
        """Register a CheckDef, rejecting duplicate check_ids or missing runners."""
        if check_def.check_id in cls._checks:
            raise ValueError(f"QC check already registered: {check_def.check_id}")
        if check_def.runner is None:
            raise ValueError(f"QC check {check_def.check_id!r} requires a runner")
        cls._checks[check_def.check_id] = check_def
        runner_module = getattr(check_def.runner, "__module__", None)
        if runner_module:
            cls._active_modules.add(runner_module)
        return check_def

    @classmethod
    def get(cls, check_id: str) -> CheckDef:
        """Look up a registered check by id or raise NotFoundError."""
        if check_id not in cls._checks:
            raise NotFoundError(f"qc check not found: {check_id}")
        return cls._checks[check_id]

    @classmethod
    def list_checks(cls) -> list[CheckDef]:
        """Return all registered checks in registration order."""
        return list(cls._checks.values())

    @classmethod
    def discover(cls, package_name: str = "app.qc.checks") -> list[CheckDef]:
        """Import (or reload after reset) all check modules under package_name."""
        if package_name in cls._discovered_packages:
            return cls.list_checks()
        importlib.invalidate_caches()
        package = importlib.import_module(package_name)
        package_path = getattr(package, "__path__", None)
        if package_path is not None:
            for module_info in pkgutil.iter_modules(package_path, prefix=f"{package.__name__}."):
                mod_name = module_info.name
                if mod_name in cls._active_modules:
                    continue
                if mod_name in sys.modules:
                    importlib.reload(sys.modules[mod_name])
                else:
                    importlib.import_module(mod_name)
                cls._active_modules.add(mod_name)
        cls._discovered_packages.add(package_name)
        return cls.list_checks()

    @classmethod
    def reset(cls) -> None:
        """Clear registered checks and discovery state (primarily for tests)."""
        cls._checks.clear()
        cls._discovered_packages.clear()
        cls._active_modules.clear()


@overload
def register_check(check_def_or_none: CheckDef) -> Any: ...


@overload
def register_check(
    check_def_or_none: None = None,
    *,
    check_id: str,
    category: CheckCategory,
    description: str,
) -> Callable[[CheckRunner], CheckDef]: ...


def register_check(
    check_def_or_none: CheckDef | None = None,
    *,
    check_id: str | None = None,
    category: CheckCategory | None = None,
    description: str | None = None,
) -> Any:
    """Register a QC check via @register_check(check_id=...), @register_check(CheckDef(...)), or direct call."""
    if check_def_or_none is not None:
        if not isinstance(check_def_or_none, CheckDef):
            raise TypeError("register_check positional argument must be a CheckDef")
        if check_def_or_none.runner is not None:
            return QCRegistry.register(check_def_or_none)

        def _attach_and_register(runner: CheckRunner) -> CheckDef:
            check_def_or_none.runner = runner
            return QCRegistry.register(check_def_or_none)

        return _attach_and_register

    if check_id is None or category is None or description is None:
        raise ValueError("register_check requires either a CheckDef or check_id, category, and description")

    def _decorator(runner: CheckRunner) -> CheckDef:
        check_def = CheckDef(
            check_id=check_id,
            category=category,
            description=description,
            runner=runner,
        )
        return QCRegistry.register(check_def)

    return _decorator
