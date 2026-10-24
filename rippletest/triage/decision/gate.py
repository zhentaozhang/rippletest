import ast
import json
import os
import subprocess
import tempfile
import time

from rippletest.core import astmap
from rippletest.defaults import (
    TRIAGE_DEFAULT_GATE_REVIEW_TIMEOUT_SEC as GATE_REVIEW_TIMEOUT_SEC,
)
from rippletest.defaults import (
    TRIAGE_DEFAULT_GATE_TIMEOUT_SEC as GATE_TIMEOUT_SEC,
)
from rippletest.defaults import (
    TRIAGE_DEFAULT_GATE_TOTAL_TIMEOUT_SEC as GATE_TOTAL_TIMEOUT_SEC,
)
from rippletest.paths import is_within
from rippletest.probe.accounting import classify_file_role
from rippletest.probe.schema import cluster_span, primary_evaluation
from rippletest.runtime.file_edit import replaced_file
from rippletest.runtime.sandbox import (
    TIMEOUT_RC,
    SandboxWorktree,
    is_excluded_from_untracked_scan,
    raise_for_import_leak,
    run_sandbox_pytest,
)
from rippletest.runtime.sandbox_process import failed_nodeids
from rippletest.runtime.sandbox_zygote import SandboxZygote
from rippletest.triage.agent.seed_context import fastest_test_file
from rippletest.triage.agent.tools import (
    SandboxToolset,
    ToolError,
)
from rippletest.triage.decision._gate_exec import (
    apply_payload_bytes,
    get_or_run_baseline,
    run_sibling_mutants,
)
from rippletest.triage.decision._gate_review import (
    accepts_timeout,
    review_gate_from_result,
)
from rippletest.triage.decision.models import TriageDecision
from rippletest.triage.decision.observation_checks import has_conclusive_status
from rippletest.triage.decision.patch import write_patch
from rippletest.triage.decision.results import GateResult, VerificationBadge

__all__ = ["gate_needs_review_decision", "gate_needs_test_decision"]

_GATE_TIMEOUT_RC = TIMEOUT_RC
_REAL_RUN_SANDBOX_PYTEST = run_sandbox_pytest


def parse_failed(text: str) -> set[str]:
    return failed_nodeids(text)


def _test_nodeids(
    test_file: str,
    code: str,
    *,
    target_class: str | None = None,
) -> list[str]:
    names = [
        name for name in astmap.top_level_function_names(code)
        if name.startswith("test_")
    ]
    if target_class:
        return [f"{test_file}::{target_class}::{name}" for name in names]
    return [f"{test_file}::{name}" for name in names]


def _find_test_class_node(
    source: str, class_name: str,
) -> ast.ClassDef | None:
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == class_name:
            return node
    return None


# 将生成的测试代码插入测试文件:顶层 import 放到模块 docstring 与
# __future__ 之后;函数按目标测试类已有缩进追加到类末,无目标类时追加到文件末尾。
def _insert_test_code(
    original_text: str,
    code: str,
    target_class: str | None = None,
) -> str:
    if not target_class:
        return original_text.rstrip() + "\n\n" + code.rstrip() + "\n"
    cls_node = _find_test_class_node(original_text, target_class)
    if cls_node is None:
        raise ValueError(f"target_test_class {target_class!r} not found")
    lines = original_text.splitlines()
    indent = "    "
    for stmt in cls_node.body:
        ln = getattr(stmt, "lineno", None)
        if ln and 1 <= ln <= len(lines):
            raw = lines[ln - 1]
            lead = raw[: len(raw) - len(raw.lstrip(" \t"))]
            if lead:
                indent = lead
                break
    parsed_code = ast.parse(code)
    imports: list[str] = []
    methods: list[str] = []
    code_lines = code.splitlines()
    for node in parsed_code.body:
        decorators = getattr(node, "decorator_list", None) or ()
        start_lineno = min([node.lineno, *(d.lineno for d in decorators)])
        start = start_lineno - 1
        end = getattr(node, "end_lineno", node.lineno)
        chunk = "\n".join(code_lines[start:end])
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            imports.append(chunk)
        else:
            indented = "\n".join(
                (indent + line) if line.strip() else ""
                for line in chunk.splitlines()
            )
            methods.append(indented)
    insert_at = getattr(cls_node, "end_lineno", cls_node.lineno)
    before = lines[:insert_at]
    after = lines[insert_at:]
    block = ["", *methods]
    combined = before + block + after
    if imports:
        parsed_orig = ast.parse(original_text)
        import_insert = 0
        for idx, stmt in enumerate(parsed_orig.body):
            is_doc = (
                idx == 0
                and isinstance(stmt, ast.Expr)
                and isinstance(stmt.value, ast.Constant)
                and isinstance(stmt.value.value, str)
            )
            is_future = (
                isinstance(stmt, ast.ImportFrom)
                and stmt.module == "__future__"
            )
            if is_doc or is_future:
                import_insert = getattr(stmt, "end_lineno", stmt.lineno)
                continue
            break
        combined = (
            combined[:import_insert]
            + imports
            + [""]
            + combined[import_insert:]
        )
    return "\n".join(combined).rstrip() + "\n"


