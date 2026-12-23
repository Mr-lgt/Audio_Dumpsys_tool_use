from .artifacts import fetch_and_save
from .parsers import parse_policy_devices, parse_policy_patches


def get_audio_devices() -> str:
    """
    工具实现：可用输入/输出设备端口列表，并按当前路由标注哪些正在使用。
    active 只按设备类型匹配 Patch，无法区分同类型的多个车载 BUS 端口。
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
    return fetch_and_save("policy", "audio_policy_devices", parse)
