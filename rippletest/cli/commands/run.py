import argparse
import os
import subprocess

from rippletest.cli.output import (
    print_error,
    print_info,
    print_note,
    print_warning,
    report_destination,
    write_markdown_report,
)
from rippletest.core import pipeline as core_pipeline
from rippletest.core import report, select
from rippletest.run_flow import prepare_run


# 汇总计划告警、变更影响和选中原因;无法收集的测试文件单独告警,
# 仍交给 pytest 执行以报告收集错误。
def _render_run_plan(
    args,
    outcome: core_pipeline.RunPlanOutcome,
) -> dict[str, str]:
    if outcome.plan is None or outcome.selected is None:
        raise RuntimeError("run plan unavailable")
    plan = outcome.plan
    selected = outcome.selected
    for message in plan.warnings:
        print_warning(message)
    for message in plan.notes:
        print_note(message)
    for path in sorted(outcome.broken):
        print_warning(
            f"pytest could not collect {path}; running it so the error is "
            "reported.")
    total = len(outcome.all_nodeids)
    selected_count = len(selected)
    ref = outcome.ref
    print_info(
        f"ref {ref[:8] if ref else '?'} | changed files: "
        f"{len(plan.changed)} | tests in suite: {total} | "
        f"selected: {selected_count}")
    for path in sorted(plan.changed):
        tag = report.impact_tag(
            path,
            plan.func_changes,
            plan.module_files,
            plan.escalated,
            plan.data_changes,
            plan.reads,
            plan.config_changes,
        )
        print(f"       ~ {path}: {tag}")
    for path in sorted(plan.cosmetic):
        print(
            f"       ~ {path}: comments/docstring/format/type-only - ignored")
    for nodeid, reason in sorted(selected.items()):
        print(f"       -> {nodeid}   ({reason})")
    for path, markers in sorted(plan.escalated.items()):
        print_warning(
            f"{path} uses reflection ({', '.join(markers)}); widened to "
            "file-level - coverage can't trace these edges. Run the full "
            "suite periodically as a safety net.")
    destination = report_destination(args.report)
    if destination:
        empty_action = "skip" if args.list else args.on_empty
        markdown = report.render_run_markdown(
            ref,
            list(plan.changed),
            plan.func_changes,
            plan.module_files,
            plan.escalated,
            plan.data_changes,
            plan.reads,
            plan.cosmetic,
            selected,
            total,
            plan.config_changes,
            empty_action=empty_action,
        )
        write_markdown_report(destination, markdown)
    return selected


# 没有选中测试时按 --on-empty 处理:fail 返回 5,all 继续跑全量,
# skip 直接返回 0;有选中测试时计时估算并注入选中 nodeids 执行。
def _dispatch_selection(
    request: core_pipeline.RunRequest,
    selected: dict[str, str],
    total: int,
    durations: dict[str, float],
    *,
    root: str,
    source_rel: str,
) -> int:
    count = len(selected)
    if not selected:
        action = core_pipeline.normalize_empty_run_action(request.on_empty)
        if action == "fail":
            print_info("no affected tests - exiting 5 (--on-empty fail).")
            return 5
        if action == "all":
            print_info(
                f"no affected tests - running all {total} tests "
                "(--on-empty all).")
        else:
            saved = "100%" if total else "n/a"
            print_info(
                f"no affected tests - skipping {total} tests ({saved} saved).")
            return 0
    elif total:
        estimate = select.recorded_seconds(durations, selected)
        suffix = f", ~{estimate:.1f}s recorded" if estimate is not None else ""
        skipped = 100 * max(0, total - count) // total
        print_info(
            f"running {count}/{total} tests ({skipped}% skipped{suffix}).")
    command = core_pipeline.build_pytest_command(request, selected)
    if command is None:
        return 0
    try:
        with core_pipeline.selected_pytest_env(
                root, source_rel, selected if selected else None) as env:
            return core_pipeline.execute_pytest_command(
                command, timeout=request.timeout, env=env)
    except subprocess.TimeoutExpired:
        print_error(f"run: pytest timed out after {request.timeout:g}s")
        return 2


# prepare_run 负责加载或拉取 map 并生成选择计划;路径、远程和配置
# 错误统一打印后返回 2。
def cmd_run(args: argparse.Namespace) -> int:
    root = os.getcwd()
    request = core_pipeline.RunRequest(
        path=args.path,
        since=args.since,
        all_changes=args.all_changes,
        trust_dynamic=args.trust_dynamic,
        on_empty=args.on_empty,
        list_only=args.list,
    )
    try:
        prepared = prepare_run(
            root,
            request,
            remote=getattr(args, "remote", None),
            allow_stale=getattr(args, "allow_stale", False),
        )
    except FileNotFoundError as error:
        print_error(str(error))
        return 2
    except Exception as error:  # noqa: BLE001
        prefix = "run: remote map: " if getattr(args, "remote", None) else "run: "
        print_error(f"{prefix}{error}")
        return 2
    resolved = prepared.resolved
    outcome = prepared.outcome
    for message in resolved.notes:
        print_info(message)
    for message in resolved.warnings:
        print_warning(message)
    if outcome.error is not None:
        print_error(f"run: {outcome.error}")
        return 2
    if outcome.plan is None or outcome.selected is None:
        print_error("run: selection plan unavailable")
        return 2
    selected = _render_run_plan(args, outcome)
    return _dispatch_selection(
        request,
        selected,
        len(outcome.all_nodeids),
        outcome.durations or {},
        root=root,
        source_rel=outcome.plan.source_rel,
    )
