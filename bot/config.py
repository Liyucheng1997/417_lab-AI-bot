"""读取和保存 config.yaml。"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field, fields
from pathlib import Path

import yaml

# 打包成 exe 后：配置、数据、sop 放在 exe 旁边；界面文件在 PyInstaller 解出的资源目录里
FROZEN = getattr(sys, "frozen", False)
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent.parent
RES_DIR = Path(getattr(sys, "_MEIPASS", ROOT))
CONFIG_PATH = ROOT / "config.yaml"
DATA_DIR = ROOT / "data"
MEMORY_PATH = DATA_DIR / "memory.md"

MODELS = {
    "claude-opus-5-6": "Opus 5.6",
    "claude-sonnet-5-6": "Sonnet 5.6",
    "claude-haiku-5-5": "Haiku 5.5",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-5": "Sonnet 5.5",
}
POLICIES = {"smart": "高危需确认", "full": "完全放权", "strict": "每步确认"}
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


@dataclass
class Config:
    model: str = "claude-opus-5-6"
    effort: str = "medium"
    permission_policy: str = "smart"
    hotkey: str = "ctrl+alt+b"
    search_hotkey: str = "ctrl+alt+f"
    note_hotkey: str = "ctrl+alt+n"
    search_exclude: list = field(default_factory=list)
    search_extensions: list = field(default_factory=list)
    cwd: str = ""
    panel_width: int = 460
    dock: str = "auto"
    nickname: str = ""
    smart_suggestions: bool = True
    fluid_color: str = "#af52de"
    fluid_opacity: float = 0.8
    avatar_size: int = 180
    island: bool = True
    load_user_settings: bool = True
    check_updates: bool = True
    api_credit: dict = field(default_factory=dict)
    gemini: dict = field(default_factory=dict)
    extra_mcp_servers: dict = field(default_factory=dict)
    vault_lock_minutes: int = 10
    vault_server: str = ""
    phone_audio: bool = True
    phone_screen_off: bool = False
    phone_on_top: bool = False
    phone_max_size: int = 0
    phone_keyboard: str = "sdk"
    voice_hotkey: str = "ctrl+alt+v"
    voice_model: str = "claude-opus-5-6"
    voice_effort: str = "medium"
    voice_reply: bool = True
    voice_language: str = "zh"
    voice_mic: str = ""
    voice_ignore_pc_audio: bool = True
    voice_context_tokens: int = 500000
    voice_print: bool = False
    voice_print_threshold: float = 0
    voice_tidy: bool = True
    voice_tidy_model: str = "claude-haiku-5-5"
    voice_tts: str = "edge"
    voice_edge_voice: str = "zh-CN-XiaoxiaoNeural"
    voice_tts_voice: str = ""
    voice_idle_minutes: float = 5

    @property
    def work_dir(self) -> str:
        path = Path(os.path.expanduser(self.cwd)) if self.cwd else ROOT / "workspace"
        path.mkdir(parents=True, exist_ok=True)
        return str(path.resolve())

    @classmethod
    def load(cls) -> "Config":
        raw = {}
        if CONFIG_PATH.exists():
            raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        known = {f.name for f in fields(cls)}
        cfg = cls(**{k: v for k, v in raw.items() if k in known})
        if cfg.permission_policy not in POLICIES:
            cfg.permission_policy = "smart"
        if cfg.effort not in EFFORTS:
            cfg.effort = "medium"
        if cfg.voice_effort not in EFFORTS:
            cfg.voice_effort = "medium"
        return cfg

    def save_keys(self, **updates) -> None:
        """只改写指定的键，保留文件里的注释。"""
        for k, v in updates.items():
            setattr(self, k, v)
        if not CONFIG_PATH.exists():
            CONFIG_PATH.write_text(yaml.safe_dump(self.__dict__, allow_unicode=True), encoding="utf-8")
            return
        lines = CONFIG_PATH.read_text(encoding="utf-8").splitlines()
        for k, v in updates.items():
            for i, line in enumerate(lines):
                if line.startswith(f"{k}:"):
                    lines[i] = f"{k}: {v}"
                    break
            else:
                lines.append(f"{k}: {v}")
        CONFIG_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def read_memory() -> str:
    DATA_DIR.mkdir(exist_ok=True)
    if not MEMORY_PATH.exists():
        MEMORY_PATH.write_text("# Bot 的长期记忆\n\n（这里记录主人的偏好、常用软件路径、常做的事等）\n", encoding="utf-8")
    return MEMORY_PATH.read_text(encoding="utf-8")


# 语音助手自己记的东西都放在记忆文件的这一节里（主人和主 Bot 写的其他内容它不动）
VOICE_NOTES = "## 语音助手记下的（和主人磨合出来的）"


def _voice_notes() -> tuple[list[str], int, int]:
    """记忆文件的所有行，以及「语音助手记下的」这一节的起止行号（没有这一节就在文件末尾新建）。"""
    lines = read_memory().splitlines()
    if VOICE_NOTES not in lines:
        lines += ["", VOICE_NOTES]
    start = lines.index(VOICE_NOTES) + 1
    end = next((i for i in range(start, len(lines)) if lines[i].startswith("#")), len(lines))
    return lines, start, end


def remember(note: str) -> str:
    """往记忆文件里记一条。返回给模型看的一句话。"""
    note = " ".join(str(note).split()).lstrip("-• ").strip()
    if not note:
        return "没有内容，没记。"
    if len(note) > 300:
        return "太长了（超过 300 字）。记忆只记要点，缩成一两句话再记。"
    lines, start, end = _voice_notes()
    if any(note in line for line in lines[start:end]):
        return "这条已经记过了。"
    while end > start and not lines[end - 1].strip():   # 贴着上一条写，不留空行
        end -= 1
    from datetime import date
    lines.insert(end, f"- {note}（{date.today():%Y-%m-%d}）")
    MEMORY_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return "记住了。"


def forget(text: str) -> str:
    """从「语音助手记下的」里删掉含有这几个字的那几条。"""
    text = str(text).strip()
    if len(text) < 2:
        return "要删哪一条？给几个那条里有的字。"
    lines, start, end = _voice_notes()
    hits = [i for i in range(start, end) if lines[i].startswith("- ") and text in lines[i]]
    if not hits:
        return "记忆里没有含这几个字的条目（只能删语音助手自己记的那一节）。"
    if len(hits) > 3:
        return f"有 {len(hits)} 条都含这几个字，太多了。换几个更具体的字，一次删一条。"
    removed = [lines[i][2:] for i in hits]
    for i in reversed(hits):
        del lines[i]
    MEMORY_PATH.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return "删掉了：" + "；".join(removed)
