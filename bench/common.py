"""Shared git/worktree helpers for the evaluation benchmarks."""

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# 按仓库 realpath 分发锁:同一仓库的 worktree add/remove 需串行,
# 不同仓库可并行。
class RepoLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def get(self, repo: str) -> threading.Lock:
        real = os.path.realpath(repo)
        with self._guard:
            return self._locks.setdefault(real, threading.Lock())


_REPO_LOCKS = RepoLocks()


# 统一以 utf-8(替换非法字节)捕获 git 输出,不抛 CalledProcessError,
# 由调用方检查 returncode。
def run_git(
    repo: str,
    *args: str,
    timeout: float = 120.0,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def resolve_commit(repo: str, ref: str) -> str:
    proc = run_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if proc.returncode != 0:
        raise ValueError(
            f"cannot resolve commit {ref!r} in {repo}: {proc.stderr.strip()}")
    return proc.stdout.strip()


# 创建/移除 detached worktree 都在仓库级锁内完成,避免并发 git worktree
# 元数据更新冲突;remove 失败仍清理目录。
def add_worktree(repo: str, path: str, commit: str) -> None:
    with _REPO_LOCKS.get(repo):
        proc = run_git(
            repo, "worktree", "add", "--detach", "--force", path, commit)
        if proc.returncode != 0:
            raise RuntimeError(
                f"git worktree add failed for {commit[:12]} in {repo}: "
                f"{proc.stderr.strip()}")


def remove_worktree(repo: str, path: str) -> None:
    with _REPO_LOCKS.get(repo):
        try:
            run_git(repo, "worktree", "remove", "--force", path)
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(path, ignore_errors=True)


# 构造隔离子进程环境:清除 PYTEST_ADDOPTS 和外部 RIPPLE_* 变量,
# 将 extra_pythonpath 放在既有 PYTHONPATH 前;env_extra 中的 PYTHONPATH
# 追加到已有值后,非字符串键值直接忽略。
def base_env(
    *,
    extra_pythonpath: list[str] | None = None,
    env_extra: dict[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.pop("PYTEST_ADDOPTS", None)
    for key in list(env):
        if key.startswith("RIPPLE_"):
            env.pop(key, None)
    paths = [
        path for path in [*(extra_pythonpath or []), env.get("PYTHONPATH", "")]
        if path
    ]
    if paths:
        env["PYTHONPATH"] = os.pathsep.join(paths)
    else:
        env.pop("PYTHONPATH", None)
    if env_extra:
        for key, value in env_extra.items():
            if not isinstance(key, str) or not isinstance(value, str):
                continue
            if key == "PYTHONPATH" and env.get("PYTHONPATH"):
                env[key] = env[key] + os.pathsep + value
            else:
                env[key] = value
    return env


# 在给定 base worktree 里用隔离环境运行 rippletest record;超时统一映射为
# 124,返回 (returncode, 耗时, 末尾输出) 供基准错误分类。
def record_base(
    base_wt: str,
    *,
    source_rel: str | None,
    timeout: float,
    pythonpath: list[str] | None = None,
    python_executable: str | None = None,
    env_extra: dict[str, str] | None = None,
    extra_pythonpath: list[str] | None = None,
) -> tuple[int, float, str]:
    cmd = [
        python_executable or sys.executable,
        "-m",
        "rippletest",
        "record",
    ]
    if source_rel:
        cmd.extend(["--source", source_rel])
    env = base_env(
        extra_pythonpath=[
            *(pythonpath or []), REPO_ROOT, *(extra_pythonpath or [])],
        env_extra=env_extra,
    )
    start = time.perf_counter()
    try:
        proc = subprocess.run(
            cmd,
            cwd=base_wt,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return 124, time.perf_counter() - start, "record timed out"
    return (
        proc.returncode,
        time.perf_counter() - start,
        (proc.stdout + proc.stderr)[-4000:],
    )


# 读取 JSONL manifest 并校验 repo/base/head;相对 repo、patch 和带路径
# 分隔符的 python 路径按 manifest 所在目录解析,缺省 case_id 自动编号。
def load_manifest(path: str) -> list[dict[str, Any]]:
    manifest_dir = os.path.dirname(os.path.abspath(path))
    rows: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for lineno, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"manifest line {lineno}: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"manifest line {lineno}: expected object")
            for key in ("repo", "base", "head"):
                if not row.get(key):
                    raise ValueError(
                        f"manifest line {lineno}: missing {key}")
            repo = str(row["repo"])
            if not os.path.isabs(repo):
                repo = os.path.join(manifest_dir, repo)
            row["repo"] = os.path.abspath(repo)
            patch = row.get("patch")
            if isinstance(patch, str) and patch:
                if not os.path.isabs(patch):
                    row["patch"] = os.path.join(manifest_dir, patch)
            python = row.get("python")
            if (isinstance(python, str) and python
                    and not os.path.isabs(python)
                    and (os.sep in python or "/" in python)):
                row["python"] = os.path.abspath(
                    os.path.join(manifest_dir, python))
            row.setdefault("case_id", f"case-{len(rows) + 1}")
            rows.append(row)
    return rows


# 从已有结果 JSONL 收集已完成 case_id 供 resume 跳过;坏行忽略,
# 缺失文件视为无已完成项。
def load_done(path: str) -> set[str]:
    done: set[str] = set()
    if not os.path.isfile(path):
        return done
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and row.get("case_id"):
                done.add(str(row["case_id"]))
    return done


# 多线程写结果时在共享锁内追加并 flush,防止 JSONL 行交错。
def append_row(path: str, row: dict[str, Any], lock: threading.Lock) -> None:
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with lock:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()


# 线性插值百分位数;空列表返回 0.0。
def percentile(values: list[float], q: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q / 100.0
    lo = int(pos)
    hi = min(lo + 1, len(ordered) - 1)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (pos - lo)
