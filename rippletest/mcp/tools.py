"""MCP tool schemas and handlers backed by Ripple production pipelines."""

import os
from typing import Any

from rippletest import __version__
from rippletest.core import pipeline as core_pipeline
from rippletest.paths import is_within, resolve_path
from rippletest.probe import artifact_builder as probe_artifact_builder
from rippletest.probe import pipeline as probe_pipeline
from rippletest.probe.budget import ProbeBudget
from rippletest.run_flow import prepare_run
from rippletest.runtime.sandbox_process import run_process
from rippletest.triage.agent.llm import client_from_env
from rippletest.triage.pipeline import execute_triage

# MCP 进程内跨工具调用共享的解码 map 缓存;key 由 store.load_map_cached
# 按 (path, mtime_ns, size) 生成,避免每次请求重新解析大 JSON。
_DECODED_MAP_CACHE: dict[tuple[str, int, int], dict] = {}

MCP_TOOL_SCHEMAS: tuple[dict[str, Any], ...] = (
    {
        "name": "ripple_select_tests",
        "description": (
            "Select affected pytest tests for the current repository diff "
            "using Ripple's deterministic impact map."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string"},
                "path": {"type": "string"},
                "all_changes": {"type": "boolean"},
                "trust_dynamic": {"type": "boolean"},
                "allow_stale": {"type": "boolean"},
            },
        },
    },
    {
        "name": "ripple_run_affected",
        "description": (
            "Run only the affected pytest tests for the current diff and "
            "return a structured exit summary."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string"},
                "path": {"type": "string"},
                "on_empty": {
                    "type": "string",
                    "enum": ["skip", "all", "fail"],
                },
                "allow_stale": {"type": "boolean"},
            },
        },
    },
    {
        "name": "ripple_probe_changes",
        "description": (
            "Execute affected tests inside an isolated read-only sandbox and "
            "run budgeted incremental mutation probing on changed lines."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string"},
                "path": {"type": "string"},
                "source": {"type": "string"},
                "operator_tier": {"type": "string", "enum": ["core", "all"]},
                "max_mutants": {"type": "integer"},
                "time_budget": {"type": "number"},
                "out": {"type": "string"},
                "allow_stale": {"type": "boolean"},
            },
        },
    },
    {
        "name": "ripple_triage_blindspots",
        "description": (
            "Investigate survived probe blind spots (and optionally untested "
            "branches/functions) in a sandboxed differential experiment loop. "
            "If RIPPLE_LLM_API_KEY is unset, returns structured blind-spot "
            "clusters for the calling coding agent to inspect directly."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "probe_file": {"type": "string"},
                "include_untested_branches": {"type": "boolean"},
                "include_untested_functions": {"type": "boolean"},
                "max_items": {"type": "integer"},
                "intent_text": {"type": "string"},
                "out": {"type": "string"},
                "patches_dir": {"type": "string"},
            },
        },
    },
)


_SCHEMAS_BY_NAME = {
    schema["name"]: schema["inputSchema"]
    for schema in MCP_TOOL_SCHEMAS
}


# 校验工具参数的已知属性类型与 enum 子集,不拒绝额外字段;
# bool 不算 integer/number,避免 Python 布尔值被当成数值通过。
def _validate_arguments(name: str, args: dict[str, Any]) -> None:
    if not isinstance(args, dict):
        raise ValueError("tool arguments must be an object")
    schema = _SCHEMAS_BY_NAME.get(name)
    if schema is None:
        return
    properties = schema.get("properties", {})
    for key, spec in properties.items():
        if key not in args or args[key] is None:
            continue
        value = args[key]
        expected = spec.get("type")
        if expected == "boolean":
            valid = isinstance(value, bool)
        elif expected == "integer":
            valid = isinstance(value, int) and not isinstance(value, bool)
        elif expected == "number":
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool))
        elif expected == "string":
            valid = isinstance(value, str)
        else:
            valid = True
        if not valid:
            raise ValueError(f"{key} must be a {expected}")
        choices = spec.get("enum")
        if choices is not None and value not in choices:
            choices_text = ", ".join(str(choice) for choice in choices)
            raise ValueError(f"{key} must be one of {choices_text}")


def _select_tests(root: str, args: dict[str, Any]) -> dict[str, Any]:
    req = core_pipeline.RunRequest(
        path=args.get("path"),
        since=args.get("since"),
        all_changes=bool(args.get("all_changes", False)),
        trust_dynamic=bool(args.get("trust_dynamic", False)),
        list_only=True,
    )
    outcome = prepare_run(
        root, req,
        allow_stale=bool(args.get("allow_stale", False)),
        decoded_map_cache=_DECODED_MAP_CACHE,
    ).outcome
    if outcome.error is not None:
        return {"ok": False, "error": outcome.error}
    if outcome.plan is None or outcome.selected is None:
        return {"ok": False, "error": "selection plan unavailable"}
    return {
        "ok": True,
        "version": __version__,
        "ref": outcome.ref,
        "changed_files": sorted(outcome.plan.changed),
        "cosmetic_files": sorted(outcome.plan.cosmetic),
        "total_tests": len(outcome.all_nodeids),
        "selected": dict(sorted(outcome.selected.items())),
        "warnings": list(outcome.plan.warnings),
    }


