
import os

import pytest

from rippletest.cli.output import (
    print_error,
    print_info,
    print_note,
    print_warning,
    validate_repo_output_path,
    write_markdown_report,
)


# info 写 stdout,note/warning/error 写 stderr 且带规范前缀。
def test_canonical_message_prefixes_and_streams(capsys):
    print_info("recorded 1 tests")
    print_note("using recorded ref")
    print_warning("stale map")
    print_error("no map found")
    captured = capsys.readouterr()
    assert captured.out == "[ripple] recorded 1 tests\n"
    assert captured.err.splitlines() == [
        "[ripple] note: using recorded ref",
        "[ripple] warning: stale map",
        "[ripple] error: no map found",
    ]


# 默认追加、append=False 覆盖;写入失败只打印 error 不抛异常。
def test_write_markdown_report_appends_overwrites_and_reports_oserror(
        tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    dest = tmp_path / "summary.md"
    write_markdown_report(str(dest), "first\n")
    write_markdown_report(str(dest), "second\n")
    assert dest.read_text(encoding="utf-8") == "first\nsecond\n"
    write_markdown_report(str(dest), "fresh\n", append=False)
    assert dest.read_text(encoding="utf-8") == "fresh\n"

    bad = tmp_path / "directory"
    bad.mkdir()
    write_markdown_report(str(bad), "x\n")
    err = capsys.readouterr().err
    assert err.startswith(f"[ripple] error: could not write report to {bad}: ")


# 允许 .ripple/ 下、仓库外和 stdout '-',拒绝仓库内其它路径(含 .. 回绕)。
def test_validate_repo_output_path_allows_ripple_dir_and_outside(tmp_path):
    root = tmp_path / "repo"
    (root / ".ripple").mkdir(parents=True)
    validate_repo_output_path(str(root), str(root / ".ripple/probe.json"),
                              label="probe --out")
    validate_repo_output_path(str(root), str(tmp_path / "probe.json"),
                              label="probe --out")
    validate_repo_output_path(str(root), "-", label="probe --report")
    with pytest.raises(ValueError, match="inside the repository"):
        validate_repo_output_path(str(root), str(root / "probe.json"),
                                  label="probe --out")
    with pytest.raises(ValueError, match="inside the repository"):
        validate_repo_output_path(
            str(root), os.path.join(str(root), ".ripple", "..", "probe.json"),
            label="probe --out")


def test_parser_defaults_match_config_models():
    import argparse

    from rippletest.cli.parsers import add_probe_arguments, add_triage_arguments
    from rippletest.probe.budget import ProbeBudget
    from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG

    probe = argparse.ArgumentParser()
    add_probe_arguments(probe)
    probe_ns = probe.parse_args([])
    budget = ProbeBudget()
    for field in (
        "operator_tier", "max_mutants", "max_tests_per_mutant",
        "per_mutant_timeout", "time_budget", "workers", "confirm_kills",
    ):
        assert getattr(probe_ns, field) == getattr(budget, field)

    triage = argparse.ArgumentParser()
    add_triage_arguments(triage)
    triage_ns = triage.parse_args([])
    assert triage_ns.include_untested_branches is False
    assert triage_ns.include_untested_functions is False
    for field in (
        "max_items", "max_steps", "max_gate_repairs", "max_probes",
        "max_tokens", "patches_dir", "triage_workers",
    ):
        assert getattr(triage_ns, field) == getattr(
            DEFAULT_TRIAGE_CONFIG, field)
    triage_ns = triage.parse_args([
        "--include-untested-branches", "--include-untested-functions"])
    assert triage_ns.include_untested_branches is True
    assert triage_ns.include_untested_functions is True


def test_cmd_probe_maps_sandbox_import_leak(monkeypatch, capsys):
    import argparse

    from rippletest.cli.commands import probe as probe_cmd
    from rippletest.runtime.sandbox import (
        EXIT_SANDBOX_IMPORT_LEAK,
        SandboxImportLeakError,
    )

    def raise_leak(*args, **kwargs):
        raise SandboxImportLeakError("sandbox import leak")

    monkeypatch.setattr(probe_cmd, "execute_probe", raise_leak)
    args = argparse.Namespace(
        path=None, since=None, source=None, remote=None,
        out=".ripple/probe.json", report=None,
        operator_tier="core", max_mutants=50,
        max_tests_per_mutant=40, per_mutant_timeout=10.0,
        time_budget=90.0, workers=1, confirm_kills=False,
        allow_stale=False, fail_on_survivor=False,
    )
    assert probe_cmd.cmd_probe(args) == EXIT_SANDBOX_IMPORT_LEAK
    assert "sandbox import leak" in capsys.readouterr().err


def test_parser_defaults_warn_on_unknown_and_invalid_config(capsys):
    import argparse

    from rippletest.cli.config import (
        apply_parser_defaults,
        warn_unknown_config_keys,
    )

    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-stale", action="store_true")
    warn_unknown_config_keys({"typo_key": 1})
    apply_parser_defaults(
        parser, {"allow_stale": "true"}, ("allow_stale",))
    assert parser.parse_args([]).allow_stale is False
    err = capsys.readouterr().err
    assert "unknown key 'typo_key'" in err
    assert "invalid boolean" in err


def test_parser_defaults_validate_bool_config():
    import argparse

    from rippletest.cli.config import apply_parser_defaults

    parser = argparse.ArgumentParser()
    parser.add_argument("--allow-stale", action="store_true")
    apply_parser_defaults(
        parser, {"allow_stale": False}, ("allow_stale",))
    assert parser.parse_args([]).allow_stale is False
    apply_parser_defaults(
        parser, {"allow_stale": True}, ("allow_stale",))
    assert parser.parse_args([]).allow_stale is True
    invalid = argparse.ArgumentParser()
    invalid.add_argument("--allow-stale", action="store_true")
    apply_parser_defaults(
        invalid, {"allow_stale": "true"}, ("allow_stale",))
    assert invalid.parse_args([]).allow_stale is False

# --report/--summary-md 与 --workers/--jobs 作为别名映射到同一 dest。
def test_eval_manifest_options_accept_canonical_and_legacy_flags():
    import argparse

    from rippletest.cli.parsers import add_eval_subparser

    parser = argparse.ArgumentParser()
    noop = lambda args: 0  # noqa: E731
    add_eval_subparser(
        parser, replay=noop, ablation=noop, poison=noop,
        score_ablation=noop, discover=noop)

    canonical = parser.parse_args([
        "replay", "--manifest", "m.jsonl", "--out", "o.jsonl",
        "--report", "r.md", "--workers", "3"])
    legacy = parser.parse_args([
        "replay", "--manifest", "m.jsonl", "--out", "o.jsonl",
        "--summary-md", "r.md", "--jobs", "3"])
    assert canonical.report == legacy.report == "r.md"
    assert canonical.workers == legacy.workers == 3
