import os
import sys
import weakref
from collections.abc import Iterable
from typing import Any

from rippletest.paths import IGNORED_DIRS

os.environ["COVERAGE_CORE"] = "ctrace"

import coverage
import pytest

IGNORED_EXT = frozenset({".py", ".pyc", ".pyo", ".pyd"})
FIXTURE_CTX_PREFIX = "__ripple_fix__:"
_PYTEST_CONFIG_NAMES = frozenset({
    "pytest.ini", ".pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
})


# sys.addaudithook 没有卸载 API,重复注册会累积回调;全进程只安装一次,
# 用 weakref 指向当前 tracer,stop 后置空以避免阻止 tracer 被回收。
class _AuditHookRegistry:
    tracer_ref: weakref.ReferenceType | None = None
    installed = False

    @classmethod
    def dispatch(cls, event: str, args) -> None:
        if event != "open" or cls.tracer_ref is None:
            return
        active = cls.tracer_ref()
        if active is not None:
            active._audit(event, args)

    @classmethod
    def attach(cls, tracer) -> None:
        cls.tracer_ref = weakref.ref(tracer)
        if not cls.installed:
            sys.addaudithook(cls.dispatch)
            cls.installed = True

    @classmethod
    def detach(cls, tracer) -> None:
        current = cls.tracer_ref() if cls.tracer_ref is not None else None
        if current is tracer:
            cls.tracer_ref = None


def nodeid_of(item: Any) -> str:
    # pytest-xdist 会给 loadgroup 测试的 nodeid 追加 "@group" 后缀;
    # 这里统一剥掉,保证 map 在不同 worker 数/单进程之间一致。
    base = item.nodeid
    groups = {
        str(mark.args[0] if mark.args
            else mark.kwargs.get("name", "default"))
        for mark in item.iter_markers("xdist_group")
    }
    if groups:
        suffix = "@" + "_".join(sorted(groups))
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def scope_owner_id(item: Any, scope: str) -> str:
    # 非 function scope 的 fixture 只按所属节点(session/package/module/class)
    # 执行一次;归到稳定 owner 才能在 fixture 变化时找到所有消费者。
    if scope == "session":
        return "."
    holder_types = {
        "package": getattr(pytest, "Package", None),
        "module": pytest.Module,
        "class": pytest.Class,
    }
    holder = holder_types.get(scope)
    if holder is not None and hasattr(item, "listchain"):
        for node in reversed(item.listchain()):
            if isinstance(node, holder) and getattr(node, "nodeid", None):
                return nodeid_of(node)
    module_part = item.nodeid.split("::", 1)[0]
    if scope == "module":
        return module_part
    if scope == "package":
        return os.path.dirname(module_part) or "."
    if scope == "class":
        chunks = item.nodeid.split("::")
        return "::".join(chunks[:2]) if len(chunks) >= 3 else item.nodeid
    return nodeid_of(item)


def fixture_context_key(fixturedef: Any, owner: str) -> str:
    # key 组合 scope、owner、baseid、argname,使同名 fixture 在不同包/类/
    # 作用域的实例互不混淆。
    return (
        f"{FIXTURE_CTX_PREFIX}{fixturedef.scope}::{owner}::"
        f"{fixturedef.baseid}::{fixturedef.argname}"
    )


def split_contexts(
    data: Any,
    root: str,
    *,
    focus_files: Iterable[str] | None = None,
) -> tuple[
        dict[str, dict[str, set[int]]],
        dict[str, set[int]],
        dict[str, dict[str, set[int]]]]:
    per_test: dict[str, dict[str, set[int]]] = {}
    outside: dict[str, set[int]] = {}
    per_fixture: dict[str, dict[str, set[int]]] = {}
    normalized_root = os.path.realpath(root)
    focus = None
    if focus_files is not None:
        focus = {
            os.path.normpath(str(path).replace("\\", "/")).replace(
                os.sep, "/")
            for path in focus_files
        }
    # coverage 上下文分三类:普通测试执行、fixture 执行(带 FIXTURE_CTX_PREFIX,
    # 后续按依赖图合并给消费者)以及测试外执行(outside)。
    for raw_path in data.measured_files():
        rel = os.path.relpath(
            os.path.realpath(raw_path), normalized_root).replace(os.sep, "/")
        if focus is not None and rel not in focus:
            continue
        for line_number, context_list in data.contexts_by_lineno(
                raw_path).items():
            for context in context_list:
                if not context:
                    bucket = outside
                    target = bucket.setdefault(rel, set())
                elif context.startswith(FIXTURE_CTX_PREFIX):
                    bucket = per_fixture.setdefault(context, {})
                    target = bucket.setdefault(rel, set())
                else:
                    bucket = per_test.setdefault(context, {})
                    target = bucket.setdefault(rel, set())
                target.add(line_number)
    return per_test, outside, per_fixture


