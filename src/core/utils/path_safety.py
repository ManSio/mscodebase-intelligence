"""Безопасное удаление деревьев: reparse point (junction/symlink) не разыменовывается.

`shutil.rmtree` в Python 3.14 не следует за вложенными junction (проверено
фикстурой), но это свойство библиотеки, а не наш инвариант, и на уровне
API его никто не обещает. Рекурсивный обход делает правило явным: ссылка
удаляется как ссылка, цель выживает на любой глубине.
"""
from __future__ import annotations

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
