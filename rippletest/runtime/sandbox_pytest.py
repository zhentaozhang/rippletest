import importlib.util
import os
import sys
from collections.abc import Iterable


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


# 必须在 import pytest/项目模块前执行(仅依赖内置与 _PATH_CORE):从 sys.path
# 去掉原仓库与工具目录并提前 worktree/source_rel,确保目标包只从沙箱快照导入。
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
import argparse
import contextlib
import json
import math
import resource
import tempfile
import threading

import pytest


# 解析沙箱自身选项；`--` 后以及未识别的参数原样透传给 pytest。
def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, list[str]]:
    if "--" in argv:
        idx = argv.index("--")
        option_args, passthrough = argv[:idx], argv[idx + 1:]
    else:
        option_args, passthrough = argv, []
    p = argparse.ArgumentParser(prog="_sandbox_pytest.py")
    p.add_argument("--orig-root", required=True)
    p.add_argument("--worktree-root", required=True)
    p.add_argument("--source-rel", default=".")
    p.add_argument("--target-pkg", action="append", default=[])
    p.add_argument("--expect-relpath", action="append", default=[])
    p.add_argument("--record-head-out")
    p.add_argument("--focus-file", action="append", default=[])
    p.add_argument("--hit-file")
    p.add_argument("--hit-span")
    p.add_argument("--hit-out")
    p.add_argument("--cpu-limit", type=float, default=120.0)
    p.add_argument("--memory-limit-bytes", type=int, default=1024 * 1024 * 1024)
    p.add_argument("--process-limit", type=int, default=512)
    p.add_argument("--open-file-limit", type=int, default=512)
    p.add_argument("--file-size-limit", type=int, default=64 * 1024 * 1024)
    args, extra = p.parse_known_args(option_args)
    return args, passthrough + extra


# 非关键 rlimit 设置失败可忽略;CPU/进程/文件/内存等关键隔离限制失败必须抛出,
# 避免沙箱在失去限额的情况下继续运行。
def _set_limit(kind: int, value: int) -> None:
    if value < 0:
        return
    try:
        _, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY and hard < value:
            value = hard
        resource.setrlimit(kind, (value, value))
    except (OSError, ValueError):
        strict = tuple(
            getattr(resource, name)
            for name in ("RLIMIT_CPU", "RLIMIT_NPROC",
                         "RLIMIT_NOFILE", "RLIMIT_FSIZE", "RLIMIT_CORE",
                         "RLIMIT_AS")
            if hasattr(resource, name)
        )
        if kind in strict:
            raise


def _apply_resource_limits(args) -> None:
    cpu_seconds = max(1, math.ceil(float(args.cpu_limit or 120.0)))
    _set_limit(resource.RLIMIT_CPU, cpu_seconds)
    if hasattr(resource, "RLIMIT_CORE"):
        _set_limit(resource.RLIMIT_CORE, 0)
    _set_limit(resource.RLIMIT_FSIZE, int(args.file_size_limit))
    _set_limit(resource.RLIMIT_NOFILE, int(args.open_file_limit))
    if hasattr(resource, "RLIMIT_NPROC"):
        _set_limit(resource.RLIMIT_NPROC, int(args.process_limit))
    # RLIMIT_AS 在部分内核(尤其 macOS)不可用;macOS 跳过它,
    # 由父进程 runner / zygote 的 RSS watchdog 执行同一内存上限。
    if hasattr(resource, "RLIMIT_AS") and sys.platform != "darwin":
        _set_limit(resource.RLIMIT_AS, int(args.memory_limit_bytes))


# 以文件路径加载内部辅助模块,避免被测仓库在 sys.path 命中 rippletest 包;
# 临时加入包根支持 rippletest.* 导入,加载后恢复 sys.path 并清理新模块条目。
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
_select_plugin = _load_internal_module(
    "_ripple_select_plugin", "runtime", "pytest_select_plugin.py")


