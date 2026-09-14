import os
import queue
import re
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from rippletest.probe.budget import ProbeBudget
from rippletest.probe.candidates import (
    SourceCandidateCache,
    line_spans_by_path,
)
from rippletest.probe.cluster import (
    MutantEvaluation,
    MutantStatus,
    preview_line,
)
from rippletest.probe.coverage_bridge import HeadCoverageBridgeResult
from rippletest.probe.operators import (
    MutantCandidate,
    apply_mutant,
)
from rippletest.runtime.file_edit import replaced_file
from rippletest.runtime.sandbox import (
    SandboxImportLeakError,
    SandboxWorktree,
    raise_for_import_leak,
    run_sandbox_pytest,
)
from rippletest.runtime.sandbox_process import first_failed_nodeid
from rippletest.runtime.sandbox_zygote import SandboxZygote

_REAL_RUN_SANDBOX_PYTEST = run_sandbox_pytest


@dataclass(frozen=True)
class MutationRun:
    evaluations: tuple[MutantEvaluation, ...]
    probe_only_sec: float
    invalid_syntax_dropped: int = 0


@dataclass(frozen=True)
class _CandidateTask:
    mutant_id: str
    candidate: MutantCandidate
    path: str
    qualname: str
    span_start: int
    span_end: int
    covering_tests: tuple[str, ...]


def _parse_killed_by(stdout: str, stderr: str) -> str | None:
    return first_failed_nodeid(stdout + "\n" + stderr)


_COUNT_RE = re.compile(
    r"\b\d+\s+(?:passed|failed|skipped|xfailed|xpassed|errors?)\b"
)


# 从 pytest 尾部摘要行累加各结果计数;优先解析带耗时的最后一行摘要,
# 找不到时退回任意含计数的行;无摘要返回 None。
def _parse_tests_run(stdout: str, stderr: str) -> int | None:
    lines = [ln.strip() for ln in stdout.splitlines() if ln.strip()]
    summary_line = ""
    for ln in reversed(lines):
        if _COUNT_RE.search(ln) and re.search(r"\bin\s+[\d.]+s\b", ln):
            summary_line = ln
            break
    if not summary_line:
        for ln in reversed(lines):
            if _COUNT_RE.search(ln):
                summary_line = ln
                break
    if not summary_line:
        return None
    counts = re.findall(
        r"(\d+)\s+(?:passed|failed|skipped|xfailed|xpassed|errors?)\b",
        summary_line,
    )
    if not counts:
        return None
    return sum(int(n) for n in counts)


# 估算在 max_tests 截断下覆盖测试的总耗时：按单测耗时升序取最快的最多
# max_tests 个，未知耗时按 1s 计。
def _estimated_duration(
    covering_tests: tuple[str, ...],
    durations: dict[str, float],
    max_tests: int,
) -> float:
    if not covering_tests:
        return 0.0
    ordered = sorted(
        set(covering_tests),
        key=lambda n: (durations.get(n, float("inf")), n),
    )[: max(1, max_tests)]
    total = 0.0
    for nodeid in ordered:
        dur = durations.get(nodeid)
        total += dur if dur is not None else 1.0
    return round(total, 1)


def _interleave_by_function(
    pending: list[_CandidateTask],
    durations: dict[str, float],
    max_tests: int,
) -> list[_CandidateTask]:
    # 按 priority 和 (文件, 函数) 分组轮转出队,避免单个函数的高密度候选
    # 占满 max_mutants/time_budget;同组内优先预计耗时短、覆盖测试少的候选。
    by_priority: dict[int, dict[tuple[str, str], deque[_CandidateTask]]] = {}
    for task in pending:
        prio_bucket = by_priority.setdefault(task.candidate.priority, {})
        key = (task.path, task.qualname)
        prio_bucket.setdefault(key, deque()).append(task)
    ordered: list[_CandidateTask] = []
    for prio in sorted(by_priority):
        groups = by_priority[prio]
        for q in groups.values():
            sorted_items = sorted(
                q,
                key=lambda t: (
                    _estimated_duration(t.covering_tests, durations, max_tests),
                    len(t.covering_tests),
                    t.candidate.byte_start,
                    t.candidate.operator,
                ),
            )
            q.clear()
            q.extend(sorted_items)
        group_keys = sorted(
            groups,
            key=lambda k: (
                _estimated_duration(
                    groups[k][0].covering_tests, durations, max_tests),
                len(groups[k][0].covering_tests),
                k,
            ),
        )
        while group_keys:
            next_keys = []
            for key in group_keys:
                q = groups[key]
                if q:
                    ordered.append(q.popleft())
                if q:
                    next_keys.append(key)
            group_keys = next_keys
    return ordered


