"""Android 音频工具的最小 MCP Server。

通过 stdin/stdout 收发 JSON-RPC。stdout 只走协议消息，诊断日志写 stderr。
它对应 kotlin-sdk 中的 Server + StdioServerTransport。
"""

import json
import sys
from contextlib import redirect_stdout

from main import run_local_tool, tools
from mcp_protocol import JSON_RPC_VERSION, PROTOCOL_VERSION, McpMethod


def mcp_tools():
    result = []
    for item in tools:
        function = item["function"]
        result.append({
            "name": function["name"],
            "description": function.get("description", ""),
            "inputSchema": function.get("parameters", {"type": "object"}),
            "annotations": {"readOnlyHint": True},
        })
    return result


def success(request_id, result):
    return {"jsonrpc": JSON_RPC_VERSION, "id": request_id, "result": result}


def failure(request_id, code, message):
    return {
        "jsonrpc": JSON_RPC_VERSION,
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def handle_request(message):
    request_id = message.get("id")
    method = message.get("method")
    params = message.get("params") or {}

    # Notification 没有 id，也不需要响应。
    if request_id is None:
        return None

    if method == McpMethod.INITIALIZE:
        return success(request_id, {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "android-audio-server", "version": "1.0.0"},
            "instructions": "提供 Android 音频焦点、流、路由和设备状态查询。",
        })

    if method == McpMethod.PING:
        return success(request_id, {})

    if method == McpMethod.TOOLS_LIST:
        return success(request_id, {"tools": mcp_tools()})

    if method == McpMethod.TOOLS_CALL:
        name = params.get("name")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            return failure(request_id, -32602, "arguments 必须是 JSON object")

        # 原工具会打印落盘信息；stdio 的 stdout 是 MCP 协议线，必须转到 stderr。
        with redirect_stdout(sys.stderr):
            text = run_local_tool(name, json.dumps(arguments, ensure_ascii=False))
        try:
            payload = json.loads(text)
            is_error = bool(payload.get("error")) if isinstance(payload, dict) else False
        except json.JSONDecodeError:
            is_error = False
        return success(request_id, {
            "content": [{"type": "text", "text": text}],
            "isError": is_error,
        })

    return failure(request_id, -32601, "未知 MCP 方法: {}".format(method))


def main():
    message = None
    for line in sys.stdin:
        try:
            message = json.loads(line)
            response = handle_request(message)
        except Exception as exc:
            request_id = message.get("id") if isinstance(message, dict) else None
            response = failure(request_id, -32603, str(exc))
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
