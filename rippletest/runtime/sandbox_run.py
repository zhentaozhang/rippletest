import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from typing import Any

from rippletest.paths import is_within
from rippletest.runtime import os_sandbox, pytest_args
from rippletest.runtime.sandbox_process import run_process, scrub_env

SANDBOX_RUNNER = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "sandbox_pytest.py")

# 过滤掉指向原始仓库的 PYTHONPATH 条目,防止 sandbox 内测试 import 到
# 原始目录或安装副本,而不是 worktree 里的快照源码。
def _filtered_pythonpath(value: str | None, orig_root: str) -> str | None:
    if not value:
        return None
    kept = []
    for entry in value.split(os.pathsep):
        if not entry:
            continue
        if is_within(os.path.realpath(entry), orig_root):
            continue
        kept.append(entry)
    return os.pathsep.join(kept) or None


def run_sandbox_pytest(
    sandbox: Any,
    pytest_node_args: list[str],
    *,
    timeout: float | None = None,
    record_head_out: str | None = None,
    focus_files: Iterable[str] | None = None,
    hit_file: str | None = None,
    hit_span: tuple[int, int] | None = None,
    hit_out: str | None = None,
    target_pkgs: Iterable[str] = (),
    expect_relpaths: Iterable[str] = (),
    extra_env: dict[str, str] | None = None,
    selected_nodeids: Iterable[str] | None = None,
) -> subprocess.CompletedProcess:
    cpu_limit = (
        max(1.0, float(timeout)) if timeout is not None
        else os_sandbox.SANDBOX_DEFAULT_TIMEOUT_SEC
    )
    selected_list = (
        None if selected_nodeids is None
        else sorted({str(item) for item in selected_nodeids})
    )
    run_tmp = tempfile.mkdtemp(prefix="ripple-sbx-run-")
    try:
        tmp_dir = os.path.join(run_tmp, "tmp")
        home_dir = os.path.join(run_tmp, "home")
        io_dir = os.path.join(run_tmp, "io")
        os.makedirs(tmp_dir, exist_ok=True)
        os.makedirs(home_dir, exist_ok=True)
        os.makedirs(io_dir, exist_ok=True)
        staged_files: list[tuple[str, str]] = []
        counter = [0]

        # 沙箱只允许写 run_tmp;外部输出路径先复制到 io_dir 作为可写影子,
        # 运行结束或超时后 copy back;已在 run_tmp 内的路径无需 staging。
        def _stage_path(original: str | None) -> str | None:
            if not original:
                return original
            abs_orig = os.path.abspath(original)
            if is_within(
                    os.path.realpath(abs_orig), os.path.realpath(run_tmp)):
                return abs_orig
            counter[0] += 1
            base = os.path.basename(abs_orig) or "output"
            staged = os.path.join(io_dir, f"{counter[0]}_{base}")
            if os.path.exists(abs_orig):
                try:
                    shutil.copy2(abs_orig, staged)
                except OSError:
                    pass
            staged_files.append((staged, abs_orig))
            return staged

        staged_record = _stage_path(record_head_out)
        staged_hit = _stage_path(hit_out)
        staged_extra: dict[str, str] = {}
        for key, value in (extra_env or {}).items():
            if (isinstance(value, str) and os.path.isabs(value)
                    and (key == "RIPPLE_PROBE_OBS_PATH"
                         or key.endswith(("_FILE", "_OUT")))):
                mapped = _stage_path(value)
                staged_extra[key] = mapped if mapped is not None else value
            else:
                staged_extra[key] = value

        cmd = [
            sys.executable, "-B", SANDBOX_RUNNER,
            "--orig-root", sandbox.orig_root,
            "--worktree-root", sandbox.worktree_root,
            "--source-rel", sandbox.source_rel,
            "--cpu-limit", str(cpu_limit),
            "--memory-limit-bytes",
            str(os_sandbox.SANDBOX_MEMORY_LIMIT_BYTES),
            "--process-limit", str(os_sandbox.SANDBOX_MAX_PROCESSES),
            "--open-file-limit", str(os_sandbox.SANDBOX_MAX_OPEN_FILES),
            "--file-size-limit",
            str(os_sandbox.SANDBOX_MAX_FILE_SIZE_BYTES),
        ]
        for pkg in target_pkgs:
            cmd.extend(["--target-pkg", pkg])
        for rel in expect_relpaths:
            cmd.extend(["--expect-relpath", rel])
        if staged_record:
            cmd.extend(["--record-head-out", staged_record])
        for rel in focus_files or ():
            cmd.extend(["--focus-file", str(rel)])
        if hit_file is not None:
            cmd.extend(["--hit-file", hit_file])
        if hit_span is not None:
            cmd.extend(["--hit-span", f"{hit_span[0]}:{hit_span[1]}"])
        if staged_hit:
            cmd.extend(["--hit-out", staged_hit])
        cmd.append("--")
        cmd.extend(pytest_args.isolation_flags(
            allow_xdist=False, disable_cov=True))
        cmd.extend(pytest_node_args)
        if selected_nodeids is not None:
            from rippletest.runtime.pytest_select_plugin import (
                selected_file_args,
            )

            cmd.extend(selected_file_args(selected_list or ()))

        # 白名单继承少量环境变量,不把调用方完整环境传入沙箱;
        # HOME/TMP 指向 run_tmp,禁用字节码并固定 UTF-8 输出。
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
        env.update(scrub_env(staged_extra))
        if selected_list is not None:
            selected_file = os.path.join(run_tmp, "selected.json")
            with open(selected_file, "w", encoding="utf-8") as handle:
                json.dump(selected_list, handle, ensure_ascii=False)
            env["RIPPLE_SELECTED_NODEIDS_FILE"] = selected_file
        filtered = _filtered_pythonpath(
            env.get("PYTHONPATH"), sandbox.orig_root)
        if filtered:
            env["PYTHONPATH"] = filtered
        else:
            env.pop("PYTHONPATH", None)

        profile_path = os.path.join(run_tmp, "sandbox.sb")
        wrapped = os_sandbox.wrap_command(
            cmd,
            cwd=sandbox.worktree_root,
            env=env,
            writable_paths=[run_tmp],
            profile_path=profile_path,
        )

        # 无论正常结束还是超时都尝试把 staged 输出复制回原路径;
        # 目标目录缺失时自动创建,复制失败被忽略且不影响返回的进程结果。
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

        try:
            proc = run_process(
                wrapped,
                cwd=sandbox.worktree_root,
                env=env,
                timeout=timeout,
                max_memory_bytes=os_sandbox.SANDBOX_MEMORY_LIMIT_BYTES,
            )
        except subprocess.TimeoutExpired:
            _copy_back()
            raise
        _copy_back()
        return proc
    finally:
        shutil.rmtree(run_tmp, ignore_errors=True)
