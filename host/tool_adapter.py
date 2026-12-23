"""在 Host 边界适配工具描述，让 MCP Client 无需了解模型 API。"""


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
