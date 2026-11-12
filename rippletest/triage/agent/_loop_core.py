import inspect
import json
import math
from typing import Any

from rippletest.triage.agent._loop_support import (
    TokenLedger,
    append_trace,
    compact_messages,
    normalize_call,
    tool_payload_text,
)
from rippletest.triage.agent.llm import extract_json_object
from rippletest.triage.agent.prompts import (
    SUBMIT_ONLY_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    TOOL_SCHEMAS,
    build_user_prompt,
    strip_numbered_lines,
)
from rippletest.triage.agent.submit import handle_submit_decision
from rippletest.triage.agent.tools import (
    ProbeBudgetExceededError,
    SandboxToolset,
    SeedContext,
    ToolError,
)
from rippletest.triage.config import DEFAULT_TRIAGE_CONFIG
from rippletest.triage.decision.gate import GateResult
from rippletest.triage.decision.models import TriageDecision
from rippletest.triage.decision.policy import finalize_triage_item


# 工具分派:未知工具、参数类型错误或工具限制异常统一转成 {"error": ...}
# 返回给模型,让 loop 可以自修复而不是直接中断当前 item。
def _exec_tool(name: str, args: dict, toolset: SandboxToolset):
    try:
        if name == "read_source":
            return toolset.read_source(
                args.get("path", ""),
                args.get("start_line", 1),
                args.get("end_line"),
            )
        if name == "find_references":
            return toolset.find_references(
                args.get("symbol", ""), args.get("scope", "all"))
        if name == "inspect_symbol":
            return toolset.inspect_symbol(
                args.get("path", ""), args.get("qualname"))
        if name == "inspect_file_gaps":
            return toolset.inspect_file_gaps(args.get("path", ""))
        if name == "propose_semantic_mutant":
            return toolset.propose_semantic_mutant(
                args.get("span_start", 0),
                args.get("span_end", 0),
                args.get("replacement_code", ""),
                args.get("rationale", ""),
            )
        if name == "run_sandbox_probe":
            return toolset.run_sandbox_probe(
                args.get("pytest_code", ""),
                bool(args.get("include_base", False)),
                args.get("mutant_id"),
            )
        return {"error": f"unknown tool: {name}"}
    except (ToolError, ProbeBudgetExceededError, TypeError, ValueError) as exc:
        return {"error": str(exc)}




