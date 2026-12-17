"""语音操控的大脑：一个常驻的 Claude 会话（模型和思考深度见 config 的 voice_model / voice_effort）。

和面板里的主 Bot（完整工具、深度思考）分开：这里求快——提示词短、工具少、思考深度低，
每句话自带一张截图和窗口列表（省掉「先截图看看」那一来一回）。实测说完话 1 秒左右开始动手。
太复杂的事它会用 ask_bot 转交给主 Bot。同样走本机 Claude Code 的订阅登录。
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
from ..config import DATA_DIR, Config, read_memory
from ..island import tool_label
from ..tools import desktop

PROMPT = """你是主人电脑上的语音助手「Bot」。主人正在用语音实时指挥你操作这台 Windows 电脑，你的回复会被朗读出来。
现在是 {now}。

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

# 主人的长期记忆（偏好、常用软件等）
{memory}
"""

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
    }.get(short)
    return f"{label} {str(detail)[:24]}" if detail else label


class VoiceAgent:
    def __init__(self, cfg: Config, emit: Emit, ask: Ask, delegate: Callable[[str], str]):
        self.cfg = cfg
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
        (DATA_DIR / "voice").mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ 生命周期
    def _options(self) -> ClaudeAgentOptions:
        @tool("ask_bot", "把复杂或耗时的任务交给主 Bot（更强的模型、完整的命令行和文件工具，但慢得多）。"
              "task 写清楚要做什么（主 Bot 看不到这边的对话）。交出去之后不用等结果。", {"task": str})
        async def ask_bot(args):
            return {"content": [{"type": "text", "text": self.delegate(str(args["task"]))}]}

        tools = [*desktop.VOICE_TOOLS, ask_bot]
        names = [f"mcp__desktop__{t.name}" for t in tools] + ["WebSearch", "WebFetch"]
        policy = self.cfg.permission_policy
        return ClaudeAgentOptions(
            model=self.cfg.voice_model,
            effort=self.cfg.voice_effort,
            system_prompt=PROMPT.format(now=dt.datetime.now().strftime("%Y-%m-%d %H:%M %A"),
                                        memory=read_memory().strip()[:2000]),
            tools=["WebSearch", "WebFetch"],
            mcp_servers={"desktop": create_sdk_mcp_server("desktop", "1.0.0", tools)},
            # 不需要确认的工具直接放行（省一次进程间问询）；其余的走 _can_use_tool
            allowed_tools=[n for n in names if not permissions.classify(n, {}, policy)[0]],
            setting_sources=[],
            permission_mode="default",
            can_use_tool=self._can_use_tool,
            cwd=str(DATA_DIR / "voice"),   # 和面板的对话分开，不混进历史对话
            # 不把会话记录写进 ~/.claude/projects：语音每句话都带一张屏幕截图，存下来一小时就是十几 MB，
            # 而且这些会话从不恢复。上下文只留在内存里，语音一结束就没了
            extra_args={"no-session-persistence": None},
            include_partial_messages=True,
            cli_path=shutil.which("claude"),
        )

    async def start(self) -> None:
        self._ready.clear()
        self._always.clear()
        self.turns = 0
        self.client = ClaudeSDKClient(self._options())
        try:
            await self.client.connect()
        except Exception as e:
            self.client = None
            self.emit("error", {"message": f"语音助手连不上 Claude：{e}"})
        self._ready.set()

    async def stop(self) -> None:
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
        try:
            await self._ready.wait()
            if self.turns >= 40:   # 聊久了上下文里全是旧截图：换个新会话，保持快
                await self.stop()
                self._gen = gen
                await self.start()
            if not self.client:
                raise RuntimeError("没有连上 Claude")
            self.turns += 1
            self.busy = True
            image, _ = await asyncio.to_thread(desktop._grab, -1, True, 60)
            context = await asyncio.to_thread(desktop.screen_context)
            head = f"[屏幕] {context}" + (f"\n[刚才已直接执行] {note}" if note else "")
            content = [
                {"type": "text", "text": head},
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": image}},
                {"type": "text", "text": f"主人说：{text}"},
            ]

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
                    for b in msg.content:
                        if isinstance(b, ToolUseBlock):
                            reply = ""  # 工具调用之前说的话不念，只念最后一段
                            self.emit("tool", {"label": describe(b.name, b.input)})
                        elif isinstance(b, TextBlock):
                            reply += b.text
                elif isinstance(msg, ResultMessage):
                    ok = not msg.is_error
        except Exception as e:
            if gen == self._gen:
                self.emit("error", {"message": f"语音助手出错了：{e}"})
                self.client = None
                self._ready.clear()
                asyncio.create_task(self.start())  # 断了就重连，下一句还能用
            ok = False
        finally:
            if gen == self._gen:
                self.busy = False
                self.emit("done", {"text": reply.strip(), "ok": ok, "seconds": time.perf_counter() - t0})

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
