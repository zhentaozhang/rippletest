import json
import os
import tempfile
import threading
import tokenize
from typing import Any

from rippletest.runtime.cache import KeyedLockRegistry

# 按真实路径分发的锁;write_bytes_file 靠临时文件+原子替换并发安全,
# append_text_file 需要锁串行追加避免交错写坏 JSONL/日志。
_PATH_LOCKS = KeyedLockRegistry(realpath=True)


def _path_lock(path: str) -> threading.Lock:
    return _PATH_LOCKS.lock_for(path)


# 同目录临时文件写完 fsync 后 os.replace 原子覆盖目标;异常时删除临时
# 文件不留半成品;fsync_dir=True 时额外 fsync 父目录以持久化元数据。
def write_bytes_file(
    path: str,
    data: bytes,
    *,
    prefix: str = ".ripple-tmp-",
    fsync: bool = True,
    fsync_dir: bool = False,
) -> str:
    parent = os.path.dirname(path)
    dir_path = parent or "."
    os.makedirs(dir_path, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=dir_path)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            if fsync:
                os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        if fsync_dir:
            try:
                dir_fd = os.open(dir_path, os.O_RDONLY)
            except OSError:
                dir_fd = None
            if dir_fd is not None:
                try:
                    os.fsync(dir_fd)
                except OSError:
                    pass
                finally:
                    os.close(dir_fd)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return path


def write_text_file(path: str, text: str) -> str:
    return write_bytes_file(
        path, text.encode("utf-8"), prefix=".ripple-tmp-", fsync_dir=True)


def append_text_file(path: str, text: str) -> str:
    with _path_lock(path):
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
    return path


def read_python_source(path: str) -> str:
    """Read a Python source file respecting PEP 263 encoding cookies."""
    try:
        with tokenize.open(path) as fh:
            return fh.read()
    except (SyntaxError, LookupError, UnicodeDecodeError):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read()


# indent=None 使用紧凑分隔符(用于大 artifact/checkpoint),ensure_ascii=False
# 保留中文;最终经 write_text_file 原子写入。
def write_json_file(
    path: str,
    data: Any,
    *,
    indent: int | None = 1,
) -> str:
    separators = (",", ":") if indent is None else None
    return write_text_file(
        path,
        json.dumps(
            data, indent=indent, separators=separators, ensure_ascii=False),
    )
