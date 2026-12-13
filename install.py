"""
MSCodebase Intelligence — Installer & Updater v3.2
=================================================
Robust TUI with error recovery, self-healing, and safe cross-platform I/O.

Host-neutral since v3.2: the server is installed into a plain Python
environment and any MCP host can launch it. Zed is an optional adapter, not a
required step. The default install root keeps the historical Zed extension path
so existing installs keep updating in place; set MSCODEBASE_INSTALL_ROOT to put
it anywhere else.

Non-interactive modes (no TUI, safe for scripts and tests):
    install.py --print-config [--client generic|opencode|zed|claude-code|cursor]
                                 print a ready-to-paste stdio snippet
    install.py --doctor [--json]  versions, paths, sizes, index state
    install.py --clean [--dry-run] [--yes]
                                 remove every artifact this installer created
    install.py --help            list modes

Design principles:
  - Every step wrapped in try/except with retry/skip/cancel
  - Progress bar via single \r line (no flicker)
  - Safe file ops (always ignore_errors on rmtree, handle long paths)
  - Model download with progress + retry
  - Ghost folder cleanup targets the *target venv*, not the installer's own interpreter
  - Process cleanup uses CIM/PowerShell on Windows (wmic is removed on 24H2+) with a
    taskkill fallback, and pgrep/pkill on POSIX
  - KeyboardInterrupt handler restores terminal state
  - No silent exception swallowing without at least a debug-level trace

Changelog v3.0 -> v3.1 (все пункты — реальные баги, не стилистика):
  1. _fix_ghosts() сканировал sys.prefix (интерпретатор, которым запущен install.py),
     а не VENV_DIR (venv самого расширения) — призраки в реальном месте не находились.
  2. step_proc использовал `wmic`, удалённый по умолчанию в Windows 11 24H2 —
     заменено на PowerShell Get-CimInstance с fallback на taskkill /FI.
  3. step_proc не имел POSIX-ветки — старые процессы на Linux/macOS не убивались.
  4. step_venv проверял только существование папки, не наличие рабочего python.exe —
     битый venv считался готовым и пропускался.
  5. Голые `except: pass` в safe-I/O хелперах заменены на `except Exception: logger.debug(...)`
     — ошибка не убивает установку, но не теряется бесследно.
  6. Добавлена path-safety проверка (resolve + is_relative_to) в _sync_dir перед удалением
     "осиротевших" файлов — защита от case, когда символическая ссылка/edge-case путь
     резолвится за пределы ZED_EXT_DIR.
  7. step_pip теперь предпочитает requirements-lock.txt, если он есть рядом с
     requirements.txt (совместимо с dependency-lock практикой, принятой в проекте).

Changelog v3.1 -> v3.2 (G5 universal install + G6 data hygiene):
  1. Zed больше не импортируется на верхнем уровне: install.py запускается на
     машине без Zed и без adapters/ — адаптер подключается лениво внутри шагов.
  2. INSTALL_ROOT отвязан от Zed: MSCODEBASE_INSTALL_ROOT переопределяет каталог
     установки (историческое имя папки расширения остаётся только default).
  3. Добавлены --print-config/--doctor/--clean/--help: сниппет для любого MCP-
     клиента, инвентарь «что стоит и сколько весит», полное удаление по слоям.
  4. Модели стали opt-in (--with-models): по умолчанию text-first, ни одного
     сетевого запроса за модели во время установки.
"""

import io
import json
import locale
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

PROJECT_ROOT = Path(__file__).resolve().parent

