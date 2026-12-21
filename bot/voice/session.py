"""语音操控的总控：把 听 → 认口令 / 问模型 → 动手 → 回话 串起来，并处理各种打断。

所有状态都只在 Bot 的 asyncio 线程里改（麦克风线程、朗读线程、鼠标监视线程的回调都先转到那边），不用加锁。
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import math
import re
import threading
import time
from typing import Awaitable, Callable

from ..config import Config
from ..tools import desktop
from . import models, tts
from .intents import PUNCT, Local, norm

HOLD = 0.35        # 一句话认完再等这么久，主人没接着说才发给模型（口令不用等，认出来就做）
HOLD_MORE = 0.9    # 听着像没说完（以「然后、把、给…」结尾）就多等一会儿
UNFINISHED = re.compile(r"(然后|接着|再|并且?|还有|和|跟|把|给|在|到|的|是|就是|那个|比如|以及|帮我)$")
# 杂音、咳嗽常被认成这些字：单独出现时不当作指令
JUNK = {"嗯", "啊", "呃", "额", "哦", "噢", "唉", "哎", "诶", "欸", "咳", "哈", "呵", "喂", "嘿", "哼", "唔", "呀",
        "yeah", "oh", "uh", "um", "i", "the", "a", "you"}
SINGLE_OK = set("停行好对不是等别")   # 一个字也算数的话
CONFIRM_HINT = "可以的话说可以，不要就说不行。"
WARM = ["好了。", "好的。", CONFIRM_HINT]   # 最常说的几句先合成好，到时候立刻出声


def _join(a: str, b: str) -> str:
    return f"{a.rstrip('。.！!？? ')}，{b}" if a else b


class Takeover:
    """判断主人是不是动了鼠标、要把控制权拿回去。

    watching=False 的时候不算（Bot 没在动手、Bot 自己在移鼠标、正等主人确认——他可能正要去点「允许」）。
    Bot 刚开始动手那一刻鼠标本来就在移动的话（主人说完话手还没停），先等它停下 0.25 秒再开始算；
    但最多等 0.7 秒，免得主人一直晃鼠标想喊停却停不下来。之后移动超过 threshold 像素就算接管。
    """

    def __init__(self, threshold: float):
        self.threshold = threshold
        self.ref: tuple[int, int] | None = None
        self.prev: tuple[int, int] | None = None
        self.last_move = 0.0
        self.since = 0.0

    def update(self, now: float, pos: tuple[int, int], watching: bool) -> bool:
        if pos != self.prev:
            self.prev, self.last_move = pos, now
        if not watching:
            self.ref, self.since = None, now
        elif self.ref is None:
            if now - self.last_move >= 0.25 or now - self.since >= 0.7:
                self.ref = pos
        elif math.hypot(pos[0] - self.ref[0], pos[1] - self.ref[1]) > self.threshold:
            self.ref = None
            return True
        return False


class Voice:
    def __init__(self, cfg: Config, loop: asyncio.AbstractEventLoop, emit: Callable[[dict], None],
                 ask_permission: Callable[[dict], Awaitable[str]], resolve_permission: Callable[[str, str], None],
                 delegate: Callable[[str], str], stop_main: Callable[[], None],
                 on_level: Callable[[float], None] | None = None):
        self.cfg = cfg
        self.loop = loop
        self.emit = emit                            # 推给面板和灵动岛
        self.ask_permission = ask_permission        # 弹确认卡片，等主人点（或说）允许 / 拒绝
        self.resolve_permission = resolve_permission
        self.delegate = delegate                    # 把任务交给主 Bot
        self.stop_main = stop_main                  # 让主 Bot 也停手
        self.on_level = on_level                    # 麦克风音量（给灵动岛画波形）
        self.local = Local()
        self.listener = None
        self.agent = None
        self.voiceprint = None      # 主人的声纹（voiceprint.VoicePrint），用到时才加载
        self._enrolling = None      # 正在录声纹时，是录到的那几段声音
        self._enroll_listener = None
        self._enroll_done = None
        self._unsure: dict | None = None   # 最近一句因为不像主人的声音没理会的话（主人点「是我说的」就照做，并学进声纹）
        self.transcript = None      # 说过的话、做过的事（文字）；结束语音再开始也接得上，见 agent.Transcript
        self.tidy = None            # 把听到的话整理通顺的小模型（只管面板上怎么显示）
        self._said = 0              # 面板上第几条「主人说的话」
        self.speaker: tts.Speaker | None = None
        self.active = False
        self.state = "off"          # off / loading / listening / thinking / acting
        self.hearing = False        # 主人正在说话
        self.speaking = False       # Bot 正在念回复
        self.text = ""              # 听到的话（正在说的，或刚发出去的那句）
        self.label = ""             # 正在做什么 / 刚做了什么
        self.reply = ""             # Bot 最近一句回复
        self._buf = ""              # 认完了、还没发出去的话（等主人是不是还有后半句）
        self._hold: asyncio.TimerHandle | None = None
        self._perm: dict | None = None
        self._expect_until = 0.0    # Bot 刚问了个问题：这之前的回答都交给模型，不当口令
        self._recent: list[tuple[float, str, str]] = []   # 本机直接做掉的事，下次问模型时告诉它
        self._last_activity = 0.0
        self._lock = asyncio.Lock()
        self._watch_stop = threading.Event()
        self._downloading = False

    # ------------------------------------------------------------ 对外（任意线程）
    def status(self) -> dict:
        return {"active": self.active, "model": models.available(), "mb": models.TOTAL_MB,
                "downloading": self._downloading, "reply": bool(self.cfg.voice_reply),
                "ignore_pc": bool(self.cfg.voice_ignore_pc_audio), "sound": self.sound(),
                "print": bool(self.cfg.voice_print), "enrolled": self._print().enrolled, "spk_mb": models.SPK_MB,
                "sounds": [*((k, v, "女声" if k in tts.FEMALE else "男声") for k, v in tts.VOICES.items()),
                           ("system", "Windows 自带", "离线，比较机械")]}

    # ------------------------------------------------------------ 声纹（任意线程调）
    def _print(self):
        if self.voiceprint is None:
            from .voiceprint import VoicePrint
            self.voiceprint = VoicePrint()
        return self.voiceprint

    def _judge(self):
        """交给 Listener 的声纹比对；没开、没录、模型不在，就是 None（不比）。"""
        vp = self._print()
        return vp.score if self.cfg.voice_print and vp.enrolled and models.speaker_available() else None

    def set_print(self, on: bool) -> bool:
        """「只听我的声音」的开关。还没录声纹时打不开（界面会先让录）。"""
        on = bool(on) and self._print().enrolled
        self.cfg.save_keys(voice_print=str(on).lower())
        self.cfg.voice_print = on
        listener = self.listener
        if listener:
            listener.judge = self._judge()
        return on

    def enroll(self) -> None:
        """录声纹：念十几秒话。正在语音的话先结束。进度通过 voice_print 事件推给面板。"""
        self._call(self._enroll)

    def cancel_enroll(self) -> None:
        self._call(self._end_enroll)

    def mine(self) -> None:
        """面板上点了「是我说的」：刚才因为不像主人的声音没理会的那句话，其实是他说的。"""
        self._call(self._mine)

    async def _mine(self) -> None:
        u, self._unsure = self._unsure, None
        if not u:
            return
        try:   # 把这句的声音也学进声纹，门槛降到它能过：下次同样的嗓音、同样的麦克风就不拦了
            learned = await asyncio.to_thread(self._print().adapt, u["samples"])
        except Exception as e:
            print("语音：学声纹没成功：", repr(e))
            learned = None
        print(f"语音：主人说这句是他说的（相似度 {u['score']:.2f}），"
              + (f"已学进声纹，门槛现在 {self._threshold():.2f}" if learned is not None else "声音太短没学"))
        self.emit({"type": "voice_unsure", "id": u["id"], "done": True, "learned": learned is not None})
        if self.active and time.monotonic() - u["at"] < 120:   # 隔太久就只学不做：他早就换别的办法做了
            self._cancel_hold()
            self._buf = _join(self._buf, u["text"])
            self._fire()

    def _doubt(self, now: float, text: str, score: float, samples) -> None:
        """这句话听着不像主人：不理会，但在面板上留一条，带「是我说的」按钮——拦错了他点一下就能救回来。
        一分钟内接连好几句（旁边在放视频）只占一条，换成最新的那句，免得刷屏。"""
        print(f"语音：不像主人的声音（相似度 {score:.2f}，门槛 {self._threshold():.2f}），没理会：{text}")
        u = self._unsure
        if u and now - u["at"] < 60:
            uid, n = u["id"], u["n"] + 1
        else:
            self._said += 1
            uid, n = self._said, 1
        self._unsure = {"id": uid, "n": n, "at": now, "text": text, "score": score, "samples": samples}
        self.emit({"type": "voice_unsure", "id": uid, "n": n, "text": text, "score": round(score, 2)})

    async def _enroll(self) -> None:
        from . import voiceprint
        from .stt import Listener
        if self._enrolling is not None:
            return
        if not models.available():
            self.emit({"type": "voice_setup", "state": "need", "mb": models.TOTAL_MB})
            self.emit({"type": "voice_print", "state": "error", "message": "先下载语音识别模型（上面这张卡片），再来录声纹。"})
            return
        if self.active:
            await self._stop()
        clips: list = []
        self._enrolling = clips
        try:
            if not models.speaker_available():
                last = -1

                def progress(done: int, total: int) -> None:
                    nonlocal last
                    pct = int(done * 100 / total) if total else 0
                    if pct != last:
                        last = pct
                        self.emit({"type": "voice_print", "state": "downloading", "pct": pct})
                await asyncio.to_thread(models.ensure_speaker, progress)
            if self._enrolling is not clips:   # 下载的时候点了取消
                return
            finished = asyncio.Event()
            self._enroll_done = finished
            heard = [0.0]

            def on(kind: str, data: dict) -> None:   # 麦克风线程里调
                if kind == "ready":
                    self.loop.call_soon_threadsafe(self.emit, {"type": "voice_print", "state": "recording", "pct": 0})
                elif kind == "level" and self.on_level:
                    self.on_level(data["v"])
                elif kind == "error":
                    self.loop.call_soon_threadsafe(self.emit, {"type": "voice_print", "state": "error", "message": data["message"]})
                    self.loop.call_soon_threadsafe(finished.set)
                elif kind == "final" and data["text"].strip():
                    clips.append(data["samples"])
                    heard[0] += len(voiceprint.speech(data["samples"])) / voiceprint.RATE
                    self.loop.call_soon_threadsafe(self.emit, {
                        "type": "voice_print", "state": "recording", "text": data["text"],
                        "pct": min(100, int(heard[0] * 100 / voiceprint.NEED))})
                    if heard[0] >= voiceprint.NEED:
                        self.loop.call_soon_threadsafe(finished.set)

            listener = Listener(on, self.cfg.voice_language, self.cfg.voice_mic,
                                cancel_echo=bool(self.cfg.voice_ignore_pc_audio))
            self._enroll_listener = listener
            listener.start()
            try:
                await asyncio.wait_for(finished.wait(), 90)
            except asyncio.TimeoutError:
                pass
            await asyncio.to_thread(listener.stop)
            if self._enrolling is not clips:   # 取消了
                return
            result = await asyncio.to_thread(self._print().enroll, list(clips))
            if result["ok"]:
                self.set_print(True)
                threshold = float(self.cfg.voice_print_threshold or 0) or result["threshold"]
                self.emit({"type": "voice_print", "state": "done", "self": round(result["self_score"], 2),
                           "threshold": round(threshold, 2)})
            else:
                self.emit({"type": "voice_print", "state": "error", "message": result["message"]})
        except Exception as e:
            print("语音：录声纹出错：", repr(e))
            self.emit({"type": "voice_print", "state": "error", "message": f"录声纹没成功：{e}"})
        finally:
            if self._enrolling is clips:
                self._enrolling = None
                self._enroll_listener = None

    async def _end_enroll(self) -> None:
        listener, self._enroll_listener = self._enroll_listener, None
        if self._enrolling is not None:
            self._enrolling = None
            self.emit({"type": "voice_print", "state": "cancelled"})
        if self._enroll_done is not None:   # 让正在等「录够了」的那边马上收尾
            self._enroll_done.set()
        if listener:
            await asyncio.to_thread(listener.stop)

    def sound(self) -> str:
        """现在用哪个声音念：微软在线语音的名字，或者 "system"。"""
        return "system" if self.cfg.voice_tts == "system" else (self.cfg.voice_edge_voice or tts.EDGE_VOICE)

    def set_sound(self, name: str) -> str:
        """换一个声音念回复，换完马上念一句给主人听听。"""
        if name == "system":
            self.cfg.save_keys(voice_tts="system")
        elif name in tts.VOICES:
            self.cfg.save_keys(voice_tts="edge", voice_edge_voice=name)
        else:
            return self.sound()

        async def apply() -> None:
            sp = self._speaker()
            sp.set_voice(self.cfg.voice_tts, self.cfg.voice_edge_voice)
            sp.say("你好，这是 Windows 自带的声音。" if name == "system" else f"你好，我是{tts.VOICES[name]}。")
            if self.active and self.cfg.voice_reply:
                sp.warm(WARM)
        self._call(apply)
        return self.sound()

    def set_ignore_pc(self, on: bool) -> None:
        """不听电脑自己放的声音。正在语音中也马上生效。"""
        listener = self.listener
        if listener:
            listener.cancel_echo = bool(on)

    def toggle(self) -> None:
        self._call(lambda: self._stop() if self.active else self._start())

    def start(self) -> None:
        self._call(self._start)

    def stop(self) -> None:
        self._call(self._stop)

    def _call(self, make) -> None:
        self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(make()))

    def download(self) -> None:
        """下载语音模型（约 160 MB，只需一次），下完自动开始。"""
        if self._downloading:
            return
        self._downloading = True

        def run():
            last = -1

            def progress(done: int, total: int) -> None:
                nonlocal last
                pct = int(done * 100 / total) if total else 0
                if pct != last:
                    last = pct
                    self.emit({"type": "voice_setup", "state": "downloading", "pct": pct})
            try:
                models.ensure(progress)
            except Exception as e:
                print("下载语音模型失败：", e)
                self._downloading = False
                self.emit({"type": "voice_setup", "state": "error", "message": f"语音模型没下载成功：{e}"})
                return
            self._downloading = False
            self.emit({"type": "voice_setup", "state": "ready"})
            self.start()
        threading.Thread(target=run, daemon=True, name="voice-download").start()

    # ------------------------------------------------------------ 开 / 关
    async def _start(self) -> None:
        if self.active:
            return
        if self._enrolling is not None:   # 正在录声纹：麦克风占着
            return
        if not models.available():
            self.emit({"type": "voice_setup", "state": "need", "mb": models.TOTAL_MB})
            return
        from .agent import Transcript, VoiceAgent
        from .stt import Listener
        if self.transcript is None:
            self.transcript = Transcript()
        self.active = True
        self._buf, self._perm, self._expect_until = "", None, 0.0
        self._recent.clear()
        self._last_activity = time.monotonic()
        self._show("loading", text="", label="", reply="")
        self.local.warm()
        fresh = self.speaker is None
        if fresh and self.cfg.voice_reply:
            self._speaker().warm(WARM)
        judge = self._judge()
        if judge:   # 声纹模型第一次用要加载 0.4 秒：提前做掉，别让第一句话等
            from . import voiceprint
            threading.Thread(target=voiceprint._get, daemon=True, name="voice-print").start()
        self.listener = Listener(self._on_stt, self.cfg.voice_language, self.cfg.voice_mic,
                                 cancel_echo=bool(self.cfg.voice_ignore_pc_audio), judge=judge)
        self.listener.start()               # 加载模型 + 开麦克风：第一次约 1 秒
        self.agent = VoiceAgent(self.cfg, self._on_agent, self._ask, self.delegate, self.transcript)
        asyncio.ensure_future(self.agent.start())   # 连 Claude 约半秒，和上面同时进行
        if self.cfg.voice_tidy:
            await self._start_tidy()
        self._watch_stop = threading.Event()
        threading.Thread(target=self._watch, args=(self._watch_stop,), daemon=True, name="voice-watch").start()

    async def _stop(self) -> None:
        if not self.active:
            return
        self.active = False
        self._cancel_hold()
        self._watch_stop.set()
        listener, self.listener = self.listener, None
        agent, self.agent = self.agent, None
        await self._stop_tidy()
        if self.speaker:
            self.speaker.stop()
        if self._perm:
            self.resolve_permission(self._perm["id"], "deny")
        self.hearing = self.speaking = False
        self._show("off", text="", label="", reply="")
        tts.chime("off")
        if listener:
            await asyncio.to_thread(listener.stop)
        if agent:
            await agent.stop()

    def _speaker(self) -> tts.Speaker:
        if self.speaker is None:
            self.speaker = tts.Speaker(lambda on: self.loop.call_soon_threadsafe(self._on_speaking, on),
                                       self.cfg.voice_tts, self.cfg.voice_edge_voice, self.cfg.voice_tts_voice)
        return self.speaker

    async def _start_tidy(self) -> None:
        if self.active and self.tidy is None:
            from .tidy import Tidy
            self.tidy = Tidy(self.cfg)
            asyncio.ensure_future(self.tidy.start())   # 先连上，第一句就不用等

    async def _stop_tidy(self) -> None:
        tidy, self.tidy = self.tidy, None
        if tidy:
            asyncio.ensure_future(tidy.stop())

    async def _tidy(self, said: int, text: str) -> None:
        """和大模型同时进行：整理好了就把面板上那一条换掉。"""
        tidy = self.tidy
        if not tidy:
            return
        fixed = await tidy.fix(text)
        if fixed and self.active:
            self.emit({"type": "voice_fix", "id": said, "text": fixed, "raw": text})

    # ------------------------------------------------------------ 界面
    def _show(self, state: str | None = None, **kw) -> None:
        if state:
            self.state = state
        for k, v in kw.items():
            setattr(self, k, v)
        self.emit({"type": "voice", "active": self.active, "state": self.state, "hearing": self.hearing,
                   "speaking": self.speaking, "text": self.text, "label": self.label, "reply": self.reply,
                   "confirm": (self._perm or {}).get("reason") if self._perm else None})

    def _log(self, role: str, text: str) -> int:
        """面板里留一条记录：user = 主人说的，bot = 回复，local = 本机直接做掉的，note = 提示。返回这一条的编号。"""
        self._said += 1
        self.emit({"type": "voice_log", "role": role, "text": text, "id": self._said})
        return self._said

    def _say(self, text: str) -> None:
        if self.cfg.voice_reply and self._speaker().ok:
            self.speaker.say(text)

    def _mute(self, seconds: float) -> None:
        """短暂不听（提示音、朗读的尾音）。"""
        listener = self.listener
        if listener:
            listener.muted = True
            self.loop.call_later(seconds, self._unmute)

    def _unmute(self) -> None:
        if self.listener and not (self.speaker and self.speaker.speaking):
            self.listener.muted = False

    def _on_speaking(self, on: bool) -> None:
        if not self.active:
            return
        if on:
            if self.listener:
                self.listener.muted = True   # 不然会把自己念的话当成指令
            self._show(speaking=True)
        else:
            self.loop.call_later(0.3, self._unmute)
            self._show(speaking=False)

    # ------------------------------------------------------------ 听
    def _on_stt(self, kind: str, data: dict) -> None:
        """麦克风线程里调用。"""
        if kind == "level":
            if self.on_level:
                self.on_level(data["v"])
            return
        self.loop.call_soon_threadsafe(self._stt, kind, data)

    def _stt(self, kind: str, data: dict) -> None:
        if not self.active:
            return
        now = time.monotonic()
        if kind == "ready":
            tts.chime("on")
            self._mute(0.3)
            self._show("listening")
        elif kind == "error":
            self._log("error", data["message"])
            asyncio.ensure_future(self._stop())
        elif kind == "speech_start":
            self._cancel_hold()            # 主人接着说了：刚才那半句先别发
            self._last_activity = now
            self._show(hearing=True, text=self._buf)
        elif kind == "partial":
            self._show(hearing=True, text=_join(self._buf, data["text"]))
        elif kind == "final":
            text = data["text"].strip()
            key = norm(text)
            junk = not key or (len(key) == 1 and key not in SINGLE_OK) or (key in JUNK and not self._perm)
            score = data.get("voice")
            # Bot 刚问了话、正等着回答（或者等他确认）：这时候开口的就是主人，不用比声纹
            answering = bool(self._perm) or now < self._expect_until
            if not junk and not answering and score is not None and score < self._threshold():
                # 声纹：这句话听着明显不像主人（身边的人、视频里的人声）——不理会，面板上留一条
                self._doubt(now, text, score, data.get("samples"))
                junk = True
            if junk:
                if self._buf:
                    self._arm_hold()
                else:
                    self._show(hearing=False, text="")
                return
            self._buf = _join(self._buf, text)
            self._show(hearing=False, text=self._buf)
            it = self.local.parse(self._buf, pending=bool(self._perm), expecting=now < self._expect_until)
            if it and it.instant:
                self._fire()               # 封闭的口令：不等了，马上做
            else:
                self._arm_hold()

    def _threshold(self) -> float:
        return float(self.cfg.voice_print_threshold or 0) or self._print().threshold

    def _arm_hold(self) -> None:
        self._cancel_hold()
        wait = HOLD_MORE if UNFINISHED.search(norm(self._buf)) else HOLD
        self._hold = self.loop.call_later(wait, self._fire)

    def _cancel_hold(self) -> None:
        if self._hold:
            self._hold.cancel()
            self._hold = None

    def _fire(self) -> None:
        self._cancel_hold()
        text, self._buf = self._buf, ""
        if text:
            asyncio.ensure_future(self._dispatch(text))

    # ------------------------------------------------------------ 一句话怎么处理
    async def _dispatch(self, text: str) -> None:
        async with self._lock:
            if not self.active:
                return
            now = time.monotonic()
            self._last_activity = now
            if self._perm:                 # 正等主人确认一个高危操作
                it = self.local.parse(text, pending=True)
                if it:
                    self._log("user", text)
                    self.resolve_permission(self._perm["id"], "allow" if it.arg else "deny")
                else:
                    self._say(CONFIRM_HINT)
                return
            it = self.local.parse(text, expecting=now < self._expect_until)
            if it and it.kind != "control" and self.cfg.permission_policy == "strict":
                it = None   # 「每步确认」模式：不走本机直通，全部交给模型，由它逐步请示
            self._expect_until = 0.0
            said = self._log("user", text)
            if it and it.kind == "control":
                if it.arg == "end":
                    await self._stop()
                else:
                    await self._halt("停下了")
                return
            if self.agent and self.agent.busy and not (it and it.kind in ("volume", "media")):
                await self.agent.interrupt()   # 新指令 = 打断上一件事
            if self.speaker:
                self.speaker.stop()
            if it:
                try:
                    ok = await asyncio.to_thread(self.local.run, it)
                except Exception as e:
                    print("语音：本机执行口令出错：", e)
                    ok = False
                if ok:
                    self._recent = [*self._recent[-5:], (now, text, it.label)]
                    if self.transcript is not None:
                        self.transcript.add(text, [it.label + "（本机直接做的）"])
                    self._log("local", it.label)
                    still_busy = bool(self.agent and self.agent.busy)   # 调音量、切歌不打断正在做的事
                    self._show(None if still_busy else "listening", label=it.label, reply="")
                    return
            note = "；".join(f"主人说「{said}」→ 已{did}" for at, said, did in self._recent if now - at < 30)
            self._recent.clear()
            self._show("thinking", text=text, label="", reply="")
            if self.tidy:   # 交给模型的话才整理（本机口令已经认出来了，面板上有「已直接执行」）
                asyncio.ensure_future(self._tidy(said, text))
            if self.agent:
                await self.agent.ask(text, note)

    async def _halt(self, label: str) -> None:
        """停手：语音助手、主 Bot、朗读都停。"""
        if self.speaker:
            self.speaker.stop()
        self.stop_main()
        if self.agent:
            await self.agent.interrupt()
        self._show("listening", label=label, reply="")

    # ------------------------------------------------------------ 模型那边的动静
    def _on_agent(self, kind: str, data: dict) -> None:
        if not self.active:
            return
        self._last_activity = time.monotonic()
        if kind == "tool":
            self._show("acting", label=data["label"])
        elif kind == "done":
            reply = data["text"]
            if not re.sub(PUNCT, "", reply):   # 只回了个「。」：它判断这句话不是对它说的
                reply = ""
            if reply:
                self._log("bot", reply)
                self._say(reply)
            self._expect_until = time.monotonic() + 30 if reply.rstrip().endswith(("？", "?")) else 0.0
            self._show("listening", label="", reply=reply)
        elif kind == "error":
            self._log("error", data["message"])
            self._show("listening", label="", reply="")

    async def _ask(self, req: dict) -> str:
        """高危操作：面板弹确认卡片，同时问一句；主人说「可以 / 不行」或点按钮都行。"""
        self._perm = req
        self._show()
        self._say(f"{req.get('reason') or '这一步'}，需要你确认，可以吗？")
        try:
            return await self.ask_permission(req)
        finally:
            self._perm = None
            self._show()

    # ------------------------------------------------------------ 鼠标接管 / 连按两下 Esc / 太久没说话
    def _watch(self, stop: threading.Event) -> None:
        user32 = ctypes.windll.user32
        scale = user32.GetDpiForSystem() / 96
        pt = ctypes.wintypes.POINT()
        takeover = Takeover(50 * scale)
        esc_down, esc_at = False, 0.0
        while not stop.wait(0.03):
            user32.GetCursorPos(ctypes.byref(pt))
            watching = self.state == "acting" and not self._perm and desktop.pointer_quiet(0.4)
            if takeover.update(time.monotonic(), (pt.x, pt.y), watching):
                print("语音：主人动了鼠标，交还控制权")
                self._call(self._takeover)
            down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
            if down and not esc_down:
                now = time.monotonic()
                if now - esc_at < 0.6:
                    esc_at = 0.0
                    self._call(self._stop)
                else:
                    esc_at = now
            esc_down = down
            idle = float(self.cfg.voice_idle_minutes or 0) * 60
            if idle and self.state == "listening" and time.monotonic() - self._last_activity > idle:
                self._call(self._stop)

    async def _takeover(self) -> None:
        if not self.active or self.state != "acting":
            return
        if self.agent:
            await self.agent.interrupt()
        if self.speaker:
            self.speaker.stop()
        self._log("note", "你动了鼠标，已交还给你")
        self._show("listening", label="交还给你了", reply="")
