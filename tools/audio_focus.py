"""焦点工具保留独立的返回格式，区分空焦点栈和采集失败。"""

import json

from .adb import dump_service
from .artifacts import save_artifact
from .parsers import parse_focus_stack


def get_audio_focus() -> str:
    """工具真实实现：读 Android 焦点栈并落盘；设备不可用时回退 mock 数据"""
    raw, err = None, None
    try:
        raw = dump_service("audio")
        stack = parse_focus_stack(raw)
    except Exception as e:  # adb 不存在 / 无设备 / 超时
        stack, err = [], str(e)

    if err is not None:
        # 设备不可用：回退 mock 数据，方便先跑通 LLM 链路
        stack = [{
            "package": "com.example.mockmusic",
            "gain": "GAIN_MEDIA",
            "usage": "USAGE_MEDIA",
            "note": f"mock 数据（设备不可用: {err}）",
        }]
        current = stack[0]
    else:
        current = stack[0] if stack else None  # 真机且栈为空 => 如实返回 null

    result = {
        "current_holder": current,  # 栈顶 = 当前持有者
        "stack_size": len(stack),
        "stack": stack,
        "error": err,
    }

    # 落盘：原始 dumpsys + 本次解析结果（回答"日志保存到哪"）
    if raw is not None:
        print(f"[saved] {save_artifact('dumpsys_audio', raw)}")
    print(f"[saved] {save_artifact('focus_result', json.dumps(result, ensure_ascii=False, indent=2))}")

    return json.dumps(result, ensure_ascii=False)
