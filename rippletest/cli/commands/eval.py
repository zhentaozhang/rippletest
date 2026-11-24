import argparse

from rippletest.cli.output import print_error, print_info
from rippletest.defaults import (
    EVAL_DEFAULT_SEED,
    POISON_DEFAULT_ARMS,
    POISON_DEFAULT_MAX_SITES_PER_COMMIT,
)
from rippletest.eval import replay
from rippletest.eval.jsonl import read_jsonl, write_jsonl
from rippletest.io import write_json_file, write_text_file
from rippletest.runtime.sandbox import (
    EXIT_SANDBOX_IMPORT_LEAK,
    SandboxImportLeakError,
)

_EVAL_ERRORS = (ValueError, OSError, RuntimeError)


# 将可预期异常打印为 CLI 错误;启用 catch_leak 的命令对沙箱导入泄漏
# 返回专用退出码,其他错误统一返回 2。
def _eval_error(
    label: str, exc: Exception, *, catch_leak: bool = False,
) -> int:
    print_error(f"{label}: {exc}")
    if catch_leak and isinstance(exc, SandboxImportLeakError):
        return EXIT_SANDBOX_IMPORT_LEAK
    return 2


def cmd_eval_replay(args: argparse.Namespace) -> int:
    try:
        outcome = replay.execute_replay(
            args.manifest, args.out, seed=args.seed,
            sample_survivors=args.sample_survivors,
            summary_md=args.report,
            verify_full_suite_sample=args.verify_full_suite_sample,
            verify_survivor_false_negative_sample=getattr(
                args, "verify_survivor_false_negative_sample", 0),
            resume=getattr(args, "resume", False),
            map_cache_dir=getattr(args, "map_cache_dir", None),
            jobs=getattr(args, "workers", 1),
        )
    except _EVAL_ERRORS as exc:
        return _eval_error("eval replay", exc, catch_leak=True)
    readiness = outcome.readiness
    print_info(
        f"eval replay: {len(outcome.results)} cases | M3 go_decision="
        f"{readiness['go_decision']} | labeled={readiness['labeled_count']} "
        f"true_gap_rate={readiness['true_gap_rate']} "
        f"p50={readiness['probe_only_sec_p50']}s "
        f"p95={readiness['probe_only_sec_p95']}s"
    )
    return 0


def cmd_eval_ablation(args: argparse.Namespace) -> int:
    from rippletest.eval import ablation
    try:
        results = ablation.run_ablation_manifest(
            args.manifest, args.out, seed=args.seed,
            summary_md=args.report,
            blind_pack_path=getattr(args, "blind_pack", None),
            blind_key_path=getattr(args, "blind_key", None),
            max_items=getattr(args, "max_items", 1),
            resume=getattr(args, "resume", False),
            map_cache_dir=getattr(args, "map_cache_dir", None),
            jobs=getattr(args, "workers", 1),
            parallel_arms=getattr(args, "parallel_arms", False))
    except _EVAL_ERRORS as exc:
        return _eval_error("eval ablation", exc, catch_leak=True)
    print_info(f"eval ablation: {len(results)} arm records -> {args.out}")
    return 0


def cmd_eval_score_ablation(args: argparse.Namespace) -> int:
    from rippletest.eval import ablation_score
    try:
        ablation_rows = read_jsonl(args.ablation, strict=True)
        blind_rows = read_jsonl(args.blind_pack, strict=True)
        key_rows = read_jsonl(args.blind_key, strict=True)
        scored = ablation_score.score_ablation(
            ablation_rows, blind_rows, key_rows)
        if args.out:
            write_json_file(args.out, scored, indent=1)
        if args.report:
            write_text_file(
                args.report,
                ablation_score.render_ablation_score_markdown(scored))
    except _EVAL_ERRORS as exc:
        return _eval_error("eval score-ablation", exc)
    print_info(f"eval score-ablation: {scored['blind_rows']} blind rows")
    return 0


def cmd_eval_poison(args: argparse.Namespace) -> int:
    from rippletest.eval import poison
    from rippletest.eval.poison_score import render_poison_score_markdown
    try:
        arms_raw = getattr(args, "arms", ",".join(POISON_DEFAULT_ARMS))
        arms = tuple(a.strip() for a in arms_raw.split(",") if a.strip())
        summary = poison.run_poison_manifest(
            args.manifest, args.out, arms=arms,
            max_sites_per_commit=getattr(
                args, "max_sites_per_commit", POISON_DEFAULT_MAX_SITES_PER_COMMIT),
            seed=getattr(args, "seed", EVAL_DEFAULT_SEED),
            resume=getattr(args, "resume", False),
            map_cache_dir=getattr(args, "map_cache_dir", None),
            jobs=getattr(args, "workers", 1))
        if args.report:
            write_text_file(
                args.report, render_poison_score_markdown(summary))
    except _EVAL_ERRORS as exc:
        return _eval_error("eval poison", exc, catch_leak=True)
    print_info(f"eval poison: N={summary['total_injected']} "
               f"counts={summary['counts']}")
    return 0


def cmd_eval_discover(args: argparse.Namespace) -> int:
    from rippletest.eval import discover
    try:
        rows = discover.discover_commits(
            args.repo, source_rel=args.source,
            rev_range=args.rev_range, max_commits=args.max_commits,
            scan_limit=args.scan_limit, operator_tier=args.operator_tier)
        write_jsonl(args.out, rows)
    except _EVAL_ERRORS as exc:
        return _eval_error("eval discover", exc)
    print_info(f"eval discover: {len(rows)} commits -> {args.out}")
    return 0
