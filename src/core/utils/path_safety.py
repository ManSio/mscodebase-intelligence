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


_HOME_BOUNDARY: tuple[Path, Path, Path] | None = None


def _profile_boundary() -> tuple[Path, Path, Path]:
    """(home, profile container, temp root) pinned on first use.

    Without the pin, an operator changing USERPROFILE or TEMP after startup
    moves the boundary and a foreign profile becomes "own" (P-109 wave 3/4).
    """
    global _HOME_BOUNDARY
    if _HOME_BOUNDARY is None:
        home = Path.home().resolve()
        _HOME_BOUNDARY = (
            home,
            home.parent.resolve(),
            Path(tempfile.gettempdir()).resolve(),
        )
    return _HOME_BOUNDARY


def safe_expanduser(raw: str | Path) -> Path:
    """Expand `~user` with a clean ValueError instead of a leaked RuntimeError.

    Shared by env-override readers (data root, chunks DB, installer CLI,
    trusted roots) — the P-109 class was duplicated in each of them.
    """
    try:
        return Path(raw).expanduser()
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"cannot expand user path: {raw}") from exc


def reset_profile_boundary() -> None:
    """Drop the cached boundary (tests that monkeypatch home must call this)."""
    global _HOME_BOUNDARY
    _HOME_BOUNDARY = None


def _forbidden_exact_roots() -> list[Path]:
    """Каталоги, запрещённые сами по себе, но НЕ их подкаталоги.

    `~` и temp-корень — частый рабочий каталог (проекты внутри `~/projects`
    или под `%TEMP%` легитимны), поэтому режем только сам корень.
    """
    home, profile_parent, temp_root = _profile_boundary()
    return [home, profile_parent, temp_root]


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
    raw = str(p)
    # Win32 device namespace survives resolve(): `//?/C:/Users/<public>` would
    # otherwise compare as `//?/c:/users` and slip through every guard below.
    low = raw.lower()
    if low.startswith("\\\\?\\unc\\") or low.startswith("\\\\.\\unc\\"):
        raw = "\\\\" + raw[8:]  # \\?\UNC\server\share -> \\server\share
    elif low.startswith("\\\\?\\") or low.startswith("\\\\.\\"):
        raw = raw[4:]
    # Python 3.10/3.11 raise OSError on `//server/share` before resolve() can
    # normalize it to `\\server\share`; reject the raw forward-slash form too.
    # On POSIX `//` is not a network root, hence the os.name guard.
    if os.name == "nt" and raw.startswith("//"):
        return True
    if os.name == "nt" and raw.startswith("\\\\"):
        return True  # all UNC/network roots are out of scope for a local project
    try:
        root = Path(raw).resolve()
    except OSError:
        return False  # нечитаемый путь не становится «системным» по магии
    # Check the RESOLVED form too: `\\?\unc\`, `\\.\UNC\`, `//server/share`
    # and mixed separators all resolve to a UNC path after the raw check above.
    if os.name == "nt" and str(root).startswith("\\\\"):
        return True
    if root.parent == root:  # корень диска/ФС: C:\, /
        return True
    try:
        exact_roots = _forbidden_exact_roots()
    except (OSError, ValueError, RuntimeError):
        return True  # fail closed: the boundary itself could not be computed
    if root in exact_roots:
        return True
    # Exact-root matching alone let a sibling profile through: `C:/Users/<public>`
    # and a foreign home-container child were accepted as live-sync roots and paths for
    # chunks/data-root writes (red-team follow-up to ADR-0010, 2026-12-12).
    # Forbid ANY path under another profile, not just its direct child; keep
    # `~/projects/x` and projects under own %TEMP% legitimate.
    try:
        home, profile_parent, _temp_root = _profile_boundary()
    except (OSError, ValueError, RuntimeError):
        return True  # fail closed when the home boundary cannot be computed
    # A real %TEMP% lives under home, so it is covered by this check; treating
    # every temp descendant as "own" would exempt a sibling profile whenever
    # the harness places its fixture under the system temp root.
    if not (root == home or root.is_relative_to(home)):
        if profile_parent.parent != profile_parent:  # C:/Users, /home, /Users
            if root.is_relative_to(profile_parent):
                return True
        else:
            # home directly under the filesystem root: only known profile
            # containers are forbidden, not every top-level directory.
            for container in (Path("/home"), Path("/Users")):
                if root.is_relative_to(container):
                    return True
    posix_roots = {Path(p) for p in _POSIX_SYSTEM_ROOTS}
    for candidate in _forbidden_prefix_roots():
        if os.name == "nt" and candidate in posix_roots:
            continue  # POSIX-пути на Windows не существуют и не применимы
        if root == candidate or root.is_relative_to(candidate):
            return True
    return False
