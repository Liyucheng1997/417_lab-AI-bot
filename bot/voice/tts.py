"""说：把简短的回复念出来，外加开始 / 结束时的提示音。

两种声音：
- edge（默认）：微软的在线神经语音（Edge 浏览器「大声朗读」同款，晓晓 / 云希等），听起来接近真人。
  要联网，回复的文字会发到微软服务器合成；用的是 edge-tts 这个非官方的免费接口。
- system：Windows 自带的语音（离线、零延迟，但比较机械）。edge 出错或断网时自动退回这个。
"""
from __future__ import annotations

import asyncio
import io
import queue
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import numpy as np

ONECORE = r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech_OneCore\Voices"
PREFER = ["yaoyao", "xiaoxiao", "huihui", "kangkang"]  # Windows 自带的中文语音，按好听程度排
EDGE_VOICE = "zh-CN-XiaoxiaoNeural"
# 面板里能选的声音（微软在线语音）；"system" = Windows 自带的离线语音
VOICES = {"zh-CN-XiaoxiaoNeural": "晓晓", "zh-CN-XiaoyiNeural": "晓伊", "zh-CN-YunxiNeural": "云希",
          "zh-CN-YunjianNeural": "云健", "zh-CN-YunyangNeural": "云扬"}
FEMALE = {"zh-CN-XiaoxiaoNeural", "zh-CN-XiaoyiNeural"}
EDGE_TIMEOUT = 6.0       # 一句话发出去这么久还没有声音回来就算失败（实测第一块声音 1.2–3.3 秒到）
EDGE_RETRY_AFTER = 60.0  # 在线语音连着失败两次后，这么久之内直接用 Windows 语音（不让每句话都白等）
SENTENCE = re.compile(r"[^。！？!?；;\n]+[。！？!?；;\n]*")


def _clean(text: str) -> str:
    """去掉不该念出来的东西：markdown 符号、链接、代码块。"""
    text = re.sub(r"```[\s\S]*?```", "", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"[*_`#>|]+", "", text)
    return re.sub(r"[ \t]+", " ", text).strip()


def _sentences(text: str) -> list[str]:
    """按句子切开：第一句合成好就先念，后面的边念边合成。太短的并到前一句（一句一个请求，别太碎）。"""
    out: list[str] = []
    for part in SENTENCE.findall(text):
        part = part.strip()
        if not part:
            continue
        if out and len(out[-1]) < 12:
            out[-1] += part
        else:
            out.append(part)
    return out


