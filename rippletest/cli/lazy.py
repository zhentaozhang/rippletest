"""Lazy CLI subcommand dispatchers to keep `ripple --help` startup fast."""

import importlib


# 延迟到子命令真正执行时才 import 实现模块,避免 --help 加载重依赖;
# 保留目标回调名便于错误信息可读。
def _lazy(module_path: str, attr: str):
    def _dispatch(args):
        mod = importlib.import_module(module_path)
        return getattr(mod, attr)(args)
    _dispatch.__name__ = attr
    return _dispatch


cmd_record = _lazy("rippletest.cli.commands.record", "cmd_record")
cmd_run = _lazy("rippletest.cli.commands.run", "cmd_run")
cmd_status = _lazy("rippletest.cli.commands.status", "cmd_status")
cmd_probe = _lazy("rippletest.cli.commands.probe", "cmd_probe")
cmd_triage = _lazy("rippletest.cli.commands.triage", "cmd_triage")
cmd_audit = _lazy("rippletest.cli.commands.triage", "cmd_audit")
cmd_eval_replay = _lazy("rippletest.cli.commands.eval", "cmd_eval_replay")
cmd_eval_ablation = _lazy("rippletest.cli.commands.eval", "cmd_eval_ablation")
cmd_eval_poison = _lazy("rippletest.cli.commands.eval", "cmd_eval_poison")
cmd_eval_score_ablation = _lazy(
    "rippletest.cli.commands.eval", "cmd_eval_score_ablation")
cmd_eval_discover = _lazy("rippletest.cli.commands.eval", "cmd_eval_discover")
cmd_push = _lazy("rippletest.cli.commands.remote", "cmd_push")
cmd_pull = _lazy("rippletest.cli.commands.remote", "cmd_pull")
cmd_serve = _lazy("rippletest.cli.commands.remote", "cmd_serve")
cmd_mcp = _lazy("rippletest.cli.commands.mcp", "cmd_mcp")
