"""Grep fallback — поиск по ключевым словам, когда индекс пуст/битый.

История (ARCH-03, направление core←mcp): функция жила в
src/mcp/tools/search_tools.py как `_grep_fallback`, но её вызывает
src/core/intelligence/layer.py (intel_analyze_incident) — это создавало
запрещённый импорт core→mcp (цикл layer → search_tools → ... → layer).
Перенесена в core 2026-08-17; реэкспорт из search_tools удалён 2026-12-05
(аудит F3): поиск больше не сканирует дерево при пустом/здоровом индексе.
Вызывается только intel_analyze_incident.

INC-MULTI-WINDOW: корень проекта берём из resolve_project_root()
(CWD-first, per-window), а не из __file__ — в installed-режиме __file__
= каталог расширения, и fallback искал бы в чужом каталоге
(аудит Bot_snow #7).
"""

from __future__ import annotations

import logging
import pathlib as _pl
import time as _time
from typing import Optional

logger = logging.getLogger(__name__)


def grep_fallback(
    query: str,
    filter_layer: Optional[str] = None,
    time_budget_sec: float = 3.0,
    project_root: Optional[str] = None,
) -> str:
    """Fallback to grep when the index is empty. Uses keyword-based search.

    Args:
        query: поисковый запрос (разбивается на keywords, OR-матчинг).
        filter_layer: не используется (сохранено для совместимости сигнатуры).
        time_budget_sec: жёсткий бюджет скана. До 2026-12-05 скан шёл до
            первого 20-го совпадения и мог занять ~10 с на 570‑файловом
            репозитории, блокируя tool-вызов.

    Returns:
        Markdown-строка с находками (до 20) или "".
    """
    # Ленивый импорт намеренный (как было в search_tools.py):
    # 1) тесты патчат src.core.project_resolution.resolve_project_root
    #    (monkeypatch) — bind-at-import ломает patch (регрессия 2026-08-17,
    #    test_tool_project_root.py);
    # 2) вызов происходит редко (index empty/corrupted) — не нужно тащить
    #    резолвер в import-время модуля.
    from src.core.project_resolution import resolve_project_root

    # An explicit root wins: CWD-first resolution can point into another
    # window's project (red-team D3-I1B, 2026-12-05).
    root = _pl.Path(project_root) if project_root else _pl.Path(resolve_project_root())
    try:
        root_resolved = root.resolve()
    except OSError:
        return ""
    results = []

    # Split query into keywords for flexible matching
    keywords = [w.lower() for w in query.split() if len(w) > 2]
    deadline = _time.monotonic() + max(0.0, float(time_budget_sec))

    try:
        for ext in ("*.py", "*.md", "*.txt", "*.js", "*.ts"):
            for f in root.rglob(ext):
                if _time.monotonic() > deadline:
                    logger.debug("grep_fallback: time budget exhausted")
                    break
                # Skip .git, __pycache__, node_modules
                parts = f.parts
                if any(p.startswith(".") or p == "__pycache__" or p == "node_modules" for p in parts):
                    continue
                # Boundary guard: a symlink inside a cloned repo can point at
                # ~/.aws/credentials; grep must not read outside the project.
                try:
                    if f.is_symlink():
                        continue
                    resolved = f.resolve()
                    if not resolved.is_relative_to(root_resolved):
                        continue
                except OSError:
                    continue
                try:
                    text = resolved.read_text(encoding="utf-8", errors="ignore")
                    for i, line in enumerate(text.split("\n"), 1):
                        line_lower = line.lower()
                        # Match if ANY keyword is found in the line (OR matching)
                        if any(kw in line_lower for kw in keywords):
                            rel = f.relative_to(root)
                            results.append(f"{rel}:{i}: {line.strip()[:80]}")
                            if len(results) >= 20:
                                break
                except Exception:  # noqa: BLE001 — файл может быть бинарным/закрытым, пропускаем
                    continue
                if len(results) >= 20 or _time.monotonic() > deadline:
                    break
            if len(results) >= 20 or _time.monotonic() > deadline:
                break

        if results:
            formatted = "\n".join(f"  {r}" for r in results)
            # Не «index corrupted»: сюда попадают только при пустом индексе,
            # и диагноз должен быть фактом, а не догадкой.
            return f"\n🔍 **Grep fallback** (index empty, {len(results)} results):\n{formatted}"
        return ""
    except Exception:  # noqa: BLE001 — fallback обязан вернуть "", а не упасть
        return ""
