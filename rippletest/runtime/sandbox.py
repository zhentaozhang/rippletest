import os
import shutil
import subprocess
import tempfile
import threading
import uuid
import weakref

from rippletest.paths import (
    is_excluded_from_untracked_scan,
    is_secret_path,
    is_within,
)
from rippletest.runtime.cache import KeyedLockRegistry
from rippletest.runtime.sandbox_process import (
    EXIT_SANDBOX_IMPORT_LEAK,
    TIMEOUT_RC,
    SandboxImportLeakError,
    raise_for_import_leak,
    resolve_git_commit,
    run_process,
    run_process_streaming,
    scrub_env,
)
from rippletest.runtime.sandbox_run import run_sandbox_pytest

__all__ = [
    "EXIT_SANDBOX_IMPORT_LEAK",
    "TIMEOUT_RC",
    "SandboxImportLeakError",
    "SandboxWorktree",
    "is_excluded_from_untracked_scan",
    "is_secret_path",
    "raise_for_import_leak",
    "repo_worktree_lock",
    "run_process",
    "run_process_streaming",
    "run_sandbox_pytest",
    "scrub_env",
]

# 同一 git 仓库的 worktree add/remove/prune 会竞争 .git/worktrees 元数据,
# 按真实仓库根目录串行化;用 weak 引用避免为每个仓库永久保留锁。
_WORKTREE_LOCKS = KeyedLockRegistry(realpath=True)


def repo_worktree_lock(repo_root: str) -> threading.Lock:
    return _WORKTREE_LOCKS.lock_for(repo_root)