def _collect_candidate_tasks(
    sandbox: SandboxWorktree,
    bridge: HeadCoverageBridgeResult,
    tier: str,
    max_tests_per_mutant: int = 40,
) -> tuple[list[_CandidateTask], int]:
    # 按语句 span 收集候选,多个语句可能命中同一候选,按
    # (path, 字节区间, operator) 去重后再按函数轮转排序并分配稳定 mutant_id。
    spans_by_path = line_spans_by_path(bridge.executed)
    source_cache = SourceCandidateCache(sandbox.worktree_root)
    pending: list[_CandidateTask] = []
    seen: set[tuple[str, int, int, str]] = set()
    for stmt in bridge.executed:
        path = stmt.path
        if not source_cache.raw(path):
            continue
        candidates = source_cache.candidates_for_span(
            path, tier=tier,
            span=(stmt.span_start, stmt.span_end),
            line_spans=spans_by_path.get(path),
        )
        for cand in candidates:
            key = (path, cand.byte_start, cand.byte_end, cand.operator)
            if key in seen:
                continue
            seen.add(key)
            pending.append(_CandidateTask(
                mutant_id="", candidate=cand, path=path,
                qualname=stmt.qualname, span_start=stmt.span_start,
                span_end=stmt.span_end, covering_tests=stmt.covering_tests,
            ))
    interleaved = _interleave_by_function(
        pending, bridge.durations, max_tests_per_mutant)
    tasks = [
        _CandidateTask(
            mutant_id=f"m_{idx:03d}", candidate=task.candidate,
            path=task.path, qualname=task.qualname,
            span_start=task.span_start, span_end=task.span_end,
            covering_tests=task.covering_tests,
        )
        for idx, task in enumerate(interleaved, 1)
    ]
    return tasks, source_cache.invalid_syntax_dropped


def _mutated_line_preview(source: bytes, cand: MutantCandidate) -> str:
    if cand.lineno < 1:
        return ""
    start = 0
    for _ in range(cand.lineno - 1):
        newline = source.find(b"\n", start)
        if newline < 0:
            return ""
        start = newline + 1
    end = source.find(b"\n", start)
    if end < 0:
        end = len(source)
    line = source[start:end]
    rel_start = cand.byte_start - start
    rel_end = cand.byte_end - start
    if not (0 <= rel_start <= rel_end <= len(line)):
        return preview_line(apply_mutant(source, cand), cand.lineno)
    mutated = line[:rel_start] + cand.mut_bytes + line[rel_end:]
    text = mutated.decode("utf-8", errors="replace").strip()
    if len(text) > 160:
        text = text[:159] + "…"
    return text


def _make_evaluation(
    task: _CandidateTask,
    source: bytes,
    status: MutantStatus,
    *,
    returncode: int | None,
    tests_run: int,
    tests_total: int,
    killed_by: str | None,
    elapsed_sec: float,
) -> MutantEvaluation:
    cand = task.candidate
    return MutantEvaluation(
        mutant_id=task.mutant_id,
        operator=cand.operator,
        priority=cand.priority,
        path=task.path,
        qualname=task.qualname,
        lineno=cand.lineno,
        span_start=task.span_start,
        span_end=task.span_end,
        byte_start=cand.byte_start,
        byte_end=cand.byte_end,
        orig_bytes=cand.orig_bytes,
        mut_bytes=cand.mut_bytes,
        orig_preview=preview_line(source, cand.lineno),
        mut_preview=_mutated_line_preview(source, cand),
        covering_tests=task.covering_tests,
        status=status,
        returncode=returncode,
        tests_run=tests_run,
        tests_total=tests_total,
        killed_by=killed_by,
        elapsed_sec=elapsed_sec,
    )


def _skip_evaluation(
    task: _CandidateTask,
    source: bytes,
    status: MutantStatus,
) -> MutantEvaluation:
    return _make_evaluation(
        task, source, status, returncode=None,
        tests_run=0, tests_total=len(task.covering_tests),
        killed_by=None, elapsed_sec=0.0)


# zygote 仅在 run_sandbox_pytest 未被替换时复用；zygote 不可用或被禁用
# (RuntimeError) 时回退到直接启动沙箱 pytest。
def _exec_pytest(
    sandbox: SandboxWorktree,
    args: list[str],
    *,
    timeout: float,
    selected_nodeids: list[str],
    zygote: SandboxZygote | None = None,
) -> subprocess.CompletedProcess:
    if zygote is not None and run_sandbox_pytest is _REAL_RUN_SANDBOX_PYTEST:
        try:
            return zygote.run_pytest(
                args, timeout=timeout, selected_nodeids=selected_nodeids)
        except RuntimeError:
            pass
    return run_sandbox_pytest(
        sandbox, args, timeout=timeout, selected_nodeids=selected_nodeids)


