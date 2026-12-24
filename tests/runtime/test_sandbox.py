
import json
import os
import subprocess
import sys
import time

import pytest

from rippletest.runtime import sandbox
from rippletest.runtime.sandbox import (
    SandboxWorktree,
    is_secret_path,
    run_process,
    run_sandbox_pytest,
    scrub_env,
)
from tests.helpers import REPO_ROOT, init_repo, write


# sandbox 根路径必须 realpath;记录 hits/outside_lines 验证测试导入和调用被归因到
# 目标仓库而非 sandbox 临时路径。
def test_realpath_and_sys_path_zero_isolation(tmp_path):
    root = init_repo(tmp_path, {
        "store.py": (
            "VALUE = 'project'\n\n"
            "def get():\n"
            "    return VALUE\n"
        ),
        "test_store.py": (
            "import store\n\n"
            "def test_store():\n"
            "    assert store.VALUE == 'project'\n"
            "    assert store.get() == 'project'\n"
        ),
    })
    out = str(tmp_path / "head.json")
    with SandboxWorktree.for_head(root) as sandbox_wt:
        assert sandbox_wt.orig_root == os.path.realpath(root)
        assert sandbox_wt.worktree_root == os.path.realpath(sandbox_wt.worktree_root)
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_store.py"], timeout=30,
            record_head_out=out,
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr
    with open(out, encoding="utf-8") as fh:
        data = json.load(fh)
    hits = data["line_hits"]["test_store.py::test_store"]
    assert 4 in hits["store.py"]
    assert 1 in data["outside_lines"]["store.py"]


