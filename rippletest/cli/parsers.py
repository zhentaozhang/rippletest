import argparse
from collections.abc import Callable

from rippletest.defaults import (
    EVAL_DEFAULT_MAX_COMMITS,
    EVAL_DEFAULT_SCAN_LIMIT,
    EVAL_DEFAULT_SEED,
    POISON_DEFAULT_ARMS,
    POISON_DEFAULT_MAX_SITES_PER_COMMIT,
    PROBE_DEFAULT_CONFIRM_KILLS,
    PROBE_DEFAULT_MAX_MUTANTS,
    PROBE_DEFAULT_MAX_TESTS_PER_MUTANT,
    PROBE_DEFAULT_OPERATOR_TIER,
    PROBE_DEFAULT_PER_MUTANT_TIMEOUT,
    PROBE_DEFAULT_TIME_BUDGET,
    PROBE_DEFAULT_WORKERS,
    TRIAGE_DEFAULT_MAX_GATE_REPAIRS,
    TRIAGE_DEFAULT_MAX_ITEMS,
    TRIAGE_DEFAULT_MAX_PROBES,
    TRIAGE_DEFAULT_MAX_STEPS,
    TRIAGE_DEFAULT_MAX_TOKENS,
    TRIAGE_DEFAULT_PATCHES_DIR,
    TRIAGE_DEFAULT_WORKERS,
    VALID_OPERATOR_TIERS,
)


# 构造 run/probe/audit 共享的选择参数;include_source 只在 probe/audit 暴露
# --source,remote_help 允许不同命令定制说明。
def add_selection_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_source: bool = False,
    remote_help: str = (
        "remote dir, http(s)://, s3://, or gs:// URL for base map"),
) -> None:
    parser.add_argument(
        "path", nargs="?", help="restrict collection to this path")
    parser.add_argument(
        "--since", default=None,
        help="git ref to diff against (default: recorded map ref)")
    if include_source:
        parser.add_argument(
            "--source", help="source root relative to repository root")
    parser.add_argument("--remote", help=remote_help)
    parser.add_argument(
        "--allow-stale", action="store_true",
        help="use a map whose provenance no longer matches HEAD")


# 注册探针预算参数;include_out=False 供 audit 复用选项组但由 audit 单独
# 管理 --probe-out。
def add_probe_arguments(
    parser: argparse.ArgumentParser,
    *,
    include_out: bool = True,
) -> None:
    add_selection_arguments(parser, include_source=True)
    parser.add_argument(
        "--operator-tier", choices=sorted(VALID_OPERATOR_TIERS),
        default=PROBE_DEFAULT_OPERATOR_TIER,
        help="mutation operator tier (default: core)")
    parser.add_argument(
        "--max-mutants", type=int, default=PROBE_DEFAULT_MAX_MUTANTS,
        help="maximum mutants to evaluate per run")
    parser.add_argument(
        "--max-tests-per-mutant", type=int,
        default=PROBE_DEFAULT_MAX_TESTS_PER_MUTANT,
        help="maximum covering tests to run per mutant")
    parser.add_argument(
        "--per-mutant-timeout", type=float,
        default=PROBE_DEFAULT_PER_MUTANT_TIMEOUT,
        help="timeout in seconds per mutant run")
    parser.add_argument(
        "--time-budget", type=float, default=PROBE_DEFAULT_TIME_BUDGET,
        help="total wall-clock budget in seconds for mutation probing")
    parser.add_argument(
        "--workers", type=int, default=PROBE_DEFAULT_WORKERS,
        help="parallel sandbox workers for mutation probing")
    parser.add_argument(
        "--confirm-kills", action="store_true",
        default=PROBE_DEFAULT_CONFIRM_KILLS,
        help="re-run killing test on unmutated HEAD to filter flaky kills")
    parser.add_argument(
        "--fail-on-survivor", action="store_true",
        help="exit with code 3 when one or more mutants survive")
    if include_out:
        parser.add_argument(
            "--out", default=".ripple/probe.json",
            help="output path for the probe artifact JSON")
    parser.add_argument(
        "--report", metavar="PATH",
        help="write a Markdown summary to PATH ('-' for stdout)")


