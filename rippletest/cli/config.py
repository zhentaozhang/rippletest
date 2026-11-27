import argparse
import os
from typing import Any

RECORD_CONFIG_KEYS = ("source", "no_xdist", "allow_failing_tests")
RUN_CONFIG_KEYS = (
    "remote", "on_empty", "trust_dynamic", "all_changes", "allow_stale",
)
PROBE_CONFIG_KEYS = (
    "source", "remote", "operator_tier", "max_mutants",
    "max_tests_per_mutant", "per_mutant_timeout", "time_budget",
    "workers", "confirm_kills", "allow_stale",
)
TRIAGE_CONFIG_KEYS = (
    "include_untested_branches", "max_items", "max_steps",
    "max_gate_repairs", "max_probes", "max_tokens", "patches_dir",
    "triage_workers",
)
AUDIT_CONFIG_KEYS = tuple(dict.fromkeys((
    *PROBE_CONFIG_KEYS,
    *TRIAGE_CONFIG_KEYS,
    "no_agent",
)))
KNOWN_RIPPLE_CONFIG_KEYS = frozenset((*RECORD_CONFIG_KEYS, *RUN_CONFIG_KEYS,
    *PROBE_CONFIG_KEYS, *TRIAGE_CONFIG_KEYS, *AUDIT_CONFIG_KEYS))


def _warn(message: str) -> None:
    from rippletest.cli.output import print_warning

    print_warning(message)


def warn_unknown_config_keys(config: dict[str, Any]) -> None:
    for key in sorted(set(config) - KNOWN_RIPPLE_CONFIG_KEYS):
        _warn(
            f"pyproject.toml [tool.ripple]: unknown key {key!r} ignored")


# 兼容运行环境无 tomllib 时回退 tomli;文件缺失/解析失败/结构不符时
# 返回空配置,不阻断 CLI 启动。
def load_pyproject_ripple_config(root: str | None = None) -> dict[str, Any]:
    base = root or os.getcwd()
    path = os.path.join(base, "pyproject.toml")
    if not os.path.isfile(path):
        return {}
    try:
        import tomllib
    except ImportError:
        try:
            import tomli as tomllib
        except ImportError:
            return {}
    try:
        with open(path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, ValueError):
        return {}
    tool = data.get("tool")
    if not isinstance(tool, dict):
        return {}
    section = tool.get("ripple")
    if not isinstance(section, dict):
        return {}
    return dict(section)


# pyproject [tool.ripple] 配置仅作为 argparse 默认值,命令行显式参数优先;
# 类型或 choices 不合法时打印警告并忽略该 key,不抛异常中断 CLI。
def apply_parser_defaults(
    parser: argparse.ArgumentParser,
    config: dict[str, Any],
    allowed_keys: tuple[str, ...],
) -> None:
    actions = {a.dest: a for a in getattr(parser, "_actions", ())}
    overrides = {}
    for key in allowed_keys:
        if key not in config or config[key] is None:
            continue
        value = config[key]
        action = actions.get(key)
        if action is not None:
            if action.choices is not None and value not in action.choices:
                _warn(
                    f"pyproject.toml [tool.ripple]: invalid value for "
                    f"{key!r}: {value!r}; expected one of "
                    f"{list(action.choices)}")
                continue
            if (getattr(action, "nargs", None) == 0
                    and isinstance(getattr(action, "const", None), bool)):
                if not isinstance(value, bool):
                    _warn(
                        f"pyproject.toml [tool.ripple]: invalid boolean for "
                        f"{key!r}: {value!r}; ignored")
                    continue
            elif action.type is not None:
                try:
                    value = action.type(value)
                except (TypeError, ValueError):
                    _warn(
                        f"pyproject.toml [tool.ripple]: invalid value for "
                        f"{key!r}: {value!r}; ignored")
                    continue
        overrides[key] = value
    if overrides:
        parser.set_defaults(**overrides)
