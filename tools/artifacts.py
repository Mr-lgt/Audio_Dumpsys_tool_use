"""保存诊断证据。路由和设备共用 policy 原文，只对相同服务的原文去重。"""

import json
import os
from datetime import datetime

from .adb import dump_service

LOG_DIR = "logs"  # 抓取到的原始 dumpsys 输出与解析结果会落盘到这里


def save_artifact(tag: str, content: str) -> str:
    """把抓取内容写入 logs/ 目录，返回文件路径（带时间戳）"""
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{tag}_{datetime.now():%Y%m%d_%H%M%S}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


_SAVED_RAW = {}  # key -> 已落盘的原始输出文本（同内容不重复落盘）


def fetch_and_save(key: str, tag: str, parse):
    """通用流程：抓取 dumpsys -> 解析 -> 落盘（原始去重+结果）-> 返回 JSON 字符串"""
    try:
        raw = dump_service(key)
        result = parse(raw)
        err = None
    except Exception as e:  # adb 不存在 / 无设备 / 超时
        raw, result, err = None, None, str(e)
    payload = {"result": result, "error": err}
    if raw is not None and _SAVED_RAW.get(key) != raw:
        _SAVED_RAW[key] = raw
        print(f"[saved] {save_artifact(tag, raw)}")
    print(f"[saved] {save_artifact(tag + '_parsed', json.dumps(payload, ensure_ascii=False, indent=2))}")
    return json.dumps(payload, ensure_ascii=False)