# 含空格的参数化 nodeid 通过 sandbox 传给 pytest 时需保持完整单个参数。
def test_sandbox_selected_nodeid_with_space(tmp_path):
    root = init_repo(tmp_path, {
        "test_space.py": (
            "import pytest\n\n"
            "@pytest.mark.parametrize('value', ['a b'])\n"
            "def test_space(value):\n"
            "    assert value == 'a b'\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q"], timeout=30,
            selected_nodeids=["test_space.py::test_space[a b]"],
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr
        assert "1 passed" in rec.stdout


# 插件早期清理 sys.path 时把 source_rel 对应目录插到最前,又不污染调用进程。
def test_sandbox_early_sys_path_prepends_target_source(tmp_path):
    from rippletest.runtime import sandbox_pytest

    root = tmp_path / "repo"
    worktree = tmp_path / "wt"
    (worktree / "src").mkdir(parents=True)
    root.mkdir()
    saved = list(sys.path)
    try:
        sandbox_pytest._early_clean_sys_path([
            "--orig-root", str(root),
            "--worktree-root", str(worktree),
            "--source-rel", "src",
        ])
        assert os.path.realpath(sys.path[0]) == os.path.realpath(worktree / "src")
    finally:
        sys.path[:] = saved


# PYTHONPATH 中含 rippletest 自身包不误报泄漏;目标仓库代码从 orig_root 泄漏
# 则必须返回专用退出码 97 并报告 import leak。
def test_editable_ripple_safe_while_target_leak_exits_97(tmp_path):
    root = init_repo(tmp_path, {
        "pkg/__init__.py": "VALUE = 'orig'\n",
        "test_ok.py": "def test_ok():\n    assert True\n",
    })
    write(root, {"pkg/__init__.py": "VALUE = 'wt'\n"})
    ext = tmp_path / "editable_tool"
    (ext / "extpkg").mkdir(parents=True)
    (ext / "extpkg" / "__init__.py").write_text("OK = 1\n", encoding="utf-8")
    write(root, {
        "test_ext.py": (
            "import extpkg\n"
            "import rippletest\n\n"
            "def test_ext():\n"
            "    assert extpkg.OK == 1\n"
            "    assert rippletest.__version__\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_ext.py"], timeout=30,
            extra_env={"PYTHONPATH": os.pathsep.join(
                [str(ext), REPO_ROOT])},
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr

    write(root, {
        "test_leak.py": (
            "import os, sys\n"
            "sys.path.insert(0, os.environ['LEAK_ORIG'])\n"
            "import pkg\n\n"
            "def test_leak():\n"
            "    assert pkg.VALUE in ('orig', 'wt')\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_leak.py"], timeout=30,
            extra_env={"LEAK_ORIG": sandbox_wt.orig_root},
        )
        assert rec.returncode == sandbox.EXIT_SANDBOX_IMPORT_LEAK, (
            rec.stdout + rec.stderr)
        assert "import leak" in (rec.stdout + rec.stderr)


# hit_span 覆盖目标函数执行行时 hit_target_line=True,未命中范围时为 False,
# 且结果 JSON 同时提供 executed_lines。
def test_hit_file_mode_and_span(tmp_path):
    root = init_repo(tmp_path, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
        ),
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        out_true = str(tmp_path / "hit_true.json")
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_calc.py"], timeout=30,
            hit_file="calc.py", hit_span=(2, 2), hit_out=out_true,
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr
        with open(out_true, encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["hit_target_line"] is True
        assert 2 in data["executed_lines"]

        out_false = str(tmp_path / "hit_false.json")
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_calc.py"], timeout=30,
            hit_file="calc.py", hit_span=(99, 99), hit_out=out_false,
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr
        with open(out_false, encoding="utf-8") as fh:
            data = json.load(fh)
        assert data["hit_target_line"] is False


# sandbox 复制时排除 .env/.key/.ripple 等敏感文件,并清洗 API key/AWS/GH token 环境变量,
# 同时保留白名单变量。
def test_secret_files_excluded_and_env_scrubbed(tmp_path):
    root = init_repo(tmp_path, {
        "test_env.py": (
            "import os\n\n"
            "def test_env():\n"
            "    assert os.environ.get('RIPPLE_LLM_API_KEY') is None\n"
            "    assert os.environ.get('AWS_SECRET_ACCESS_KEY') is None\n"
            "    assert os.environ.get('KEEP_ME') == '1'\n"
        ),
    })
    write(root, {
        ".env": "SECRET=1\n",
        "private.key": "KEY\n",
        "data.txt": "safe\n",
        ".ripple/cache.json": "{}\n",
    })
    assert is_secret_path(".env")
    assert is_secret_path("private.key")
    assert not is_secret_path("data.txt")
    cleaned = scrub_env({
        "PATH": "/bin",
        "RIPPLE_LLM_API_KEY": "k",
        "AWS_SECRET_ACCESS_KEY": "s",
        "GH_TOKEN": "t",
        "KEEP_ME": "1",
    })
    assert cleaned == {"PATH": "/bin", "KEEP_ME": "1"}

    with SandboxWorktree.for_head(root) as sandbox_wt:
        assert os.path.isfile(os.path.join(sandbox_wt.worktree_root, "data.txt"))
        assert not os.path.exists(os.path.join(sandbox_wt.worktree_root, ".env"))
        assert not os.path.exists(os.path.join(sandbox_wt.worktree_root, "private.key"))
        assert not os.path.exists(os.path.join(sandbox_wt.worktree_root, ".ripple"))
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_env.py"], timeout=30,
            extra_env={
                "RIPPLE_LLM_API_KEY": "k",
                "AWS_SECRET_ACCESS_KEY": "s",
                "KEEP_ME": "1",
            },
        )
        assert rec.returncode == 0, rec.stdout + rec.stderr


# 超时需杀掉整个子进程树,并删除临时 worktree 与 .git/worktrees 元数据,防止孤儿进程/目录。
def test_timeout_kills_process_tree_and_prunes_worktree(tmp_path):
    root = init_repo(tmp_path, {
        "test_hang.py": (
            "import os, subprocess, sys, time\n\n"
            "def test_hang():\n"
            "    code = (\n"
            "        'import os, time\\n'\n"
            "        'beat = os.environ[\"HEARTBEAT_FILE\"]\\n'\n"
            "        'n = 0\\n'\n"
            "        'while True:\\n'\n"
            "        '    n += 1\\n'\n"
            "        '    with open(beat, \"w\") as fh:\\n'\n"
            "        '        fh.write(str(n))\\n'\n"
            "        '    time.sleep(0.05)\\n'\n"
            "    )\n"
            "    subprocess.Popen([sys.executable, '-c', code])\n"
            "    time.sleep(60)\n"
        ),
    })
    heartbeat_file = str(tmp_path / "heartbeat.txt")
    sandbox_wt = SandboxWorktree.for_head(root)
    worktree_root = sandbox_wt.worktree_root
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            run_sandbox_pytest(
                sandbox_wt, ["-q", "test_hang.py"], timeout=1.0,
                extra_env={"HEARTBEAT_FILE": heartbeat_file},
            )
    finally:
        sandbox_wt.close()
    with open(heartbeat_file, encoding="utf-8") as fh:
        beat = fh.read()
    time.sleep(0.3)
    with open(heartbeat_file, encoding="utf-8") as fh:
        assert fh.read() == beat, "child process survived timeout"
    assert not os.path.exists(worktree_root)
    listing = subprocess.run(
        ["git", "-C", root, "worktree", "list", "--porcelain"],
        capture_output=True, text=True, check=True,
    )
    assert worktree_root not in listing.stdout
    meta = os.path.join(root, ".git", "worktrees")
    assert not os.path.isdir(meta) or not os.listdir(meta)


# run_process 二进制模式需支持 bytes stdin 并原样返回 bytes stdout。
def test_run_process_supports_bytes_input(tmp_path):
    proc = run_process(
        [sys.executable, "-c",
         "import sys; data=sys.stdin.buffer.read(); sys.stdout.buffer.write(data)"],
        stdin_data=b"\x00binary\xff", text=False, timeout=10,
    )
    assert proc.returncode == 0
    assert proc.stdout == b"\x00binary\xff"


# OS sandbox 下 socket 创建或连接必须因权限/网络隔离失败,不能访问本地 listener。
def test_os_sandbox_denies_network(tmp_path):
    import socket
    root = init_repo(tmp_path, {
        "test_net.py": (
            "def test_net():\n"
            "    import socket\n"
            "    try:\n"
            "        sock = socket.socket()\n"
            "    except OSError:\n"
            "        return\n"
            "    try:\n"
            "        sock.settimeout(2)\n"
            "        try:\n"
            "            sock.connect(('127.0.0.1', {port}))\n"
            "        except OSError:\n"
            "            return\n"
            "        raise AssertionError('network access allowed')\n"
            "    finally:\n"
            "        sock.close()\n"
        ),
    })
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        test_file = os.path.join(root, "test_net.py")
        with open(test_file, encoding="utf-8") as fh:
            text = fh.read().replace("{port}", str(port))
        with open(test_file, "w", encoding="utf-8") as fh:
            fh.write(text)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "net"],
            cwd=root, check=True)
        with SandboxWorktree.for_head(root) as sandbox_wt:
            rec = run_sandbox_pytest(sandbox_wt, ["-q", "test_net.py"], timeout=30)
    finally:
        listener.close()
    assert rec.returncode == 0, rec.stdout + rec.stderr


# 沙箱只读根与 worktree 隔离:允许写临时目录,但禁止写宿主 /tmp 外部路径或仓库逸出文件。
def test_os_sandbox_read_only_base_and_host_write_denied(tmp_path):
    import uuid
    outside = f"/tmp/ripple-sbx-outside-{uuid.uuid4().hex}"
    root = init_repo(tmp_path, {
        "test_writes.py": (
            "import os, tempfile\n\n"
            "def test_writes():\n"
            "    with tempfile.NamedTemporaryFile('w', delete=False) as fh:\n"
            "        fh.write('ok')\n"
            f"    for path in ({outside!r}, os.path.join(os.path.dirname(__file__), 'escape.txt')):\n"
            "        try:\n"
            "            with open(path, 'w') as fh:\n"
            "                fh.write('bad')\n"
            "        except OSError:\n"
            "            continue\n"
            "        raise AssertionError('wrote ' + path)\n"
        ),
    })
    try:
        with SandboxWorktree.for_head(root) as sandbox_wt:
            rec = run_sandbox_pytest(
                sandbox_wt, ["-q", "test_writes.py"], timeout=30)
    finally:
        if os.path.exists(outside):
            os.remove(outside)
    assert rec.returncode == 0, rec.stdout + rec.stderr
    assert not os.path.exists(outside)


# OS sandbox 需白名单清理宿主环境并施加 CPU/文件大小/文件数和进程数资源上限。
def test_os_sandbox_minimal_env_and_resource_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("HOST_ONLY_SHOULD_NOT_LEAK", "1")
    monkeypatch.setenv("PYTHONPATH", "/host/should/not/be/seen")
    root = init_repo(tmp_path, {
        "test_env_limits.py": (
            "import os, resource\n\n"
            "def test_env():\n"
            "    assert os.environ.get('HOST_ONLY_SHOULD_NOT_LEAK') is None\n"
            "    assert os.environ.get('RIPPLE_LLM_API_KEY') is None\n"
            "    assert os.environ.get('PYTHONPATH') is None\n"
            "    assert os.environ.get('KEEP_ME') == '1'\n"
            "    cpu = resource.getrlimit(resource.RLIMIT_CPU)\n"
            "    fsize = resource.getrlimit(resource.RLIMIT_FSIZE)\n"
            "    nofile = resource.getrlimit(resource.RLIMIT_NOFILE)\n"
            "    assert 0 < cpu[0] <= 30\n"
            "    assert 0 < fsize[0] <= 64 * 1024 * 1024\n"
            "    assert 0 < nofile[0] <= 512\n"
            "    if hasattr(resource, 'RLIMIT_NPROC'):\n"
            "        nproc = resource.getrlimit(resource.RLIMIT_NPROC)\n"
            "        assert 0 < nproc[0] <= 2048\n"
            "    if hasattr(resource, 'RLIMIT_CORE'):\n"
            "        core = resource.getrlimit(resource.RLIMIT_CORE)\n"
            "        assert core[0] == 0\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(
            sandbox_wt, ["-q", "test_env_limits.py"], timeout=30,
            extra_env={"KEEP_ME": "1", "RIPPLE_LLM_API_KEY": "secret"})
    assert rec.returncode == 0, rec.stdout + rec.stderr


# 超文件大小上限时写入应返回 OSError,而不是成功落盘。
def test_os_sandbox_file_size_limit_enforced(tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(
        os_sandbox, "SANDBOX_MAX_FILE_SIZE_BYTES", 4 * 1024)
    root = init_repo(tmp_path, {
        "test_fsize.py": (
            "def test_fsize():\n"
            "    import os, tempfile\n"
            "    fd, path = tempfile.mkstemp()\n"
            "    os.close(fd)\n"
            "    try:\n"
            "        try:\n"
            "            with open(path, 'wb') as fh:\n"
            "                fh.write(b'x' * 8192)\n"
            "                fh.flush()\n"
            "        except OSError:\n"
            "            return\n"
            "        raise AssertionError('file size limit not enforced')\n"
            "    finally:\n"
            "        try:\n"
            "            os.unlink(path)\n"
            "        except OSError:\n"
            "            pass\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(sandbox_wt, ["-q", "test_fsize.py"], timeout=30)
    assert rec.returncode == 0, rec.stdout + rec.stderr


# 进程数上限设为 1 时再 fork 子进程必须失败。
def test_os_sandbox_process_limit_enforced(tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(os_sandbox, "SANDBOX_MAX_PROCESSES", 1)
    root = init_repo(tmp_path, {
        "test_nproc.py": (
            "import subprocess, sys\n\n"
            "def test_nproc():\n"
            "    try:\n"
            "        subprocess.Popen([sys.executable, '-c', 'pass']).wait()\n"
            "    except OSError:\n"
            "        return\n"
            "    raise AssertionError('process limit not enforced')\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(sandbox_wt, ["-q", "test_nproc.py"], timeout=30)
    assert rec.returncode == 0, rec.stdout + rec.stderr


# 死循环在 CPU 时限/默认超时到达时被终止,返回非零退出码。
def test_os_sandbox_cpu_limit_terminates_busy_loop(tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(os_sandbox, "SANDBOX_DEFAULT_TIMEOUT_SEC", 1.0)
    root = init_repo(tmp_path, {
        "test_cpu.py": (
            "def test_busy():\n"
            "    while True:\n"
            "        pass\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(sandbox_wt, ["-q", "test_cpu.py"], timeout=None)
    assert rec.returncode != 0


# 分配超过内存上限的大对象时 watchdog 终止进程,避免拖垮宿主。
def test_os_sandbox_memory_limit_watchdog(tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(
        os_sandbox, "SANDBOX_MEMORY_LIMIT_BYTES", 128 * 1024 * 1024)
    root = init_repo(tmp_path, {
        "test_mem.py": (
            "import time\n\n"
            "def test_mem():\n"
            "    data = bytearray(300 * 1024 * 1024)\n"
            "    data[0] = 1\n"
            "    time.sleep(5)\n"
        ),
    })
    with SandboxWorktree.for_head(root) as sandbox_wt:
        rec = run_sandbox_pytest(sandbox_wt, ["-q", "test_mem.py"], timeout=10)
    assert rec.returncode != 0


# Linux 后端生成的 bwrap 命令需包含只读根、可写 tmp bind、clearenv 后显式 --setenv、
# --unshare-all 与 --die-with-parent 及 chdir。
def test_os_sandbox_wrap_command_linux_bwrap(tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(os_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(os_sandbox, "_bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(os_sandbox, "_ensure_unprivileged", lambda: None)
    cwd = str(tmp_path / "wt")
    writable = str(tmp_path / "tmp")
    profile = str(tmp_path / "sandbox.sb")
    cmd = os_sandbox.wrap_command(
        [sys.executable, "-c", "pass"],
        cwd=cwd,
        env={"HOME": "/home/sandbox", "KEEP_ME": "1"},
        writable_paths=[writable],
        profile_path=profile,
    )
    assert cmd[:2] == ["/usr/bin/bwrap", "--die-with-parent"]
    assert "--new-session" in cmd
    assert "--unshare-all" in cmd
    assert "--clearenv" in cmd
    i = cmd.index("--ro-bind")
    assert cmd[i:i + 3] == ["--ro-bind", "/", "/"]
    i = cmd.index("--bind")
    assert cmd[i:i + 3] == ["--bind", writable, writable]
    i = cmd.index("--chdir")
    assert cmd[i:i + 2] == ["--chdir", cwd]
    for key, value in (("HOME", "/home/sandbox"), ("KEEP_ME", "1")):
        i = cmd.index(key)
        assert cmd[i - 1:i + 2] == ["--setenv", key, value]
    assert cmd[cmd.index("--"):] == ["--", sys.executable, "-c", "pass"]
    assert not os.path.exists(profile)


# 显式 ALLOW_UNSANDBOXED 环境开关可跳过 backend 探测,直接运行原命令。
def test_os_sandbox_wrap_command_allows_explicit_opt_in(
        tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox

    monkeypatch.setenv(os_sandbox.ALLOW_UNSANDBOXED_ENV, "1")
    monkeypatch.setattr(
        os_sandbox, "backend_name",
        lambda: (_ for _ in ()).throw(AssertionError("backend not needed")))
    cmd = os_sandbox.wrap_command(
        [sys.executable, "-c", "pass"],
        cwd=str(tmp_path),
        env={},
        writable_paths=[str(tmp_path)],
        profile_path=str(tmp_path / "sandbox.sb"),
    )
    assert cmd == [sys.executable, "-c", "pass"]


# 敏感 home 路径隐藏方式:目录用 --tmpfs 遮蔽,文件用 /dev/null 只读绑定覆盖。
def test_os_sandbox_wrap_command_masks_sensitive_home_paths(
        tmp_path, monkeypatch):
    from rippletest.runtime import os_sandbox

    secret_dir = tmp_path / "secret_dir"
    secret_file = tmp_path / "secret_file"
    secret_dir.mkdir()
    secret_file.write_text("secret\n", encoding="utf-8")
    monkeypatch.setattr(os_sandbox.sys, "platform", "linux")
    monkeypatch.setattr(os_sandbox, "_bwrap_path", lambda: "/usr/bin/bwrap")
    monkeypatch.setattr(os_sandbox, "_ensure_unprivileged", lambda: None)
    monkeypatch.setattr(
        os_sandbox, "_sensitive_home_paths",
        lambda cwd, writable: [str(secret_dir), str(secret_file)])
    cmd = os_sandbox.wrap_command(
        [sys.executable, "-c", "pass"],
        cwd=str(tmp_path / "wt"),
        env={"HOME": "/home/sandbox"},
        writable_paths=[str(tmp_path / "tmp")],
        profile_path=str(tmp_path / "sandbox.sb"),
    )
    assert ["--tmpfs", str(secret_dir)] == cmd[
        cmd.index("--tmpfs"):cmd.index("--tmpfs") + 2]
    assert ["--ro-bind", "/dev/null", str(secret_file)] == cmd[
        cmd.index("--ro-bind", cmd.index("--ro-bind") + 1):
        cmd.index("--ro-bind", cmd.index("--ro-bind") + 1) + 3]


# 以 root 运行会削弱隔离且破坏设备权限,必须拒绝并抛 SandboxUnavailableError。
def test_os_sandbox_refuses_root(monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(os_sandbox.os, "geteuid", lambda: 0)
    with pytest.raises(
            os_sandbox.SandboxUnavailableError, match="root"):
        os_sandbox._ensure_unprivileged()


# run_process 的 max_memory_bytes 对单个子进程内存施加硬限制,超限终止并报告 stderr。
def test_memory_limit_watchdog_kills_process():
    proc = run_process(
        [sys.executable, "-c",
         ("x = bytearray(200 * 1024 * 1024)\n"
          "x[0] = 1\n"
          "import time; time.sleep(5)\n")],
        timeout=10, max_memory_bytes=64 * 1024 * 1024,
    )
    assert proc.returncode != 0
    assert "memory limit exceeded" in proc.stderr


# 找不到任何 OS 隔离后端时必须 fail closed,不能静默降级为无沙箱执行。
def test_os_sandbox_fails_closed_when_backend_unavailable(monkeypatch):
    from rippletest.runtime import os_sandbox
    monkeypatch.setattr(os_sandbox, "_sandbox_exec_path", lambda: None)
    monkeypatch.setattr(os_sandbox, "_bwrap_path", lambda: None)
    with pytest.raises(os_sandbox.SandboxUnavailableError):
        os_sandbox.backend_name()


# source_rel 指向包目录(src/mypkg)时 sys.path 不能把包内的 graphlib.py 提升为
# 顶层 stdlib 遮蔽;应只把包根父目录加入路径。
def test_source_rel_pointing_to_package_dir_does_not_shadow_stdlib(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(os.path.join(root, "src", "mypkg"))
    os.makedirs(os.path.join(root, "tests"))
    with open(os.path.join(root, "src", "mypkg", "__init__.py"),
              "w", encoding="utf-8") as fh:
        fh.write("import graphlib\nSORTER = graphlib.TopologicalSorter\n")
    with open(os.path.join(root, "src", "mypkg", "graphlib.py"),
              "w", encoding="utf-8") as fh:
        fh.write("SHADOWED = True\n")
    with open(os.path.join(root, "tests", "test_pkg.py"),
              "w", encoding="utf-8") as fh:
        fh.write("import mypkg\n\ndef test_ok():\n    assert mypkg.SORTER is not None\n")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t",
         "commit", "-qm", "init"],
        cwd=root, check=True,
    )
    with SandboxWorktree.for_head(root, source_rel="src/mypkg") as sandbox_wt:
        proc = run_sandbox_pytest(sandbox_wt, ["-q"])
    assert proc.returncode == 0, proc.stdout + proc.stderr
