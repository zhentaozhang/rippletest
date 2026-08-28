import os
import subprocess
import sys


# 确保非 sysmon coverage core;验证同一源码行被多个 context 调用时,
# coverage 数据保留全部调用方上下文。
def test_recorder_records_all_contexts_per_shared_line(tmp_path):
    import coverage


    assert os.environ.get("COVERAGE_CORE") != "sysmon"

    (tmp_path / "shared_mod.py").write_text(
        "def helper(x):\n    return x + 1\n", encoding="utf-8")
    sys.path.insert(0, str(tmp_path))
    try:
        cov = coverage.Coverage(data_file=str(tmp_path / "c.db"),
                                source=["shared_mod"], config_file=False)
        cov.erase()
        cov.start()
        import shared_mod
        cov.switch_context("t1")
        shared_mod.helper(1)
        cov.switch_context("t2")
        shared_mod.helper(2)
        cov.switch_context("")
        cov.stop()
        cov.save()
        data = cov.get_data()
        fp = next(iter(data.measured_files()))
        ctxs = set(data.contexts_by_lineno(fp).get(2, []))
        assert {"t1", "t2"} <= ctxs, f"shared line dropped a caller: {ctxs}"
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("shared_mod", None)


# tracer 关注的 pytest 配置文件集合必须与 pytestcfg 同步,避免新增配置文件漏追踪。
def test_tracer_config_names_match_pytestcfg():
    from rippletest.core import pytestcfg
    from rippletest.runtime import tracer

    assert tracer._PYTEST_CONFIG_NAMES == set(pytestcfg.CONFIG_FILES)


# 即使外部环境设置 sysmon,tracer 导入时也强制回退 ctrace,
# 确保多上下文记录可用。
def test_tracer_forces_ctrace_over_existing_environment():
    env = dict(os.environ, COVERAGE_CORE="sysmon")
    proc = subprocess.run(
        [sys.executable, "-c",
         ("import os; from rippletest.runtime import tracer; "
          "print(os.environ['COVERAGE_CORE'])")],
        env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.strip() == "ctrace"
