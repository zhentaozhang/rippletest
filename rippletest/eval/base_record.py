import hashlib
import json
import os
import sys
import threading

from rippletest.core import provenance, store
from rippletest.io import write_bytes_file
from rippletest.paths import is_within
from rippletest.runtime.cache import BoundedLRU, KeyedLockRegistry
from rippletest.runtime.sandbox import run_process, scrub_env

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_BOOTSTRAP_SCRIPT = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "_base_record_bootstrap.py")


# 防止目标仓库自带同名工具顶层包/模块:否则 base record 导入工具时会
# 与目标代码共享 import 名,直接拒绝而不是记录错误依赖。
def _source_conflict(worktree_root: str, source_rel: str) -> str | None:
    tool_top = __name__.split(".")[0]
    worktree_real = os.path.realpath(worktree_root)
    candidates = [
        worktree_real,
        os.path.realpath(os.path.join(worktree_real, "src")),
        os.path.realpath(os.path.join(worktree_real, source_rel or ".")),
    ]
    seen: set[str] = set()
    for base in candidates:
        if base in seen:
            continue
        seen.add(base)
        if not is_within(base, worktree_real):
            continue
        pkg_init = os.path.join(base, tool_top, "__init__.py")
        mod_file = os.path.join(base, tool_top + ".py")
        if os.path.isfile(pkg_init) or os.path.isfile(mod_file):
            return (
                f"cannot record base map when target repository provides "
                f"top-level package {tool_top!r}: tool and target would "
                f"share the same import name")
    return None


# 进程内缓存 base map 原始 bytes 并用 singleflight 锁合并同 key 并发请求;
# 磁盘缓存路径由原始仓库、HEAD、source_rel 与 schema version 哈希决定。
_BASE_MAP_CACHE: BoundedLRU[tuple[str, str, str], bytes] = BoundedLRU(128)
_INFLIGHT_LOCKS = KeyedLockRegistry()


def _singleflight_lock(key: tuple[str, str, str]) -> threading.Lock:
    return _INFLIGHT_LOCKS.lock_for(key)


def _cache_get(key: tuple[str, str, str]) -> bytes | None:
    return _BASE_MAP_CACHE.get(key)


def _cache_put(key: tuple[str, str, str], data: bytes) -> None:
    _BASE_MAP_CACHE.put(key, data)


def _restore_map_file(map_file: str, data: bytes) -> None:
    _write_atomic(map_file, data)


def _valid_map_bytes(data: bytes) -> bool:
    try:
        payload = json.loads(data.decode("utf-8"))
        store.validate_map_payload(payload)
    except (UnicodeDecodeError, ValueError, TypeError):
        return False
    return True


# 缺省缓存目录取参数或 RIPPLE_MAP_CACHE_DIR;键包含原始仓库根目录、HEAD、
# source_rel 与 map schema 版本,任一项变化都不复用旧缓存。
def _disk_cache_path(
    cache_dir: str | None,
    orig_real: str,
    head: str,
    source_rel: str,
) -> str | None:
    root = cache_dir or os.environ.get("RIPPLE_MAP_CACHE_DIR", "").strip()
    if not root or not head:
        return None
    raw = (
        f"{orig_real}\x00{head}\x00{source_rel}\x00"
        f"v{store.MAP_SCHEMA_VERSION}"
    ).encode()
    key = hashlib.sha256(raw).hexdigest()[:24]
    return os.path.join(root, f"map_{key}.json")


def _write_atomic(path: str, data: bytes) -> None:
    write_bytes_file(path, data, prefix=".ripple-map-", fsync=True)


def record_base_map(
    orig_root: str,
    worktree_root: str,
    source_rel: str,
    *,
    map_cache_dir: str | None = None,
) -> tuple[int, str]:
    conflict = _source_conflict(worktree_root, source_rel)
    if conflict:
        return 2, conflict
    orig_real = os.path.realpath(orig_root)
    map_file = os.path.join(worktree_root, ".ripple", "map.json")
    head = provenance.git_head_sha(worktree_root) or ""
    cache_key = (orig_real, head, source_rel)
    cached_bytes = _cache_get(cache_key) if head else None
    if cached_bytes is not None:
        _restore_map_file(map_file, cached_bytes)
        return 0, ""
    disk_path = _disk_cache_path(map_cache_dir, orig_real, head, source_rel)
    # 同 (orig_root, head, source_rel) 的并发请求只执行一次 bootstrap,
    # 其余线程拿到锁后先复查内存/磁盘缓存再决定是否复用。
    sf_lock = _singleflight_lock(cache_key) if head else None
    if sf_lock is not None:
        sf_lock.acquire()
    try:
        if head:
            cached_bytes = _cache_get(cache_key)
            if cached_bytes is not None:
                _restore_map_file(map_file, cached_bytes)
                return 0, ""
        if disk_path and os.path.isfile(disk_path):
            try:
                with open(disk_path, "rb") as fh:
                    cached_bytes = fh.read()
                if not _valid_map_bytes(cached_bytes):
                    cached_bytes = None
                else:
                    _restore_map_file(map_file, cached_bytes)
                    if head:
                        _cache_put(cache_key, cached_bytes)
                    return 0, ""
            except OSError:
                pass
        # 用最小环境启动独立解释器跑 bootstrap:PYTHONPATH 前置工具根目录
        # 和 worktree,并过滤指向原始仓库的条目,避免导入宿主源码。
        env = scrub_env()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        paths = [_REPO_ROOT, worktree_root]
        for entry in env.get("PYTHONPATH", "").split(os.pathsep):
            if not entry:
                continue
            real = os.path.realpath(entry)
            if is_within(real, orig_real):
                continue
            if entry not in paths:
                paths.append(entry)
        env["PYTHONPATH"] = os.pathsep.join(paths)
        proc = run_process(
            [sys.executable, "-B", _BOOTSTRAP_SCRIPT,
             orig_real, os.path.realpath(worktree_root), source_rel, _REPO_ROOT],
            cwd=worktree_root, env=env, timeout=600,
        )
        # bootstrap 成功且生成了 map 时才更新内存/磁盘缓存;
        # 缓存写入失败不影响本次记录结果。
        if proc.returncode == 0 and head and os.path.exists(map_file):
            try:
                with open(map_file, "rb") as fh:
                    data = fh.read()
                _cache_put(cache_key, data)
                if disk_path:
                    _write_atomic(disk_path, data)
            except OSError:
                pass
        return proc.returncode, proc.stdout + proc.stderr
    finally:
        if sf_lock is not None:
            sf_lock.release()
