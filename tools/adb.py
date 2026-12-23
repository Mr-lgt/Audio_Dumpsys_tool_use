"""按系统服务采集并缓存 dumpsys 原文。仅允许使用下方预定义命令。"""

import subprocess
import time

ADB = "adb"  # Windows 下若不在 PATH，请写 platform-tools 的完整路径

# 三层音频 dump 职责分层（对应 system_server / audioserver 两侧）：
#   audio              -> 焦点、音量、设备连接（Java 层 AudioService）
#   media.audio_flinger-> 音频流：output/input 线程、track、underrun（native 混音）
#   media.audio_policy -> 策略路由：设备、Audio Patches、已打开 outputs（native 策略）
DUMP_SERVICES = {
    "audio": "dumpsys audio",
    "flinger": "dumpsys media.audio_flinger",
    "policy": "dumpsys media.audio_policy",
}

# 快照缓存：同一服务在 TTL 内重复抓取时复用同一份输出。
# 目的：1) 省一次 adb 往返（policy dump 约 137KB）；
#      2) 一次 agent 循环里多个工具（如 routes/devices 共用 policy）
#         看到的是同一时刻的状态快照，交叉分析口径一致。
_DUMP_CACHE = {}      # key -> (抓取时刻 time.time(), 输出文本)
_DUMP_CACHE_TTL = 10.0  # 秒；需要强制刷新时可清空 _DUMP_CACHE


def dump_service(key: str) -> str:
    """按 key 从设备拉取对应 dumpsys 服务的全量输出（TTL 内复用缓存快照）"""
    now = time.time()
    hit = _DUMP_CACHE.get(key)
    if hit and (now - hit[0]) <= _DUMP_CACHE_TTL:
        print(f"[cache] 复用 {key} 快照（{now - hit[0]:.1f}s 前抓取）")
        return hit[1]
    r = subprocess.run(
        [ADB, "shell"] + DUMP_SERVICES[key].split(),
        capture_output=True, text=True,
        encoding="utf-8", errors="ignore", timeout=15,
    )
    if r.returncode != 0:
        raise RuntimeError(f"adb 执行失败: {r.stderr.strip()}")
    _DUMP_CACHE[key] = (now, r.stdout)
    return r.stdout
