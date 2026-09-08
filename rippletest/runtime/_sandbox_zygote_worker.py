"""Persistent in-sandbox pytest zygote worker.

Launched once inside the OS sandbox (sandbox-exec / bwrap) per SandboxWorktree.
Pre-imports pytest, caches importlib.metadata.distributions(), and pre-loads
non-target pytest11 entry-point plugins ONCE before servicing requests via
os.fork(). Each forked child runs pytest.main() with Copy-on-Write memory,
clean sys.modules for target repo code, its own process group, and redirected
stdout/stderr files so child output cannot corrupt the control pipe.
"""

import importlib
import importlib.metadata
import importlib.util
import os
import sys


def _load_path_core():
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "_path_core.py")
    spec = importlib.util.spec_from_file_location("_ripple_path_core", path)
    if spec is None or spec.loader is None:
        raise ImportError("cannot load internal path helpers")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_PATH_CORE = _load_path_core()


def _early_option(argv: list[str], name: str) -> str | None:
    for idx, token in enumerate(argv):
        if token == name and idx + 1 < len(argv):
            return argv[idx + 1]
        if token.startswith(name + "="):
            return token.split("=", 1)[1]
    return None


# 在 import pytest/目标模块前调整 sys.path,隔离原仓库并优先沙箱 worktree 与
# source_rel;函数只依赖内置模块和 _PATH_CORE。
def _early_clean_sys_path(argv: list[str]) -> None:
    orig = _early_option(argv, "--orig-root")
    worktree = _early_option(argv, "--worktree-root")
    if not orig or not worktree:
        return
    source_rel = _early_option(argv, "--source-rel") or "."
    cleaned = _PATH_CORE.filter_sys_path(
        sys.path,
        orig_root=orig,
        worktree_root=worktree,
        tool_dir=os.path.dirname(os.path.abspath(__file__)),
    )
    worktree_real = os.path.realpath(worktree)
    cur = os.path.realpath(os.path.join(worktree_real, source_rel or "."))
    while (cur != worktree_real and cur.startswith(worktree_real + os.sep)
           and os.path.isdir(cur)
           and os.path.isfile(os.path.join(cur, "__init__.py"))):
        cur = os.path.dirname(cur)
    candidates: list[str] = []
    for candidate in (
        cur,
        os.path.realpath(os.path.join(worktree_real, "src")),
        worktree_real,
    ):
        if os.path.isdir(candidate) and candidate not in candidates:
            candidates.append(candidate)
    sys.path[:] = candidates + [
        entry for entry in cleaned if entry not in candidates]


_early_clean_sys_path(sys.argv[1:])

import argparse  # noqa: E402
import json  # noqa: E402
import signal  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402


# 通过文件路径加载沙箱内部辅助模块,避免 rippletest 包留在目标进程环境;
# 临时加入包根支持 rippletest.* 导入,加载后恢复 sys.path 并移除新产生的模块。
def _load_internal_module(module_name: str, *rel_parts: str):
    package_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        *rel_parts)
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load internal module {module_name}")
    module = importlib.util.module_from_spec(spec)
    before = set(sys.modules)
    added = package_root not in sys.path
    if added:
        sys.path.insert(0, package_root)
    try:
        spec.loader.exec_module(module)
    finally:
        if added:
            try:
                sys.path.remove(package_root)
            except ValueError:
                pass
        for name in list(sys.modules):
            if name not in before and (
                    name == "rippletest" or name.startswith("rippletest.")):
                sys.modules.pop(name, None)
    return module


_target_isolation = _load_internal_module(
    "_ripple_target_isolation", "runtime", "target_isolation.py")
_sandbox_pytest = _load_internal_module(
    "_ripple_sandbox_pytest", "runtime", "sandbox_pytest.py")
_sandbox_process = _load_internal_module(
    "_ripple_sandbox_process", "runtime", "sandbox_process.py")


