import hashlib
import json
import os
import queue
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from rippletest.core import provenance
from rippletest.io import write_bytes_file, write_json_file
from rippletest.runtime.sandbox import SandboxImportLeakError, SandboxWorktree
from rippletest.triage.agent._cluster_selection import (
    build_triage_result,
    item_error_decision,
    select_clusters,
)
from rippletest.triage.agent._loop_core import run_item_loop
from rippletest.triage.agent._loop_support import (
    TokenLedger,
    append_trace,
)
from rippletest.triage.agent.prompts import PROMPT_VERSION
from rippletest.triage.agent.tools import (
    SandboxToolset,
    SandboxZygotePool,
    build_seed_context,
)
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.models import (
    TRIAGE_SCHEMA_VERSION,
    TriageDecision,
    TriageItem,
)
from rippletest.triage.decision.policy import finalize_triage_item

__all__ = [
    "run_item_loop",
    "run_triage_from_artifact",
    "select_clusters",
]


@dataclass
class _ParallelState:
    leak: SandboxImportLeakError | None = None


def _file_sha256(path: str | None) -> str | None:
    if not path:
        return None
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return None


def _resume_fingerprint(
    artifact: dict,
    client: object,
    *,
    max_steps: int,
    max_gate_repairs: int,
    max_probes: int,
    max_tokens: int,
    total_cap: int,
    allowed_tools: set[str] | None,
    intent_file: str | None,
    intent_text: str | None,
    patches_dir: str,
) -> str:
    # resume 指纹覆盖 artifact 身份/checksum、模型、prompt 版本、预算、
    # 允许工具、intent 内容/文件哈希和 patches_dir;任一项变化都不复用旧结论。
    return provenance.canonical_sha256({
        "kind": "triage",
        "schema_version": TRIAGE_SCHEMA_VERSION,
        "artifact": {
            "schema_version": artifact.get("schema_version"),
            "checksum": artifact.get("checksum"),
            "base_ref": artifact.get("base_ref"),
            "head_sha": artifact.get("head_sha"),
            "dirty": artifact.get("dirty"),
            "dirty_sha256": artifact.get("dirty_sha256"),
            "source_rel": artifact.get("source_rel"),
        },
        "model": getattr(client, "model", "fake"),
        "prompt_version": PROMPT_VERSION,
        "max_steps": max_steps,
        "max_gate_repairs": max_gate_repairs,
        "max_probes": max_probes,
        "max_tokens": max_tokens,
        "total_cap": total_cap,
        "patches_dir": os.path.abspath(patches_dir),
        "allowed_tools": (
            sorted(allowed_tools) if allowed_tools is not None else None
        ),
        "intent_text_sha256": (
            hashlib.sha256(intent_text.encode("utf-8")).hexdigest()
            if intent_text is not None else None
        ),
        "intent_file_sha256": _file_sha256(intent_file),
    })


def _load_resumed_items(
    checkpoint_path: str | None,
    resume: bool,
    expected_fingerprint: str | None = None,
) -> dict[tuple[str, str], list[dict]]:
    queued: dict[tuple[str, str], list[dict]] = {}
    # 只复用校验和与指纹都匹配的 checkpoint;带 item_error/token_budget_exhausted
    # 或无法重新通过 schema 校验的条目跳过,避免复用半成品结论。
    if not (resume and checkpoint_path and os.path.exists(checkpoint_path)):
        return queued
    try:
        with open(checkpoint_path, encoding="utf-8") as fh:
            previous = json.load(fh)
        if not isinstance(previous, dict):
            return queued
        provenance.validate_checksum(previous, label="triage checkpoint")
    except (OSError, ValueError, TypeError):
        return queued
    metadata = previous.get("metadata")
    if not isinstance(metadata, dict):
        return queued
    fingerprint = metadata.get("resume_fingerprint")
    if (expected_fingerprint is not None
            and fingerprint != expected_fingerprint):
        return queued
    for raw_item in previous.get("items", []):
        if not isinstance(raw_item, dict):
            continue
        if raw_item.get("reason") in ("item_error", "token_budget_exhausted"):
            continue
        try:
            validated = TriageItem.model_validate(
                raw_item).model_dump(mode="json")
        except (ValidationError, TypeError, ValueError):
            continue
        key = (
            str(validated["cluster_id"]),
            str(validated.get("gap_kind", "")),
        )
        queued.setdefault(key, []).append(validated)
    return queued


