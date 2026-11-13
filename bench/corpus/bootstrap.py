#!/usr/bin/env python3
"""Clone benchmark repositories and prepare one isolated venv per repository.

Run from anywhere:
    python bench/corpus/bootstrap.py
    python bench/corpus/bootstrap.py --names iniconfig tomli
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
CORPUS_SPEC = os.path.join(HERE, "corpus.json")
REPOS_DIR = os.path.join(HERE, "repos")
VENVS_DIR = os.path.join(HERE, "venvs")


def _load_specs(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, list):
        raise ValueError("corpus.json must contain a JSON array")
    return data


def _run(
    cmd: list[str],
    *,
    cwd: str | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=not check,
        check=check,
    )


def _has_revision(repo: str, revision: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", repo, "cat-file", "-e", f"{revision}^{{commit}}"],
        capture_output=True, text=True, check=False)
    return proc.returncode == 0


# 若固定 revision 不在本地,先尝试浅 fetch 再完整 fetch origin;
# 仍找不到则抛错,避免静默使用漂移的仓库状态。
def _ensure_revision(repo: str, spec: dict[str, Any]) -> None:
    revision = spec.get("revision")
    if not revision or _has_revision(repo, str(revision)):
        return
    _run(["git", "-C", repo, "fetch", "--depth", "1", "origin",
          str(revision)], check=False)
    if not _has_revision(repo, str(revision)):
        _run(["git", "-C", repo, "fetch", "origin", str(revision)],
             check=False)
    if not _has_revision(repo, str(revision)):
        raise RuntimeError(f"pinned revision not found: {revision}")


# 复用已有 checkout;refresh 时 fetch 并 reset 到 origin/HEAD,缺失时
# 按配置深度浅克隆,最后确保 pinned revision 存在。
def _ensure_repo(spec: dict[str, Any], *, refresh: bool) -> str:
    name = str(spec["name"])
    url = str(spec["url"])
    depth = int(spec.get("depth", 80))
    dest = os.path.join(REPOS_DIR, name)
    if os.path.isdir(os.path.join(dest, ".git")):
        if refresh:
            _run(["git", "-C", dest, "fetch", "--depth", str(depth), "origin"])
            _run(["git", "-C", dest, "reset", "--hard", "origin/HEAD"])
        _ensure_revision(dest, spec)
        return dest
    if os.path.exists(dest):
        shutil.rmtree(dest)
    os.makedirs(REPOS_DIR, exist_ok=True)
    _run([
        "git", "clone", "-q", "--depth", str(depth), url, dest,
    ])
    _ensure_revision(dest, spec)
    return dest


def _venv_python(venv_dir: str) -> str:
    if os.name == "nt":
        return os.path.join(venv_dir, "Scripts", "python.exe")
    return os.path.join(venv_dir, "bin", "python")


# 为每个语料仓库准备独立 venv,固定安装 pytest/coverage/pydantic;
# recreate 会重建目录,skip_install 只确保解释器存在,额外 pip_install
# 在仓库目录内执行以支持项目本地依赖。
def _ensure_venv(
    spec: dict[str, Any],
    *,
    recreate: bool,
    skip_install: bool,
) -> str:
    name = str(spec["name"])
    venv_dir = os.path.join(VENVS_DIR, name)
    python = _venv_python(venv_dir)
    if recreate and os.path.isdir(venv_dir):
        shutil.rmtree(venv_dir)
    if not os.path.isfile(python):
        os.makedirs(VENVS_DIR, exist_ok=True)
        _run([sys.executable, "-m", "venv", "--system-site-packages", venv_dir])
    if skip_install:
        return python
    packages = [
        "-m", "pip", "install", "--disable-pip-version-check", "-q",
        "pytest", "coverage", "pydantic",
    ]
    _run([python, *packages])
    extra = spec.get("pip_install") or []
    if isinstance(extra, list) and extra:
        _run(
            [python, "-m", "pip", "install", "--disable-pip-version-check",
             "-q", *[str(item) for item in extra]],
            cwd=os.path.join(REPOS_DIR, name),
        )
    return python


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", default=CORPUS_SPEC)
    parser.add_argument("--names", nargs="*", help="subset of repo names")
    parser.add_argument("--refresh", action="store_true",
                        help="fetch and reset existing checkouts")
    parser.add_argument("--recreate-venvs", action="store_true")
    parser.add_argument("--skip-install", action="store_true")
    args = parser.parse_args(argv)

    specs = _load_specs(args.spec)
    wanted = set(args.names or [])
    results: dict[str, str] = {}
    errors: dict[str, str] = {}
    for spec in specs:
        name = str(spec["name"])
        if wanted and name not in wanted:
            continue
        try:
            repo = _ensure_repo(spec, refresh=args.refresh)
            python = _ensure_venv(
                spec, recreate=args.recreate_venvs,
                skip_install=args.skip_install)
            results[name] = json.dumps({"repo": repo, "python": python})
            print(f"[ok] {name}: {repo} | {python}")
        except subprocess.CalledProcessError as exc:
            errors[name] = (
                f"rc={exc.returncode}: {(exc.stdout or '')[-500:]}"
                f"{(exc.stderr or '')[-500:]}")
            print(f"[error] {name}: {errors[name]}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001
            errors[name] = f"{type(exc).__name__}: {exc}"
            print(f"[error] {name}: {errors[name]}", file=sys.stderr)
    print(json.dumps({"ok": sorted(results), "errors": errors}, indent=1))
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
