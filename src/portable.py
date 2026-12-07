"""让 hum2band 整体搬走后 .venv-omr 依然可用：自动修复 pyvenv.cfg 指向项目内 python311。"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

BASE_NAME = "python311"
VENV_NAMES = (".venv-omr",)
PATH_KEYS = ("home", "executable", "command")


def base_python(root: str = ROOT) -> str:
    return os.path.join(root, BASE_NAME, "python.exe")


def omr_python(root: str = ROOT) -> str:
    return os.path.join(root, ".venv-omr", "Scripts", "python.exe")


def _read_cfg(path: str) -> tuple[list[tuple[str, str]], list[str]]:
    pairs: list[tuple[str, str]] = []
    others: list[str] = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for raw in f:
            line = raw.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                others.append(line)
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                pairs.append((k.strip(), v.strip()))
            else:
                others.append(line)
    return pairs, others


def fix_venv(root: str = ROOT, venv_name: str = ".venv-omr") -> bool:
    cfg = os.path.join(root, venv_name, "pyvenv.cfg")
    venv_dir = os.path.join(root, venv_name)
    if not (os.path.isdir(venv_dir) and os.path.exists(cfg)):
        return False
    base = os.path.join(root, BASE_NAME)
    base_exe = os.path.join(base, "python.exe")
    if not os.path.exists(base_exe):
        return False

    want = {
        "home": base,
        "executable": base_exe,
        "command": f"{base_exe} -m venv {venv_dir}",
    }
    pairs, others = _read_cfg(cfg)
    changed = False
    new_pairs: list[tuple[str, str]] = []
    seen: set[str] = set()
    for k, v in pairs:
        seen.add(k)
        if k in want and v != want[k]:
            new_pairs.append((k, want[k]))
            changed = True
        else:
            new_pairs.append((k, v))
    for k in PATH_KEYS:
        if k not in seen:
            new_pairs.append((k, want[k]))
            changed = True

    if not changed:
        return False
    with open(cfg, "w", encoding="utf-8", newline="\n") as f:
        for k, v in new_pairs:
            f.write(f"{k} = {v}\n")
        for line in others:
            f.write(line + "\n")
    return True


def ensure() -> int:
    n = 0
    for name in VENV_NAMES:
        if fix_venv(ROOT, name):
            n += 1
    return n


if __name__ == "__main__":
    ensure()
    sys.exit(0)
