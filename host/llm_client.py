"""DeepSeek 配置与连接。只在创建真实客户端时加载模型 SDK。"""

import os
from pathlib import Path

MODEL = "deepseek-chat"
_ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def create_deepseek_client():
    """Host 才需要模型密钥；MCP Server 不需要、也不应该持有它。"""
    import httpx
    from dotenv import dotenv_values
    from openai import OpenAI

    # 仅读取配置，不写入进程环境，避免 .env 密钥被子进程继承。
    config = dotenv_values(_ENV_PATH)
    api_key = os.environ.get("DEEPSEEK_API_KEY") or config.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("请在项目 .env 文件或环境变量中设置 DEEPSEEK_API_KEY")
    return OpenAI(
        api_key=api_key,
        base_url="https://api.deepseek.com",  # DeepSeek 兼容 OpenAI 协议
        # 强制直连，禁用失效的系统代理。
        http_client=httpx.Client(trust_env=False),
    )
