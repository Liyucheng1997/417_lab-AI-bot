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
PREROLL = 12          # 判断出「开始说话了」之前的声音留多少个 VAD 窗口（32 毫秒一个）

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


class _Clock:
    """一路声音的时间轴：第 n 个采样是什么时候到的。

    数据是一块一块到的，每块到的时刻有早有晚（系统忙的时候攒几块一起给），但只会晚、不会早，
    所以拿最近 2 秒里「最早」的那一块当基准。中途丢了数据，基准 2 秒后自己就跟上了。
    """

    def __init__(self):
        self.n = 0                      # 一共到了多少采样
        self.base = 0.0                 # 第 0 个采样的时刻
        self._hist: collections.deque = collections.deque()

    def add(self, t: float, count: int) -> None:
        self.n += count
        hist = self._hist
        hist.append((t, t - self.n / RATE))
        while hist[0][0] < t - 2:
            hist.popleft()
        self.base = min(b for _, b in hist)

    def time(self, n: int) -> float:
        return self.base + n / RATE


class _Linear:
    """只做减法的回声消除：从麦克风里减掉「能由参考推算出来的那部分」，别的一概不动，所以不伤人声。

    分块频域卡尔曼滤波：一边听一边学「扬声器的声音传到麦克风变成了什么样」（延迟、音量、房间的混响），
    学会之后（放起声音两三秒内）能把电脑的声音压掉 20 多 dB；人同时在说话时它自己会放慢学习，不会学歪。
    """

    def __init__(self, frame: int, taps: int = 32, keep: float = 0.995, start: float = 0.1):
        self.m, self.n = frame, taps                  # 每块多少采样；记多少块（frame × taps = 能学到多长的延迟和混响）
        self.keep2, self.start = keep * keep, start
        self._x = np.zeros(2 * frame, dtype=np.float32)
        self._X = np.zeros((taps, frame + 1), dtype=np.complex64)
        self._pad = np.zeros(frame, dtype=np.float32)
        self._win = np.hanning(frame).astype(np.float32)
        self._worse = 0
        self.reset()

    def reset(self) -> None:
        self._H = np.zeros((self.n, self.m + 1), dtype=np.complex64)
        self._P = np.full((self.n, self.m + 1), self.start, dtype=np.float32)

    def process(self, ref: np.ndarray, mic: np.ndarray) -> np.ndarray:
        m = self.m
        self._x = np.concatenate([self._x[m:], ref])
        self._X[1:] = self._X[:-1]
        self._X[0] = np.fft.rfft(self._x)
        X, H, P = self._X, self._H, self._P
        out = (mic - np.fft.irfft((H * X).sum(axis=0))[m:]).astype(np.float32)
        E = np.fft.rfft(np.concatenate([self._pad, out * self._win]))
        X2 = X.real ** 2 + X.imag ** 2
        mu = P / ((P * X2).sum(axis=0) + E.real ** 2 + E.imag ** 2 + 1e-10)
        self._P = self.keep2 * (1 - mu * X2) * P + (1 - self.keep2) * (H.real ** 2 + H.imag ** 2)
        h = np.fft.irfft(H + mu * np.conj(X) * E, axis=1)
        h[:, m:] = 0
        self._H = np.fft.rfft(h, axis=1).astype(np.complex64)
        # 保险：万一学歪了（出来的比进去的还响，持续半秒），忘掉重学
        self._worse = self._worse + 1 if float(out @ out) > 2 * float(mic @ mic) + 1e-6 else 0
        if self._worse >= 50:
            self._worse = 0
            self.reset()
        return out