# 幂等清理:先尝试 git worktree remove --force,失败也继续删目录并 prune
# 遗留元数据;临时父目录只在我们创建的 ripple-wt-*/wt 布局时一并删除。
def _cleanup_worktree(orig_root: str, worktree_root: str) -> None:
    with repo_worktree_lock(orig_root):
        removed = False
        try:
            proc = run_process(
                ["git", "-C", orig_root, "worktree", "remove",
                 "--force", worktree_root],
                timeout=30,
            )
            removed = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            removed = False
        shutil.rmtree(worktree_root, ignore_errors=True)
        parent = os.path.dirname(worktree_root)
        if (os.path.basename(worktree_root) == "wt"
                and os.path.basename(parent).startswith("ripple-wt-")):
            shutil.rmtree(parent, ignore_errors=True)
        if not removed:
            try:
                run_process(
                    ["git", "-C", orig_root, "worktree", "prune"],
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                pass


class SandboxWorktree:

    def __init__(self, orig_root: str, worktree_root: str, source_rel: str = ".",
                 *, snapshot_id: str | None = None):
        self.orig_root = orig_root
        self.worktree_root = worktree_root
        self.source_rel = source_rel
        self.snapshot_id = snapshot_id or uuid.uuid4().hex
        self._dirty_snapshot: tuple[str, bytes, tuple[str, ...]] | None = None
        self._closed = False
        self._finalizer = weakref.finalize(
            self, _cleanup_worktree, orig_root, worktree_root)

    @classmethod
    def _create(
        cls,
        repo_root: str,
        ref: str,
        source_rel: str = ".",
        *,
        snapshot_id: str | None = None,
    ) -> "SandboxWorktree":
        source_norm = os.path.normpath(source_rel or ".").replace(
            os.sep, "/")
        if (os.path.isabs(source_norm) or source_norm == ".."
                or source_norm.startswith("../")):
            raise ValueError(
                f"source_rel must stay inside the repository: "
                f"{source_rel!r}")
        # 锁内创建 detached worktree;失败时清掉半成品临时目录并 prune,
        # 防止残留 worktree 元数据阻塞同一仓库后续创建。
        orig_root = os.path.realpath(repo_root)
        worktree_lock = repo_worktree_lock(orig_root)
        with worktree_lock:
            parent = os.path.realpath(tempfile.mkdtemp(prefix="ripple-wt-"))
            worktree_root = os.path.join(parent, "wt")
            try:
                proc = run_process(
                    ["git", "-C", orig_root, "worktree", "add", "--detach",
                     worktree_root, ref],
                    timeout=60,
                )
                if proc.returncode != 0:
                    raise RuntimeError(
                        f"git worktree add failed: {proc.stderr.strip()}")
                return cls(orig_root, worktree_root, source_norm,
                           snapshot_id=snapshot_id)
            except Exception:
                shutil.rmtree(parent, ignore_errors=True)
                run_process(["git", "-C", orig_root, "worktree", "prune"],
                            timeout=30)
                raise

    # 以 HEAD 创建快照；默认 include_dirty=True 把当前未提交改动同步进沙箱，
    # 同步失败时关闭刚创建的 worktree 再抛出，避免泄漏。
    @classmethod
    def for_head(
        cls,
        repo_root: str,
        source_rel: str = ".",
        include_dirty: bool = True,
    ) -> "SandboxWorktree":
        sandbox_wt = cls._create(repo_root, "HEAD", source_rel)
        if include_dirty:
            try:
                sandbox_wt._sync_dirty()
            except Exception:
                sandbox_wt.close()
                raise
        return sandbox_wt

    @classmethod
    def for_ref(
        cls,
        repo_root: str,
        ref: str,
        source_rel: str = ".",
    ) -> "SandboxWorktree":
        return cls._create(repo_root, ref, source_rel)

    def clone_snapshot(self) -> "SandboxWorktree":
        # 多 worker 需要独立可写 worktree:以当前 sandbox 的 HEAD 为基点新建,
        # 再应用同一份 dirty diff/未跟踪文件快照,保证各副本内容一致。
        ref = resolve_git_commit(self.worktree_root, "HEAD") or "HEAD"
        clone = self._create(
            self.orig_root, ref, self.source_rel,
            snapshot_id=self.snapshot_id)
        try:
            snapshot = self._dirty_snapshot
            if snapshot is None:
                snapshot = self._collect_dirty_snapshot(self.worktree_root)
                self._dirty_snapshot = snapshot
            clone._apply_dirty_snapshot(*snapshot)
        except Exception:
            clone.close()
            raise
        return clone

    def _sync_dirty(self) -> None:
        snapshot = self._collect_dirty_snapshot(self.orig_root)
        self._apply_dirty_snapshot(*snapshot)
        self._dirty_snapshot = snapshot

    def _collect_dirty_snapshot(
        self, source_root: str,
    ) -> tuple[str, bytes, tuple[str, ...]]:
        diff = run_process(
            ["git", "-C", source_root, "diff", "HEAD", "--binary"],
            text=False, timeout=60,
        )
        if diff.returncode != 0:
            raise RuntimeError(
                f"git diff failed: {diff.stderr.decode('utf-8', 'replace')}")
        untracked = run_process(
            ["git", "-C", source_root, "ls-files", "--others",
             "--exclude-standard", "-z"],
            text=False, timeout=60,
        )
        if untracked.returncode != 0:
            raise RuntimeError(
                "git ls-files untracked failed: "
                + untracked.stderr.decode("utf-8", "replace"))
        # 只快照相对 HEAD 的已跟踪 diff 与未跟踪文件;跳过扫描排除/敏感路径、
        # 符号链接及解析后逃出仓库的路径,避免把仓库外文件带进 sandbox。
        repo_rels: list[str] = []
        src_root_real = os.path.realpath(source_root)
        for raw in untracked.stdout.split(b"\0"):
            if not raw:
                continue
            rel = os.fsdecode(raw).replace(os.sep, "/")
            if is_excluded_from_untracked_scan(rel):
                continue
            src = os.path.join(source_root, rel)
            if os.path.islink(src):
                continue
            src_real = os.path.realpath(src)
            if not is_within(src_real, src_root_real):
                continue
            resolved_rel = os.path.relpath(
                src_real, src_root_real).replace(os.sep, "/")
            if is_excluded_from_untracked_scan(resolved_rel):
                continue
            if not os.path.isfile(src_real):
                continue
            repo_rels.append(rel)
        return source_root, diff.stdout or b"", tuple(repo_rels)

    def _apply_dirty_snapshot(
        self, source_root: str, diff_bytes: bytes,
        untracked_rels: tuple[str, ...],
    ) -> None:
        # 用 git apply --index 在副本中重放已跟踪改动,并复制未跟踪普通文件,
        # 所有写入都落在 clone 的 worktree_root,不改动原始工作树。
        if diff_bytes:
            apply = run_process(
                ["git", "-C", self.worktree_root, "apply", "--index",
                 "--whitespace=nowarn", "-"],
                stdin_data=diff_bytes, text=False, timeout=60,
            )
            if apply.returncode != 0:
                raise RuntimeError(
                    "git apply dirty diff failed: "
                    + apply.stderr.decode("utf-8", "replace"))
        for rel in untracked_rels:
            src = os.path.join(source_root, rel)
            if not os.path.isfile(src):
                continue
            dst = os.path.join(self.worktree_root, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._finalizer()

    def __enter__(self) -> "SandboxWorktree":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()