def _exhausted_item(cluster_id: str, gap_kind: str) -> dict:
    exhausted = TriageDecision(
        cluster_id=cluster_id,
        gap_kind=gap_kind,
        verdict="unknown",
        oracle_basis="budget_exhausted",
        rationale="total token budget exhausted",
        reason="token_budget_exhausted",
    )
    return finalize_triage_item(
        exhausted, gate=None, steps=0, probes=0, repairs=0,
        prompt_tokens=0, completion_tokens=0,
    )


# 单条 triage 失败转为 item_error 保留可审计结果;但 SandboxImportLeakError
# 表示沙箱隔离被破坏,必须原样向上抛出以终止整批运行。
def _run_cluster_in_sandbox(
    worktree: SandboxWorktree,
    artifact: dict,
    cluster: dict,
    cluster_id: str,
    client,
    *,
    base_factory,
    ledger: TokenLedger,
    max_steps: int,
    max_gate_repairs: int,
    max_probes: int,
    max_tokens: int,
    patches_dir: str,
    intent_file: str | None,
    intent_text: str | None,
    allowed_tools: set[str] | None,
    trace_path: str | None,
    seed_cache: dict | None = None,
    zygotes: SandboxZygotePool | None = None,
) -> dict:
    remaining = ledger.remaining()
    if remaining <= 0:
        return _exhausted_item(cluster_id, str(cluster.get("gap_kind", "")))
    item_usage = {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "cached_tokens": 0,
        "steps": 0,
        "probes": 0,
        "repairs": 0,
    }
    try:
        seed = build_seed_context(
            worktree, artifact, cluster,
            intent_file=intent_file, intent_text=intent_text,
            cache=seed_cache)
        shared_source_cache = None
        if seed_cache is not None:
            from rippletest.triage.agent._seed_source import SEED_CACHE_LOCK
            from rippletest.triage.agent.source_cache import (
                SourceSnapshotCache,
            )

            shared_source_cache = SourceSnapshotCache(
                seed_cache, lock=SEED_CACHE_LOCK)
        with SandboxToolset(
                worktree, artifact, cluster,
                anchor_test_file=seed.test_file,
                max_probes=max_probes,
                base_sandbox_factory=base_factory,
                source_cache=shared_source_cache,
                zygotes=zygotes) as toolset:
            return run_item_loop(
                client, toolset, artifact, cluster, seed,
                max_steps=max_steps,
                max_gate_repairs=max_gate_repairs,
                max_tokens=min(max_tokens, remaining),
                patches_dir=patches_dir,
                intent_text=intent_text or "",
                allowed_tools=allowed_tools,
                trace_path=trace_path,
                item_label=cluster_id,
                token_ledger=ledger,
                usage_out=item_usage,
            )
    except SandboxImportLeakError:
        raise
    except Exception as exc:  # noqa: BLE001
        append_trace(trace_path, {
            "event": "item_error",
            "cluster_id": cluster_id,
            "error": f"{type(exc).__name__}: {exc}",
        })
        return finalize_triage_item(
            item_error_decision(cluster, exc),
            gate=None,
            steps=item_usage["steps"],
            probes=item_usage["probes"],
            repairs=item_usage["repairs"],
            prompt_tokens=item_usage["prompt_tokens"],
            completion_tokens=item_usage["completion_tokens"],
            cached_tokens=item_usage.get("cached_tokens", 0),
        )


# 按需为 base_ref 创建基线 worktree 并在多次调用间复用；close 负责释放，
# 让同一 sandbox 上的多项工具共享基线快照。
def _make_base_factory(worktree: SandboxWorktree, artifact: dict):
    holder: dict[str, SandboxWorktree | None] = {"worktree": None}

    def factory():
        if holder["worktree"] is not None:
            return holder["worktree"]
        base_ref = artifact.get("base_ref")
        if not base_ref:
            return None
        holder["worktree"] = SandboxWorktree.for_ref(
            worktree.orig_root, str(base_ref), source_rel=worktree.source_rel)
        return holder["worktree"]

    def close() -> None:
        if holder["worktree"] is not None:
            holder["worktree"].close()
            holder["worktree"] = None

    return factory, close


