import difflib
import hashlib
import io
import os
import tokenize
from typing import Any

from rippletest.core import astmap
from rippletest.io import write_text_file
from rippletest.triage.decision.models import TriageDecision


def split_patch_header(text: str) -> tuple[str, str]:
    marker = text.find("--- ")
    if marker < 0:
        return "", text
    return text[:marker], text[marker:]


def extract_patch_diff(text: str) -> str:
    return split_patch_header(text)[1]


def read_patch_diff(path: str | None) -> str:
    if not path or not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8") as fh:
            return extract_patch_diff(fh.read())
    except OSError:
        return ""


# patch 文件名由 cluster 身份哈希生成,同一 cluster 重跑覆盖同一文件;
# 头部记录 gate 依据与 sibling 击杀数供人工评审。
def write_patch(
    patches_dir: str,
    cluster: dict,
    test_file: str,
    original: str,
    modified: str,
    decision: TriageDecision,
    siblings_killed: int,
    siblings_total: int,
) -> str:
    os.makedirs(patches_dir, exist_ok=True)
    safe = cluster["path"].replace("/", "_").replace(".", "_")
    gap_kind = str(cluster.get("gap_kind") or "")
    suffix = (f"_{gap_kind}" if gap_kind and gap_kind != "survived" else "")
    digest = hashlib.sha1(
        f"{cluster.get('cluster_id', '')}\x00{cluster['path']}\x00"
        f"{cluster.get('lineno', 0)}\x00{gap_kind}".encode()
    ).hexdigest()[:8]
    patch_path = os.path.join(
        patches_dir, f"{safe}_{cluster.get('lineno', 0)}{suffix}_{digest}.patch")
    diff = "".join(difflib.unified_diff(
        original.splitlines(keepends=True),
        modified.splitlines(keepends=True),
        fromfile=f"a/{test_file}",
        tofile=f"b/{test_file}",
        n=3,
    ))
    header = (
        "# ripple triage patch — human review required\n"
        f"# cluster: {cluster.get('cluster_id', '')}\n"
        f"# oracle_basis: {decision.oracle_basis}\n"
        f"# citation_verified: {decision.citation_verified}\n"
        f"# execution_verified: True\n"
        f"# mutation_sensitive: True\n"
        + (f"# target_test_class: {decision.target_test_class}\n"
           if getattr(decision, "target_test_class", None) else "")
        + f"# siblings_killed: {siblings_killed}/{siblings_total} "
        f"(disclosure only)\n\n"
    )
    return write_text_file(patch_path, header + diff)


def _extract_patch_target_and_added_from_text(text: str) -> tuple[str, str]:
    if text.find("--- ") < 0:
        return "", ""
    diff_lines = split_patch_header(text)[1].splitlines()
    test_file = ""
    added: list[str] = []
    for line in diff_lines:
        if line.startswith("+++ "):
            test_file = line[4:].strip().removeprefix("b/")
        elif line.startswith("+") and not line.startswith("+++ "):
            added.append(line[1:])
    return test_file, "\n".join(added).strip()


def _extract_patch_target_and_added(patch_path: str) -> tuple[str, str]:
    with open(patch_path, encoding="utf-8") as fh:
        text = fh.read()
    return _extract_patch_target_and_added_from_text(text)


def _top_level_def_names(source: str) -> list[str]:
    try:
        return astmap.top_level_function_names(source)
    except SyntaxError:
        return []


# 按 tokenize 的 NAME token 精确改名,跳过字符串/注释并逆序应用行内编辑以
# 保持列偏移正确;词法解析失败时原样返回。
def _rename_identifier(source: str, old: str, new: str) -> str:
    lines = source.splitlines(keepends=True)
    edits: list[tuple[int, int, int]] = []
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if (token.type == tokenize.NAME and token.string == old
                    and token.start[0] == token.end[0]):
                edits.append((token.start[0] - 1, token.start[1],
                              token.end[1]))
    except (tokenize.TokenError, IndentationError):
        return source
    for row, start, end in reversed(edits):
        line = lines[row]
        lines[row] = line[:start] + new + line[end:]
    return "".join(lines)


# 合并同文件多个 patch 时，把与已有或先前新增函数重名的 test_* 整体改名加后缀，
# 并同步重命名同片段内的引用，避免合并后重定义覆盖。
def _dedupe_test_names(added: str, used_names: set[str]) -> str:
    out = added
    for name in _top_level_def_names(out):
        if name not in used_names:
            used_names.add(name)
            continue
        suffix = 2
        while f"{name}_{suffix}" in used_names:
            suffix += 1
        new_name = f"{name}_{suffix}"
        out = _rename_identifier(out, name, new_name)
        used_names.add(new_name)
    return out


