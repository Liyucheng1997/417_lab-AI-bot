"""桌面版：屏幕右侧的 Copilot 式面板 + 系统托盘 + 全局快捷键。

启动：双击「启动 Bot.vbs」，或 .venv\\Scripts\\python -m bot
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import json
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import Future
from datetime import datetime
from pathlib import Path

from .tools import desktop  # 先导入：设置 DPI 感知
from .tools import phone as phone_tools
from . import autostart, blog, dock, fileindex, gemini, ghusage, island, phone, redact, server, shellicon, sop, suggest, tokenstats, updater, usage, vault, vaultsync, wifi
from .agent import BotSession
from .brand import make_icon
from .cleaner import ARG as CLEANER_ARG, TITLE as CLEANER_TITLE
from . import __version__
from .config import CONFIG_PATH, EFFORTS, FROZEN, MEMORY_PATH, MODELS, POLICIES, RES_DIR, ROOT, Config
from .voice import Voice

import pystray
import webview
import win32api
import win32con
import win32gui

TITLE = "我的 AI Bot"
UI_DIR = RES_DIR / "bot" / "ui"
user32 = ctypes.windll.user32
user32.GetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int]
user32.SetWindowLongW.argtypes = [ctypes.wintypes.HWND, ctypes.c_int, ctypes.wintypes.LONG]


MODS = {"ctrl": 0x2, "control": 0x2, "alt": 0x1, "shift": 0x4, "win": 0x8}
VKEYS = {"space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "`": 0xC0, "backquote": 0xC0,
         **{f"f{i}": 0x6F + i for i in range(1, 13)}}


def hotkey_loop(spec: str, callback) -> None:
    """用 Win32 RegisterHotKey 注册全局快捷键（在本线程收 WM_HOTKEY）。"""
    mods, vk = 0x4000, 0  # MOD_NOREPEAT
    for part in spec.lower().replace(" ", "").split("+"):
        if part in MODS:
            mods |= MODS[part]
        elif part in VKEYS:
            vk = VKEYS[part]
        elif len(part) == 1:
            vk = ord(part.upper())
    if not vk or not user32.RegisterHotKey(None, 1, mods, vk):
        print(f"快捷键 {spec} 注册失败（可能被其他软件占用），请在 config.yaml 里换一个")
        return
    msg = ctypes.wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
        if msg.message == 0x0312:  # WM_HOTKEY
            try:
                callback()
            except Exception as e:
                print("快捷键处理出错：", e)


class Api:
    """暴露给网页的方法（window.pywebview.api.xxx）。"""

    def __init__(self, app: "BotApp"):
        self._app = app

    def state(self):
        cfg = self._app.cfg
        return {"model": cfg.model, "models": MODELS, "policy": cfg.permission_policy,
                "policies": POLICIES, "effort": cfg.effort, "efforts": EFFORTS,
                "hotkey": cfg.hotkey, "search_hotkey": cfg.search_hotkey, "note_hotkey": cfg.note_hotkey,
                "autostart": autostart.enabled(),
                "busy": self._app.bot.busy if self._app.bot else False,
                "version": __version__, "update": self._app.update_info,
                "pinned": self._app.pinned, "nickname": cfg.nickname, "island": cfg.island,
                "voice_hotkey": cfg.voice_hotkey, "voice": self._app.voice.status() if self._app.voice else {},
                "look": {"fluid_color": cfg.fluid_color, "fluid_opacity": cfg.fluid_opacity,
                         "avatar_size": cfg.avatar_size}}

    def set_look(self, look: dict):
        """背景墨迹颜色 / 浓淡、3D 形象大小（面板里拖滑块时调用）。"""
        cfg = self._app.cfg
        color = str(look.get("fluid_color", cfg.fluid_color))
        cfg.save_keys(fluid_color=f'"{color}"', fluid_opacity=round(float(look.get("fluid_opacity", 0.8)), 2),
                      avatar_size=int(look.get("avatar_size", 180)))
        cfg.fluid_color = color  # 文件里带引号（# 开头的颜色在 YAML 里要引起来），内存里不带

    def set_island(self, on: bool):
        """顶部灵动岛开关。"""
        app = self._app
        app.cfg.save_keys(island=bool(on))
        if app.island:
            app.island.set_enabled(bool(on))
        return app.cfg.island

    # ---------------- 语音操控
    def voice_toggle(self):
        self._app.voice.toggle()

    def voice_download(self):
        self._app.voice.download()

    def set_voice_reply(self, on: bool):
        """做完要不要用语音回一句。"""
        self._app.cfg.save_keys(voice_reply=str(bool(on)).lower())
        self._app.cfg.voice_reply = bool(on)  # 文件里写 true / false，内存里是布尔值
        return self._app.cfg.voice_reply

    def set_voice_print(self, on: bool):
        """只听我的声音（声纹）。还没录声纹时返回 False，界面会先让录。"""
        return self._app.voice.set_print(bool(on))

    def voice_enroll(self):
        """开始录声纹（念十几秒话）。"""
        self._app.voice.enroll()

    def voice_enroll_cancel(self):
        self._app.voice.cancel_enroll()

    def voice_mine(self):
        """「是我说的」：刚才因为不像主人的声音没理会的那句话，照做，并学进声纹。"""
        self._app.voice.mine()

    def set_voice_sound(self, name: str):
        """换一个声音念回复（微软在线语音的名字，或 "system" = Windows 自带）。换完会念一句试听。"""
        return self._app.voice.set_sound(str(name))

    def set_voice_ignore_pc(self, on: bool):
        """语音操控时不听电脑自己放的声音（视频、音乐里的人声不会被当成指令）。"""
        self._app.cfg.save_keys(voice_ignore_pc_audio=str(bool(on)).lower())
        self._app.cfg.voice_ignore_pc_audio = bool(on)
        self._app.voice.set_ignore_pc(bool(on))
        return self._app.cfg.voice_ignore_pc_audio

    def check_update(self):
        return self._app.check_update()

    def do_update(self):
        self._app.start_update()

    def usage(self, force: bool = False):
        return self._app.read_usage(force)

    def set_admin_key(self, key: str):
        """先用这个密钥读一次 API 用量，读得到才保存。返回值里不含密钥。"""
        key = key.strip()
        info = usage.api_usage(key, credit=self._app.cfg.api_credit)
        if "error" in info:
            return {"ok": False, "error": info["error"]}
        usage.set_admin_key(key)
        self._app.usage_cache = None
        return {"ok": True}

    def clear_admin_key(self):
        usage.clear_admin_key()
        self._app.usage_cache = None

    def gemini_login(self):
        """开命令行窗口跑 gcloud 登录；登录完再刷新用量面板。"""
        self._app.usage_cache = None
        return gemini.login()

    def github_login(self):
        """开命令行窗口让 gh 多要一个读账单的权限；授权完再刷新用量面板。"""
        self._app.usage_cache = None
        return ghusage.login()

    def open_url(self, which: str):
        import webbrowser
        g = self._app.cfg.gemini or {}
        account = g.get("billing_account", "")
        url = {"billing": usage.BILLING_URL, "usage": usage.USAGE_URL, "admin_keys": usage.ADMIN_KEYS_DOC,
               "g_spend": gemini.SPEND_URL, "g_sdk": "https://cloud.google.com/sdk/docs/install",
               "g_credits": gemini.CREDITS_URL.format(account=account),
               "g_export": gemini.EXPORT_URL.format(account=account),
               "gh_billing": ghusage.BILLING_URL, "gh_usage": ghusage.USAGE_URL, "gh_cli": ghusage.CLI_URL}.get(which)
        if url:
            webbrowser.open(url)

    def send(self, text: str):
        self._app.submit(self._app.bot.send(text))

    def stop(self):
        self._app.submit(self._app.bot.interrupt())

    def new_chat(self):
        self._app.submit(self._app.bot.start())

    def permission(self, req_id: str, decision: str):
        self._app.resolve_permission(req_id, decision)

    def set_model(self, model: str):
        self._app.submit(self._app.bot.set_model(model))

    def set_policy(self, policy: str):
        self._app.cfg.save_keys(permission_policy=policy)

    def set_effort(self, effort: str):
        if effort in EFFORTS:
            self._app.cfg.save_keys(effort=effort)  # 下一句话生效（BotSession.send 发现变了会带着当前对话重连）

    def history(self):
        from claude_agent_sdk import list_sessions
        rows = list_sessions(directory=self._app.cfg.work_dir, limit=40)
        return [{"id": s.session_id, "title": s.custom_title or s.summary or s.first_prompt or "（无标题）",
                 "time": datetime.fromtimestamp(s.last_modified / 1000).strftime("%m-%d %H:%M")}
                for s in rows]

    def resume(self, session_id: str):
        from claude_agent_sdk import get_session_messages
        out = []
        for m in get_session_messages(session_id, directory=self._app.cfg.work_dir):
            content = (m.message or {}).get("content") if isinstance(m.message, dict) else None
            if m.parent_tool_use_id:
                continue
            if isinstance(content, str):
                text = content
            elif isinstance(content, list):
                text = "\n".join(b.get("text", "") for b in content if b.get("type") == "text")
            else:
                text = ""
            if text.strip() and not text.startswith("<"):
                out.append({"role": m.type, "text": text})
        self._app.submit(self._app.bot.start(resume=session_id))
        return out

    def set_autostart(self, on: bool):
        return autostart.set_enabled(on)

    def wifi_share(self):
        return wifi.share()

    def open_cleaner(self, theme: str = "light"):
        return self._app.open_cleaner(theme)

    def open_path(self, which: str):
        os.startfile(str({"config": CONFIG_PATH, "memory": MEMORY_PATH, "folder": ROOT}[which]))

    def hide(self):
        self._app.hide()

    def sop_cmd(self, cmd: str):
        if cmd == "restart":
            sop.restart()
        else:
            sop.send(cmd)

    def toggle_pin(self):
        return self._app.toggle_pin()

    def set_hold(self, on: bool):
        self._app._hold = bool(on)

    def set_searching(self, on: bool):
        self._app._searching = bool(on)

    def suggestions(self, refresh: bool = False):
        return self._app.suggestions(refresh)

    # ---------------- 文件搜索
    def search(self, query: str, cat: str = "all", sort: str = "smart", offset: int = 0):
        return self._app.files.search(query, cat, sort, int(offset))

    def search_icons(self, items: list):
        return shellicon.icons(items)

    def search_status(self):
        return self._app.files.status()

    def search_rebuild(self):
        self._app.files.rebuild()

    def search_open(self, path: str, query: str = ""):
        """打开文件；没固定面板的话顺手收起来，把位置让给打开的软件。"""
        try:
            os.startfile(path)
        except OSError as e:
            return {"ok": False, "error": f"打不开：{e.strerror or e}"}
        self._app.files.record_open(path, query)
        if not self._app.pinned:
            self._app.hide()
        return {"ok": True}

    def search_reveal(self, path: str, query: str = ""):
        """在资源管理器里打开所在文件夹并选中它。"""
        import subprocess
        if not os.path.exists(path):
            return {"ok": False, "error": "文件已经不在了"}
        subprocess.Popen(f'explorer /select,"{path}"')
        self._app.files.record_open(path, query, 0.5)
        if not self._app.pinned:
            self._app.hide()
        return {"ok": True}

    def search_copy(self, path: str, kind: str = "path"):
        """复制路径（文字），或复制文件本身（可以直接粘贴到微信、资源管理器）。"""
        import struct
        import win32clipboard
        win32clipboard.OpenClipboard()
        try:
            win32clipboard.EmptyClipboard()
            if kind == "file":
                files = (path + chr(0) * 2).encode("utf-16-le")
                win32clipboard.SetClipboardData(win32clipboard.CF_HDROP, struct.pack("IiiII", 20, 0, 0, 0, 1) + files)
                effect = win32clipboard.RegisterClipboardFormat("Preferred DropEffect")
                win32clipboard.SetClipboardData(effect, struct.pack("I", 1))  # DROPEFFECT_COPY
            else:
                win32clipboard.SetClipboardText(path, win32clipboard.CF_UNICODETEXT)
        finally:
            win32clipboard.CloseClipboard()

    def search_props(self, path: str):
        """系统的「属性」对话框。"""
        from win32com.shell import shell, shellcon
        shell.ShellExecuteEx(fMask=shellcon.SEE_MASK_INVOKEIDLIST, lpVerb="properties", lpFile=path, nShow=1)

    # ---------------- 随手记（发到 liyucheng.me 博客）
    def note_status(self):
        return {**self._app.blog.status(), "draft": self._app.blog.draft()}

    def note_login(self, pin: str):
        return self._app.blog.login(pin)

    def note_logout(self):
        self._app.blog.logout()

    def note_recent(self, offset: int = 0, limit: int = 5, refresh: bool = False):
        return self._app.blog.recent(offset, limit, refresh)

    def note_save(self, post: dict):
        return self._app.blog.save(post)

    def note_delete(self, pid: str):
        return self._app.blog.delete(pid)

    def note_draft(self, d: dict | None = None):
        self._app.blog.set_draft(d)

    def note_open_site(self):
        import webbrowser
        webbrowser.open(blog.SITE + "/me.html")

    def set_noting(self, on: bool):
        self._app._noting = bool(on)

    # ---------------- 密码库（密码、两步验证码、API 密钥）
    def _vault(self, fn, key: str = "data"):
        """跑一个密码库操作，把「锁着」「填错了」变成网页能显示的话。意外错误只记类型，不把内容写进日志。"""
        try:
            return {"ok": True, key: fn()}
        except vault.Locked as e:
            return {"ok": False, "locked": True, "error": str(e)}
        except vault.VaultError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            print("密码库出错：", type(e).__name__)
            return {"ok": False, "error": f"出错了（{type(e).__name__}）"}

    def vault_status(self):
        return {**self._app.vault.status(), "minutes": self._app.cfg.vault_lock_minutes,
                "sync": self._app.vault_sync.status()}

    def vault_create(self, password: str):
        return self._vault(lambda: self._app.vault.create(password))

    def vault_unlock(self, password: str):
        return self._vault(lambda: self._app.vault.unlock(password))

    def vault_lock(self):
        self._app.vault.lock()

    def vault_touch(self):
        self._app.vault.touch()

    def vault_change_password(self, old: str, new: str):
        return self._vault(lambda: self._app.vault.change_password(old, new))

    def vault_set_minutes(self, minutes):
        self._app.cfg.save_keys(vault_lock_minutes=max(0, int(minutes)))
        return self._app.cfg.vault_lock_minutes

    def vault_items(self):
        """所有条目（不含密码、密钥和备注）和分类，都按主人排的顺序。"""
        return self._vault(lambda: {"items": self._app.vault.items(), "cats": self._app.vault.cats()})

    def vault_move(self, iid: str, cat: str, before: str):
        return self._vault(lambda: self._app.vault.move(iid, cat, before))

    def vault_cat_save(self, name: str, cid: str = ""):
        return self._vault(lambda: self._app.vault.cat_save(name, cid))

    def vault_cat_move(self, cid: str, before: str):
        return self._vault(lambda: self._app.vault.cat_move(cid, before))

    def vault_cat_delete(self, cid: str):
        return self._vault(lambda: self._app.vault.cat_delete(cid))

    def vault_get(self, iid: str):
        """一条的全部内容（点「显示」「编辑」时）。"""
        return self._vault(lambda: self._app.vault.get(iid))

    def vault_codes(self):
        return self._vault(self._app.vault.codes)

    def vault_save(self, form: dict):
        return self._vault(lambda: self._app.vault.save(form))

    def vault_delete(self, iid: str):
        return self._vault(lambda: self._app.vault.delete(iid))

    def vault_copy(self, iid: str, field: str):
        return self._vault(lambda: self._app.vault.copy(iid, field))

    def vault_generate(self, length: int = 20, symbols: bool = True):
        return vault.generate(length, symbols)

    def vault_open_url(self, iid: str):
        import webbrowser
        return self._vault(lambda: webbrowser.open(self._app.vault.url(iid)))

    def _pick(self, save: bool = False, **kw) -> str | None:
        kind = webview.FileDialog.SAVE if save else webview.FileDialog.OPEN
        got = self._app.window.create_file_dialog(kind, **kw)
        return (got if isinstance(got, str) else got[0]) if got else None

    def vault_import(self, how: str):
        """导入：file 选文件，clipboard 剪贴板，screen 屏幕上的二维码。取消选文件时 data 是 None。"""
        v = self._app.vault
        if how == "clipboard":
            return self._vault(v.import_clipboard)
        if how == "screen":
            return self._vault(v.import_screen)
        path = self._pick(file_types=("导出的账号或二维码 (*.csv;*.txt;*.json;*.env;*.png;*.jpg;*.jpeg;*.webp;*.bmp)",
                                      "所有文件 (*.*)"))
        return self._vault(lambda: v.import_file(path) if path else None)

    def vault_export(self):
        path = self._pick(save=True, save_filename=f"Bot密码库备份-{datetime.now():%Y%m%d}.json")
        return self._vault(lambda: (self._app.vault.export_to(path), path)[1] if path else None)

    def vault_restore(self):
        path = self._pick(file_types=("密码库备份 (*.json)",))
        return self._vault(lambda: (self._app.vault.restore_from(path), True)[1] if path else None)

    def vault_set_aside(self):
        return self._vault(self._app.vault.set_aside)

    def vault_set_server(self, sid: str):
        """改动后自动传到哪台服务器（空 = 不传）。"""
        cfg = self._app.cfg
        sid = sid if any(s["id"] == sid for s in server.load()) else ""
        cfg.save_keys(vault_server=f'"{sid}"')   # 编号可能全是数字，YAML 里要引起来
        cfg.vault_server = sid
        self._app.vault_sync.changed()
        return self._app.vault_sync.status()

    def vault_sync_now(self):
        self._app.vault_sync.push()
        return self._app.vault_sync.status()

    def vault_remote_versions(self, sid: str):
        return self._vault(lambda: self._app.vault_sync.versions(sid))

    def vault_remote_restore(self, sid: str, name: str):
        r = self._vault(lambda: self._app.vault_sync.restore(sid, name))
        if r["ok"]:
            self.vault_set_server(sid)   # 从哪台恢复的，以后就接着同步到哪台
        return r

    # ---------------- 手机投屏
    def phone_state(self):
        return self._app.phone_state()

    def phone_setup(self):
        self._app.phone_setup()

    def phone_mirror(self, serial: str):
        return self._app.phone_mirror(serial)

    def phone_stop(self, serial: str):
        m = phone.MIRRORS.get(serial)
        if m:
            m.stop()

    def phone_key(self, serial: str, key: str):
        return phone.key(serial, key)

    def phone_shot(self, serial: str):
        try:
            path = phone.save_screenshot(serial)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "path": str(path)}

    def phone_open_shots(self):
        phone.SHOT_DIR.mkdir(parents=True, exist_ok=True)
        os.startfile(str(phone.SHOT_DIR))

    def phone_text(self, serial: str, text: str):
        return phone.type_text(serial, text)

    def phone_wireless(self, serial: str):
        return phone.to_wireless(serial)

    def phone_connect(self, addr: str):
        return phone.connect(addr)

    def phone_reconnect(self, addr: str):
        return phone.reconnect(addr)

    def phone_disconnect(self, serial: str):
        phone.disconnect(serial)

    def phone_forget(self, addr: str):
        phone.forget(addr)

    def phone_pair_qr(self):
        return self._app.phone_pair_qr()

    def phone_pair_cancel(self):
        if self._app.pairing:
            self._app.pairing.cancel()
        self._app.pairing = None

    def phone_pair_code(self, addr: str, code: str):
        return phone.pair(addr, code)

    def phone_set(self, key: str, value):
        return self._app.phone_set(key, value)

    def phone_iphone(self):
        exe = phone.iphone_receiver()
        if exe:
            os.startfile(exe)
            return {"ok": True, "started": True}
        import webbrowser
        webbrowser.open(phone.UXPLAY_URL)
        return {"ok": True, "started": False}

    # ---------------- 我的服务器（SSH）
    def server_state(self, refresh: bool = True):
        """服务器列表 + 最近一次的状态；refresh=True 时顺便在后台刷新（面板「服务器」页开着时每几秒调一次）。"""
        st = server.state()
        if refresh:
            for s in st["servers"]:
                server.refresh(s["id"], self._app.emit)
        return st

    def server_save(self, form: dict):
        return server.test_and_save(form)

    def server_remove(self, sid: str):
        server.remove(sid)

    def server_move(self, sid: str, delta: int):
        server.move(sid, int(delta))

    def server_run(self, sid: str, cmd: str):
        return server.run(sid, cmd, 30)

    def server_commands(self, sid: str, commands: list):
        return server.set_commands(sid, commands)

    def server_terminal(self, sid: str):
        return server.open_terminal(sid)


class BotApp:
    def __init__(self):
        self.cfg = Config.load()
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="bot-loop").start()
        self.bot: BotSession | None = None
        self.voice: Voice | None = None
        self.window: webview.Window | None = None
        self.hwnd = 0
        self.visible = True
        self.pinned = self.cfg.dock == "pinned"  # 固定显示；否则鼠标离开就自动收到屏幕边上
        self.auto_hidden = False  # Bot 操作鼠标时临时收起的
        self._armed = False       # 鼠标进过面板之后才会自动收起（快捷键呼出时不会马上缩回去）
        self._hold = False        # 网页说先别收（菜单开着、输入框里有字）
        self._winq: queue.Queue = queue.Queue()  # 显示 / 收起请求，全在 window-ops 线程里按顺序执行
        self._win_thread = threading.Thread(target=self._run_window_ops, daemon=True, name="window-ops")
        self._win_thread.start()
        self._animating = False
        self._searching = False   # 网页里文件搜索开着
        self._noting = False      # 网页里随手记开着
        self.blog = blog.Blog()
        self.vault = vault.Vault(self.emit, lambda: self.cfg.vault_lock_minutes)
        self.vault_sync = vaultsync.VaultSync(self.vault, lambda: str(self.cfg.vault_server or ""), self.emit)
        self._suggesting = False
        self._quitting = False
        self._cleaner: subprocess.Popen | None = None  # 缓存清理窗口（单独的进程）
        self._cleaner_lock = threading.Lock()
        self.edge: dock.EdgeHandle | None = None
        self.island: island.Island | None = None
        self._pending: dict[str, asyncio.Future] = {}
        self._events: queue.Queue = queue.Queue()
        self.tray: pystray.Icon | None = None
        self.update_info: dict | None = None  # 有新版本时：updater.check() 的结果
        self._updating = False
        self.usage_cache: dict | None = None
        self._usage_lock = threading.Lock()
        self.files = fileindex.FileSearch(self.emit, self.cfg.search_exclude, self.cfg.search_extensions)
        self.pairing: phone.QrPairing | None = None  # 无线调试扫码配对
        self._phone_dl: dict | None = None             # 投屏组件下载进度 / 出错信息
        self._iphone_cache: tuple[float, bool] = (0, False)
        fileindex.instance = self.files  # 给 Bot 的 find_files 工具用

    # ------------------------------------------------------------ 线程桥
    def submit(self, coro) -> Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def emit(self, ev: dict) -> None:
        self._events.put(ev)
        if self.island:
            self.island.on_event(ev)
        if ev["type"] == "status" and ev["state"] == "idle":
            if self.auto_hidden:
                self.auto_hidden = False
                self.show_later()
            elif not self.visible and self.edge:
                self.edge.pulse()  # 收着的时候做完了：边缘把手呼吸几下
        elif ev["type"] == "voice" and ev["state"] in ("listening", "off") and self.auto_hidden \
                and not (self.bot and self.bot.busy):
            self.auto_hidden = False   # 语音那边点完了：把刚才让路的面板放回来
            self.show_later()
        elif ev["type"] == "voice_setup" and ev["state"] == "need" and not self.visible:
            self.show_later()          # 还没下载语音模型：叫出面板，里面有下载按钮

    def _pump(self) -> None:
        """把事件批量推给网页；合并连续的文字增量，避免卡顿。"""
        while True:
            batch = [self._events.get()]
            time.sleep(0.03)
            while not self._events.empty():
                batch.append(self._events.get_nowait())
            merged: list[dict] = []
            for ev in batch:
                if ev["type"] == "text_delta" and merged and merged[-1]["type"] == "text_delta":
                    merged[-1]["text"] += ev["text"]
                else:
                    merged.append(dict(ev))
            try:
                self.window.evaluate_js(f"window.bot && bot.onEvents({json.dumps(merged, ensure_ascii=False)})")
            except Exception:
                pass

    async def ask_permission(self, req: dict) -> str:
        fut = self.loop.create_future()
        self._pending[req["id"]] = fut
        self.emit(req)
        if not self.visible:
            self.auto_hidden = False
            # 语音操控时不抢键盘焦点：主人多半直接说「可以 / 不行」，焦点留在他正在操作的软件上
            self.show_later(activate=not req.get("voice"))
        try:
            return await fut
        finally:
            self._pending.pop(req["id"], None)
            if req.get("voice"):
                self.emit({"type": "permission_done", "id": req["id"]})  # 用嘴回答的：让卡片也变成已处理

    # ------------------------------------------------------------ 语音操控
    def _voice_delegate(self, task: str) -> str:
        """语音助手把复杂任务交给主 Bot（在 Bot 的 asyncio 线程里调用）。返回给语音助手看的一句话。"""
        if self.bot.busy:
            return "主 Bot 正在忙别的任务。等它做完再交，或者请主人先说「停」。"
        self.emit({"type": "voice_task", "text": task})
        self.submit(self.bot.send(task))
        if not self.visible:
            self.auto_hidden = False
            self.show_later(activate=False)
        return "已经交给主 Bot，它会在面板里接着做。跟主人说一声就行，不用等结果。"

    def _voice_level(self, v: float) -> None:
        if self.island:
            self.island.voice_level = v

    def toggle_voice(self) -> None:
        if self.voice:
            self.voice.toggle()

    def resolve_permission(self, req_id: str, decision: str) -> None:
        fut = self._pending.get(req_id)
        if fut and not fut.done():
            self.loop.call_soon_threadsafe(fut.set_result, decision)

    # ------------------------------------------------------------ 窗口（贴边停靠）
    def _geometry(self) -> tuple[int, int, int, int]:
        """面板展开时的位置和大小（物理像素）：贴着屏幕右侧，上下留边。"""
        left, top, right, bottom = dock.work_area()
        scale = user32.GetDpiForWindow(self.hwnd) / 96 if self.hwnd else 1
        margin = int(12 * scale)
        w = int(self.cfg.panel_width * scale)
        return right - w - margin, top + margin, w, bottom - top - margin * 2

    def _place(self, show: bool = False) -> None:
        x, y, w, h = self._geometry()
        flags = win32con.SWP_NOACTIVATE | (win32con.SWP_SHOWWINDOW if show else 0)
        win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, x, y, w, h, flags)

    def _on_shown(self) -> None:
        for _ in range(50):
            self.hwnd = win32gui.FindWindow(None, TITLE)
            if self.hwnd:
                break
            time.sleep(0.1)
        if not self.hwnd:
            return
        # Win11 圆角；截图时不拍到面板自己（WDA_EXCLUDEFROMCAPTURE）
        pref = ctypes.c_int(2)
        ctypes.windll.dwmapi.DwmSetWindowAttribute(self.hwnd, 33, ctypes.byref(pref), 4)
        # 加上最小化按钮样式：任务栏点一下 / Win+D 才能最小化（随后当作收起处理）
        # 必须用 ctypes，不能用 win32gui.SetWindowLong：改样式要同步等窗口线程处理 WM_STYLECHANGING，
        # win32gui 等的时候不放 GIL；开机时 WebView2 初始化慢，窗口线程正好要跑 Python 回调、在等 GIL →
        # 两边互等，整个程序卡死，面板停在左边一片空白（v1.7 ~ v1.9 开机偶发）。ctypes 调用会先放开 GIL。
        style = user32.GetWindowLongW(self.hwnd, win32con.GWL_STYLE)
        user32.SetWindowLongW(self.hwnd, win32con.GWL_STYLE, style | win32con.WS_MINIMIZEBOX)
        self._place(show=True)
        threading.Thread(target=self._keep_on_top, daemon=True, name="on-top").start()
        threading.Thread(target=self._dock_loop, daemon=True, name="dock").start()
        # 启动时先露个面，鼠标不过来的话几秒后自己滑到边上
        threading.Timer(3, lambda: setattr(self, "_armed", True)).start()

    def _keep_on_top(self) -> None:
        """WebView 的显示/隐藏有时会丢掉置顶状态，定时补回来。"""
        flags = win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE
        while True:
            time.sleep(1.5)
            try:
                if self.visible and not (
                        win32gui.GetWindowLong(self.hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOPMOST):
                    win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, flags)
            except Exception:
                pass

    def _dock_loop(self) -> None:
        """每 40ms 看一次鼠标：碰到屏幕右边缘就滑出面板；离开面板一会儿就收起（固定模式除外）。"""
        edge_since = out_since = misplaced_since = 0.0
        scale = user32.GetDpiForSystem() / 96
        while True:
            time.sleep(0.04)
            try:
                x, y = dock.cursor()
                left, top, right, bottom = dock.work_area()
                now = time.monotonic()
                if self.visible and user32.IsIconic(self.hwnd):
                    # 被 Windows 最小化了（任务栏按钮、Win+D）：当成收起
                    self._window_op(self._minimized)
                    time.sleep(0.2)
                    continue
                if not self.visible:
                    mid = (top + bottom) / 2
                    near = x >= right - 30 * scale and abs(y - mid) < 180 * scale
                    self.edge.set_hot(near)
                    # 碰到屏幕最右边，或者停在把手上
                    at_edge = x >= right - 2 * scale or (near and x >= right - 12 * scale)
                    if (at_edge and top <= y < bottom and not self.auto_hidden
                            and not dock.mouse_down() and not dock.fullscreen_app()):
                        edge_since = edge_since or now
                        # Bot 自己在操作鼠标时要停留久一点才弹出，免得挡住它
                        if now - edge_since >= (0.6 if self.bot and self.bot.busy else 0.12):
                            edge_since = 0
                            self.show(activate=False)
                    else:
                        edge_since = 0
                    continue
                l, t, r, b = win32gui.GetWindowRect(self.hwnd)
                # 自愈：展开着却不在该在的位置（被打断的动画、分辨率 / 缩放变了）超过 1 秒就摆回去
                gx, gy, gw, gh = self._geometry()
                if not self._animating and (abs(l - gx) > 4 or abs(t - gy) > 4 or abs(r - l - gw) > 4):
                    misplaced_since = misplaced_since or now
                    if now - misplaced_since > 1.0:
                        misplaced_since = 0
                        print("面板位置不对，摆回停靠位置：", (l, t, r, b), "→", (gx, gy))
                        self._window_op(self._place)
                else:
                    misplaced_since = 0
                pad = int(8 * scale)
                if (l - pad <= x <= r + pad and t - pad <= y <= b + pad) or x >= right - 2 * scale:
                    self._armed, out_since = True, 0
                    continue
                if self.pinned or not self._armed or self._hold or self._pending or dock.mouse_down():
                    out_since = 0
                    continue
                out_since = out_since or now
                if now - out_since >= 0.7:
                    out_since = 0
                    self.hide()
            except Exception as e:
                print("停靠出错：", e)
                time.sleep(1)

    def _unminimize(self, x: int, y: int, w: int, h: int) -> None:
        """被最小化过的窗口：直接恢复到屏幕外的起点（不激活），接着再滑进来。"""
        _, _, pt_min, pt_max, _ = win32gui.GetWindowPlacement(self.hwnd)
        win32gui.SetWindowPlacement(self.hwnd, (0, 4, pt_min, pt_max, (x, y, x + w, y + h)))  # SW_SHOWNOACTIVATE

    def _bring_front(self) -> None:
        if not self.hwnd:
            return
        win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)  # 按一下 Alt，系统才允许抢前台
        win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        try:
            win32gui.SetForegroundWindow(self.hwnd)
        except Exception:
            pass

    # 所有显示 / 收起都放到 window-ops 这一个线程里按顺序做；托盘、快捷键、网页按钮、停靠循环只往队列里放请求。
    # 以前是各线程加锁后直接滑动窗口：跨线程移动窗口时，Windows 会让等待中的线程处理自己的消息，
    # 托盘线程于是在同一线程里重入（再点一下托盘 → 收起），自己等自己的锁，面板卡在半路、再也叫不动。
    def _run_window_ops(self) -> None:
        while True:
            fn, done = self._winq.get()
            try:
                fn()
            except Exception as e:
                print("窗口操作出错：", e)
            finally:
                self._animating = False
                if done:
                    done.set()

    def _window_op(self, fn, wait: bool = False) -> None:
        if threading.current_thread() is self._win_thread:
            fn()
            return
        done = threading.Event() if wait else None
        self._winq.put((fn, done))
        if done:
            done.wait(3)

    def show(self, activate: bool = True) -> None:
        self._window_op(lambda: self._show(activate))

    def show_later(self, activate: bool = False) -> None:
        self.show(activate)

    def hide(self, animate: bool = True, wait: bool = False) -> None:
        self._window_op(lambda: self._hide(animate), wait)

    def toggle(self) -> None:
        self._window_op(lambda: self._hide() if self.visible else self._show(True))

    def open_search(self) -> None:
        """搜索快捷键：叫出面板并打开文件搜索；已经在搜索就收起。"""
        def run():
            if self.visible and self._searching:
                self._hide()
                return
            self.auto_hidden = False
            self._show(True)
            self.emit({"type": "search_open"})
        self._window_op(run)

    def _show(self, activate: bool) -> None:
        """从屏幕右边滑进来（带一点回弹）。activate=False：鼠标碰边缘呼出时不抢键盘焦点。"""
        if not self.hwnd:
            return
        if not self.visible:
            x, y, w, h = self._geometry()
            right = dock.work_area()[2]
            if user32.IsIconic(self.hwnd):
                self._unminimize(right, y, w, h)
            win32gui.SetWindowPos(self.hwnd, win32con.HWND_TOPMOST, right, y, w, h, win32con.SWP_NOACTIVATE)
            user32.ShowWindow(self.hwnd, 5 if activate else 4)  # SW_SHOW / SW_SHOWNOACTIVATE
            self.visible, self._armed, self._animating = True, False, True
            threading.Thread(target=self.edge.hide, daemon=True).start()
            self.emit({"type": "shown"})
            dock.slide(self.hwnd, right, x, y, 320, dock.ease_out_back)
            self._animating = False
        self._place()  # 最后再精确摆一次（也顺便纠正任何偏移）
        if activate:
            self._bring_front()
            self.emit({"type": "focus"})

    def _hide(self, animate: bool = True) -> None:
        """滑出屏幕右边，只留边缘的小把手。"""
        if not self.visible or not self.hwnd:
            return
        self.visible = False
        if animate:
            self._animating = True
            l, t, r, b = win32gui.GetWindowRect(self.hwnd)
            dock.slide(self.hwnd, l, dock.work_area()[2] + 2, t, 180, dock.ease_in_cubic)
            self._animating = False
        user32.ShowWindow(self.hwnd, 0)
        self.emit({"type": "hidden"})  # 网页里暂停流体背景、3D 形象
        threading.Thread(target=self.edge.show, daemon=True).start()

    def _minimized(self) -> None:
        if self.visible and user32.IsIconic(self.hwnd):
            self.visible = False
            user32.ShowWindow(self.hwnd, 0)
            self.emit({"type": "hidden"})
            threading.Thread(target=self.edge.show, daemon=True).start()

    def toggle_pin(self) -> bool:
        self.pinned = not self.pinned
        self._armed = True
        self.cfg.save_keys(dock="pinned" if self.pinned else "auto")
        return self.pinned

    def _capture_guard(self, on: bool) -> None:
        """面板平时能被截图（主人自己截图要用）；只有 Bot 自己截屏的那一下对截图隐身，免得看到、点到自己。"""
        for hwnd in (self.hwnd, self.edge.hwnd if self.edge else 0):
            if hwnd:
                user32.SetWindowDisplayAffinity(hwnd, 0x11 if on else 0)  # WDA_EXCLUDEFROMCAPTURE / WDA_NONE
        if on:
            time.sleep(0.05)  # 等 DWM 下一帧生效

    def _before_pointer(self, x: int, y: int) -> None:
        """Bot 要点击的位置被面板挡住时，先把面板收起来，任务结束后自动恢复。"""
        if self.island:
            self.island.avoid(x, y)  # 灵动岛挡着也先藏起来
        if not (self.visible and self.hwnd):
            return
        l, t, r, b = win32gui.GetWindowRect(self.hwnd)
        if l <= x <= r and t <= y <= b:
            self.auto_hidden = True
            self.hide(animate=False, wait=True)
            time.sleep(0.15)

    def _on_closing(self):
        """任务栏右键「关闭窗口」/ Alt+F4：退出整个程序（和托盘的「退出」一样）。"""
        if self._quitting:
            return True
        threading.Thread(target=self.quit, daemon=True).start()
        return False  # 先取消这次关闭，quit() 收拾好后台再真正关窗口

    # ------------------------------------------------------------ 缓存清理
    def open_cleaner(self, theme: str = "light") -> dict:
        """打开缓存清理窗口（已经开着就叫到最前面），等它出来后把面板收起来，免得挡着。"""
        with self._cleaner_lock:
            if not self._cleaner or self._cleaner.poll() is not None:
                cmd = [sys.executable] if FROZEN else [sys.executable, "-m", "bot"]
                self._cleaner = subprocess.Popen(
                    [*cmd, CLEANER_ARG, "--theme", "dark" if theme == "dark" else "light", "--parent", str(os.getpid())],
                    cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
            for _ in range(200):  # 冷启动要几秒
                hwnd = win32gui.FindWindow(None, CLEANER_TITLE)
                if hwnd and win32gui.IsWindowVisible(hwnd):
                    break
                if self._cleaner.poll() is not None:
                    return {"ok": False, "error": "缓存清理没能打开，原因见 data\\cleaner.log"}
                time.sleep(0.1)
            else:
                return {"ok": False, "error": "缓存清理窗口一直没出来，再试一次"}
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        user32.SetForegroundWindow(hwnd)
        self.hide()
        return {"ok": True}

    # ------------------------------------------------------------ 猜你想做
    def suggestions(self, refresh: bool = False) -> dict | None:
        """先返回缓存；缓存旧了（或要求换一批）就在后台让 Haiku 重新猜，猜好了推给网页。"""
        cached = suggest.load_cached()
        stale = not cached or time.time() - cached.get("ts", 0) > 2 * 3600
        if self.cfg.smart_suggestions and (refresh or stale) and not self._suggesting:
            self._suggesting = True

            def done(fut):
                self._suggesting = False
                try:
                    self.emit({"type": "suggestions", **fut.result()})
                except Exception as e:
                    print("猜你想做失败：", e)
                    self.emit({"type": "suggestions_failed"})
            self.submit(suggest.generate(self.cfg)).add_done_callback(done)
        return cached

    def on_sop_message(self, msg: dict) -> None:
        """截图工具栏的「AI」/ OCR 结果的「发给 AI」：叫出面板，把内容填进输入框，等主人补一句问题。"""
        print("SOP → Bot:", msg.get("cmd"))
        if msg.get("cmd") == "dump":  # 诊断用：把所有线程的调用栈写进日志
            import traceback
            for tid, frame in sys._current_frames().items():
                print(f"--- thread {tid}\n" + "".join(traceback.format_stack(frame)))
            return
        if msg.get("cmd") == "quit":  # MyAIBot.exe --quit：好好退出（install_local.ps1 换版本之前用）
            threading.Thread(target=self.quit, daemon=True, name="quit").start()
            return
        if msg.get("cmd") == "show":  # 又双击了一次 exe / 开始菜单
            self.auto_hidden = False
            self.show()
            return
        if msg.get("cmd") == "search":  # MacDesk 菜单栏的搜索图标
            self.open_search()
            return
        if msg.get("cmd") == "redact":  # 截图工具栏的「码」：AI 自动打码，结果写回文件，不动面板
            self.submit(redact.process(msg["path"]))
            return
        if msg.get("cmd") == "ask_image":
            text = f"请看这张截图：{msg['path']}\n"
        elif msg.get("cmd") == "ask_text":
            text = f'下面是我截图识别出的文字：\n"""\n{msg["text"]}\n"""\n'
        else:
            return
        self.auto_hidden = False
        self.show()
        self.window.evaluate_js(f"window.bot && bot.prefill({json.dumps(text, ensure_ascii=False)})")

    # ------------------------------------------------------------ 手机投屏
    PHONE_SETTINGS = {"audio": "phone_audio", "screen_off": "phone_screen_off", "on_top": "phone_on_top",
                      "max_size": "phone_max_size", "keyboard": "phone_keyboard"}

    def _phone_opts(self) -> dict:
        return {k: getattr(self.cfg, v) for k, v in self.PHONE_SETTINGS.items()}

    def phone_state(self) -> dict:
        now = time.time()
        if now - self._iphone_cache[0] > 30:
            self._iphone_cache = (now, bool(phone.iphone_receiver()))
        st = {"tools": phone.available(), "version": phone.tools_version(), "download": self._phone_dl,
              "settings": self._phone_opts(), "known": [], "iphone": self._iphone_cache[1],
              "devices": [], "mirrors": [s for s, m in phone.MIRRORS.items() if m.alive()],
              "pairing": None, "shots": str(phone.SHOT_DIR)}
        if self.pairing:
            st["pairing"] = {"state": self.pairing.state, "message": self.pairing.message, "serial": self.pairing.serial}
        if st["tools"]:
            try:
                st["devices"] = phone.devices()
                st["nearby"] = phone.nearby(st["devices"])
            except Exception as e:
                st["error"] = f"读取设备失败：{e}"
        st["known"] = phone.known_with_status(st["devices"])
        return st

    def phone_setup(self) -> None:
        """下载投屏组件（scrcpy + adb，约 11 MB）。"""
        if self._phone_dl and "pct" in self._phone_dl:
            return
        self._phone_dl = {"pct": 0}

        def run():
            def progress(done, total):
                self._phone_dl = {"pct": int(done * 100 / total) if total else 0, "mb": round(done / 1048576, 1)}
            try:
                phone.ensure_tools(progress)
                self._phone_dl = None
            except Exception as e:
                print("下载投屏组件失败：", e)
                self._phone_dl = {"error": f"下载失败：{e}"}
            self.emit({"type": "phone", "event": "changed"})
        threading.Thread(target=run, daemon=True, name="phone-setup").start()

    def phone_pair_qr(self) -> dict:
        if self.pairing:
            self.pairing.cancel()
        self.pairing = phone.QrPairing()
        return {"qr": self.pairing.qr_png(), "name": self.pairing.name}

    def phone_set(self, key: str, value) -> dict:
        field = self.PHONE_SETTINGS.get(key)
        if not field:
            return self._phone_opts()
        if key == "max_size":
            value = int(value)
        elif key == "keyboard":
            value = "uhid" if value == "uhid" else "sdk"
        else:
            value = bool(value)
        self.cfg.save_keys(**{field: value})
        if key == "on_top":  # 置顶马上生效，其他的下次投屏生效
            for m in list(phone.MIRRORS.values()):
                m.set_on_top(value)
        return self._phone_opts()

    def _phone_place(self, ratio: float) -> tuple[int, int, int, int]:
        """投屏窗口放在面板左边（中间留出工具条的位置），上下居中，高度占屏幕的 82%。"""
        left, top, right, bottom = dock.work_area()
        scale = user32.GetDpiForSystem() / 96
        h = int((bottom - top) * 0.82)
        w = round(h * ratio)
        x = right - int((self.cfg.panel_width + 24) * scale) - int(76 * scale) - w
        return max(left + int(12 * scale), x), top + (bottom - top - h) // 2, w, h

    def phone_mirror(self, serial: str) -> dict:
        m = phone.MIRRORS.get(serial)
        if m and m.alive():
            m.focus()
            return {"ok": True, "already": True}
        try:
            m = phone.Mirror(serial, self._phone_opts(), self._phone_place, self.emit, self._phone_bar)
            phone.MIRRORS[serial] = m
            m.start()
        except Exception as e:
            phone.MIRRORS.pop(serial, None)
            return {"ok": False, "error": f"投屏没能启动：{e}"}
        return {"ok": True}

    def _phone_bar(self, serial: str, action: str) -> None:
        """投屏窗口旁边工具条的按钮。"""
        m = phone.MIRRORS.get(serial)
        if action == "pin":
            if m:
                m.set_on_top(not m.on_top)
        elif action == "close":
            if m:
                m.stop()
        elif action == "screenshot":
            try:
                path = phone.save_screenshot(serial)
                msg = f"已保存到「{path.parent}」，也复制好了，可以直接粘贴"
            except Exception as e:
                msg = str(e)
            if self.tray:
                self.tray.notify(msg, "手机截图")
        elif action in ("type", "ask"):
            name = m.name if m else "手机"
            self.auto_hidden = False
            self.show(activate=True)
            if action == "type":
                self.emit({"type": "phone_open", "serial": serial, "focus": "text"})
            else:
                text = f"（在手机「{name}」上操作）帮我"
                self.window.evaluate_js(f"window.bot && bot.prefill({json.dumps(text, ensure_ascii=False)}, true)")
        else:
            phone.key(serial, action)

    def open_note(self) -> None:
        """随手记快捷键：叫出面板直接开写；已经在写就收起（草稿会自动保存）。"""
        def run():
            if self.visible and self._noting:
                self._hide()
                return
            self.auto_hidden = False
            self._show(True)
            self.emit({"type": "note_open"})
        self._window_op(run)

    def open_phone(self) -> None:
        def run():
            self.auto_hidden = False
            self._show(True)
            self.emit({"type": "phone_open"})
        self._window_op(run)

    # ------------------------------------------------------------ 用量
    def read_usage(self, force: bool = False) -> dict:
        """订阅额度 + API 用量 + GitHub 额度，同时读；60 秒内重复打开用缓存。"""
        with self._usage_lock:
            if not force and self.usage_cache and time.time() - self.usage_cache["ts"] < 60:
                return self.usage_cache
            sub_future = self.submit(usage.subscription())
            gem: dict = {}
            gem_thread = threading.Thread(target=lambda: gem.update(gemini.usage(self.cfg.gemini)), daemon=True)
            gem_thread.start()
            gh: dict = {}
            gh_thread = threading.Thread(target=lambda: gh.update(ghusage.usage(force)), daemon=True)
            gh_thread.start()
            api = usage.api_usage(credit=self.cfg.api_credit)
            try:
                tokens = tokenstats.summary()  # 本机 token 用量折合 API 价格
            except Exception as e:
                tokens = {"error": f"统计 token 用量失败：{e}"}
            try:
                sub = sub_future.result(timeout=40)
            except Exception as e:
                sub = {"error": f"读取订阅用量失败：{e}"}
            gem_thread.join(timeout=60)
            if not gem:
                gem = {"error": "读取 Google 账单失败或超时"}
            gh_thread.join(timeout=60)
            if not gh:
                gh = {"error": "读取 GitHub 用量失败或超时"}
            self.usage_cache = {"sub": sub, "api": api, "gemini": gem, "github": gh, "tokens": tokens,
                                "ts": time.time(), "time": datetime.now().strftime("%H:%M")}
            return self.usage_cache

    # ------------------------------------------------------------ 更新
    def check_update(self) -> dict:
        info = updater.check()
        print("检查更新：", {k: v for k, v in info.items() if k != "notes"})
        if info["available"]:
            self.update_info = info
            self.emit({"type": "update", "state": "available", "version": info["version"],
                       "notes": info["notes"], "size": info.get("size", 0)})
            if self.tray:
                self.tray.update_menu()
        return info

    def _update_loop(self) -> None:
        """启动 10 秒后查一次，之后每 6 小时查一次。"""
        time.sleep(10)
        while self.cfg.check_updates and not self.update_info:
            self.check_update()
            time.sleep(6 * 3600)

    def start_update(self) -> None:
        """下载更新包 → 后台静默安装 → 退出；安装程序装完会重新启动 Bot。"""
        if self._updating or not self.update_info:
            return
        self._updating = True

        def run():
            last = -1

            def progress(done, total):
                nonlocal last
                pct = int(done * 100 / total) if total else 0
                if pct != last:
                    last = pct
                    self.emit({"type": "update", "state": "downloading", "pct": pct})

            try:
                path = updater.download(self.update_info, progress)
                self.emit({"type": "update", "state": "installing"})
                updater.install(path)
                time.sleep(1)
                self.quit()
            except Exception as e:
                print("更新失败：", e)
                self._updating = False
                self.emit({"type": "update", "state": "error", "message": f"更新失败：{e}"})

        threading.Thread(target=run, daemon=True, name="update").start()

    def _tray_check_update(self) -> None:
        def run():
            info = self.check_update()
            if info["available"]:
                self.auto_hidden = False
                self.show()
            elif self.tray:
                self.tray.notify(info.get("error") or f"已是最新版本 v{__version__}", TITLE)
        threading.Thread(target=run, daemon=True).start()

    # ------------------------------------------------------------ 托盘
    def _sop_menu(self) -> pystray.Menu:
        """截图 / OCR / 快捷短语（sop/bin/SOP.exe）的菜单，热键显示读自它的 config.json。"""
        def item(label, cmd, hk=None):
            if hk:
                label = f"{label}　{sop.hotkey(*hk).upper()}"
            return pystray.MenuItem(label, lambda: sop.send(cmd))
        return pystray.Menu(
            item("截图", "capture", ("capture", "hotkeySnip", "F1")),
            item("录屏（再按一次停止）", "record", ("record", "hotkeyRecord", "ctrl+F1")),
            item("打开录屏文件夹", "record-folder"),
            item("贴图（剪贴板）", "pin", ("capture", "hotkeyPin", "F3")),
            item("截图识字", "ocr", ("ocr", "hotkeyScreenshot", "win+alt+c")),
            item("识别剪贴板图片", "ocr-clipboard", ("ocr", "hotkeyClipboard", "win+alt+v")),
            item("上次识别结果", "ocr-last"),
            item("关闭所有贴图", "pins-close"),
            pystray.Menu.SEPARATOR,
            item("编辑快捷短语（r1 → [1]）", "hotstrings-edit"),
            item("编辑热键与工作流（config.json）", "edit-config"),
            item("热键一览", "hotkeys"),
            pystray.MenuItem("重启这个模块", lambda: sop.restart()),
        )

    def _tray(self) -> None:
        menu = pystray.Menu(
            pystray.MenuItem("显示 / 隐藏", lambda: self.toggle(), default=True),
            pystray.MenuItem("新对话", lambda: (self.submit(self.bot.start()), self.window.evaluate_js("bot.clear()"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("截图与识字", self._sop_menu(), visible=sop.available()),
            pystray.MenuItem(lambda _: "结束语音操控" if self.voice and self.voice.active
                             else f"语音操控　{self.cfg.voice_hotkey.upper()}", lambda: self.toggle_voice()),
            pystray.MenuItem("随手记", lambda: self.open_note()),
            pystray.MenuItem("手机投屏", lambda: self.open_phone()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("打开配置文件", lambda: os.startfile(str(CONFIG_PATH))),
            pystray.MenuItem(lambda _: f"更新到 v{self.update_info['version']}" if self.update_info else "",
                             lambda: (self.show(), self.start_update()), visible=lambda _: bool(self.update_info)),
            pystray.MenuItem(f"检查更新（当前 v{__version__}）", lambda: self._tray_check_update()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出", lambda: self.quit()),
        )
        self.tray = pystray.Icon("my-ai-bot", make_icon(64, face=True), f"{TITLE} v{__version__}（{self.cfg.hotkey}）", menu)
        self.tray.run_detached()

    def quit(self) -> None:
        if self._quitting:
            return
        self._quitting = True
        self.vault.clear_clipboard()  # 刚复制的密码别留在剪贴板里
        self.vault.lock()
        self.vault_sync.flush()       # 刚改的还没传到服务器：抓紧传一下
        try:
            if self.voice and self.voice.active:
                self.submit(self.voice._stop()).result(timeout=4)
        except Exception:
            pass
        try:
            self.submit(self.bot.stop()).result(timeout=5)
        except Exception:
            pass
        sop.stop()
        if self._cleaner and self._cleaner.poll() is None:
            self._cleaner.terminate()  # 同一个 exe，开着的话更新时覆盖不了
        try:
            phone.shutdown()  # 关掉投屏窗口和 adb 服务（不然更新时 adb.exe 被占用，覆盖不了）
        except Exception:
            pass
        if self.tray:
            self.tray.stop()
        if self.island:
            self.island.close()
        # 保险：窗口关了但进程卡在退出阶段时强制结束，否则更新安装程序会一直等它
        threading.Timer(5, lambda: os._exit(0)).start()
        self.window.destroy()

    # ------------------------------------------------------------ 启动
    def run(self) -> None:
        if not FROZEN and not autostart.LAUNCHER.exists():  # exe 版双击 exe 即可
            autostart.write_launcher(autostart.LAUNCHER)
        if FROZEN:
            autostart.maintain()  # 开机自启指向当前这份程序（比如从源码版换成安装版）
        self.bot = BotSession(self.cfg, self.emit, self.ask_permission)
        self.voice = Voice(self.cfg, self.loop, self.emit, self.ask_permission, self.resolve_permission,
                           self._voice_delegate, lambda: self.submit(self.bot.interrupt()), self._voice_level)
        desktop.before_pointer = self._before_pointer
        desktop.capture_guard = self._capture_guard
        phone_tools.open_mirror = self.phone_mirror
        self.window = webview.create_window(
            TITLE, str(UI_DIR / "index.html"), js_api=Api(self), width=self.cfg.panel_width, height=800,
            frameless=True, easy_drag=False, on_top=True, background_color="#f5f5f7", text_select=True,
        )
        self.window.events.closing += self._on_closing
        self.edge = dock.EdgeHandle()
        try:  # 顶部灵动岛（液态玻璃）；出问题不影响面板
            self.island = island.Island(
                {"panel": lambda: self.show(True), "search": self.open_search, "phone": self.open_phone,
                 "note": self.open_note, "voice": self.toggle_voice,
                 "stop": lambda: self.submit(self.bot.interrupt())},
                panel_visible=lambda: self.visible)
            self.island.set_enabled(self.cfg.island)
        except Exception as e:
            print("灵动岛启动失败：", e)
        self.window.events.shown += lambda: threading.Thread(target=self._on_shown, daemon=True).start()
        threading.Thread(target=self._pump, daemon=True, name="ui-pump").start()
        self.submit(self.bot.start())
        threading.Thread(target=hotkey_loop, args=(self.cfg.hotkey, self.toggle), daemon=True,
                         name="hotkey").start()
        if self.cfg.search_hotkey:
            threading.Thread(target=hotkey_loop, args=(self.cfg.search_hotkey, self.open_search), daemon=True,
                             name="search-hotkey").start()
        if self.cfg.note_hotkey:
            threading.Thread(target=hotkey_loop, args=(self.cfg.note_hotkey, self.open_note), daemon=True,
                             name="note-hotkey").start()
        if self.cfg.voice_hotkey:
            threading.Thread(target=hotkey_loop, args=(self.cfg.voice_hotkey, self.toggle_voice), daemon=True,
                             name="voice-hotkey").start()
        self.files.start()
        self.vault_sync.start()
        tokenstats.warm_up(delay=45)  # 第一次要读几个 GB 的会话记录：等开机忙完再在后台读
        sop.listen(self.on_sop_message)
        sop.start()  # 截图 / OCR / 快捷短语，几百毫秒就绪，不等面板
        self._tray()
        # 配对过的手机进了同一个 Wi-Fi 就自动连上（组件还没下载时，下载完下一轮就开始）
        threading.Thread(target=phone.auto_connect_loop,
                         args=(lambda: self.emit({"type": "phone", "event": "changed"}),),
                         daemon=True, name="phone-auto").start()
        if FROZEN:
            threading.Thread(target=self._update_loop, daemon=True, name="update-check").start()
        # 窗口 / 任务栏图标用多尺寸的 icon.ico（和 exe、托盘同一个形象），高 DPI 下也清楚
        webview.start(debug="--debug" in sys.argv, icon=str(UI_DIR / "icon.ico"))


def main() -> None:
    if "--selftest" in sys.argv:   # 发布前的打包自检（见 bot/voice/selftest.py），不启动界面
        from .voice import selftest
        os._exit(selftest.run())
    # 只允许运行一个实例；重复启动时把已有面板叫出来
    ctypes.windll.kernel32.CreateMutexW(None, False, "MyAIBot.SingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        ipc = win32gui.FindWindow(None, sop.BOT_WINDOW)
        if ipc:
            user32.AllowSetForegroundWindow(0xFFFFFFFF)  # ASFW_ANY：让已运行的那个可以抢到前台
            sop._send_copydata(ipc, json.dumps({"cmd": "quit" if "--quit" in sys.argv else "show"}))
        return
    if "--quit" in sys.argv:   # 本来就没在运行
        return
    (ROOT / "data").mkdir(exist_ok=True)
    sys.stdout = sys.stderr = open(ROOT / "data" / "app.log", "a", encoding="utf-8", buffering=1)
    print(f"\n==== 启动 v{__version__} {datetime.now():%Y-%m-%d %H:%M:%S} ====")
    import logging  # pywebview 等库的报错也写进 app.log
    logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="%(name)s %(levelname)s: %(message)s")
    BotApp().run()
    print(f"==== 退出 {datetime.now():%H:%M:%S} ====")
    os._exit(0)  # 窗口已关闭：不等残留的后台线程（托盘、SDK 子进程管道），立即结束进程
