#!/bin/sh
set -eu
repo_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" && pwd)
exec python3 - "$repo_dir" "$@" <<'PY'
import argparse
import os
from pathlib import Path
import shutil
import sys

if sys.version_info < (3, 9):
    raise SystemExit("Python >= 3.9 is required.")

repo = Path(sys.argv[1])
parser = argparse.ArgumentParser(description="Install the im-copilot skill across local agent skill directories.")
parser.add_argument("--skill-dir", action="append", type=Path, help="Target skills root directory (repeatable).")
parser.add_argument("--dry-run", action="store_true", help="Preview target directories without modifying files.")
parser.add_argument(
    "--remove-legacy",
    action="store_true",
    help="Remove legacy dingtalk-group-copilot directories in the same target skill roots.",
)
args = parser.parse_args(sys.argv[2:])

home = Path.home()
codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
roots = [home / ".agents", codex_home, home / ".claude", home / ".cursor", home / ".gemini" / "antigravity"]
available = [root / "skills" for root in roots if root.is_dir()]
destinations = args.skill_dir or available or [home / ".agents" / "skills"]
resolved_roots = sorted({root.expanduser().resolve() for root in destinations})

for root in resolved_roots:
    print(f"Skill: {root / 'im-copilot'}")
    if args.remove_legacy and (root / "dingtalk-group-copilot").exists():
        print(f"Remove legacy: {root / 'dingtalk-group-copilot'}")

if args.dry_run:
    raise SystemExit(0)

ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", ".DS_Store")

for root in resolved_roots:
    target = root / "im-copilot"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(repo / "SKILL.md", target / "SKILL.md")

    for sub in ("references", "scripts"):
        src_sub = repo / sub
        dst_sub = target / sub
        if dst_sub.exists():
            shutil.rmtree(dst_sub)
        shutil.copytree(src_sub, dst_sub, ignore=ignore)

    for py_file in (target / "scripts").glob("*.py"):
        py_file.chmod(0o755)

    if args.remove_legacy:
        legacy = root / "dingtalk-group-copilot"
        if legacy.exists():
            shutil.rmtree(legacy)
PY