# 汇总 artifact 已知测试文件(durations 与各 cluster 覆盖测试),配合
# classify_file_role 约束 gate 只能改写测试文件,避免把生产代码当测试改动。
def _allowed_test_files(artifact: dict, cluster: dict) -> set[str]:
    files = {
        nodeid.split("::", 1)[0]
        for nodeid in artifact.get("durations", {})
    }
    files.update(
        nodeid.split("::", 1)[0]
        for nodeid in cluster.get("covering_tests", [])
    )
    for entry in artifact.get("clusters", []):
        files.update(
            nodeid.split("::", 1)[0]
            for nodeid in entry.get("covering_tests", [])
        )
    return files


def _sandbox_file_path(sandbox_wt: SandboxWorktree, rel: str) -> str:
    root = os.path.realpath(sandbox_wt.worktree_root)
    full = os.path.realpath(os.path.join(root, rel))
    if not is_within(full, root):
        raise ToolError(f"path escapes sandbox: {rel!r}")
    return full


def _run_nodeids(
    sandbox_wt: SandboxWorktree,
    nodeids: list[str],
    *,
    hit_file: str | None = None,
    hit_span: tuple[int, int] | None = None,
    timeout: float = GATE_TIMEOUT_SEC,
    zygote: SandboxZygote | None = None,
) -> tuple[int, bool, str]:
    with tempfile.TemporaryDirectory(prefix="ripple-gate-") as tmp:
        hit_out = os.path.join(tmp, "hit.json")
        try:
            proc = None
            if (zygote is not None
                    and run_sandbox_pytest is _REAL_RUN_SANDBOX_PYTEST):
                # zygote 不可用/启动失败时回退到新建 sandbox 进程;
                # 该 RuntimeError 只表示 zygote 基础设施不可用,不应让 gate 失败。
                try:
                    proc = zygote.run_pytest(
                        ["-q", "--tb=no", "-rfE"],
                        timeout=timeout,
                        selected_nodeids=nodeids,
                        hit_file=hit_file,
                        hit_span=hit_span,
                        hit_out=hit_out if hit_file else None,
                    )
                except RuntimeError:
                    proc = None
            if proc is None:
                proc = run_sandbox_pytest(
                    sandbox_wt, ["-q", "--tb=no", "-rfE"],
                    timeout=timeout,
                    selected_nodeids=nodeids,
                    hit_file=hit_file,
                    hit_span=hit_span,
                    hit_out=hit_out if hit_file else None,
                )
        except subprocess.TimeoutExpired as exc:
            out = ""
            for part in (exc.stdout, exc.stderr):
                if isinstance(part, bytes):
                    out += part.decode("utf-8", "replace")
                elif isinstance(part, str):
                    out += part
            return (
                _GATE_TIMEOUT_RC,
                False,
                f"gate pytest timeout after {timeout}s: {out}",
            )
        raise_for_import_leak(proc)
        # hit 由 hit recorder 插件记录目标行执行后写入 hit_out;调用方同时校验
        # returncode 与 hit,避免“测试原本就失败”被误判为覆盖到变更行。
        hit = False
        if hit_file and os.path.exists(hit_out):
            with open(hit_out, encoding="utf-8") as fh:
                hit = bool(json.load(fh).get("hit_target_line", False))
        return int(proc.returncode), hit, proc.stdout + proc.stderr