class Speaker:
    def __init__(self, on_state: Callable[[bool], None] | None = None, engine: str = "edge",
                 edge_voice: str = "", system_voice: str = "", rate: int = 3):
        self.on_state = on_state
        self.engine = engine if engine in ("edge", "system") else "edge"
        self.edge_voice = edge_voice or EDGE_VOICE
        self.voice_name = system_voice
        self.rate = rate
        self.speaking = False
        self.ok = True
        self._q: queue.Queue = queue.Queue()
        self._cancel = threading.Event()
        self._sapi = None
        self._rest = ""              # 在线语音半路失败时，还没念的那部分
        self._edge_down_until = 0.0
        self._edge_fails = 0         # 在线语音连着失败了几次
        self._cache: dict[str, np.ndarray] = {}        # 「好了」这种常说的短句，合成一次就记住
        # 通道要够多：主人连着说几句时，被打断的那几条回复的合成请求还没收尾，新回复不能排在它们后面干等
        # （以前只有 2 个：排队等满 5 秒就被当成「在线语音没回应」，退回 Windows 语音，而且之后一分钟都是它）
        self._pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="voice-synth")
        self._live: set = set()      # 正在合成、还可能要念的句子；stop() 时全部作废
        threading.Thread(target=self._run, daemon=True, name="voice-speak").start()

    def say(self, text: str) -> None:
        text = _clean(text)
        if text and self.ok:
            self._q.put(text)

    def stop(self) -> None:
        """马上闭嘴（主人开口了、按了停止）。"""
        while not self._q.empty():
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
        self._cancel.set()
        for clip in list(self._live):   # 还在合成的那几句不要了：让请求马上收尾，把通道让出来
            clip.dropped.set()

    def close(self) -> None:
        self.stop()
        self._q.put(None)

    def set_voice(self, engine: str, edge_voice: str = "") -> None:
        """换一个声音。正在念的先停下；记住的短句是旧声音合成的，全部作废。"""
        self.stop()
        self.engine = engine if engine in ("edge", "system") else "edge"
        self.edge_voice = edge_voice or self.edge_voice
        self._cache.clear()
        self._edge_down_until = 0.0
        self._edge_fails = 0

    def _set(self, on: bool) -> None:
        if on != self.speaking:
            self.speaking = on
            if self.on_state:
                try:
                    self.on_state(on)
                except Exception:
                    pass

    # ------------------------------------------------------------ 微软在线语音
    # 微软那边第一块音频通常 0.8 秒左右才到（和句子长短无关），之后来得比播放快得多。所以：
    # 边下载边播（不等整句合成完）；念这一句时就去取下一句；常说的短句合成一次就记住，下次立刻出声。
    @staticmethod
    def _key(sentence: str) -> str:
        return re.sub(r"[。.!！\s]+$", "", sentence)

    def _fetch(self, sentence: str, keep: bool = False) -> queue.Queue:
        """开始合成一句话，马上返回一个队列：里面陆续出现 MP3 数据块，最后是 None（完了）或异常。
        缓存里有的话，队列里直接就是整段 PCM。keep=True：stop() 也不作废（预先合成常用短句用）。"""
        out: queue.Queue = queue.Queue()
        out.dropped = threading.Event()   # 不要了
        out.started = None                # 请求真正发出去的时刻（在通道里排队的时间不算超时）
        hit = self._cache.get(self._key(sentence))
        if hit is not None:
            out.put(hit)
            return out
        voice = self.edge_voice

        def run() -> None:
            import edge_tts

            async def go() -> None:
                talk = edge_tts.Communicate(sentence, voice, rate="+6%", connect_timeout=4,
                                            receive_timeout=int(EDGE_TIMEOUT), max_retries=0)
                async for chunk in talk.stream():
                    if chunk["type"] == "audio":
                        out.put(chunk["data"])

            async def watched() -> None:
                task = asyncio.ensure_future(go())
                deadline = time.monotonic() + EDGE_TIMEOUT + 6
                while not task.done():
                    if out.dropped.is_set() or time.monotonic() > deadline:
                        task.cancel()
                        break
                    await asyncio.wait({task}, timeout=0.1)
                await task
            try:
                if out.dropped.is_set():
                    raise RuntimeError("不要了")
                out.started = time.monotonic()
                asyncio.run(watched())
                out.put(None)
            except BaseException as e:   # 包括被取消（CancelledError 不是 Exception）
                out.put(e if isinstance(e, Exception) else RuntimeError("合成被取消或超时"))
            finally:
                self._live.discard(out)
        if not keep:
            self._live.add(out)
        self._pool.submit(run)
        return out

    @staticmethod
    def _decode(mp3: bytes) -> np.ndarray:
        import soundfile as sf
        pcm, rate = sf.read(io.BytesIO(mp3), dtype="float32", always_2d=False)
        if rate != 24000:
            raise RuntimeError(f"意外的采样率 {rate}")
        return pcm.mean(axis=1) if pcm.ndim > 1 else pcm

    def _play(self, clip: queue.Queue, sentence: str, out) -> bool:
        """把一句话边收边播。out(pcm) 负责出声，返回 False 表示被打断了。
        这一句一点声音都没出来就失败的话抛异常（调用方改用 Windows 语音）。"""
        mp3 = bytearray()
        pcm = np.zeros(0, dtype=np.float32)
        start = None            # 从哪个采样开始播（跳过开头的静音）
        played = 0
        final = False
        waiting = time.monotonic()
        while not final:
            if self._cancel.is_set():
                return False
            try:
                item = clip.get(timeout=0.05)
            except queue.Empty:
                # 从请求真正发出去算起；一直没轮到发（不该发生）也不能无限等
                sent = getattr(clip, "started", None)
                now = time.monotonic()
                if not mp3 and ((sent and now - sent > EDGE_TIMEOUT) or now - waiting > EDGE_TIMEOUT * 2):
                    raise TimeoutError(f"在线语音迟迟没有回应（请求发出 {now - sent:.1f} 秒）" if sent
                                       else "在线语音迟迟没有回应（请求一直没发出去）")
                continue
            got = False
            while True:   # 把已经到了的都拿出来，一起解码
                if isinstance(item, np.ndarray):
                    pcm, start, final = item, 0, True
                elif item is None:
                    final = True
                elif isinstance(item, Exception):
                    if start is None:
                        raise item
                    final = True   # 念到一半断了：把已经收到的念完
                else:
                    mp3 += item
                    got = True
                if final:
                    break
                try:
                    item = clip.get_nowait()
                except queue.Empty:
                    break
            if got:
                try:
                    pcm = self._decode(bytes(mp3))
                except Exception:
                    if final:
                        raise
                    continue   # 数据还不够解码：等下一块
            if start is None:
                loud = np.nonzero(np.abs(pcm) > 0.004)[0]
                if not len(loud):
                    if final:
                        return True
                    continue
                start = played = max(0, int(loud[0]) - 1200)
            end = len(pcm)
            if final:
                if mp3:   # 掐掉结尾的静音，句子之间不拖；短句记进缓存
                    loud = np.nonzero(np.abs(pcm) > 0.004)[0]
                    end = min(len(pcm), int(loud[-1]) + 3600) if len(loud) else end
                    if len(sentence) <= 16 and len(self._cache) < 300:
                        self._cache[self._key(sentence)] = pcm[start:end].copy()
            else:
                end -= 2400   # 最后两帧要等后面的数据到了才解得准，先留着
            for at in range(played, end, 2400):   # 0.1 秒一块：随时可以打断
                if self._cancel.is_set():
                    return False
                out(pcm[at:min(at + 2400, end)])
            played = max(played, end)
        return True

    def _say_edge(self, text: str) -> bool:
        """念完（或被打断）返回 True；合成失败返回 False（调用方改用 Windows 语音，从没念的地方接着念）。"""
        import sounddevice as sd
        parts = _sentences(text) or [text]
        clips = [self._fetch(parts[0])]
        stream = None

        def out(pcm: np.ndarray) -> None:
            nonlocal stream
            if stream is None:
                stream = sd.OutputStream(samplerate=24000, channels=1, dtype="float32")
                stream.start()
                self._set(True)
            stream.write(pcm.reshape(-1, 1))

        try:
            for i, part in enumerate(parts):
                if i + 1 < len(parts):
                    clips.append(self._fetch(parts[i + 1]))   # 念这句的时候就去取下一句
                try:
                    if not self._play(clips[i], part, out):
                        if stream is not None:
                            stream.abort()
                        return True
                    self._edge_fails = 0
                except Exception as e:
                    # 偶尔一次失败：这条回复剩下的用 Windows 语音念完，下一条照样先试在线语音。
                    # 连着两次才认为它真的不通，歇一分钟
                    self._edge_fails += 1
                    if self._edge_fails >= 2:
                        self._edge_down_until = time.monotonic() + EDGE_RETRY_AFTER
                    print(f"在线语音合成失败，这次改用 Windows 语音（连着第 {self._edge_fails} 次）：{e!r}")
                    self._rest = "".join(parts[i:])
                    return False
            if stream is not None:
                stream.stop()   # 等缓冲里的声音放完
            return True
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def warm(self, phrases: list[str]) -> None:
        """提前把常说的短句合成好（后台进行），到时候不用等网络。"""
        if self.engine != "edge":
            return

        def run() -> None:
            for p in phrases:
                if self._key(p) in self._cache or time.monotonic() < self._edge_down_until:
                    continue
                try:
                    self._play(self._fetch(p, keep=True), p, lambda pcm: None)   # 不出声，只为了进缓存
                except Exception as e:
                    print(f"预先合成「{p}」失败：{e!r}")
                    return
        threading.Thread(target=run, daemon=True, name="voice-warm").start()

    # ------------------------------------------------------------ Windows 自带语音
    def _make_sapi(self):
        import win32com.client
        v = win32com.client.Dispatch("SAPI.SpVoice")
        tokens = []
        try:  # Win10/11 的新语音（OneCore）比老的 Desktop 语音自然
            cat = win32com.client.Dispatch("SAPI.SpObjectTokenCategory")
            cat.SetId(ONECORE, False)
            tokens += list(cat.EnumerateTokens())
        except Exception:
            pass
        tokens += list(v.GetVoices())
        want = [self.voice_name.lower()] if self.voice_name else PREFER
        pick = None
        for w in want:
            pick = next((t for t in tokens if w in t.GetDescription().lower()), None)
            if pick:
                break
        if pick is None:  # 随便一个中文语音
            pick = next((t for t in tokens if "chinese" in t.GetDescription().lower()), None)
        if pick is not None:
            try:
                v.Voice = pick
            except Exception:
                pass
        v.Rate = self.rate
        return v

    def _say_sapi(self, text: str) -> None:
        if self._sapi is None:
            self._sapi = self._make_sapi()
        v = self._sapi
        v.Speak(text, 1 | 2)  # 异步 + 打断上一句
        self._set(True)
        while not v.WaitUntilDone(40):
            if self._cancel.is_set():
                v.Speak("", 1 | 2)
                break

    # ------------------------------------------------------------ 朗读线程
    def _run(self) -> None:
        import pythoncom
        pythoncom.CoInitialize()
        while True:
            text = self._q.get()
            if text is None:
                break
            self._cancel.clear()
            self._rest = text
            try:
                done = False
                if self.engine == "edge" and time.monotonic() >= self._edge_down_until:
                    done = self._say_edge(text)
                if not done and not self._cancel.is_set():
                    self._say_sapi(self._rest)
            except Exception as e:
                print("朗读出错：", repr(e))
            if self._q.empty():
                self._set(False)


# ---------------------------------------------------------------- 提示音
def _tone(freqs: list[float], ms: int = 75, vol: float = 0.12, rate: int = 44100) -> np.ndarray:
    parts = []
    for f in freqs:
        n = int(rate * ms / 1000)
        t = np.arange(n) / rate
        env = np.minimum(1, np.minimum(t / 0.008, (t[-1] - t) / 0.03))  # 淡入淡出，不爆音
        parts.append(np.sin(2 * np.pi * f * t) * env * vol)
    return np.concatenate(parts).astype(np.float32)


CHIMES = {"on": [660, 880], "off": [880, 587], "done": [990], "deny": [330, 262]}


def chime(kind: str) -> None:
    try:
        import sounddevice as sd
        sd.play(_tone(CHIMES[kind]), 44100)
    except Exception:
        pass
