"""
Semantic Commit Memory — хранение и анализ истории изменений кода.

Связывает:
- git commits с изменёнными файлами
- файлы с символами
- символы с бизнес-контекстом

Позволяет отвечать на вопросы:
- "Почему изменилась эта- "Какие файлы обычно меняются вместе?"
- "Какие баги были связаны с этим модулем?"
"""

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

__all__ = [
    "CommitMemory",
]
logger = logging.getLogger("commit_memory")

# Git-hook окружение (git commit экспортирует GIT_DIR/GIT_INDEX_FILE/GIT_AUTHOR_*
# и др. в hook-процессы) ломает вложенные git-команды: они начинают оперировать
# НЕ тем репозиторием, на который указывает cwd. Санируем env для git-субпроцессов.
_CLEAN_GIT_ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}

# Один класс для всех стоков: хеш из `.git/logs/HEAD` — недоверенный вход.
# 40 hex — SHA-1, 64 — репозитории `--object-format=sha256`.
_SHA_RE = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class CommitMemory:
    """Семантическая память коммитов."""

    def __init__(self, project_path: Path, cache_dir: Optional[Path] = None):
        # Fix Windows path issue with /d/ style paths
        resolved = project_path.resolve()
        resolved_str = str(resolved)
        # Check for D:\d\ pattern (wrong from /d/ path)
        if (
            len(resolved_str) > 4
            and resolved_str[2] == "\\"
            and resolved_str[3] == "d"
            and resolved_str[4] == "\\"
        ):
            # D:\d\... -> D:\...
            resolved = Path(resolved_str[:2] + resolved_str[4:])
        self.project_path = resolved
        # Задача 4/5: кэш коммитов — в системной папке, не в проекте.
        from src.core.artifact_paths import get_commit_memory_dir

        self.cache_dir = cache_dir or get_commit_memory_dir(self.project_path)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._cache_file = self.cache_dir / "commits.json"
        self._commits: List[Dict] = []
        # hash -> файлы коммита (один batch-вызов git log вместо N diff-tree)
        self._files_cache: Dict[str, List[str]] = {}
        self._load_cache()

    def _load_cache(self):
        """Загрузка кэша коммитов."""
        if self._cache_file.exists():
            try:
                with open(self._cache_file, "r", encoding="utf-8") as f:
                    self._commits = json.load(f)
            except Exception as e:
                logger.warning(f"Failed to load commit cache: {e}")
                self._commits = []

    def _save_cache(self):
        """Сохранение кэша коммитов."""
        try:
            with open(self._cache_file, "w", encoding="utf-8") as f:
                json.dump(self._commits, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Failed to save commit cache: {e}")

    def _git_dirs(self) -> tuple[Path, Path]:
        """(admin_dir, common_dir) — с учётом linked worktree.

        В worktree `.git` — файл `gitdir: <main>/.git/worktrees/<name>`;
        в admin-каталоге есть `HEAD`/`logs`, но объектов там нет: они в
        common-каталоге, на который указывает `commondir` (`../..`).
        Ревью 2026-12-03: без `commondir` история worktree пустая.
        """
        git_dir = self.project_path / ".git"
        if git_dir.is_file():
            try:
                content = git_dir.read_text("utf-8", errors="replace").strip()
            except OSError:
                return git_dir, git_dir
            if content.startswith("gitdir:"):
                git_dir_orig = git_dir
                target = Path(content.split(":", 1)[1].strip())
                # Red-team: абсолютный UNC `gitdir:` уводил чтение в сеть (SMB).
                # Локальные linked worktree остаются разрешёнными.
                if str(target).startswith(("\\\\", "//")) and os.name == "nt":
                    logger.warning(f"commit_memory: UNC gitdir ignored: {target}")
                    return git_dir, git_dir
                git_dir = (
                    (target if target.is_absolute()
                     else (self.project_path / target)).resolve()
                )
                # Red-team 2026-12-03 (M4): проверка выше смотрит на сырой токен,
                # `resolve()` идёт по reparse point — junction может увести в UNC.
                if os.name == "nt" and str(git_dir).startswith(("\\\\", "//")):
                    logger.warning(f"commit_memory: UNC gitdir after resolve ignored: {git_dir}")
                    return git_dir_orig, git_dir_orig
        common = git_dir
        commondir = git_dir / "commondir"
        if commondir.is_file():
            try:
                rel = commondir.read_text("utf-8", errors="replace").strip()
            except OSError:
                rel = ""
            if rel:
                # Red-team 2026-12-03: тот же UNC-sink, что и у `gitdir:` —
                # сетевой commondir не должен уводить чтение в SMB.
                if os.name == "nt" and rel.startswith(("\\\\", "//")):
                    logger.warning(f"commit_memory: UNC commondir ignored: {rel}")
                else:
                    common = (git_dir / rel).resolve()
                    if os.name == "nt" and str(common).startswith(("\\\\", "//")):
                        logger.warning(
                            f"commit_memory: UNC commondir after resolve ignored: {common}"
                        )
                        common = git_dir
        return git_dir, common

    def _reflog_path(self) -> Path:
        admin, common = self._git_dirs()
        for base in (admin, common):
            candidate = base / "logs" / "HEAD"
            if candidate.is_file():
                return candidate
        return admin / "logs" / "HEAD"

    def current_head(self) -> str:
        """Текущий HEAD из reflog (последняя строка с ненулевым new-hash)."""
        reflog = self._reflog_path()
        try:
            lines = reflog.read_text("utf-8", errors="replace").strip().splitlines()
        except OSError:
            return ""
        for line in reversed(lines):
            parts = line.split(" ", 2)
            if len(parts) >= 2:
                head = parts[1].strip()
                # Red-team 2026-12-03 (N1): reflog — недоверенный вход; публичный
                # метод не должен отдавать токен, который не пройдёт гейт ниже.
                if _SHA_RE.fullmatch(head) and head.count("0") != len(head):
                    return head
        return ""

    def ensure_fresh(self, limit: int = 200) -> None:
        """Перечитывает историю, если кеш отстал от HEAD (P-103).

        Throttle (red-team 2026-12-03): в клонированном/gc-репозитории объекты
        packed, `fetch_commits` не находит loose-объектов и возвращает [] —
        `is_stale()` остаётся True навсегда, и без паузы каждый потребитель
        запускал бы `git log`. Перечитываем не чаще раза в 60 с.
        """
        now = time.time()
        if now - getattr(self, "_last_fetch_attempt", 0.0) < 60.0:
            return
        if not self.is_stale():
            return
        self._last_fetch_attempt = now
        try:
            self.fetch_commits(limit=max(int(limit), 200))
        finally:
            # Успешное обновление снимает троттлинг: следующий новый коммит
            # должен быть виден сразу. Пауза остаётся только для случая,
            # когда перечитывание не помогло (packed/переписанный reflog).
            if not self.is_stale():
                self._last_fetch_attempt = 0.0

    def is_stale(self) -> bool:
        """Кеш отстал от HEAD? (P1-4: раньше кеш не сверялся вовсе).

        Не смогли прочитать HEAD — считаем кеш УСТАРЕВШИМ (fail-closed):
        без reflog свежесть недоказуема, а старая выдача хуже пустой.
        """
        if not self._commits:
            return True
        head = self.current_head()
        if not head:
            # Red-team 2026-12-03: без reflog нельзя доказать свежесть —
            # fail-closed (раньше кеш считался вечно свежим).
            return True
        # fetch_commits складывает от старых к новым (контракт тестов) —
        # свежий коммит это последний элемент.
        return self._commits[-1].get("hash") != head

    def _load_commit_files_bulk(self, limit: int) -> None:
        """Один `git log --name-only` вместо `diff-tree` на каждый коммит.

        Windows-правило проекта: Popen + communicate(timeout), без
        `capture_output=True` (последний вешает пайп в фоновом потоке).
        Ошибки не критичны — остаётся per-commit fallback.
        """
        import subprocess

        self._files_cache = {}
        proc = None
        try:
            proc = subprocess.Popen(
                ["git", "log", f"-n{max(1, limit)}", "--name-only", "-z",
                 "--pretty=format:%H%x00"],
                cwd=str(self.project_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_CLEAN_GIT_ENV,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout, _ = proc.communicate(timeout=20)
        except Exception as exc:  # noqa: BLE001 — fallback ниже
            logger.debug(f"bulk git log failed: {exc}")
            # Ревью 2026-12-03: таймаут не должен оставлять живой `git log`.
            if proc is not None:
                try:
                    proc.kill()
                    proc.communicate()
                except Exception:  # noqa: BLE001
                    pass
            return

        # Red-team 2026-12-03 (M1): прежний `@@<hash>`-sentinel подделывался
        # файлом с таким именем. Формат `-z`: `<hash>\0`, первое имя `\n<name>\0`,
        # остальные `<name>\0`, запись закрывается пустым токеном. NUL в имени
        # невозможен, а `\n`-префикс отличает первый файл от заголовка.
        current: str | None = None
        files: List[str] = []
        for token in (stdout or "").split("\x00"):
            if token == "":
                if current is not None:
                    self._files_cache[current] = files
                current, files = None, []
            elif current is None:
                current = token if _SHA_RE.fullmatch(token) else None
                files = []
            else:
                # git префиксует `\n` только ПЕРВОЕ имя коммита; у остальных
                # ведущий newline — часть имени файла (ревью 2026-12-03).
                files.append(
                    token[1:] if (not files and token.startswith("\n")) else token
                )
        if current:
            # Пустой список тоже важен: merge/без-файловые коммиты иначе уходят
            # в per-commit fallback, который в сервере висит (замер 2026-11-17).
            self._files_cache[current] = files

    def _get_commit_files(self, commit_hash: str) -> List[str]:
        """Файлы коммита через `git diff-tree` (Popen + communicate).

        `capture_output=True` здесь вешает пайп, когда сервер работает поверх
        stdio-транспорта (AGENTS.md §6): именно этот fallback подвешивал
        `get_bug_correlation` на холодном кэше (замер 2026-11-17).
        """
        import subprocess

        proc = None
        try:
            proc = subprocess.Popen(
                ["git", "diff-tree", "--no-commit-id", "--name-only", "--root", "-r",
                 commit_hash, "--"],
                cwd=str(self.project_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=_CLEAN_GIT_ENV,  # не наследуем GIT_* от hook-окружения
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            stdout, _ = proc.communicate(timeout=5)
            return (stdout or "").strip().split("\n") if (stdout or "").strip() else []
        except Exception:
            if proc is not None:
                try:
                    proc.kill()
                    proc.communicate()
                except Exception:  # noqa: BLE001
                    pass
            return []

    def fetch_commits(self, limit: int = 100) -> List[Dict]:
        """Получает историю коммитов из .git/logs/HEAD (без subprocess).

        Args:
            limit: Максимальное количество коммитов

        Returns:
            Список коммитов с метаданными
        """
        import zlib

        admin, common = self._git_dirs()
        reflog_path = self._reflog_path()
        if not reflog_path.exists():
            logger.warning(f"git reflog not found: {reflog_path}")
            # Ревью 2026-12-03 (F1): нельзя оставлять старый кэш в памяти —
            # is_stale()=True, а канал рендерил _commits и отдавал старую верхушку.
            self._commits = []
            return []

        try:
            reflog_raw = reflog_path.read_text('utf-8', errors='replace')
        except Exception as e:
            logger.error(f"Failed to read reflog: {e}")
            self._commits = []  # F1: не отдавать старый кэш при нечитаемом reflog
            return []

        lines = reflog_raw.strip().split('\n')
        # Последние limit строк (новые коммиты в конце)
        recent = lines[-limit:] if len(lines) > limit else lines

        self._load_commit_files_bulk(limit)

        # Red-team 2026-12-03 (M3): дедуп ДО работы. Reflog может повторять один
        # хеш (reset/checkout); раньше на каждое повторение шёл `diff-tree`
        # (timeout=5), хотя в результат попадает только последнее вхождение.
        last_seen: dict[str, int] = {}
        for idx, raw_line in enumerate(recent):
            parts = raw_line.split(' ', 2)
            if len(parts) >= 2:
                token = parts[1].strip()
                if _SHA_RE.fullmatch(token):
                    last_seen[token] = idx

        commits = []
        packed_meta: dict[str, dict] = {}
        packed_attempted = {"done": False}

        def _packed(h: str) -> dict | None:
            """Метаданные из packfile (клон/`git gc`): loose-объекта нет.

            Red-team 2026-12-03 (E2): без этого история клонированного репо
            пустая, а is_stale() — вечно True. Ровно ОДИН `git log` на вызов —
            в том числе когда он падает или ничего не печатает (ревью: иначе
            failure-path плодил процессы на каждый хеш).
            """
            if not packed_attempted["done"]:
                packed_attempted["done"] = True
                import subprocess

                proc = None
                try:
                    # Windows-правило проекта: Popen + communicate(timeout),
                    # без `capture_output=True` (пайп вешает фоновый поток) и
                    # с `_CLEAN_GIT_ENV`, иначе git-hook-окружение уводит git
                    # в другой репозиторий (ревью 2026-12-03).
                    proc = subprocess.Popen(
                        ["git", "-C", str(self.project_path), "log", "--no-color",
                         f"-n{max(int(limit), 100)}",
                         "--format=%H%x00%an%x00%at%x00%s"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=_CLEAN_GIT_ENV,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    stdout, _ = proc.communicate(timeout=30)
                    for row in (stdout or "").splitlines():
                        cols = row.split("\x00")
                        if len(cols) >= 4:
                            packed_meta[cols[0]] = {
                                "author": cols[1], "date": cols[2], "message": cols[3],
                            }
                except Exception as exc:  # noqa: BLE001 — fallback не обязателен
                    logger.debug(f"commit_memory: git log fallback failed: {exc}")
                    if proc is not None:
                        try:
                            proc.kill()
                            proc.communicate()
                        except Exception:  # noqa: BLE001
                            pass
            return packed_meta.get(h)

        for idx, line in enumerate(recent):
            if not line.strip():
                continue
            parts = line.split(' ', 2)
            if len(parts) < 2:
                continue
            new_hash = parts[1].strip()
            # Пропускаем нулевые хеши (merge, initial)
            if len(new_hash) < 10 or new_hash.count('0') == len(new_hash):
                continue
            # Ревью 2026-12-03: reflog — файл из чужого репозитория. Строгий
            # SHA обязателен: иначе `objects/../` читает вне objects, а
            # `--output=...` становится опцией git (argv без `--`).
            # 64 hex — репозитории `--object-format=sha256`.
            if not _SHA_RE.fullmatch(new_hash):
                logger.warning(
                    f"commit_memory: invalid reflog hash skipped: {new_hash[:24]!r}"
                )
                continue

            # Дубликат (reset/checkout): в результат попадает только последнее
            # вхождение, поэтому работу для ранних не делаем (M3, red-team).
            if last_seen.get(new_hash) != idx:
                continue

            # Дедуп — ПОСЛЕ цикла, по последнему вхождению (HEAD может вернуться
            # на старый коммит: `git checkout`/`reset --hard`). Ранний `continue`
            # по `seen_hashes` отбрасывал новый HEAD как «дубль» (ревью #5).

            # Парсим reflog: "old_hash new_hash committer <timestamp> tz\tmessage"
            rest = parts[2] if len(parts) > 2 else ''
            reflog_msg = rest.split('\t', 1)[-1] if '\t' in rest else ''

            # Читаем объект коммита из common-каталога (worktree-safe)
            obj_path = common / 'objects' / new_hash[:2] / new_hash[2:]
            if not obj_path.exists():
                meta = _packed(new_hash)
                if meta is None:
                    continue
                commits.append({
                    "hash": new_hash,
                    "author": meta["author"] or "unknown",
                    "email": "",
                    "date": meta["date"],
                    "message": meta["message"],
                    "body": "",
                    "files": self._files_cache.get(new_hash, []),
                })
                if len(commits) >= limit:
                    break
                continue

            try:
                compressed = obj_path.read_bytes()
                raw = zlib.decompress(compressed)

                # Парсим commit объект: "commit <size>\0<content>"
                if b'\x00' in raw:
                    content = raw.split(b'\x00', 1)[1]
                else:
                    content = raw.split(b'\n', 1)[1] if b'\n' in raw else raw

                # Извлекаем заголовки (до двойного \n\n)
                header_end = content.find(b'\n\n')
                msg_raw = content[header_end + 2:].decode('utf-8', 'replace') if header_end != -1 else ''
                msg_lines = msg_raw.strip().split('\n')
                subject = msg_lines[0] if msg_lines else reflog_msg
                body = '\n'.join(msg_lines[1:]) if len(msg_lines) > 1 else ''

                # Парсим заголовки: tree, parent, author, committer
                header_part = content[:header_end].decode('utf-8', 'replace') if header_end != -1 else ''
                author = ''
                email = ''
                date_str = ''
                for hdr_line in header_part.split('\n'):
                    if hdr_line.startswith('author '):
                        # "author Name <email> timestamp timezone"
                        hdr = hdr_line[7:]
                        if '<' in hdr:
                            author = hdr.split('<')[0].strip()
                            email_part = hdr.split('<')[1].split('>')[0]
                            email = email_part
                            ts_part = hdr.split('>')[-1].strip().split()
                            if ts_part:
                                date_str = ts_part[0]

                # Файлы коммита: из batch-кэша, иначе точечный diff-tree.
                files = self._files_cache.get(new_hash)
                if files is None:
                    files = self._get_commit_files(new_hash)

                commit = {
                    "hash": new_hash,
                    "author": author or 'unknown',
                    "email": email or '',
                    "date": date_str or '',
                    "message": subject,
                    "body": body[:200] if body else '',
                    "files": files,
                }
                commits.append(commit)
            except Exception:
                continue

            if len(commits) >= limit:
                break

        # HEAD может указывать на старый коммит (`git checkout`/`reset --hard`):
        # при дедупе сохраняем ПОСЛЕДНЕЕ вхождение, иначе _commits[-1] != HEAD,
        # канал показывает старую верхушку, а is_stale() — вечно True (ревью #5).
        last_index = {c["hash"]: i for i, c in enumerate(commits)}
        commits = [c for i, c in enumerate(commits) if last_index[c["hash"]] == i]

        self._commits = commits
        self._save_cache()

        return commits

    def compute_co_change_matrix(
        self, min_co_changes: int = 3
    ) -> Dict[str, Dict[str, float]]:
        """Вычисляет матрицу совместных изменений (co-change coupling).

        Формула: coupling(A, B) = co_changes(A, B) / max(changes(A), changes(B))

        Args:
            min_co_changes: минимальное число совместных изменений для включения

        Returns:
            {file_a: {file_b: coupling_strength, ...}, ...}
            Только файлы с coupling >= 0.3 и >= min_co_changes.
        """
        self.ensure_fresh()
        if not self._commits:
            return {}

        # Считаем частоту изменений каждого файла
        file_changes: Dict[str, int] = {}
        # Считаем совместные изменения пар файлов
        co_changes: Dict[str, Dict[str, int]] = {}

        for commit in self._commits:
            files = commit.get("files", [])
            for f in files:
                file_changes[f] = file_changes.get(f, 0) + 1
            for i, f1 in enumerate(files):
                for f2 in files[i + 1 :]:
                    if f1 not in co_changes:
                        co_changes[f1] = {}
                    co_changes[f1][f2] = co_changes[f1].get(f2, 0) + 1
                    if f2 not in co_changes:
                        co_changes[f2] = {}
                    co_changes[f2][f1] = co_changes[f2].get(f1, 0) + 1

        # Вычисляем coupling strength
        matrix: Dict[str, Dict[str, float]] = {}
        for f1, partners in co_changes.items():
            for f2, count in partners.items():
                if count >= min_co_changes:
                    coupling = count / max(
                        file_changes.get(f1, 1), file_changes.get(f2, 1)
                    )
                    if coupling >= 0.3:
                        if f1 not in matrix:
                            matrix[f1] = {}
                        matrix[f1][f2] = round(coupling, 3)

        return matrix

    def get_commits_for_file(self, file_path: str) -> List[Dict]:
        """Находит все коммиты изменившие конкретный файл.

        Args:
            file_path: Относительный путь к файлу

        Returns:
            Список коммитов
        """
        self.ensure_fresh()

        # Fallback: если files пуст (новая реализация без subprocess) —
        # ищем по упоминанию файла в сообщении или теле коммита
        def _matches(c: dict) -> bool:
            if file_path in c.get("files", []):
                return True
            # Fallback: поиск в message + body
            fp_lower = file_path.lower()
            msg = (c.get("message", "") + " " + c.get("body", "")).lower()
            return fp_lower in msg
        return [c for c in self._commits if _matches(c)]

    def get_commits_for_symbol(
        self, symbol_name: str, file_path: str = ""
    ) -> List[Dict]:
        """Находит коммиты связанные с символом.

        Ищет по:
        1. Упоминанию символа в сообщении коммита
        2. Изменению файла содержащего символ

        Args:
            symbol_name: Имя символа
            file_path: Файл где символ определён

        Returns:
            Список коммитов
        """
        self.ensure_fresh()

        results = []
        for commit in self._commits:
            # Проверяем упоминание в сообщении
            if symbol_name.lower() in commit.get("message", "").lower():
                results.append(commit)
                continue

            # Проверяем изменение файла
            if file_path and file_path in commit.get("files", []):
                results.append(commit)

        return results

    def get_cochange_frequency(self) -> Dict[str, int]:
        """Анализирует какие файлы часто меняются вместе.

        Returns:
            {file_pair: frequency}
        """
        self.ensure_fresh()

        cochange = {}

        for commit in self._commits:
            files = commit.get("files", [])
            # Для каждой пары файлов в коммите
            for i, f1 in enumerate(files):
                for f2 in files[i + 1 :]:
                    pair = tuple(sorted([f1, f2]))
                    key = f"{pair[0]}|{pair[1]}"
                    cochange[key] = cochange.get(key, 0) + 1

        return dict(sorted(cochange.items(), key=lambda x: x[1], reverse=True))

    def get_file_stability(self, file_path: str) -> Dict:
        """Анализирует "стабильность" файла.

        Стабильный файл — редко меняется.
        Нестабильный — часто меняется (возможные проблемы).

        Args:
            file_path: Путь к файлу

        Returns:
            Метрики стабильности
        """
        commits = self.get_commits_for_file(file_path)

        if not commits:
            return {
                "file": file_path,
                "change_count": 0,
                "first_change": None,
                "last_change": None,
                "stability": "unknown",
            }

        dates = [c.get("date", "") for c in commits if c.get("date")]
        dates.sort()

        return {
            "file": file_path,
            "change_count": len(commits),
            "first_change": dates[0] if dates else None,
            "last_change": dates[-1] if dates else None,
            "stability": "stable" if len(commits) < 5 else "unstable",
        }

    def get_commit_summary(self, commit_hash: str) -> Optional[Dict]:
        """Получает информацию о конкретном коммите.

        Args:
            commit_hash: Хэш коммита

        Returns:
            Информация о коммите
        """
        self.ensure_fresh()

        for commit in self._commits:
            if commit.get("hash", "").startswith(commit_hash):
                return commit

        return None

    def search_commits(self, query: str) -> List[Dict]:
        """Поиск коммитов по сообщению.

        Args:
            query: Поисковый запрос

        Returns:
            Список подходящих коммитов
        """
        self.ensure_fresh()

        query_lower = query.lower()
        results = []

        for commit in self._commits:
            message = commit.get("message", "").lower()
            if query_lower in message:
                results.append(commit)

        return results

    def find_similar_bugs(self, error_message: str, max_results: int = 5) -> List[Dict]:
        """Находит похожие баги из истории коммитов.

        Ищет по ключевым словам из error_message в коммитах с fix/bug/hotfix.

        Args:
            error_message: Описание ошибки или исключения
            max_results: Максимум результатов

        Returns:
            Список похожих баг-фиксов с контекстом
        """
        self.ensure_fresh()

        # Извлекаем ключевые слова из ошибки
        keywords = self._extract_keywords(error_message)

        # Ищем только в баг-фиксах
        bug_keywords = ["fix", "bug", "hotfix", "resolve", "error", "crash", "issue"]
        bug_commits = [
            c
            for c in self._commits
            if any(bk in c.get("message", "").lower() for bk in bug_keywords)
        ]

        # Скоринг по совпадению ключевых слов
        scored = []
        for commit in bug_commits:
            message = commit.get("message", "").lower()
            score = sum(1 for kw in keywords if kw in message)
            if score > 0:
                scored.append((score, commit))

        # Сортируем по score
        scored.sort(key=lambda x: x[0], reverse=True)

        results = []
        for score, commit in scored[:max_results]:
            results.append(
                {
                    "hash": commit.get("hash", "")[:8],
                    "message": commit.get("message", ""),
                    "date": commit.get("date", ""),
                    "files": commit.get("files", []),
                    "relevance_score": score,
                }
            )

        return results

    def _extract_keywords(self, text: str) -> List[str]:
        """Извлекает ключевые слова из текста ошибки."""
        # Убираем общие слова
        stop_words = {
            "the",
            "a",
            "an",
            "is",
            "are",
            "was",
            "were",
            "be",
            "been",
            "have",
            "has",
            "had",
            "do",
            "does",
            "did",
            "will",
            "would",
            "could",
            "should",
            "may",
            "might",
            "can",
            "cannot",
            "in",
            "on",
            "at",
            "to",
            "for",
            "of",
            "with",
            "by",
            "from",
            "and",
            "or",
            "but",
            "not",
            "no",
            "if",
            "then",
            "else",
            "this",
            "that",
            "it",
            "its",
            "my",
            "your",
            "our",
        }

        # Разбиваем на слова, фильтруем
        words = text.lower().split()
        keywords = [
            w.strip(".,;:()[]{}")
            for w in words
            if w.strip(".,;:()[]{}") not in stop_words
            and len(w.strip(".,;:()[]{}")) > 2
        ]

        return keywords[:10]  # Топ-10 ключевых слов

    def get_hotspots(self, min_changes: int = 5) -> List[Dict]:
        """Находит 'горячие точки' — файлы с частыми изменениями.

        Args:
            min_changes: Минимум изменений для включения

        Returns:
            Список файлов с метриками изменений
        """
        self.ensure_fresh()

        # Считаем изменения по файлам
        file_changes: Dict[str, Dict] = {}

        for commit in self._commits:
            message = commit.get("message", "").lower()
            is_bugfix = any(bk in message for bk in ["fix", "bug", "hotfix", "resolve"])

            for f in commit.get("files", []):
                if f not in file_changes:
                    file_changes[f] = {
                        "total": 0,
                        "bugfixes": 0,
                        "last_change": None,
                    }
                file_changes[f]["total"] += 1
                if is_bugfix:
                    file_changes[f]["bugfixes"] += 1
                file_changes[f]["last_change"] = commit.get("date", "")

        # Фильтруем и сортируем
        hotspots = []
        for f, metrics in file_changes.items():
            if metrics["total"] >= min_changes:
                bug_ratio = metrics["bugfixes"] / metrics["total"]
                hotspots.append(
                    {
                        "file": f,
                        "total_changes": metrics["total"],
                        "bugfix_changes": metrics["bugfixes"],
                        "bug_ratio": round(bug_ratio, 2),
                        "risk": "high"
                        if bug_ratio > 0.3
                        else "medium"
                        if bug_ratio > 0.1
                        else "low",
                        "last_change": metrics["last_change"],
                    }
                )

        hotspots.sort(key=lambda x: x["bug_ratio"], reverse=True)
        return hotspots

    # ── WS6: Commit Memory 2.0 — significance gate (RecMem-подход) ────────────
    # Не каждый коммит требует LLM-консолидации. Дешёвый детерминированный
    # скоринг отделяет значимые (bug fix / multi-file refactor / security)
    # от рутины. LLM-консолидация в будущем — только для score >= порога.

    _SIGNIFICANCE_WORDS = (
        "fix",
        "bug",
        "hotfix",
        "security",
        "vulnerab",
        "refactor",
        "migrat",
        "perf",
        "race",
        "deadlock",
        "crash",
        "regress",
        "deadlock",
        "reindex",
    )

    def significance_score(self, commit: Dict) -> float:
        """Оценка значимости коммита 0..1 (детерминированная, без LLM).

        Сигналы (RecMem: "cheap structural extraction → detect significance"):
        - число изменённых файлов (>=3 — широкий рефакторинг)
        - ключевые слова в message (bug/security/refactor/...)
        - попадание в горячие файлы (частые изменения)
        - наличие body (коммит описывает решение)
        """
        score = 0.0
        files = commit.get("files", []) or []
        message = "{}".format(commit.get("message", "")) + " " + "{}".format(
            commit.get("body", "")
        )
        msg_lower = message.lower()

        # 1. Масштаб: число файлов.
        if len(files) >= 5:
            score += 0.35
        elif len(files) >= 3:
            score += 0.25
        elif len(files) >= 1:
            score += 0.1

        # 2. Семантические маркеры в сообщении.
        if any(w in msg_lower for w in self._SIGNIFICANCE_WORDS):
            score += 0.3

        # 3. Горячие файлы (частые изменения = высокий риск/активность).
        if files:
            try:
                hotspots = {h["file"] for h in self.get_hotspots(min_changes=3)}
                if hotspots and any(f in hotspots for f in files):
                    score += 0.2
            except Exception:  # noqa: BLE001 — скоринг не должен падать
                pass

        # 4. Body (коммит объясняет решение).
        if commit.get("body"):
            score += 0.1

        return round(min(score, 1.0), 2)

    def get_significant_commits(
        self, limit: int = 20, min_score: float = 0.4
    ) -> List[Dict]:
        """Коммиты со score >= min_score, отсортированные по значимости.

        Args:
            limit: максимум результатов
            min_score: порог значимости (0..1); 0.4 = bug-fix или multi-file

        Returns:
            Список коммитов с полем "significance_score".
        """
        self.ensure_fresh()

        scored = []
        for commit in self._commits:
            score = self.significance_score(commit)
            if score >= min_score:
                entry = dict(commit)
                entry["significance_score"] = score
                scored.append(entry)

        scored.sort(key=lambda c: c["significance_score"], reverse=True)
        return scored[:limit]

    def get_stats(self) -> Dict:
        """Статистика коммитов."""
        self.ensure_fresh()

        if not self._commits:
            return {"total": 0}

        authors = {}
        for commit in self._commits:
            author = commit.get("author", "unknown")
            authors[author] = authors.get(author, 0) + 1

        return {
            "total": len(self._commits),
            "authors": authors,
            "cached": self._cache_file.exists(),
        }
