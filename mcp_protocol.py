"""Client 和 Server 共用的协议常量；取值必须保持 MCP / JSON-RPC 约定。"""

PROTOCOL_VERSION = "2025-11-25"
JSON_RPC_VERSION = "2.0"


class McpMethod:
    """本 demo 使用的 MCP 方法名（与具体音频工具名称无关）。"""

    INITIALIZE = "initialize"
    INITIALIZED = "notifications/initialized"
    PING = "ping"
    TOOLS_LIST = "tools/list"
    TOOLS_CALL = "tools/call"