def _verify_reconciled_file(
    sandbox_wt,
    test_file: str,
    target_abs: str,
    original_content: str,
    merged_content: str,
    *,
    zygote: Any = None,
) -> bool:
    import subprocess

    from rippletest.runtime.file_edit import replaced_file
    from rippletest.runtime.sandbox import (
        raise_for_import_leak,
        run_sandbox_pytest,
    )
    from rippletest.runtime.sandbox_run import (
        run_sandbox_pytest as real_run_sandbox_pytest,
    )
    from rippletest.triage.decision._gate_exec import get_or_run_baseline
    from rippletest.triage.decision.gate import parse_failed

    def _run_file(worktree, args, *, timeout=60.0):
        cmd_args = [*args, "-q", "--tb=no", "-rfE"]
        try:
            proc = None
            if (zygote is not None
                    and run_sandbox_pytest is real_run_sandbox_pytest):
                try:
                    proc = zygote.run_pytest(cmd_args, timeout=timeout)
                except RuntimeError:
                    proc = None
            if proc is None:
                proc = run_sandbox_pytest(
                    worktree, cmd_args, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, False, "timeout"
        raise_for_import_leak(proc)
        return proc.returncode, False, proc.stdout + proc.stderr

    # 合并多个 patch 后先在 sandbox 跑目标测试文件:允许相对基线已有失败,
    # 但不允许新增失败,且基线本身必须可执行(rc 0/1)。
    base_rc, base_out = get_or_run_baseline(
        sandbox_wt, test_file, original_content, _run_file, 60.0)
    if base_rc not in (0, 1):
        return False
    baseline_failures = parse_failed(base_out)
    with replaced_file(target_abs, merged_content.encode("utf-8")):
        rc, _, out = _run_file(sandbox_wt, [test_file], timeout=60.0)
    if rc not in (0, 1):
        return False
    if base_rc == 0 and rc != 0:
        return False
    new_failures = parse_failed(out) - baseline_failures
    return not new_failures


def reconcile_same_file_patches(
    patches_dir: str,
    sandbox_root: str,
    items: list[dict],
    *,
    sandbox_wt: Any = None,
    zygote: Any = None,
) -> None:
    # 同一测试文件可能被多个 triage 项分别追加测试;合并前按文件分组,
    # 重命名重名测试并重写组合 patch,验证通过后才标记 reconcile_verified。
    by_file: dict[str, list[tuple[dict, str, str, str]]] = {}
    for item in items:
        detail = item.get("gate_detail")
        if not isinstance(detail, dict):
            continue
        p = detail.get("patch_path")
        if not p or not os.path.isfile(p):
            continue
        try:
            with open(p, encoding="utf-8") as fh:
                raw_text = fh.read()
        except OSError:
            continue
        test_file, added = _extract_patch_target_and_added_from_text(raw_text)
        if test_file and added:
            by_file.setdefault(test_file, []).append(
                (item, p, raw_text, added))
    for test_file, entries in by_file.items():
        if len(entries) < 2:
            continue
        if all(
            isinstance(item.get("gate_detail"), dict)
            and item["gate_detail"].get("reconcile_verified") is True
            for item, _, _, _ in entries
        ):
            continue
        target_abs = os.path.join(sandbox_root, *test_file.split("/"))
        if not os.path.isfile(target_abs):
            continue
        with open(target_abs, encoding="utf-8") as fh:
            original = fh.read()
        current = original
        used_names = set(_top_level_def_names(current))
        has_class_patch = any(
            "# target_test_class:" in raw_text
            for _, _, raw_text, _ in entries
        )
        if has_class_patch:
            message = (
                "class-targeted same-file patches were not "
                "auto-merged; review and apply sequentially")
            for item, _, _, _ in entries:
                detail = item.get("gate_detail")
                if isinstance(detail, dict):
                    detail["reconcile_verified"] = False
                    errors = list(detail.get("errors") or [])
                    if message not in errors:
                        errors.append(message)
                    detail["errors"] = errors
            continue
        for _item, patch_path, raw_text, added in entries:
            header = split_patch_header(raw_text)[0]
            deduped = _dedupe_test_names(added, used_names)
            nxt = current.rstrip() + "\n\n" + deduped.rstrip() + "\n"
            diff = "".join(difflib.unified_diff(
                current.splitlines(keepends=True),
                nxt.splitlines(keepends=True),
                fromfile=f"a/{test_file}",
                tofile=f"b/{test_file}",
                n=3,
            ))
            write_text_file(patch_path, header + diff)
            current = nxt
        if sandbox_wt is not None:
            verified = _verify_reconciled_file(
                sandbox_wt, test_file, target_abs, original, current,
                zygote=zygote)
            for item, _, _, _ in entries:
                detail = item.get("gate_detail")
                if isinstance(detail, dict):
                    detail["reconcile_verified"] = verified
                    if not verified:
                        errors = list(detail.get("errors") or [])
                        message = (
                            "merged same-file patches failed verification")
                        if message not in errors:
                            errors.append(message)
                        detail["errors"] = errors
                if not verified:
                    item["verdict"] = "unknown"
                    item["gate_passed"] = False
                    item["reason"] = "reconcile_verification_failed"
                    verification = item.get("verification")
                    if isinstance(verification, dict):
                        verification["execution_verified"] = False
        else:
            for item, _, _, _ in entries:
                detail = item.get("gate_detail")
                if isinstance(detail, dict):
                    detail["reconcile_verified"] = False
                    errors = list(detail.get("errors") or [])
                    message = (
                        "merged same-file patches were not verified "
                        "(no sandbox provided)")
                    if message not in errors:
                        errors.append(message)
                    detail["errors"] = errors