def _confirm_kill(
    sandbox: SandboxWorktree,
    killed_by: str | None,
    budget: ProbeBudget,
    timeout_override: float | None,
    elapsed: float,
    clean_cache: set[str] | None = None,
    clean_lock: Any = None,
    zygote: SandboxZygote | None = None,
) -> tuple[bool, float]:
    # 单次失败可能来自 flaky/超时/环境噪声;启用 confirm_kills 时单独复跑
    # killer 测试,只有基线通过(rc=0)才确认;确认过的 killer 会缓存复用。
    if not killed_by:
        return False, elapsed
    if clean_cache is not None:
        if clean_lock is not None:
            with clean_lock:
                already_clean = killed_by in clean_cache
        else:
            already_clean = killed_by in clean_cache
        if already_clean:
            return True, elapsed
    if timeout_override is not None:
        remaining = float(timeout_override) - elapsed
        if remaining < 1.0:
            return False, elapsed
        confirm_timeout = min(budget.per_mutant_timeout, remaining)
    else:
        confirm_timeout = budget.per_mutant_timeout
    c_start = time.perf_counter()
    try:
        baseline = _exec_pytest(
            sandbox, ["-q", "--tb=no"], timeout=confirm_timeout,
            selected_nodeids=[killed_by], zygote=zygote)
    except subprocess.TimeoutExpired:
        return False, elapsed + (time.perf_counter() - c_start)
    elapsed += time.perf_counter() - c_start
    raise_for_import_leak(baseline)
    if baseline.returncode == 0 and clean_cache is not None:
        if clean_lock is not None:
            with clean_lock:
                clean_cache.add(killed_by)
        else:
            clean_cache.add(killed_by)
    return baseline.returncode == 0, elapsed


# mutant pytest 以 -x 运行:rc=1 视为被首个测试杀死;rc=0 但测试受
# max_tests_per_mutant 截断时标 inconclusive_test_cap,避免把未跑全的存活误报。
# 其它返回码/超时统一 inconclusive;confirm_kills 复跑确认后才算 killed。
def _run_mutant(
    sandbox: SandboxWorktree,
    task: _CandidateTask,
    source: bytes,
    durations: dict[str, float],
    budget: ProbeBudget,
    *,
    preferred_killer: str | None = None,
    timeout_override: float | None = None,
    confirmed_clean_killers: set[str] | None = None,
    clean_lock: Any = None,
    zygote: SandboxZygote | None = None,
) -> MutantEvaluation:
    effective_timeout = (
        budget.per_mutant_timeout
        if timeout_override is None
        else max(0.5, min(budget.per_mutant_timeout, float(timeout_override)))
    )
    path_abs = os.path.join(sandbox.worktree_root, task.path)
    tests = sorted(
        set(task.covering_tests),
        key=lambda n: (
            0 if preferred_killer and n == preferred_killer else 1,
            durations.get(n, float("inf")),
            n,
        ),
    )
    run_tests = tests[: max(0, budget.max_tests_per_mutant)]
    tests_total = len(tests)
    tests_selected = len(run_tests)
    tests_run = tests_selected
    if not run_tests:
        status: MutantStatus = (
            "inconclusive_test_cap" if tests_total else "inconclusive_error")
        return _make_evaluation(
            task, source, status, returncode=None,
            tests_run=0, tests_total=tests_total,
            killed_by=None, elapsed_sec=0.0)

    status = "inconclusive_error"
    returncode: int | None = None
    killed_by: str | None = None
    elapsed = 0.0
    mutated = apply_mutant(source, task.candidate)
    with replaced_file(path_abs, mutated):
        start = time.perf_counter()
        try:
            proc = _exec_pytest(
                sandbox, ["-x", "-q", "-rfE", "--tb=no"],
                timeout=effective_timeout,
                selected_nodeids=run_tests,
                zygote=zygote,
            )
        except subprocess.TimeoutExpired:
            elapsed = time.perf_counter() - start
            status = "inconclusive_timeout"
            tests_run = 0
        else:
            elapsed = time.perf_counter() - start
            returncode = int(proc.returncode)
            raise_for_import_leak(proc)
            parsed = _parse_tests_run(proc.stdout, proc.stderr)
            if returncode == 1:
                status = "killed"
                killed_by = _parse_killed_by(proc.stdout, proc.stderr)
                tests_run = (parsed if parsed is not None
                             else (1 if run_tests else 0))
                tests_run = max(0, min(tests_run, tests_selected))
            elif returncode == 0:
                status = ("inconclusive_test_cap"
                          if tests_selected < tests_total else "survived")
                tests_run = (parsed if parsed is not None
                             else tests_selected)
                tests_run = max(0, min(tests_run, tests_selected))
            else:
                status = "inconclusive_error"
                tests_run = (parsed if parsed is not None else 0)
                tests_run = max(0, min(tests_run, tests_selected))
    if status == "killed" and budget.confirm_kills:
        confirmed, elapsed = _confirm_kill(
            sandbox, killed_by, budget, timeout_override, elapsed,
            clean_cache=confirmed_clean_killers,
            clean_lock=clean_lock,
            zygote=zygote)
        if not confirmed:
            status = "inconclusive_error"
            killed_by = None
    return _make_evaluation(
        task, source, status, returncode=returncode,
        tests_run=tests_run, tests_total=tests_total,
        killed_by=killed_by if status == "killed" else None,
        elapsed_sec=elapsed,
    )


