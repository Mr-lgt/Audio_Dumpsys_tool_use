"""最小 MCP stdio Client。

只实现这个 Demo 需要的生命周期与工具调用：
initialize -> tools/list -> tools/call。
它对应 kotlin-sdk 中的 Client + StdioClientTransport。
"""

import json
import subprocess


from mcp_protocol import JSON_RPC_VERSION, PROTOCOL_VERSION, McpMethod


class McpError(RuntimeError):
    pass


class McpStdioClient:
    def __init__(self, command, cwd=None):
        self.command = command
        self.cwd = cwd
        self.process = None
        self.next_id = 1
        self.server_info = None

    def __enter__(self):
        self.process = subprocess.Popen(
            self.command,
            cwd=self.cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
        )
        result = self.request(
            McpMethod.INITIALIZE,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "deepseek-audio-host", "version": "1.0.0"},
            },
        )
        self.server_info = result.get("serverInfo")
        self.notify(McpMethod.INITIALIZED)
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()

    def _send(self, message):
        if self.process is None or self.process.stdin is None:
            raise McpError("MCP Server 尚未启动")
        self.process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def request(self, method, params=None):
        request_id = self.next_id
        self.next_id += 1
        self._send({
            "jsonrpc": JSON_RPC_VERSION,
            "id": request_id,
            "method": method,
            "params": params or {},
        })

        while True:
            line = self.process.stdout.readline()
            if not line:
                code = self.process.poll()
                raise McpError("MCP Server 已退出，exit_code={}".format(code))
            message = json.loads(line)
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise McpError("{}: {}".format(
                    message["error"].get("code"),
                    message["error"].get("message"),
                ))
            return message["result"]

    def notify(self, method, params=None):
        self._send({"jsonrpc": JSON_RPC_VERSION, "method": method, "params": params or {}})

    def list_tools(self):
        return self.request(McpMethod.TOOLS_LIST).get("tools", [])

    def call_tool(self, name, arguments):
        result = self.request(McpMethod.TOOLS_CALL, {"name": name, "arguments": arguments})
        texts = [item.get("text", "") for item in result.get("content", [])
                 if item.get("type") == "text"]
        if not texts:
            return json.dumps({"error": "MCP Server 未返回文本内容"}, ensure_ascii=False)
        return "\n".join(texts)

    def close(self):
        if self.process is None:
            return
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            self.process.wait(timeout=2)
        self.process = None


def to_openai_tools(mcp_tools):
    """把 MCP Tool 结构转换成 DeepSeek/OpenAI Function Calling 结构。"""
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "parameters": tool.get("inputSchema", {"type": "object"}),
            },
        }
        for tool in mcp_tools
    ]
