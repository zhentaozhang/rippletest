#!/usr/bin/env python3
"""Generate deterministic synthetic selection/probe rule cases.

Creates small git repositories with fixed commit dates under
``bench/corpus/generated/rule_repos`` and writes canonical JSONL manifests
under ``bench/corpus/cases``.  No network access or external repositories
are required.
"""

import argparse
import json
import os
import shutil
import subprocess
from typing import Any

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(os.path.dirname(HERE))
DEFAULT_REPOS_DIR = os.path.join(HERE, "generated", "rule_repos")
DEFAULT_SELECTION = os.path.join(HERE, "cases", "rule_manifest.jsonl")
DEFAULT_REPLAY = os.path.join(HERE, "cases", "replay_synthetic.jsonl")

_FIXED_DATE = "2020-01-01T00:00:00+0000"


# 固定作者、提交者、日期和时区运行 git,确保合成仓库提交哈希可复现;
# 非零退出码直接抛出带 stderr 的 RuntimeError。
def _run(repo: str, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_DATE=_FIXED_DATE,
               GIT_COMMITTER_DATE=_FIXED_DATE,
               GIT_AUTHOR_NAME="Ripple Bench",
               GIT_AUTHOR_EMAIL="bench@example.invalid",
               GIT_COMMITTER_NAME="Ripple Bench",
               GIT_COMMITTER_EMAIL="bench@example.invalid")
    proc = subprocess.run(
        ["git", "-C", repo, *args],
        capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _write_files(repo: str, files: dict[str, str]) -> None:
    for rel, text in files.items():
        path = os.path.join(repo, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)


# 重建目标目录并从空的 base 文件集提交一次,再删除已移除文件、写入 head
# 文件并可空提交生成 head,返回 (base_sha, head_sha)。
def _create_repo(
    root: str,
    base_files: dict[str, str],
    head_files: dict[str, str],
    *,
    message: str,
) -> tuple[str, str]:
    if os.path.exists(root):
        shutil.rmtree(root)
    os.makedirs(root)
    _run(root, "init", "-q", "-b", "main")
    _write_files(root, base_files)
    _run(root, "add", "-A")
    _run(root, "commit", "-qm", f"base: {message}")
    base = _run(root, "rev-parse", "HEAD")
    for rel in sorted(set(base_files) - set(head_files)):
        path = os.path.join(root, *rel.split("/"))
        if os.path.exists(path):
            os.remove(path)
    _write_files(root, head_files)
    _run(root, "add", "-A")
    _run(root, "commit", "-qm", f"head: {message}", "--allow-empty")
    head = _run(root, "rev-parse", "HEAD")
    return base, head


def _repo_case(
    case_id: str,
    repo: str,
    base: str,
    head: str,
    *,
    rule: str,
    category: str | None = None,
    origin: str = "synthetic",
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "repo": repo,
        "base": base,
        "head": head,
        "category": category or rule,
        "rule": rule,
        "origin": origin,
        "pytest_args": ["-q"],
        "timeout": 120,
    }


def _rule_specs() -> list[dict[str, Any]]:
    return [
        {
            "rule": "module_level",
            "base": {
                "calc.py": "FACTOR = 2\n\n\ndef scale(x):\n    return x * FACTOR\n",
                "test_calc.py": (
                    "from calc import scale\n\n\n"
                    "def test_scale():\n    assert scale(3) == 6\n"),
            },
            "head": {
                "calc.py": "FACTOR = 3\n\n\ndef scale(x):\n    return x * FACTOR\n",
                "test_calc.py": (
                    "from calc import scale\n\n\n"
                    "def test_scale():\n    assert scale(3) == 6\n"),
            },
        },
        {
            "rule": "signature_change",
            "base": {
                "greet.py": (
                    "def greet(name, prefix=\"Hi\"):\n"
                    "    return f\"{prefix} {name}\"\n"),
                "test_greet.py": (
                    "from greet import greet\n\n\n"
                    "def test_greet():\n    assert greet(\"Ada\") == \"Hi Ada\"\n"),
            },
            "head": {
                "greet.py": (
                    "def greet(name, prefix=\"Hello\"):\n"
                    "    return f\"{prefix} {name}\"\n"),
                "test_greet.py": (
                    "from greet import greet\n\n\n"
                    "def test_greet():\n    assert greet(\"Ada\") == \"Hi Ada\"\n"),
            },
        },
        {
            "rule": "data_dependency",
            "base": {
                "config.json": "{\"value\": 1}\n",
                "loader.py": (
                    "import json\n\n\n"
                    "def load_value():\n"
                    "    with open(\"config.json\", encoding=\"utf-8\") as handle:\n"
                    "        return json.load(handle)[\"value\"]\n"),
                "test_loader.py": (
                    "from loader import load_value\n\n\n"
                    "def test_value():\n    assert load_value() == 1\n"),
            },
            "head": {
                "config.json": "{\"value\": 2}\n",
                "loader.py": (
                    "import json\n\n\n"
                    "def load_value():\n"
                    "    with open(\"config.json\", encoding=\"utf-8\") as handle:\n"
                    "        return json.load(handle)[\"value\"]\n"),
                "test_loader.py": (
                    "from loader import load_value\n\n\n"
                    "def test_value():\n    assert load_value() == 1\n"),
            },
        },
        {
            "rule": "pytest_config",
            "base": {
                "pytest.ini": "[pytest]\naddopts = -q\n",
                "test_warn.py": (
                    "import warnings\n\n\n"
                    "def test_deprecated():\n"
                    "    warnings.warn(\"old\", DeprecationWarning)\n"),
            },
            "head": {
                "pytest.ini": "[pytest]\naddopts = -q -W error::DeprecationWarning\n",
                "test_warn.py": (
                    "import warnings\n\n\n"
                    "def test_deprecated():\n"
                    "    warnings.warn(\"old\", DeprecationWarning)\n"),
            },
        },
        {
            "rule": "dynamic_reflection",
            "base": {
                "dyn.py": (
                    "class Handler:\n"
                    "    def run(self):\n"
                    "        return 1\n\n\n"
                    "def call(handler, name):\n"
                    "    return getattr(handler, name)()\n\n\n"
                    "def other():\n"
                    "    return 10\n"),
                "test_dyn.py": (
                    "from dyn import Handler, call, other\n\n\n"
                    "def test_call():\n"
                    "    assert call(Handler(), \"run\") == 1\n\n\n"
                    "def test_other():\n"
                    "    assert other() == 10\n"),
            },
            "head": {
                "dyn.py": (
                    "class Handler:\n"
                    "    def run(self):\n"
                    "        return 1\n\n\n"
                    "def call(handler, name):\n"
                    "    return getattr(handler, name)() + 1\n\n\n"
                    "def other():\n"
                    "    return 10\n"),
                "test_dyn.py": (
                    "from dyn import Handler, call, other\n\n\n"
                    "def test_call():\n"
                    "    assert call(Handler(), \"run\") == 1\n\n\n"
                    "def test_other():\n"
                    "    assert other() == 10\n"),
            },
        },
        {
            "rule": "conftest_change",
            "base": {
                "conftest.py": (
                    "import pytest\n\n\n@pytest.fixture\n"
                    "def value():\n    return 1\n"),
                "test_value.py": (
                    "def test_value(value):\n    assert value == 1\n"),
            },
            "head": {
                "conftest.py": (
                    "import pytest\n\n\n@pytest.fixture\n"
                    "def value():\n    return 2\n"),
                "test_value.py": (
                    "def test_value(value):\n    assert value == 1\n"),
            },
        },
        {
            "rule": "deleted_module",
            "base": {
                "helper.py": "def answer():\n    return 42\n",
                "test_lazy.py": (
                    "def test_lazy_import():\n"
                    "    from helper import answer\n"
                    "    assert answer() == 42\n"),
            },
            "head": {
                "test_lazy.py": (
                    "def test_lazy_import():\n"
                    "    from helper import answer\n"
                    "    assert answer() == 42\n"),
            },
        },
        {
            "rule": "collection_error",
            "base": {
                "test_ok.py": "def test_ok():\n    assert True\n",
            },
            "head": {
                "test_ok.py": "def test_ok():\n    assert True\n",
                "test_broken.py": "def test_broken(:\n    pass\n",
            },
        },
        {
            "rule": "new_test",
            "base": {
                "test_ok.py": "def test_ok():\n    assert True\n",
            },
            "head": {
                "test_ok.py": "def test_ok():\n    assert True\n",
                "test_new.py": "def test_new():\n    assert False\n",
            },
        },
    ]


# 生成弱测试合成仓库:函数覆盖多个算术运算符,测试只调用不校验结果,
# 供 probe/replay 基准暴露 survived mutant。
def _weak_probe_specs() -> list[dict[str, Any]]:
    specs = []
    ops = ("+", "-", "*", "//", "%", "-", "+", "*")
    for idx in range(1, 6):
        funcs_base = []
        funcs_head = []
        imports = []
        tests = []
        for pos, op in enumerate(ops):
            name = f"fn_{idx}_{pos}"
            funcs_base.append(
                f"def {name}(a, b):\n    return a {op} b\n")
            funcs_head.append(
                f"def {name}(a, b):\n    result = a {op} b\n    return result\n")
            imports.append(name)
            tests.append(
                f"def test_{name}_smoke():\n    {name}(6, 3)\n")
        base = {
            "calc.py": "\n\n".join(funcs_base),
            "test_calc.py": (
                "from calc import " + ", ".join(imports) + "\n\n\n"
                + "\n\n".join(tests)),
        }
        head = {
            "calc.py": "\n\n".join(funcs_head),
            "test_calc.py": base["test_calc.py"],
        }
        specs.append({
            "rule": "probe_weak_tests",
            "category": "synthetic_weak_tests",
            "base": base,
            "head": head,
            "case_id": f"weak-probe-{idx}",
        })
    return specs


# 为每个 rule spec 创建确定性小仓库并生成 selection/replay manifest;
# 仓库路径写成相对 manifest 目录,replay 行额外写入固定 probe 预算。
def generate(
    repos_dir: str,
    selection_out: str,
    replay_out: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    os.makedirs(repos_dir, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(selection_out)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(replay_out)), exist_ok=True)

    selection_rows: list[dict[str, Any]] = []
    for spec in _rule_specs():
        rule = spec["rule"]
        repo_root = os.path.join(repos_dir, rule)
        base, head = _create_repo(
            repo_root, spec["base"], spec["head"], message=rule)
        repo_rel = os.path.relpath(repo_root, os.path.dirname(
            os.path.abspath(selection_out))).replace(os.sep, "/")
        selection_rows.append(_repo_case(
            f"rule-{rule}", repo_rel, base, head,
            rule=rule, category=rule))

    replay_rows: list[dict[str, Any]] = []
    for spec in _weak_probe_specs():
        case_id = spec["case_id"]
        repo_root = os.path.join(repos_dir, case_id)
        base, head = _create_repo(
            repo_root, spec["base"], spec["head"], message=case_id)
        repo_rel = os.path.relpath(repo_root, os.path.dirname(
            os.path.abspath(replay_out))).replace(os.sep, "/")
        row = _repo_case(
            case_id, repo_rel, base, head,
            rule=spec["rule"], category=spec["category"])
        row.update({
            "max_mutants": 20,
            "max_tests_per_mutant": 5,
            "per_mutant_timeout": 10,
            "time_budget": 60,
            "workers": 1,
        })
        replay_rows.append(row)

    with open(selection_out, "w", encoding="utf-8") as handle:
        for row in selection_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    with open(replay_out, "w", encoding="utf-8") as handle:
        for row in replay_rows:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    return selection_rows, replay_rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repos-dir", default=DEFAULT_REPOS_DIR)
    parser.add_argument("--selection-manifest", default=DEFAULT_SELECTION)
    parser.add_argument("--replay-manifest", default=DEFAULT_REPLAY)
    args = parser.parse_args(argv)
    selection, replay = generate(
        args.repos_dir, args.selection_manifest, args.replay_manifest)
    print(f"[rules] wrote {len(selection)} selection cases -> "
          f"{args.selection_manifest}")
    print(f"[rules] wrote {len(replay)} synthetic probe/replay cases -> "
          f"{args.replay_manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