def _failure_badge(citation: bool, execution: bool = False,
                   mutation: bool = False) -> VerificationBadge:
    return VerificationBadge(
        execution_verified=execution,
        mutation_sensitive=mutation,
        citation_verified=citation,
        human_review_required=True,
    )


def _fail(step: int, message: str, citation: bool,
          *, execution: bool = False, mutation: bool = False,
          siblings: tuple[int, int] = (0, 0),
          operator_results: list[dict] | None = None) -> GateResult:
    return GateResult(
        passed=False, failed_step=step, errors=[message],
        verification=_failure_badge(citation, execution, mutation),
        siblings_killed=siblings[0], siblings_total=siblings[1],
        cluster_operator_results=operator_results or [],
    )


def _validate_test_target(
    decision: TriageDecision,
    sandbox: SandboxWorktree,
    artifact: dict,
    cluster: dict,
) -> tuple[str, str, str, list[str]] | GateResult:
    test_file = decision.target_test_file or fastest_test_file(
        artifact, cluster)
    code = decision.test_function_code or ""
    citation = decision.citation_verified
    if not test_file:
        return _fail(1, "no target test file", citation)
    # 测试目标必须是仓库内、非排除项的 .py,且属于已记录测试文件或
    # test_file 分类;否则 gate 可能把改动写进生产代码。
    if (not test_file.endswith(".py") or os.path.isabs(test_file)
            or is_excluded_from_untracked_scan(test_file)):
        return _fail(
            1, f"invalid target test file: {test_file!r}", citation)
    allowed_files = _allowed_test_files(artifact, cluster)
    is_recorded = test_file in allowed_files
    is_test_role = classify_file_role(
        test_file, sandbox.source_rel, allowed_files) == "test_file"
    if not (is_recorded or is_test_role):
        return _fail(
            1, f"target_test_file is not a test file: {test_file!r}",
            citation)
    target_class = (decision.target_test_class or "").strip() or None
    try:
        test_abs = _sandbox_file_path(sandbox, test_file)
        with open(test_abs, encoding="utf-8") as fh:
            original_text = fh.read()
        if target_class:
            cls_node = _find_test_class_node(original_text, target_class)
            if cls_node is None:
                return _fail(
                    1,
                    f"target_test_class {target_class!r} not found in "
                    f"{test_file}",
                    citation,
                )
        nodeids = _test_nodeids(
            test_file, code, target_class=target_class)
    except (OSError, SyntaxError, ToolError) as exc:
        return _fail(1, f"invalid test target/code: {exc}", citation)
    if not nodeids:
        return _fail(1, "no test function found in test_function_code",
                     citation)
    try:
        if target_class:
            cls_node = _find_test_class_node(original_text, target_class)
            existing_names = {
                n.name for n in (cls_node.body if cls_node else ())
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        else:
            existing_names = set(
                astmap.top_level_function_names(original_text))
        new_names = set(astmap.top_level_function_names(code))
    except SyntaxError:
        existing_names, new_names = set(), set()
    # 新建测试函数不得与目标文件已有测试重名,否则覆盖/误跑原测试。
    overlap = sorted(existing_names & new_names)
    if overlap:
        return _fail(
            1,
            f"test function name(s) shadow existing tests in {test_file}: "
            f"{overlap}",
            citation,
        )
    return test_file, test_abs, original_text, nodeids
def gate_needs_test_decision(
    decision: TriageDecision,
    *,
    sandbox: SandboxWorktree,
    artifact: dict,
    cluster: dict,
    patches_dir: str,
    timeout: float = GATE_TIMEOUT_SEC,
    total_timeout: float = GATE_TOTAL_TIMEOUT_SEC,
    zygote: SandboxZygote | None = None,
) -> GateResult:
    citation = decision.citation_verified
    validated = _validate_test_target(decision, sandbox, artifact, cluster)
    if isinstance(validated, GateResult):
        return validated
    test_file, test_abs, original_text, nodeids = validated
    code = decision.test_function_code or ""

    deadline = time.monotonic() + max(0.0, total_timeout)
    # gate 会多次调用 pytest(baseline/步骤 1-4/sibling mutants),复用同一
    # zygote 省去重复沙箱启动与 pytest 初始化;测试中 monkeypatch 掉
    # run_sandbox_pytest 时禁用 zygote 以保持可注入性。
    owns_zygote = zygote is None
    if zygote is None and (
            SandboxZygote.is_supported()
            and run_sandbox_pytest is _REAL_RUN_SANDBOX_PYTEST):
        zygote = SandboxZygote(sandbox)

    def _timed_nodeids(*call_args, **call_kwargs):
        # 每次子调用只拿到剩余总预算,防止步骤多时累加超时;超时后后续调用
        # 立即返回 124 而不再启动 pytest。
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return (
                _GATE_TIMEOUT_RC, False,
                f"gate total timeout after {total_timeout}s",
            )
        requested = call_kwargs.get("timeout", timeout)
        call_kwargs["timeout"] = min(float(requested), remaining)
        if zygote is not None and "zygote" not in call_kwargs:
            call_kwargs["zygote"] = zygote
        return _run_nodeids(*call_args, **call_kwargs)

    try:
        return _gate_needs_test_body(
            decision,
            sandbox=sandbox,
            cluster=cluster,
            patches_dir=patches_dir,
            test_file=test_file,
            test_abs=test_abs,
            original_text=original_text,
            nodeids=nodeids,
            code=code,
            citation=citation,
            timeout=timeout,
            timed_nodeids=_timed_nodeids,
        )
    finally:
        if owns_zygote and zygote is not None:
            zygote.close()


def _gate_needs_test_body(
    decision: TriageDecision,
    *,
    sandbox: SandboxWorktree,
    cluster: dict,
    patches_dir: str,
    test_file: str,
    test_abs: str,
    original_text: str,
    nodeids: list[str],
    code: str,
    citation: bool,
    timeout: float,
    timed_nodeids,
) -> GateResult:
    # 基线允许已有失败(rc=1),但必须完整可执行;记录基线失败集合,
    # 步骤 3 只禁止新增失败,避免把仓库原有失败算到新测试头上。
    base_rc, base_out = get_or_run_baseline(
        sandbox, test_file, original_text, timed_nodeids, timeout)
    if base_rc not in (0, 1):
        return _fail(1, f"baseline run error rc={base_rc}: {base_out[-300:]}",
                     citation)
    baseline_failures = parse_failed(base_out)

    try:
        modified_text = _insert_test_code(
            original_text, code,
            target_class=(decision.target_test_class or "").strip() or None)
    except (SyntaxError, ValueError) as exc:
        return _fail(1, f"invalid test insertion: {exc}", citation)
    target_abs = _sandbox_file_path(sandbox, cluster["path"])
    evals = cluster.get("evaluations", [])
    primary = primary_evaluation(cluster)
    if primary is None:
        return _fail(1, "cluster has no primary mutant", citation)
    hit_span = cluster_span(cluster)
    with open(target_abs, "rb") as fh:
        original_target = fh.read()
    primary_mutated = apply_payload_bytes(
        original_target, target_abs, primary)
    # Step 1 先证明新增测试在原代码上通过并真正执行到目标行;
    # Step 2 再证明主 mutant 下测试失败且仍命中目标行。
    with replaced_file(test_abs, modified_text.encode("utf-8")):
        rc, hit, out = timed_nodeids(
            sandbox, nodeids, hit_file=cluster["path"],
            hit_span=hit_span, timeout=timeout)
        if rc != 0 or not hit:
            return _fail(1, f"Step 1 failed rc={rc} hit={hit}: {out[-300:]}",
                         citation)

        # mutant 写入共享 sandbox 文件后必须在 finally 恢复原内容,
        # 即使 pytest 抛错/超时也不能把 mutant 留给后续步骤或 sibling。
        try:
            with open(target_abs, "wb") as fh:
                fh.write(primary_mutated)
            mrc, mhit, mout = timed_nodeids(
                sandbox, nodeids, hit_file=cluster["path"],
                hit_span=hit_span, timeout=timeout)
        finally:
            try:
                with open(target_abs, "wb") as fh:
                    fh.write(original_target)
            except OSError:
                pass
        if mrc != 1 or not mhit:
            return _fail(
                2, f"Step 2 failed rc={mrc} hit={mhit}: {mout[-300:]}",
                citation, execution=True)

        # Step 3 跑完整目标测试文件,确保新测试没有引入基线之外的新失败;
        # Step 4 重复主 mutant 做一致性检查,防止 flaky 误判为 killed。
        arc, _, aout = timed_nodeids(
            sandbox, [test_file], timeout=timeout)
        if arc not in (0, 1):
            return _fail(3, f"Step 3 error rc={arc}", citation,
                         execution=True, mutation=True)
        after_failures = parse_failed(aout)
        if (base_rc == 0 and arc != 0) or not (after_failures <= baseline_failures):
            new_fail = sorted(after_failures - baseline_failures)
            detail = (f"{new_fail}" if new_fail
                      else f"rc={arc} (baseline rc={base_rc})")
            return _fail(
                3, f"Step 3 new failures: {detail}",
                citation, execution=True, mutation=True)

        try:
            with open(target_abs, "wb") as fh:
                fh.write(primary_mutated)
            mrc4, _, _ = timed_nodeids(
                sandbox, nodeids, timeout=timeout)
        finally:
            try:
                with open(target_abs, "wb") as fh:
                    fh.write(original_target)
            except OSError:
                pass
        if mrc4 != 1:
            return _fail(
                4, f"Step 4 mutant repeat inconsistent rc={mrc4}",
                citation, execution=True, mutation=True)

        # 主 mutant 验证通过后,用同一测试跑该 cluster 的 sibling mutants,
        # 统计测试对同类变异的泛化击杀数。
        siblings_killed, siblings_total, operator_results = (
            run_sibling_mutants(
                sandbox, target_abs, evals, primary.get("mutant_id"),
                nodeids, timed_nodeids, timeout)
        )

    patch_path = write_patch(
        patches_dir, cluster, test_file, original_text, modified_text,
        decision, siblings_killed, siblings_total)
    return GateResult(
        passed=True, failed_step=None, errors=[],
        verification=VerificationBadge(
            True, True, citation, True),
        siblings_killed=siblings_killed,
        siblings_total=siblings_total,
        cluster_operator_results=operator_results,
        patch_path=patch_path,
    )
def gate_needs_review_decision(
    decision: TriageDecision,
    *,
    toolset: SandboxToolset,
    timeout: float = GATE_REVIEW_TIMEOUT_SEC,
) -> GateResult:
    citation = decision.citation_verified
    history = toolset.probe_history
    if not history:
        return _fail(1, "needs_review requires a sandbox probe", citation)
    # 从最近一次 probe 往回找:head 与 mutant 都必须命中目标行且状态明确,
    # 再用同一次 probe_code 重算 gate;缺少 base 时尝试补跑,避免用旧证据。
    saw_hit = False
    base_error: ToolError | None = None
    last_index = len(history) - 1
    for idx in range(last_index, -1, -1):
        result = history[idx]
        if not isinstance(result, dict):
            continue
        head = result.get("head")
        mutant = result.get("mutant")
        if not isinstance(head, dict) or not head.get("hit_target_line"):
            continue
        saw_hit = True
        if not isinstance(mutant, dict) or not mutant.get("hit_target_line"):
            continue
        if not (has_conclusive_status(head)
                and has_conclusive_status(mutant)):
            continue
        pre_gate = review_gate_from_result(decision, result, probe_code="")
        if pre_gate is None:
            continue
        if result.get("base") is None:
            runner_fn = getattr(toolset, "run_base_for_probe", None)
            try:
                if callable(runner_fn):
                    if accepts_timeout(runner_fn):
                        result = runner_fn(idx, timeout=timeout)
                    else:
                        result = runner_fn(idx)
                elif idx == last_index:
                    last_fn = getattr(
                        toolset, "run_base_for_last_probe", None)
                    if callable(last_fn):
                        if accepts_timeout(last_fn):
                            result = last_fn(timeout=timeout)
                        else:
                            result = last_fn()
            except ToolError as exc:
                base_error = exc
                continue
        codes = getattr(toolset, "probe_codes", None) or []
        probe_code = codes[idx] if idx < len(codes) else ""
        gate = review_gate_from_result(
            decision, result, probe_code=probe_code)
        if gate is not None:
            return gate
    if not saw_hit:
        if base_error is not None:
            return _fail(
                1, f"include_base probe failed: {base_error}", citation)
        return _fail(1, "needs_review probe did not hit target line", citation)
    return _fail(2, "no structured observation divergence", citation)
