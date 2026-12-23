"""离线验证 Server 的工具发现与调用，无需连接设备或配置模型密钥。"""

import json
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from host.tool_adapter import to_openai_tools
from mcp_client import McpStdioClient
from mcp_server import handle_request
from tools import adb, artifacts, list_tools


class AudioToolsTest(unittest.TestCase):
    def test_standalone_server(self):
        # -S 禁用 site-packages，防止 Server 再次依赖 Host 的模型 SDK。
        with McpStdioClient([sys.executable, "-B", "-S", "mcp_server.py"]) as client:
            discovered = client.list_tools()
            self.assertEqual(discovered, list_tools())
            self.assertEqual(len(to_openai_tools(discovered)), 4)
            self.assertIn("error", json.loads(client.call_tool("unknown", {})))

    def test_dispatch_and_shared_snapshot(self):
        # 用空 dump 模拟无活跃音频的设备，日志只写临时目录。
        with tempfile.TemporaryDirectory() as tmp, patch.object(artifacts, "LOG_DIR", tmp), \
                patch.object(adb, "_DUMP_CACHE", {}), patch.object(artifacts, "_SAVED_RAW", {}), \
                patch.object(adb.subprocess, "run") as capture:
            capture.return_value = subprocess.CompletedProcess([], 0, stdout="")
            for i, tool in enumerate(list_tools()):
                response = handle_request({
                    "jsonrpc": "2.0", "id": i, "method": "tools/call",
                    "params": {"name": tool["name"], "arguments": {}},
                })
                result = response["result"]
                self.assertFalse(result["isError"], tool["name"])
                self.assertIsNone(json.loads(result["content"][0]["text"])["error"])
            # 路由和设备使用同一份 AudioPolicy 快照，四次调用只需三次采集。
            services = [call.args[0][-1] for call in capture.call_args_list]
            self.assertCountEqual(services, ["audio", "media.audio_flinger", "media.audio_policy"])
