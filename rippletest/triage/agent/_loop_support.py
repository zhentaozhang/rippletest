import json
import os
import threading

from rippletest.triage.agent.seed_context import MAX_TOOL_CHARS


# 兼容 OpenAI 标准 {id, function:{name, arguments}} 与扁平 {name, arguments};
# arguments 可为 JSON 字符串或 dict,解析失败/非 dict 时退回空参数。
def normalize_call(call: dict, index: int) -> tuple[str, str, dict]:
    if not isinstance(call, dict):
        call = {}
    fn = call.get("function")
    if not isinstance(fn, dict):
        fn = None
    name = call.get("name") or (fn or {}).get("name", "")
    args = call.get("arguments")
    if args is None and fn:
        args = fn.get("arguments")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {}
    if not isinstance(args, dict):
        args = {}
    call_id = call.get("id") or f"call_{index}"
    return call_id, name, args


_TRACE_LOCK = threading.Lock()
_CREATED_TRACE_DIRS: set[str] = set()


# trace 写入加锁并缓存已创建的父目录;任何 OSError 都静默忽略,
# 调试轨迹失败不能影响 triage 主流程。
def append_trace(trace_path: str | None, event: dict) -> None:
    if not trace_path:
        return
    try:
        line = json.dumps(event, ensure_ascii=False) + "\n"
        parent = os.path.dirname(trace_path)
        with _TRACE_LOCK:
            if parent and parent not in _CREATED_TRACE_DIRS:
                os.makedirs(parent, exist_ok=True)
                _CREATED_TRACE_DIRS.add(parent)
            with open(trace_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
    except OSError:
        return
MAX_CONTEXT_CHARS = 240_000
COMPACT_TARGET_RATIO = 0.6
MAX_TOOL_PAYLOAD_CHARS = MAX_TOOL_CHARS

# 工具结果序列化成 JSON 并限制长度;超长时只保留截断标记、总字符数
# 与开头预览,避免单条 tool 消息占满上下文。
def tool_payload_text(value) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    if len(text) <= MAX_TOOL_PAYLOAD_CHARS:
        return text
    return json.dumps({
        "truncated": True,
        "chars": len(text),
        "preview": text[:1000],
    }, ensure_ascii=False)
def _message_size(messages: list[dict]) -> int:
    total = 0
    for message in messages:
        total += len(str(message.get("content") or ""))
        calls = message.get("tool_calls")
        if calls:
            total += len(json.dumps(calls, ensure_ascii=False, default=str))
    return total
# 超过字符上限时只压缩 role=tool 的长消息为带 preview 的截断 JSON;
# 不删除消息本身,保持 assistant tool_calls 与 tool 回复的配对合法。
def compact_messages(
    messages: list[dict],
    max_chars: int = MAX_CONTEXT_CHARS,
    *,
    target_chars: int | None = None,
) -> list[dict]:
    total = _message_size(messages)
    if total <= max_chars:
        return messages
    target = (
        min(max_chars, int(max_chars * COMPACT_TARGET_RATIO))
        if target_chars is None
        else min(max_chars, max(0, int(target_chars)))
    )
    compacted = [dict(m) for m in messages]
    for msg in compacted:
        if total <= target:
            break
        if msg.get("role") != "tool":
            continue
        content = str(msg.get("content") or "")
        if len(content) <= 200:
            continue
        replacement = json.dumps({
            "truncated": True,
            "chars": len(content),
            "preview": content[:160],
        })
        if len(replacement) >= len(content):
            continue
        msg["content"] = replacement
        total -= len(content) - len(replacement)
    return compacted
# 跨 item 共享的 token 预算账本;reserve 在锁内原子预留额度防止并发
# item 超卖,settle 用实际 usage 抵扣预留并累计 spent,remaining 扣除已预留。
class TokenLedger:
    def __init__(self, total_cap: int):
        self.total_cap = max(0, int(total_cap))
        self.spent = 0
        self.reserved = 0
        self._lock = threading.Lock()

    def remaining(self) -> int:
        with self._lock:
            return max(0, self.total_cap - self.spent - self.reserved)

    def add(self, tokens: int) -> int:
        with self._lock:
            self.spent += max(0, int(tokens))
            return self.total_cap - self.spent - self.reserved

    def reserve(self, tokens: int) -> int:
        requested = max(0, int(tokens))
        with self._lock:
            available = self.total_cap - self.spent - self.reserved
            if requested <= 0 or available <= 0:
                return 0
            granted = min(requested, available)
            self.reserved += granted
            return granted

    def settle(self, reserved: int, actual: int) -> int:
        with self._lock:
            self.reserved -= max(0, int(reserved))
            self.reserved = max(self.reserved, 0)
            self.spent += max(0, int(actual))
            return self.total_cap - self.spent - self.reserved
