"""Minimal stdlib-only MCP JSON-RPC 2.0 server over stdio."""

import contextlib
import json
import os
import sys
from typing import Any, TextIO

from rippletest import __version__
from rippletest.mcp.tools import MCP_TOOL_SCHEMAS, call_tool

PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOL_VERSIONS = frozenset({
    "2024-11-05",
    "2025-03-26",
    "2025-06-18",
})


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def _result_response(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


class MCPServer:
    def __init__(self, root: str | None = None) -> None:
        self.root = os.path.realpath(root or os.getcwd())

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return _error_response(
                msg.get("id") if isinstance(msg, dict) else None,
                -32600,
                "Invalid Request",
            )
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}
        if not isinstance(method, str):
            return _error_response(req_id, -32600, "Invalid Request")
        # JSON-RPC notification(无 id)不期望也不允许回复,直接消费掉。
        if "id" not in msg:
            return None
        if method == "initialize":
            requested = (
                params.get("protocolVersion")
                if isinstance(params, dict) else None
            )
            protocol_version = (
                requested
                if isinstance(requested, str)
                and requested in SUPPORTED_PROTOCOL_VERSIONS
                else PROTOCOL_VERSION
            )
            return _result_response(req_id, {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {
                    "name": "ripple",
                    "version": __version__,
                },
            })
        if method == "ping":
            return _result_response(req_id, {})
        if method == "tools/list":
            return _result_response(req_id, {"tools": list(MCP_TOOL_SCHEMAS)})
        if method == "tools/call":
            if not isinstance(params, dict) or not isinstance(params.get("name"), str):
                return _error_response(req_id, -32602, "Invalid params")
            name = params["name"]
            arguments = params.get("arguments")
            if arguments is not None and not isinstance(arguments, dict):
                return _error_response(req_id, -32602, "arguments must be an object")
            # tools 内部可能 print 或被第三方库写 stdout,而 stdout 是
            # JSON-RPC 协议流;调用期间强制重定向到 stderr 防止响应被污染。
            try:
                with contextlib.redirect_stdout(sys.stderr):
                    payload = call_tool(self.root, name, arguments)
            except KeyError as exc:
                return _error_response(req_id, -32602, str(exc))
            except Exception as exc:  # noqa: BLE001
                return _result_response(req_id, {
                    "content": [{
                        "type": "text",
                        "text": json.dumps(
                            {"ok": False, "error": f"{type(exc).__name__}: {exc}"},
                            ensure_ascii=False,
                        ),
                    }],
                    "isError": True,
                })
            return _result_response(req_id, {
                "content": [{
                    "type": "text",
                    "text": json.dumps(payload, ensure_ascii=False),
                }],
                "isError": not bool(payload.get("ok", True)),
            })
        return _error_response(req_id, -32601, f"Method not found: {method}")

    def serve(self, stdin: TextIO, stdout: TextIO) -> int:
        for raw_line in stdin:
            line = raw_line.strip()
            if not line:
                continue
            response: dict[str, Any] | None
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                response = _error_response(None, -32700, "Parse error")
            else:
                response = self.handle_message(msg)
            if response is not None:
                stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
                stdout.flush()
        return 0


def run_stdio_server(root: str | None = None) -> int:
    return MCPServer(root).serve(sys.stdin, sys.stdout)
