"""Describe the committed diff for an independent reviewer, without sending anything."""
import argparse
from pathlib import Path
import shutil
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def git(*args):
    executable = shutil.which("git")
    if not executable:
        raise SystemExit("Git is required on PATH")
    return subprocess.check_output(
        [executable, "-c", "core.quotepath=false", *args], cwd=ROOT, encoding="utf-8"
    ).strip()


def commit(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args()
    if git("status", "--porcelain"):
        parser.error("Commit or set aside local changes before preparing the packet.")
    head = commit("HEAD")
    base = git("merge-base", commit(args.base), head)
    if base == head:
        parser.error("No commits to review against this base.")
    files = git("diff", "--name-status", "--no-renames", base, head)
    print("# Независимое ревью")
    print("Общая база", base)
    print("Проверяемая версия", head)
    print("\nИзменённые файлы")
    for line in files.splitlines():
        print("    " + line)
    print("\nПолный diff")
    print(f"    git diff --no-ext-diff --no-textconv {base} {head}")
    print("\nПриложите исходную задачу, критерии, ограничения и ссылку на проверки.")
    print("Порядок ревью и формат решения — docs/review.md. Вердикт заполняет проверяющий.")


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