# triage/audit 共享的 triage 参数与默认值,仅 probe/out 标志名和说明
# 由调用方注入,避免两个命令的选项定义漂移。
def _add_triage_shared_options(
    parser: argparse.ArgumentParser,
    *,
    probe_flag: str,
    probe_default: str,
    probe_help: str,
    out_flag: str,
    out_help: str,
) -> None:
    parser.add_argument(
        probe_flag, default=probe_default, help=probe_help)
    parser.add_argument(
        "--intent-file",
        help="optional file describing PR intent / contract")
    parser.add_argument(
        "--include-untested-branches", action="store_true",
        help="also triage unexecuted branches inside tested functions")
    parser.add_argument(
        "--include-untested-functions", action="store_true",
        help="also triage completely unexecuted new/changed functions")
    parser.add_argument(
        "--max-items", type=int, default=TRIAGE_DEFAULT_MAX_ITEMS,
        help="maximum blind-spot clusters to triage")
    parser.add_argument(
        "--max-steps", type=int, default=TRIAGE_DEFAULT_MAX_STEPS,
        help="maximum agent turns per cluster")
    parser.add_argument(
        "--max-gate-repairs", type=int,
        default=TRIAGE_DEFAULT_MAX_GATE_REPAIRS,
        help="maximum gate repair attempts per cluster")
    parser.add_argument(
        "--max-probes", type=int, default=TRIAGE_DEFAULT_MAX_PROBES,
        help="maximum sandbox probes per cluster")
    parser.add_argument(
        "--max-tokens", type=int, default=TRIAGE_DEFAULT_MAX_TOKENS,
        help="token budget for triage")
    parser.add_argument(
        out_flag, default=".ripple/triage.json", help=out_help)
    parser.add_argument(
        "--patches-dir", default=TRIAGE_DEFAULT_PATCHES_DIR,
        help="directory to write verified review .patch files")
    parser.add_argument(
        "--triage-workers", type=int, default=TRIAGE_DEFAULT_WORKERS,
        help="parallel sandbox workers for triage")
    parser.add_argument(
        "--resume", action="store_true",
        help="resume from a matching triage checkpoint")


def add_triage_arguments(parser: argparse.ArgumentParser) -> None:
    _add_triage_shared_options(
        parser,
        probe_flag="--probe-file",
        probe_default=".ripple/probe.json",
        probe_help="path to probe artifact JSON",
        out_flag="--out",
        out_help="output path for the triage result JSON",
    )
    parser.add_argument(
        "--report", metavar="PATH",
        help="write a Markdown summary to PATH ('-' for stdout)")


# audit 复用 probe 预算选项组(不含 --out),再追加 triage 选项和
# --no-agent 开关。
def add_audit_arguments(parser: argparse.ArgumentParser) -> None:
    add_probe_arguments(parser, include_out=False)
    _add_triage_shared_options(
        parser,
        probe_flag="--probe-out",
        probe_default=".ripple/probe.json",
        probe_help="output path for the probe artifact JSON",
        out_flag="--triage-out",
        out_help="output path for the triage result JSON",
    )
    parser.add_argument(
        "--no-agent", action="store_true",
        help="run deterministic probe only and skip LLM triage")


# replay/ablation/poison 共享 manifest 输入输出、seed、缓存、并发和 resume;
# --report/--summary-md 与 --workers/--jobs 是兼容别名,统一落到规范 dest。
def _add_manifest_eval_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--manifest", required=True, help="input manifest JSONL")
    parser.add_argument("--out", required=True, help="output results JSONL")
    parser.add_argument(
        "--report", "--summary-md", dest="report",
        help="optional Markdown summary path")
    parser.add_argument("--seed", type=int, default=EVAL_DEFAULT_SEED, help="RNG seed")
    parser.add_argument(
        "--map-cache-dir", help="disk cache directory for base-commit maps")
    parser.add_argument(
        "--workers", "--jobs", dest="workers",
        type=int, default=1, help="parallel workers")
    parser.add_argument(
        "--resume", action="store_true", help="resume from existing output")


