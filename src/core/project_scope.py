"""Одна граница для write-тулов, принимающих `project_root` (P1-3).

Аудит 2026-12-03 (RT-8): `install_git_hooks`, `bump_version`, `generate_docs`
принимали любой путь и писали в чужой репозиторий: появился `.git/hooks/pre-commit`,
версия `2.3.4 → 2.3.5`. Писать можно только в активный проект; переход между
проектами — через `set_project`, а не параметром инструмента.

Использование:

    from src.core.project_scope import require_active_project

    target, error = require_active_project(project_root)
    if error is not None:
        return error
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional


def _norm(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def require_active_project(
    project_root: str,
    *,
    active_root: Optional[Path] = None,
) -> tuple[Optional[Path], Optional[str]]:
    """Резолвит `project_root`, разрешая только активный проект.

    Args:
        project_root: путь от агента (может быть пустым — тогда активный).
        active_root: активный корень, если вызывающий знает его точнее, чем
            `resolve_project_root()` (тонкий CLI строит DI из `--project` и не
            выставляет env; ревью 2026-12-03).

    Returns:
        ``(target, None)`` если писать можно, иначе ``(None, human_error)``.
        Ошибка — текст для пользователя, без трейсбека.
    """
    if active_root is not None:
        try:
            active = Path(active_root).resolve()
        except (OSError, ValueError):
            return None, f"❌ Некорректный активный корень: {active_root!r}"
    else:
        from src.core.project_resolution import resolve_project_root

        try:
            active = Path(resolve_project_root()).resolve()
        except Exception as exc:  # noqa: BLE001 — нет активного проекта = отказ
            return None, (
                "❌ Нет активного проекта — операция отклонена. "
                f"Сначала set_project (причина: {type(exc).__name__})."
            )

    if not project_root or not str(project_root).strip():
        return active, None

    try:
        target = Path(project_root).resolve()
    except (OSError, ValueError):
        return None, f"❌ Некорректный project_root: {project_root!r}"

    if _norm(target) != _norm(active):
        return None, (
            f"❌ project_root вне активного проекта: {target}. "
            f"Активный: {active}. Переключитесь через set_project, "
            "а не параметром инструмента."
        )
    return target, None
