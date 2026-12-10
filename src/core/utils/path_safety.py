"""Безопасное удаление деревьев: reparse point (junction/symlink) не разыменовывается.

`shutil.rmtree` в Python 3.14 не следует за вложенными junction (проверено
фикстурой), но это свойство библиотеки, а не наш инвариант, и на уровне
API его никто не обещает. Рекурсивный обход делает правило явным: ссылка
удаляется как ссылка, цель выживает на любой глубине.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Union


def _is_link(entry: Path) -> bool:
    return entry.is_symlink() or (
        hasattr(entry, "is_junction") and entry.is_junction()
    )


def remove_tree_no_follow(path: Union[Path, str]) -> None:
    """Удалить файл/каталог, не заходя внутрь junction или symlink."""
    target = Path(path)
    if _is_link(target):
        target.unlink()
        return
    if target.is_dir():
        for entry in target.iterdir():
            if _is_link(entry):
                entry.unlink()
            elif entry.is_dir():
                remove_tree_no_follow(entry)
            else:
                entry.unlink()
        target.rmdir()
    elif target.exists():
        target.unlink()


# ── System-root boundary (общий слой, 2026-12-05) ─────────────────
_SYSTEM_ENV_ROOTS = ("SystemRoot", "windir", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")

# POSIX-корни: та же логика, что для Windows. Проект не может жить в /usr или /etc,
# а `.mscodebase` внутри них — это либо permission error, либо мусор в системе.
_POSIX_SYSTEM_ROOTS = (
    "/usr",
    "/etc",
    "/var",
    "/opt",
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/boot",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/root",
    "/snap",
    "/Applications",
    "/System",
    "/Library",
)

# Маркеры проекта: VCS или система сборки. Нужны, чтобы отличить рабочий
# каталог проекта от случайного cwd (см. `is_project_root`).


def _system_roots() -> list[Path]:
    roots: list[Path] = []
    for name in _SYSTEM_ENV_ROOTS:
        raw = os.environ.get(name)
        if not raw:
            continue
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _forbidden_exact_roots() -> list[Path]:
    """Каталоги, запрещённые сами по себе, но НЕ их подкаталоги.

    `~` и temp-корень — частый рабочий каталог (проекты внутри `~/projects`
    или под `%TEMP%` легитимны), поэтому режем только сам корень.
    """
    roots: list[Path] = []
    candidates = [Path.home(), tempfile.gettempdir()]
    # Родитель домашнего каталога — контейнер чужих профилей (`C:\Users`,
    # `/home`). Сам по себе не проект, а выбранный корнем открывает все профили
    # (ревью 2026-12-09: `hello` с `C:\Users` проходил guard).
    try:
        candidates.append(Path.home().parent)
    except (OSError, ValueError):
        pass
    candidates += [os.environ.get("TEMP"), os.environ.get("TMP")]
    for raw in candidates:
        if not raw:
            continue
        try:
            resolved = Path(raw).resolve()
        except OSError:
            continue
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _forbidden_prefix_roots() -> list[Path]:
    """Каталоги ОС: запрещены и сами, и всё внутри них.

    POSIX-набор присутствует всегда (его состав проверяется тестом на любой
    платформе), но на Windows он не применяется к путям — см.
    `is_forbidden_root`.
    """
    roots = [Path(p) for p in _POSIX_SYSTEM_ROOTS]
    roots.extend(_system_roots())
    return roots


def _forbidden_roots() -> list[Path]:
    """Полный набор запрещённых корней (exact + prefix) — для тестов и логов."""
    return _forbidden_exact_roots() + _forbidden_prefix_roots()


def is_forbidden_root(p: Path | str) -> bool:
    """True, если каталог — не проект, а системный/служебный корень.

    Зачем: хост может запустить MCP-сервер с произвольным cwd
    (наблюдалось `C:\\Windows`, профиль пользователя, temp). Такой корень
    нельзя ни индексировать (десятки тысяч чужих файлов), ни использовать как
    место для `.mscodebase/chunks.db` — каталог принадлежит ОС.

    Существование пути не требуется: запрет на запись в `C:\\Windows\\System32`
    не должен зависеть от того, видит ли его текущий процесс.
    """
    try:
        root = Path(p).resolve()
    except OSError:
        return False
    if root.parent == root:  # корень диска/ФС: C:\, /
        return True
    if root in _forbidden_exact_roots():
        return True
    posix_roots = {Path(p) for p in _POSIX_SYSTEM_ROOTS}
    for candidate in _forbidden_prefix_roots():
        if os.name == "nt" and candidate in posix_roots:
            continue  # POSIX-пути на Windows не существуют и не применимы
        if root == candidate or root.is_relative_to(candidate):
            return True
    return False