# 注册 eval 子命令;命令实现以回调传入,使 CLI 层无需导入基准/评测重模块。
def add_eval_subparser(
    parser: argparse.ArgumentParser,
    *,
    replay: Callable[[argparse.Namespace], int],
    ablation: Callable[[argparse.Namespace], int],
    poison: Callable[[argparse.Namespace], int],
    score_ablation: Callable[[argparse.Namespace], int],
    discover: Callable[[argparse.Namespace], int],
) -> None:
    eval_sub = parser.add_subparsers(dest="eval_cmd", required=True)
    rep = eval_sub.add_parser(
        "replay", help="replay historical commits and check M3 readiness")
    _add_manifest_eval_arguments(rep)
    rep.add_argument(
        "--sample-survivors", help="path to write/read sampled survivor JSONL")
    rep.add_argument(
        "--verify-full-suite-sample", type=int, default=0,
        help="number of commits to cross-check against full suite")
    rep.add_argument(
        "--verify-survivor-fn-sample",
        dest="verify_survivor_false_negative_sample",
        type=int, default=0,
        help="number of survivors to check for selection false negatives")
    rep.set_defaults(func=replay)

    abl = eval_sub.add_parser(
        "ablation", help="run B0-B3 triage ablation and export blind pack")
    _add_manifest_eval_arguments(abl)
    abl.add_argument(
        "--max-items", type=int, default=1, help="clusters per commit")
    abl.add_argument("--blind-pack", help="blind review pack JSONL path")
    abl.add_argument("--blind-key", help="blind review key JSONL path")
    abl.add_argument(
        "--parallel-arms", action="store_true", help="run LLM arms in parallel")
    abl.set_defaults(func=ablation)

    poi = eval_sub.add_parser(
        "poison", help="run site-locked synthetic fault poisoning benchmark")
    _add_manifest_eval_arguments(poi)
    poi.add_argument(
        "--arms", default=",".join(POISON_DEFAULT_ARMS),
        help="comma-separated arms to evaluate (e.g. B1,B3)")
    poi.add_argument(
        "--max-sites-per-commit", type=int,
        default=POISON_DEFAULT_MAX_SITES_PER_COMMIT,
        help="maximum injected sites per commit")
    poi.set_defaults(func=poison)

    sc = eval_sub.add_parser(
        "score-ablation", help="unblind and score labeled ablation pack")
    sc.add_argument("--ablation", required=True, help="ablation results JSONL")
    sc.add_argument(
        "--blind-pack", required=True, help="labeled blind pack JSONL")
    sc.add_argument("--blind-key", required=True, help="blind key JSONL")
    sc.add_argument("--out", help="optional scored summary JSON path")
    sc.add_argument(
        "--report", "--summary-md", dest="report",
        help="optional Markdown summary path")
    sc.set_defaults(func=score_ablation)

    disc = eval_sub.add_parser(
        "discover", help="discover candidate historical commits for replay")
    disc.add_argument("--repo", required=True, help="path to git repository")
    disc.add_argument(
        "--source", default=".", help="source directory inside repository")
    disc.add_argument(
        "--rev-range", default="HEAD", help="git revision range to scan")
    disc.add_argument(
        "--max-commits", type=int, default=EVAL_DEFAULT_MAX_COMMITS,
        help="maximum commits to emit")
    disc.add_argument(
        "--scan-limit", type=int, default=EVAL_DEFAULT_SCAN_LIMIT,
        help="maximum history commits to scan")
    disc.add_argument(
        "--operator-tier", choices=sorted(VALID_OPERATOR_TIERS),
        default=PROBE_DEFAULT_OPERATOR_TIER,
        help="mutation operator tier for static candidate check")
    disc.add_argument("--out", required=True, help="output manifest JSONL")
    disc.set_defaults(func=discover)