# 收集阶段与结束时扫描已导入的目标包模块路径;任何模块仍解析到原仓库而非
# 沙箱快照即判定 import leak,以专用退出码 97 终止 pytest。
class _ImportGuard:
    def __init__(self, orig_real: str, worktree_real: str,
                 target_pkgs: set[str]):
        self.orig_real = orig_real
        self.worktree_real = worktree_real
        self.target_pkgs = target_pkgs
        self.leaked = False

    def check(self) -> None:
        leaked = []
        for name, mod in list(sys.modules.items()):
            if name.split(".", 1)[0] not in self.target_pkgs:
                continue
            path = getattr(mod, "__file__", None)
            candidates = [path] if path else list(
                getattr(mod, "__path__", ()) or ())
            for cand in candidates:
                if not cand:
                    continue
                real = os.path.realpath(cand)
                if (_PATH_CORE.is_within(real, self.orig_real)
                        and not _PATH_CORE.is_within(real, self.worktree_real)):
                    leaked.append((name, real))
                    break
        if leaked:
            self.leaked = True
            for name, real in leaked:
                print(f"[ripple-sandbox] import leak: {name} -> {real}",
                      file=sys.stderr)
            pytest.exit("sandbox import leak",
                        returncode=97)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_finish(self, session):
        self.check()

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        self.check()


# 在 pytest 会话结束时把 coverage tracer 按测试归属的行命中、未归属的 outside
# 行、耗时与失败 nodeid 写入 out_path;focus_files 限制只汇总指定文件。
def _make_head_recorder(root: str, data_file: str, source: str,
                        out_path: str, focus_files: Iterable[str] | None = None):
    tracer_core = _load_internal_module(
        "_ripple_private_tracer", "runtime", "tracer.py")

    class _HeadRecorder(tracer_core.CoverageTracer):  # type: ignore[name-defined]
        def __init__(self, root: str, data_file: str, source: str,
                     out_path: str, focus: frozenset[str] | None = None):
            super().__init__(root, data_file, source, suffix=False)
            self.out_path = out_path
            self.focus_files = focus
            self.failed_nodeids: set[str] = set()

        def pytest_runtest_logreport(self, report):
            super().pytest_runtest_logreport(report)
            if report.failed:
                self.failed_nodeids.add(report.nodeid)

        def pytest_sessionfinish(self, session, exitstatus):
            self._stop(save=False)
            data = self.cov.get_data()
            result, outside, fixture_lines = tracer_core.split_contexts(
                data, self.root, focus_files=self.focus_files)
            self.merge_fixture_attribution(result, fixture_lines)
            payload = {
                "line_hits": {
                    nodeid: {
                        rel: sorted(lines)
                        for rel, lines in sorted(files.items())
                    }
                    for nodeid, files in sorted(result.items())
                },
                "outside_lines": {
                    rel: sorted(lines)
                    for rel, lines in sorted(outside.items())
                },
                "durations": dict(sorted(self.durations.items())),
                "failed_nodeids": sorted(self.failed_nodeids),
            }
            with open(self.out_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False,
                          separators=(",", ":"))

    focus = frozenset(focus_files) if focus_files else None
    return _HeadRecorder(root, data_file, source, out_path, focus=focus)


