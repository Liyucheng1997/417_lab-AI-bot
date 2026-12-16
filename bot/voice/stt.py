"""听：麦克风 → Silero VAD（有没有人在说话）→ SenseVoice（说了什么）。全程本机离线。

SenseVoice 不是流式模型，但它很快（几秒的话几十毫秒就认完），所以用「假流式」：
说话期间每 0.2 秒把目前录到的整段重认一遍，当作「正在听到的字」；VAD 判断说完了，再认一遍作为定稿。
"""
from __future__ import annotations

import collections
import queue
import threading
import time
from typing import Callable

import numpy as np

from . import models

RATE = 16000
PARTIAL_EVERY = 0.2   # 说话期间多久出一次「正在听到的字」
MIN_SILENCE = 0.25    # 停顿多久算一句说完（再长的停顿由 session 决定要不要接着等）
MAX_SPEECH = 15.0

Emit = Callable[[str, dict], None]

_recognizers: dict[str, object] = {}
_rec_lock = threading.Lock()


def recognizer(language: str = "zh"):
    """SenseVoice 识别器；加载一次要 1 秒左右，之后一直留在内存里（约 300 MB）。"""
    with _rec_lock:
        rec = _recognizers.get(language)
        if rec is None:
            import sherpa_onnx
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(models.ASR_MODEL), tokens=str(models.ASR_TOKENS),
                num_threads=4, language=language, use_itn=True)
            _recognizers[language] = rec
        return rec


def transcribe(samples: np.ndarray, language: str = "zh") -> str:
    rec = recognizer(language)
    stream = rec.create_stream()
    stream.accept_waveform(RATE, samples)
    rec.decode_stream(stream)
    return stream.result.text.strip()


def _vad():
    import sherpa_onnx
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(models.VAD_MODEL)
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = MIN_SILENCE
    cfg.silero_vad.min_speech_duration = 0.2
    cfg.silero_vad.max_speech_duration = MAX_SPEECH
    cfg.sample_rate = RATE
    return sherpa_onnx.VoiceActivityDetector(cfg, buffer_size_in_seconds=60), cfg.silero_vad.window_size


