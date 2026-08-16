import hashlib
import hmac
import json
import os
import subprocess
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from rippletest.paths import is_excluded_from_untracked_scan, is_within
from rippletest.runtime.sandbox_process import resolve_git_commit, run_process


def canonical_json(payload: Any) -> str:
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, default=str)


def canonical_sha256(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def with_checksum(payload: dict) -> dict:
    body = {k: v for k, v in payload.items() if k != "checksum"}
    result = dict(body)
    result["checksum"] = "sha256:" + canonical_sha256(body)
    return result


def serialize_with_checksum(payload: dict) -> str:
    """Serialize a checksummed JSON object without dumping the body twice."""
    body = {k: v for k, v in payload.items() if k != "checksum"}
    body_text = canonical_json(body)
    checksum = "sha256:" + hashlib.sha256(
        body_text.encode("utf-8")).hexdigest()
    if body_text == "{}":
        return '{"checksum":"' + checksum + '"}'
    return body_text[:-1] + ',"checksum":"' + checksum + '"}'


def validate_checksum(payload: dict, *, label: str = "artifact") -> None:
    if not isinstance(payload, dict):
        raise ValueError(f"{label} must be a JSON object")
    checksum = payload.get("checksum")
    if not isinstance(checksum, str) or not checksum.startswith("sha256:"):
        raise ValueError(f"{label} is missing a valid checksum")
    body = {k: v for k, v in payload.items() if k != "checksum"}
    expected = "sha256:" + canonical_sha256(body)
    if not hmac.compare_digest(checksum, expected):
        raise ValueError(f"{label} checksum mismatch")


def _git_bytes(root: str, args: list[str]) -> bytes:
    proc = run_process(["git", "-C", root, *args], text=False, timeout=60)
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout if isinstance(proc.stdout, bytes) else (
        proc.stdout.encode("utf-8"))


def git_dirty_state(root: str) -> tuple[bool, str]:
    # 工作树指纹 = git diff HEAD 的二进制补丁 + 排序后的未跟踪文件路径/大小/
    # 内容哈希;忽略扫描排除项、符号链接和解析到仓库外的路径,既保持确定性
    # 也避免读取宿主文件。
    root_real = os.path.realpath(root)
    diff = _git_bytes(root_real, ["diff", "HEAD", "--binary", "--no-ext-diff"])
    untracked_raw = _git_bytes(
        root_real, ["ls-files", "--others", "--exclude-standard", "-z"])
    untracked: list[tuple[str, int, bytes]] = []
    for raw in untracked_raw.split(b"\0"):
        if not raw:
            continue
        rel_raw = os.fsdecode(raw).replace(os.sep, "/")
        if is_excluded_from_untracked_scan(rel_raw):
            continue
        full = os.path.join(root_real, *rel_raw.split("/"))
        if os.path.islink(full):
            continue
        real = os.path.realpath(full)
        if not is_within(real, root_real):
            continue
        resolved_rel = os.path.relpath(real, root_real).replace(os.sep, "/")
        if is_excluded_from_untracked_scan(resolved_rel) or not os.path.isfile(real):
            continue
        try:
            file_digest = hashlib.sha256()
            size = 0
            with open(real, "rb") as fh:
                while chunk := fh.read(65536):
                    size += len(chunk)
                    file_digest.update(chunk)
        except OSError:
            continue
        untracked.append((rel_raw, size, file_digest.digest()))
    untracked.sort(key=lambda item: item[0])

    digest = hashlib.sha256()
    dirty = bool(diff) or bool(untracked)
    digest.update(b"diff\0")
    digest.update(len(diff).to_bytes(8, "big"))
    digest.update(diff)
    for rel, size, file_hash in untracked:
        encoded = rel.encode("utf-8")
        digest.update(b"file\0")
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
        digest.update(size.to_bytes(8, "big"))
        digest.update(file_hash)
    return dirty, digest.hexdigest()


_REF_CACHE: ContextVar[dict[tuple[str, str], str | None] | None] = ContextVar(
    "ripple_ref_cache", default=None)


@contextmanager
def request_cache():
    # 单次请求内缓存 git ref 解析结果;ContextVar 隔离并发请求和线程。
    token = _REF_CACHE.set({})
    try:
        yield
    finally:
        _REF_CACHE.reset(token)


def resolve_commit(root: str, ref: str) -> str | None:
    cache = _REF_CACHE.get()
    if cache is None:
        return resolve_git_commit(root, ref)
    key = (root, ref)
    if key not in cache:
        cache[key] = resolve_git_commit(root, ref)
    return cache[key]


def resolve_diff_ref(ripple_map: dict, since: str | None = None) -> str:
    return str(since or ripple_map.get("ref") or "HEAD")


def git_head_sha(root: str) -> str | None:
    return resolve_commit(root, "HEAD")


def is_ancestor(root: str, ancestor: str, descendant: str) -> bool:
    if ancestor == descendant:
        return True
    try:
        proc = run_process(
            ["git", "-C", root, "merge-base", "--is-ancestor",
             ancestor, descendant],
            timeout=30,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0
