from rippletest.core.report import markdown_cell


# 渲染已落盘的 triage result:先汇总 usage,再输出验证徽章表与逐条详情;
# likely_equivalent 明确标 [unproven],reconcile 验证失败时追加提示。
def render_triage_markdown(result: dict) -> str:
    out = ["## 🧭 ripple triage", ""]
    items = result.get("items", [])
    meta = result.get("metadata") or {}
    total_prompt = sum(
        int((i.get("usage") or {}).get("prompt_tokens", 0)) for i in items)
    total_cached = sum(
        int((i.get("usage") or {}).get("cached_tokens", 0)) for i in items)
    total_completion = sum(
        int((i.get("usage") or {}).get("completion_tokens", 0)) for i in items)
    total_steps = sum(
        int((i.get("usage") or {}).get("steps", 0)) for i in items)
    total_probes = sum(
        int((i.get("usage") or {}).get("probes", 0)) for i in items)
    if meta or any(i.get("usage") for i in items):
        cache_str = f" (cached: {total_cached})" if total_cached else ""
        out.append(
            f"_model: {markdown_cell(str(meta.get('model', 'n/a')))} · "
            f"prompt: {markdown_cell(str(meta.get('prompt_version', 'n/a')))} · "
            f"tokens: {total_prompt + total_completion}{cache_str} · "
            f"steps: {total_steps} · probes: {total_probes}_")
        out.append("")
    if not items:
        out.append("_No triage items._")
        return "\n".join(out) + "\n"
    out += [
        "| Cluster | Verdict | Citation | Execution | Mutation | Review |",
        "|---------|---------|----------|-----------|----------|--------|",
    ]
    for item in items:
        v = item.get("verification", {})
        out.append(
            f"| `{markdown_cell(item.get('cluster_id', ''))}` | "
            f"{markdown_cell(item.get('verdict', ''))} | "
            f"{v.get('citation_verified')} | "
            f"{v.get('execution_verified')} | "
            f"{v.get('mutation_sensitive')} | "
            f"{v.get('human_review_required')} |")
    out.append("")
    for item in items:
        detail = item.get("gate_detail", {})
        cluster = markdown_cell(item.get("cluster_id", ""))
        out.append(
            f"- `{cluster}` basis: {markdown_cell(str(item.get('oracle_basis', '')))}"
            f" — {' '.join(str(item.get('rationale', '')).split())}")
        if item.get("verdict") == "likely_equivalent":
            out.append(f"- `{cluster}`: likely_equivalent [unproven]")
        if detail.get("siblings_total"):
            out.append(
                f"- `{cluster}` siblings: "
                f"{detail.get('siblings_killed')}/"
                f"{detail.get('siblings_total')} (disclosure only)")
        if detail.get("patch_path"):
            suffix = (
                " [reconcile verification FAILED]"
                if detail.get("reconcile_verified") is False else ""
            )
            out.append(
                f"- `{cluster}` patch: "
                f"`{markdown_cell(detail['patch_path'])}`{suffix}")
        if item.get("verdict") == "needs_review":
            ce = item.get("counterexample")
            if isinstance(ce, dict):
                out.append(
                    f"  - counterexample `{markdown_cell(str(ce.get('label', '')))}` "
                    f"(base_status={markdown_cell(str(ce.get('base_status')))})")
                for diff in ce.get("observation_diff", []) or []:
                    parts = []
                    for end in ("base", "head", "mutant"):
                        obs = diff.get(end)
                        if isinstance(obs, dict):
                            parts.append(
                                f"{end}={obs.get('kind', '')}:"
                                f"{obs.get('type_name', '')}:"
                                f"{markdown_cell(str(obs.get('canonical_value', '')))}")
                        elif isinstance(obs, list) and obs:
                            rendered = ", ".join(
                                f"{o.get('kind', '')}:{o.get('type_name', '')}:"
                                f"{markdown_cell(str(o.get('canonical_value', '')))}"
                                for o in obs if isinstance(o, dict)
                            )
                            if rendered:
                                parts.append(f"{end}=[{rendered}]")
                    if parts:
                        out.append(
                            f"    - `{markdown_cell(str(diff.get('label', '')))}`: "
                            + " | ".join(parts))
    return "\n".join(out).rstrip() + "\n"
