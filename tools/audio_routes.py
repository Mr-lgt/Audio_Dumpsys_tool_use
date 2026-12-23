from .artifacts import fetch_and_save
from .parsers import parse_policy_outputs, parse_policy_patches


def get_audio_routes() -> str:
    """工具实现：AudioPolicy 路由 patches + 已打开 outputs 及其客户端"""
    def parse(raw):
        return {"patches": parse_policy_patches(raw),
                "outputs": parse_policy_outputs(raw)}
    return fetch_and_save("policy", "audio_policy_routes", parse)