# 已判定 survived 的同一 span 候选推迟到其他候选之后;队列中没有其他候选时
# 仍返回它,避免无限推迟。
def _pop_next_task(
    primary: deque[tuple[int, _CandidateTask]],
    deferred: deque[tuple[int, _CandidateTask]],
    survived_spans: set[tuple[str, int, int]],
) -> tuple[int, _CandidateTask] | None:
    while primary or deferred:
        if not primary:
            return deferred.popleft()
        item = primary.popleft()
        task = item[1]
        span_key = (task.path, task.span_start, task.span_end)
        if span_key in survived_spans and (primary or deferred):
            deferred.append(item)
            continue
        return item
    return None


def evaluate_mutants(
    sandbox: SandboxWorktree,
    bridge: HeadCoverageBridgeResult,
    budget: ProbeBudget,
) -> MutationRun:
    probe_start = time.perf_counter()
    tasks, invalid_syntax_dropped = _collect_candidate_tasks(
        sandbox, bridge, budget.operator_tier, budget.max_tests_per_mutant)
    source_cache: dict[str, bytes] = {}
    for task in tasks:
        if task.path not in source_cache:
            try:
                with open(os.path.join(
                        sandbox.worktree_root, task.path), "rb") as fh:
                    source_cache[task.path] = fh.read()
            except OSError:
                source_cache[task.path] = b""

    # 同一语句 span 一旦找到可击杀的测试,后续候选优先复用它;
    # 已出现 survived 的 span 推迟到其他语句之后,优先覆盖未判定代码。
    sticky_killers: dict[tuple[str, int, int], str] = {}
    confirmed_clean_killers: set[str] = set()
    use_zygote = (
        SandboxZygote.is_supported()
        and run_sandbox_pytest is _REAL_RUN_SANDBOX_PYTEST
        and len(tasks) >= 2
        and budget.max_mutants >= 2
    )
    workers = max(1, int(getattr(budget, "workers", 1)))
    if workers == 1 or len(tasks) <= 3 or budget.max_mutants <= 1:
        evaluations: list[MutantEvaluation] = []
        evaluated = 0
        survived_spans: set[tuple[str, int, int]] = set()
        primary_q: deque[tuple[int, _CandidateTask]] = deque(enumerate(tasks))
        deferred_q: deque[tuple[int, _CandidateTask]] = deque()
        zygote = SandboxZygote(sandbox) if use_zygote else None
        try:
            while (item := _pop_next_task(
                    primary_q, deferred_q, survived_spans)) is not None:
                _, task = item
                span_key = (task.path, task.span_start, task.span_end)
                source = source_cache[task.path]
                spent = time.perf_counter() - probe_start
                if (evaluated >= budget.max_mutants
                        or spent >= budget.time_budget):
                    evaluations.append(
                        _skip_evaluation(task, source, "skipped_budget"))
                    continue
                if not source:
                    evaluations.append(
                        _skip_evaluation(task, source, "inconclusive_error"))
                    continue
                remaining = budget.time_budget - spent
                evaluation = _run_mutant(
                    sandbox, task, source, bridge.durations, budget,
                    preferred_killer=sticky_killers.get(span_key),
                    timeout_override=remaining,
                    confirmed_clean_killers=confirmed_clean_killers,
                    zygote=zygote)
                if evaluation.status == "killed" and evaluation.killed_by:
                    sticky_killers.setdefault(span_key, evaluation.killed_by)
                elif evaluation.status == "survived":
                    survived_spans.add(span_key)
                evaluations.append(evaluation)
                evaluated += 1
        finally:
            if zygote is not None:
                zygote.close()
        return MutationRun(
            evaluations=tuple(evaluations),
            probe_only_sec=time.perf_counter() - probe_start,
            invalid_syntax_dropped=invalid_syntax_dropped,
        )

    # 多 worker 时为每个 worker 克隆独立 sandbox 快照与 zygote,共享队列和
    # evaluated 计数用 lock 保护;任一 worker 检测到 import leak 后,后续任务
    # 标记 skipped,并在全部 worker 回收后向上抛出。
    n_workers = min(workers, len(tasks), budget.max_mutants)
    extra_sandboxes: list[SandboxWorktree] = []
    zygotes: list[SandboxZygote] = []
    pool_q: queue.Queue[tuple[SandboxWorktree, SandboxZygote | None]] = (
        queue.Queue())
    primary_z = SandboxZygote(sandbox) if use_zygote else None
    if primary_z is not None:
        zygotes.append(primary_z)
    pool_q.put((sandbox, primary_z))
    lock = threading.Lock()
    evaluated = 0
    leak: SandboxImportLeakError | None = None
    indexed_results: list[MutantEvaluation | None] = [None] * len(tasks)
    shared_primary_q = deque(enumerate(tasks))
    shared_deferred_q: deque[tuple[int, _CandidateTask]] = deque()
    shared_survived_spans: set[tuple[str, int, int]] = set()
    try:
        for _ in range(n_workers - 1):
            clone = sandbox.clone_snapshot()
            extra_sandboxes.append(clone)
            clone_z = SandboxZygote(clone) if use_zygote else None
            if clone_z is not None:
                zygotes.append(clone_z)
            pool_q.put((clone, clone_z))

        # 多 worker 在锁内取任务/扣预算并写结果，执行 mutant 时释放锁并行；
        # 已确认 killer 按 span 复用，import leak 记录后其余任务标 skipped_budget，
        # 最终由外层统一抛出。
        def _drain() -> None:
            nonlocal evaluated, leak
            while True:
                with lock:
                    item = _pop_next_task(
                        shared_primary_q, shared_deferred_q,
                        shared_survived_spans)
                    if item is None:
                        return
                    idx, task = item
                    source = source_cache[task.path]
                    if leak is not None:
                        indexed_results[idx] = _skip_evaluation(
                            task, source, "skipped_budget")
                        continue
                    spent = time.perf_counter() - probe_start
                    if (evaluated >= budget.max_mutants
                            or spent >= budget.time_budget):
                        indexed_results[idx] = _skip_evaluation(
                            task, source, "skipped_budget")
                        continue
                    if not source:
                        indexed_results[idx] = _skip_evaluation(
                            task, source, "inconclusive_error")
                        continue
                    evaluated += 1
                    span_key = (task.path, task.span_start, task.span_end)
                    preferred = sticky_killers.get(span_key)
                sandbox_wt, worktree_zygote = pool_q.get()
                try:
                    remaining = budget.time_budget - (
                        time.perf_counter() - probe_start)
                    if remaining <= 0:
                        with lock:
                            evaluated -= 1
                            indexed_results[idx] = _skip_evaluation(
                                task, source, "skipped_budget")
                        continue
                    evaluation = _run_mutant(
                        sandbox_wt, task, source, bridge.durations, budget,
                        preferred_killer=preferred,
                        timeout_override=remaining,
                        confirmed_clean_killers=confirmed_clean_killers,
                        clean_lock=lock,
                        zygote=worktree_zygote)
                except SandboxImportLeakError as exc:
                    with lock:
                        if leak is None:
                            leak = exc
                    continue
                finally:
                    pool_q.put((sandbox_wt, worktree_zygote))
                with lock:
                    if evaluation.status == "killed" and evaluation.killed_by:
                        sticky_killers.setdefault(span_key, evaluation.killed_by)
                    elif evaluation.status == "survived":
                        shared_survived_spans.add(span_key)
                    indexed_results[idx] = evaluation

        with ThreadPoolExecutor(max_workers=n_workers) as executor:
            futures = [
                executor.submit(_drain) for _ in range(n_workers)
            ]
            for fut in futures:
                fut.result()
        if leak is not None:
            raise leak
    finally:
        for z in zygotes:
            z.close()
        for clone in extra_sandboxes:
            clone.close()
    return MutationRun(
        evaluations=tuple(
            evaluation for evaluation in indexed_results
            if evaluation is not None),
        probe_only_sec=time.perf_counter() - probe_start,
        invalid_syntax_dropped=invalid_syntax_dropped,
    )
