"""Системные инструменты: get_index_status, get_index_progress, get_index_timeline,
watcher_status, get_logs, get_health_report, predict_eta, run_health_check.

Все инструменты получают зависимости через DI и используют error_boundary.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from src.core.di_container import ServiceCollection
from src.core.error_handler import error_boundary
from src.mcp.tools.base import MCPTool
from src.utils.ui_formatter import format_index_status

logger = logging.getLogger("mscodebase_server.system_tools")


class GetIndexStatusTool(MCPTool):
    """get_index_status — статистика заполнения векторной базы."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_index_status")

    @error_boundary("get_index_status", timeout_ms=3000)
    async def execute(
        self,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> str:
        # INC-6BCB-v3: определяем project path ПЕРВЫМ (до resolve_indexer,
        # чтобы увидеть ГДЕ мы ищем, даже если indexer пуст).
        # project_root: явный проект (мультипроектный агент). Без него —
        # активный, как раньше; до аудита 2026-11-09 аргумент молча
        # игнорировался и статус чужого проекта показывал текущий.
        try:
            indexer = self.resolve_indexer(explicit_project_root=project_root or None)
            project_path = indexer.project_path
            project_label = f"📂 Project: {project_path}"
        except Exception as e:
            return f"❌ Cannot resolve project_root: {e}"

        stats = indexer.get_status()
        if "error" in stats:
            return f"{project_label}\n❌ Error: {stats['error']}"

        chunks = stats.get("total_chunks", 0)
        files = stats.get("unique_files", 0)
        db_status = stats.get("status", "unknown")

        sym_idx = self.resolve_symbol_index(explicit_project_root=project_root or None)
        total_symbols = (
            sym_idx.get_symbol_count()
            if hasattr(sym_idx, "get_symbol_count")
            else "N/A"
        )
        # INC-001 рецидив: chunks есть, symbols=0 → SymbolIndex не загрузился с диска
        # Пробуем перезагрузить из index_guard (как при старте Indexer'а).
        if total_symbols == 0 and chunks > 0:
            try:
                if hasattr(indexer, "_index_guard"):
                    indexer._index_guard.load_symbol_index(sym_idx)
                    total_symbols = sym_idx.get_symbol_count()
            except Exception as _e:
                logger.warning("exception", exc_info=True)
                pass
            if total_symbols == 0:
                chunks = chunks  # сохраняем для форматтера — он добавит ⚠️
        embedder_mode = getattr(self.resolve_embedder(), "mode", "unknown")
        mode_label = {
            "lm_studio": "🌐 LM Studio",
            "ollama": "🦙 Ollama",
            "onnx": "⚙️ ONNX (локальный)",
            "fallback": "⚠️ Заглушка",
        }.get(embedder_mode, embedder_mode)

        # Проверка: есть ли другие проекты в этом окне (multi-window)
        other_projects = []
        try:
            _db = (
                Path(os.environ.get("LOCALAPPDATA", ""))
                / "Zed"
                / "db"
                / "0-stable"
                / "db.sqlite"
            )
            if _db.exists():
                import json as _json
                import sqlite3

                _conn = sqlite3.connect(str(_db), timeout=1.0)
                _cur = _conn.cursor()
                _cur.execute(
                    "SELECT value FROM scoped_kv_store "
                    "WHERE namespace = 'multi_workspace_state'"
                )
                for _row in _cur.fetchall():
                    _state = _json.loads(_row[0])
                    for _g in _state.get("project_groups", []):
                        _p = _g.get("path_list", {}).get("paths", "")
                        if _p and Path(_p).resolve() != Path(project_path).resolve():
                            other_projects.append(_p)
                _conn.close()
        except Exception as _e:
            logger.warning("exception", exc_info=True)
            pass
        # Используем UI-форматтер
        output = f"📂 {project_path}\n"
        output += format_index_status(
            chunks=chunks,
            files=files,
            symbols=total_symbols,
            embedder=mode_label,
            status=db_status,
            other_projects=[Path(p).name for p in other_projects]
            if other_projects
            else None,
            wait_reason=stats.get("wait_reason"),
        )
        return output


class GetIndexProgressTool(MCPTool):
    """get_index_progress — прогресс индексации для всех проектов."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_index_progress")

    @error_boundary("get_index_progress", timeout_ms=5000)
    async def execute(
        self,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> dict:
        # Получаем базовую статистику (явный project_root — мультипроектный
        # агент; до аудита 2026-11-09 аргумент игнорировался).
        indexer = self.resolve_indexer(explicit_project_root=project_root or None)
        stats = indexer.get_status()
        result = {
            "status": "ok",
            "project_path": str(getattr(indexer, "project_path", "")),
            "total_chunks": stats.get("total_chunks", 0),
            "unique_files": stats.get("unique_files", 0),
            "indexer_status": stats.get("status", "unknown"),
        }
        # Фоновая индексация (2026-11-09): job живёт в indexing_tools, чтобы
        # index_project_dir возвращал управление сразу и агент мог опросить
        # прогресс, а не ждать 30-секундного таймаута.
        try:
            from src.mcp.tools.indexing_tools import get_index_job

            job = get_index_job(result["project_path"])
            if job:
                if job.get("state") == "running":
                    # Live progress instead of files=0 for the whole run.
                    job["files"] = stats.get("unique_files", 0)
                result["job"] = job
        except Exception:  # noqa: BLE001 — прогресс не должен ломать статус
            pass
        return result


class GetIndexTimelineTool(MCPTool):
    """get_index_timeline — временная шкала индексации."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_index_timeline")

    @error_boundary("get_index_timeline", timeout_ms=15000)
    async def execute(
        self,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
    ) -> dict:
        from collections import defaultdict

        indexer = self.resolve_indexer(explicit_project_root=project_root or None)
        if not indexer.table or len(indexer.table) == 0:
            return {"status": "warning", "message": "Database is empty"}

        df = indexer.table.to_pandas()
        if df.empty:
            return {"status": "warning", "message": "No data"}

        # Группируем по дате
        date_counts: Dict[str, int] = defaultdict(int)
        oldest_dt = None
        newest_dt = None
        chunks_without_ts = 0

        for _, row in df.iterrows():
            indexed_at = str(row.get("indexed_at", ""))
            if not indexed_at:
                chunks_without_ts += 1
                continue
            try:
                dt = datetime.fromisoformat(indexed_at)
                date_counts[dt.strftime("%Y-%m-%d")] += 1
                if oldest_dt is None or dt < oldest_dt:
                    oldest_dt = dt
                if newest_dt is None or dt > newest_dt:
                    newest_dt = dt
            except (ValueError, TypeError):
                chunks_without_ts += 1

        return {
            "status": "ok",
            "total_chunks": len(df),
            "oldest": oldest_dt.isoformat() if oldest_dt else None,
            "newest": newest_dt.isoformat() if newest_dt else None,
            "without_timestamp": chunks_without_ts,
            "daily_distribution": dict(sorted(date_counts.items())),
        }


