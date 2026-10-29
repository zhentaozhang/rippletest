import ast
import os
import threading
from dataclasses import dataclass
from typing import Any

from rippletest.io import read_python_source

_SNAPSHOT_LOCK = threading.Lock()


@dataclass(frozen=True)
class SourceSnapshot:
    path: str
    source: str
    lines: tuple[str, ...]
    tree: ast.AST | None = None


class SourceSnapshotCache:

    def __init__(
        self,
        store: dict | None = None,
        *,
        lock: Any = None,
    ) -> None:
        self._store = store if store is not None else {}
        self._lock = lock if lock is not None else _SNAPSHOT_LOCK

    def snapshot(
        self,
        path: str,
        *,
        parse: bool = False,
        scope: object = None,
    ) -> SourceSnapshot | None:
        try:
            stat = os.stat(path)
        except OSError:
            return None
        # 键包含 mtime_ns/size 与 scope(通常为 sandbox snapshot id),
        # 文件被替换后自动失效;IO 与解析在锁外执行,仅缓存读写受锁保护。
        key = (
            "source_snapshot", scope, path, parse,
            stat.st_mtime_ns, stat.st_size,
        )
        with self._lock:
            cached = self._store.get(key)
        if isinstance(cached, SourceSnapshot):
            return cached
        try:
            if path.endswith(".py"):
                source = read_python_source(path)
            else:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    source = fh.read()
        except OSError:
            return None
        tree = None
        if parse:
            try:
                tree = ast.parse(source)
            except SyntaxError:
                tree = None
        snapshot = SourceSnapshot(
            path=path,
            source=source,
            lines=tuple(source.splitlines()),
            tree=tree,
        )
        with self._lock:
            self._store[key] = snapshot
        return snapshot


def read_source_snapshot(
    path: str,
    *,
    parse: bool = False,
    cache: SourceSnapshotCache | None = None,
    scope: object = None,
) -> SourceSnapshot | None:
    if cache is None:
        cache = SourceSnapshotCache()
    return cache.snapshot(path, parse=parse, scope=scope)
