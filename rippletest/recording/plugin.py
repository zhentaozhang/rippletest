import glob
import os

import coverage
import pytest

from rippletest.runtime.tracer import CoverageTracer, split_contexts

_WORKER_PAYLOAD_KEY = "ripple_record"


class _CoveragePluginBase(CoverageTracer):
    def __init__(self, root: str, data_file: str, source: str, suffix: bool):
        import rippletest

        package_glob = os.path.join(os.path.dirname(rippletest.__file__), "*")
        super().__init__(
            root, data_file, source, suffix, omit=[package_glob])


class _WorkerRecorder(_CoveragePluginBase):
    def __init__(self, config, root: str, data_file: str, source: str):
        super().__init__(root, data_file, source, suffix=True)
        self.config = config

    def pytest_sessionfinish(self, session, exitstatus):
        self._stop()
        self.config.workeroutput.update(self.worker_payload())


def worker_configure(config: pytest.Config) -> None:
    settings = getattr(config, "workerinput", {}).get(_WORKER_PAYLOAD_KEY)
    if not settings:
        return
    manager = config.pluginmanager
    if manager.has_plugin("ripple-worker-recorder"):
        return
    manager.register(
        _WorkerRecorder(config, **settings), "ripple-worker-recorder")


class RecordPlugin(_CoveragePluginBase):
    # 启动前清理 data_file 及同前缀遗留 coverage 文件，避免上次运行数据混入本次录制。
    def __init__(self, root: str, data_file: str, source: str):
        leftovers = [data_file, *glob.glob(glob.escape(data_file) + ".*")]
        for path in leftovers:
            try:
                os.remove(path)
            except OSError:
                pass
        super().__init__(root, data_file, source, suffix=False)
        self.data_file = data_file
        self.source = source
        self.workers = 0
        self.result: dict[str, dict[str, set[int]]] = {}
        self.outside: dict[str, set[int]] = {}

    def pytest_sessionstart(self, session):
        if not session.config.pluginmanager.has_plugin("dsession"):
            return
        # xdist 控制器本身不执行测试;停掉本地追踪,等 worker 汇报后由
        # pytest_sessionfinish 合并数据。
        self._tracing = False
        self.cov.set_option("run:disable_warnings", ["no-data-collected"])
        self.cov.stop()

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node):
        # 把录制参数随 workerinput 下发给每个 xdist worker。
        node.workerinput[_WORKER_PAYLOAD_KEY] = {
            "root": self.root,
            "data_file": self.data_file,
            "source": self.source,
        }

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node, error):
        # worker 可能崩溃或未加载 recorder;缺少 ripple_reads 时跳过,
        # 它未上报的测试之后会因不在 map 中而按新测试处理。
        output = getattr(node, "workeroutput", None) or {}
        if "ripple_reads" not in output:
            return
        self.workers += 1
        self.merge_worker_payload(output)

    @pytest.hookimpl(trylast=True)
    def pytest_sessionfinish(self, session, exitstatus):
        # trylast 确保 xdist 已收到全部 worker 结果;控制器从磁盘合并各 worker
        # 写出的 coverage 数据文件,非 xdist 场景直接读取当前内存数据。
        if self._tracing:
            self._stop(save=False)
            dataset = self.cov.get_data()
        else:
            combiner = coverage.Coverage(
                data_file=self.data_file, config_file=False)
            combiner.set_option(
                "run:disable_warnings", ["no-data-collected"])
            combiner.combine(strict=False)
            dataset = combiner.get_data()
        tests, outside, fixtures = split_contexts(dataset, self.root)
        self.merge_fixture_attribution(tests, fixtures)
        self.result = tests
        self.outside = outside
