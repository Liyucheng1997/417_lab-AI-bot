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

    def voiceprint():
        import sherpa_onnx
        from . import models, voiceprint as vp
        if not models.speaker_available():
            sherpa_onnx.SpeakerEmbeddingExtractorConfig(model="x", num_threads=1, provider="cpu")
            return "声纹模型还没下载（第一次录声纹时下），只验证了能导入"
        rng = np.random.default_rng(0)
        t = np.arange(16000 * 3) / 16000
        sound = (np.sin(2 * np.pi * 140 * t) * (1 + 0.5 * np.sin(2 * np.pi * 3 * t)) * 0.2 + rng.standard_normal(len(t)) * 0.02).astype(np.float32)
        v = vp.embed(vp.speech(sound))
        if v is None or abs(float(v @ v) - 1) > 1e-3:
            raise RuntimeError("声纹向量算不出来")
        if not 0.3 <= vp.threshold_for(0.78) <= 0.4:   # 主人实测：录的时候 0.78，平时说话 0.46～0.49
            raise RuntimeError("声纹门槛定得太高，会把主人自己拦在外面")
        return f"声纹模型能加载，3 秒的声音算出 {len(v)} 维的声纹"

    def microphone():
        import sounddevice as sd
        ins = [d["name"] for d in sd.query_devices() if d["max_input_channels"] > 0]
        return f"PortAudio 正常，{len(ins)} 个输入设备"

    def echo():
        import soundcard as sc
        from . import stt
        ec = stt.EchoCanceller(capture=False)   # 不真的去录扬声器，喂半秒假的进去走一遍
        rng = np.random.default_rng(0)
        n = 0
        for i in range(50):
            sound = (rng.standard_normal(160) * 0.1).astype(np.float32)
            ec.feed(i * 0.01 + 0.06, sound)
            words, voice = ec.process(sound * 0.5, i * 0.01, i * 0.01 + 0.06)
            n += len(words)
            if len(words) != len(voice):
                raise RuntimeError("两路输出不一样长")
        if not n:
            raise RuntimeError("回声消除没有输出")
        return f"回声消除能处理（半秒进去，出来 {n / 16000:.2f} 秒）；默认扬声器「{sc.default_speaker().name}」"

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
        from . import sound
        if not sound.OK:
            raise RuntimeError("拼音库没带上，口令不能按读音匹配")
        got = [(loc.parse(t) or type("N", (), {"label": None})).label for t in ("往下棍", "英亮调小一点", "山除", "电影")]
        if got != ["向下滚", "音量 −", None, None]:
            raise RuntimeError(f"按读音匹配的结果不对：{got}")
        return "口令解析正常，同音错字（往下棍、英亮调小一点）也认得出"

    def agent():
        from ..config import Config
        from .agent import VoiceAgent
        opts = VoiceAgent(Config.load(), lambda k, d: None, None, lambda t: "")._options()
        from .agent import Transcript
        notes = Transcript()
        notes.add("打开微信", ["打开 微信"], "好了。")
        again = VoiceAgent(Config.load(), lambda k, d: None, None, lambda t: "", notes)
        if "打开微信" not in again._history() or again._options().system_prompt != opts.system_prompt:
            raise RuntimeError("之前的对话记录要放在第一句话里带过去，提示词本身不能变（变了就命中不了缓存）")
        if "strict-mcp-config" not in opts.extra_args:
            raise RuntimeError("语音会话不该加载 claude.ai 的连接器")
        from .tidy import Tidy, check
        tidy = Tidy(Config.load())._options()
        if check("打开微性", "打开微信") != "打开微信" or check("你好", "你好") is not None:
            raise RuntimeError("整理口语的结果检查不对")
        if check("听得到吗", "听到了，您说。") or check("能听到我说话吗", "听到了，您说。") or check("你好", "你好呀，有什么事？"):
            raise RuntimeError("整理口语的小模型回答了主人的话，却没被拦下")
        return (f"语音模型 {opts.model}，{len(opts.allowed_tools)} 个工具，会话不落盘：{'no-session-persistence' in opts.extra_args}；"
                f"整理口语用 {tidy.model}")

    def vault():
        """密码库：在临时文件夹里建一个库，走一遍加密、解锁、验证码、识别二维码；不碰主人的库和剪贴板。"""
        import tempfile
        from pathlib import Path
        import qrcode
        from ..vault import Vault, VaultError, totp
        if totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", 8, 30, "SHA1", 59) != "94287082":   # RFC 6238 附录 B
            raise RuntimeError("两步验证码算得不对")
        with tempfile.TemporaryDirectory() as d:
            v = Vault(path=Path(d) / "vault.json")
            v.create("selftest-password")
            img = qrcode.make("otpauth://totp/Test:me?secret=JBSWY3DPEHPK3PXP&issuer=Test").convert("RGB")
            if v.import_images([img])["added"] != 1:
                raise RuntimeError("没认出二维码")
            v.lock()
            try:
                v.unlock("wrong-password")
                raise RuntimeError("错的主密码也能打开")
            except VaultError:
                pass
            v.unlock("selftest-password")
            n = len(v.codes())
            v.lock()
        return f"加密、解锁、二维码、验证码正常（{n} 条）"

    return [("密码库", vault), ("识别引擎", recognizer), ("麦克风", microphone), ("回声消除", echo), ("声纹", voiceprint), ("在线语音", online_voice),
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
