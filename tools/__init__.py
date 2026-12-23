"""音频诊断工具包。Server 通过这两个入口发现和调用工具。"""

from .registry import list_tools, run_local_tool

__all__ = ["list_tools", "run_local_tool"]
