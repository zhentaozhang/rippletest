import argparse
from collections.abc import Sequence

from rippletest import __version__
from rippletest.cli.config import (
    AUDIT_CONFIG_KEYS,
    PROBE_CONFIG_KEYS,
    RECORD_CONFIG_KEYS,
    RUN_CONFIG_KEYS,
    TRIAGE_CONFIG_KEYS,
    apply_parser_defaults,
    load_pyproject_ripple_config,
    warn_unknown_config_keys,
)
from rippletest.cli.lazy import (
    cmd_audit,
    cmd_eval_ablation,
    cmd_eval_discover,
    cmd_eval_poison,
    cmd_eval_replay,
    cmd_eval_score_ablation,
    cmd_mcp,
    cmd_probe,
    cmd_pull,
    cmd_push,
    cmd_record,
    cmd_run,
    cmd_serve,
    cmd_status,
    cmd_triage,
)
from rippletest.cli.parsers import (
    add_audit_arguments,
    add_eval_subparser,
    add_probe_arguments,
    add_selection_arguments,
    add_triage_arguments,
)
from rippletest.defaults import (
    SERVE_DEFAULT_DIR,
    SERVE_DEFAULT_HOST,
    SERVE_DEFAULT_PORT,
)


# 启动时加载 pyproject 中的 ripple 配置并应用到各子命令 parser 默认值,
# 未知配置键先告警但不阻止 CLI 启动。
def main(argv: Sequence[str] | None = None) -> int:
    cfg = load_pyproject_ripple_config()
    warn_unknown_config_keys(cfg)
    parser = argparse.ArgumentParser(
        prog="ripple", description="Test Impact Analysis for pytest")
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="cmd", required=True)

    record_parser = subparsers.add_parser(
        "record", help="run the full suite and build the impact map")
    record_parser.add_argument(
        "path", nargs="?", help="test path (default: auto-discover)")
    record_parser.add_argument(
        "--source", help="source root to measure (default: cwd)")
    record_parser.add_argument(
        "--no-xdist", action="store_true",
        help="record in a single process (do not use pytest-xdist)")
    record_parser.add_argument(
        "--allow-failing-tests", action="store_true",
        help="allow recording a partial map when pytest has failing tests")
    apply_parser_defaults(record_parser, cfg, RECORD_CONFIG_KEYS)
    record_parser.set_defaults(func=cmd_record)

    run_parser = subparsers.add_parser(
        "run", help="run only the tests affected by current changes")
    add_selection_arguments(
        run_parser,
        remote_help=(
            "remote dir, http(s)://, s3://, or gs:// URL to "
            "pull the map from if absent locally"),
    )
    run_parser.add_argument(
        "--list", action="store_true", help="list selected tests, don't run")
    run_parser.add_argument(
        "--trust-dynamic", action="store_true",
        help="don't widen reflection-heavy files to file-level (less safe)")
    run_parser.add_argument(
        "--all-changes", action="store_true",
        help="don't ignore comment/docstring/format/type-only edits")
    run_parser.add_argument(
        "--on-empty", choices=["skip", "all", "fail"], default="skip",
        help="when nothing is selected: skip (exit 0, default), "
             "run the full suite, or fail with exit code 5")
    run_parser.add_argument(
        "--report", metavar="PATH",
        help="write a Markdown summary to PATH ('-' for stdout); "
             "auto-enabled from $GITHUB_STEP_SUMMARY in CI")
    apply_parser_defaults(run_parser, cfg, RUN_CONFIG_KEYS)
    run_parser.set_defaults(func=cmd_run)

    probe_parser = subparsers.add_parser(
        "probe", help="run affected tests in a snapshot and probe mutants")
    add_probe_arguments(probe_parser)
    apply_parser_defaults(probe_parser, cfg, PROBE_CONFIG_KEYS)
    probe_parser.set_defaults(func=cmd_probe)

    triage_parser = subparsers.add_parser(
        "triage", help="triage verified probe blind spots in a sandbox")
    add_triage_arguments(triage_parser)
    apply_parser_defaults(triage_parser, cfg, TRIAGE_CONFIG_KEYS)
    triage_parser.set_defaults(func=cmd_triage)

    audit_parser = subparsers.add_parser(
        "audit", help="single-snapshot probe + optional triage audit")
    add_audit_arguments(audit_parser)
    apply_parser_defaults(audit_parser, cfg, AUDIT_CONFIG_KEYS)
    audit_parser.set_defaults(func=cmd_audit)

    eval_parser = subparsers.add_parser(
        "eval", help="evaluation harnesses (experimental)",
        description="Experimental evaluation harnesses; result schemas may change")
    add_eval_subparser(
        eval_parser, replay=cmd_eval_replay, ablation=cmd_eval_ablation,
        poison=cmd_eval_poison, score_ablation=cmd_eval_score_ablation,
        discover=cmd_eval_discover)

    push_parser = subparsers.add_parser(
        "push", help="publish the local map to a shared remote (for CI)")
    push_parser.add_argument(
        "--to", required=not bool(cfg.get("remote")),
        default=cfg.get("remote"),
        help="remote dir, http(s)://, s3://, or gs:// URL")
    push_parser.set_defaults(func=cmd_push)

    pull_parser = subparsers.add_parser(
        "pull", help="fetch a map from a shared remote")
    pull_parser.add_argument(
        "--from", dest="from_",
        required=not bool(cfg.get("remote")),
        default=cfg.get("remote"),
        help="remote dir, http(s)://, s3://, or gs:// URL")
    pull_parser.add_argument(
        "--ref", required=True, help="git ref to fetch")
    pull_parser.set_defaults(func=cmd_pull)

    serve_parser = subparsers.add_parser(
        "serve", help="run a tiny HTTP store for maps (zero deps)")
    serve_parser.add_argument(
        "--dir", default=SERVE_DEFAULT_DIR,
        help="directory to store maps in")
    serve_parser.add_argument("--host", default=SERVE_DEFAULT_HOST)
    serve_parser.add_argument("--port", type=int, default=SERVE_DEFAULT_PORT)
    serve_parser.set_defaults(func=cmd_serve)

    status_parser = subparsers.add_parser("status", help="show map summary")
    status_parser.set_defaults(func=cmd_status)

    mcp_parser = subparsers.add_parser(
        "mcp", help="run stdio MCP server for coding agents (zero deps)")
    mcp_parser.add_argument(
        "--root", default=None,
        help="repository root path (default: current directory)")
    mcp_parser.set_defaults(func=cmd_mcp)

    args = parser.parse_args(argv)
    return args.func(args)