class _ReadAccessResolver:
    def __init__(self, root: str) -> None:
        self.root = root
        self._real_cache: dict[str, str | None] = {}
        self._raw_cache: dict[str, str | None] = {}

    def resolve(self, path: str) -> str | None:
        # 只追踪仓库内、非 Python 文件的读取;原始路径与 realpath 双缓存,
        # 避免重复解析符号链接和重复 open 带来的开销。
        if path in self._raw_cache:
            return self._raw_cache[path]
        if os.path.splitext(path)[1].lower() in IGNORED_EXT:
            self._raw_cache[path] = None
            return None
        real = os.path.realpath(path)
        if real in self._real_cache:
            result = self._real_cache[real]
            self._raw_cache[path] = result
            return result
        result = self._relative_source(real)
        self._real_cache[real] = result
        self._raw_cache[path] = result
        return result

    def _relative_source(self, real_path: str) -> str | None:
        relative = os.path.relpath(real_path, self.root)
        if (relative == ".." or relative.startswith(".." + os.sep)
                or os.path.isabs(relative)):
            return None
        relative = relative.replace(os.sep, "/")
        if os.path.splitext(relative)[1].lower() in IGNORED_EXT:
            return None
        if not os.path.isfile(real_path):
            return None
        for part in relative.split("/"):
            if part in IGNORED_DIRS or part.endswith(
                    (".egg-info", ".dist-info")):
                return None
        return relative


# 记录测试对 fixture 的消费关系以及 fixture 间依赖;closure 用于把 fixture
# 执行行/读取归属沿依赖链合并给实际消费它的测试。
class _FixtureDependencyGraph:
    def __init__(self) -> None:
        self.consumers: dict[str, set[str]] = {}
        self.dependencies: dict[str, set[str]] = {}

    def add_consumer(self, nodeid: str, fixture_key: str) -> None:
        self.consumers.setdefault(nodeid, set()).add(fixture_key)

    def add_dependency(self, context: str | None, fixture_key: str) -> None:
        if (context is not None
                and context.startswith(FIXTURE_CTX_PREFIX)
                and context != fixture_key):
            self.dependencies.setdefault(context, set()).add(fixture_key)

    def closure(self, keys) -> set[str]:
        pending = list(keys)
        result: set[str] = set()
        while pending:
            key = pending.pop()
            if key in result:
                continue
            result.add(key)
            pending.extend(self.dependencies.get(key, ()))
        return result

    def merge_worker_payload(self, output: dict) -> None:
        for nodeid, keys in output.get("ripple_fixture_consumers", {}).items():
            self.consumers.setdefault(nodeid, set()).update(keys)
        for parent, children in output.get("ripple_fixture_deps", {}).items():
            self.dependencies.setdefault(parent, set()).update(children)

    # 只读取 item 上已激活的 fixture 定义,不为未加载 fixture 触发 request
    # lookup(可能失败或执行 fixture);静态候选优先非 function 作用域的最后
    # 定义,否则退回最后定义。
    @staticmethod
    def active_fixture_defs(item):
        request = getattr(item, "_request", None)
        if request is None:
            return
        active = getattr(request, "_fixture_defs", {}) or {}
        info = getattr(item, "_fixtureinfo", None)
        known = getattr(info, "name2fixturedefs", {}) or {}
        names = set(getattr(item, "fixturenames", ()) or ()) | set(active)
        for name in names:
            definition = active.get(name)
            if definition is None:
                candidates = known.get(name) or ()
                definition = next(
                    (
                        entry for entry in reversed(candidates)
                        if getattr(entry, "scope", "function") != "function"
                    ),
                    candidates[-1] if candidates else None,
                )
            if definition is not None:
                yield definition