class EchoCanceller:
    """不听电脑自己放的声音：把扬声器正在播放的内容从麦克风信号里消掉，只留下人说的话。

    电脑放视频、音乐、会议时，麦克风会把扬声器的声音也收进去，里面的人声就被当成了主人的指令。
    这里另开一路录「电脑正在播放的声音」（WASAPI 回环，录的是送去扬声器的数字信号，不经过空气）当作参考。
    戴耳机时本来就没有回声，开着也没有副作用。

    消除分两路，各管一件事（process 返回的两段声音）：
    - 「认字用的」：只做减法的线性消除（_Linear）。人声原样保留，电脑的声音压掉 20 多 dB。
    - 「判断有没有人在说话用的」：WebRTC 的回声消除（AEC3，视频会议软件用的那一套）。它压得极狠，
      只有电脑在响时输出几乎是纯静音，一点歌词都不漏；可人同时说话时，它连人声也一截一截地啃掉
      （实测外放时说「帮我把音量调小一点」只剩下「调小一点」，11 句没有一句完整）。所以它只当开关用：
      它有动静 = 有人在说话，这时才把线性消除的那一路放给后面；它没动静，后面听到的就是静音。

    成败全在两路声音对得准不准。回声消除只能消「参考里已经出现过」的声音：实测这台笔记本上，歌声进麦克风
    只比参考晚 48 毫秒，参考再迟到一点（比麦克风旧 60 毫秒）就一点都消不掉，歌词原样漏给识别；
    反过来参考早到多少都没关系（早 400 毫秒照样压掉 50 dB）。所以：
    - 两路都按「到达时刻」对齐，不按「处理时刻」——识别卡住一会儿，不会把它们错开；
    - 故意让麦克风慢半拍：每一帧配的是比它晚到 LEAD 的参考，离「消不掉」那条线远远的；
    - 一直盯着这个差值，跑偏了（两块声卡的时钟不一样快、哪边丢了数据）就拉回来；
    - 电脑没在放声音时，回环那边是按时间估着补的静音，每次重新响起来接缝处都会少掉几十毫秒，
      所以每次「静了一阵又响了」都从头对一次（实测放 2 分钟视频，时间轴就这样跳了两次：8 毫秒和 34 毫秒）。
    """
    FRAME = RATE // 100   # 回声消除按 10 毫秒一帧处理
    LEAD = 0.05           # 麦克风的每一帧，配上比它晚到这么久的参考
    DRIFT = 0.03          # 差值偏了这么多、并且持续半秒，就重新对齐
    WAIT = 0.2            # 该到的参考迟迟不到（回环断了、正在换输出设备），最多等这么久，之后当它是静音
    TAIL = 50             # 电脑的声音停了之后，再当它「还在响」这么多帧（混响的尾巴、还在路上的那一段）
    HANG = 40             # 人声停了之后，开关再开这么多帧（WebRTC 会把一句话中间啃出 0.3 秒的洞，句尾的轻声也常被它整个吃掉）
    QUIET = 0.15          # 参考连着这么久都是纯静音，就算电脑没在放声音：这期间麦克风不用等它

    def __init__(self, capture: bool = True):
        from livekit import rtc
        self._rtc = rtc
        self._apm = rtc.AudioProcessingModule(echo_cancellation=True, noise_suppression=True, high_pass_filter=True)
        self._linear = _Linear(self.FRAME)
        self._since_sound = self.TAIL   # 参考已经连着多少帧没声音了
        self._open = 0                  # 开关还要开多少帧
        self.ok = True
        self._lock = threading.Lock()
        self._ref: collections.deque = collections.deque()   # 电脑正在播放的声音（还没用掉的）
        self._ref_n = 0
        self._ref_clock = _Clock()
        self._quiet = 0                 # 参考已经连着静音了多少采样
        self._mic_clock = _Clock()
        self._mic = np.zeros(0, dtype=np.float32)             # 麦克风里还在等参考的采样
        self._want: int | None = None   # 下一帧麦克风要配参考里的第几个采样；None = 要重新对齐
        self._off = 0                   # 连续多少帧对得不准
        self._last = 0.0
        self.resyncs = 0
        self._stop = threading.Event()
        if capture:
            threading.Thread(target=self._capture, daemon=True, name="voice-loopback").start()

    def stop(self) -> None:
        self._stop.set()

    # ------------------------------------------------------------ 电脑正在播放的声音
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
                    self._restart_ref()
                    checked = time.monotonic()
                    while not self._stop.is_set():
                        data = rec.record(numframes=self.FRAME)[:, 0].astype(np.float32)
                        self.feed(time.perf_counter(), data)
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

    def _restart_ref(self) -> None:
        """回环重新开了（刚启动、换了输出设备）：之前的时间轴作废。"""
        with self._lock:
            self._ref.clear()
            self._ref_n = 0
            self._ref_clock = _Clock()
            self._want = None

    def feed(self, t: float, data: np.ndarray) -> None:
        """电脑刚播放的一段声音，t 是它到的时刻。"""
        with self._lock:
            if not data.any():
                self._quiet += len(data)
            else:
                if self._quiet > self.QUIET * RATE:   # 静了一阵又响了：时间轴从这里重新算
                    self._ref.clear()
                    self._ref_n = 0
                    self._ref_clock = _Clock()
                    self._want = None
                self._quiet = 0
            self._ref.append(data)
            self._ref_n += len(data)
            self._ref_clock.add(t, len(data))
            while self._ref_n > RATE * 3 and self._ref:   # 没人取（开关临时关了）：最多留 3 秒
                self._ref_n -= len(self._ref.popleft())

    def _take(self, tm: float, now: float) -> np.ndarray | None:
        """给 tm 时刻到的那一帧麦克风配参考。该配的那段还没到就返回 None（等等再来）。"""
        n = self.FRAME
        with self._lock:
            clock = self._ref_clock
            # 电脑没在放声音：要配的那段肯定也是静音，不用等它到（不然平时每句话都白白慢一拍）
            late = now - tm > self.LEAD + self.WAIT or self._quiet > self.QUIET * RATE
            if not clock.n:                 # 回环还没录到东西
                return np.zeros(n, dtype=np.float32) if late else None
            ideal = round((tm + self.LEAD - clock.base) * RATE)
            if self._want is None:
                self._want, self._off = ideal, 0
                self.resyncs += 1
            else:
                self._off = self._off + 1 if abs(self._want - ideal) > self.DRIFT * RATE else 0
                if self._off >= 50:
                    self._want, self._off = ideal, 0
                    self.resyncs += 1
            want = self._want
            if clock.n < want + n and not late:
                return None
            self._want = want + n
            out = np.zeros(n, dtype=np.float32)   # 没录到的部分（丢了、还没到）当静音
            head = clock.n - self._ref_n          # 队列里第一个采样是参考的第几个
            while self._ref and head < want + n:
                first = self._ref[0]
                skip = min(max(want - head, 0), len(first))   # 比要的还旧的，扔掉
                use = min(len(first) - skip, want + n - head - skip)
                if use > 0:
                    at = head + skip - want
                    out[at:at + use] = first[skip:skip + use]
                used = skip + max(use, 0)
                if used == len(first):
                    self._ref.popleft()
                else:
                    self._ref[0] = first[used:]
                self._ref_n -= used
                head += used
            return out

    def process(self, chunk: np.ndarray, t: float, now: float | None = None) -> tuple[np.ndarray, np.ndarray]:
        """麦克风的一段采样（t 是它到的时刻）→ 消掉电脑声音之后的两段采样：（认字用的，判断有没有人说话用的）。

        两段一样长；出来的比进去的晚一点（等参考），长度也不一定和进去的一样：还在等的留到下次。"""
        if not self.ok:
            rest, self._mic = self._mic, np.zeros(0, dtype=np.float32)
            chunk = np.concatenate([rest, chunk]) if len(rest) else chunk
            return chunk, chunk
        if t - self._last > 0.5:            # 刚开始，或者开关关了一阵又打开：从头对齐
            self._mic_clock = _Clock()
            self._mic = np.zeros(0, dtype=np.float32)
            with self._lock:
                self._want = None
        self._last = t
        now = time.perf_counter() if now is None else now
        rtc, n = self._rtc, self.FRAME
        self._mic_clock.add(t, len(chunk))
        buf = np.concatenate([self._mic, chunk])
        first = self._mic_clock.n - len(buf)   # buf[0] 是麦克风的第几个采样
        words, voice = [], []
        i = 0
        while i + n <= len(buf):
            got = self._take(self._mic_clock.time(first + i), now)
            if got is None:
                break
            frame = buf[i:i + n]
            i += n
            ref = (np.clip(got, -1, 1) * 32767).astype(np.int16)
            mic = (np.clip(frame, -1, 1) * 32767).astype(np.int16)
            mic_frame = rtc.AudioFrame(bytearray(mic.tobytes()), RATE, 1, n)
            self._apm.process_reverse_stream(rtc.AudioFrame(bytearray(ref.tobytes()), RATE, 1, n))
            self._apm.process_stream(mic_frame)
            strict = np.frombuffer(bytes(mic_frame.data), dtype=np.int16).astype(np.float32) / 32767
            soft = self._linear.process(got, frame)
            self._since_sound = 0 if np.abs(got).max() > 3e-4 else self._since_sound + 1
            if self._since_sound >= self.TAIL:   # 电脑没在放声音：没什么可消的，和以前一样
                self._open = 0
                words.append(strict)
                voice.append(strict)
                continue
            level = float(np.sqrt(strict @ strict / n))
            if level > max(1e-3, 0.03 * float(np.sqrt(soft @ soft / n))):
                self._open = self.HANG
            words.append(soft)
            voice.append(soft if self._open > 0 else np.zeros(n, dtype=np.float32))
            self._open -= 1
        self._mic = buf[i:]
        if not words:
            return np.zeros(0, dtype=np.float32), np.zeros(0, dtype=np.float32)
        return np.concatenate(words), np.concatenate(voice)