# ─── Roots: server installation vs host adapter ─────────────────────────────
# The installed copy is a plain Python environment. Nothing about it is
# Zed-specific; the path below is only the historical default so that existing
# installs keep updating in place. MSCODEBASE_INSTALL_ROOT moves it anywhere
# (a neutral location, a CI temp dir, a per-user tools directory).
LEGACY_INSTALL_ROOT = (
    Path(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")))
    / "Zed"
    / "extensions"
    / "mscodebase-intelligence"
)


def resolve_install_root() -> Path:
    """INSTALL_ROOT from MSCODEBASE_INSTALL_ROOT, else the legacy Zed path."""
    raw = os.environ.get("MSCODEBASE_INSTALL_ROOT", "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return LEGACY_INSTALL_ROOT


def install_root_refusal() -> str:
    """Refuse a foreign/system install root before any copy or delete (P-109).

    `resolve_install_root()` runs at import time and only expands the path.
    The destructive steps live in main(), so the guard belongs there too.
    """
    raw = os.environ.get("MSCODEBASE_INSTALL_ROOT", "").strip()
    if not raw:
        return ""
    from src.core.utils.path_safety import is_forbidden_root, safe_expanduser

    try:
        resolved = safe_expanduser(raw).resolve()
    except (OSError, ValueError) as exc:
        return f"cannot expand MSCODEBASE_INSTALL_ROOT: {exc}"
    if is_forbidden_root(resolved):
        return "system or foreign root"
    return ""


INSTALL_ROOT = resolve_install_root()
ZED_EXT_DIR = INSTALL_ROOT  # legacy alias: the Zed extension reads this tree
VENV_DIR = ZED_EXT_DIR / "venv"
IS_WINDOWS = sys.platform == "win32"
PYTHON_EXE = VENV_DIR / "Scripts" / "python.exe" if IS_WINDOWS else VENV_DIR / "bin" / "python3"
# Запуск MCP из расширения без окна консоли (pythonw, инцидент 2026-08-14)
# Task Manager показывает имя exe (у pythonw нет консоли для title, PR #59),
# поэтому MCP запускается через NTFS-хардлинк mscodebase-mcp.exe → pythonw.exe
# (тот же приём, что llama-embed/llama-rerank; см. src/core/process_titles.py).
MCP_PYTHON = VENV_DIR / "Scripts" / "pythonw.exe" if IS_WINDOWS else PYTHON_EXE
MCP_EXE = VENV_DIR / "Scripts" / "mscodebase-mcp.exe" if IS_WINDOWS else PYTHON_EXE
VENV_SITE_PACKAGES = (
    VENV_DIR / "Lib" / "site-packages"
    if IS_WINDOWS
    else VENV_DIR / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
)
UNINSTALLER = ZED_EXT_DIR / ("uninstall.bat" if IS_WINDOWS else "uninstall.sh")
LM_HOST = os.environ.get("LM_STUDIO_HOST", "127.0.0.1")
LM_PORT = int(os.environ.get("LM_STUDIO_PORT", "1234"))
TOTAL_STEPS = 12

# ─── i18n ────────────────────────────────────────────────────
LANG = {
    "title": {
        "en": "MSCodeBase Intelligence — Installer",
        "ru": "MSCodeBase Intelligence — Установщик",
        "zh": "MSCodeBase Intelligence — 安装程序",
    },
    "step": {"en": "Step", "ru": "Шаг", "zh": "步骤"},
    "of": {"en": "of", "ru": "из", "zh": "的"},
    "ok": {"en": "Done", "ru": "Готово", "zh": "完成"},
    "warn": {"en": "Warning", "ru": "Внимание", "zh": "警告"},
    "fail": {"en": "Failed", "ru": "Ошибка", "zh": "失败"},
    "skip": {"en": "Skipped", "ru": "Пропущено", "zh": "已跳过"},
    "retry": {"en": "[r]etry", "ru": "[r]etry", "zh": "[r]etry"},
    "skip_opt": {"en": "[s]kip", "ru": "[s]kip", "zh": "[s]kip"},
    "cancel": {"en": "[c]ancel", "ru": "[c]ancel", "zh": "[c]ancel"},
    "quit": {"en": "[q]uit", "ru": "[q]uit", "zh": "[q]uit"},
    "chk_zed": {"en": "Zed IDE", "ru": "Zed IDE", "zh": "Zed IDE"},
    "chk_lm": {"en": "LM Studio", "ru": "LM Studio", "zh": "LM Studio"},
    "chk_proc": {"en": "Stop processes", "ru": "Остановка процессов", "zh": "停止进程"},
    "chk_copy": {"en": "Copy files", "ru": "Копирование файлов", "zh": "复制文件"},
    "chk_venv": {"en": "Virtual environment", "ru": "Виртуальное окружение", "zh": "虚拟环境"},
    "chk_pip": {"en": "Install packages", "ru": "Установка пакетов", "zh": "安装依赖"},
    "chk_llama": {"en": "llama.cpp engine", "ru": "llama.cpp движок", "zh": "llama.cpp引擎"},
    "chk_gguf": {
        "en": "GGUF reranker model (bge-reranker-v2-m3)",
        "ru": "GGUF модель реранкера (bge-reranker-v2-m3)",
        "zh": "GGUF排序模型",
    },
    "chk_models": {
        "en": "ONNX models: E5-small (embedder) + BGE-M3 (reranker)",
        "ru": "ONNX модели: E5-small (эмбеддер) + BGE-M3 (реранкер)",
        "zh": "ONNX模型: E5-small嵌入 + BGE-M3排序",
    },
    "chk_db": {"en": "Database", "ru": "База данных", "zh": "数据库"},
    "chk_zedcfg": {"en": "Zed integration", "ru": "Интеграция в Zed", "zh": "Zed集成"},
    "chk_uninst": {"en": "Uninstaller", "ru": "Деинсталлятор", "zh": "卸载程序"},
    "done_all": {"en": "Installation complete!", "ru": "Установка завершена!", "zh": "安装完成！"},
    "next": {"en": "Next steps", "ru": "Следующие шаги", "zh": "后续步骤"},
    "restart": {
        "en": "Restart the MCP host (OpenCode session or Zed window)",
        "ru": "Перезапустите хост MCP (сессию OpenCode или окно Zed)",
        "zh": "重启 MCP 宿主（OpenCode 会话或 Zed 窗口）",
    },
    "wait_idx": {
        "en": "Open project, wait for indexing",
        "ru": "Откройте проект, дождитесь индексации",
        "zh": "打开项目，等待索引",
    },
    "start_code": {"en": "Start coding!", "ru": "Начинайте кодить!", "zh": "开始编码！"},
    "dl_ask": {
        "en": "Download ONNX models (e5-small-int8 ~113 MB + reranker ~544 MB)? (Y/n)",
        "ru": "Скачать ONNX модели (e5-small-int8 ~113 МБ + реранкер ~544 МБ)? (Y/n)",
        "zh": "下载ONNX模型(e5-small-int8 ~113 MB + 排序 ~544 MB)？(Y/n)",
    },
    "models_ok": {"en": "ONNX models installed", "ru": "ONNX модели установлены", "zh": "ONNX模型已安装"},
    "dl_1": {
        "en": "Embedding: multilingual-e5-small-int8 (multilingual, 384dim, ~113 MB)",
        "ru": "Эмбеддер: multilingual-e5-small-int8 (multilingual, 384dim, ~113 МБ)",
        "zh": "嵌入模型：multilingual-e5-small-int8 (多语言, 384维, ~113 MB)",
    },
    "dl_2": {
        "en": "Reranker: bge-reranker-v2-m3 (~550 MB)",
        "ru": "Реранкер: bge-reranker-v2-m3 (~550 МБ)",
        "zh": "重排序：bge-reranker-v2-m3 (~550 MB)",
    },
    "ghosts": {"en": "Cleaned ghost folders (~)", "ru": "Очищены папки-призраки (~)", "zh": "已清理幽灵文件夹(~)"},
    "lm_off": {
        "en": "LM Studio offline — using local ONNX",
        "ru": "LM Studio офлайн — используется локальный ONNX",
        "zh": "LM Studio离线—使用本地ONNX",
    },
}


def _tr(key: str, lang: str = "en") -> str:
    d = LANG.get(key, {})
    return d.get(lang, d.get("en", key))


def _detect_lang() -> str:
    try:
        full = locale.getlocale(locale.LC_MESSAGES)[0] or ""
        p = full[:2].lower()
        return {"ru": "ru", "uk": "ru", "zh": "zh", "cn": "zh"}.get(p, "en")
    except Exception as e:
        logger.debug("locale detection failed: %s", e)
        return "en"


# ─── ANSI + TUI ────────────────────────────────────────────
BOX_W = 60  # фиксированная ширина, не зависит от терминала
_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


class C:
    R = "\033[0m"
    B = "\033[1m"
    D = "\033[2m"
    RED = "\033[91m"
    GRN = "\033[92m"
    YEL = "\033[93m"
    CYN = "\033[96m"


def _enable_ansi() -> None:
    if IS_WINDOWS:
        os.system("")


def _vis_len(s: str) -> int:
    """Длина строки без ANSI кодов."""
    return len(_ANSI_RE.sub("", s))


def _trunc(s: str, w: int) -> str:
    """Обрезает строку до w видимых символов с учётом ANSI."""
    clean = _ANSI_RE.sub("", s)
    if len(clean) <= w:
        return s
    ans = re.match(r"^(\033\[[0-9;]*m)*", s)
    prefix = ans.group(0) if ans else ""
    return prefix + clean[:w] + C.R


def _box(title: str, inner: list[tuple[str, str]], color: str = C.CYN) -> None:
    w = BOX_W
    sys.stdout.write(
        f"  {color}┌─ {C.B}{title}{C.R}{color} {'─' * max(2, w - 4 - _vis_len(title))}┐{C.R}\n"
    )
    for col, txt in inner:
        clean = _ANSI_RE.sub("", txt)
        if len(clean) > w - 6:
            txt = _trunc(txt, w - 9) + C.D + "..." + C.R
        pad = max(0, w - 4 - _vis_len(txt))
        sys.stdout.write(f"  {color}│ {col}{txt}{' ' * pad}{color} │{C.R}\n")
    sys.stdout.write(f"  {color}└{'─' * (w - 2)}┘{C.R}\n")
    sys.stdout.flush()


def _line(status: str, title: str, detail: str = "", color: str = C.GRN) -> None:
    """Однострочный статус шага (вместо _box). Обновляет строку на месте через \r."""
    w = BOX_W - 6
    clean_title = _ANSI_RE.sub("", title)
    clean_detail = _ANSI_RE.sub("", detail)
    dots = max(2, w - len(clean_title) - len(clean_detail) - 4)
    sys.stdout.write(f"\r  {color}{status}{C.R} {title} {C.D}{'.' * dots}{C.R} {detail}   ")
    sys.stdout.flush()


def _prog(pct: int, detail: str = "") -> None:
    w = BOX_W - 4
    fill = max(0, min(w, int(w * pct / 100)))
    bar = f"{C.GRN}{'█' * fill}{C.D}{'░' * (w - fill)}{C.R}"
    det = _trunc(detail, 20) if detail else ""
    sys.stdout.write(f"\r{bar} {pct:3d}%  {det}")
    sys.stdout.flush()


# ─── Safe I/O helpers ──────────────────────────────────────
def _safe_rmtree(path: Path | str) -> None:
    """shutil.rmtree, устойчивый к заблокированным файлам. Не глотает ошибку молча."""
    try:
        shutil.rmtree(str(path), ignore_errors=True)
    except Exception as e:
        logger.debug("rmtree(%s) failed: %s", path, e)


def _safe_unlink(path: Path | str) -> None:
    """Удаляет один файл, не роняя установку при ошибке."""
    try:
        os.remove(str(path))
    except Exception as e:
        logger.debug("unlink(%s) failed: %s", path, e)


def _is_within(path: Path, root: Path) -> bool:
    """Path-safety guard: path обязан резолвиться внутрь root перед удалением/записью."""
    try:
        return path.resolve().is_relative_to(root.resolve())
    except Exception:
        return False


def _run(cmd: str, timeout: int = 120, capture: bool = True) -> Optional[subprocess.CompletedProcess]:
    """subprocess.run с таймаутом и безопасным возвратом None вместо исключения.

    Использует shell=False со списком аргументов для безопасности.
    Команда разбивается через shlex.split() для корректной обработки
    путей с пробелами и спецсимволами.
    """
    import shlex

    try:
        args = shlex.split(cmd)
        if capture:
            return subprocess.run(
                args,
                shell=False,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",  # WIN-08: locale-зависимый декод ломал русский вывод на Windows
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        return subprocess.run(args, shell=False, timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired:
        logger.debug("command timed out after %ss: %s", timeout, cmd[:80])
        return None
    except Exception as e:
        logger.debug("command failed: %s (%s)", cmd[:80], e)
        return None


# ─── Ghost folder fix ──────────────────────────────────────
def _fix_ghosts() -> int:
    """Находит и удаляет папки с префиксом '~' в site-packages ЦЕЛЕВОГО venv
    (VENV_SITE_PACKAGES), а не в site-packages интерпретатора, которым запущен
    install.py — это два разных места, и до v3.1 сканировался не тот."""
    if not VENV_SITE_PACKAGES.exists():
        return 0
    candidates = [p for p in VENV_SITE_PACKAGES.iterdir() if p.name.startswith("~")]
    for p in candidates:
        _safe_rmtree(p)
    return len(candidates)


def _ensure_mcp_hardlink() -> Path:
    """Создаёт (once) NTFS-хардлинк mscodebase-mcp.exe → pythonw.exe.

    Тот же приём, что llama-embed/llama-rerank: os.link (та же inode,
    без копии). Молча пропускает при любой ошибке — вызовы падают
    назад на plain pythonw.exe и установка не роняется.
    """
    try:
        sys.path.insert(0, str(PROJECT_ROOT))
        from src.core.process_titles import ensure_mcp_hardlink

        return ensure_mcp_hardlink(MCP_PYTHON)
    except Exception as e:
        logger.debug("_ensure_mcp_hardlink failed: %s", e)
        return MCP_PYTHON
    finally:
        try:
            sys.path.remove(str(PROJECT_ROOT))
        except ValueError:
            pass


# ─── Process cleanup (cross-platform, wmic-free) ───────────
def _kill_by_cmdline_windows(pattern: str) -> int:
    """Убивает процессы, чья командная строка содержит pattern.

    wmic удалён по умолчанию в Windows 11 24H2 — используем PowerShell
    Get-CimInstance (современный преемник WMI, доступен всегда), с fallback
    на taskkill по имени образа, если PowerShell недоступен.
    """
    killed = 0
    ps_cmd = (
        "powershell -NoProfile -Command "
        f"\"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{pattern}*' }} "
        "| ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue; "
        "Write-Output $_.ProcessId }\""
    )
    r = _run(ps_cmd, timeout=15)
    if r and r.returncode == 0 and r.stdout.strip():
        killed = len([line for line in r.stdout.splitlines() if line.strip().isdigit()])
        return killed

    # Fallback: taskkill не умеет фильтровать по cmdline, только по имени образа/окну.
    # Это грубее (может задеть процессы с тем же именем не от нас), но лучше, чем ничего.
    logger.debug("PowerShell CIM query failed, falling back to taskkill by image name")
    _run('taskkill /F /IM python.exe /FI "WINDOWTITLE eq mscodebase*"', timeout=10)
    return killed


def _kill_by_cmdline_posix(pattern: str) -> int:
    """POSIX-эквивалент: pkill по паттерну командной строки. До v3.1 эта ветка
    отсутствовала вовсе — старые MCP-процессы на Linux/macOS никогда не убивались."""
    r = _run(f"pgrep -f '{pattern}'", timeout=10)
    if not r or not r.stdout.strip():
        return 0
    pids = [line.strip() for line in r.stdout.splitlines() if line.strip().isdigit()]
    for pid in pids:
        try:
            os.kill(int(pid), 15)  # SIGTERM
        except ProcessLookupError:
            pass
        except Exception as e:
            logger.debug("kill(%s) failed: %s", pid, e)
    return len(pids)


# ─── Step implementations ──────────────────────────────────
STEPS: list[tuple[int, str, "callable"]] = []


def _step(n: int):
    def deco(fn):
        STEPS.append((n, fn.__name__, fn))
        return fn

    return deco


@_step(0)
def step_zed(lines, lang):
    """Optional host adapter: the Zed config directory only.

    The server itself does not need Zed. On a machine without the adapter the
    step is a no-op, not a failure (G5: server != host adapter).
    """
    if not zed_enabled():
        lines.append((C.D, "· Skipped (--no-zed)"))
        return
    try:
        from adapters.zed.zed_config import get_zed_config_dir
    except Exception as e:  # adapter absent / broken: server still installs
        lines.append((C.YEL, f"· Zed adapter unavailable ({e})"))
        return
    zcd = get_zed_config_dir()
    zcd.mkdir(parents=True, exist_ok=True)
    lines.append((C.GRN, f"✓ {zcd}"))


@_step(1)
def step_lm(lines, lang):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(2)
    try:
        ok = sock.connect_ex((LM_HOST, LM_PORT)) == 0
    finally:
        sock.close()
    if ok:
        lines.append((C.GRN, f"✓ LM Studio at {LM_HOST}:{LM_PORT}"))
    else:
        lines.append((C.YEL, f"⚠ {_tr('lm_off', lang)}"))


@_step(2)
def step_proc(lines, lang):
    """Убивает старые MCP-процессы, чтобы новый код загрузился без кэша.

    v3.1: на Windows больше не использует wmic (удалён в 24H2+), на POSIX
    теперь тоже реально что-то делает (раньше было тихо no-op).
    """
    killed = 0
    if IS_WINDOWS:
        killed += _kill_by_cmdline_windows("src.main")
        killed += _kill_by_cmdline_windows("llama-server")
    else:
        killed += _kill_by_cmdline_posix("src\\.main")
        killed += _kill_by_cmdline_posix("llama-server")

    if killed:
        time.sleep(2)
        lines.append((C.GRN, f"✓ Killed {killed} old process(es)"))
    else:
        lines.append((C.D, "· Ready"))
    ZED_EXT_DIR.mkdir(parents=True, exist_ok=True)


@_step(3)
def step_copy(lines, lang):
    skip = {
        ".git",
        "__pycache__",
        "venv",
        ".venv",
        ".codebase_indices",
        ".codebase_models",
        ".pytest_cache",
        ".ruff_cache",
        ".zed",
        ".idea",
        ".env",
        "llama_msvc",   # управляется step_llama
        "llama_vulkan",  # управляется step_llama
         "models",        # управляется step_gguf
         "experiments",   # эксперименты не нужны в расширении
     }
    items = [i for i in PROJECT_ROOT.iterdir() if i.name not in skip]
    copied = skipped = deleted = 0

    # --- Фаза 1: копируем новые/изменённые файлы ---
    for idx, item in enumerate(items):
        dst = ZED_EXT_DIR / item.name
        _prog(int((idx + 1) / max(1, len(items)) * 100), item.name)
        try:
            if item.is_dir():
                _sync_dir(item, dst)
                copied += 1
            elif _is_up_to_date(item, dst):
                skipped += 1
            else:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(item), str(dst))
                copied += 1
        except Exception as e:
            logger.debug("copy %s -> %s failed: %s", item, dst, e)
    sys.stdout.write("\n")

    # --- Фаза 2: удаляем из ZED_EXT_DIR то, чего нет в PROJECT_ROOT ---
    if ZED_EXT_DIR.exists():
        dst_names = {i.name for i in ZED_EXT_DIR.iterdir() if i.name not in skip}
        src_names = {i.name for i in items}
        for name in dst_names - src_names:
            p = ZED_EXT_DIR / name
            if not _is_within(p, ZED_EXT_DIR):
                logger.debug("refusing to delete %s — resolves outside ZED_EXT_DIR", p)
                continue
            if p.is_dir():
                _safe_rmtree(p)
            else:
                _safe_unlink(p)
            deleted += 1

    detail = f"✓ {copied} copied, {skipped} up-to-date"
    if deleted:
        detail += f", {deleted} removed"
    lines.append((C.GRN, detail))

    # Чистим __pycache__ в расширении, чтобы старый байткод не мешал
    pycache_dirs = list(ZED_EXT_DIR.rglob("__pycache__"))
    for d in pycache_dirs:
        _safe_rmtree(d)
    for f in ZED_EXT_DIR.rglob("*.pyc"):
        _safe_unlink(f)
    if pycache_dirs:
        lines.append((C.D, f"  ✓ cleaned {len(pycache_dirs)} __pycache__ dirs"))

    # Маркерный файл расширения (для main.py)
    marker_dst = ZED_EXT_DIR / "__mscodebase_ext__.marker"
    marker_src = PROJECT_ROOT / "__mscodebase_ext__.marker"
    if marker_src.exists():
        marker_dst.write_text(marker_src.read_text(encoding="utf-8"), encoding="utf-8")
        lines.append((C.GRN, "  ✓ marker created"))
    else:
        marker_dst.write_text("# MSCodeBase Extension Marker\n", encoding="utf-8")
        lines.append((C.D, "  ✓ marker created (default)"))


def _is_up_to_date(src: Path, dst: Path) -> bool:
    """Проверяет, синхронизирован ли файл (по mtime и размеру).

    ВАЖНО: строгое меньше (<), не меньше-равно (<=). Иначе ручной cp в
    расширение «замораживает» файл — install.py перестаёт его обновлять,
    потому что mtime в dst >= mtime в src.
    """
    if not dst.exists():
        return False
    try:
        s_st, d_st = src.stat(), dst.stat()
        return s_st.st_mtime < d_st.st_mtime and s_st.st_size == d_st.st_size
    except OSError as e:
        logger.debug("stat comparison failed for %s: %s", src, e)
        return False


def _sync_dir(src: Path, dst: Path) -> None:
    """Инкрементальная синхронизация директории: копирует новые/изменённые
    файлы, удаляет из dst файлы, которых нет в src. Path-safety: удаление
    происходит только для путей, реально резолвящихся внутрь dst."""
    if not dst.exists():
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copytree(str(src), str(dst), dirs_exist_ok=True)
        return

    src_files = {c.relative_to(src): c for c in src.rglob("*") if c.is_file()}
    dst_files = {c.relative_to(dst): c for c in dst.rglob("*") if c.is_file()}

    for rel, src_path in src_files.items():
        dst_path = dst / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        if not _is_up_to_date(src_path, dst_path):
            shutil.copy2(str(src_path), str(dst_path))

    for rel, dst_path in dst_files.items():
        if rel in src_files:
            continue
        if not _is_within(dst_path, dst):
            logger.debug("refusing to delete %s — resolves outside %s", dst_path, dst)
            continue
        _safe_unlink(dst_path)


@_step(4)
def step_venv(lines, lang):
    """v3.1: раньше проверялось только существование VENV_DIR — битый venv
    (папка есть, python.exe нет/сломан) считался готовым и молча пропускался.
    Теперь проверяем реальную работоспособность интерпретатора."""
    if VENV_DIR.exists() and PYTHON_EXE.exists():
        r = _run(f'"{PYTHON_EXE}" --version', timeout=10)
        if r and r.returncode == 0:
            _ensure_mcp_hardlink()
            lines.append((C.GRN, f"✓ {VENV_DIR}"))
            return
        lines.append((C.YEL, "⚠ venv found but broken, recreating"))
        _safe_rmtree(VENV_DIR)

    r = _run(f'"{sys.executable}" -m venv "{VENV_DIR}"', timeout=60)
    if r and r.returncode == 0 and PYTHON_EXE.exists():
        _ensure_mcp_hardlink()
        lines.append((C.GRN, f"✓ {VENV_DIR}"))
    else:
        raise RuntimeError("venv creation failed")


@_step(5)
def step_pip(lines, lang):
    """v3.1: предпочитает requirements-lock.txt, если он есть рядом —
    совместимо с dependency-lock практикой (точный пин + rationale-комментарии
    в requirements.txt, зафиксированный lockfile для воспроизводимости)."""
    lock = ZED_EXT_DIR / "requirements-lock.txt"
    req = lock if lock.exists() else ZED_EXT_DIR / "requirements.txt"
    if not req.exists():
        raise FileNotFoundError(f"requirements(.txt|-lock.txt) not found at {ZED_EXT_DIR}")
    n = len(req.read_text(encoding="utf-8").splitlines())

    g = _fix_ghosts()
    if g:
        lines.append((C.D, f"  {_tr('ghosts', lang)}: {g}"))

    _run(f'"{PYTHON_EXE}" -m pip install --upgrade pip', timeout=60)

    proc = subprocess.Popen(
        [PYTHON_EXE, "-m", "pip", "install", "-r", str(req)],
        shell=False,
        cwd=str(ZED_EXT_DIR),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    last = ""
    for line in proc.stdout:
        line = line.strip()
        if line:
            last = line[:40]
        _prog(50, last)
    proc.wait()
    if proc.returncode == 0:
        sys.stdout.write("\n")
        lines.append((C.GRN, f"✓ {n} packages ({req.name})"))
    else:
        raise RuntimeError(f"pip failed (exit {proc.returncode})")


@_step(6)
def step_llama(lines, lang):
    """Скачивает llama-server с GitHub и синхронизирует в ZED_EXT_DIR."""
    from src.providers.reranker.llama_runner import (
            is_installed,
            download_llama_binary,
            LLAMA_VERSION,
            _get_llama_dir,
            _IS_INSIDER,
        )

    bin_name = "llama-server.exe" if IS_WINDOWS else "llama-server"
    zed_llama_dir = ZED_EXT_DIR / "llama_msvc"
    zed_bin = zed_llama_dir / bin_name

    if zed_bin.exists():
        lines.append((C.GRN, f"✓ llama.cpp в расширении: {LLAMA_VERSION}"))
        return

    if is_installed():
        lines.append((C.D, "  📋 Копирую llama.cpp в расширение..."))
        try:
            src_dir = _get_llama_dir()
            if zed_llama_dir.exists():
                _safe_rmtree(zed_llama_dir)
            shutil.copytree(str(src_dir), str(zed_llama_dir))
            lines.append((C.GRN, "✓ llama.cpp скопирован в расширение"))
            return
        except Exception as e:
            lines.append((C.YEL, f"⚠ Ошибка копирования: {e}"))

    lines.append((C.D, "  ⬇ Скачиваю llama-server..."))
    if _IS_INSIDER:
        lines.append((C.D, "  🔧 Insider: будет пропатчен CRT API Set → ucrtbase.dll"))

    if download_llama_binary(progress_cb=_prog):
        sys.stdout.write("\n")
        lines.append((C.GRN, f"✓ llama.cpp {LLAMA_VERSION}"))
        try:
            src_dir = _get_llama_dir()
            if zed_llama_dir.exists():
                _safe_rmtree(zed_llama_dir)
            shutil.copytree(str(src_dir), str(zed_llama_dir))
            lines.append((C.GRN, "✓ llama.cpp скопирован в расширение"))
        except Exception as e:
            lines.append((C.YEL, f"⚠ Не удалось скопировать в расширение: {e}"))
    else:
        # Раньше здесь был жёлтый «⚠ Не удалось скачать» и шаг считался ok —
        # установка рапортовала `0 failed`, оставляя пользователя без движка
        # (2026-11-14: неверный пин SHA256 отбивал архив, а итог был зелёным).
        raise RuntimeError(
            "llama.cpp не установлен: скачивание или проверка SHA256 не прошла "
            "(подробности в логе выше)"
        )


@_step(7)
def step_gguf(lines, lang):
    """Скачивает GGUF модели: multilingual-e5-small (embedder) + bge-reranker-v2-m3.

    G6: opt-in. Text-first — дефолт, поэтому без --with-models шаг ничего не
    качает и не трогает диск.
    """
    if not models_enabled():
        lines.append((C.D, "· Skipped (text-first default; add --with-models)"))
        return

    from src.providers.reranker.llama_runner import is_model_downloaded, download_gguf_model, GGUF_MODELS, _get_models_dir

    all_ok = True
    zed_models_dir = ZED_EXT_DIR / "models"

    for key in ["multilingual-e5-small", "bge-reranker-v2-m3"]:
        fname = GGUF_MODELS[key]["file"]
        zed_gguf = zed_models_dir / fname
        if zed_gguf.exists():
            lines.append((C.GRN, f"  ✓ {fname} (расширение)"))
            continue

        if is_model_downloaded(key):
            lines.append((C.D, f"  📋 Копирую {fname} в расширение..."))
            try:
                zed_models_dir.mkdir(parents=True, exist_ok=True)
                src_gguf = _get_models_dir() / fname
                if src_gguf.exists():
                    shutil.copy2(str(src_gguf), str(zed_gguf))
                    lines.append((C.GRN, f"  ✓ {fname} (скопирован)"))
                    continue
            except Exception as e:
                lines.append((C.YEL, f"  ⚠ Не удалось скопировать {key}: {e}"))

        lines.append((C.D, f"  ⬇ {fname} (~{GGUF_MODELS[key]['size_mb']} MB)..."))
        if download_gguf_model(key, progress_cb=_prog):
            sys.stdout.write("\n")
            lines.append((C.GRN, f"  ✓ {fname}"))
            try:
                zed_models_dir.mkdir(parents=True, exist_ok=True)
                src_gguf = _get_models_dir() / fname
                if src_gguf.exists():
                    shutil.copy2(str(src_gguf), str(zed_gguf))
            except Exception as e:
                logger.debug("copy gguf to extension failed: %s", e)
        else:
            sys.stdout.write("\n")
            lines.append((C.YEL, f"  ⚠ {fname} не скачан (будет ONNX)"))
            all_ok = False

    if all_ok:
        lines.append((C.GRN, "✅ GGUF модели готовы — llama.cpp embedder + reranker"))
    else:
        # Та же честность, что и в step_llama: не «ok» с жёлтой строкой.
        raise RuntimeError("часть GGUF моделей не скачана (см. лог выше)")


@_step(8)
def step_models(lines, lang):
    """Скачивает ONNX-модели: multilingual-e5-small-int8 (embedder) + bge-reranker-v2-m3.

    Проверяет по порядку: ZED_EXT_DIR -> общий кэш data_root/models -> PROJECT_ROOT.
    Найдено в (2) или (3) -> копирует в (1). Не найдено нигде -> скачивает.

    G6: opt-in. Без --with-models шаг не делает сетевых запросов: дефолтная
    установка text-first и весит без моделей.
    """
    if not models_enabled():
        lines.append((C.D, "· Skipped (text-first default; add --with-models)"))
        return
    SHARED_DIR = Path.home() / ".cache" / "mscodebase" / "models"
    models = {
        "multilingual-e5-small-int8": ("keisuke-miyako/multilingual-e5-small-onnx-int8", "embedding", 113),
        "reranker-bge-reranker-v2-m3": ("BAAI/bge-reranker-v2-m3", "reranker", 544),
    }

    def _model_file(slug: str) -> str:
        return "model_quantized.onnx" if "int8" in slug else "model.onnx"

    def _find_model(slug: str) -> Optional[Path]:
        mf = _model_file(slug)
        for base in (ZED_EXT_DIR, SHARED_DIR, PROJECT_ROOT):
            p = base / ".codebase_models" / "onnx" / slug / mf
            if p.exists():
                return base / ".codebase_models" / "onnx" / slug
        return None

    need_download: list[tuple[str, str, str, int]] = []
    need_copy: list[tuple[str, str, str, Path]] = []

    for slug, (name, mtype, size_mb) in models.items():
        dst_dir = ZED_EXT_DIR / ".codebase_models" / "onnx" / slug
        dst_m = dst_dir / _model_file(slug)
        if dst_m.exists():
            sz = dst_m.stat().st_size / 1024 / 1024
            lines.append((C.GRN, f"  ✓ {slug}: {sz:.0f} MB (ZED_EXT_DIR)"))
            continue
        src = _find_model(slug)
        if src and src != dst_dir:
            need_copy.append((name, mtype, slug, src))
        else:
            need_download.append((name, mtype, slug, size_mb))

    # ─── Фаза 1: копируем уже существующие модели ─────────
    for name, mtype, slug, src in need_copy:
        dst = ZED_EXT_DIR / ".codebase_models" / "onnx" / slug
        mf = _model_file(slug)
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            _safe_rmtree(dst)
        shutil.copytree(str(src), str(dst))
        sz = (dst / mf).stat().st_size / 1024 / 1024
        lines.append((C.GRN, f"  ✓ {slug}: {sz:.0f} MB (synced)"))
        shared = SHARED_DIR / ".codebase_models" / "onnx" / slug
        if not (shared / mf).exists():
            shared.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(str(src), str(shared))

    if not need_download:
        lines.append((C.GRN, f"  {_tr('models_ok', lang)}"))
        return

    all_in_project = all(
        (PROJECT_ROOT / ".codebase_models" / "onnx" / slug / _model_file(slug)).exists()
        for _, _, slug, _ in need_download
    )
    if all_in_project:
        lines.append((C.D, "  В проекте — скопируются при синхронизации"))
        return

    total_mb = sum(sz for _, _, _, sz in need_download)
    lines.append((C.YEL, f"? Download {len(need_download)} models ({total_mb} MB total)? (Y/n)"))
    if "--skip-models" in sys.argv or "--no-models" in sys.argv:
        lines.append((C.D, "  Skipped (--skip-models)"))
        return

    _run(f'"{sys.executable}" -m pip install huggingface-hub -q', timeout=60)

    for name, mtype, slug, _ in need_download:
        label = _tr("dl_1" if mtype == "embedding" else "dl_2", lang)
        lines.append((C.D, f"  {label}..."))
        proc = _run(
            f'"{sys.executable}" "{PROJECT_ROOT / "scripts" / "download_model.py"}" '
            f'--model "{name}" --type "{mtype}" --auto-clean',
            timeout=600,
        )
        src = PROJECT_ROOT / ".codebase_models" / "onnx" / slug
        mf = _model_file(slug)
        if proc and proc.returncode == 0 and (src / mf).exists():
            dst = ZED_EXT_DIR / ".codebase_models" / "onnx" / slug
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                _safe_rmtree(dst)
            shutil.copytree(str(src), str(dst))
            sz = (dst / mf).stat().st_size / 1024 / 1024
            lines.append((C.GRN, f"  ✓ {slug}: {sz:.0f} MB"))
            shared = SHARED_DIR / ".codebase_models" / "onnx" / slug
            if not (shared / mf).exists():
                shared.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(str(src), str(shared))
        else:
            lines.append((C.YEL, f"  ⚠ {slug} failed — will use LM Studio as fallback"))


@_step(9)
def step_db(lines, lang):
    db_path = PROJECT_ROOT / ".codebase_indices" / "lancedb_v2"
    if not db_path.exists():
        lines.append((C.D, "· Not found — will create on first run"))
        return
    try:
        import lancedb

        db = lancedb.connect(str(db_path))
        response = db.list_tables()
        table_names = response.tables if hasattr(response, 'tables') else list(response)
        if table_names:
            t = db.open_table(table_names[0])
            fields = [f.name for f in t.schema]
            lines.append((C.GRN, f"✓ {len(table_names)} table(s), {len(fields)} fields"))
        else:
            lines.append((C.D, "· Empty"))
    except Exception as e:
        lines.append((C.YEL, f"⚠ {e}"))


@_step(10)
def step_zedcfg(lines, lang):
    # Документированная настройка (AI_INSTALLATION_PROMPT.md / README.md / INSTALL.md):
    # install.py НАСТРАИВАЕТ MCP в settings.json Zed через patch_zed_settings().
    # Явный путь к venv РАСШИРЕНИЯ (не command=None — get_python_path вернул бы
    # venv проекта) + pythonw.exe без окна консоли. Инцидент 2026-08-14.
    # Имя exe — то, что показывает Task Manager (у pythonw нет консоли для
    # title): запускаемся через mscodebase-mcp.exe-хардлинк → pythonw.exe,
    # fallback — plain pythonw при ошибке создания линка.
    #
    # G5: шаг опционален. Любой другой хост получает конфиг через
    # `install.py --print-config --client <...>`; отказ Zed-адаптера не роняет
    # установку.
    if not zed_enabled():
        lines.append((C.D, "· Skipped (--no-zed)"))
        return
    try:
        from adapters.zed.zed_config import patch_zed_settings
    except Exception as e:
        lines.append((C.YEL, f"· Zed adapter unavailable ({e})"))
        return
    mcp_exe = str(_ensure_mcp_hardlink()) if IS_WINDOWS else str(MCP_PYTHON)
    cmd = f"{mcp_exe} -u -m src.main"
    if patch_zed_settings(
        cmd,
        mode="global",
        install_path=str(ZED_EXT_DIR),
    ):
        lines.append((C.GRN, "✓ MCP configured"))
    else:
        raise RuntimeError("Failed to configure Zed")


@_step(11)
def step_uninst(lines, lang):
    content = _build_uninstaller()
    try:
        UNINSTALLER.write_text(content, encoding="utf-8")
        if not IS_WINDOWS:
            UNINSTALLER.chmod(0o755)
        lines.append((C.GRN, f"✓ {UNINSTALLER.name}"))
    except Exception as e:
        lines.append((C.YEL, f"⚠ {e}"))


# ─── Uninstaller ───────────────────────────────────────────
def _build_uninstaller() -> str:
    ext = str(ZED_EXT_DIR)
    if IS_WINDOWS:
        return (
            "@echo off\r\nchcp 65001 >nul\r\necho Uninstalling...\r\n"
            'taskkill /f /im python.exe /fi "WINDOWTITLE eq mscodebase*" >nul 2>&1\r\n'
            'taskkill /f /im python.exe /fi "WINDOWTITLE eq main*" >nul 2>&1\r\n'
            "taskkill /f /im llama-server.exe >nul 2>&1\r\n"
            "taskkill /f /im onnx_server.exe >nul 2>&1\r\n"
            "timeout /t 2 /nobreak >nul\r\n"
            f'for /l %i in (1,1,3) do (rd /s /q "{ext}" 2>nul & if not exist "{ext}" goto DEL)\r\n'
            "echo Failed. Restart PC and run again.\r\ngoto END\r\n:DEL\r\necho Removed.\r\n:END\r\npause >nul\r\n"
        )
    return (
        "#!/usr/bin/env bash\n"
        "echo 'Uninstalling...'\n"
        "pkill -f 'src\\.main' 2>/dev/null || true\n"
        "pkill -f llama-server 2>/dev/null || true\n"
        "sleep 1\n"
        f'rm -rf "{ext}"\n'
        "echo 'Removed.'\n"
    )


# ─── Non-interactive modes: config snippet / doctor / clean ────────────────
def zed_enabled(argv: Optional[list[str]] = None) -> bool:
    """Zed adapter is opt-out: --no-zed keeps the install host-neutral."""
    argv = sys.argv if argv is None else argv
    return "--no-zed" not in argv


def models_enabled(argv: Optional[list[str]] = None) -> bool:
    """Models are opt-in: text-first by default (G6).

    `--skip-models`/`--no-models` stay accepted so old commands keep working.
    """
    argv = sys.argv if argv is None else argv
    return "--with-models" in argv


def _human_bytes(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _usage(path: Path) -> tuple[int, int]:
    """(bytes, files) под path; симлинки не разворачиваются, ошибки — не фатальны."""
    if not path.exists():
        return 0, 0
    try:
        if path.is_file():
            return path.stat().st_size, 1
    except OSError:
        return 0, 0
    total = files = 0
    for root, _dirs, names in os.walk(path, followlinks=False):
        for name in names:
            fp = Path(root) / name
            try:
                total += fp.stat().st_size
                files += 1
            except OSError:
                continue
    return total, files


def _data_root_readonly() -> Path:
    """data_root без создания каталога (source of truth: src/core/artifact_paths.get_data_root).

    Порядок источников повторяет artifact_paths: MSCODEBASE_DATA_DIR →
    BASE_INDEX_DIR → платформенный default. Отличие только одно: doctor/clean
    не должны создавать пустые каталоги, поэтому mkdir здесь не вызывается.
    """
    from src.core.utils.path_safety import is_forbidden_root, safe_expanduser

    env = os.getenv("MSCODEBASE_DATA_DIR", "").strip()
    if env:
        expanded = safe_expanduser(env)
        if is_forbidden_root(expanded):
            raise ValueError(f"refusing MSCODEBASE_DATA_DIR under a system directory: {expanded}")
        return expanded
    legacy = os.getenv("BASE_INDEX_DIR", "").strip()
    if legacy:
        expanded = safe_expanduser(legacy)
        if expanded.is_absolute():
            if is_forbidden_root(expanded):
                raise ValueError(f"refusing BASE_INDEX_DIR under a system directory: {expanded}")
            return expanded
    if IS_WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA", "")) / "mscodebase"
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "mscodebase"


def _mcp_launch_command(argv: list[str]) -> tuple[str, list[str]]:
    """The exact command a host must run: installed entry point, else venv python.

    `--python PATH` overrides the interpreter (used by the cold-start test and by
    people who installed with pipx/uv, where `mscodebase-mcp` is on PATH).
    """
    if "--python" in argv:
        idx = argv.index("--python")
        if idx + 1 >= len(argv):
            raise ValueError("--python needs a path")
        return argv[idx + 1], ["-u", "-m", "src.main"]
    for exe in (MCP_EXE, PYTHON_EXE):
        try:
            if Path(exe).exists():
                return str(exe), ["-u", "-m", "src.main"]
        except OSError:
            continue
    return sys.executable, ["-u", "-m", "src.main"]


def _print_config(client: str, project: Path, argv: list[str]) -> int:
    """Print a ready-to-paste stdio snippet for one MCP host."""
    try:
        from adapters.clients.snippets import CLIENTS, render_snippet
    except Exception as e:  # pragma: no cover - adapters are shipped with the repo
        print(f"error: client adapters unavailable: {e}", file=sys.stderr)
        return 1

    if client not in CLIENTS:
        print(
            f"error: unknown client '{client}'. Known: {', '.join(CLIENTS)}",
            file=sys.stderr,
        )
        return 2

    command, args = _mcp_launch_command(argv)
    env = {
        "PYTHONPATH": str(INSTALL_ROOT),
        "PROJECT_PATH": str(project),
        "PYTHONUTF8": "1",
    }
    print(render_snippet(client, command=command, args=args, env=env), end="")
    return 0


def _count_chunks(db_path: Path) -> Optional[int]:
    """Число чанков в SQLite-сторе; None — файла нет/схема не та."""
    if not db_path.is_file():
        return None
    import sqlite3

    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        finally:
            conn.close()
    except Exception as e:
        logger.debug("chunk count failed for %s: %s", db_path, e)
        return None


def _doctor_report(project: Path) -> dict:
    """Inventory of everything this project puts on disk (G6).

    Read-only: no directory is created. Sizes are measured, never estimated.
    """
    data_root = _data_root_readonly()
    venv_python = PYTHON_EXE

    raw_layers = [
        ("install_root", INSTALL_ROOT),
        ("data_root", data_root),
        ("project_chunks", project / ".mscodebase"),
        ("project_legacy_index", project / ".codebase_indices"),
        ("project_legacy_codebase", project / ".codebase"),
        ("project_models", project / ".codebase_models"),
    ]

    # Nested paths would be counted twice (e.g. data_root inside install_root).
    seen: list[Path] = []
    layers = []
    for name, path in raw_layers:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if any(resolved == s or s in resolved.parents for s in seen):
            continue
        seen.append(resolved)
        size, files = _usage(path)
        layers.append(
            {
                "name": name,
                "path": str(path),
                "exists": path.exists(),
                "bytes": size,
                "files": files,
            }
        )

    chunks_db = project / ".mscodebase" / "chunks.db"
    chunks = _count_chunks(chunks_db)

    zed_settings = None
    try:
        from adapters.zed.zed_config import get_zed_config_dir

        zed_settings = str(get_zed_config_dir() / "settings.json")
    except Exception as e:
        logger.debug("zed adapter unavailable for doctor: %s", e)

    venv_version = None
    if venv_python.exists():
        r = _run(f'"{venv_python}" --version', timeout=10)
        if r and r.returncode == 0:
            venv_version = r.stdout.strip()

    return {
        "python": {
            "version": sys.version.split()[0],
            "executable": sys.executable,
            "venv_python": str(venv_python),
            "venv_python_exists": venv_python.exists(),
            "venv_version": venv_version,
        },
        "install_root": str(INSTALL_ROOT),
        "data_root": str(data_root),
        "layers": layers,
        "index": {
            "path": str(chunks_db),
            "exists": chunks_db.exists(),
            "chunks": chunks,
        },
        "host_config": {"zed_settings": zed_settings},
        "total_bytes": sum(layer["bytes"] for layer in layers),
        "total_files": sum(layer["files"] for layer in layers),
    }


def _doctor_cli(argv: list[str]) -> int:
    project = Path.cwd()
    try:
        report = _doctor_report(project)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    if "--json" in argv:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    print("MSCodeBase — installed state")
    print(f"  python          {report['python']['version']}  ({report['python']['executable']})")
    print(f"  install root    {report['install_root']}")
    print(f"  data root       {report['data_root']}")
    print()
    for layer in report["layers"]:
        mark = "+" if layer["exists"] else "-"
        print(
            f"  {mark} {layer['name']:<22} {_human_bytes(layer['bytes']):>9}"
            f"  {layer['files']:>5} file(s)  {layer['path']}"
        )
    index = report["index"]
    state = "missing" if not index["exists"] else (
        "unreadable" if index["chunks"] is None else f"{index['chunks']} chunk(s)"
    )
    print(f"\n  index           {state}  ({index['path']})")
    if report["host_config"]["zed_settings"]:
        print(f"  zed settings    {report['host_config']['zed_settings']}")
    print(
        f"\n  total           {_human_bytes(report['total_bytes'])}"
        f" over {report['total_files']} file(s)"
    )
    return 0


def _clean_targets(project: Path) -> list[tuple[str, Path]]:
    """Every layer an install can create, outermost first."""
    return [
        ("install_root", INSTALL_ROOT),
        ("data_root", _data_root_readonly()),
        ("project_chunks", project / ".mscodebase"),
        ("project_legacy_index", project / ".codebase_indices"),
        ("project_legacy_codebase", project / ".codebase"),
        ("project_models", project / ".codebase_models"),
    ]


def _clean_refusal(path: Path) -> str:
    """Why deleting path would be unsafe ('' = safe). Guards the source checkout."""
    try:
        resolved = path.resolve()
    except OSError as e:
        return f"unresolvable path ({e})"
    if not resolved.exists():
        return ""
    if resolved == PROJECT_ROOT or resolved in PROJECT_ROOT.parents:
        return "would delete the source checkout"
    if resolved.parent == resolved:
        return "filesystem root"
    if resolved == Path.home().resolve():
        return "home directory"
    from src.core.utils.path_safety import is_forbidden_root

    if is_forbidden_root(resolved):
        return "system or foreign root"
    return ""


def _clean_cli(argv: list[str]) -> int:
    """Remove every artifact created by the installer, layer by layer."""
    project = Path.cwd()
    dry_run = "--dry-run" in argv
    assume_yes = "--yes" in argv or "-y" in argv
    as_json = "--json" in argv

    try:
        targets = _clean_targets(project)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    plan = []
    for name, path in targets:
        size, files = _usage(path)
        plan.append(
            {
                "name": name,
                "path": str(path),
                "exists": path.exists(),
                "bytes": size,
                "files": files,
                "refusal": _clean_refusal(path),
            }
        )

    existing = [item for item in plan if item["exists"]]
    removed_bytes = 0

    if not dry_run:
        blocked = [item for item in existing if item["refusal"]]
        if blocked:
            for item in blocked:
                print(f"  ! {item['name']}: {item['refusal']} — {item['path']}", file=sys.stderr)
        if not assume_yes:
            if not sys.stdin.isatty():
                print(
                    "refusing to delete without confirmation: re-run with --yes"
                    " (or use --dry-run to see the list)",
                    file=sys.stderr,
                )
                return 2
            print("This will delete:")
            for item in existing:
                print(f"  - {item['name']:<22} {_human_bytes(item['bytes']):>9}  {item['path']}")
            answer = input("Type 'yes' to delete everything listed above: ").strip().lower()
            if answer != "yes":
                print("aborted: nothing deleted")
                return 1

        for item in existing:
            if item["refusal"]:
                continue
            path = Path(item["path"])
            if path.is_dir():
                _safe_rmtree(path)
            else:
                _safe_unlink(path)
            removed_bytes += item["bytes"]

    remaining = 0
    remaining_detail = []
    try:
        remaining_targets = _clean_targets(project)
    except ValueError as exc:
        print(f"❌ {exc}", file=sys.stderr)
        return 2
    for name, path in remaining_targets:
        size, _files = _usage(path)
        remaining += size
        if size:
            remaining_detail.append((name, size, str(path)))

    if as_json:
        print(
            json.dumps(
                {
                    "dry_run": dry_run,
                    "targets": plan,
                    "removed_bytes": removed_bytes,
                    "remaining_bytes": remaining,
                    "remaining": [
                        {"name": n, "bytes": s, "path": p} for n, s, p in remaining_detail
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        mode = "would remove" if dry_run else "removed"
        for item in existing:
            suffix = f"  SKIPPED: {item['refusal']}" if item["refusal"] else ""
            print(
                f"  {mode:<12} {item['name']:<22} {_human_bytes(item['bytes']):>9}"
                f"  {item['path']}{suffix}"
            )
        print(f"\n  {mode}: {_human_bytes(removed_bytes) if not dry_run else _human_bytes(sum(i['bytes'] for i in existing))}")
        print(f"  remaining: {_human_bytes(remaining)}")
        for name, size, path in remaining_detail:
            print(f"    · {name}: {_human_bytes(size)}  {path}")

    if dry_run:
        return 0
    # Locked files (a running MCP host) leave residue; that is a real failure.
    return 0 if remaining == 0 else 1


def _print_help() -> int:
    print(
        "usage: install.py [mode] [options]\n\n"
        "Modes (no TUI):\n"
        "  (default)                 interactive install: venv, pip, optional Zed adapter\n"
        "  --sync-only               copy the current sources into the install root\n"
        "  --print-config            print a stdio snippet for an MCP host\n"
        "      --client {generic,opencode,zed,claude-code,cursor}   (default: generic)\n"
        "      --python PATH         interpret the snippet around this interpreter\n"
        "  --doctor                  versions, paths, sizes, index state (--json)\n"
        "  --clean                   remove every artifact created by the installer\n"
        "      --dry-run             list paths and sizes, delete nothing\n"
        "      --yes                 skip the interactive confirmation\n"
        "      --json                machine-readable report\n\n"
        "Install options:\n"
        "  --with-models             download ONNX/GGUF models (default: text-first, no models)\n"
        "  --no-zed                  do not touch Zed settings; host-neutral install\n"
        "  --yes                     accept every step without prompts\n\n"
        "Environment:\n"
        "  MSCODEBASE_INSTALL_ROOT   where the installed copy lives\n"
        "  MSCODEBASE_DATA_DIR       where caches/logs/project artifacts live\n"
        "  PROJECT_PATH              project the host should index\n"
    )
    return 0


def _mode_from_argv(argv: list[str]) -> Optional[str]:
    for mode in ("--print-config", "--doctor", "--clean", "--help"):
        if mode in argv:
            return mode
    if "-h" in argv:
        return "--help"
    return None


# ─── Main ──────────────────────────────────────────────────
def _record_install_meta() -> None:
    """DEV-ONLY: метаданные для детекции рассинхрона source<->extension.

    Активируется только при MSCODEBASE_DEV=1 или наличии файла .dev в проекте.
    Обычные пользователи этого не видят. Сохраняет git HEAD и mtime исходников
    в .codebase_indices/install_meta.json; MCP при старте сверяет текущий HEAD
    с записанным и выдаёт неблокирующий warning в health report при расхождении.
    """
    try:
        is_dev = os.environ.get("MSCODEBASE_DEV") == "1" or (PROJECT_ROOT / ".dev").exists()
        if not is_dev:
            return

        meta = {"installed_at": time.time(), "git_head": None, "src_mtime": None}
        try:
            r = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=str(PROJECT_ROOT),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",  # WIN-09: git hooks могут содержать русские/emoji-символы
                timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            if r.returncode == 0:
                meta["git_head"] = r.stdout.strip()
        except Exception as e:
            logger.debug("git rev-parse failed: %s", e)

        try:
            latest = max(
                (p.stat().st_mtime for p in (PROJECT_ROOT / "src").rglob("*.py")),
                default=0.0,
            )
            meta["src_mtime"] = latest
        except Exception as e:
            logger.debug("src mtime scan failed: %s", e)

        meta_path = PROJECT_ROOT / ".codebase_indices" / "install_meta.json"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    except Exception as e:
        logger.debug("_record_install_meta failed: %s", e)


def _utf8_stdout() -> None:
    """UTF-8 stdout on Windows for every mode (paths and reports contain non-ASCII).

    The TUI already did this; the non-interactive modes used to inherit cp1251
    and crashed on the first non-ASCII byte (found 2026-11-12 on a Cyrillic path).
    """
    if not IS_WINDOWS:
        return
    try:
        sys.stdout = io.TextIOWrapper(
            sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True
        )
        sys.stderr = io.TextIOWrapper(
            sys.stderr.buffer, encoding="utf-8", errors="replace", line_buffering=True
        )
    except Exception as e:  # noqa: BLE001 - never fail because of cosmetics
        logger.debug("utf-8 stdout wrap failed: %s", e)


def main() -> int:
    argv = sys.argv[1:]
    _utf8_stdout()
    refusal = install_root_refusal()
    if refusal:
        print(f"❌ refusing MSCODEBASE_INSTALL_ROOT: {refusal}", file=sys.stderr)
        return 2
    mode = _mode_from_argv(argv)
    if mode == "--help":
        sys.exit(_print_help())
    if mode == "--print-config":
        client = "generic"
        if "--client" in argv:
            idx = argv.index("--client")
            client = argv[idx + 1] if idx + 1 < len(argv) else ""
        sys.exit(_print_config(client, Path.cwd(), argv))
    if mode == "--doctor":
        sys.exit(_doctor_cli(argv))
    if mode == "--clean":
        sys.exit(_clean_cli(argv))

    _enable_ansi()
    lang = _detect_lang()
    # stdout is already UTF-8: _utf8_stdout() ran at the top of main(). Re-wrapping
    # here closed the previous wrapper's buffer (ValueError: I/O on closed file,
    # found 2026-11-12 when the same wrap ran twice).

    STEPS.sort(key=lambda x: x[0])

    sync_only = "--sync-only" in sys.argv or "--sync" in sys.argv
    if sync_only:
        print("🔁 Sync-only mode: copying files...")
        step_copy([], lang)
        _record_install_meta()
        print("✅ Sync done. Restart the MCP host (OpenCode session or Zed window) to apply.")
        return 0

    _box(
        "",
        [
            (C.CYN, f"{C.B}{_tr('title', lang)}{C.R}"),
            (C.D, f"  {PROJECT_ROOT.name}  |  Python {sys.version[:5]}"),
        ],
        C.CYN,
    )

    ok_count = skip_count = fail_count = 0
    t0 = time.time()
    compact = "--verbose" not in sys.argv and "-v" not in sys.argv
    auto_yes = "--yes" in sys.argv or "-y" in sys.argv

    for n, name, fn in STEPS:
        title = _tr(name.replace("step_", "chk_"), lang)
        label = f"{_tr('step', lang)} {n + 1}/{TOTAL_STEPS}: {title}"
        lines: list[tuple[str, str]] = []
        max_retries = 2
        step_status = "ok"

        # auto_yes means "no retry prompts", not "no steps": a zero-trip range()
        # used to fall through to the for/else branch and mark every step failed
        # without executing it (found 2026-11-12 by a clean-room install).
        for attempt in range(1 if auto_yes else max_retries + 1):
            try:
                fn(lines, lang)
                if compact:
                    _line("\u2713", label, lines[0][1] if lines else "", C.GRN)
                    sys.stdout.write("\n")
                else:
                    _box(label, lines, C.GRN)
                ok_count += 1
                break
            except Exception as e:
                err_msg = str(e).split("\n")[0][:60]
                if auto_yes:
                    lines.append((C.RED, f"\u2718 {err_msg}"))
                    _line("\u2718", label, err_msg, C.RED)
                    sys.stdout.write("\n")
                    step_status = "fail"
                    break

                if attempt < max_retries:
                    lines.append((C.YEL, f"\u26a0 {err_msg}"))
                    _line("\u26a0", label, err_msg, C.YEL) if compact else _box(label, lines, C.YEL)
                    ch = input(f"\n  {C.B}[r]etry / [s]kip / [c]ancel{C.R}: ").strip().lower()
                    if ch == "s":
                        step_status = "skip"
                        break
                    if ch == "c":
                        sys.stdout.write(f"\n  {C.RED}Aborted.{C.R}\n")
                        return
                else:
                    lines.append((C.RED, f"\u2718 {err_msg}"))
                    if compact:
                        _line("\u2718", label, err_msg, C.RED)
                        sys.stdout.write("\n")
                    else:
                        _box(label, lines, C.RED)
                    ch = input(f"\n  {C.B}[s]kip / [c]ancel{C.R}: ").strip().lower()
                    if ch == "s":
                        step_status = "skip"
                        break
                    sys.stdout.write(f"\n  {C.RED}Aborted.{C.R}\n")
                    return
        else:
            step_status = "fail"

        if step_status == "skip":
            skip_count += 1
        elif step_status == "fail":
            fail_count += 1

    elapsed = time.time() - t0
    has_err = fail_count > 0

    _record_install_meta()

    status_line = f"{C.B}{'⚠' if has_err else '✓'} {_tr('done_all', lang)}  ({elapsed:.0f}s){C.R}"
    summary = [
        (C.RED if has_err else C.GRN, status_line),
        (C.YEL if has_err else C.D, f"{ok_count} ok, {skip_count} skipped, {fail_count} failed"),
        (C.D, f"  {_tr('next', lang)}:"),
        (C.D, f"  1. {_tr('restart', lang)}"),
        (C.D, f"  2. {_tr('wait_idx', lang)}"),
        (C.D, f"  3. {_tr('start_code', lang)}"),
    ]
    _box(_tr("done_all", lang), summary, C.RED if has_err else C.GRN)
    print(f"\n  {C.D}Extension: {ZED_EXT_DIR}{C.R}")
    print(f"  {C.D}Python:    {PYTHON_EXE}{C.R}")
    print()
    # Ненулевой код при провале шага: раньше exit code всегда был 0 (2026-11-14).
    return 1 if has_err else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print(f"\n  {C.RED}Aborted by user.{C.R}")
        sys.exit(1)