# coverage 上下文追踪器:按测试/fixture 归属记录行命中、读取文件、耗时及 fixture
# 依赖关系,供 sessionfinish 汇总或子进程上报。
class CoverageTracer:
    def __init__(self, root: str, data_file: str, source, suffix: bool,
                 omit: list[str] | None = None):
        self.root = os.path.realpath(root)
        self.cov = coverage.Coverage(
            data_file=data_file,
            data_suffix=suffix or None,
            branch=False,
            source=[source] if isinstance(source, str) else list(source),
            omit=omit or [],
            config_file=False,
        )
        self.cov.start()
        self.reads: dict[str, set[str]] = {}
        self.durations: dict[str, float] = {}
        self._ids: dict[str, str] = {}
        self._current: str | None = None
        self._ctx_stack: list[str | None] = []
        self._fixtures = _FixtureDependencyGraph()
        self._owner_cache: dict[tuple[str, str], str] = {}
        self._read_resolver = _ReadAccessResolver(self.root)
        self.outside_reads: set[str] = set()
        self._tracing = True
        _AuditHookRegistry.attach(self)

    @property
    def fixture_consumers(self) -> dict[str, set[str]]:
        return self._fixtures.consumers

    @property
    def fixture_deps(self) -> dict[str, set[str]]:
        return self._fixtures.dependencies

    def worker_payload(self) -> dict:
        return {
            "ripple_reads": {
                nodeid: sorted(files)
                for nodeid, files in self.reads.items()
            },
            "ripple_outside_reads": sorted(self.outside_reads),
            "ripple_durations": dict(self.durations),
            "ripple_fixture_consumers": {
                nodeid: sorted(keys)
                for nodeid, keys in self.fixture_consumers.items()
            },
            "ripple_fixture_deps": {
                parent: sorted(children)
                for parent, children in self.fixture_deps.items()
            },
        }

    def merge_worker_payload(self, output: dict) -> None:
        for nodeid, files in output.get("ripple_reads", {}).items():
            self.reads.setdefault(nodeid, set()).update(files)
        self.outside_reads.update(output.get("ripple_outside_reads", ()))
        for nodeid, seconds in output.get("ripple_durations", {}).items():
            self.durations[nodeid] = (
                self.durations.get(nodeid, 0.0) + seconds)
        self._fixtures.merge_worker_payload(output)

    def _audit(self, event: str, args) -> None:
        if event != "open" or not self._tracing:
            return
        try:
            path = self._extract_open_path(args)
            mode = args[1] if len(args) > 1 else None
            flags = args[2] if len(args) > 2 else None
            if path is None or not self._open_is_read(mode, flags):
                return
            rel = self._resolve_read(path)
            if rel is None:
                return
            # 测试外读取 pytest 配置文件属于配置变化规则,不计入 outside_reads,
            # 避免同一变更被数据依赖规则重复放大。
            if self._current is None:
                if os.path.basename(rel) not in _PYTEST_CONFIG_NAMES:
                    self.outside_reads.add(rel)
            else:
                self.reads.setdefault(self._current, set()).add(rel)
        except Exception:  # noqa: BLE001
            return

    @staticmethod
    def _extract_open_path(args) -> str | None:
        raw = args[0] if args else None
        if isinstance(raw, bytes):
            return os.fsdecode(raw)
        if isinstance(raw, str):
            return raw
        return None

    @staticmethod
    def _open_is_read(mode: object, flags: object) -> bool:
        if isinstance(mode, str):
            return "r" in mode or "+" in mode
        if mode is None and isinstance(flags, int):
            write_only = bool(flags & os.O_WRONLY) and not bool(
                flags & os.O_RDWR)
            return not write_only
        return True

    def _resolve_read(self, path: str) -> str | None:
        return self._read_resolver.resolve(path)

    def _record_read(self, nodeid: str, path: str) -> None:
        rel = self._resolve_read(path)
        if rel is not None:
            self.reads.setdefault(nodeid, set()).add(rel)

    def _enter_item(self, item) -> None:
        nodeid = nodeid_of(item)
        self._ids[item.nodeid] = nodeid
        self.cov.switch_context(nodeid)
        self._current = nodeid

    def _leave_item(self) -> None:
        self._current = None
        self.cov.switch_context("")

    # 登记当前 item 依赖的非 function 作用域 fixture；function 作用域 fixture
    # 在 item 自身上下文里执行，不再单独绑定 scope owner。
    def _register_item_fixtures(self, item, nodeid: str) -> None:
        for definition in self._fixtures.active_fixture_defs(item):
            scope = getattr(definition, "scope", "function")
            if scope == "function":
                continue
            owner_key = (nodeid, scope)
            owner = self._owner_cache.get(owner_key)
            if owner is None:
                owner = scope_owner_id(item, scope)
                self._owner_cache[owner_key] = owner
            key = fixture_context_key(definition, owner)
            self._fixtures.add_consumer(nodeid, key)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_setup(self, item):
        self._enter_item(item)
        try:
            return (yield)
        finally:
            self._register_item_fixtures(item, nodeid_of(item))

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        nodeid = nodeid_of(item)
        self._enter_item(item)
        try:
            return (yield)
        finally:
            self._register_item_fixtures(item, nodeid)

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_teardown(self, item):
        try:
            return (yield)
        finally:
            self._leave_item()

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope == "function" or not self._tracing:
            return (yield)
        pyfunc = getattr(request, "_pyfuncitem", None) or request.node
        owner = scope_owner_id(pyfunc, fixturedef.scope)
        key = fixture_context_key(fixturedef, owner)
        if isinstance(pyfunc, pytest.Item):
            self._fixtures.add_consumer(nodeid_of(pyfunc), key)
        # fixture setup 期间把 coverage 上下文切到 fixture key,记录它实际
        # 执行的行;结束后在 finally 中恢复上一个上下文。
        self._fixtures.add_dependency(self._current, key)
        self._ctx_stack.append(self._current)
        self.cov.switch_context(key)
        self._current = key
        try:
            return (yield)
        finally:
            previous = self._ctx_stack.pop()
            self._current = previous
            self.cov.switch_context(previous or "")

    def pytest_runtest_logreport(self, report):
        if not self._tracing:
            return
        nodeid = self._ids.get(report.nodeid, report.nodeid)
        self.durations[nodeid] = (
            self.durations.get(nodeid, 0.0) + report.duration)

    def _stop(self, *, save: bool = True) -> None:
        self._current = None
        self._tracing = False
        _AuditHookRegistry.detach(self)
        self.cov.stop()
        if save:
            self.cov.save()

    def merge_fixture_attribution(
        self,
        result: dict[str, dict[str, set[int]]],
        fixture_lines: dict[str, dict[str, set[int]]],
    ) -> None:
        # fixture 的执行行与读取依赖先按依赖图闭包展开到实际消费它的测试,
        # 再删除仅以 fixture key 暂存的读取记录,避免泄漏进 map。
        closure_cache: dict[str, set[str]] = {}

        def closure_of(key: str) -> set[str]:
            cached = closure_cache.get(key)
            if cached is not None:
                return cached
            pending = [key]
            found: set[str] = set()
            while pending:
                current = pending.pop()
                if current in found:
                    continue
                found.add(current)
                pending.extend(self._fixtures.dependencies.get(current, ()))
            closure_cache[key] = found
            return found

        for nodeid, direct_keys in self._fixtures.consumers.items():
            expanded: set[str] = set()
            for key in direct_keys:
                expanded.update(closure_of(key))
            for key in expanded:
                for rel, lines in fixture_lines.get(key, {}).items():
                    result.setdefault(nodeid, {}).setdefault(
                        rel, set()).update(lines)
                inherited = self.reads.get(key)
                if inherited:
                    self.reads.setdefault(nodeid, set()).update(inherited)
        stale = [
            key for key in self.reads
            if key.startswith(FIXTURE_CTX_PREFIX)
        ]
        for key in stale:
            del self.reads[key]
