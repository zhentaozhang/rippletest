import fnmatch
import functools
import os
import re
import signal
import subprocess
import sys
import threading
from typing import Any

from rippletest.defaults import (
    EXIT_SANDBOX_IMPORT_LEAK as EXIT_SANDBOX_IMPORT_LEAK,
)
from rippletest.defaults import (
    TIMEOUT_RC as TIMEOUT_RC,
)
from rippletest.defaults import (
    RippleError,
)

_FAILED_LINE_RE = re.compile(r"^(?:FAILED|ERROR)\s+(.*)$", re.MULTILINE)
_NODEID_MESSAGE_SEP = " - "


def _split_failed_nodeid(rest: str) -> str:
    """Split pytest's ``<nodeid> - <message>`` outside ``[...]`` ids."""
    depth = 0
    for index, char in enumerate(rest):
        if char == "[":
            depth += 1
        elif char == "]" and depth:
            depth -= 1
        elif depth == 0 and rest.startswith(_NODEID_MESSAGE_SEP, index):
            return rest[:index].strip()
    return rest.strip()


def failed_nodeids(text: str) -> set[str]:
    return {
        _split_failed_nodeid(match.group(1))
        for match in _FAILED_LINE_RE.finditer(text)
    }


def first_failed_nodeid(text: str) -> str | None:
    match = _FAILED_LINE_RE.search(text)
    return _split_failed_nodeid(match.group(1)) if match else None


class SandboxImportLeakError(RippleError):
    pass


def raise_for_import_leak(proc: subprocess.CompletedProcess) -> None:
    if proc.returncode == EXIT_SANDBOX_IMPORT_LEAK:
        raise SandboxImportLeakError(
            (proc.stdout or "") + (proc.stderr or ""))

_ENV_SCRUB_PATTERNS = (
    "*API_KEY*", "*SECRET*", "*TOKEN*", "*PASSWORD*", "*CREDENTIAL*",
    "AWS_*", "GCP_*", "GOOGLE_*", "GITHUB_TOKEN", "GH_TOKEN",
)

def scrub_env(env: dict[str, str] | None = None) -> dict[str, str]:
    # 按变量名模式剔除凭据类环境变量,避免宿主密钥进入沙箱/子进程。
    cleaned = dict(os.environ if env is None else env)
    for key in list(cleaned):
        upper = key.upper()
        if any(fnmatch.fnmatchcase(upper, pat)
               for pat in _ENV_SCRUB_PATTERNS):
            cleaned.pop(key, None)
    return cleaned



def _kill_process_tree(proc: subprocess.Popen) -> None:
    # 子进程以新 session/进程组启动;非 Windows 直接杀整个进程组,
    # Windows 用 taskkill /T 递归结束进程树。
    if os.name != "nt":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    else:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=5, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            proc.kill()
# 沿 /proc/<pid>/task/<tid>/children 递归收集整个进程树；根任务目录不可读或
# 任一 children 文件失败时返回 None，触发 /proc 全表扫描回退。
def _linux_tree_pids(root_pid: int) -> set[int] | None:
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        pid = stack.pop()
        if pid in seen:
            continue
        seen.add(pid)
        task_dir = f"/proc/{pid}/task"
        try:
            tids = os.listdir(task_dir)
        except OSError:
            if pid == root_pid:
                return None
            continue
        for tid in tids:
            try:
                with open(
                        f"{task_dir}/{tid}/children", encoding="utf-8") as fh:
                    raw = fh.read()
            except OSError:
                return None
            for entry in raw.split():
                try:
                    child = int(entry)
                except ValueError:
                    continue
                if child not in seen:
                    stack.append(child)
    return seen


# Linux 优先按进程树汇总 /proc/<pid>/statm RSS;若 children 不可读,退化为扫描
# /proc/*/stat,按进程组 ID(comm 之后第 3 个字段)匹配并累加 RSS 页数。
def _linux_group_rss_bytes(pgid: int) -> int | None:
    try:
        page_size = os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError):
        return None
    pids = _linux_tree_pids(pgid)
    if pids is not None:
        total = 0
        for pid in pids:
            try:
                with open(f"/proc/{pid}/statm", encoding="utf-8") as fh:
                    total += int(fh.read().split()[1]) * page_size
            except (OSError, ValueError, IndexError):
                continue
        return total
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    total = 0
    found = False
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/stat", encoding="utf-8") as fh:
                raw = fh.read()
            tail = raw[raw.rfind(")") + 2:].split()
            if int(tail[2]) != pgid:
                continue
            total += int(tail[21]) * page_size
            found = True
        except (OSError, ValueError, IndexError):
            continue
    return total if found else 0


# 惰性加载 macOS libproc 并声明 ctypes 参数/返回类型；库或符号不可用时
# 返回 None，由 _group_rss_bytes 回退到 ps。
@functools.lru_cache(maxsize=1)
def _darwin_libproc():
    try:
        import ctypes
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        lib.proc_listpids.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int,
        ]
        lib.proc_listpids.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
            ctypes.c_void_p, ctypes.c_int,
        ]
        lib.proc_pidinfo.restype = ctypes.c_int
        return lib
    except (OSError, ImportError, AttributeError):
        return None