class Listener:
    """开着麦克风一直听。事件（在后台线程里回调）：
    ready / speech_start / partial{text} / final{text, seconds, ms, samples, voice} / level{v} / error{message}
    final 里的 samples 是这句话的声音；voice 是它和主人声纹的相似度（没给 judge、话太短判断不了时是 None）。"""

    def __init__(self, emit: Emit, language: str = "zh", device: str = "", cancel_echo: bool = True,
                 judge: Callable[[np.ndarray], float | None] | None = None):
        self.emit = emit
        self.judge = judge          # 声纹比对（voiceprint.VoicePrint.score）；可以随时换、随时设成 None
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
            self._q.put((time.perf_counter(), indata[:, 0].copy()))   # 带上到的时刻：回声消除靠它对齐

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
        buf = np.zeros(0, dtype=np.float32)    # 认字用的声音
        gate = np.zeros(0, dtype=np.float32)   # 同一段时间里「判断有没有人说话」用的声音，和 buf 一样长
        offset = 0
        started = False
        last_partial = 0.0
        last_len = 0
        last_level = 0.0
        try:
            while not self._stop.is_set():
                item = self._q.get()
                if item is None:
                    break
                arrived, chunk = item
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
                heard = chunk          # 判断有没有人说话用的那一路（不消回声时就是麦克风本身）
                if self.cancel_echo and self._echo is not None:
                    chunk, heard = self._echo.process(chunk, arrived)
                    if not len(chunk):
                        continue
                now = time.perf_counter()
                if self.muted:
                    if len(buf):
                        buf = gate = np.zeros(0, dtype=np.float32)
                        offset, started = 0, False
                        vad.reset()
                    continue
                if now - last_level > 0.06:
                    last_level = now
                    self.emit("level", {"v": float(min(1.0, np.sqrt(np.mean(heard * heard)) * 12))})
                buf = np.concatenate([buf, chunk])
                gate = np.concatenate([gate, heard])
                while offset + window <= len(buf):
                    vad.accept_waveform(gate[offset:offset + window])
                    offset += window
                    if not started and vad.is_speech_detected():
                        started = True
                        last_partial, last_len = now, 0
                        self.emit("speech_start", {})
                if not started:
                    keep = PREROLL * window  # 没人说话时只留最近 0.4 秒，免得吃掉句子开头
                    if len(buf) > keep:
                        offset -= len(buf) - keep
                        buf, gate = buf[-keep:], gate[-keep:]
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
                    voice, judge = None, self.judge
                    if judge is not None and text:
                        try:
                            voice = judge(samples)
                        except Exception as e:
                            print("语音：声纹比对出错（这句照常放行）：", repr(e))
                    self.emit("final", {"text": text, "seconds": len(samples) / RATE, "samples": samples, "voice": voice,
                                        "ms": round((time.perf_counter() - t0) * 1000)})
                    buf = gate = np.zeros(0, dtype=np.float32)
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
