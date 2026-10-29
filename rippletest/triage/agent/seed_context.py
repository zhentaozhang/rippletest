import os

from rippletest.core.diff import diff_git_header_path
from rippletest.probe.schema import cluster_span, primary_evaluation
from rippletest.runtime.sandbox import SandboxWorktree, run_process
from rippletest.triage.agent._seed_primitives import (
    AVAILABLE_FIXTURES_HEADER,
    MAX_READ_LINES,
    MAX_REFERENCE_LINES,
    MAX_TOOL_CHARS,
    TEST_FILE_IMPORTS_HEADER,
    ProbeBudgetExceededError,
    SeedContext,
    ToolError,
    redact_sensitive,
    safe_path,
)
from rippletest.triage.agent._seed_source import (
    SEED_CACHE_LOCK,
    diff_for_span,
    function_source,
    reaching_slice_summary,
    test_qualname,
    test_scaffolding,
)

__all__ = [
    "AVAILABLE_FIXTURES_HEADER",
    "MAX_READ_LINES",
    "MAX_REFERENCE_LINES",
    "MAX_TOOL_CHARS",
    "TEST_FILE_IMPORTS_HEADER",
    "ProbeBudgetExceededError",
    "SeedContext",
    "ToolError",
    "build_seed_context",
    "fastest_test_file",
    "fastest_test_nodeid",
    "redact_sensitive",
    "safe_path",
    "strip_test_scaffolding",
]


# 从 cluster 覆盖测试中选 durations 最短的 nodeid;未知耗时排最后,
# 同耗时按 nodeid 稳定排序。
def fastest_test_nodeid(artifact: dict, cluster: dict) -> str:
    tests = cluster.get("covering_tests") or []
    durations = artifact.get("durations", {})
    if not tests:
        return ""
    return min(tests, key=lambda n: (durations.get(n, float("inf")), n))


def fastest_test_file(artifact: dict, cluster: dict) -> str:
    fastest = fastest_test_nodeid(artifact, cluster)
    return fastest.split("::", 1)[0] if fastest else ""


# 若源码以 seed 注入的 import/fixture 脚手架 header 开头,去掉首个空行
# 之前的部分只留测试主体;否则原样返回。
def strip_test_scaffolding(source: str) -> str:
    if source.startswith((TEST_FILE_IMPORTS_HEADER, AVAILABLE_FIXTURES_HEADER)):
        _, separator, body = source.partition("\n\n")
        if separator and body:
            return body
    return source


# 把 git diff --no-renames 输出按 diff --git 头拆成 path -> diff 片段;
# 头解析失败的文件块跳过。
def _split_unified_diff_by_file(raw: str) -> dict[str, str]:
    by_file: dict[str, list[str]] = {}
    current: str | None = None
    for line in raw.splitlines(keepends=True):
        if line.startswith("diff --git "):
            current = diff_git_header_path(line)
            if current:
                by_file.setdefault(current, []).append(line)
            continue
        if current is not None:
            by_file[current].append(line)
    return {p: "".join(chunks) for p, chunks in by_file.items()}