# 用 PROC_PGRP_ONLY 列举进程组 pid，再从 PROC_PIDTASKINFO 的
# resident_size(偏移 8:16) 累加 RSS；libproc 缺失或调用异常时返回 None。
def _darwin_group_rss_bytes(pgid: int) -> int | None:
    lib = _darwin_libproc()
    if lib is None:
        return None
    import ctypes
    try:
        proc_pgrp_only = 2
        pid_task_info = 4
        needed = lib.proc_listpids(proc_pgrp_only, pgid, None, 0)
        if needed <= 0:
            return 0
        count = needed // 4 + 4
        buffer = (ctypes.c_int32 * count)()
        used = lib.proc_listpids(
            proc_pgrp_only, pgid, ctypes.byref(buffer),
            ctypes.sizeof(buffer))
        if used <= 0:
            return 0
        info = ctypes.create_string_buffer(256)
        total = 0
        for idx in range(used // 4):
            pid = int(buffer[idx])
            if pid <= 0:
                continue
            got = lib.proc_pidinfo(
                pid, pid_task_info, 0, ctypes.byref(info),
                ctypes.sizeof(info))
            if got >= 16:
                total += int.from_bytes(info.raw[8:16], "little")
        return total
    except (OSError, ValueError):
        return None


def _group_rss_bytes(pgid: int) -> int:
    # 内存上限按进程组聚合 RSS:Linux 读 /proc,macOS 用 libproc,
    # 都不可用时退回 ps;返回 0 表示无法测量。
    if sys.platform.startswith("linux"):
        linux_total = _linux_group_rss_bytes(pgid)
        if linux_total is not None:
            return linux_total
    elif sys.platform == "darwin":
        darwin_total = _darwin_group_rss_bytes(pgid)
        if darwin_total is not None:
            return darwin_total
    try:
        proc = subprocess.run(
            ["ps", "-axo", "rss=,pgid="],
            capture_output=True, text=True, timeout=2, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return 0
    if proc.returncode != 0:
        return 0
    total = 0
    target = str(pgid)
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[1] != target:
            continue
        try:
            total += int(parts[0]) * 1024
        except ValueError:
            continue
    return total


def resolve_git_commit(root: str, ref: str) -> str | None:
    try:
        proc = run_process(
            ["git", "-C", root, "rev-parse", "--verify", "--quiet",
             f"{ref}^{{commit}}"],
            timeout=30,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _popen_kwargs(*, text: bool = False) -> dict[str, Any]:
    # 新 session/进程组便于超时或异常时一次杀掉整棵 pytest/沙箱子进程树。
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        kwargs["start_new_session"] = True
    if text:
        kwargs.update(text=True, encoding="utf-8", errors="replace")
    return kwargs


def _wait_after_kill(proc: subprocess.Popen, *, timeout: float = 5.0) -> None:
    _kill_process_tree(proc)
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass


def run_process(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    stdin_data: str | bytes | None = None,
    timeout: float | None = None,
    text: bool = True,
    max_memory_bytes: int | None = None,
) -> subprocess.CompletedProcess:
    kwargs = _popen_kwargs(text=text)
    proc = subprocess.Popen(
        cmd, cwd=cwd, env=env,
        stdin=subprocess.PIPE if stdin_data is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        **kwargs,
    )
    stop_monitor = threading.Event()
    memory_exceeded = threading.Event()
    monitor = None
    # 部分平台/内核无法依赖 RLIMIT_AS,因此在父进程轮询整组 RSS;
    # 超限时立即杀掉进程树并记录标记,最后附加到 stderr 供上层识别。
    if max_memory_bytes is not None and max_memory_bytes > 0:
        limit = int(max_memory_bytes)
        interval = 0.25 if sys.platform == "darwin" else 0.05

        def _monitor_memory() -> None:
            while not stop_monitor.wait(interval):
                if proc.poll() is not None:
                    return
                if _group_rss_bytes(proc.pid) > limit:
                    memory_exceeded.set()
                    _kill_process_tree(proc)
                    return

        monitor = threading.Thread(
            target=_monitor_memory, daemon=True)
        monitor.start()
    try:
        out, err = proc.communicate(stdin_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_tree(proc)
        try:
            out, err = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            out = "" if text else b""
            err = "" if text else b""
        raise subprocess.TimeoutExpired(
            cmd, timeout or 0, output=out, stderr=err) from None
    finally:
        stop_monitor.set()
        if monitor is not None:
            monitor.join(timeout=1.0)
        if proc.poll() is None:
            _wait_after_kill(proc, timeout=2.0)
    if memory_exceeded.is_set():
        note = (
            f"\n[ripple-sandbox] memory limit exceeded "
            f"({int(max_memory_bytes or 0)} bytes)"
        )
        if text:
            err = (err or "") + note
        else:
            err = (err or b"") + note.encode("utf-8")
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
# 直接继承 stdio 运行命令，适合无需捕获输出的场景；超时时强杀整个进程组
# 并重抛 TimeoutExpired，finally 兜底回收仍存活的子进程。
def run_process_streaming(
    cmd: list[str],
    *,
    cwd: str | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = None,
) -> int:
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, **_popen_kwargs())
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _wait_after_kill(proc)
        raise
    finally:
        if proc.poll() is None:
            _wait_after_kill(proc, timeout=2.0)