def run_item_loop(
    client: Any,
    toolset: SandboxToolset,
    artifact: dict,
    cluster: dict,
    seed: SeedContext,
    *,
    max_steps: int = DEFAULT_TRIAGE_CONFIG.max_steps,
    max_gate_repairs: int = DEFAULT_TRIAGE_CONFIG.max_gate_repairs,
    max_tokens: int = DEFAULT_TRIAGE_CONFIG.max_tokens,
    patches_dir: str = DEFAULT_TRIAGE_CONFIG.patches_dir,
    intent_text: str = "",
    allowed_tools: set[str] | None = None,
    trace_path: str | None = None,
    item_label: str = "",
    token_ledger: TokenLedger | None = None,
    usage_out: dict[str, Any] | None = None,
) -> dict:
    tool_schemas = [
        schema for schema in TOOL_SCHEMAS
        if allowed_tools is None
        or schema["function"]["name"] in allowed_tools
    ]
    tool_names = {
        schema["function"]["name"] for schema in tool_schemas
    }
    submit_only = tool_names == {"submit_decision"}
    system_prompt = SUBMIT_ONLY_SYSTEM_PROMPT if submit_only else SYSTEM_PROMPT
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": build_user_prompt(
            seed, allow_probes=not submit_only)},
    ]
    steps = 0
    repairs = 0
    generalized = False
    fallback_decision: TriageDecision | None = None
    fallback_gate: GateResult | None = None
    fallback_patch_bytes: bytes | None = None
    prompt_tokens = 0
    completion_tokens = 0
    cached_tokens = 0
    last_prompt_tokens: int | None = None
    last_sent_chars = 0
    chars_per_token = 4.0
    decision = TriageDecision(
        cluster_id=seed.cluster_id, gap_kind=cluster.get("gap_kind", ""),
        verdict="unknown", oracle_basis="budget_exhausted",
        rationale="budget exhausted", reason="max_steps_exhausted",
    )
    target_source = strip_numbered_lines(seed.target_source)
    commit_msg = artifact.get("git_log_summary", "")
    intent = intent_text or seed.intent
    # 兼容没有 max_tokens 参数的 fake/自定义 client;支持时再按剩余预算
    # 动态传入 max_tokens,避免调用方方法签名不匹配。
    try:
        complete_params = inspect.signature(client.complete).parameters
        supports_max_tokens = (
            "max_tokens" in complete_params
            or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in complete_params.values()
            )
        )
    except (TypeError, ValueError):
        supports_max_tokens = False
    append_trace(trace_path, {
        "event": "item_start",
        "cluster_id": seed.cluster_id,
        "item": item_label,
        "max_steps": max_steps,
        "max_tokens": max_tokens,
    })

    def _sync_usage() -> None:
        if usage_out is None:
            return
        usage_out["steps"] = steps
        usage_out["repairs"] = repairs
        usage_out["probes"] = toolset.probes_used
        usage_out["cached_tokens"] = cached_tokens

    def finalize(
        decision: TriageDecision,
        gate_result: GateResult | None = None,
    ) -> dict:
        _sync_usage()
        return finalize_triage_item(
            decision, gate=gate_result, steps=steps,
            probes=toolset.probes_used,
            repairs=repairs, prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_tokens=cached_tokens,
        )

    # 若有泛化阶段保存的通过版本,优先采用它并恢复当时 patch 文件内容;
    # 否则使用当前决策。
    def _finish_item() -> dict:
        if fallback_decision is not None and fallback_gate is not None:
            if fallback_patch_bytes is not None and fallback_gate.patch_path:
                with open(fallback_gate.patch_path, "wb") as fh:
                    fh.write(fallback_patch_bytes)
            chosen_dec = fallback_decision
            chosen_gate = fallback_gate
        else:
            chosen_dec = decision
            chosen_gate = None
        append_trace(trace_path, {
            "event": "item_end",
            "cluster_id": seed.cluster_id,
            "reason": chosen_dec.reason,
            "verdict": chosen_dec.verdict,
            "steps": steps,
        })
        return finalize(chosen_dec, chosen_gate)

    while steps < max_steps:
        steps += 1
        _sync_usage()
        spent = prompt_tokens + completion_tokens
        ledger_rem = (
            token_ledger.remaining() if token_ledger is not None else max_tokens
        )
        if spent >= max_tokens or ledger_rem <= 0:
            decision.reason = "token_budget_exhausted"
            return _finish_item()
        # 用上一轮实际 prompt_tokens 加新增字符估算当前 prompt,首轮无历史时
        # 保守按 chars//4 且不超过剩余预算一半估算;item 预算与共享账本取更小值。
        remaining_budget = max(1, min(max_tokens - spent, ledger_rem))
        messages[:] = compact_messages(messages)
        outgoing = messages
        serialized_chars = len(json.dumps(
            {"messages": outgoing, "tools": tool_schemas},
            ensure_ascii=False, default=str))
        if last_prompt_tokens is not None:
            delta_chars = max(0, serialized_chars - last_sent_chars)
            estimated_prompt = last_prompt_tokens + math.ceil(
                delta_chars / chars_per_token)
        else:
            estimated_prompt = min(
                serialized_chars // 4, remaining_budget // 2)
        if estimated_prompt >= remaining_budget:
            decision.reason = "token_budget_exhausted"
            return _finish_item()
        available_completion = remaining_budget - estimated_prompt
        per_turn_cap = max(
            1, int(getattr(client, "max_completion_tokens", 4096)))
        requested_tokens = min(
            max(1, available_completion), per_turn_cap)
        # 调用前按估算 prompt + 最大 completion 预留额度,拿到实际 usage 后
        # settle 多退少补;请求异常时按 0 结算预留,避免额度泄漏。
        reserved_tokens = 0
        if token_ledger is not None:
            reserved_tokens = token_ledger.reserve(
                estimated_prompt + requested_tokens)
            if reserved_tokens <= estimated_prompt:
                if reserved_tokens:
                    token_ledger.settle(reserved_tokens, 0)
                decision.reason = "token_budget_exhausted"
                return _finish_item()
            turn_max_tokens = max(1, reserved_tokens - estimated_prompt)
        else:
            turn_max_tokens = requested_tokens
        try:
            if supports_max_tokens:
                response = client.complete(
                    outgoing, tool_schemas,
                    max_tokens=turn_max_tokens)
            else:
                response = client.complete(
                    outgoing, tool_schemas)
        except Exception as exc:
            if token_ledger is not None:
                token_ledger.settle(reserved_tokens, 0)
            append_trace(trace_path, {
                "event": "llm_error",
                "cluster_id": seed.cluster_id,
                "step": steps,
                "error": f"{type(exc).__name__}: {exc}",
            })
            if fallback_decision is not None and fallback_gate is not None:
                return _finish_item()
            raise
        if response.prompt_tokens > 0:
            last_prompt_tokens = int(response.prompt_tokens)
            last_sent_chars = serialized_chars
            chars_per_token = max(
                1.0, serialized_chars / max(1, response.prompt_tokens))
        else:
            last_prompt_tokens = None
        prompt_tokens += response.prompt_tokens
        completion_tokens += response.completion_tokens
        cached_tokens += response.cached_tokens
        if usage_out is not None:
            usage_out["prompt_tokens"] = prompt_tokens
            usage_out["completion_tokens"] = completion_tokens
            usage_out["cached_tokens"] = cached_tokens
        ledger_after = (
            token_ledger.settle(
                reserved_tokens,
                response.prompt_tokens + response.completion_tokens)
            if token_ledger is not None else 1
        )
        append_trace(trace_path, {
            "event": "llm_response",
            "cluster_id": seed.cluster_id,
            "step": steps,
            "prompt_tokens": response.prompt_tokens,
            "completion_tokens": response.completion_tokens,
            "cached_tokens": response.cached_tokens,
            "tool_calls": [
                (c.get("name") if isinstance(c, dict) else None)
                or (((c.get("function") or {}).get("name"))
                    if isinstance(c, dict) else None)
                for c in (response.tool_calls or [])
            ],
        })
        if (prompt_tokens + completion_tokens > max_tokens
                or (token_ledger is not None and ledger_after < 0)):
            decision.reason = "token_budget_exhausted"
            return _finish_item()
        # 模型未返回 tool_calls 时尝试从正文提取 JSON 视为 submit_decision;
        # 否则追加 assistant 文本和用户提示继续下一轮(截断时提示更明确)。
        calls = response.tool_calls or []
        if not calls:
            raw = extract_json_object(response.content or "")
            if isinstance(raw, dict) and raw.get("verdict"):
                calls = [{"id": f"call_{steps}", "name": "submit_decision",
                          "arguments": raw}]
            else:
                messages.append({
                    "role": "assistant",
                    "content": response.content or "",
                })
                if getattr(response, "finish_reason", None) == "length":
                    hint = (
                        "Your previous response was truncated at the token "
                        "limit. Keep the rationale and test concise and call "
                        "submit_decision."
                    )
                else:
                    hint = "Use the tools and submit_decision."
                messages.append({
                    "role": "user",
                    "content": hint,
                })
                continue

        assistant_calls = []
        for idx, raw_call in enumerate(calls):
            call_id, name, args = normalize_call(raw_call, idx)
            assistant_calls.append({
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            })
        messages.append({
            "role": "assistant", "content": response.content,
            "tool_calls": assistant_calls,
        })

        # 一条 assistant 消息中的每个 tool_call 都必须有对应 tool 回复,否则
        # 下一轮 API 会拒绝历史;submit/异常提前退出时给剩余调用回 skipped。
        def _close_remaining_calls(start_idx: int, reason: str,
                                   current_calls=calls) -> None:
            for rem_idx in range(start_idx + 1, len(current_calls)):
                rem_id, _, _ = normalize_call(
                    current_calls[rem_idx], rem_idx)
                messages.append({
                    "role": "tool", "tool_call_id": rem_id,
                    "content": json.dumps({"skipped": reason}),
                })

        for idx, raw_call in enumerate(calls):
            call_id, name, args = normalize_call(raw_call, idx)
            # llm.py 对无法解析的 tool arguments 包成 _raw;返回明确错误让
            # 模型重发合法 JSON,而不是拿空参数执行工具。
            if "_raw" in args:
                messages.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": json.dumps({
                        "error": (
                            f"malformed JSON arguments for {name}; "
                            "resend a valid JSON object"
                        ),
                    }),
                })
                continue
            if allowed_tools is not None and name not in allowed_tools:
                messages.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": json.dumps({
                        "error": f"tool not available in this arm: {name}"}),
                })
                continue
            if name != "submit_decision":
                try:
                    result = _exec_tool(name, args, toolset)
                finally:
                    _sync_usage()
                messages.append({
                    "role": "tool", "tool_call_id": call_id,
                    "content": tool_payload_text(result),
                })
                append_trace(trace_path, {
                    "event": "tool_result",
                    "cluster_id": seed.cluster_id,
                    "step": steps,
                    "name": name,
                    "error": (result.get("error")
                              if isinstance(result, dict) else None),
                    "hit_target_line": (
                        result.get("head", {}).get("hit_target_line")
                        if isinstance(result, dict)
                        and isinstance(result.get("head"), dict) else None
                    ),
                })
                continue
            payload = dict(args)
            try:
                outcome = handle_submit_decision(
                    payload,
                    toolset=toolset,
                    artifact=artifact,
                    cluster=cluster,
                    seed=seed,
                    target_source=target_source,
                    commit_msg=commit_msg,
                    intent=intent,
                    patches_dir=patches_dir,
                    can_repair=repairs < max_gate_repairs,
                    can_generalize=(
                        not generalized
                        and repairs < max_gate_repairs
                        and steps < max_steps
                    ),
                )
            finally:
                _sync_usage()
            append_trace(trace_path, {
                "event": "submit_decision",
                "cluster_id": seed.cluster_id,
                "step": steps,
                "action": outcome.action,
                "repair_gate": outcome.repair_gate,
                "verdict": (
                    outcome.decision.verdict
                    if outcome.decision is not None else None
                ),
                "failed_step": (
                    outcome.gate.failed_step
                    if outcome.gate is not None else None
                ),
                "errors": list(outcome.gate.errors)
                if outcome.gate is not None else [],
            })
            if outcome.action == "finish":
                final_dec = outcome.decision
                final_gate = outcome.gate
                if final_dec is None:
                    final_dec = decision
                # generalization pass 时保存过一版通过的 decision/gate/patch;
                # 若修订提交未过 gate 或杀死的 sibling 更少,则回退到该版本并
                # 重写 patch 文件,避免加强断言反而退化。
                if (fallback_decision is not None and fallback_gate is not None
                        and (final_gate is None
                             or not final_gate.passed
                             or final_gate.siblings_killed
                             < fallback_gate.siblings_killed)):
                    final_dec = fallback_decision
                    final_gate = fallback_gate
                    if (fallback_patch_bytes is not None
                            and fallback_gate.patch_path):
                        with open(fallback_gate.patch_path, "wb") as fh:
                            fh.write(fallback_patch_bytes)
                append_trace(trace_path, {
                    "event": "item_end",
                    "cluster_id": seed.cluster_id,
                    "reason": (
                        final_dec.reason
                        if final_dec is not None else None
                    ),
                    "verdict": (
                        final_dec.verdict
                        if final_dec is not None else None
                    ),
                    "steps": steps,
                })
                return finalize(final_dec, final_gate)
            if (isinstance(outcome.reply, dict)
                    and outcome.reply.get("generalization_pass")
                    and outcome.decision is not None
                    and outcome.gate is not None):
                # 只保存第一次泛化通过的版本,随后 generalized 置 True 禁止
                # 继续泛化;patch 内容保存在内存以在回退时恢复。
                generalized = True
                fallback_decision = outcome.decision
                fallback_gate = outcome.gate
                if fallback_gate.patch_path:
                    try:
                        with open(fallback_gate.patch_path, "rb") as reader:
                            fallback_patch_bytes = reader.read()
                    except OSError:
                        fallback_patch_bytes = None
            messages.append({
                "role": "tool", "tool_call_id": call_id,
                "content": tool_payload_text(outcome.reply or {}),
            })
            if outcome.repair_gate:
                repairs += 1
                _sync_usage()
                _close_remaining_calls(
                    idx, "prior submit_decision failed gate")
            else:
                _close_remaining_calls(
                    idx, "prior submit_decision invalid")
            break
    decision.reason = "max_steps_exhausted"
    return _finish_item()
