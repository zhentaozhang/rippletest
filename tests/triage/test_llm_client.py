import sys
from typing import ClassVar


# LLM 文本 JSON 可能裸输出、包 ```json 代码块或夹在说明文字中,均需抽取。
def test_extract_json_object_handles_markdown_fences():
    from rippletest.triage.agent.llm import extract_json_object
    assert extract_json_object('{"a": 1}') == {"a": 1}
    assert extract_json_object('```json\n{"a": {"b": 2}}\n```') == {
        "a": {"b": 2}}
    assert extract_json_object(
        'prefix ```\n{"verdict": "unknown"}\n``` suffix') == {
        "verdict": "unknown"}
    assert extract_json_object("noise {broken} then {\"x\": 3}") == {
        "x": 3}
    assert extract_json_object("```json\n[1,2]\n```") is None
    assert extract_json_object(
        '{"other": 1} then {"verdict": "unknown"}') == {
            "verdict": "unknown"}


# OpenAI 兼容请求需透传 seed 与 max_tokens,并记录返回 usage。
def test_openai_client_sends_seed_and_max_tokens(monkeypatch):
    import types

    from rippletest.triage.agent.llm import OpenAICompatibleClient
    captured = []

    class FakeResponse:
        status_code = 200
        headers: ClassVar[dict] = {}
        text = ""
        def raise_for_status(self): pass
        def json(self):
            return {"choices": [{"message": {"content": "ok"}}],
                    "usage": {
                        "prompt_tokens": 1, "completion_tokens": 2,
                        "prompt_tokens_details": {"cached_tokens": 7},
                    }}

    class FakeClient:
        def __init__(self, timeout=None): pass
        def close(self): pass
        def post(self, url, headers=None, json=None):
            captured.append(json)
            return FakeResponse()

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = FakeClient
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "m", seed=7)
    resp = client.complete(
        [{"role": "user", "content": "x"}], [], max_tokens=123)
    assert captured[-1]["seed"] == 7
    assert captured[-1]["max_tokens"] == 123
    assert resp.cached_tokens == 7


# 无工具时请求不发送空 tools 数组;未配置 sampling temperature 时省略该字段。
def test_openai_client_omits_empty_tools_and_optional_temperature(
        monkeypatch):
    import types

    from rippletest.triage.agent.llm import OpenAICompatibleClient, client_from_env
    captured = []

    class FakeResponse:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2}}

    class FakeClient:
        def __init__(self, timeout=None): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, headers=None, json=None):
            captured.append(json)
            return FakeResponse()

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = FakeClient
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "m", temperature=None)
    client.complete([{"role": "user", "content": "x"}], [])
    assert "tools" not in captured[-1]
    assert "temperature" not in captured[-1]
    too = [{"type": "function", "function": {"name": "x"}}]
    warm = OpenAICompatibleClient(
        "k", "http://local/v1", "m", temperature=0.0)
    warm.complete([{"role": "user", "content": "x"}], too)
    assert captured[-1]["tools"] == too
    assert captured[-1]["temperature"] == 0.0

    monkeypatch.setenv("RIPPLE_LLM_API_KEY", "k")
    monkeypatch.setenv("RIPPLE_LLM_TEMPERATURE", "none")
    assert client_from_env().temperature is None
    monkeypatch.setenv("RIPPLE_LLM_TEMPERATURE", "")
    assert client_from_env().temperature is None
    monkeypatch.setenv("RIPPLE_LLM_TIMEOUT", "not-a-number")
    monkeypatch.setenv("RIPPLE_LLM_TEMPERATURE", "not-a-number")
    fallback = client_from_env()
    assert fallback.timeout == 60.0
    assert fallback.temperature == 0.0
    monkeypatch.delenv("RIPPLE_LLM_TEMPERATURE", raising=False)
    assert client_from_env().temperature == 0.0


# reasoning 模型使用 max_completion_tokens 等专属 payload 约束,不能按普通模型发送。
def test_openai_client_uses_reasoning_model_payload(monkeypatch):
    import types

    from rippletest.triage.agent.llm import OpenAICompatibleClient
    captured = []

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }

    class FakeClient:
        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            captured.append(json)
            return FakeResponse()

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = FakeClient
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "o3-mini", max_completion_tokens=2048)
    client.complete(
        [{"role": "user", "content": "x"}], [], max_tokens=123)
    assert captured[-1]["max_completion_tokens"] == 123
    assert "max_tokens" not in captured[-1]
    assert "temperature" not in captured[-1]


