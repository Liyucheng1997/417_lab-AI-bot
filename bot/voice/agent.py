"""语音操控的大脑：一个常驻的 Claude 会话（模型和思考深度见 config 的 voice_model / voice_effort）。

和面板里的主 Bot（完整工具、深度思考）分开：这里求快——提示词短、工具少、思考深度低，
每句话自带一张截图和窗口列表（省掉「先截图看看」那一来一回）。实测说完话 1 秒左右开始动手。
太复杂的事它会用 ask_bot 转交给主 Bot。同样走本机 Claude Code 的订阅登录。

记性：每句话带一张截图（约 2000 token），聊上几十句上下文里就全是旧截图。上下文长了并不会变慢
（实测从 3 万涨到 19 万 token，每句都是 1 秒左右出第一个字），但每句话都要把整个上下文重读一遍，费订阅额度。
所以攒到 voice_context_tokens（默认 50 万，约两百多句）就换一个新会话——只清掉旧截图和工具返回的细节，
截图只在上下文里，从不写到硬盘上。说过的话、做过的事、Bot 的回答
都记在 Transcript 里（只有文字），放在新会话的第一句话前面带过去。结束语音再开始，也是同一份记录。

缓存：Claude Code 会自动缓存（1 小时有效），每句话只有新增的那张截图是新算的，前面的都是读缓存（便宜一个数量级）。
要让它命中，前面的内容必须一个字都不变，所以：
- 不加载 claude.ai 账号里的连接器（Google Drive 等）。它们是启动后才陆续连上的，工具清单一变，前面的缓存就全部作废；
  而且 32 个用不上的工具定义有 2.4 万 token，每句话都要带着。实测去掉以后每句话的上下文从 3.2 万降到 1 万。
- 提示词里不放会变的东西：现在几点写在每句话的开头，之前的对话记录放在第一句话里。这样换新会话时提示词也能命中缓存。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import shutil
import time
import uuid
import warnings
from typing import Awaitable, Callable

from claude_agent_sdk import (
    AssistantMessage, ClaudeAgentOptions, ClaudeSDKClient, PermissionResultAllow, PermissionResultDeny,
    ResultMessage, StreamEvent, TextBlock, ToolPermissionContext, ToolUseBlock, create_sdk_mcp_server, tool,
)

from .. import agent as _main  # noqa: F401  先导入：去掉 ANTHROPIC_API_KEY、子进程不弹黑框
from .. import permissions
from .. import config as _config
from ..config import DATA_DIR, MEMORY_PATH, Config, read_memory
from ..island import tool_label
from ..tools import desktop

PROMPT = """你是主人电脑上的语音助手「Bot」。主人正在用语音实时指挥你操作这台 Windows 电脑，你的回复会被朗读出来。
每句话开头的 [时间] 是现在的时间。

# 怎么做
1. 快。直接动手，不要先讲计划；能一步做完就一步，互不依赖的操作一次并行调用。
2. 每句话都附带当前屏幕截图（洋红色圆圈是鼠标的位置）和窗口列表。主人说的「这个、这里、那个按钮」指的是截图里的东西。
   坐标一律用截图里的像素坐标。截图已经在消息里了，动手之前不用再调 screenshot；你自己操作过之后它才变旧，要看结果时再调。
3. 选工具：点有名字的按钮、菜单、链接优先用 click_text（最快最准）；截图里看得清位置的用 click；
   打开软件、文件、网址用 open；切窗口用 focus_window；快捷键用 press_keys；打字用 type_text。
   按键、打字、滚动默认是对前台窗口做的。主人没点名别的窗口，就不要自作主张切换窗口。
4. 你看到的是语音识别的原话，不是打出来的字，要按主人最可能的意思理解，不要照字面执行：
   - 同音、近音错字很多（主人说话带口音：平翘舌、前后鼻音、n/l、f/h 常分不清；软件名、人名、英文尤其容易错）。
     「英亮」是音量，「微性」是微信，「留览器」是浏览器。拿不准是哪个词时，看截图和窗口列表里有什么。
   - 口头语和语气词（嗯、那个、就是、然后呢）不算内容。
   - 说到一半改口的，按改口之后的做：「打开微信，不是，打开QQ」是打开 QQ。
   - 一句话断断续续分成几句发过来的，连起来理解；后半句是在补充前半句，不是新的指令。
   实在听不懂就问一句，不要猜着去做收不回来的事。
5. 如果这句话明显不是在对你下指令（背景里的人声、歌词、自言自语、没头没尾的半句话），什么工具都不要调，只回复「。」

