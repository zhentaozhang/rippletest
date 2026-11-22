import argparse
import os

from rippletest.cli.output import (
    print_error,
    print_info,
    print_warning,
    report_destination,
    validate_repo_output_paths,
    write_markdown_report,
)
from rippletest.probe.budget import ProbeBudget
from rippletest.probe.pipeline import ProbeOutcome, ProbeRequest, execute_probe
from rippletest.probe.report import render_probe_markdown
from rippletest.probe.schema import ProbeSummary
from rippletest.runtime.sandbox import (
    EXIT_SANDBOX_IMPORT_LEAK,
    SandboxImportLeakError,
)


def budget_from_args(args: argparse.Namespace) -> ProbeBudget:
    return ProbeBudget(
        max_mutants=args.max_mutants,
        max_tests_per_mutant=args.max_tests_per_mutant,
        per_mutant_timeout=args.per_mutant_timeout,
        time_budget=args.time_budget,
        operator_tier=args.operator_tier,
        confirm_kills=args.confirm_kills,
        workers=getattr(args, "workers", 1),
    )


def print_probe_outcome(outcome: ProbeOutcome) -> None:
    for note in outcome.notes:
        print_info(note)
    for warning in outcome.warnings:
        print_warning(warning)
    if outcome.error:
        print_error(outcome.error)


# 先校验输出路径和预算,再构造请求执行 probe;artifact 缺失时沿用
# outcome 退出码,有结果时生成摘要与报告,并按需检查 survived。
def cmd_probe(args: argparse.Namespace) -> int:
    root = os.getcwd()
    try:
        validate_repo_output_paths(root, (
            (args.out, "probe --out"),
            (args.report, "probe --report"),
        ))
        budget = budget_from_args(args)
    except ValueError as exc:
        print_error(f"probe: {exc}")
        return 2
    request = ProbeRequest(
        path=args.path, since=args.since, source=args.source,
        remote=args.remote, out=args.out,
        budget=budget,
        allow_stale=getattr(args, "allow_stale", False),
    )
    try:
        outcome = execute_probe(root, request)
    except SandboxImportLeakError as exc:
        print_error(f"probe: {exc}")
        return EXIT_SANDBOX_IMPORT_LEAK
    print_probe_outcome(outcome)
    if outcome.artifact is None:
        return outcome.exit_code
    artifact = outcome.artifact
    summary = ProbeSummary.model_validate(artifact["summary"])
    print_info(
        f"probe: {summary.evaluated_mutants}/"
        f"{summary.total_candidates} evaluated | killed "
        f"{summary.killed}, survived {summary.survived} | "
        f"inconclusive test_cap {summary.inconclusive_test_cap}, "
        f"timeout {summary.inconclusive_timeout}, "
        f"error {summary.inconclusive_error} | skipped_budget "
        f"{summary.skipped_budget} | clusters "
        f"{len(artifact['clusters'])} -> {outcome.artifact_path}"
    )
    dest = report_destination(args.report)
    if dest:
        write_markdown_report(dest, render_probe_markdown(artifact))
    if outcome.exit_code:
        return outcome.exit_code
    if args.fail_on_survivor and summary.survived > 0:
        return 3
    return 0
