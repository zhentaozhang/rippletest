#!/usr/bin/env python3
"""Build a real-commit selection manifest from bench/corpus/corpus.json.

Requires bench/corpus/repos and bench/corpus/venvs from bootstrap.py.
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
CORPUS_SPEC = os.path.join(HERE, "corpus.json")
DEFAULT_OUT = os.path.join(HERE, "generated", "real_manifest.jsonl")


def _run(repo: str, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def _load_specs(path: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    return data if isinstance(data, list) else []


# 按测试文件名前缀/后缀与目录名启发式识别测试文件。
def _is_test_path(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    basename = os.path.basename(normalized)
    return (
        basename.startswith("test_")
        or basename.endswith("_test.py")
        or "tests" in parts
        or "testing" in parts
        or "test" in parts
    )


def _repo_head(repo: str) -> str:
    return _run(repo, "rev-parse", "HEAD").strip()


# 在最近 scan 个非 merge 提交中按路径历史筛选,并配对父提交;没有父提交
# 的根提交跳过。
def _candidate_commits(
    repo: str,
    paths: list[str],
    *,
    scan: int,
) -> list[tuple[str, str]]:
    args = ["log", "--no-merges", "--format=%H", "-n", str(scan)]
    if paths:
        args.extend(["--", *paths])
    commits = [line.strip() for line in _run(repo, *args).splitlines() if line.strip()]
    out: list[tuple[str, str]] = []
    for head in commits:
        parent = _run(repo, "rev-parse", "--verify", f"{head}^").strip()
        if parent:
            out.append((parent, head))
    return out


# 查看提交涉及的文件:必须包含 select_paths 下的 .py 源文件,再按是否
# 同时改到测试文件分为 real_with_tests/real_source_only,否则归为 other。
def _category(repo: str, head: str, paths: list[str]) -> str:
    files = [
        path for path in _run(
            repo, "diff-tree", "--no-commit-id", "--name-only", "-r", head
        ).splitlines() if path
    ]
    test_files = [
        path for path in files
        if path.startswith(("tests/", "testing/", "test/"))
        or os.path.basename(path).startswith("test_")
    ]
    source_files = [
        path for path in files
        if path.endswith(".py") and any(
            path == prefix or path.startswith(prefix + "/")
            for prefix in paths)
    ]
    if not source_files:
        return "other"
    return "real_with_tests" if test_files else "real_source_only"


# 保守判定提交属于 function_only 还是 module_or_signature:任何无法解析、
# 签名/装饰器/模块级变化、新符号、memoized 函数或非 Python 变更都按
# module_or_signature 处理;仅新增注释/空行可忽略。
def _manifest_scope(repo: str, base: str, head: str, paths: list[str]) -> str:
    """Roughly classify a commit as function-only or module/signature.

    This is intentionally conservative: anything that cannot be proven to be
    a function-body edit is treated as module_or_signature.
    """
    import ast

    sys.path.insert(0, os.path.dirname(os.path.dirname(
        os.path.dirname(os.path.abspath(__file__)))))
    from rippletest.core import astmap, resolve

    diff_text = subprocess.run(
        ["git", "-C", repo, "diff", "--unified=0", base, head, "--", *paths],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        check=False,
    ).stdout
    changed: dict[str, dict[str, set[int]]] = {}
    current = ""
    for raw in diff_text.splitlines():
        if raw.startswith("+++ b/"):
            current = raw[6:]
            changed.setdefault(current, {"mod": set(), "ins": set()})
            continue
        if raw.startswith("--- "):
            continue
        if raw.startswith("@@"):
            parts = raw.split("@@", 2)
            if len(parts) < 3:
                continue
            try:
                old_part, new_part = parts[1].strip().split(" ")
                old_start = int(old_part.split(",")[0].lstrip("-"))
                new_start = int(new_part.split(",")[0].lstrip("+"))
            except (ValueError, IndexError):
                continue
            old_count = 1
            new_count = 1
            if "," in old_part:
                old_count = int(old_part.split(",", 1)[1].lstrip("+"))
            if "," in new_part:
                new_count = int(new_part.split(",", 1)[1].lstrip("+"))
            bucket = changed.setdefault(current, {"mod": set(), "ins": set()})
            if old_count == 0:
                bucket["ins"].update(range(new_start, new_start + new_count))
            elif new_count == 0:
                bucket["mod"].update(range(old_start, old_start + old_count))
            else:
                bucket["mod"].update(range(old_start, old_start + old_count))
                bucket["ins"].update(range(new_start, new_start + new_count))
    if not changed:
        return "no_python_changes"
    for path, kinds in changed.items():
        if not path.endswith(".py"):
            return "module_or_signature"
        if not kinds["mod"] and not kinds["ins"]:
            continue
        old = subprocess.run(
            ["git", "-C", repo, "show", f"{base}:{path}"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
        new = subprocess.run(
            ["git", "-C", repo, "show", f"{head}:{path}"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
        if old.returncode != 0 or new.returncode != 0:
            return "module_or_signature"
        try:
            old_tree = ast.parse(old.stdout)
            new_tree = ast.parse(new.stdout)
            old_map = astmap.qualnames_by_line(old.stdout)
            new_map = astmap.qualnames_by_line(new.stdout)
        except (SyntaxError, ValueError):
            return "module_or_signature"
        old_decorators = resolve._collect_decorator_lines(
            old.stdout, old_tree)
        old_signatures = resolve._collect_signature_lines(
            old.stdout, old_tree)
        new_signatures = resolve._collect_signature_lines(
            new.stdout, new_tree)
        new_decorators = resolve._collect_decorator_lines(
            new.stdout, new_tree)
        old_memoized = resolve._collect_memoized_names(old.stdout, old_tree)
        new_memoized = resolve._collect_memoized_names(new.stdout, new_tree)
        old_qualnames = set(old_map.values())
        changed_qualnames: set[str] = set()
        for line in kinds["mod"]:
            qualname = old_map.get(line)
            if (line in old_signatures or line in old_decorators
                    or qualname is None):
                return "module_or_signature"
            changed_qualnames.add(qualname)
        for line in kinds["ins"]:
            lines = new.stdout.splitlines()
            text = lines[line - 1].strip() if 1 <= line <= len(lines) else ""
            if not text or text.startswith("#"):
                continue
            qualname = new_map.get(line)
            if (line in new_signatures or line in new_decorators
                    or qualname is None):
                return "module_or_signature"
            if qualname not in old_qualnames:
                return "module_or_signature"
            changed_qualnames.add(qualname)
        if (changed_qualnames & old_memoized
                or changed_qualnames & new_memoized):
            return "module_or_signature"
    return "function_only"


# 在隔离 worktree 中以受控 PYTHONPATH 和禁用字节码环境运行 base 提交的
# pytest,返回是否通过;无论结果如何都在 finally 清理 worktree。
def _base_passes(
    repo: str,
    base: str,
    spec: dict[str, Any],
    python: str,
) -> bool:
    """Return True if the base commit's test suite passes in the repo venv."""
    tmp = tempfile.mkdtemp(prefix="ripple-mf-")
    wt = os.path.join(tmp, "wt")
    try:
        add = subprocess.run(
            ["git", "-C", repo, "worktree", "add", "--detach", "--force",
             wt, base],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", check=False,
        )
        if add.returncode != 0:
            return False
        source_rel = str(spec.get("source_rel", "."))
        paths: list[str] = []
        if os.path.isdir(os.path.join(wt, source_rel)):
            paths.append(os.path.join(wt, source_rel))
        for entry in spec.get("pythonpath", []) or []:
            candidate = os.path.join(wt, str(entry))
            if os.path.isdir(candidate):
                paths.append(candidate)
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env.pop("PYTEST_ADDOPTS", None)
        if paths:
            env["PYTHONPATH"] = os.pathsep.join(paths)
        else:
            env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [python, "-m", "pytest", "-q", "--disable-warnings"],
            cwd=wt, env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace",
            timeout=float(spec.get("timeout", 120)),
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        subprocess.run(
            ["git", "-C", repo, "worktree", "remove", "--force", wt],
            capture_output=True, check=False,
        )
        shutil.rmtree(tmp, ignore_errors=True)