# 怎么说
回复要极短：一句口语，不超过 20 个字，不用 markdown，不念坐标、路径、网址。
事情做完了、没有别的要说，就只回两个字「好了。」（这句是预先合成好的，能立刻念出来）；主人问问题就直接回答。

# 分寸
- 发消息、发邮件、付款、下单、删除文件这类收不回来的事：主人明确说了那一步（比如「发送」「删掉」）才做；
  否则停在最后一步之前问一句。密码和支付信息让主人自己输。
- 复杂或耗时的事（整理一批文件、写代码、查很多资料、要用命令行的）：调用 ask_bot 交给主 Bot（有命令行和文件工具，但慢得多），然后告诉主人已经交给它了。

# 记性（越用越顺手靠这个）
下面的长期记忆每次对话都会带上（文件在 {memory_path}，主人也会自己改）。遇到这些情况，调用 remember 记一条——
一句话写清楚，要让以后的你不看上下文也能看懂：
- 主人纠正了你，或者你猜错了他的意思（「我说的 X 是指 Y」）；
- 语音识别老是把某个词认错（他说的「英亮」是音量，「扣扣」是 QQ）；
- 主人的偏好和习惯（常用哪个浏览器、文件一般放哪、喜欢你怎么回答）；
- 人、软件、文件夹的叫法（「老王」是微信里的王建国）；
- 费了几步才找到的做法（某个设置藏在哪个菜单里），下次可以直接做。
不记一次性的事（今天要买什么），不记密码、验证码、银行卡号。记过的不重复记；记错了、过时了，先 forget 再记新的。
主人让你记的，记完回一句「记住了。」；你自己觉得该记的，顺手记下就行，不用特意说。

