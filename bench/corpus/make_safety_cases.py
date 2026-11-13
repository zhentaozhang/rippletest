#!/usr/bin/env python3
"""Generate reproducible synthetic failure patches from corpus safety mutations."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from bench.common import base_env  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
CORPUS_SPEC = os.path.join(HERE, "corpus.json")
DEFAULT_OUT = os.path.join(HERE, "generated", "safety_manifest.jsonl")
DEFAULT_PATCH_DIR = os.path.join(HERE, "generated", "patches")


def _run(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _load_specs(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, list) else []


def _python_path(name: str) -> str:
    return os.path.abspath(os.path.join(
        HERE, "venvs", name,
        "Scripts" if os.name == "nt" else "bin",
        "python.exe" if os.name == "nt" else "python"))


# 对每个语料仓库的 safety_mutations 在临时 detached worktree 中替换源码,
# 生成二进制 git diff 作为补丁;verify 时应用后跑 pytest,只保留返回码 1
# 的补丁,最后把相对 manifest 目录的路径写入 JSONL。
def generate(
    specs: list[dict[str, Any]],
    out_path: str,
    *,
    patch_dir: str,
    verify: bool,
    names: set[str] | None = None,
) -> list[dict[str, Any]]:
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(patch_dir, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for spec in specs:
        name = str(spec["name"])
        if names and name not in names:
            continue
        mutations = spec.get("safety_mutations") or []
        if not isinstance(mutations, list) or not mutations:
            continue
        repo = os.path.abspath(os.path.join(HERE, "repos", name))
        python = _python_path(name)
        if not os.path.isdir(os.path.join(repo, ".git")):
            print(f"[skip] {name}: missing repo; run bootstrap.py")
            continue
        if not os.path.isfile(python):
            print(f"[skip] {name}: missing venv python; run bootstrap.py")
            continue
        head = _run(["git", "-C", repo, "rev-parse", "HEAD"]).stdout.strip()
        if not head:
            print(f"[skip] {name}: cannot resolve HEAD")
            continue
        for idx, mutation in enumerate(mutations, 1):
            rel_path = str(mutation["path"])
            old = str(mutation["old"])
            new = str(mutation["new"])
            tmp = tempfile.mkdtemp(prefix=f"ripple-safety-{name}-")
            wt = os.path.join(tmp, "wt")
            added = False
            try:
                add = _run([
                    "git", "-C", repo, "worktree", "add", "--detach", "--force",
                    wt, head,
                ])
                if add.returncode != 0:
                    raise RuntimeError(add.stderr.strip())
                added = True
                path = os.path.join(wt, rel_path)
                with open(path, encoding="utf-8") as handle:
                    source = handle.read()
                if old not in source:
                    raise ValueError(
                        f"mutation text not found in {rel_path} at {head[:8]}")
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(source.replace(old, new, 1))
                diff = _run(["git", "-C", wt, "diff", "--binary"])
                if diff.returncode != 0 or not diff.stdout:
                    raise RuntimeError(diff.stderr.strip() or "empty diff")
                patch_name = f"{name}{'' if len(mutations) == 1 else idx}.patch"
                patch_path = os.path.join(patch_dir, patch_name)
                with open(patch_path, "w", encoding="utf-8") as handle:
                    handle.write(diff.stdout)
                # verify 要求变异后的测试套件失败(rc=1),否则删除补丁并跳过。
                if verify:
                    source_rel = str(spec.get("source_rel", "."))
                    pythonpath = spec.get("pythonpath") or []
                    env = base_env(extra_pythonpath=[
                        os.path.join(wt, part) for part in pythonpath])
                    if source_rel not in (".", "", None):
                        env["PYTHONPATH"] = os.pathsep.join(
                            [os.path.join(wt, source_rel),
                             env.get("PYTHONPATH", "")
                             if env.get("PYTHONPATH") else ""]
                        ).strip(os.pathsep)
                    proc = _run(
                        [python, "-m", "pytest", "-q"],
                        cwd=wt,
                        env=env,
                        timeout=float(spec.get("timeout", 120)),
                    )
                    if proc.returncode != 1:
                        print(
                            f"[skip] {name}: mutation did not produce test "
                            f"failure (rc={proc.returncode})",
                            file=sys.stderr,
                        )
                        os.remove(patch_path)
                        continue
                # base/head 都指向同一 HEAD,重放时通过 patch 注入变异。
                rows.append({
                    "case_id": f"safety-{name}" + (
                        "" if len(mutations) == 1 else f"-{idx}"),
                    "repo": os.path.relpath(repo, out_dir),
                    "python": os.path.relpath(python, out_dir),
                    "base": head,
                    "head": head,
                    "category": "synthetic_regression",
                    "origin": "synthetic",
                    "rule": "function_body",
                    "patch": os.path.relpath(patch_path, out_dir),
                    "source_rel": spec.get("source_rel", "."),
                    "pythonpath": spec.get("pythonpath", []),
                    "pytest_args": ["-q"],
                    "timeout": spec.get("timeout", 120),
                    **({"env": spec["env"]} if spec.get("env") else {}),
                })
                print(f"[safety] {name}: {patch_name}")
            except Exception as exc:  # noqa: BLE001
                print(f"[error] {name}: {type(exc).__name__}: {exc}",
                      file=sys.stderr)
            finally:
                if added:
                    _run([
                        "git", "-C", repo, "worktree", "remove", "--force", wt,
                    ])
                shutil.rmtree(tmp, ignore_errors=True)
    with open(out_path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[safety] wrote {len(rows)} cases -> {out_path}")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", default=CORPUS_SPEC)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--patch-dir", default=DEFAULT_PATCH_DIR)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--names", nargs="*")
    args = parser.parse_args(argv)
    generate(
        _load_specs(args.spec),
        args.out,
        patch_dir=args.patch_dir,
        verify=args.verify,
        names=set(args.names) if args.names else None,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
