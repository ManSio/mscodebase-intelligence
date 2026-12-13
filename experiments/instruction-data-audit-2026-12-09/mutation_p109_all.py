"""Reproducible mutation proof for the P-109 boundary guards (16 mutations).

Every case mutates one guard, runs the named test(s), requires a non-zero exit
and restores the original bytes. A green test after mutation means the test is
empty. Run from any cwd with the project's Python:

    py -3.10 experiments/instruction-data-audit-2026-12-09/mutation_p109_all.py

The two raw-UNC guards are only load-bearing on Python 3.10/3.11: on 3.14
`resolve()` normalises `//server/share` itself, so those two mutations may stay
green there. Run with 3.10/3.11 to get MUTATIONS_RED 16/16.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = Path(sys.executable)
FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)
NL = chr(10)

MUTS = [
    # Wave 7
    ("explicit project override guard", "src/core/project_resolution.py",
     "if is_forbidden_root(resolved):" + NL + "        logger.warning(",
     "if False:" + NL + "        logger.warning(",
     ["tests/test_root_guards.py::test_explicit_project_path_cannot_be_system_root"]),
    ("install clean guard", "install.py",
     'from src.core.utils.path_safety import is_forbidden_root' + NL + NL +
     '    if is_forbidden_root(resolved):' + NL + '        return "system or foreign root"',
     'from src.core.utils.path_safety import is_forbidden_root' + NL + NL +
     '    if False:' + NL + '        return "system or foreign root"',
     ["tests/test_root_guards.py::test_clean_refuses_foreign_root"]),
    ("trusted roots guard", "src/core/trust_boundary.py",
     "if is_forbidden_root(expanded):", "if False:",
     ["tests/test_root_guards.py::test_trusted_roots_skip_foreign_profiles"]),
    ("safe_expanduser wraps", "src/core/utils/path_safety.py",
     "except (OSError, RuntimeError, ValueError) as exc:", "except OSError as exc:",
     ["tests/test_root_guards.py::test_safe_expanduser_wraps_runtime_error"]),
    ("canonical change key", "src/sync/server.py",
     "self._buffer.update(str(resolved), content, version, canonical=True)",
     "self._buffer.update(ap, content, version, canonical=True)",
     ["tests/test_live_sync_server.py::test_change_uses_canonical_key_flag"]),
    # Wave 8 — all four Zed exits share this chokepoint
    ("resolver chokepoint", "src/core/project_resolution.py",
     "if is_forbidden_root(p):", "if False:",
     [
         "tests/test_root_guards.py::test_zed_literal_cannot_register_system_root",
         "tests/test_root_guards.py::test_active_workspace_cannot_register_system_root",
         "tests/test_root_guards.py::test_zed_db_cannot_register_system_root",
         "tests/test_root_guards.py::test_zed_worktree_env_cannot_register_system_root",
     ]),
    ("trust UNKNOWN fail-closed", "src/core/trust_boundary.py",
     "return classify(root, session_root) != TrustLevel.TRUSTED",
     "return classify(root, session_root) == TrustLevel.UNTRUSTED",
     ["tests/test_root_guards.py::test_unknown_trust_level_is_untrusted"]),
    ("doctor CLI refusal", "install.py",
     'except ValueError as exc:' + NL + '        print(f"❌ {exc}", file=sys.stderr)' + NL + '        return 2',
     'except ValueError as exc:' + NL + '        raise Exception(exc)',
     ["tests/test_root_guards.py::test_doctor_cli_refuses_forbidden_data_root"]),
    ("docs username guard", "KNOWN_ISSUES.md",
     "POSIX `home-root/u1`", "POSIX `home-root/<" + "mis" + "ha>`",
     ["tests/test_no_personal_paths.py::test_no_personal_paths_in_docs"]),
    # Wave 9–10
    ("install root guard", "install.py",
     'return f"cannot expand MSCODEBASE_INSTALL_ROOT: {exc}"' + NL +
     "    if is_forbidden_root(resolved):",
     'return f"cannot expand MSCODEBASE_INSTALL_ROOT: {exc}"' + NL +
     "    if False:",
     ["tests/test_root_guards.py::test_install_root_refuses_foreign_root",
      "tests/test_root_guards.py::test_install_root_refuses_tilde_other"]),
    ("main refuses before modes", "install.py",
     "refusal = install_root_refusal()", 'refusal = ""',
     ["tests/test_root_guards.py::test_main_refuses_before_any_mode"]),
    ("ext_root source guard", "src/core/project_resolution.py",
     "if is_forbidden_root(candidate):", "if False:",
     ["tests/test_root_guards.py::test_ext_root_from_pythonpath_cannot_be_project",
      "tests/test_root_guards.py::test_telemetry_root_uses_safe_ext_root"]),
    ("_ext_root delete guard", "src/core/intelligence/tools_reg.py",
     "if is_forbidden_root(resolved):", "if False:",
     ["tests/test_root_guards.py::test_ext_root_env_cannot_be_delete_target"]),
    ("invalid PYTHONPATH fallback", "src/core/project_resolution.py",
     'except (OSError, ValueError, RuntimeError):' + NL + '        logger.warning("PYTHONPATH',
     'except OSError:' + NL + '        logger.warning("PYTHONPATH',
     ["tests/test_root_guards.py::test_ext_root_invalid_pythonpath_falls_back"]),
    # Wave 12 — cross-version findings (Python 3.10/3.11)
    ("forward-slash UNC raw guard", "src/core/utils/path_safety.py",
     'if os.name == "nt" and raw.startswith("//"):' + NL + '        return True',
     'if False:' + NL + '        return True',
     ["tests/test_root_guards.py::test_unc_root_is_forbidden[//server/share/project]",
      "tests/test_root_guards.py::test_unc_root_is_forbidden[//?/UNC/server/share/project]"]),
    ("grep_code raw guard", "src/mcp/tools/grep_tool.py",
     'if is_forbidden_root(raw_root):' + NL + '            return "grep_code: системный или чужой корень запрещён"',
     'if False:' + NL + '            return "grep_code: системный или чужой корень запрещён"',
     ["tests/test_root_guards.py::test_grep_code_rejects_unc_root"]),
]

red = 0
for title, rel, old, new, targets in MUTS:
    f = ROOT / rel
    original = f.read_bytes()
    crlf = b"\r\n" in original
    text = original.decode("utf-8").replace("\r\n", "\n")
    assert text.count(old) >= 1, f"{title}: needle absent"
    print(title, "needles:", text.count(old))
    try:
        mutated = text.replace(old, new, 1)
        if crlf:
            mutated = mutated.replace("\n", "\r\n")
        f.write_bytes(mutated.encode("utf-8"))
        cp = subprocess.run(
            [str(PY), "-X", "utf8", "-m", "pytest", "-q", *targets],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
            errors="replace", creationflags=FLAGS, timeout=180,
        )
        is_red = cp.returncode != 0
        red += int(is_red)
        print("  rc=", cp.returncode, "RED=", is_red)
        for line in cp.stdout.splitlines():
            if "FAILED" in line:
                print("   ", line.strip())
    finally:
        f.write_bytes(original)
        assert f.read_bytes() == original, f"{title}: byte restore failed"
print(f"MUTATIONS_RED {red}/{len(MUTS)}  ALL_RESTORED")
sys.exit(0 if red == len(MUTS) else 1)