# 主人的长期记忆
{memory}
"""

HISTORY = """[之前的对话]
下面是这次对话开始之前，主人说过的话、你做过的事和你的回答（按时间顺序，最新的在最后）。只有文字，当时的截图已经不在了。
主人提到「刚才那个」「之前说的」时到这里找；这些事已经做过了，不要重做。
{lines}
[之前的对话到此为止，下面是现在]"""


class Transcript:
    """语音里说过的话、做过的事（只有文字）。换新会话、结束语音再开始，都靠它接上，Bot 不会突然失忆。
    只留在内存里，不写盘；关掉 Bot 就没了。"""
    KEEP = 600            # 最多留这么多条
    HOURS = 24            # 超过这么久的不带了（值得长久记住的事，助手会用 remember 写进记忆文件）
    CHARS = 40000         # 带过去的文字最多这么长（约 2.5 万 token），再多就丢最旧的

    def __init__(self):
        self.items: list[tuple[float, str, list[str], str]] = []   # （时刻，主人说的，做了什么，Bot 的回答）

    def add(self, said: str, did: list[str] | None = None, reply: str = "") -> None:
        self.items.append((time.time(), said.strip(), list(did or []), reply.strip()))
        del self.items[:-self.KEEP]

    def text(self) -> str:
        lines: list[str] = []
        size = 0
        for at, said, did, reply in reversed(self.items):
            if time.time() - at > self.HOURS * 3600:
                break
            line = f"[{time.strftime('%H:%M', time.localtime(at))}] 主人：{said}"
            if did:
                line += " → 你做了：" + "、".join(did[:12])
            if reply:
                line += " → 你说：" + reply[:400]
            size += len(line)
            if size > self.CHARS:
                break
            lines.append(line)
        return "\n".join(reversed(lines))

Emit = Callable[[str, dict], None]
Ask = Callable[[dict], Awaitable[str]]

# 不需要确认的工具故意放进 allowed_tools 直接放行（更快），SDK 对此的提醒不用每次都写进日志
warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")


def describe(name: str, args: dict) -> str:
    """灵动岛上显示的一小句：『点击 发送』『打开 微信』。"""
    short = name.split("__")[-1]
    label = tool_label(name)
    detail = {
        "click_text": args.get("text"), "open": args.get("target"), "focus_window": args.get("title"),
        "type_text": args.get("text"), "press_keys": args.get("keys"), "ask_bot": args.get("task"),
        "WebSearch": args.get("query"), "find_files": args.get("query"), "list_apps": args.get("keyword"),
        "remember": args.get("note"), "forget": args.get("text"),
    }.get(short)
    return f"{label} {str(detail)[:24]}" if detail else label


class VoiceAgent:
    def __init__(self, cfg: Config, emit: Emit, ask: Ask, delegate: Callable[[str], str],
                 transcript: Transcript | None = None):
        self.cfg = cfg
        self.transcript = transcript if transcript is not None else Transcript()
        self.context = 0            # 上下文现在有多少 token（最近一次请求报回来的）
        self.emit = emit            # tool{label} / done{text, ok, seconds} / error{message}
        self.ask_permission = ask
        self.delegate = delegate    # 把任务交给主 Bot，返回给模型看的一句话
        self.client: ClaudeSDKClient | None = None
        self.busy = False
        self.turns = 0
        self._gen = 0               # 第几轮；被打断的旧一轮发来的事件直接丢掉
        self._turn: asyncio.Task | None = None
        self._ready = asyncio.Event()
        self._always: set[str] = set()
        self._closed = False
        (DATA_DIR / "voice").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ 生命周期
    def _options(self) -> ClaudeAgentOptions:
        @tool("ask_bot", "把复杂或耗时的任务交给主 Bot（更强的模型、完整的命令行和文件工具，但慢得多）。"
              "task 写清楚要做什么（主 Bot 看不到这边的对话）。交出去之后不用等结果。", {"task": str})
        async def ask_bot(args):
            return {"content": [{"type": "text", "text": self.delegate(str(args["task"]))}]}

        @tool("remember", "往长期记忆里记一条（主人的偏好、纠正过你的地方、老是认错的词、人和软件的叫法、找到的做法）。"
              "note 是一句完整的话，以后每次对话都会看到（日期会自动加上，不用写）。不记密码和一次性的事。", {"note": str})
        async def remember(args):
            return {"content": [{"type": "text", "text": _config.remember(str(args.get("note", "")))}]}

        @tool("forget", "从长期记忆里删掉自己以前记的条目（记错了、过时了）。text 是那一条里有的几个字。", {"text": str})
        async def forget(args):
            return {"content": [{"type": "text", "text": _config.forget(str(args.get("text", "")))}]}

        tools = [*desktop.VOICE_TOOLS, ask_bot, remember, forget]
        names = [f"mcp__desktop__{t.name}" for t in tools] + ["WebSearch", "WebFetch"]
        policy = self.cfg.permission_policy
        return ClaudeAgentOptions(
            model=self.cfg.voice_model,
            effort=self.cfg.voice_effort,
            system_prompt=self._prompt(),
            tools=["WebSearch", "WebFetch"],
            mcp_servers={"desktop": create_sdk_mcp_server("desktop", "1.0.0", tools)},
            # 不需要确认的工具直接放行（省一次进程间问询）；其余的走 _can_use_tool
            allowed_tools=[n for n in names if not permissions.classify(n, {}, policy)[0]],
            setting_sources=[],
            permission_mode="default",
            can_use_tool=self._can_use_tool,
            cwd=str(DATA_DIR / "voice"),   # 和面板的对话分开，不混进历史对话
            # 不把会话记录写进 ~/.claude/projects：语音每句话都带一张屏幕截图，存下来一小时就是十几 MB，
            # 而且这些会话从不恢复。上下文只留在内存里，语音一结束就没了。
            # strict-mcp-config：只用上面这个 desktop，不加载 claude.ai 账号里的连接器（见文件开头「缓存」）
            extra_args={"no-session-persistence": None, "strict-mcp-config": None},
            include_partial_messages=True,
            cli_path=shutil.which("claude"),
        )

    def _prompt(self) -> str:
        """提示词里只有不变的东西（每个会话都一样，才能命中缓存）。"""
        return PROMPT.format(memory=read_memory().strip()[:8000], memory_path=MEMORY_PATH)

    def _history(self) -> str:
        """之前的对话记录：放在新会话的第一句话前面。"""
        past = self.transcript.text()
        return HISTORY.format(lines=past) if past else ""

    async def start(self) -> None:
        self._always.clear()
        self._closed = False
        await self._connect()

    async def _connect(self) -> None:
        """开一个新会话（之前的对话记录写在提示词里带过来）。连好之前，下一句话在 _ready 上等着。"""
        self._ready.clear()
        old, self.client = self.client, None
        if old:
            try:
                await old.disconnect()
            except Exception:
                pass
        self.turns = self.context = 0
        client = ClaudeSDKClient(self._options())
        try:
            await client.connect()
            if self._closed:   # 连的这半秒里语音已经结束了：这个会话不要了
                await client.disconnect()
            else:
                self.client = client
        except Exception as e:
            if not self._closed:
                self.emit("error", {"message": f"语音助手连不上 Claude：{e}"})
        self._ready.set()

    def _full(self) -> bool:
        """上下文攒够多了（主要是旧截图），该换新会话了。拿不到用量时按句数算。"""
        limit = int(self.cfg.voice_context_tokens or 0)
        if limit <= 0:
            return False
        return self.context >= limit if self.context else self.turns >= max(20, limit // 2500)

    async def stop(self) -> None:
        self._closed = True
        self._gen += 1
        client, self.client = self.client, None
        self.busy = False
        if client:
            try:
                await client.disconnect()
            except Exception:
                pass

    async def interrupt(self) -> None:
        """马上停手，并等这一轮真的收尾。"""
        if not self.busy:
            return
        self._gen += 1
        try:
            if self.client:
                await self.client.interrupt()
        except Exception:
            pass
        if self._turn and not self._turn.done():
            try:
                await asyncio.wait_for(asyncio.shield(self._turn), 3)
            except Exception:
                pass
        self.busy = False

    # ------------------------------------------------------------ 一句话
    async def ask(self, text: str, note: str = "") -> None:
        """主人说了一句话。上一句还没做完就先打断。"""
        await self.interrupt()
        self.busy = True
        self._gen += 1
        self._turn = asyncio.create_task(self._run(text, note, self._gen))

    async def _run(self, text: str, note: str, gen: int) -> None:
        t0 = time.perf_counter()
        reply, ok = "", True
        did: list[str] = []
        try:
            await self._ready.wait()
            if self._full():   # 一般上一句做完时就已经换好了（见下面）；这里是兜底
                await self._connect()
            if not self.client:
                raise RuntimeError("没有连上 Claude")
            self.turns += 1
            self.busy = True
            image, _ = await asyncio.to_thread(desktop._grab, -1, True, 60)
            context = await asyncio.to_thread(desktop.screen_context)
            head = (f"[时间] {dt.datetime.now().strftime('%Y-%m-%d %H:%M %A')}\n[屏幕] {context}"
                    + (f"\n[刚才已直接执行] {note}" if note else ""))
            content = [
                {"type": "text", "text": head},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image}},
                {"type": "text", "text": f"主人说：{text}"},
            ]
            past = self._history() if self.turns == 1 else ""
            if past:   # 新会话的第一句：把之前的对话记录带上
                content.insert(0, {"type": "text", "text": past})

            async def messages():
                yield {"type": "user", "message": {"role": "user", "content": content}, "parent_tool_use_id": None}

            await self.client.query(messages())
            async for msg in self.client.receive_response():
                if gen != self._gen:
                    continue  # 已经被打断：把剩下的消息读完就行
                if isinstance(msg, StreamEvent):
                    ev = msg.event
                    if ev.get("type") == "content_block_start":
                        block = ev.get("content_block") or {}
                        if block.get("type") == "tool_use":  # 工具名一出来就显示，不等参数
                            self.emit("tool", {"label": tool_label(block.get("name", ""))})
                elif isinstance(msg, AssistantMessage):
                    used = msg.usage or {}
                    self.context = max(self.context, sum(int(used.get(k) or 0) for k in (
                        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")))
                    for b in msg.content:
                        if isinstance(b, ToolUseBlock):
                            reply = ""  # 工具调用之前说的话不念，只念最后一段
                            did.append(describe(b.name, b.input))
                            self.emit("tool", {"label": describe(b.name, b.input)})
                        elif isinstance(b, TextBlock):
                            reply += b.text
                elif isinstance(msg, ResultMessage):
                    ok = not msg.is_error
        except Exception as e:
            if gen == self._gen:
                self.emit("error", {"message": f"语音助手出错了：{e}"})
                self._ready.clear()
                asyncio.create_task(self._connect())  # 断了就重连，下一句还能用（之前的对话记录会带过去）
            ok = False
        finally:
            # 记下这一句：被打断的也记（做到一半的事，下一句常常就是接着它说的）
            self.transcript.add(text, did, reply if gen == self._gen else (reply + "（被打断）").strip())
            if gen == self._gen:
                self.busy = False
                self.emit("done", {"text": reply.strip(), "ok": ok, "seconds": time.perf_counter() - t0})
                if ok and self._full():
                    # 趁现在没事换好新会话，下一句话就不用等这半秒。先把 _ready 放下，免得下一句抢在前面用了旧会话
                    self._ready.clear()
                    asyncio.create_task(self._connect())

    # ------------------------------------------------------------ 权限
    async def _can_use_tool(self, name: str, args: dict, ctx: ToolPermissionContext):
        need, reason = permissions.classify(name, args, self.cfg.permission_policy)
        if not need or name in self._always:
            return PermissionResultAllow()
        req = {"type": "permission", "id": uuid.uuid4().hex, "tool": name, "short": name.split("__")[-1],
               "detail": permissions.describe(name, args)[:1500], "reason": reason, "voice": True}
        decision = await self.ask_permission(req)
        if decision == "always":
            self._always.add(name)
        if decision in ("allow", "always"):
            return PermissionResultAllow()
        return PermissionResultDeny(message="主人拒绝了这个操作。换个办法，或者问主人想怎么做。")