def _run_affected(root: str, args: dict[str, Any]) -> dict[str, Any]:
    on_empty = args.get("on_empty") or "skip"
    req = core_pipeline.RunRequest(
        path=args.get("path"),
        since=args.get("since"),
        on_empty=on_empty,
    )
    outcome = prepare_run(
        root, req,
        allow_stale=bool(args.get("allow_stale", False)),
        decoded_map_cache=_DECODED_MAP_CACHE,
    ).outcome
    if outcome.error is not None:
        return {"ok": False, "exit_code": 2, "error": outcome.error}
    if outcome.selected is None:
        return {"ok": False, "exit_code": 2, "error": "selection plan unavailable"}
    # 无选中测试时按 on_empty 处理:fail 返回退出码 5,skip 返回 skipped,
    # all 继续执行全部测试。
    if not outcome.selected:
        action = core_pipeline.normalize_empty_run_action(on_empty)
        if action == "fail":
            return {"ok": False, "exit_code": 5, "selected_count": 0}
        if action != "all":
            return {"ok": True, "exit_code": 0, "selected_count": 0, "skipped": True}
    cmd = core_pipeline.build_pytest_command(req, outcome.selected)
    if cmd is None:
        return {"ok": True, "exit_code": 0, "selected_count": len(outcome.selected)}
    source_rel = outcome.plan.source_rel if outcome.plan is not None else "."
    selected = list(outcome.selected) if outcome.selected else None
    with core_pipeline.selected_pytest_env(
            root, source_rel, selected) as env:
        proc = run_process(
            cmd,
            cwd=root,
            env=env,
            timeout=req.timeout,
        )
    tail = (proc.stdout + proc.stderr)[-4000:]
    return {
        "ok": proc.returncode == 0,
        "exit_code": int(proc.returncode),
        "selected_count": len(outcome.selected),
        "selected": sorted(outcome.selected),
        "output_tail": tail,
    }


_MAX_MCP_CLUSTERS = 50
_MAX_MCP_LIST_ITEMS = 50


def _compact_list(
    items: Any,
    limit: int = _MAX_MCP_LIST_ITEMS,
) -> tuple[list[Any], bool]:
    if not isinstance(items, list):
        return [], False
    return list(items[:limit]), len(items) > limit


# MCP 写入输出(out/patches_dir)必须解析到仓库 .ripple/ 目录内,
# 防止通过工具参数写出仓库或写到任意路径;默认使用 .ripple/<default_rel>。
def _validate_mcp_write_path(
    root: str,
    path: str | None,
    *,
    label: str,
    default_rel: str,
) -> str:
    root_real = resolve_path(root)
    ripple_root = resolve_path(".ripple", base=root_real)
    if not path:
        return os.path.join(ripple_root, default_rel)
    resolved = resolve_path(path, base=root_real)
    if not is_within(resolved, ripple_root):
        raise ValueError(
            f"MCP {label} path {path!r} must stay under .ripple/")
    return resolved


def _compact_clusters(
    clusters: list[dict[str, Any]],
    limit: int = _MAX_MCP_CLUSTERS,
) -> tuple[list[dict[str, Any]], bool]:
    truncated = len(clusters) > limit
    compacted: list[dict[str, Any]] = []
    for cluster in clusters[:limit]:
        if not isinstance(cluster, dict):
            continue
        # 去掉 evaluations 中体积较大的 orig_b64/mut_b64,只保留预览与元数据;
        # cluster/条目数量截断到 50 并附带 truncated 标记。
        if "evaluations" in cluster and isinstance(cluster["evaluations"], list):
            entry = dict(cluster)
            entry["evaluations"] = [
                {
                    k: v for k, v in evaluation.items()
                    if k not in ("orig_b64", "mut_b64")
                }
                if isinstance(evaluation, dict) else evaluation
                for evaluation in cluster["evaluations"]
            ]
            compacted.append(entry)
        else:
            compacted.append(cluster)
    return compacted, truncated


def _compact_probe_artifact(artifact: dict[str, Any]) -> dict[str, Any]:
    clusters, clusters_truncated = _compact_clusters(
        artifact.get("clusters", []))
    branches, branches_truncated = _compact_list(
        artifact.get("unexecuted_branch_in_tested_func", []))
    functions, functions_truncated = _compact_list(
        artifact.get("unexecuted_function", []))
    # MCP 只返回精简 artifact:summary、截断后的 clusters/未执行分支/函数,
    # 不返回完整文件哈希等细节。
    payload: dict[str, Any] = {
        "summary": artifact.get("summary", {}),
        "clusters": clusters,
        "unexecuted_branch_in_tested_func": branches,
        "unexecuted_function": functions,
    }
    if clusters_truncated:
        payload["clusters_truncated"] = True
    if branches_truncated:
        payload["unexecuted_branch_in_tested_func_truncated"] = True
    if functions_truncated:
        payload["unexecuted_function_truncated"] = True
    return payload