def build_seed_context(
    sandbox_wt: SandboxWorktree,
    artifact: dict,
    cluster: dict,
    *,
    intent_file: str | None = None,
    intent_text: str | None = None,
    cache: dict | None = None,
) -> SeedContext:
    root = sandbox_wt.worktree_root
    snapshot = (
        getattr(sandbox_wt, "snapshot_id", None) or os.path.realpath(root))
    path = cluster["path"]
    qualname = cluster.get("qualname", "")
    span = cluster_span(cluster)
    target_source, docstring = function_source(
        root,
        path,
        qualname,
        (span[0], span[1]),
        cache=cache,
        snapshot_key=snapshot,
    )
    lineno = int(cluster.get("lineno") or span[0] or 0)
    slice_note = reaching_slice_summary(
        root, path, qualname, lineno, cache=cache, snapshot_key=snapshot)
    # 缓存键绑定 sandbox snapshot_id 与 base_ref,避免不同快照/版本复用旧
    # seed 证据;diff 优先一次取全仓并按文件缓存,失败回退按文件 git diff。
    base_ref = artifact.get("base_ref")
    diff_hunk = ""
    if base_ref:
        raw_diff: str | None = None
        if cache is not None:
            all_diffs_key = ("all_diffs", snapshot, str(base_ref))
            with SEED_CACHE_LOCK:
                all_diffs = cache.get(all_diffs_key)
            if all_diffs is None:
                result = run_process(
                    ["git", "-C", root,
                     "-c", "core.quotepath=false",
                     "-c", "diff.noprefix=false",
                     "-c", "diff.mnemonicPrefix=false",
                     "diff", "--no-renames", "--unified=3", str(base_ref)],
                    timeout=30,
                )
                if result.returncode == 0:
                    all_diffs = _split_unified_diff_by_file(result.stdout)
                    with SEED_CACHE_LOCK:
                        cache[all_diffs_key] = all_diffs
            if isinstance(all_diffs, dict):
                raw_diff = all_diffs.get(path, "")
        if raw_diff is None:
            result = run_process(
                ["git", "-C", root, "diff", "--unified=3", str(base_ref),
                 "--", path],
                timeout=30,
            )
            raw_diff = result.stdout if result.returncode == 0 else ""
        if raw_diff:
            diff_hunk = redact_sensitive(
                diff_for_span(raw_diff, (int(span[0]), int(span[1]))),
                8000,
            )
    primary = primary_evaluation(cluster) or {}
    intent = intent_text or ""
    if not intent and intent_file:
        try:
            with open(intent_file, encoding="utf-8") as handle:
                intent = handle.read()
        except OSError:
            intent = ""
    if not intent:
        intent = artifact.get("git_log_summary", "")
    test_nodeid = fastest_test_nodeid(artifact, cluster)
    nodeid_parts = test_nodeid.split("::") if test_nodeid else []
    test_file = nodeid_parts[0] if nodeid_parts else ""
    test_class = nodeid_parts[1] if len(nodeid_parts) >= 3 else ""
    # 优先最快覆盖测试;覆盖信息缺失时按文件名匹配 durations 中已知的
    # test_<stem>/<stem>_test 文件,再退回任一已记录测试文件。
    if not test_file:
        durations = artifact.get("durations") or {}
        known_files = sorted({
            nodeid.split("::", 1)[0]
            for nodeid in durations
            if isinstance(nodeid, str) and "::" in nodeid
        })
        stem = os.path.splitext(os.path.basename(path))[0]
        matched = [
            f for f in known_files
            if os.path.splitext(os.path.basename(f))[0] in (
                f"test_{stem}", f"{stem}_test"
            )
        ]
        if matched:
            test_file = matched[0]
        elif known_files:
            test_file = known_files[0]
    test_source = ""
    if test_file:
        test_name = test_qualname(test_nodeid)
        test_source, _ = function_source(
            root,
            test_file,
            test_name,
            (1, 120),
            cache=cache,
            snapshot_key=snapshot,
        )
        if not test_source:
            full, _ = safe_path(root, test_file)
            try:
                with open(
                        full,
                        encoding="utf-8",
                        errors="replace") as handle:
                    test_source = redact_sensitive(handle.read(), 8000)
            except OSError:
                test_source = ""
        scaffolding = test_scaffolding(
            root, test_file, cache=cache, snapshot_key=snapshot)
        if scaffolding and test_source:
            test_source = scaffolding + "\n\n" + test_source
        elif scaffolding:
            test_source = scaffolding
    safe_primary = dict(primary)
    for key in ("orig_preview", "mut_preview"):
        if isinstance(safe_primary.get(key), str):
            safe_primary[key] = redact_sensitive(safe_primary[key], 500)
    # 注入模型的源码、文档、intent 与变体预览统一脱敏/截断,
    # 避免泄露秘密或占满上下文。
    return SeedContext(
        cluster_id=cluster.get(
            "cluster_id", f"{path}:{cluster.get('lineno')}"),
        path=path,
        qualname=qualname,
        lineno=int(cluster.get("lineno", span[0])),
        target_source=redact_sensitive(target_source),
        diff_hunk=diff_hunk,
        primary_mutant=safe_primary,
        docstring=redact_sensitive(docstring),
        intent=redact_sensitive(intent),
        test_file=test_file,
        covering_test_source=redact_sensitive(test_source),
        slice_note=redact_sensitive(slice_note),
        test_class=test_class,
    )
