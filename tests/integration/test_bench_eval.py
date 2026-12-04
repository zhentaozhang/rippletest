import json
import os
import sys

import pytest

from tests.helpers import commit, git, write

# 通过子进程运行 bench/selection 与 bench/probe 脚本,验证完整 CLI/报告链路;
# 涉及真实 git 与 pytest 子进程,标记 slow。
pytestmark = pytest.mark.slow

BENCH_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SELECTION_SCRIPT = os.path.join(
    BENCH_ROOT, "bench", "selection", "run_selection_eval.py")
PROBE_SCRIPT = os.path.join(
    BENCH_ROOT, "bench", "probe", "run_probe_eval.py")


# 构造 base->head 故意破坏 add 的基准仓库,让 selection 指标有可测的失败测试。
def _bench_repo(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n\n"
            "def sub(a, b):\n"
            "    return a - b\n"
        ),
        "test_calc.py": (
            "from calc import add, sub\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n\n"
            "def test_sub():\n"
            "    assert sub(3, 1) == 2\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a - b\n\n"
            "def sub(a, b):\n"
            "    return a - b\n"
        ),
    })
    head = commit(root, "break add")
    return root, base, head


# 用当前解释器从仓库根运行 bench 脚本,隔离 sys.path 并收集 UTF-8 输出。
def _run_script(script, *args):
    import subprocess
    import sys

    return subprocess.run(
        [sys.executable, script, *args],
        cwd=BENCH_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


# selection runner 需正确选中失败测试并产出对比指标、Markdown 报告与摘要 JSON;
# --resume 复用已有输出而不重复追加行。
def test_selection_benchmark_runner_reports_failures_and_metrics(tmp_path):
    root, base, head = _bench_repo(tmp_path)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "case_id": "case-1",
        "repo": root,
        "base": base,
        "head": head,
        "category": "function",
    }) + "\n", encoding="utf-8")
    out = tmp_path / "out.jsonl"
    report = tmp_path / "report.md"
    summary_path = tmp_path / "summary.json"
    proc = _run_script(
        SELECTION_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--report", str(report),
        "--summary-json", str(summary_path),
        "--jobs", "1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    rows = [json.loads(line) for line in out.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "ok"
    assert row["failed_all"] == ["test_calc.py::test_add"]
    assert row["missed"] == []
    assert row["selected"] == ["test_calc.py::test_add"]
    assert row["selected_ratio"] == 0.5
    assert row["full_sec"] > 0
    assert row["record_sec"] >= 0
    assert row["selection_sec"] >= 0
    assert row["end_to_end_sec"] >= row["selected_sec"]
    assert row["end_to_end_ratio"] > 0
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["missed_failures"] == 0
    assert summary["false_omission_rate"] == 0.0
    assert summary["end_to_end_ratio_p50"] > 0
    assert "Selection benchmark summary" in report.read_text(encoding="utf-8")

    proc_resume = _run_script(
        SELECTION_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--jobs", "1",
        "--resume",
    )
    assert proc_resume.returncode == 0, proc_resume.stdout + proc_resume.stderr
    rows_after = [json.loads(line) for line in out.read_text(
        encoding="utf-8").splitlines() if line.strip()]
    assert len(rows_after) == 1


# 无失败测试时分母为 0, false omission rate 应显示 n/a 而不是 0 或报错。
def test_selection_summary_reports_na_without_failing_tests():
    from bench.selection import run_selection_eval as selection_bench

    summary = selection_bench._summarize([{
        "case_id": "passing",
        "status": "ok",
        "category": "function",
        "selected_ratio": 0.25,
        "runtime_ratio": 0.5,
        "end_to_end_ratio": 0.75,
        "failed_all": [],
        "failed_selected": [],
        "collection_errors": [],
        "missed": [],
    }])
    assert summary["total_failed"] == 0
    assert summary["false_omission_rate"] is None
    report = selection_bench._render_report(summary)
    assert "false omission rate: n/a (0 failing tests)" in report
    assert summary["end_to_end_ratio_p50"] == 0.75


# 漏选失败按 case 与 per-test 双层统计,并按 category 分桶。
def test_selection_summary_counts_missed_failures():
    from bench.selection import run_selection_eval as selection_bench

    summary = selection_bench._summarize([{
        "case_id": "miss",
        "status": "missed_failures",
        "category": "dynamic",
        "selected_ratio": 0.25,
        "runtime_ratio": 0.5,
        "failed_all": ["test_a.py::test_a", "test_b.py::test_b"],
        "failed_selected": [],
        "collection_errors": [],
        "missed": ["test_a.py::test_a", "test_b.py::test_b"],
    }])
    assert summary["failed_cases"] == 1
    assert summary["missed_failure_cases"] == 1
    assert summary["missed_failures"] == 2
    assert summary["total_failed"] == 2
    assert summary["failed_tests"] == 2
    assert summary["false_omission_rate"] == 1.0
    bucket = summary["by_category"]["dynamic"]
    assert bucket["failed_cases"] == 1
    assert bucket["failed_tests"] == 2
    assert bucket["missed_failure_cases"] == 1
    assert bucket["missed_failures"] == 2


# 摘要汇总 break-even 运行次数、摊销比、规则与仓库维度分位数;
# 无回本收益时 break-even 与 Rule of Three 上界均输出 n/a。
def test_selection_summary_reports_break_even_rule_and_repo():
    from bench.selection import run_selection_eval as selection_bench

    summary = selection_bench._summarize([{
        "case_id": "calc-1",
        "repo": "/tmp/repos/calc",
        "rule": "function_body",
        "status": "ok",
        "category": "function",
        "selected_ratio": 0.5,
        "runtime_ratio": 0.4,
        "end_to_end_ratio": 2.0,
        "amortized_ratio_5": 1.1,
        "amortized_ratio_10": 0.9,
        "break_even_runs": 3,
        "record_sec": 1.0,
        "selected_sec": 0.4,
        "full_sec": 1.0,
        "failed_all": ["test_calc.py::test_a"],
        "failed_selected": ["test_calc.py::test_a"],
        "collection_errors": [],
        "missed": [],
    }])
    assert summary["break_even_runs_p50"] == 3.0
    assert summary["amortized_ratio_5_p50"] == 1.1
    assert summary["missed_upper_95"] == 3.0
    assert summary["by_rule"]["function_body"]["failed_tests"] == 1
    bucket = summary["by_repo"]["calc"]
    assert bucket["record_sec_p50"] == 1.0
    assert bucket["break_even_runs_p50"] == 3.0
    assert bucket["amortized_ratio_5_p50"] == 1.1

    no_payback = selection_bench._summarize([{
        "case_id": "tiny-1",
        "repo": "/tmp/repos/tiny",
        "rule": "module_level",
        "status": "ok",
        "category": "module_level",
        "selected_ratio": 1.0,
        "runtime_ratio": 1.05,
        "end_to_end_ratio": 2.5,
        "amortized_ratio_5": 1.3,
        "amortized_ratio_10": 1.2,
        "break_even_runs": None,
        "record_sec": 1.0,
        "selected_sec": 1.05,
        "full_sec": 1.0,
        "failed_all": [],
        "failed_selected": [],
        "collection_errors": [],
        "missed": [],
    }])
    assert no_payback["break_even_runs_p50"] is None
    assert no_payback["by_repo"]["tiny"]["break_even_runs_p50"] is None
    report = selection_bench._render_report(no_payback)
    assert "- break-even runs p50: n/a" in report
    assert "- 0-miss 95% upper bound (Rule of Three, per failed test): n/a" in report
    assert "| tiny | 1 | 0 | 0 | 1.0 | 1.05 | 1.0 | n/a | 1.3 |" in report


# 参数化 nodeid 含空格时需正确转义/传递,不能丢测试或拆分参数。
def test_selection_benchmark_runs_parameterized_nodeids_with_spaces(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": "def add(a, b):\n    return a + b\n",
        "test_calc.py": (
            "import pytest\n"
            "from calc import add\n\n"
            "@pytest.mark.parametrize('value', ['a b', 'c d'])\n"
            "def test_space(value):\n"
            "    assert add(len(value), 1) == len(value) + 1\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": "def add(a, b):\n    return b + a\n"})
    head = commit(root, "reorder add")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "case_id": "param-space",
        "repo": root,
        "base": base,
        "head": head,
        "category": "function",
    }) + "\n", encoding="utf-8")
    out = tmp_path / "out.jsonl"
    proc = _run_script(
        SELECTION_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--jobs", "1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "ok"
    assert row["selected_count"] == 2
    assert row["selected_returncode"] == 0
    assert any(" " in nodeid for nodeid in row["selected"])


# manifest 内嵌 patch 的合成场景:诊断字段需体现 changed/func_changes,
# module_files/escalated/trust_dynamic 且不改动仓库 base/head。
def test_selection_benchmark_patch_and_diagnostics(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
        ),
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    patch = tmp_path / "break.patch"
    patch.write_text(
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a + b\n"
        "+    return a - b\n",
        encoding="utf-8",
    )
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "case_id": "patched-failure",
        "repo": "repo",
        "base": base,
        "head": base,
        "category": "function",
        "origin": "synthetic",
        "patch": "break.patch",
        "python": sys.executable,
        "env": {"PYTHONHASHSEED": "0"},
    }) + "\n", encoding="utf-8")
    out = tmp_path / "out.jsonl"
    proc = _run_script(
        SELECTION_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--jobs", "1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "ok"
    assert row["failed_all"] == ["test_calc.py::test_add"]
    assert row["missed"] == []
    assert row["changed"]["calc.py"]["mod"] == [2]
    assert row["func_changes"] == {"calc.py": ["add"]}
    assert row["module_files"] == []
    assert row["escalated"] == {}
    assert row["trust_dynamic"] is False
    assert row["patch"].endswith("break.patch")


# probe runner 对 source_rel/pythonpath 子目录项目生成可复现 artifact,
# 输出 sha256 与持久化路径供后续核对。
def test_probe_benchmark_runner_runs_deterministic_probe(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "src/calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
        ),
        "test_calc.py": (
            "from calc import add\n\n"
            "def test_add():\n"
            "    assert add(1, 2) == 3\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"src/calc.py": "def add(a, b):\n    return b + a\n"})
    head = commit(root, "reorder")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "case_id": "probe-1",
        "repo": root,
        "base": base,
        "head": head,
        "category": "function",
        "source_rel": "src",
        "pythonpath": ["src"],
        "max_mutants": 2,
        "max_tests_per_mutant": 1,
        "per_mutant_timeout": 10.0,
        "time_budget": 30.0,
        "workers": 1,
    }) + "\n", encoding="utf-8")
    out = tmp_path / "probe_out.jsonl"
    report = tmp_path / "probe_report.md"
    artifacts = tmp_path / "artifacts"
    proc = _run_script(
        PROBE_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--report", str(report),
        "--artifacts-dir", str(artifacts),
        "--jobs", "1",
        "--timeout", "90",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "ok", row.get("error")
    assert row["summary"]["evaluated_mutants"] <= 2
    assert len(row["artifact_sha256"]) == 64
    assert os.path.isfile(row["artifact_path"])
    assert "Probe benchmark summary" in report.read_text(encoding="utf-8")


# 弱测试场景允许存活 mutant,oracle 抽样需记录 checked/missed 并在报告中展示。
def test_probe_benchmark_oracle_checks_survived_mutants(tmp_path):
    root = str(tmp_path / "repo")
    os.makedirs(root)
    write(root, {
        "calc.py": (
            "def add(a, b):\n"
            "    return a + b\n"
        ),
        "test_calc.py": (
            "from calc import add\n\n\n"
            "def test_add_smoke():\n"
            "    add(1, 2)\n"
        ),
    })
    git(root, "init", "-q")
    base = commit(root, "base")
    write(root, {"calc.py": (
        "def add(a, b):\n"
        "    result = a + b\n"
        "    return result\n"
    )})
    head = commit(root, "weak tested change")
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps({
        "case_id": "weak-1",
        "repo": root,
        "base": base,
        "head": head,
        "category": "synthetic_weak_tests",
        "max_mutants": 5,
        "max_tests_per_mutant": 2,
        "per_mutant_timeout": 10.0,
        "time_budget": 30.0,
        "workers": 1,
    }) + "\n", encoding="utf-8")
    out = tmp_path / "probe_out.jsonl"
    report = tmp_path / "probe_report.md"
    summary_path = tmp_path / "probe_summary.json"
    proc = _run_script(
        PROBE_SCRIPT,
        "--manifest", str(manifest),
        "--out", str(out),
        "--report", str(report),
        "--summary-json", str(summary_path),
        "--jobs", "1",
        "--timeout", "90",
        "--oracle-sample", "1",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    row = json.loads(out.read_text(encoding="utf-8").strip())
    assert row["status"] == "ok", row.get("error")
    assert row["summary"]["survived"] >= 1
    assert row["oracle_checked"] == 1
    assert row["oracle_missed"] == 0
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["oracle_checked"] == 1
    assert summary["oracle_missed"] == 0
    text = report.read_text(encoding="utf-8")
    assert "strict kill rate" in text
    assert "oracle checked/missed" in text
