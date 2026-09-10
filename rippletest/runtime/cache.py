import os
import threading
import weakref
from collections import OrderedDict
from typing import Any, Generic, TypeVar

K = TypeVar("K")
V = TypeVar("V")


# 按 key 惰性发放锁并通过 weak 引用回收无主锁,避免按路径无限增长;
# guard 保证并发首次获取同一 key 时拿到同一把锁。
class KeyedLockRegistry:
    def __init__(self, *, realpath: bool = False) -> None:
        self._guard = threading.Lock()
        self._locks: weakref.WeakValueDictionary[
            Any, threading.Lock
        ] = weakref.WeakValueDictionary()
        self._realpath = realpath

    def lock_for(self, key: Any) -> threading.Lock:
        if self._realpath:
            key = os.path.realpath(key)
        with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._locks[key] = lock
            return lock


# 线程安全的有界 LRU 缓存;get 命中刷新顺序,put 超限淘汰最旧项,
# 供文件 AST/import 图等热点复用同时限制内存。
class BoundedLRU(Generic[K, V]):

    def __init__(self, max_size: int = 128) -> None:
        self.max_size = max(1, int(max_size))
        self._data: OrderedDict[K, V] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: K, default: V | None = None) -> V | None:
        with self._lock:
            if key not in self._data:
                return default
            self._data.move_to_end(key)
            return self._data[key]

    def put(self, key: K, value: V) -> None:
        with self._lock:
            self._data[key] = value
            self._data.move_to_end(key)
            while len(self._data) > self.max_size:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._data)