def run_triage_from_artifact(
    sandbox_wt: SandboxWorktree,
    artifact: dict,
    client: Any,
    *,
    include_untested_branches: bool = False,
    include_untested_functions: bool = False,
    max_items: int = DEFAULT_TRIAGE_CONFIG.max_items,
    max_steps: int = DEFAULT_TRIAGE_CONFIG.max_steps,
    max_gate_repairs: int = DEFAULT_TRIAGE_CONFIG.max_gate_repairs,
    max_probes: int = DEFAULT_TRIAGE_CONFIG.max_probes,
    max_tokens: int = DEFAULT_TRIAGE_CONFIG.max_tokens,
    max_total_tokens: int | None = None,
    patches_dir: str = DEFAULT_TRIAGE_CONFIG.patches_dir,
    intent_file: str | None = None,
    intent_text: str | None = None,
    allowed_tools: set[str] | None = None,
    checkpoint_path: str | None = None,
    resume: bool = False,
    trace_path: str | None = None,
    triage_workers: int = DEFAULT_TRIAGE_CONFIG.triage_workers,
    write_final_checkpoint: bool = True,
) -> dict:
    total_cap = max_tokens if max_total_tokens is None else max_total_tokens
    ledger = TokenLedger(total_cap)
    # resume 只用指纹匹配的 checkpoint 结果;恢复项的 token usage 也计入
    # ledger,防止续跑绕过总预算。
    resume_fp = _resume_fingerprint(
        artifact, client, max_steps=max_steps,
        max_gate_repairs=max_gate_repairs, max_probes=max_probes,
        max_tokens=max_tokens, total_cap=total_cap,
        allowed_tools=allowed_tools, intent_file=intent_file,
        intent_text=intent_text, patches_dir=patches_dir)
    queued = _load_resumed_items(
        checkpoint_path, resume, expected_fingerprint=resume_fp)
    selected = select_clusters(
        artifact,
        include_untested_branches=include_untested_branches,
        include_untested_functions=include_untested_functions,
        max_items=max_items)
    indexed_items: list[dict | None] = [None] * len(selected)
    pending: list[tuple[int, dict, str]] = []
    lock = threading.Lock()
    checkpoint_lock = threading.Lock()

    def _payload(items: list[dict]) -> dict:
        return provenance.with_checksum(build_triage_result(
            items, client, resume_fingerprint=resume_fp))

    # checkpoint_lock 串行化写盘；lock 只用于抓取已完成 items 快照，
    # 避免序列化/写盘期间阻塞 worker 更新结果。
    def save_checkpoint() -> None:
        if not checkpoint_path:
            return
        with checkpoint_lock:
            with lock:
                ready = [entry for entry in indexed_items if entry is not None]
            payload = _payload(ready)
            data = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            write_bytes_file(
                checkpoint_path, data, prefix=".ripple-tmp-", fsync=False)

    # 先对同文件多 patch 做合并/重验证，再汇总带 checksum 的最终 payload，
    # 并可按需写最终 checkpoint。
    def _finalize_items(
        *,
        write_final_checkpoint: bool = True,
        reconcile_zygote: Any = None,
    ) -> dict:
        from rippletest.triage.decision.patch import reconcile_same_file_patches
        final_items = [entry for entry in indexed_items if entry is not None]
        reconcile_same_file_patches(
            patches_dir, sandbox_wt.worktree_root, final_items,
            sandbox_wt=sandbox_wt, zygote=reconcile_zygote)
        payload = _payload(final_items)
        if checkpoint_path and write_final_checkpoint:
            write_json_file(checkpoint_path, payload, indent=None)
        return payload

    for idx, cluster in enumerate(selected):
        cluster_id = str(cluster.get(
            "cluster_id", f"{cluster['path']}:{cluster.get('lineno')}"))
        gap_kind = str(cluster.get("gap_kind", ""))
        resumed_items = queued.get((cluster_id, gap_kind))
        if resumed_items:
            item = resumed_items.pop(0)
            usage = item.get("usage", {}) or {}
            ledger.add(
                int(usage.get("prompt_tokens", 0))
                + int(usage.get("completion_tokens", 0))
            )
            indexed_items[idx] = item
            append_trace(trace_path, {
                "event": "item_resumed",
                "cluster_id": cluster_id,
            })
        else:
            pending.append((idx, cluster, cluster_id))

    if not pending:
        return _finalize_items(write_final_checkpoint=write_final_checkpoint)

    zygotes = SandboxZygotePool()
    common_kwargs: dict[str, Any] = {
        "ledger": ledger,
        "max_steps": max_steps,
        "max_gate_repairs": max_gate_repairs,
        "max_probes": max_probes,
        "max_tokens": max_tokens,
        "patches_dir": patches_dir,
        "intent_file": intent_file,
        "intent_text": intent_text,
        "allowed_tools": allowed_tools,
        "trace_path": trace_path,
        "zygotes": zygotes,
    }
    workers = max(1, int(triage_workers))
    seed_cache: dict = {}
    # 待处理项按路径/函数名稳定排序,让并发执行顺序与共享 seed/源码缓存命中更稳定。
    pending.sort(key=lambda item: (
        str(item[1].get("path", "")),
        str(item[1].get("qualname", "")),
        item[0],
    ))
    if workers == 1 or len(pending) <= 1:
        base_factory, close_base = _make_base_factory(sandbox_wt, artifact)
        try:
            for idx, cluster, cluster_id in pending:
                indexed_items[idx] = _run_cluster_in_sandbox(
                    sandbox_wt, artifact, cluster, cluster_id, client,
                    base_factory=base_factory, seed_cache=seed_cache,
                    **common_kwargs,
                )
                save_checkpoint()
            return _finalize_items(
                write_final_checkpoint=write_final_checkpoint,
                reconcile_zygote=zygotes.get(sandbox_wt),
            )
        finally:
            zygotes.close()
            close_base()

    # 首个 worker 复用传入的 head worktree,其余按需克隆快照;任务完成后归还
    # slot,避免每个 item 重建 sandbox 快照。
    n_workers = min(workers, len(pending))
    extra_sandboxes: list[SandboxWorktree] = []
    pool_q: queue.Queue[SandboxWorktree | None] = queue.Queue()
    pool_q.put(sandbox_wt)
    for _ in range(n_workers - 1):
        pool_q.put(None)
    state = _ParallelState()
    worker_local = threading.local()
    base_cleanups: list = []
    base_cleanup_lock = threading.Lock()
    clone_lock = threading.Lock()

    # 每个 worker 线程懒创建并复用自己的 base worktree,统一登记 cleanup 以便关闭。
    def _worker_base_factory(worktree: SandboxWorktree):
        holder = getattr(worker_local, "base_holder", None)
        if holder is None:
            holder = _make_base_factory(worktree, artifact)
            worker_local.base_holder = holder
            with base_cleanup_lock:
                base_cleanups.append(holder[1])
        return holder[0]

    try:
        # SandboxImportLeakError 记录到共享 state 并在主线程重新抛出;
        # 其它异常已在 _run_cluster_in_sandbox 内转成 item_error。
        def _worker(idx: int, cluster: dict, cluster_id: str) -> None:
            with lock:
                if state.leak is not None:
                    return
            slot = pool_q.get()
            if slot is None:
                try:
                    slot = sandbox_wt.clone_snapshot()
                except Exception:
                    pool_q.put(None)
                    raise
                with clone_lock:
                    extra_sandboxes.append(slot)
            worktree = slot
            try:
                item = _run_cluster_in_sandbox(
                    worktree, artifact, cluster, cluster_id, client,
                    base_factory=_worker_base_factory(worktree),
                    seed_cache=seed_cache,
                    **common_kwargs,
                )
            except SandboxImportLeakError as exc:
                with lock:
                    if state.leak is None:
                        state.leak = exc
                return
            finally:
                pool_q.put(worktree)
            with lock:
                indexed_items[idx] = item
            save_checkpoint()

        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            futs = [
                executor.submit(_worker, idx, cluster, cid)
                for idx, cluster, cid in pending
            ]
            for fut in futs:
                fut.result()
        if state.leak is not None:
            raise state.leak
        return _finalize_items(
            write_final_checkpoint=write_final_checkpoint,
            reconcile_zygote=zygotes.get(sandbox_wt),
        )
    finally:
        zygotes.close()
        for close_base_fn in base_cleanups:
            close_base_fn()
        for clone in extra_sandboxes:
            clone.close()
