from .artifacts import fetch_and_save
from .parsers import parse_flinger_threads


def get_audio_streams() -> str:
    """工具实现：AudioFlinger 音频流线程全景"""
    return fetch_and_save("flinger", "audio_flinger", parse_flinger_threads)