def _probe_changes(root: str, args: dict[str, Any]) -> dict[str, Any]:
    budget_kwargs: dict[str, Any] = {}
    if args.get("operator_tier"):
        budget_kwargs["operator_tier"] = args["operator_tier"]
    if args.get("max_mutants") is not None:
        budget_kwargs["max_mutants"] = int(args["max_mutants"])
    if args.get("time_budget") is not None:
        budget_kwargs["time_budget"] = float(args["time_budget"])
    budget = ProbeBudget(**budget_kwargs)
    try:
        out = _validate_mcp_write_path(
            root, args.get("out"), label="out", default_rel="probe.json")
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    req = probe_pipeline.ProbeRequest(
        path=args.get("path"),
        since=args.get("since"),
        source=args.get("source"),
        remote=None,
        out=out,
        budget=budget,
        allow_stale=bool(args.get("allow_stale", False)),
        decoded_map_cache=_DECODED_MAP_CACHE,
    )
    outcome = probe_pipeline.execute_probe(root, req)
    if outcome.artifact is None:
        return {
            "ok": False,
            "exit_code": outcome.exit_code,
            "error": outcome.error,
            "warnings": list(outcome.warnings),
        }
    return {
        "ok": True,
        "exit_code": 0,
        "artifact_path": outcome.artifact_path,
        **_compact_probe_artifact(outcome.artifact),
        "warnings": list(outcome.warnings),
    }


def _triage_blindspots(root: str, args: dict[str, Any]) -> dict[str, Any]:
    root_real = resolve_path(root)
    provided_probe = args.get("probe_file")
    if isinstance(provided_probe, str) and provided_probe.strip():
        probe_file = provided_probe.strip()
        if not os.path.isabs(probe_file):
            probe_file = os.path.join(root_real, probe_file)
    else:
        probe_file = os.path.join(root_real, ".ripple", "probe.json")
    # probe_file 可相对仓库根解析,但必须留在仓库内;默认 .ripple/probe.json,
    # 缺失时提示先运行 ripple_probe_changes。
    probe_file = resolve_path(probe_file)
    if not is_within(probe_file, root_real):
        return {
            "ok": False,
            "error": "MCP probe_file path must stay inside the repository root",
        }
    if not os.path.exists(probe_file):
        return {
            "ok": False,
            "error": (
                f"probe artifact not found: {probe_file}. "
                "Run ripple_probe_changes first."
            ),
        }
    artifact = probe_artifact_builder.load_probe_artifact(probe_file, verify_root=root)
    client = client_from_env()
    if client is None:
        return {
            "ok": True,
            "mode": "delegated_to_caller",
            "note": (
                "RIPPLE_LLM_API_KEY is not set; returning verified blind-spot "
                "clusters and dead corners so the calling coding agent can "
                "inspect and fix them directly."
            ),
            **_compact_probe_artifact(artifact),
        }
    # 加载时已用 verify_root 校验 artifact freshness,因此 execute_triage
    # 跳过重复检查;输出路径仍限制在仓库 .ripple/ 内,并在 finally 关闭 client。
    try:
        out_path = _validate_mcp_write_path(
            root, args.get("out"), label="out", default_rel="triage.json")
        patches_dir = _validate_mcp_write_path(
            root, args.get("patches_dir"),
            label="patches_dir", default_rel="patches")
    except ValueError as exc:
        if hasattr(client, "close"):
            client.close()
        return {"ok": False, "error": str(exc)}
    try:
        max_items = args.get("max_items", 5)
        result = execute_triage(
            root,
            artifact,
            client,
            out_path=out_path,
            include_untested_branches=bool(
                args.get("include_untested_branches", False)),
            include_untested_functions=bool(
                args.get("include_untested_functions", False)),
            max_items=5 if max_items is None else int(max_items),
            intent_text=args.get("intent_text"),
            patches_dir=patches_dir,
            skip_freshness_check=True,
        )
        items, items_truncated = _compact_list(result.get("items", []))
        response = {
            "ok": True,
            "mode": "agent_triaged",
            "out_path": out_path,
            "summary": result.get("summary", {}),
            "items": items,
        }
        if items_truncated:
            response["items_truncated"] = True
        return response
    finally:
        if hasattr(client, "close"):
            client.close()


def call_tool(root: str, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    args = arguments or {}
    handlers = {
        "ripple_select_tests": _select_tests,
        "ripple_run_affected": _run_affected,
        "ripple_probe_changes": _probe_changes,
        "ripple_triage_blindspots": _triage_blindspots,
    }
    handler = handlers.get(name)
    if handler is None:
        raise KeyError(f"unknown tool: {name}")
    _validate_arguments(name, args)
    return handler(root, args)