def _prewarm_pytest(target_pkgs: set[str]) -> None:
    """Pre-cache importlib.metadata and load non-target pytest11 plugins."""
    try:
        from _pytest.config import default_plugins
        for name in default_plugins:
            mod_name = name if name.startswith("_pytest") else f"_pytest.{name}"
            try:
                importlib.import_module(mod_name)
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass

    autoload_disabled = (
        os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "")
        .strip().lower() not in ("", "0", "false")
    )
    if autoload_disabled:
        return

    try:
        cached_dists = tuple(importlib.metadata.distributions())
        orig_distributions = importlib.metadata.distributions

        def _cached_distributions(**kwargs):
            if not kwargs:
                return iter(cached_dists)
            return orig_distributions(**kwargs)

        importlib.metadata.distributions = _cached_distributions
        for dist in cached_dists:
            for ep in dist.entry_points:
                if ep.group != "pytest11":
                    continue
                top_pkg = ep.value.split(":", 1)[0].split(".", 1)[0]
                if top_pkg in target_pkgs or top_pkg == "rippletest":
                    continue
                try:
                    ep.load()
                except Exception:  # noqa: BLE001
                    continue
    except Exception:  # noqa: BLE001
        pass


def _apply_child_limits(
    cpu_limit: float,
    memory_limit_bytes: int,
    process_limit: int,
    open_file_limit: int,
    file_size_limit: int,
) -> None:
    ns = argparse.Namespace(
        cpu_limit=cpu_limit,
        memory_limit_bytes=memory_limit_bytes,
        process_limit=process_limit,
        open_file_limit=open_file_limit,
        file_size_limit=file_size_limit,
    )
    _sandbox_pytest._apply_resource_limits(ns)


