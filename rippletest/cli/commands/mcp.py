import argparse

from rippletest.mcp.server import run_stdio_server


# 启动 stdio MCP 服务并透传可选 --root。
def cmd_mcp(args: argparse.Namespace) -> int:
    return run_stdio_server(getattr(args, "root", None))