class EchoCanceller:
    """不听电脑自己放的声音：把扬声器正在播放的内容从麦克风信号里消掉，只留下人说的话。

    电脑放视频、音乐、会议时，麦克风会把扬声器的声音也收进去，里面的人声就被当成了主人的指令。
    这里另开一路录「电脑正在播放的声音」（WASAPI 回环，录的是送去扬声器的数字信号，不经过空气），
    当作参考交给 WebRTC 的回声消除（AEC3，视频会议软件用的那一套）。实测能把麦克风里的电脑声音压掉 30 dB，
    而主人同时说的话照样认得出来。戴耳机时本来就没有回声，开着也没有副作用。
    """
    FRAME = RATE // 100   # 回声消除按 10 毫秒一帧处理

    def __init__(self):
        from livekit import rtc
        self._rtc = rtc
        self._apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True, high_pass_filter=True)
        self.ok = True
        self._ref: collections.deque = collections.deque()   # 电脑正在播放的声音（还没用掉的）
        self._ref_n = 0
        self._lock = threading.Lock()
        self._rest = np.zeros(0, dtype=np.float32)            # 麦克风里不够一帧的零头
        self._stop = threading.Event()
        threading.Thread(target=self._capture, daemon=True, name="voice-loopback").start()

    def stop(self) -> None:
        self._stop.set()

    def _capture(self) -> None:
        """录扬声器的回环。换了输出设备（插上耳机、切到显示器）就跟着换。"""
        import warnings

        import pythoncom
        pythoncom.CoInitialize()
        failures = 0
        while not self._stop.is_set():
            try:
                import soundcard as sc
                warnings.filterwarnings("ignore", category=sc.SoundcardRuntimeWarning)
                speaker = sc.default_speaker()
                loop = sc.get_microphone(speaker.id, include_loopback=True)
                with loop.recorder(samplerate=RATE, channels=1, blocksize=self.FRAME * 2) as rec:
                    checked = time.monotonic()
                    while not self._stop.is_set():
                        data = rec.record(numframes=self.FRAME)[:, 0].astype(np.float32)
                        with self._lock:
                            self._ref.append(data)
                            self._ref_n += len(data)
                            while self._ref_n > RATE and self._ref:   # 没人取（开关临时关了）：最多留 1 秒
                                self._ref_n -= len(self._ref.popleft())
                        failures = 0
                        if time.monotonic() - checked > 3:
                            checked = time.monotonic()
                            if sc.default_speaker().id != speaker.id:
                                break
            except Exception as e:
                failures += 1
                print("语音：录不到电脑播放的声音：", repr(e))
                if failures >= 3:
                    self.ok = False   # 实在不行就不消除了，麦克风照常用
                    return
                time.sleep(1)

    def _take(self, n: int) -> np.ndarray:
        """取出 n 个参考采样；不够就补静音（电脑这会儿没在放声音）。"""
        out = np.zeros(n, dtype=np.float32)
        with self._lock:
            if self._ref_n > RATE * 0.3:   # 积压太多（麦克风那边卡了一下）：扔掉旧的，免得参考比回声还晚
                while self._ref_n > RATE * 0.05 and self._ref:
                    self._ref_n -= len(self._ref.popleft())
            got = 0
            while got < n and self._ref:
                head = self._ref[0]
                use = min(n - got, len(head))
                out[got:got + use] = head[:use]
                got += use
                if use == len(head):
                    self._ref.popleft()
                else:
                    self._ref[0] = head[use:]
                self._ref_n -= use
        return out

    def process(self, chunk: np.ndarray) -> np.ndarray:
        """麦克风的一段采样 → 消掉电脑声音之后的采样（按 10 毫秒取整，零头留到下次）。"""
        if not self.ok:
            return chunk
        rtc, n = self._rtc, self.FRAME
        buf = np.concatenate([self._rest, chunk])
        whole = len(buf) // n * n
        self._rest = buf[whole:]
        out = np.empty(whole, dtype=np.float32)
        for i in range(0, whole, n):
            ref = (np.clip(self._take(n), -1, 1) * 32767).astype(np.int16)
            mic = (np.clip(buf[i:i + n], -1, 1) * 32767).astype(np.int16)
            mic_frame = rtc.AudioFrame(bytearray(mic.tobytes()), RATE, 1, n)
            self._apm.process_reverse_stream(rtc.AudioFrame(bytearray(ref.tobytes()), RATE, 1, n))
            self._apm.process_stream(mic_frame)
            out[i:i + n] = np.frombuffer(bytes(mic_frame.data), dtype=np.int16).astype(np.float32) / 32767
        return out


