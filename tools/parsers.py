"""纯文本解析器，不访问设备或文件，可直接用历史 dump 回放。"""

import re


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
