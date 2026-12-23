"""Android 音频诊断命令行入口。负责创建客户端、提交问题和展示结果。"""

import sys
from pathlib import Path

from host.agent import MAX_ROUNDS, run_agent
from host.llm_client import create_deepseek_client
from host.tool_adapter import to_openai_tools
from mcp_client import McpStdioClient


def main():
    # Windows 控制台可能默认使用 GBK，避免输出模型回答时出现编码异常。
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    project_dir = Path(__file__).resolve().parent
    server_command = [sys.executable, str(project_dir / "mcp_server.py")]

    # 退出时依次关闭 Server 子进程和模型 HTTP 客户端。
    with create_deepseek_client() as llm_client, McpStdioClient(
        server_command, cwd=str(project_dir)
    ) as mcp_client:
        discovered_tools = mcp_client.list_tools()
        llm_tools = to_openai_tools(discovered_tools)
        print("[mcp] server = {}".format(mcp_client.server_info))
        print("[mcp] tools/list = {}".format(
            [tool["name"] for tool in discovered_tools]))

        messages = [{"role": "user", "content":
                     "帮我分析当前设备的音频状态：谁持有音频焦点？"
                     "有哪些音频流线程在跑、有没有 underrun？"
                     "当前声音从哪个设备输出？"}]

        answer, reason, messages = run_agent(
            messages, llm_client, mcp_client, llm_tools)
        print(answer)

        if reason == "budget_exhausted":
            print("\n" + "=" * 60)
            print(f"[warn] 因轮次预算({MAX_ROUNDS})耗尽而强制收尾，以上回答可能不完整")
            try:
                if input("是否追加预算继续分析？(y/N): ").strip().lower() == "y":
                    answer, reason, messages = run_agent(
                        messages, llm_client, mcp_client, llm_tools, resume=True)
                    print(answer)
                    if reason == "budget_exhausted":
                        print("\n[warn] 追加预算后仍未收敛，建议拆解问题或精简工具结果")
            except EOFError:
                pass


if __name__ == "__main__":
    main()
