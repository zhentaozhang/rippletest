import os
import re
import subprocess
from collections.abc import Sequence
from typing import Any

from rippletest.runtime import pytest_args

_BANNER_PATTERN = re.compile(
    r"^(?:={3,}\s.+\s={3,}|_{3,}\s.+\s_{3,})$")
_ERROR_NODE_PATTERN = re.compile(
    r"^ERROR (\S+?)(?: - .*)?$", re.MULTILINE)


def _banner_terminates(line: str, have_entries: bool) -> bool:
    if not _BANNER_PATTERN.match(line):
        return False
    return have_entries or "ERRORS" in line or "short test summary" in line


def parse_collected_nodeids(stdout: str) -> set[str]:
    # shortcut: 依赖 pytest -q 的文本收集输出解析 nodeid;若插件/自定义输出
    # 出现大量含 '::' 的横幅行,改用结构化 pytest 报告接口。
    collected: set[str] = set()
    for line in stdout.splitlines():
        if _banner_terminates(line, bool(collected)):
            break
        if not line or line[0].isspace():
            continue
        if _BANNER_PATTERN.match(line):
            continue
        token = line.strip()
        if "::" in token and not token.startswith("ERROR "):
            collected.add(token)
    return collected


def _from_sandbox(sandbox, path: str | None,
                  timeout: float) -> subprocess.CompletedProcess:
    from rippletest.runtime.sandbox_process import raise_for_import_leak
    from rippletest.runtime.sandbox_run import run_sandbox_pytest

    arguments = ["--collect-only", "-q", "--disable-warnings"]
    if path:
        arguments.append(path)
    result = run_sandbox_pytest(sandbox, arguments, timeout=timeout)
    raise_for_import_leak(result)
    return result


def _from_local_process(path: str | None, cwd: str | None,
                        timeout: float) -> subprocess.CompletedProcess:
    from rippletest.runtime.sandbox_process import run_process

    arguments = ["--collect-only", "-q", "--disable-warnings"]
    if path:
        arguments.append(path)
    command = pytest_args.pytest_command(arguments)
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    return run_process(
        command, cwd=cwd, env=environment, timeout=timeout)


def collect_files(
    paths: Sequence[str],
    cwd: str | None = None,
    *,
    sandbox: Any = None,
    timeout: float = 300.0,
) -> tuple[set[str], set[str]]:
    """Collect pytest nodeids for a specific subset of test files only."""
    if not paths:
        return set(), set()
    if sandbox is not None:
        from rippletest.runtime.sandbox_process import raise_for_import_leak
        from rippletest.runtime.sandbox_run import run_sandbox_pytest

        arguments = ["--collect-only", "-q", "--disable-warnings", *paths]
        result = run_sandbox_pytest(sandbox, arguments, timeout=timeout)
        raise_for_import_leak(result)
    else:
        from rippletest.runtime.sandbox_process import run_process

        arguments = ["--collect-only", "-q", "--disable-warnings", *paths]
        command = pytest_args.pytest_command(arguments)
        environment = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        result = run_process(
            command, cwd=cwd, env=environment, timeout=timeout)
    nodeids = parse_collected_nodeids(result.stdout)
    broken = {
        match.group(1)
        for match in _ERROR_NODE_PATTERN.finditer(result.stdout)
    }
    if result.returncode not in (0, 5) and not broken:
        broken = set(paths)
    return nodeids, broken


# pytest 返回码非 0/5 且没有解析到 ERROR nodeid 时，把请求路径整体标记为
# broken，避免收集失败被误当作空测试集合。
def collect_suite(
    path: str | None = None,
    cwd: str | None = None,
    *,
    sandbox: Any = None,
    timeout: float = 300.0,
) -> tuple[set[str], set[str]]:
    if sandbox is not None:
        result = _from_sandbox(sandbox, path, timeout)
    else:
        result = _from_local_process(path, cwd, timeout)
    nodeids = parse_collected_nodeids(result.stdout)
    broken = {
        match.group(1)
        for match in _ERROR_NODE_PATTERN.finditer(result.stdout)
    }
    if result.returncode not in (0, 5) and not broken:
        broken = {path or "."}
    return nodeids, broken