# 目标文件行命中 recorder:优先 sys.monitoring(LINE 事件只对目标文件开启),
# 不可用时退回 sys.settrace 并恢复先前 trace hook;结束时输出命中行与范围是否命中。
def _make_hit_recorder(root: str, data_file: str, hit_file: str,
                       start: int, end: int, out_path: str):
    class _HitRecorder:
        # 录制前先确认 hit_file 规范化后仍在沙箱根内，防止 --hit-file 指向宿主文件。
        def __init__(self):
            root_real = os.path.realpath(root)
            self.hit_abs = os.path.realpath(os.path.join(root_real, hit_file))
            if not (self.hit_abs == root_real
                    or self.hit_abs.startswith(root_real + os.sep)):
                raise ValueError(f"hit file escapes snapshot: {hit_file}")
            self.start = start
            self.end = end
            self.out_path = out_path
            self.executed: set[int] = set()
            self._match_cache: dict[str, bool] = {}
            self._previous = None
            self._prev_thread = None
            self._mon_tool_id: int | None = None

        def _is_target(self, filename: str) -> bool:
            matched = self._match_cache.get(filename)
            if matched is None:
                matched = bool(
                    filename
                    and not filename.startswith("<")
                    and (filename == self.hit_abs
                         or os.path.realpath(filename) == self.hit_abs)
                )
                self._match_cache[filename] = matched
            return matched

        def _local_trace(self, frame, event, arg):
            if event == "line":
                self.executed.add(frame.f_lineno)
            return self._local_trace

        def _global_trace(self, frame, event, arg):
            if event == "call" and self._is_target(frame.f_code.co_filename):
                return self._local_trace
            return None

        # 优先使用 CPython 3.12+ sys.monitoring 的 LINE 事件追踪,开销低于
        # sys.settrace;无可用工具 id 时返回 False,由调用方回退 settrace。
        def _start_sysmon(self) -> bool:
            mon = getattr(sys, "monitoring", None)
            if mon is None:
                return False
            tool_id: int | None = None
            for candidate in (4, 5, 3, 2, 1):
                try:
                    mon.use_tool_id(candidate, "ripple_hit")
                    tool_id = candidate
                    break
                except ValueError:
                    continue
            if tool_id is None:
                return False
            self._mon_tool_id = tool_id
            events = mon.events
            disable = mon.DISABLE
            executed = self.executed
            is_target = self._is_target

            def _on_py_start(code, offset):
                if is_target(code.co_filename):
                    mon.set_local_events(tool_id, code, events.LINE)
                return disable

            def _on_line(code, line_number):
                executed.add(line_number)
                return disable

            mon.register_callback(tool_id, events.PY_START, _on_py_start)
            mon.register_callback(tool_id, events.LINE, _on_line)
            mon.set_events(tool_id, events.PY_START)
            return True

        def pytest_sessionstart(self, session):
            if self._start_sysmon():
                return
            self._previous = sys.gettrace()
            self._prev_thread = getattr(threading, "gettrace", lambda: None)()
            sys.settrace(self._global_trace)
            threading.settrace(self._global_trace)

        def pytest_sessionfinish(self, session, exitstatus):
            if self._mon_tool_id is not None:
                mon = sys.monitoring
                tid = self._mon_tool_id
                self._mon_tool_id = None
                mon.set_events(tid, 0)
                mon.register_callback(tid, mon.events.PY_START, None)
                mon.register_callback(tid, mon.events.LINE, None)
                mon.free_tool_id(tid)
            else:
                sys.settrace(self._previous)
                threading.settrace(self._prev_thread)
            executed = sorted(self.executed)
            payload = {
                "executed_lines": executed,
                "hit_target_line": any(
                    self.start <= ln <= self.end for ln in executed),
            }
            with open(self.out_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1)

    return _HitRecorder()


class _SelectedTestsFilter:
    def pytest_collection_modifyitems(self, config, items) -> None:
        _select_plugin.pytest_collection_modifyitems(config, items)


# record-head 与 hit-line 两种录制模式互斥；coverage 临时目录随 with 清理，
# _ImportGuard 捕获 import leak 后统一返回专用退出码 97。
def main(argv: list[str] | None = None) -> int:
    args, pytest_args = _parse_args(list(sys.argv[1:] if argv is None else argv))
    _apply_resource_limits(args)
    orig_real = os.path.realpath(args.orig_root)
    worktree_real = os.path.realpath(args.worktree_root)
    _target_isolation.prepare_sys_path(orig_real, worktree_real, args.source_rel)
    target_pkgs = _target_isolation.detect_target_pkgs(
        worktree_real, args.source_rel, args.expect_relpath)
    target_pkgs.update(args.target_pkg)
    _target_isolation.install_meta_path_proxy(target_pkgs)
    guard = _ImportGuard(orig_real, worktree_real, target_pkgs)
    plugins: list = [guard, _SelectedTestsFilter()]

    if args.record_head_out and args.hit_file:
        print("cannot combine --record-head-out and --hit-file",
              file=sys.stderr)
        return 2
    if args.hit_file:
        if not args.hit_span or not args.hit_out:
            print("--hit-file requires --hit-span and --hit-out",
                  file=sys.stderr)
            return 2
        try:
            start_s, end_s = args.hit_span.split(":", 1)
            start, end = int(start_s), int(end_s)
        except ValueError:
            print("--hit-span must be START:END", file=sys.stderr)
            return 2
    tmp_ctx = (
        tempfile.TemporaryDirectory(prefix="ripple-sbx-cov-")
        if args.record_head_out else contextlib.nullcontext("")
    )
    with tmp_ctx as tmp:
        data_file = os.path.join(tmp, "coverage") if tmp else ""
        if args.record_head_out:
            source_abs = os.path.realpath(
                os.path.join(worktree_real, args.source_rel or "."))
            plugins.append(_make_head_recorder(
                worktree_real, data_file, source_abs, args.record_head_out,
                focus_files=args.focus_file))
        elif args.hit_file:
            try:
                plugins.append(_make_hit_recorder(
                    worktree_real, data_file, args.hit_file, start, end,
                    args.hit_out))
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
        rc = pytest.main(pytest_args, plugins=plugins)
    if guard.leaked:
        return 97
    return int(rc)


if __name__ == "__main__":
    raise SystemExit(main())