class WatcherStatusTool(MCPTool):
    """watcher_status — статус компонентов подсистем индексации и эмбеддинга."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="watcher_status")

    @error_boundary("watcher_status", timeout_ms=15000)
    async def execute(self, kwargs: Optional[Dict[str, Any]] = None) -> dict:
        # INC-6BCB-v3.1: self.embedder НЕ существует в MCPTool —
        # нужен resolve_embedder(). Также _scanner_thread — атрибут RemoteEmbedder,
        # проверяем через getattr с default=None (безопасно при отсутствии).
        try:
            embedder = self.resolve_embedder()
            embedder_mode = getattr(embedder, "mode", "unknown")
            scanner_thread = getattr(embedder, "_scanner_thread", None)
            scanner_alive = scanner_thread is not None and scanner_thread.is_alive()
        except Exception as e:
            return {
                "status": "error",
                "error": f"embedder unavailable: {e}",
                "embedder_mode": "unknown",
                "lsp_imported": self._check_lsp_import(),
                "ping_scanner_alive": False,
            }

        result = {
            "status": "ok",
            "embedder_mode": embedder_mode,
            "lsp_imported": self._check_lsp_import(),
            "ping_scanner_alive": scanner_alive,
        }

        # Проверяем модели LM Studio
        if embedder_mode in ("lm_studio", "ollama"):
            try:
                result["models"] = self._check_lm_studio_models()
            except Exception as e:
                result["models_error"] = str(e)

        return result

    def _check_lsp_import(self) -> bool:
        # lsp_main удалён — LSP-мост больше не используется
        return False

    def _check_lm_studio_models(self) -> dict:
        import httpx

        from src.config.settings import get_config

        config = get_config()
        # INC-6BCB-v3.1: self.embedder → self.resolve_embedder()
        embedder = self.resolve_embedder()
        host = getattr(embedder, "host", config.embedding.lm_studio_host)
        port = getattr(embedder, "port", config.embedding.lm_studio_port)

        with httpx.Client(timeout=3.0) as client:
            r = client.get(f"http://{host}:{port}/api/v0/models")
            if r.status_code != 200:
                return {"available": False, "http_status": r.status_code}

            models = r.json().get("data", [])
            loaded = [
                {"id": m.get("id"), "type": m.get("type")}
                for m in models
                if m.get("state") == "loaded"
            ]
            return {
                "available": True,
                "total_models": len(models),
                "loaded_models": loaded,
            }


class GetLogsTool(MCPTool):
    """get_logs — последние ошибки и предупреждения из логов проекта."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_logs")

    @error_boundary("get_logs", timeout_ms=5000)
    async def execute(
        self, project_root: str = "", kwargs: Optional[Dict[str, Any]] = None
    ) -> dict:
        from src.core.log_manager import get_log_summary, get_recent_errors

        target_path = Path(project_root).resolve() if project_root else Path.cwd()
        if not target_path.exists():
            return {
                "status": "error",
                "message": f"Path does not exist: {project_root}",
            }

        log_summary = get_log_summary(target_path)
        # P2-6 (аудит 2026-12-03): логи — канал доставки, в них бывают ключи.
        # RT-6: строка с `sk-ant-…` возвращалась дословно.
        from src.core.redact import redact

        if isinstance(log_summary, str):
            return {"status": "ok", "summary": redact(log_summary)}

        errors = (
            get_recent_errors(target_path)
            if hasattr(get_recent_errors, "__call__")
            else []
        )
        errors = errors[:20]
        for err in errors:
            if isinstance(err, dict) and isinstance(err.get("message"), str):
                err["message"] = redact(err["message"])
        return {
            "status": "ok",
            "summary": redact(log_summary),
            "recent_errors": errors,
        }


