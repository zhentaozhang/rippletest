import base64
import hashlib
import os

from rippletest.runtime.cache import BoundedLRU
from rippletest.runtime.file_edit import replace_span
from rippletest.runtime.sandbox import TIMEOUT_RC, SandboxWorktree
from rippletest.runtime.sandbox_process import failed_nodeids

_BASELINE_CACHE: BoundedLRU[tuple[str, str, str], tuple[int, str]] = (
    BoundedLRU(256)
)
_BASELINE_TAIL_LIMIT = 1000


# 保留所有 FAILED nodeid 行与尾部 1000 字符,避免缓存完整长输出;
# 这样缓存条目仍能定位失败节点且限制内存。
def _compact_baseline_output(output: str) -> str:
    """Keep failed nodeid lines + bounded tail so cached entries stay small."""
    if len(output) <= _BASELINE_TAIL_LIMIT:
        return output
    failed = sorted(failed_nodeids(output))
    failed_block = "\n".join(f"FAILED {nodeid}" for nodeid in failed)
    tail = output[-_BASELINE_TAIL_LIMIT:]
    return f"{failed_block}\n{tail}" if failed_block else tail


# 按 byte span 替换原始源码;若 payload 带 orig_b64,先确认当前文件对应
# 区间仍一致,防止对已变化源码应用 mutant 造成错位替换。
def apply_payload_bytes(
    original: bytes,
    path_abs: str,
    payload: dict,
) -> bytes:
    start = int(payload["byte_start"])
    end = int(payload["byte_end"])
    orig_b64 = payload.get("orig_b64")
    if orig_b64 is not None:
        expected = base64.b64decode(orig_b64)
        if original[start:end] != expected:
            raise ValueError(
                f"mutant span mismatch in {path_abs} [{start}:{end}]")
    mut = base64.b64decode(payload["mut_b64"])
    return replace_span(original, start, end, mut)


def replacement_bytes(path_abs: str, payload: dict) -> bytes:
    with open(path_abs, "rb") as fh:
        original = fh.read()
    return apply_payload_bytes(original, path_abs, payload)


# 以 sandbox 快照 + 测试文件 + 原始测试内容哈希为键缓存基线结果,
# 只缓存 rc in (0, 1) 的稳定结果,避免缓存超时/基础设施错误。
def get_or_run_baseline(
    sandbox: SandboxWorktree,
    test_file: str,
    original_text: str,
    run_fn,
    timeout: float,
) -> tuple[int, str]:
    baseline_key = (
        getattr(sandbox, "snapshot_id", os.path.realpath(sandbox.worktree_root)),
        test_file,
        hashlib.sha256(original_text.encode("utf-8")).hexdigest(),
    )
    cached = _BASELINE_CACHE.get(baseline_key)
    if cached is not None:
        return cached
    base_rc, _, base_out = run_fn(sandbox, [test_file], timeout=timeout)
    compact = _compact_baseline_output(base_out)
    if base_rc in (0, 1):
        _BASELINE_CACHE.put(baseline_key, (base_rc, compact))
    return base_rc, compact


def run_sibling_mutants(
    sandbox: SandboxWorktree,
    target_abs: str,
    evals: list[dict],
    primary_id: str | None,
    nodeids: list[str],
    run_fn,
    timeout: float,
) -> tuple[int, int, list[dict]]:
    # 只验证非 primary 且 status 为 survived/gate_unexecuted 的 sibling;
    # 逐个写入 mutant 并跑测试,rc=1 视为被 patch 杀死,超时后剩余记为 skipped。
    candidates = [
        evaluation for evaluation in evals
        if evaluation.get("mutant_id") != primary_id
        and evaluation.get("status", "survived") in ("survived", "gate_unexecuted")
    ]
    if not candidates:
        return 0, 0, []
    operator_results: list[dict] = []
    siblings_killed = 0
    siblings_total = len(candidates)
    timed_out = False
    # 写回原始文件必须在 finally 完成,否则后续 gate/测试会看到残留 mutant。
    with open(target_abs, "rb") as fh:
        original = fh.read()
    wrote = False
    try:
        for evaluation in candidates:
            if timed_out:
                operator_results.append({
                    "mutant_id": evaluation.get("mutant_id"),
                    "operator": evaluation.get("operator", ""),
                    "killed_by_patch": False,
                    "skipped_timeout": True,
                })
                continue
            mutated = apply_payload_bytes(original, target_abs, evaluation)
            with open(target_abs, "wb") as fh:
                fh.write(mutated)
            wrote = True
            src, _, _ = run_fn(sandbox, nodeids, timeout=timeout)
            if src == TIMEOUT_RC:
                timed_out = True
                operator_results.append({
                    "mutant_id": evaluation.get("mutant_id"),
                    "operator": evaluation.get("operator", ""),
                    "killed_by_patch": False,
                    "timed_out": True,
                })
                continue
            killed = src == 1
            if killed:
                siblings_killed += 1
            operator_results.append({
                "mutant_id": evaluation.get("mutant_id"),
                "operator": evaluation.get("operator", ""),
                "killed_by_patch": killed,
            })
    finally:
        if wrote:
            try:
                with open(target_abs, "wb") as fh:
                    fh.write(original)
            except OSError:
                pass
    return siblings_killed, siblings_total, operator_results
