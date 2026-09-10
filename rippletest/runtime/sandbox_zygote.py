"""Host controller for a persistent in-sandbox pytest zygote process."""

import json
import os
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable
from typing import Any

from rippletest.paths import is_within
from rippletest.runtime import os_sandbox, pytest_args
from rippletest.runtime.pytest_select_plugin import selected_file_args
from rippletest.runtime.sandbox_process import _kill_process_tree, scrub_env
from rippletest.runtime.sandbox_run import _filtered_pythonpath

ZYGOTE_WORKER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_sandbox_zygote_worker.py")


class SandboxZygote:
    """Keeps one OS-sandboxed Python+pytest zygote alive for a SandboxWorktree.

    Each ``run_pytest`` call forks a clean child inside the already-warmed
    sandbox, avoiding repeated OS sandbox setup, Python startup, and
    ``pytest11`` entry-point scanning/importing.
    """

    def __init__(
        self,
        sandbox: Any,
        *,
        target_pkgs: Iterable[str] = (),
        expect_relpaths: Iterable[str] = (),
    ) -> None:
        self.sandbox = sandbox
        self._target_pkgs = tuple(target_pkgs)
        self._expect_relpaths = tuple(expect_relpaths)
        self._run_tmp: str | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._read_buf = b""
        self._lock = threading.Lock()
        self._child_pid: int | None = None
        self._req_counter = 0
        self._closed = False
        self._disabled = False
        self._disabled_reason = ""

    @staticmethod
    def is_supported() -> bool:
        return hasattr(os, "fork") and os.name != "nt"

    def _read_reply(
        self, timeout: float | None,
    ) -> dict[str, Any] | None:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            remaining = (
                None if deadline is None else deadline - time.monotonic())
            if remaining is not None and remaining <= 0:
                raise TimeoutError
            line = self._read_line(remaining)
            if line is None:
                return None
            data = json.loads(line)
            if not isinstance(data, dict):
                raise ValueError("zygote reply is not an object")
            # 协议可能先发 {"child": pid} 通知行;真正结果必带 returncode,
            # 读取时跳过中间通知并记住子进程 pid 供清理。
            if "returncode" not in data and "child" in data:
                try:
                    self._child_pid = int(data["child"])
                except (TypeError, ValueError):
                    pass
                continue
            self._child_pid = None
            return data

    def _read_line(self, timeout: float | None) -> str | None:
        """Read one protocol line; ``None`` on EOF, TimeoutError on timeout."""
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        fd = proc.stdout.fileno()
        deadline = (
            None if timeout is None else time.monotonic() + float(timeout))
        while True:
            nl = self._read_buf.find(b"\n")
            if nl >= 0:
                line = self._read_buf[:nl]
                self._read_buf = self._read_buf[nl + 1:]
                return line.decode("utf-8", errors="replace")
            if deadline is None:
                wait: float | None = None
            else:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise TimeoutError
            try:
                ready, _, _ = select.select([fd], [], [], wait)
            except (OSError, ValueError):
                return None
            if not ready:
                raise TimeoutError
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return None
            if not chunk:
                line = self._read_buf
                self._read_buf = b""
                return (
                    line.decode("utf-8", errors="replace") if line else None)
            self._read_buf += chunk

    def _start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        self._cleanup_process()
        run_tmp = tempfile.mkdtemp(prefix="ripple-zygote-")
        self._run_tmp = run_tmp
        tmp_dir = os.path.join(run_tmp, "tmp")
        home_dir = os.path.join(run_tmp, "home")
        io_dir = os.path.join(run_tmp, "io")
        os.makedirs(tmp_dir, exist_ok=True)
        os.makedirs(home_dir, exist_ok=True)
        os.makedirs(io_dir, exist_ok=True)

        cmd = [
            sys.executable, "-B", ZYGOTE_WORKER,
            "--orig-root", self.sandbox.orig_root,
            "--worktree-root", self.sandbox.worktree_root,
            "--source-rel", self.sandbox.source_rel,
            "--run-dir", run_tmp,
            "--memory-limit-bytes",
            str(os_sandbox.SANDBOX_MEMORY_LIMIT_BYTES),
            "--process-limit", str(os_sandbox.SANDBOX_MAX_PROCESSES),
            "--open-file-limit", str(os_sandbox.SANDBOX_MAX_OPEN_FILES),
            "--file-size-limit",
            str(os_sandbox.SANDBOX_MAX_FILE_SIZE_BYTES),
        ]
        for pkg in self._target_pkgs:
            cmd.extend(["--target-pkg", pkg])
        for rel in self._expect_relpaths:
            cmd.extend(["--expect-relpath", rel])

        # 只透传运行 pytest 所需的最小环境变量;HOME/TMPDIR 指向本次私有
        # 临时目录,隔离宿主配置与临时文件。
        env: dict[str, str] = {}
        for key in (
            "PATH", "LANG", "LC_ALL", "LC_CTYPE",
            "SYSTEMROOT", "WINDIR", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
        ):
            env_value = os.environ.get(key)
            if env_value:
                env[key] = env_value
        if "PATH" not in env:
            env["PATH"] = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["HOME"] = home_dir
        env["TMPDIR"] = tmp_dir
        env["TMP"] = tmp_dir
        env["TEMP"] = tmp_dir
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        filtered = _filtered_pythonpath(
            os.environ.get("PYTHONPATH"), self.sandbox.orig_root)
        if filtered:
            env["PYTHONPATH"] = filtered

        profile_path = os.path.join(run_tmp, "sandbox.sb")
        wrapped = os_sandbox.wrap_command(
            cmd,
            cwd=self.sandbox.worktree_root,
            env=env,
            writable_paths=[run_tmp],
            profile_path=profile_path,
        )
        proc = subprocess.Popen(
            wrapped,
            cwd=self.sandbox.worktree_root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        self._proc = proc
        self._read_buf = b""
        if proc.stdout is None:
            self._cleanup_process()
            raise RuntimeError("zygote stdout unavailable")
        try:
            ready_line = self._read_line(
                os_sandbox.SANDBOX_DEFAULT_TIMEOUT_SEC)
        except TimeoutError:
            self._cleanup_process()
            raise RuntimeError("zygote handshake timeout") from None
        if not ready_line:
            err = ""
            if proc.poll() is not None and proc.stderr is not None:
                try:
                    err = proc.stderr.read().decode("utf-8", "replace")
                except OSError:
                    pass
            self._cleanup_process()
            raise RuntimeError(
                f"zygote failed to start: {err.strip() or 'no handshake'}")
        try:
            ready = json.loads(ready_line)
        except json.JSONDecodeError as exc:
            self._cleanup_process()
            raise RuntimeError(
                f"zygote handshake invalid: {ready_line!r}") from exc
        if not ready.get("ready"):
            reason = str(ready.get("reason") or ready)
            self._cleanup_process()
            self._disabled = True
            self._disabled_reason = reason
            raise RuntimeError(f"zygote not ready: {reason}")

    def run_pytest(
        self,
        pytest_node_args: list[str],
        *,
        timeout: float | None = None,
        hit_file: str | None = None,
        hit_span: tuple[int, int] | None = None,
        hit_out: str | None = None,
        extra_env: dict[str, str] | None = None,
        selected_nodeids: Iterable[str] | None = None,
    ) -> subprocess.CompletedProcess:
        if self._closed:
            raise RuntimeError("SandboxZygote is closed")
        if self._disabled:
            raise RuntimeError(
                f"zygote disabled: {self._disabled_reason}")
        # 单个 zygote 进程一次只服务一个请求,并发调用在此串行化。
        with self._lock:
            self._start()
            assert self._proc is not None and self._run_tmp is not None
            assert self._proc.stdin is not None and self._proc.stdout is not None

            self._req_counter += 1
            req_id = self._req_counter
            io_dir = os.path.join(self._run_tmp, "io")
            stdout_path = os.path.join(io_dir, f"req_{req_id}.out")
            stderr_path = os.path.join(io_dir, f"req_{req_id}.err")
            selected_file: str | None = None
            selected_list = (
                None if selected_nodeids is None
                else sorted({str(item) for item in selected_nodeids})
            )
            if selected_list is not None:
                selected_file = os.path.join(io_dir, f"req_{req_id}.sel.json")
                with open(selected_file, "w", encoding="utf-8") as fh:
                    json.dump(selected_list, fh, ensure_ascii=False)

            staged_files: list[tuple[str, str]] = []
            stage_idx = 0

            # 子进程只可写 run_tmp;把沙箱外的输出/命中文件先暂存到 io_dir,
            # 运行结束后再复制回原目标位置。
            def _stage(original: str | None) -> str | None:
                nonlocal stage_idx
                if not original:
                    return original
                abs_orig = os.path.abspath(original)
                if is_within(
                        os.path.realpath(abs_orig),
                        os.path.realpath(self._run_tmp or "")):
                    return abs_orig
                stage_idx += 1
                base = os.path.basename(abs_orig) or "output"
                staged = os.path.join(io_dir, f"req_{req_id}_{stage_idx}_{base}")
                if os.path.exists(abs_orig):
                    try:
                        shutil.copy2(abs_orig, staged)
                    except OSError:
                        pass
                staged_files.append((staged, abs_orig))
                return staged

            staged_hit = _stage(hit_out)
            staged_extra: dict[str, str] = {}
            for key, value in scrub_env(dict(extra_env or {})).items():
                if (isinstance(value, str) and os.path.isabs(value)
                        and (key == "RIPPLE_PROBE_OBS_PATH"
                             or key.endswith(("_FILE", "_OUT")))):
                    mapped = _stage(value)
                    staged_extra[key] = mapped if mapped is not None else value
                else:
                    staged_extra[key] = value

            full_args = [
                *pytest_args.isolation_flags(
                    allow_xdist=False, disable_cov=True),
                *pytest_node_args,
            ]
            if selected_nodeids is not None:
                full_args.extend(selected_file_args(selected_list or ()))

            cpu_limit = (
                max(1.0, float(timeout)) + 1.0
                if timeout is not None
                else os_sandbox.SANDBOX_DEFAULT_TIMEOUT_SEC
            )
            payload = {
                "id": req_id,
                "pytest_args": full_args,
                "timeout": timeout,
                "cpu_limit": cpu_limit,
                "selected_file": selected_file,
                "hit_file": hit_file,
                "hit_span": list(hit_span) if hit_span is not None else None,
                "hit_out": staged_hit,
                "extra_env": staged_extra,
                "stdout_path": stdout_path,
                "stderr_path": stderr_path,
            }
            try:
                self._proc.stdin.write(
                    (json.dumps(payload) + "\n").encode("utf-8"))
                self._proc.stdin.flush()
            except OSError as exc:
                self._cleanup_process()
                raise RuntimeError(f"zygote pipe error: {exc}") from exc

            outer_timeout = (
                None if timeout is None
                else max(1.0, float(timeout)) + 5.0
            )
            try:
                reply = self._read_reply(outer_timeout)
            except TimeoutError:
                self._cleanup_process()
                raise subprocess.TimeoutExpired(
                    full_args, timeout if timeout is not None else 0.0
                ) from None
            except (OSError, ValueError) as exc:
                self._cleanup_process()
                raise RuntimeError(f"zygote pipe error: {exc}") from exc
            if reply is None:
                self._cleanup_process()
                raise RuntimeError("zygote exited unexpectedly")

            def _read_text(path: str) -> str:
                try:
                    with open(
                            path, encoding="utf-8", errors="replace") as fh:
                        return fh.read()
                except OSError:
                    return ""

            def _copy_back() -> None:
                for staged, dest in staged_files:
                    if not os.path.exists(staged):
                        continue
                    parent = os.path.dirname(dest)
                    if parent:
                        os.makedirs(parent, exist_ok=True)
                    try:
                        shutil.copyfile(staged, dest)
                    except OSError:
                        pass

            # 清理本次请求的输出/选中文件及已回写完成的 staged 暂存文件，避免残留。
            def _cleanup_req_files() -> None:
                for p in (stdout_path, stderr_path, selected_file):
                    if p:
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                for staged, _ in staged_files:
                    try:
                        os.remove(staged)
                    except OSError:
                        pass

            try:
                out = _read_text(stdout_path)
                err = _read_text(stderr_path)
                _copy_back()
                if reply.get("timed_out"):
                    raise subprocess.TimeoutExpired(
                        full_args, timeout or 0, output=out, stderr=err)
                return subprocess.CompletedProcess(
                    full_args, int(reply.get("returncode", 2)), out, err)
            finally:
                _cleanup_req_files()

    # 先按进程组 SIGKILL 子进程及其后代,再让 zygote 优雅退出;
    # 超时则杀进程树,避免沙箱残留孤儿 pytest 进程占用资源。
    def _cleanup_process(self) -> None:
        proc = self._proc
        self._proc = None
        child_pid = self._child_pid
        self._child_pid = None
        if child_pid:
            try:
                os.killpg(child_pid, signal.SIGKILL)
            except OSError:
                pass
        self._read_buf = b""
        if proc is not None:
            if proc.poll() is None:
                try:
                    if proc.stdin is not None:
                        proc.stdin.write(
                            (json.dumps({"cmd": "shutdown"}) + "\n")
                            .encode("utf-8"))
                        proc.stdin.flush()
                        proc.stdin.close()
                except OSError:
                    pass
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    _kill_process_tree(proc)
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        run_tmp = self._run_tmp
        self._run_tmp = None
        if run_tmp:
            shutil.rmtree(run_tmp, ignore_errors=True)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._cleanup_process()

    def __enter__(self) -> "SandboxZygote":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