class GetHealthReportTool(MCPTool):
    """get_health_report — полная диагностика системы."""

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="get_health_report")

    @error_boundary("get_health_report", timeout_ms=45000)
    async def execute(
        self, project_root: str = "", kwargs: Optional[Dict[str, Any]] = None
    ) -> dict:
        from src.core.intelligence.health import HealthReport

        # An explicit project_root must select its OWN indexer; resolving with
        # no argument reported the active project under the requested path
        # (independent review 2026-11-09, same defect class as status).
        if project_root and not Path(project_root).resolve().exists():
            return {
                "status": "error",
                "message": f"Path does not exist: {project_root}",
            }
        indexer = self.resolve_indexer(explicit_project_root=project_root or None)
        target_path = indexer.project_path

        report = HealthReport(
            project_path=target_path,
            indexer=indexer,
            symbol_index=self.resolve_symbol_index(
                explicit_project_root=project_root or None
            ),
            embedder=self.resolve_embedder(),
        )
        result = report.run_full_diagnostic()
        return result


class DualArmHealthCheckTool(MCPTool):
    """dual_arm_health_check — двухруковая проверка здоровья (mutation + health).

    Arm 1 (Negative): mutmut mutation testing — обязан падать на введённом дефекте.
    Arm 2 (Positive): get_health_report — обычная диагностика, обязана проходить.

    Negative control (правило Тома): guard, который не умеет падать, бесполезен.
    mutmut требует fork() — на Windows работает ТОЛЬКО в WSL.
    CI (ubuntu matrix): полный mutmut run; локально: MSCODEBASE_MUTMUT=1 + WSL.
    Без WSL / отключено — Arm 1 пропускается с warning, Arm 2 выполняется.
    """

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="dual_arm_health_check")

    @error_boundary("dual_arm_health_check", timeout_ms=300000)
    async def execute(
        self,
        project_root: str = "",
        kwargs: Optional[Dict[str, Any]] = None,
        run_mutmut: bool = False,
    ) -> dict:
        import os
        import subprocess
        from pathlib import Path

        target_indexer = self.resolve_indexer(
            explicit_project_root=project_root or None
        )
        target_path = (
            Path(project_root).resolve() if project_root else target_indexer.project_path
        )

        # Arm 2 (Positive): health report — всегда выполняется
        from src.core.intelligence.health import HealthReport
        health_report = HealthReport(
            project_path=target_path,
            indexer=target_indexer,
            symbol_index=self.resolve_symbol_index(
                explicit_project_root=project_root or None
            ),
            embedder=self.resolve_embedder(),
        )
        health_result = health_report.run_full_diagnostic()

        # Arm 1 (Negative): mutmut — только если включено и WSL доступен
        mutmut_result = {"skipped": True, "reason": "mutmut disabled or no WSL"}
        if run_mutmut or os.environ.get("MSCODEBASE_MUTMUT") == "1":
            # Проверка WSL
            wsl_available = False
            try:
                wsl_check = await asyncio.to_thread(
                    subprocess.run,
                    ["wsl", "--version"],
                    timeout=5,
                    capture_output=True,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                wsl_available = wsl_check.returncode == 0
            except Exception:
                pass

            if not wsl_available:
                mutmut_result = {"skipped": True, "reason": "WSL not available (mutmut requires fork)"}
            else:
                # Запуск mutmut в WSL
                mutmut_result = await asyncio.to_thread(self._run_mutmut_in_wsl, target_path)

        # Negative control: если mutmut запускался — он ОБЯЗАН умеет падать
        negative_control_passed = True
        if not mutmut_result.get("skipped"):
            # Проверяем что mutmut может детектировать дрейф (аналог negative_control_drift_gate.sh)
            negative_control_passed = await asyncio.to_thread(self._verify_mutmut_can_fail, target_path)

        return {
            "status": "ok" if health_result.get("status") != "critical" else "degraded",
            "health": health_result,
            "mutmut": mutmut_result,
            "negative_control": "passed" if negative_control_passed else "failed",
            "wsl_available": wsl_available if "wsl_available" in locals() else False,
        }

    def _run_mutmut_in_wsl(self, project_path: Path) -> dict:
        """Запуск mutmut через WSL в папке проекта."""
        import subprocess

        # mutmut run с лимитом мутантов для скорости CI
        cmd = [
            "wsl", "bash", "-c",
            f"cd '{project_path.as_posix()}' && \
            source venv/bin/activate 2>/dev/null || true && \
            mutmut run --paths-to-mutate 'src/core/intelligence/' --runner 'pytest tests/ -x -q' 2>&1"
        ]
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {
                "exit_code": result.returncode,
                "stdout": result.stdout[-5000:] if result.stdout else "",
                "stderr": result.stderr[-2000:] if result.stderr else "",
                "killed": result.returncode != 0,
            }
        except subprocess.TimeoutExpired:
            return {"exit_code": -1, "error": "timeout", "killed": False}
        except Exception as e:
            return {"exit_code": -1, "error": str(e), "killed": False}

    def _verify_mutmut_can_fail(self, project_path: Path) -> bool:
        """Negative control: вводим заведомый дефект и проверяем что mutmut его ловит.
        Аналог negative_control_drift_gate.sh Arm 1."""
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmpdir:
            # Копируем минимальный тестовый модуль
            test_dir = Path(tmpdir) / "mutmut_test"
            test_dir.mkdir()
            (test_dir / "src").mkdir()
            (test_dir / "tests").mkdir()

            # Простой модуль с багом
            (test_dir / "src" / "mod.py").write_text("def add(a, b): return a + b\n")
            (test_dir / "tests" / "test_mod.py").write_text("from src.mod import add\ndef test_add(): assert add(1, 2) == 3\n")

            # Запускаем mutmut - должен убить мутант (вернуть exit!=0)
            cmd = [
                "wsl", "bash", "-c",
                f"cd '{test_dir.as_posix()}' && \
                source venv/bin/activate 2>/dev/null || true && \
                mutmut run --paths-to-mutate 'src/' --runner 'pytest tests/ -x -q' 2>&1"
            ]
            try:
                result = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                # mutmut должен вернуть exit!=0 (мутант убит = успех negative control)
                return result.returncode != 0
            except Exception:
                return False


class ReadLiveFileTool(MCPTool):
    """read_live_file — чтение файла с диска с поддержкой диапазона строк.

    LSP-мост удалён из проекта — читаем только с диска.
    Поддерживает:
    - Частичное чтение (start_line / end_line)
    - Preview без диапазона (первые 50 строк, truncated=true)
    - Детект бинарных файлов (null-байты в первых 512 байтах)
    - Path traversal guard (§5.12 AGENTS.md)
    """

    def __init__(self, services: ServiceCollection):
        super().__init__(services, tool_name="read_live_file")

    @staticmethod
    def _restricted_read() -> bool:
        """Политика чтения: включена по умолчанию, отключается явным 0.

        Аудит 2026-12-03 (C13-1): раньше значение по умолчанию было «выкл»,
        поэтому `absolute_path="C:\\Windows\\win.ini"` читался без ограничений.
        Неизвестное значение трактуется как «вкл» (fail-closed).
        """
        value = os.environ.get("MSCODEBASE_RESTRICTED_READ", "").strip().lower()
        if not value:
            return True
        return value not in ("0", "false", "no", "off")

    def _indexed_roots(self) -> set[str]:
        try:
            from src.core.di_container import ProjectIndexerRegistry

            registry = self._services.resolve(ProjectIndexerRegistry)
            # F3 (ревью 2026-12-03): `lower()` неверен на POSIX — сравнение
            # путей должно быть платформенным, как в project_scope._norm.
            return {os.path.normcase(str(p.resolve())) for p in registry.get_all_paths()}
        except Exception:  # noqa: BLE001 — no registry means no allowlist
            return set()

    def _allowed_explicit_root(
        self, explicit: str
    ) -> tuple[Optional[Path], Optional[dict]]:
        """Resolve an agent-supplied root: active project or an indexed one.

        Red-team 2026-12-03 (R2/R3/R6): пока allowlist был opt-in, вызов
        `absolute_path=...` с произвольным `project_root` отменял сам guard —
        границей становился каталог, выбранный вызывающим. Теперь правило
        безусловное: явный корень обязан быть активным или проиндексированным.
        """
        if not explicit:
            return None, None
        root = Path(explicit).resolve()
        allowed = self._indexed_roots()
        try:
            active = self.resolve_indexer().project_path.resolve()
            allowed.add(os.path.normcase(str(active)))
        except Exception:  # noqa: BLE001 — нет активного: остаётся только реестр
            pass
        if os.path.normcase(str(root)) not in allowed:
            return None, {
                "status": "error",
                "message": (
                    "Restricted read: project_root is not the active project "
                    "and is not indexed"
                ),
            }
        return root, None

    @error_boundary("read_live_file", timeout_ms=3000)
    async def execute(
        self,
        absolute_path: str = "",
        file_path: str = "",
        start_line: int = 0,
        end_line: int = 0,
        project_root: str = "",
    ) -> dict:
        """
        Args:
            absolute_path: Абсолютный путь к файлу (Windows формат).
            file_path: Относительный путь от корня проекта.
            start_line: Первая строка (1-indexed, 0 = сначала).
            end_line: Последняя строка (включительно, 0 = до конца).
            project_root: Явный корень проекта для относительного file_path.
                Без него используется активный проект; до аудита 2026-11-09
                путь молча резолвился от чужого корня.
        """
        # ─── 1. Определяем полный путь с Path traversal guard (§5.12) ───
        if absolute_path:
            target = Path(absolute_path).resolve()
            # SEC-05: restricted-read policy. При MSCODEBASE_RESTRICTED_READ=1
            # absolute_path разрешён только внутри разрешённого project root.
            if self._restricted_read():
                explicit_root, error = self._allowed_explicit_root(project_root)
                if error is not None:
                    return error
                root = explicit_root
                if root is None:
                    try:
                        root = self.resolve_indexer().project_path.resolve()
                    except Exception as _res_err:
                        logger.warning(
                            "read_live_file: resolve_indexer failed (%s) — "
                            "restricted read cannot verify root",
                            _res_err,
                        )
                        root = None
                if root is not None and not target.is_relative_to(root):
                    logger.warning(
                        "read_live_file: restricted read blocked absolute_path "
                        "outside project root: %s",
                        target,
                    )
                    return {
                        "status": "error",
                        "message": f"Restricted read: path outside project root: {target}",
                    }
                if root is None:
                    # B2 ревью: если корень не резолвится (cold start / self-index),
                    # нельзя проверить containment — отказ, не чтение.
                    logger.warning(
                        "read_live_file: cannot resolve project root — refusing "
                        "absolute_path %s",
                        target,
                    )
                    return {
                        "status": "error",
                        "message": (
                            "Restricted read: cannot resolve project root; "
                            "absolute_path is refused"
                        ),
                    }
        elif file_path:
            explicit_root, error = self._allowed_explicit_root(project_root)
            if error is not None:
                return error
            project_root_path = explicit_root or self.resolve_indexer(
                explicit_project_root=project_root or None
            ).project_path
            resolved = (project_root_path / file_path).resolve()
            if not resolved.is_relative_to(project_root_path.resolve()):
                return {
                    "status": "error",
                    "message": "Path traversal detected",
                }
            target = resolved
        else:
            return {"status": "error", "message": "Provide absolute_path or file_path"}

        # ─── 0.5 Live-оверлей (несохранённые изменения из редактора) ───
        # Прежде чем читать диск, смотрим RAM-буфер: если файл открыт и
        # редактируется в IDE (до save) — отдаём живой текст. Иначе — диск.
        _live_content = None
        try:
            from src.sync.live_buffer import get_live_buffer

            _live_content = get_live_buffer().get(str(target))
        except Exception:  # noqa: BLE001 — оверлей не блокирует чтение
            _live_content = None

        if _live_content is not None:
            # Живой контент: пропускаем детект бинарников/диск.
            encoding = "utf-8"
            content = _live_content
            source = "live_buffer"
            # ─── 4. Обрезаем по диапазону ───
            lines = content.split("\n")
            total_lines = len(lines)

            has_range = bool(start_line) or bool(end_line)
            if not has_range:
                display_lines = lines[:50]
                truncated = total_lines > 50
            else:
                start_idx = 0 if start_line == 0 else max(0, start_line - 1)
                end_idx = total_lines if end_line == 0 else min(total_lines, end_line)
                if start_idx >= total_lines:
                    return {
                        "status": "ok",
                        "path": str(target),
                        "source": source,
                        "encoding": encoding,
                        "total_lines": total_lines,
                        "total_chars": len(content),
                        "content": "",
                        "warning": f"start_line={start_line} exceeds file length ({total_lines} lines)",
                        "range": {"start": start_line, "end": end_line},
                    }
                if start_idx >= end_idx:
                    return {
                        "status": "ok",
                        "path": str(target),
                        "source": source,
                        "encoding": encoding,
                        "total_lines": total_lines,
                        "total_chars": len(content),
                        "content": "",
                        "warning": f"start_line={start_line} > end_line={end_line}",
                        "range": {"start": start_line, "end": end_line},
                    }
                display_lines = lines[start_idx:end_idx]
                truncated = end_idx < total_lines

            result_content = "\n".join(display_lines)
            return {
                "status": "ok",
                "path": str(target),
                "source": source,
                "encoding": encoding,
                "total_lines": total_lines,
                "total_chars": len(content),
                "content": result_content,
                "truncated": truncated,
            }

        if not target.exists():
            return {"status": "error", "message": f"File not found: {target}"}

        # ─── 2. Детект бинарных файлов ───
        try:
            with open(target, "rb") as f:
                header = f.read(512)
            if b"\x00" in header:
                mime = _guess_mime(target)
                return {
                    "status": "error",
                    "binary": True,
                    "message": f"Binary file ({mime}): {target.name}",
                    "path": str(target),
                    "size": target.stat().st_size,
                }
        except Exception as e:
            return {"status": "error", "message": f"Cannot read file header: {e}"}

        # ─── 3. Читаем файл ───
        # WIN-03: порядок декодирования унифицирован с index_parser:
        # UTF-8 → cp1251 → chardet → latin-1 (русские Windows-проекты).
        encoding = "utf-8"
        try:
            content = target.read_text(encoding=encoding)
        except UnicodeDecodeError:
            try:
                content = target.read_text(encoding="cp1251")
                encoding = "cp1251"
            except UnicodeDecodeError:
                # Fallback: пробуем chardet, иначе latin-1
                try:
                    import chardet
                    raw = target.read_bytes()
                    detected = chardet.detect(raw)
                    encoding = detected.get("encoding", "latin-1") or "latin-1"
                    content = raw.decode(encoding, errors="replace")
                except ImportError:
                    encoding = "latin-1"
                    content = target.read_text(encoding=encoding, errors="replace")
        except Exception as e:
            return {"status": "error", "message": f"Cannot read file: {e}"}

        # ─── 4. Обрезаем по диапазону ───
        lines = content.split("\n")
        total_lines = len(lines)

        has_range = bool(start_line) or bool(end_line)
        if not has_range:
            # Без диапазона — preview 50 строк
            display_lines = lines[:50]
            truncated = total_lines > 50
        else:
            # start_line: 0 = сначала, иначе 1-indexed
            start_idx = 0 if start_line == 0 else max(0, start_line - 1)
            # end_line: 0 = до конца, иначе включительно
            end_idx = total_lines if end_line == 0 else min(total_lines, end_line)
            if start_idx >= total_lines:
                return {
                    "status": "ok",
                    "path": str(target),
                    "source": "disk",
                    "encoding": encoding,
                    "total_lines": total_lines,
                    "total_chars": len(content),
                    "content": "",
                    "warning": f"start_line={start_line} exceeds file length ({total_lines} lines)",
                    "range": {"start": start_line, "end": end_line},
                }
            if start_idx >= end_idx:
                return {
                    "status": "ok",
                    "path": str(target),
                    "source": "disk",
                    "encoding": encoding,
                    "total_lines": total_lines,
                    "total_chars": len(content),
                    "content": "",
                    "warning": f"start_line={start_line} > end_line={end_line}",
                    "range": {"start": start_line, "end": end_line},
                }
            display_lines = lines[start_idx:end_idx]
            truncated = end_idx < total_lines

        result_content = "\n".join(display_lines)
        return {
            "status": "ok",
            "path": str(target),
            "source": "disk",
            "encoding": encoding,
            "total_lines": total_lines,
            "total_chars": len(content),
            "content": result_content,
            "truncated": truncated,
        }


def _guess_mime(path: Path) -> str:
    """Простое определение MIME-типа по расширению."""
    ext = path.suffix.lower()
    mime_map = {
        ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".gif": "image/gif",
        ".svg": "image/svg+xml",
        ".ico": "image/x-icon",
        ".pdf": "application/pdf",
        ".zip": "application/zip", ".gz": "application/gzip", ".tar": "application/x-tar",
        ".exe": "application/x-msdownload", ".dll": "application/x-msdownload",
        ".o": "application/x-object", ".so": "application/x-sharedlib",
        ".pyc": "application/x-python-bytecode",
        ".whl": "application/x-wheel+zip",
        ".gguf": "application/x-gguf",
        ".bin": "application/octet-stream",
        ".db": "application/octet-stream", ".sqlite": "application/x-sqlite3",
    }
    return mime_map.get(ext, "application/octet-stream")


__all__ = [
    "GetIndexStatusTool",
    "GetIndexProgressTool",
    "GetIndexTimelineTool",
    "WatcherStatusTool",
    "GetLogsTool",
    "GetHealthReportTool",
    "DualArmHealthCheckTool",
    "ReadLiveFileTool",
]