# 扫描每个语料仓库的候选提交,按 category/source_only/scope 过滤并可选用
# _base_passes 校验基线;每个仓库最多输出 per_repo 条,repo/python 写成
# 相对输出 manifest 目录的路径。
def build_manifest(
    specs: list[dict[str, Any]],
    out_path: str,
    *,
    per_repo: int = 6,
    scan: int = 60,
    names: set[str] | None = None,
    source_only: bool = False,
    scope: str | None = None,
    validate_base: bool = False,
) -> list[dict[str, Any]]:
    out_dir = os.path.dirname(os.path.abspath(out_path))
    os.makedirs(out_dir, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for spec in specs:
        name = str(spec["name"])
        if names and name not in names:
            continue
        repo = os.path.abspath(os.path.join(HERE, "repos", name))
        python = os.path.abspath(os.path.join(
            HERE, "venvs", name,
            "Scripts" if os.name == "nt" else "bin",
            "python.exe" if os.name == "nt" else "python"))
        if not os.path.isdir(os.path.join(repo, ".git")):
            print(f"[skip] {name}: missing repo; run bootstrap.py")
            continue
        if not os.path.isfile(python):
            print(f"[skip] {name}: missing venv python; run bootstrap.py")
            continue
        paths = [str(path) for path in spec.get("select_paths", [])]
        selected = 0
        for base, head in _candidate_commits(repo, paths, scan=scan):
            category = _category(repo, head, paths)
            if category == "other":
                continue
            if source_only and category != "real_source_only":
                continue
            files = _run(
                repo, "diff", "--name-only", base, head, "--", *paths
            ).splitlines()
            py_files = [f for f in files if f.endswith(".py")]
            source_py = [f for f in py_files if not _is_test_path(f)]
            if not source_py:
                continue
            if source_only and any(_is_test_path(f) for f in files):
                continue
            change_scope = _manifest_scope(repo, base, head, source_py)
            if scope and change_scope != scope:
                continue
            if validate_base and not _base_passes(repo, base, spec, python):
                continue
            selected += 1
            rows.append({
                "case_id": f"{name}-{selected:03d}",
                "repo": os.path.relpath(repo, out_dir),
                "python": os.path.relpath(python, out_dir),
                "base": base,
                "head": head,
                "category": category,
                "origin": "real",
                "source_rel": spec.get("source_rel", "."),
                "pythonpath": spec.get("pythonpath", []),
                "pytest_args": spec.get("pytest_args", ["-q"]),
                "timeout": spec.get("timeout", 120),
                "change_scope": change_scope,
                **({"env": spec["env"]} if spec.get("env") else {}),
            })
            if selected >= per_repo:
                break
        print(f"[manifest] {name}: {selected} cases")
    with open(out_path, "w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    print(f"[manifest] wrote {len(rows)} cases -> {out_path}")
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--spec", default=CORPUS_SPEC)
    parser.add_argument("--out", default=DEFAULT_OUT)
    parser.add_argument("--per-repo", type=int, default=6)
    parser.add_argument("--scan", type=int, default=60)
    parser.add_argument("--names", nargs="*", help="subset of repo names")
    parser.add_argument("--source-only", action="store_true",
                        help="only include commits that do not change tests")
    parser.add_argument(
        "--scope", choices=("function_only", "module_or_signature"),
        help="only include commits with this change scope")
    parser.add_argument(
        "--validate-base", action="store_true",
        help="run the base commit's tests and skip baselines that fail")
    args = parser.parse_args(argv)
    build_manifest(
        _load_specs(args.spec),
        args.out,
        per_repo=args.per_repo,
        scan=args.scan,
        names=set(args.names) if args.names else None,
        source_only=args.source_only,
        scope=args.scope,
        validate_base=args.validate_base,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