class Listener:
    """开着麦克风一直听。事件（在后台线程里回调）：
    ready / speech_start / partial{text} / final{text, seconds, ms} / level{v} / error{message}"""

    def __init__(self, emit: Emit, language: str = "zh", device: str = "", cancel_echo: bool = True):
        self.emit = emit
        self.language = language
        self.device = device
        self.cancel_echo = cancel_echo   # 不听电脑自己放的声音（可以随时改，马上生效）
        self._echo: EchoCanceller | None = None
        self.muted = False          # 朗读回复时先不听，免得把自己的声音当成指令
        self._q: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._stream = None
        self._step = 1              # 麦克风采样率是 16k 的几倍（开不了 16k 时用）

    # ------------------------------------------------------------ 麦克风
    def _open(self):
        import sounddevice as sd
        device = None
        if self.device:
            for i, d in enumerate(sd.query_devices()):
                if d["max_input_channels"] > 0 and self.device.lower() in d["name"].lower():
                    device = i
                    break

        def callback(indata, frames, t, status):
            self._q.put(indata[:, 0].copy())

        try:
            self._step = 1
            return sd.InputStream(samplerate=RATE, channels=1, dtype="float32", blocksize=512,
                                  latency="low", device=device, callback=callback)
        except Exception:
            # 这个设备不肯开 16k：按它自己的采样率开，再降下来
            info = sd.query_devices(device, "input")
            native = int(info["default_samplerate"])
            self._step = max(1, round(native / RATE))
            return sd.InputStream(samplerate=RATE * self._step, channels=1, dtype="float32",
                                  blocksize=512 * self._step, latency="low", device=device, callback=callback)

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="voice-listen")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put(None)
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        self._thread = None

    # ------------------------------------------------------------ 主循环
    def _run(self) -> None:
        try:
            recognizer(self.language)
            vad, window = _vad()
            self._stream = self._open()
            self._stream.start()
        except Exception as e:
            self.emit("error", {"message": f"麦克风或语音模型打不开：{e}"})
            return
        self.emit("ready", {})
        buf = np.zeros(0, dtype=np.float32)
        offset = 0
        started = False
        last_partial = 0.0
        last_len = 0
        last_level = 0.0
        try:
            while not self._stop.is_set():
                chunk = self._q.get()
                if chunk is None:
                    break
                if self._step > 1:  # 降采样：先平均再抽取
                    n = len(chunk) // self._step * self._step
                    chunk = chunk[:n].reshape(-1, self._step).mean(axis=1)
                if self.cancel_echo:   # 先把电脑自己放的声音消掉，再判断有没有人说话
                    if self._echo is None:
                        try:
                            self._echo = EchoCanceller()
                        except Exception as e:
                            print("语音：回声消除用不了，照常听麦克风：", repr(e))
                            self.cancel_echo = False
                    if self._echo is not None:
                        chunk = self._echo.process(chunk)
                        if not len(chunk):
                            continue
                now = time.perf_counter()
                if self.muted:
                    if len(buf):
                        buf = np.zeros(0, dtype=np.float32)
                        offset, started = 0, False
                        vad.reset()
                    continue
                if now - last_level > 0.06:
                    last_level = now
                    self.emit("level", {"v": float(min(1.0, np.sqrt(np.mean(chunk * chunk)) * 12))})
                buf = np.concatenate([buf, chunk])
                while offset + window <= len(buf):
                    vad.accept_waveform(buf[offset:offset + window])
                    offset += window
                    if not started and vad.is_speech_detected():
                        started = True
                        last_partial, last_len = now, 0
                        self.emit("speech_start", {})
                if not started:
                    keep = 12 * window  # 没人说话时只留最近 0.4 秒，免得吃掉句子开头
                    if len(buf) > keep:
                        offset -= len(buf) - keep
                        buf = buf[-keep:]
                elif now - last_partial >= PARTIAL_EVERY and len(buf) - last_len >= RATE // 10 and self._q.qsize() < 4:
                    last_partial, last_len = now, len(buf)
                    text = transcribe(buf, self.language)
                    if text:
                        self.emit("partial", {"text": text})
                while not vad.empty():
                    # VAD 切出来的片段常常少掉开头半个字；用自己留的这段（含说话前 0.4 秒）来认
                    samples = buf if len(buf) else np.array(vad.front.samples, dtype=np.float32)
                    vad.pop()
                    t0 = time.perf_counter()
                    text = transcribe(samples, self.language)
                    self.emit("final", {"text": text, "seconds": len(samples) / RATE,
                                        "ms": round((time.perf_counter() - t0) * 1000)})
                    buf = np.zeros(0, dtype=np.float32)
                    offset, started = 0, False
        except Exception as e:
            self.emit("error", {"message": f"语音识别出错：{e}"})
        finally:
            if self._echo is not None:
                self._echo.stop()
                self._echo = None
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
