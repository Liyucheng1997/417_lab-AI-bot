"""打包自检：MyAIBot.exe --selftest。

语音操控用到好几个带原生 DLL 的库（识别引擎、麦克风、回声消除、MP3 解码），打包时少带一个文件，
要到用户按下麦克风才会发现。发布前跑一遍这个：逐项试一下，结果写到 data/selftest.log，全过退出码为 0。
不开麦克风、不出声、不联网、不碰桌面。
"""
from __future__ import annotations

import io
import sys
import time
import traceback

from ..config import DATA_DIR, ROOT


def _checks():
    import numpy as np

    def recognizer():
        import sherpa_onnx
        from . import models, stt
        if not models.available():
            return f"sherpa-onnx {sherpa_onnx.__version__}（{ROOT / 'voice'} 里还没有模型，只验证了能导入）"
        t = time.perf_counter()
        text = stt.transcribe(np.zeros(16000, dtype=np.float32))
        stt._vad()
        return f"识别器和 VAD 都能加载，认 1 秒静音用了 {(time.perf_counter() - t) * 1000:.0f} ms，结果 {text!r}"

    def microphone():
        import sounddevice as sd
        ins = [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0]
        return f"PortAudio 正常，{len(ins)} 个输入设备"

    def echo():
        import soundcard as sc
        from livekit import rtc
        apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True, high_pass_filter=True)
        frame = rtc.AudioFrame(bytearray(320), 16000, 1, 160)
        apm.process_reverse_stream(rtc.AudioFrame(bytearray(320), 16000, 1, 160))
        apm.process_stream(frame)
        return f"回声消除能处理一帧；默认扬声器「{sc.default_speaker().name}」"

    def online_voice():
        import certifi
        import edge_tts  # noqa: F401
        import soundfile as sf
        if "MP3" not in sf.available_formats():
            raise RuntimeError("libsndfile 不支持 MP3")
        open(certifi.where(), "rb").close()
        return f"edge-tts 能导入，libsndfile {sf.__libsndfile_version__} 能解 MP3，根证书在"

    def system_voice():
        import pythoncom
        from . import tts
        pythoncom.CoInitialize()
        sp = tts.Speaker.__new__(tts.Speaker)
        sp.voice_name, sp.rate = "", 3
        return "Windows 语音：" + sp._make_sapi().Voice.GetDescription()

    def local_commands():
        from .intents import Local
        loc = Local(lambda n: None, lambda n: None)
        got = [(loc.parse(t) or type("N", (), {"kind": None})).kind for t in ("复制。", "往下滚", "今天天气怎么样")]
        if got != ["keys", "scroll", None]:
            raise RuntimeError(f"口令解析结果不对：{got}")
        return "口令解析正常"

    def agent():
        from ..config import Config
        from .agent import VoiceAgent
        opts = VoiceAgent(Config.load(), lambda k, d: None, None, lambda t: "")._options()
        return f"语音模型 {opts.model}，{len(opts.allowed_tools)} 个工具，会话不落盘：{'no-session-persistence' in opts.extra_args}"

    return [("识别引擎", recognizer), ("麦克风", microphone), ("回声消除", echo), ("在线语音", online_voice),
            ("系统语音", system_voice), ("本机口令", local_commands), ("模型会话", agent)]


def run() -> int:
    DATA_DIR.mkdir(exist_ok=True)
    out = io.StringIO()
    failed = 0
    print(f"打包自检 {time.strftime('%Y-%m-%d %H:%M:%S')}  frozen={getattr(sys, 'frozen', False)}  {ROOT}", file=out)
    for name, check in _checks():
        try:
            print(f"OK   {name}：{check()}", file=out)
        except Exception:
            failed += 1
            print(f"FAIL {name}：\n{traceback.format_exc()}", file=out)
    print("全部通过" if not failed else f"{failed} 项失败", file=out)
    (DATA_DIR / "selftest.log").write_text(out.getvalue(), encoding="utf-8")
    return 1 if failed else 0
