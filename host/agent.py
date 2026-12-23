"""Agent 循环。两个客户端由调用方传入，便于离线测试和复用对话历史。"""

import json

from .llm_client import MODEL
from .prompt import BUDGET_NOTE, BUDGET_NOTE_MARK, RESUME_PROMPT, SYSTEM_PROMPT

MAX_ROUNDS = 8        # 防线1：轮次硬上限，到顶强制收尾（防死循环）
MAX_SAME_CALL = 2     # 防线3：同一工具+同样参数最多执行次数，超过不再执行


def _msg_content(m) -> str:
    """兼容 dict 与 SDK 消息对象（历史里 assistant 消息是 ChatCompletionMessage）"""
    if isinstance(m, dict):
        c = m.get("content")
    else:
        c = getattr(m, "content", None)
    return str(c) if c else ""


def run_agent(messages, llm_client, mcp_client, llm_tools,
              max_rounds=MAX_ROUNDS, resume=False):
    """
    运行 tool use 循环。返回 (回答文本, 终止原因, 完整消息历史)。

    终止原因:
      natural          - 模型自主判断信息足够，自然收敛
      budget_exhausted - 轮次预算耗尽，末轮无工具强制文字收尾（回答可能不完整）

    resume=True 时带着既有历史续跑（不重复注入系统提示，清理上一轮的
    预算耗尽提示），相当于"追加预算继续"——历史里的工具结果无需重查。
    """
    if resume:
        messages = [m for m in messages
                    if not _msg_content(m).startswith(BUDGET_NOTE_MARK)]
        messages = list(messages) + [{
            "role": "system",
            "content": RESUME_PROMPT.format(max_rounds=max_rounds),
        }]
    else:
        messages = [{"role": "system",
                     "content": SYSTEM_PROMPT.format(max_rounds=max_rounds)}] + list(messages)

    call_counts = {}  # (tool_name, args) -> 已执行次数
    round_no = 0

    while True:
        round_no += 1
        last_round = round_no >= max_rounds
        if last_round:
            # 防线2 + 降级指令：注入预算耗尽提示，且不再传 tools，
            # 模型只能基于已有信息文字收尾（不会"无法输出"）
            messages.append({"role": "system", "content": BUDGET_NOTE})

        kwargs = dict(model=MODEL, messages=messages)
        if not last_round:
            # 工具不是 Host 硬编码提供的，而是通过 MCP tools/list 发现后转换得到。
            kwargs["tools"] = llm_tools

        # 每轮都将对话历史发给模型，包括前一轮的工具请求和执行结果。
        resp = llm_client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message

        if not msg.tool_calls:          # 模型给出文字回答
            reason = "budget_exhausted" if last_round else "natural"
            return msg.content, reason, messages
        if last_round:                  # 保险：无 tools 时不应出现
            return None, "budget_exhausted", messages

        messages.append(msg)            # 记住模型的工具调用请求
        for tc in msg.tool_calls:
            print(f"[round {round_no}] [tool-call] {tc.function.name}({tc.function.arguments})")
            key = (tc.function.name, tc.function.arguments)
            call_counts[key] = call_counts.get(key, 0) + 1
            if call_counts[key] > MAX_SAME_CALL:
                # 防线3：重复调用拦截——回传收敛提示而非再次执行
                print(f"[warn] {tc.function.name} 重复调用超限，不再执行")
                result = json.dumps({
                    "error": "该工具已用相同参数调用多次，结果不会变化；"
                             "请基于已获得的信息直接给出结论"}, ensure_ascii=False)
            else:
                # Host 不再直接执行本地函数，而是通过 MCP tools/call 请求独立 Server。
                try:
                    arguments = json.loads(tc.function.arguments or "{}")
                    result = mcp_client.call_tool(tc.function.name, arguments)
                except Exception as exc:
                    result = json.dumps({"error": str(exc)}, ensure_ascii=False)
            print(f"[tool-result] {result[:500]}{'...' if len(result) > 500 else ''}")
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,  # 对应模型的调用 ID，与 MCP 请求 ID 分开管理。
                "content": result,      # 工具结果回传，模型据此作答
            })
