import argparse
import os

from rippletest.cli.commands.probe import budget_from_args, print_probe_outcome
from rippletest.cli.output import (
    print_error,
    print_info,
    report_destination,
    validate_repo_output_paths,
    write_markdown_report,
)
from rippletest.probe import artifact_builder
from rippletest.probe import pipeline as probe_pipeline
from rippletest.probe.report import render_probe_markdown
from rippletest.runtime.sandbox import (
    EXIT_SANDBOX_IMPORT_LEAK,
    SandboxImportLeakError,
)
from rippletest.triage.agent.llm import client_from_env
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.pipeline import execute_audit, execute_triage
from rippletest.triage.report import render_triage_markdown


def _triage_kwargs(args: argparse.Namespace) -> dict:
    return {
        "include_untested_branches": getattr(
            args, "include_untested_branches", False),
        "include_untested_functions": getattr(
            args, "include_untested_functions", False),
        "max_items": args.max_items,
        "max_steps": args.max_steps,
        "max_gate_repairs": getattr(
            args, "max_gate_repairs",
            DEFAULT_TRIAGE_CONFIG.max_gate_repairs),
        "max_probes": args.max_probes,
        "max_tokens": args.max_tokens,
        "patches_dir": args.patches_dir,
        "intent_file": getattr(args, "intent_file", None),
        "resume": getattr(args, "resume", False),
        "triage_workers": getattr(
            args, "triage_workers", DEFAULT_TRIAGE_CONFIG.triage_workers),
    }


def _run_triage(args, root: str, artifact: dict, client, out_path: str,
                *, sandbox_wt=None, skip_freshness_check: bool = False) -> dict:
    return execute_triage(
        root, artifact, client, out_path=out_path,
        sandbox_wt=sandbox_wt, skip_freshness_check=skip_freshness_check,
        **_triage_kwargs(args))


# 先校验输出路径再加载 probe artifact;artifact 按当前仓库 root 校验
# 新鲜度,缺少 API key 时只跳过 triage 并返回 0。
def cmd_triage(args: argparse.Namespace) -> int:
    root = os.getcwd()
    try:
        validate_repo_output_paths(root, (
            (args.out, "triage --out"),
            (args.patches_dir, "triage --patches-dir"),
            (args.report, "triage --report"),
        ))
    except ValueError as exc:
        print_error(f"triage: {exc}")
        return 2
    probe_file = os.path.abspath(args.probe_file)
    if not os.path.exists(probe_file):
        print_error("probe artifact not found. Run `ripple probe` first.")
        return 2
    try:
        artifact = artifact_builder.load_probe_artifact(
            probe_file, verify_root=root)
    except (artifact_builder.StaleProbeArtifactError, ValueError, OSError) as exc:
        print_error(f"triage: {exc}")
        return 2
    client = client_from_env()
    if client is None:
        print_info("triage skipped: RIPPLE_LLM_API_KEY is not set.")
        return 0
    # artifact 已在上方按 root 校验过新鲜度,triage 阶段跳过重复检查;
    # 沙箱导入泄漏返回专用退出码,可预期错误返回 2,结束时释放 client。
    try:
        result = _run_triage(
            args, root, artifact, client, args.out,
            skip_freshness_check=True)
    except SandboxImportLeakError as exc:
        print_error(f"triage: {exc}")
        return EXIT_SANDBOX_IMPORT_LEAK
    except (OSError, RuntimeError, ValueError) as exc:
        print_error(f"triage: {exc}")
        return 2
    finally:
        if hasattr(client, "close"):
            client.close()
    print_info(
        f"triage: {result['summary']['total']} items | verdicts "
        f"{result['summary']['verdicts']} | patches "
        f"{result['summary']['patches']} -> {args.out}")
    dest = report_destination(getattr(args, "report", None))
    if dest:
        write_markdown_report(dest, render_triage_markdown(result))
    return 0


# audit 串联 probe 与可选 triage;no_agent 或缺少 key 时只输出确定性
# probe 报告,triage 报告追加到同一个 --report 目标。
def cmd_audit(args: argparse.Namespace) -> int:
    root = os.getcwd()
    try:
        validate_repo_output_paths(root, (
            (args.probe_out, "audit --probe-out"),
            (args.triage_out, "audit --triage-out"),
            (args.patches_dir, "audit --patches-dir"),
            (args.report, "audit --report"),
        ))
        budget = budget_from_args(args)
    except ValueError as exc:
        print_error(f"audit: {exc}")
        return 2
    request = probe_pipeline.ProbeRequest(
        path=args.path, since=args.since, source=args.source,
        remote=args.remote, out=args.probe_out,
        budget=budget,
        allow_stale=getattr(args, "allow_stale", False),
    )
    client = None if args.no_agent else client_from_env()
    try:
        audit = execute_audit(
            root, request,
            client=client,
            no_agent=args.no_agent,
            fail_on_survivor=args.fail_on_survivor,
            triage_out=args.triage_out,
            triage_kwargs=_triage_kwargs(args),
        )
    finally:
        if client is not None and hasattr(client, "close"):
            client.close()
    if audit.setup_error is not None:
        print_error(f"audit setup: {audit.setup_error}")
        return audit.exit_code
    outcome = audit.probe_outcome
    if outcome is None:
        print_error("audit: probe outcome unavailable")
        return audit.exit_code or 2
    print_probe_outcome(outcome)
    if outcome.artifact is None:
        return audit.exit_code
    artifact = outcome.artifact
    summary = artifact["summary"]
    print_info(
        f"audit probe: {summary['evaluated_mutants']}/"
        f"{summary['total_candidates']} evaluated | survived "
        f"{summary['survived']} | clusters {len(artifact['clusters'])}")
    dest = report_destination(args.report)
    if dest:
        write_markdown_report(dest, render_probe_markdown(artifact))
    if audit.skipped_agent_no_key:
        print_info(
            "audit: RIPPLE_LLM_API_KEY not set; deterministic probe "
            "report only.")
        return audit.exit_code
    if audit.triage_error is not None:
        print_error(f"audit triage: {audit.triage_error}")
        return audit.exit_code
    if audit.triage_result is not None:
        result = audit.triage_result
        print_info(
            f"audit triage: {result['summary']['total']} items | verdicts "
            f"{result['summary']['verdicts']} | patches "
            f"{result['summary']['patches']} -> {args.triage_out}")
        if dest:
            write_markdown_report(
                dest, render_triage_markdown(result), append=True)
    return audit.exit_code
