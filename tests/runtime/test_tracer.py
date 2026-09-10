from types import SimpleNamespace


# active_fixture_defs 对尚未加载的 fixture 不应触发 request lookup,
# 避免查询失败或产生额外副作用。
def test_active_fixture_defs_ignores_lookup_failures():
    from rippletest.runtime.tracer import _FixtureDependencyGraph

    class Request:
        def __init__(self):
            self._fixture_defs = {}
            self.lookup_calls = 0

        def _get_active_fixturedef(self, name):
            self.lookup_calls += 1
            raise AssertionError(f"fixture lookup failed: {name}")

    request = Request()
    item = SimpleNamespace(
        _request=request,
        fixturenames=["tmp_path"],
        _fixtureinfo=None,
    )
    assert list(_FixtureDependencyGraph.active_fixture_defs(item)) == []
    assert request.lookup_calls == 0
