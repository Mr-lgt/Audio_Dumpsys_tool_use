"""工具白名单。协议名称与处理函数显式绑定，避免发现列表与实际分发不一致。"""

import json

from .audio_devices import get_audio_devices
from .audio_focus import get_audio_focus
from .audio_routes import get_audio_routes
from .audio_streams import get_audio_streams

# 只注册无参数、只读的诊断操作。模型只能选择名称，不能传入 ADB 命令。
_TOOLS = {
    "get_audio_focus": (
        get_audio_focus,
        "查询当前音频焦点持有者（system_server 焦点栈栈顶）。"
        "用于回答'谁在占用音频焦点/谁在播放'类问题。"
    ),
    "get_audio_streams": (
        get_audio_streams,
        "查询 AudioFlinger 全部音频流线程（audioserver native 层）：每个 Output/Input 线程的采样率、格式、声道数、flags、活跃 track 数、underrun 计数；每个线程带 active 标记（true=正在运行），并有 active_count 汇总。"
        "用于分析'哪些音频流在跑/是否欠载/活跃线程数'。"
    ),
    "get_audio_routes": (
        get_audio_routes,
        "查询 AudioPolicy 当前实际路由（audioserver native 层）：Audio Patches 的 sink 表示声音当前真正从哪个设备输出（如 AUDIO_DEVICE_OUT_SPEAKER），以及已打开 Output 上挂的 AudioTrack 客户端（uid/usage/状态）。"
        "回答'现在声音从哪个设备出/哪条通路打开着'时用这个，不要用 get_audio_devices。"
    ),
    "get_audio_devices": (
        get_audio_devices,
        "查询系统可用的音频输入/输出设备端口列表（AudioPolicy 可用设备）。"
        "每个设备带 active 标记：true=当前正被 Audio Patch 使用（即正在播放/录制用的设备），false=仅可用但未使用。"
        "回答'现在声音从哪个设备出'时优先看 active=true 的设备，并结合 get_audio_routes 确认。"
    ),
}


def list_tools() -> list:
    """生成 MCP 工具定义。模型所需的 Function Calling 格式由 Host 转换。"""
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": {"type": "object", "properties": {}, "required": []},
            "annotations": {"readOnlyHint": True},
        }
        for name, (_, description) in _TOOLS.items()
    ]


def run_local_tool(name: str) -> str:
    """只执行已注册的处理函数，沿用原有 JSON 文本返回格式。"""
    entry = _TOOLS.get(name)
    if entry is None:
        return json.dumps({"error": f"unknown tool: {name}"})
    handler, _ = entry
    return handler()
