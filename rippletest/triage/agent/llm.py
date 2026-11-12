import json
import os
import random
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

from rippletest.defaults import RippleError


class _FatalHTTPError(RippleError):
    pass


class _RetryableHTTPError(RippleError):
    def __init__(self, message: str, retry_after: float = 0.0) -> None:
        super().__init__(message)
        self.retry_after = max(0.0, float(retry_after))


# Retry-After 可能是秒数或 HTTP-date;解析失败或结果已过期时返回 0。
def _parse_retry_after(value: object) -> float:
    if not value:
        return 0.0
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        parsed = parsedate_to_datetime(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return max(
            0.0, (parsed - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


# 按模型名识别 reasoning 模型:它们不接受 temperature,
# 且 token 上限字段使用 max_completion_tokens 而不是 max_tokens。
def _is_reasoning_model(model: str) -> bool:
    normalized = str(model or "").rsplit("/", 1)[-1].strip().lower()
    return normalized.startswith((
        "o1", "o3", "o4", "gpt-5",
        "deepseek-reasoner", "deepseek-r1", "qwq",
    ))


# 从纯 JSON、fenced JSON 代码块或正文内嵌对象中提取候选;
# 优先返回含 verdict 的对象,其次含 test_function_code,避免解释文本干扰。
def extract_json_object(text: str) -> dict | None:
    if not isinstance(text, str) or not text.strip():
        return None
    stripped = text.strip()
    candidates: list[dict] = []

    def add(obj) -> None:
        if isinstance(obj, dict):
            candidates.append(obj)

    try:
        add(json.loads(stripped))
    except json.JSONDecodeError:
        pass
    fence = re.search(r"```(?:json)?\s*(.*?)```", stripped, re.DOTALL | re.IGNORECASE)
    if fence:
        try:
            add(json.loads(fence.group(1).strip()))
        except json.JSONDecodeError:
            pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text, idx)
        except json.JSONDecodeError:
            continue
        add(obj)
    for obj in candidates:
        if obj.get("verdict"):
            return obj
    for obj in candidates:
        if "test_function_code" in obj:
            return obj
    return candidates[0] if candidates else None


@dataclass
class LLMResponse:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cached_tokens: int = 0
    finish_reason: str | None = None


# 测试/离线回放用假客户端:线程安全地弹出响应并记录调用,
# 响应耗尽时返回 unknown 决策。
class FakeLLMClient:

    def __init__(self, responses: list[LLMResponse | dict | Callable]):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self._lock = threading.Lock()

    def complete(
        self, messages: list[dict], tools: list[dict],
        max_tokens: int | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        with self._lock:
            self.calls.append({
                "messages": list(messages), "tools": list(tools),
                "max_tokens": max_tokens, "seed": seed,
            })
            if not self.responses:
                return LLMResponse(content='{"verdict": "unknown"}')
            item = self.responses.pop(0)
        if callable(item):
            item = item(messages, tools)
        if isinstance(item, LLMResponse):
            return item
        if isinstance(item, dict):
            return LLMResponse(
                content=item.get("content", ""),
                tool_calls=list(item.get("tool_calls", [])),
                prompt_tokens=int(item.get("prompt_tokens", 0)),
                completion_tokens=int(item.get("completion_tokens", 0)),
                cached_tokens=int(item.get("cached_tokens", 0)),
            )
        raise TypeError(f"unsupported fake LLM response: {type(item)!r}")


class OpenAICompatibleClient:

    def __init__(
        self, api_key: str, base_url: str, model: str,
        timeout: float = 60.0, max_retries: int = 3,
        temperature: float | None = 0.0,
        seed: int | None = None,
        max_completion_tokens: int = 4096,
    ):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.max_retries = max_retries
        self.temperature = temperature
        self.seed = seed
        self.max_completion_tokens = max(1, int(max_completion_tokens))
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self._client = None
        self._seed_unsupported = False
        self._lock = threading.Lock()

    # httpx 为可选依赖,首次请求时才导入并惰性创建复用的 client。
    def _http_client(self):
        with self._lock:
            if self._client is None:
                try:
                    import httpx
                except ImportError as exc:
                    raise RuntimeError(
                        'Install optional dependencies with: '
                        'pip install "rippletest[agent]"') from exc
                self._client = httpx.Client(timeout=self.timeout)
            return self._client

    def close(self) -> None:
        with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.close()

    def complete(
        self, messages: list[dict], tools: list[dict],
        max_tokens: int | None = None,
        seed: int | None = None,
    ) -> LLMResponse:
        client = self._http_client()
        reasoning_model = _is_reasoning_model(self.model)
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
        }
        # reasoning 模型不接受 temperature 且使用 max_completion_tokens;
        # 其余模型使用 max_tokens;seed 可选用于复现采样。
        if tools:
            payload["tools"] = tools
        if self.temperature is not None and not reasoning_model:
            payload["temperature"] = self.temperature
        effective_seed = self.seed if seed is None else seed
        if effective_seed is not None and not self._seed_unsupported:
            payload["seed"] = effective_seed
        if max_tokens is not None:
            payload[
                "max_completion_tokens" if reasoning_model else "max_tokens"
            ] = min(max(1, int(max_tokens)), self.max_completion_tokens)
        headers = {"Authorization": f"Bearer {self.api_key}"}
        url = f"{self.base_url}/chat/completions"
        last_error: Exception | None = None
        data = None
        for attempt in range(self.max_retries):
            try:
                response = client.post(url, headers=headers, json=payload)
                status = int(getattr(response, "status_code", 200))
                if status == 429 or 500 <= status < 600:
                    retry_after = 0.0
                    try:
                        retry_after = _parse_retry_after(
                            response.headers.get("Retry-After"))
                    except (AttributeError, TypeError, ValueError):
                        pass
                    raise _RetryableHTTPError(
                        f"HTTP {status}", retry_after=retry_after)
                if 400 <= status < 500:
                    body = ""
                    try:
                        body = (response.text or "")[:300]
                    except (AttributeError, UnicodeDecodeError, RuntimeError):
                        pass
                    # 兼容部分网关不支持 seed:仅当 400 响应正文提到 seed 时
                    # 移除 seed 重试并记住该能力,避免后续请求再次失败。
                    if (status == 400
                            and "seed" in payload
                            and "seed" in body.lower()):
                        payload.pop("seed", None)
                        self._seed_unsupported = True
                        continue
                    raise _FatalHTTPError(
                        f"HTTP {status}" + (f": {body}" if body else ""))
                response.raise_for_status()
                data = response.json()
                break
            except _FatalHTTPError as exc:
                raise RuntimeError(
                    f"LLM request failed: {exc}") from exc
            except _RetryableHTTPError as exc:
                last_error = exc
                if attempt + 1 >= self.max_retries:
                    raise RuntimeError(
                        f"LLM request failed: {exc}") from exc
                # 有 Retry-After 时按指示时间加抖动,否则指数退避;单次上限 30s。
                delay = (
                    exc.retry_after + random.random() * 0.5
                    if exc.retry_after > 0
                    else 0.5 * (2 ** attempt) + random.random() * 0.1
                )
                time.sleep(min(delay, 30.0))
            except Exception as exc:
                last_error = exc
                if attempt + 1 >= self.max_retries:
                    raise RuntimeError(f"LLM request failed: {exc}") from exc
                time.sleep(
                    min(30.0, 0.5 * (2 ** attempt) + random.random() * 0.1))
        if data is None:
            raise RuntimeError(f"LLM request failed: {last_error}")
        try:
            choice = data["choices"][0]
            message = choice["message"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RuntimeError(
                f"invalid LLM response: {str(data)[:300]}") from exc
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None:
            finish_reason = str(finish_reason)
        content = message.get("content") or ""
        calls = []
        for call in message.get("tool_calls") or []:
            fn = call.get("function", {})
            args = fn.get("arguments", "{}")
            # 非法 JSON 参数保留原文为 _raw,交由 loop 向模型返回可修复错误。
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {"_raw": args}
            calls.append({
                "id": call.get("id", ""),
                "name": fn.get("name", ""),
                "arguments": args,
            })
        # usage 兼容 prompt_tokens_details.cached_tokens 与
        # prompt_cache_hit_tokens 两种缓存命中计数格式;累计写入加锁。
        usage = data.get("usage") or {}
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        details = usage.get("prompt_tokens_details") or {}
        cached = 0
        if isinstance(details, dict):
            try:
                cached = int(details.get("cached_tokens") or 0)
            except (TypeError, ValueError):
                cached = 0
        if not cached:
            try:
                cached = int(usage.get("prompt_cache_hit_tokens") or 0)
            except (TypeError, ValueError):
                cached = 0
        with self._lock:
            self.prompt_tokens += pt
            self.completion_tokens += ct
        return LLMResponse(
            content=content, tool_calls=calls,
            prompt_tokens=pt, completion_tokens=ct,
            cached_tokens=cached,
            finish_reason=finish_reason,
        )


# 从环境变量解析客户端配置;非法数值回退默认值而不是报错,
# temperature 为空或 "none" 表示请求不发送该字段。
def client_from_env() -> OpenAICompatibleClient | None:
    api_key = os.environ.get("RIPPLE_LLM_API_KEY")
    if not api_key:
        return None
    raw_seed = os.environ.get("RIPPLE_LLM_SEED", "").strip()
    try:
        seed = int(raw_seed) if raw_seed else None
    except ValueError:
        seed = None
    raw_max_comp = os.environ.get("RIPPLE_LLM_MAX_COMPLETION_TOKENS", "4096").strip()
    try:
        max_completion_tokens = max(1, int(raw_max_comp))
    except ValueError:
        max_completion_tokens = 4096
    try:
        timeout = float(os.environ.get("RIPPLE_LLM_TIMEOUT", "60"))
    except ValueError:
        timeout = 60.0
    raw_temperature = os.environ.get("RIPPLE_LLM_TEMPERATURE", "0").strip().lower()
    if raw_temperature in ("", "none"):
        temperature = None
    else:
        try:
            temperature = float(raw_temperature)
        except ValueError:
            temperature = 0.0
    return OpenAICompatibleClient(
        api_key=api_key,
        base_url=os.environ.get(
            "RIPPLE_LLM_BASE_URL", "https://api.openai.com/v1"),
        model=os.environ.get("RIPPLE_LLM_MODEL", "gpt-4o-mini"),
        timeout=timeout,
        temperature=temperature,
        seed=seed,
        max_completion_tokens=max_completion_tokens,
    )