# 子进程 setsid 后自成一个进程组;退出或超限时按组 SIGKILL,防止后代残留。
def _kill_child_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def _wait_child(
    pid: int, timeout: float | None, memory_limit_bytes: int = 0,
) -> tuple[int, bool]:
    deadline = (
        time.monotonic() + float(timeout)
        if timeout is not None and timeout > 0 else None
    )
    limit = int(memory_limit_bytes or 0)
    next_mem_check = time.monotonic() + (
        0.25 if sys.platform == "darwin" else 0.1)
    sleep_sec = 0.002
    # WNOHANG 轮询同时处理三类退出:子进程结束、整组 RSS 超限(137)、
    # 总超时(124 并标记 timed_out);Linux/macOS 采用不同的内存采样间隔。
    while True:
        done_pid, status = os.waitpid(pid, os.WNOHANG)
        if done_pid == pid:
            _kill_child_group(pid)
            if os.WIFEXITED(status):
                return os.WEXITSTATUS(status), False
            if os.WIFSIGNALED(status):
                return -os.WTERMSIG(status), False
            return 1, False
        now = time.monotonic()
        if limit > 0 and now >= next_mem_check:
            next_mem_check = now + 0.05
            try:
                rss = _sandbox_process._group_rss_bytes(pid)
            except Exception:  # noqa: BLE001
                rss = 0
            if rss > limit:
                _kill_child_group(pid)
                try:
                    os.waitpid(pid, 0)
                except ChildProcessError:
                    pass
                return 137, False
        if deadline is not None and now >= deadline:
            _kill_child_group(pid)
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
            return 124, True
        time.sleep(sleep_sec)
        if sleep_sec < 0.01:
            sleep_sec = min(0.01, sleep_sec * 1.5)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="_sandbox_zygote_worker.py")
    p.add_argument("--orig-root", required=True)
    p.add_argument("--worktree-root", required=True)
    p.add_argument("--source-rel", default=".")
    p.add_argument("--run-dir", required=True)
    p.add_argument("--target-pkg", action="append", default=[])
    p.add_argument("--expect-relpath", action="append", default=[])
    p.add_argument("--memory-limit-bytes", type=int, default=1024 * 1024 * 1024)
    p.add_argument("--process-limit", type=int, default=2048)
    p.add_argument("--open-file-limit", type=int, default=512)
    p.add_argument("--file-size-limit", type=int, default=64 * 1024 * 1024)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    orig_real = os.path.realpath(args.orig_root)
    worktree_real = os.path.realpath(args.worktree_root)
    _target_isolation.prepare_sys_path(orig_real, worktree_real, args.source_rel)
    target_pkgs = _target_isolation.detect_target_pkgs(
        worktree_real, args.source_rel, args.expect_relpath)
    target_pkgs.update(args.target_pkg)
    _target_isolation.install_meta_path_proxy(target_pkgs)
    _prewarm_pytest(target_pkgs)
    # 预加载若留下后台线程,fork 可能复制锁状态导致死锁;直接拒绝,
    # 由调用方回退到非 zygote 的沙箱执行。
    threads = threading.active_count()
    if threads > 1:
        sys.stdout.write(json.dumps({
            "ready": False,
            "reason": (
                f"pytest plugin prewarm started {threads - 1} background "
                "thread(s); refusing to fork"
            ),
        }) + "\n")
        sys.stdout.flush()
        return 0

    # 协议控制流使用复制出的 fd;fork 子进程会把 fd 1/2 重定向到每轮输出
    # 文件,只有父进程继续通过 ctrl_out 回复 JSON,避免普通输出污染协议。
    ctrl_fd = os.dup(1)
    ctrl_out = os.fdopen(ctrl_fd, "w", encoding="utf-8", buffering=1)
    ctrl_in = sys.stdin

    ctrl_out.write(json.dumps({"ready": True}) + "\n")
    ctrl_out.flush()

    for raw_line in ctrl_in:
        line = raw_line.strip()
        if not line:
            continue
        req = json.loads(line)
        if req.get("cmd") == "shutdown":
            break
        req_id = req["id"]
        pytest_args = list(req.get("pytest_args") or [])
        timeout = req.get("timeout")
        cpu_limit = float(req.get("cpu_limit") or timeout or 120.0)
        selected_file = req.get("selected_file")
        hit_file = req.get("hit_file")
        hit_span = req.get("hit_span")
        hit_out = req.get("hit_out")
        extra_env = req.get("extra_env") or {}
        stdout_path = req["stdout_path"]
        stderr_path = req["stderr_path"]

        # fork 前刷新所有缓冲,避免父进程缓冲内容被复制到子进程重复输出。
        ctrl_out.flush()
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            try:
                # 子进程脱离父会话并自成进程组,同时关闭控制写端防止污染协议。
                os.setsid()
                os.close(ctrl_fd)
                out_fd = os.open(
                    stdout_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                err_fd = os.open(
                    stderr_path,
                    os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                os.dup2(out_fd, 1)
                os.dup2(err_fd, 2)
                os.close(out_fd)
                os.close(err_fd)
                _apply_child_limits(
                    cpu_limit=cpu_limit,
                    memory_limit_bytes=int(args.memory_limit_bytes),
                    process_limit=int(args.process_limit),
                    open_file_limit=int(args.open_file_limit),
                    file_size_limit=int(args.file_size_limit),
                )
                if selected_file:
                    os.environ["RIPPLE_SELECTED_NODEIDS_FILE"] = selected_file
                else:
                    os.environ.pop("RIPPLE_SELECTED_NODEIDS_FILE", None)
                for key, value in extra_env.items():
                    os.environ[str(key)] = str(value)
                os.chdir(worktree_real)
                guard = _sandbox_pytest._ImportGuard(
                    orig_real, worktree_real, target_pkgs)
                plugins: list = [
                    guard, _sandbox_pytest._SelectedTestsFilter()]
                if hit_file and hit_span and hit_out:
                    plugins.append(_sandbox_pytest._make_hit_recorder(
                        worktree_real, "", hit_file,
                        int(hit_span[0]), int(hit_span[1]), hit_out))
                rc = int(pytest.main(pytest_args, plugins=plugins))
                if guard.leaked:
                    rc = 97
                sys.stdout.flush()
                sys.stderr.flush()
                os._exit(rc)
            except BaseException as exc:  # noqa: BLE001
                try:
                    sys.stderr.write(f"[ripple-zygote-child] {exc}\n")
                    sys.stderr.flush()
                except Exception:  # noqa: BLE001
                    pass
                os._exit(2)
        else:
            ctrl_out.write(json.dumps({"id": req_id, "child": pid}) + "\n")
            ctrl_out.flush()
            rc, timed_out = _wait_child(
                pid, timeout, int(args.memory_limit_bytes))
            ctrl_out.write(json.dumps({
                "id": req_id,
                "returncode": rc,
                "timed_out": timed_out,
            }) + "\n")
            ctrl_out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
