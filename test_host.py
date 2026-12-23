"""用模拟响应验证 Host 的多轮对话，不访问模型或 Android 设备。"""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from host.agent import run_agent
from host.prompt import BUDGET_NOTE
from host.tool_adapter import to_openai_tools


def response(text=None, call_id=None):
    calls = []
    if call_id:
        fn = SimpleNamespace(name="get_audio_focus", arguments="{}")
        calls.append(SimpleNamespace(id=call_id, function=fn))
    msg = SimpleNamespace(content=text, tool_calls=calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)])


class HostTest(unittest.TestCase):
    def setUp(self):
        self.llm = Mock()
        self.create = self.llm.chat.completions.create
        self.client = Mock()
        self.client.call_tool.return_value = '{"stack_size": 0}'
        self.messages = [{"role": "user", "content": "谁持有焦点？"}]
        self.tools = to_openai_tools([{
            "name": "get_audio_focus", "description": "查询焦点",
            "inputSchema": {"type": "object", "properties": {}},
        }])

    def test_tool_result_and_resume(self):
        self.create.side_effect = [response(call_id="a"), response("部分结果"), response("已完成")]
        _, reason, history = run_agent(self.messages, self.llm, self.client, self.tools, max_rounds=2)
        self.assertEqual(reason, "budget_exhausted")
        self.assertNotIn("tools", self.create.call_args.kwargs)
        self.assertEqual(history[-1]["content"], BUDGET_NOTE)
        answer, reason, resumed = run_agent(history, self.llm, self.client, self.tools, resume=True)
        self.assertEqual((answer, reason), ("已完成", "natural"))
        self.assertIn({"role": "tool", "tool_call_id": "a", "content": '{"stack_size": 0}'}, resumed)
        self.assertNotIn(history[-1], resumed)
        self.assertEqual(self.create.call_args.kwargs["tools"], self.tools)
        self.client.call_tool.assert_called_once_with("get_audio_focus", {})

    def test_duplicate_calls(self):
        self.create.side_effect = [response(call_id=i) for i in "abc"] + [response("结束")]
        _, _, history = run_agent(self.messages, self.llm, self.client, self.tools)
        self.assertEqual(self.client.call_tool.call_count, 2)
        self.assertEqual(history[-1]["tool_call_id"], "c")
        self.assertIn("error", json.loads(history[-1]["content"]))