# 429/5xx 按指数退避重试,4xx 非限流错误不盲目重试并返回错误。
def test_llm_client_retry_policy(monkeypatch):
    import types

    from rippletest.triage.agent import llm as llm_mod
    from rippletest.triage.agent.llm import OpenAICompatibleClient
    monkeypatch.setattr(llm_mod.time, "sleep", lambda *_: None)
    calls = []

    class Resp:
        def __init__(self, status):
            self.status_code = status

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return {"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 2}}

    class Client:
        statuses: ClassVar[list[int]] = []

        def __init__(self, timeout=None):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            calls.append(1)
            return Resp(Client.statuses.pop(0))

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = Client
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "m", max_retries=2)
    Client.statuses = [401]
    try:
        client.complete([{"role": "user", "content": "x"}], [])
    except RuntimeError as exc:
        assert "HTTP 401" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")
    assert len(calls) == 1
    calls.clear()
    Client.statuses = [500, 200]
    response = client.complete([{"role": "user", "content": "x"}], [])
    assert response.content == "ok"
    assert len(calls) == 2


# Retry-After 支持秒数与 HTTP-date 两种格式,解析结果驱动 sleep 等待时长。
def test_llm_client_honors_retry_after_header(monkeypatch):
    import types
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    from rippletest.triage.agent import llm as llm_mod
    from rippletest.triage.agent.llm import (
        OpenAICompatibleClient,
        _parse_retry_after,
    )

    future = datetime.now(timezone.utc) + timedelta(hours=1)
    parsed = _parse_retry_after(format_datetime(future, usegmt=True))
    assert 3500 <= parsed <= 3600
    assert _parse_retry_after("2.5") == 2.5
    assert _parse_retry_after("not-a-date") == 0.0

    sleeps = []
    monkeypatch.setattr(
        llm_mod.time, "sleep", lambda seconds: sleeps.append(seconds))

    class Resp:
        def __init__(self, status, headers=None):
            self.status_code = status
            self.headers = headers or {}

        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }

    responses = [Resp(429, {"Retry-After": "3"}), Resp(200)]

    class Client:
        def __init__(self, timeout=None):
            pass

        def post(self, url, headers=None, json=None):
            return responses.pop(0)

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = Client
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "m", max_retries=2)
    response = client.complete([{"role": "user", "content": "x"}], [])
    assert response.content == "ok"
    assert len(sleeps) == 1
    assert 3.0 <= sleeps[0] <= 3.5


# 多个 JSON 片段存在时优先取包含 test_function_code 的决策对象。
def test_extract_json_object_prefers_test_function_code():
    from rippletest.triage.agent.llm import extract_json_object
    text = (
        'Example input {"x": 1} then '
        '{"test_function_code": "def test_a():\\n    assert True\\n"}'
    )
    assert extract_json_object(text) == {
        "test_function_code": "def test_a():\n    assert True\n",
    }


# 服务端报 Unknown parameter: seed 时移除 seed 重试;
# 同时根据模型名正确识别 DeepSeek reasoner 负载。
def test_openai_client_drops_unsupported_seed_and_detects_deepseek_reasoner(
    monkeypatch,
):
    import types

    from rippletest.triage.agent.llm import OpenAICompatibleClient
    captured = []

    class Resp400:
        status_code = 400
        headers: ClassVar[dict] = {}
        text = '{"error": {"message": "Unknown parameter: seed"}}'
        def raise_for_status(self): pass
        def json(self): return {}

    class Resp200:
        status_code = 200
        headers: ClassVar[dict] = {}
        text = ""
        def raise_for_status(self): pass
        def json(self):
            return {
                "choices": [{
                    "message": {"content": "ok"},
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 3},
            }

    class FakeClient:
        def __init__(self, timeout=None): pass
        def close(self): pass
        def post(self, url, headers=None, json=None):
            captured.append(dict(json or {}))
            if "seed" in (json or {}):
                return Resp400()
            return Resp200()

    fake_httpx = types.ModuleType("httpx")
    fake_httpx.Client = FakeClient
    monkeypatch.setitem(sys.modules, "httpx", fake_httpx)
    client = OpenAICompatibleClient(
        "k", "http://local/v1", "deepseek/deepseek-reasoner", seed=42)
    resp1 = client.complete(
        [{"role": "user", "content": "x"}], [], max_tokens=200)
    resp2 = client.complete(
        [{"role": "user", "content": "y"}], [], max_tokens=200)
    assert resp1.finish_reason == "length"
    assert resp2.content == "ok"
    assert len(captured) == 3
    assert "seed" in captured[0]
    assert "seed" not in captured[1]
    assert "seed" not in captured[2]
    assert "temperature" not in captured[1]
    assert captured[1]["max_completion_tokens"] == 200
