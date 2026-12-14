"""
DeepSeek + MCP Demo：Android 音频状态查询助手

链路：Host 从 MCP Server 发现工具 -> DeepSeek 决定调用 -> MCP Server 通过 adb 抓 dumpsys
     -> MCP 结果回传 Host -> Host 交给模型生成自然语言回答

覆盖四个工具（三层音频 dump 分工）：
- get_audio_focus   : dumpsys audio               -> 焦点持有者（system_server）
- get_audio_streams : dumpsys media.audio_flinger -> 音频流线程/track/underrun（audioserver）
- get_audio_routes  : dumpsys media.audio_policy  -> 路由 patches + 已打开 outputs（audioserver）
- get_audio_devices : dumpsys media.audio_policy  -> 可用输入/输出设备（audioserver）

运行前：
1. pip install -r requirements.txt
2. 在项目 .env 文件或环境变量中设置 DEEPSEEK_API_KEY
3. PC 上可用 adb 且设备已连接（无设备时自动回退 mock 数据，先跑通 LLM 链路）

抓取产物：每次工具调用会把原始 dumpsys 与解析结果保存到 logs/ 目录
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

import httpx
from openai import OpenAI
from dotenv import dotenv_values

from mcp_client import McpStdioClient, to_openai_tools

# Windows 控制台默认 GBK，模型回答常含 emoji(⚠️等)会 print 崩溃，统一切到 UTF-8
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ---------------- DeepSeek 客户端 ----------------

def create_deepseek_client():
    """Host 才需要模型密钥；MCP Server 不需要、也不应该持有它。"""
    # 仅读取配置，不写入进程环境，避免 .env 密钥被子进程继承。
    config = dotenv_values(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))
    api_key = os.environ.get("DEEPSEEK_API_KEY") or config.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise RuntimeError("请在项目 .env 文件或环境变量中设置 DEEPSEEK_API_KEY")
    return OpenAI(
        api_key=api_key,
        base_url="https://api.deepseek.com",  # DeepSeek 兼容 OpenAI 协议
        # 强制直连，禁用失效的系统代理。
        http_client=httpx.Client(trust_env=False),
    )

# ---------------- 工具定义（由 MCP Server 通过 tools/list 对外发布）----------------

tools = [
    {
        "type": "function",
        "function": {
            "name": "get_audio_focus",
            "description": "查询当前音频焦点持有者（system_server 焦点栈栈顶）。"
                           "用于回答'谁在占用音频焦点/谁在播放'类问题。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_audio_streams",
            "description": "查询 AudioFlinger 全部音频流线程（audioserver native 层）："
                           "每个 Output/Input 线程的采样率、格式、声道数、flags、"
                           "活跃 track 数、underrun 计数；每个线程带 active 标记"
                           "（true=正在运行），并有 active_count 汇总。"
                           "用于分析'哪些音频流在跑/是否欠载/活跃线程数'。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_audio_routes",
            "description": "查询 AudioPolicy 当前实际路由（audioserver native 层）："
                           "Audio Patches 的 sink 表示声音当前真正从哪个设备输出"
                           "（如 AUDIO_DEVICE_OUT_SPEAKER），以及已打开 Output 上"
                           "挂的 AudioTrack 客户端（uid/usage/状态）。"
                           "回答'现在声音从哪个设备出/哪条通路打开着'时用这个，"
                           "不要用 get_audio_devices。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_audio_devices",
            "description": "查询系统可用的音频输入/输出设备端口列表（AudioPolicy 可用设备）。"
                           "每个设备带 active 标记：true=当前正被 Audio Patch 使用"
                           "（即正在播放/录制用的设备），false=仅可用但未使用。"
                           "回答'现在声音从哪个设备出'时优先看 active=true 的设备，"
                           "并结合 get_audio_routes 确认。",
            "parameters": {"type": "object", "properties": {}, "required": []},
        },
    },
]

# ---------------- 本地工具实现：真正的数据源在这里 ----------------

ADB = "adb"  # Windows 下若不在 PATH，请写 platform-tools 的完整路径

LOG_DIR = "logs"  # 抓取到的原始 dumpsys 输出与解析结果会落盘到这里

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


def dump_audio() -> str:
    """保留旧接口：等价 dump_service('audio')"""
    return dump_service("audio")


# ---------------- 解析器：audio_flinger（音频流）----------------

def parse_flinger_threads(dump: str) -> dict:
    """
    解析 audio_flinger 的 Output/Input thread 段：
        Output thread 0x..., name AudioOut_D, tid 2130, type 0 (MIXER):
          I/O handle: 13 / Standby: yes / Sample rate: 48000 Hz ...
          AudioStreamOut: 0x... flags 0x8000 (AUDIO_OUTPUT_FLAG_VOIP_RX)
          0 Tracks / Normal mixer raw underrun counters: partial=0 empty=0
    """
    threads = []
    cur = None
    for ln in dump.splitlines():
        m = re.match(r"(Output|Input) thread \S+, name (\S+), tid (\d+), type \d+ \((\w+)\)", ln)
        if m:
            if cur:
                threads.append(cur)
            cur = {
                "direction": m.group(1),      # Output / Input
                "thread_name": m.group(2),    # 如 AudioOut_D
                "tid": int(m.group(3)),
                "type": m.group(4),           # MIXER / DIRECT / RECORD ...
                "io_handle": None, "standby": None, "sample_rate": None,
                "format": None, "channels": None, "flags": None,
                "tracks": None, "underruns_partial": None, "underruns_empty": None,
            }
            continue
        if cur is None:
            continue
        s = ln.strip()
        kv = {
            r"I/O handle: (\d+)": "io_handle",
            r"Standby: (\w+)": "standby",
            r"Sample rate: (\d+)": "sample_rate",
            r"HAL format: \S+ \((\S+)\)": "format",
            r"Channel count: (\d+)": "channels",
            r"flags \S+ \((\S+)\)": "flags",
            r"(\d+) Tracks": "tracks",
        }
        for pat, field in kv.items():
            mm = re.search(pat, s)
            if mm and cur.get(field) is None:
                v = mm.group(1)
                cur[field] = v if field in ("standby", "format", "flags") else (
                    int(v) if field in ("io_handle", "sample_rate", "channels", "tracks") else v)
        mu = re.search(r"underrun counters: partial=(\d+) empty=(\d+)", s)
        if mu:
            cur["underruns_partial"] = int(mu.group(1))
            cur["underruns_empty"] = int(mu.group(2))
    if cur:
        threads.append(cur)
    # 活跃判定：未 standby 或有活跃 track（两条件任一满足即视为在跑）
    for t in threads:
        t["active"] = (t.get("standby") == "no") or bool(t.get("tracks") and t["tracks"] > 0)
    return {
        "threads": threads,
        "total": len(threads),
        "active_count": sum(1 for t in threads if t["active"]),
    }


# ---------------- 解析器：audio_policy（设备与路由）----------------

def parse_policy_devices(dump: str) -> dict:
    """
    解析 audio_policy 的 Available output/input devices 段：
        Available output devices (4):
          1. Port ID: 2; "Earpiece"; {AUDIO_DEVICE_OUT_EARPIECE, @:}
    """
    devices = {"output": [], "input": []}
    cur_kind = None
    for ln in dump.splitlines():
        m = re.match(r" Available (output|input) devices \((\d+)\):", ln)
        if m:
            cur_kind = m.group(1)
            continue
        if cur_kind is None:
            continue
        # 遇到下一个段头（1 空格缩进、以冒号结尾，如 " Hardware modules (4):"）即终止本段
        if re.match(r" \S.*:\s*$", ln):
            cur_kind = None
            continue
        dm = re.match(r'\s*\d+\. Port ID: (\d+); "([^"]*)"; \{(\w+)', ln)
        if dm:
            devices[cur_kind].append({
                "port_id": int(dm.group(1)),
                "name": dm.group(2),
                "type": dm.group(3),  # 如 AUDIO_DEVICE_OUT_SPEAKER
            })
    return devices


def parse_policy_patches(dump: str) -> list:
    """
    解析 audio_policy 的 Audio Patches 段（当前实际路由）：
        输出 patch: [src] Mix Port ID ... -> [sink] Device Port ID ... {TYPE}
        输入 patch: [src] Device Port ID ... {TYPE} -> [sink] Mix Port ID ...
    src/sink 中每一项统一两种形态：
        {"mix_port_id", "io_handle"}        (mix)
        {"device_port_id", "device"}        (device，如 AUDIO_DEVICE_OUT_SPEAKER)
    """
    patches = []
    cur = None
    for ln in dump.splitlines():
        if "Audio Patches (" in ln:
            continue
        hm = re.match(r"\s*\d+\. owner uid (\d+); handle\s*(\d+); af handle (\d+)", ln)
        if hm:
            if cur:
                patches.append(cur)
            cur = {"owner_uid": int(hm.group(1)), "handle": int(hm.group(2)),
                   "af_handle": int(hm.group(3)), "src": [], "sink": []}
            continue
        if cur is None:
            continue
        m = re.match(r"\s*\[(src|sink)\s*\d+\]\s*(Mix Port ID: (\d+); I/O handle: (\d+)|Device Port ID: (\d+); \{(\w+))", ln)
        if m:
            kind = m.group(1)                      # src / sink
            if m.group(3):                        # Mix Port
                item = {"mix_port_id": int(m.group(3)), "io_handle": int(m.group(4))}
            else:                                  # Device Port
                item = {"device_port_id": int(m.group(5)), "device": m.group(6)}
            cur[kind].append(item)
    if cur:
        patches.append(cur)
    return patches


def parse_policy_outputs(dump: str) -> list:
    """
    解析 audio_policy 的 Outputs 段（当前已打开的输出及挂在上面的 AudioTrack 客户端）：
        Outputs (6):
          2. Port ID: 6; I/O handle: 21; IOProfile name:primary output; Latency: 63; ...
             Devices: {AUDIO_DEVICE_OUT_SPEAKER, @:}
           - AudioTrack clients (4):
              1. Port ID: 29; Session ID: 41; uid 1001; State: Inactive
                 Attributes: { ... Usage: AUDIO_USAGE_... ...}
    """
    outputs = []
    cur = None
    client = None
    in_outputs = False
    for ln in dump.splitlines():
        if re.match(r" Outputs \((\d+)\):", ln):
            in_outputs = True
            continue
        if not in_outputs:
            continue
        if re.match(r" Inputs \(", ln):  # 进入 Inputs 段，结束
            break
        om = re.match(r'\s*\d+\. Port ID: (\d+); I/O handle: (\d+); IOProfile name:(.+?); Latency: (\d+); (\S+) \((\S+)\)', ln)
        if om:
            if cur:
                outputs.append(cur)
            client = None
            cur = {"port_id": int(om.group(1)), "io_handle": int(om.group(2)),
                   "profile": om.group(3), "latency_ms": int(om.group(4)),
                   "flags": om.group(6), "devices": None, "clients": []}
            continue
        if cur is None:
            continue
        s = ln.strip()
        dm = re.search(r"Devices: \{(\w+)", s)
        if dm:
            cur["devices"] = dm.group(1)
            continue
        if "AudioTrack clients" in s:
            client = "pending"  # 下一个 "N. Port ID:" 是 client
            continue
        if client == "pending":
            cm = re.match(r"\d+\. Port ID: (\d+); Session ID: (\d+); uid (\d+); State: (\w+)", s)
            if cm:
                client = {"port_id": int(cm.group(1)), "session": int(cm.group(2)),
                          "uid": int(cm.group(3)), "state": cm.group(4), "usage": None}
                cur["clients"].append(client)
                continue
        if isinstance(client, dict):
            um = re.search(r"Usage: (\w+)", s)
            if um and client.get("usage") is None:
                client["usage"] = um.group(1)
    if cur:
        outputs.append(cur)
    return outputs


def _save_artifact(tag: str, content: str) -> str:
    """把抓取内容写入 logs/ 目录，返回文件路径（带时间戳，不覆盖旧文件）"""
    os.makedirs(LOG_DIR, exist_ok=True)
    path = os.path.join(LOG_DIR, f"{tag}_{datetime.now():%Y%m%d_%H%M%S}.txt")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def dump_audio() -> str:
    """保留旧接口：等价 dump_service('audio')"""
    return dump_service("audio")


def parse_focus_stack(dump: str) -> list:
    """
    解析 dumpsys audio 中 MediaFocusControl 的焦点栈段：
        Audio Focus stack entries (size=N ...):
          [0] source:... -- pack:com.xxx -- gain:GAIN_MEDIA -- usage=USAGE_MEDIA ...
          [1] ...
    栈顶（第一条）即当前焦点持有者。
    """
    lines = dump.splitlines()
    start = None
    for i, ln in enumerate(lines):
        if "Audio Focus stack entries" in ln:
            start = i + 1
            break
    if start is None:
        return []

    entries = []
    for ln in lines[start:]:
        s = ln.strip()
        if not s:
            continue
        is_indented = ln[0].isspace()  # 栈条目通常是缩进的
        # 兼容不同版本的行首："[0] source:..." / "source:..." / "src:..." / 直接 "pack:..."
        looks_like_entry = (
            s.startswith("[") or s.startswith("source:")
            or s.startswith("src:") or "pack:" in s
        )
        if not (is_indented or looks_like_entry):  # 顶格且不像条目 => 本段结束
            break
        if not looks_like_entry:
            continue
        pack = re.search(r"pack:\s*([^\s,\]]+)", s)
        gain = re.search(r"gain[=:]\s*([^\s,]+)", s)
        usage = re.search(r"usage[=:]\s*([^\s,]+)", s)
        entries.append({
            "package": pack.group(1) if pack else "unknown",
            "gain": gain.group(1) if gain else "unknown",
            "usage": usage.group(1) if usage else "unknown",
        })
    return entries


def get_audio_focus() -> str:
    """工具真实实现：读 Android 焦点栈并落盘；设备不可用时回退 mock 数据"""
    raw, err = None, None
    try:
        raw = dump_audio()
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
        print(f"[saved] {_save_artifact('dumpsys_audio', raw)}")
    print(f"[saved] {_save_artifact('focus_result', json.dumps(result, ensure_ascii=False, indent=2))}")

    return json.dumps(result, ensure_ascii=False)


_SAVED_RAW = {}  # key -> 已落盘的原始输出文本（同内容不重复落盘）


def _fetch_and_save(key: str, tag: str, parse):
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
        print(f"[saved] {_save_artifact(tag, raw)}")
    print(f"[saved] {_save_artifact(tag + '_parsed', json.dumps(payload, ensure_ascii=False, indent=2))}")
    return json.dumps(payload, ensure_ascii=False)


def get_audio_streams() -> str:
    """工具实现：AudioFlinger 音频流线程全景"""
    return _fetch_and_save("flinger", "audio_flinger", parse_flinger_threads)


def get_audio_routes() -> str:
    """工具实现：AudioPolicy 路由 patches + 已打开 outputs 及其客户端"""
    def parse(raw):
        return {"patches": parse_policy_patches(raw),
                "outputs": parse_policy_outputs(raw)}
    return _fetch_and_save("policy", "audio_policy_routes", parse)


def get_audio_devices() -> str:
    """
    工具实现：可用输入/输出设备端口列表，并按当前路由标注哪些正在使用。
    每个设备带 active 标记：true = 当前正被 Audio Patch 使用（正在播放/录制）。
    """
    def parse(raw):
        devs = parse_policy_devices(raw)
        patches = parse_policy_patches(raw)
        # 当前正在使用的设备 = patches 里出现的 OUT/IN 设备类型集合
        active_out = {s["device"] for p in patches for s in p["sink"] if "device" in s}
        active_in = {s["device"] for p in patches for s in p["src"] if "device" in s}
        for d in devs["output"]:
            d["active"] = d["type"] in active_out
        for d in devs["input"]:
            d["active"] = d["type"] in active_in
        return devs
    return _fetch_and_save("policy", "audio_policy_devices", parse)


def run_local_tool(name: str, args_json: str = "{}") -> str:
    """模型 -> 本地 的工具分发器"""
    handlers = {
        "get_audio_focus": lambda: get_audio_focus(),
        "get_audio_streams": lambda: get_audio_streams(),
        "get_audio_routes": lambda: get_audio_routes(),
        "get_audio_devices": lambda: get_audio_devices(),
    }
    fn = handlers.get(name)
    if fn is None:
        return json.dumps({"error": f"unknown tool: {name}"})
    try:
        args = json.loads(args_json or "{}")  # 当前工具均无参数，仅做合法校验
        assert isinstance(args, dict)
    except Exception:
        return json.dumps({"error": f"invalid arguments: {args_json}"})
    return fn()


# ---------------- 对话主循环（可复用、可续跑）----------------

MAX_ROUNDS = 8        # 防线1：轮次硬上限，到顶强制收尾（防死循环）
MAX_SAME_CALL = 2     # 防线3：同一工具+同样参数最多执行次数，超过不再执行

# 事前防线：告知预算，让模型自行规划调用顺序、避免浪费轮次
SYSTEM_PROMPT = (
    "你是 Android 音频状态分析助手。你本次最多可进行 {max_rounds} 轮工具调用，"
    "请合理规划调用顺序，信息足够时立即作答，不要浪费轮次。"
    "若最终信息仍不足，必须基于已有信息作答，"
    "并明确说明哪些部分未能核实，禁止编造。"
)

# 事中防线：预算耗尽时的降级指令（带标记便于续跑时清理）
BUDGET_NOTE_MARK = "[[BUDGET_NOTE]]"
BUDGET_NOTE = (
    BUDGET_NOTE_MARK
    + " 工具调用预算已用完，本轮起不再提供工具。"
      "请立即基于已获得的信息给出最终回答；"
      "未能核实的内容必须明确标注'未验证'，不要编造。"
)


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
            "content": f"已追加 {max_rounds} 轮工具调用预算，可继续调用工具或直接作答。",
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

        kwargs = dict(model="deepseek-chat", messages=messages)
        if not last_round:
            # 工具不是 Host 硬编码提供的，而是通过 MCP tools/list 发现后转换得到。
            kwargs["tools"] = llm_tools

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
                "tool_call_id": tc.id,
                "content": result,      # 工具结果回传，模型据此作答
            })


if __name__ == "__main__":
    project_dir = os.path.dirname(os.path.abspath(__file__))
    llm_client = create_deepseek_client()
    server_command = [sys.executable, os.path.join(project_dir, "mcp_server.py")]

    # Host 启动独立 MCP Server，并通过 stdio 完成初始化与工具发现。
    with McpStdioClient(server_command, cwd=project_dir) as mcp_client:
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
