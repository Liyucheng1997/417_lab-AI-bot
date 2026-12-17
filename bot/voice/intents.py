"""本地直通：不用问模型就能做的常用口令（复制、往下滚、打开微信、切到 Chrome、点一下发送、音量调到 30…）。

模型再快也要将近一秒；这些口令在本机直接认、直接做，说完就动。
只有整句话完全对上某个口令才直接做；对不上的、带「然后 / 再 / 给谁…」的复合句子，一律交给模型。
字对不上时再按读音对一次（sound.py）：口音、同音错字造成的『往下棍』『英亮调小一点』『打开微性』照样认得出。
parse() 不碰电脑（方便测试），run() 才真的动手。
"""
from __future__ import annotations

import ctypes
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from . import sound

PUNCT = r"[\s，。！？、,.!?；;：:~…\"'“”‘’（）()]+"
LEAD = re.compile(r"^(嗯+|呃+|啊+|哦+|那个|那|然后|请你?|麻烦你?|帮我|帮忙|给我|你|把)+")
TAIL = re.compile(r"(一下子?|吧|啊|呀|呢|哦|嘛|好吗|可以吗|行吗|好不好|谢谢)+$")


def norm(text: str) -> str:
    """去掉标点、空格、口头语，转小写：『嗯，帮我往下滚一下吧。』→『往下滚』"""
    n = re.sub(PUNCT, "", text).lower()
    for _ in range(3):
        m = TAIL.sub("", LEAD.sub("", n))
        if m == n or not m:
            break
        n = m
    return n


@dataclass
class Intent:
    kind: str            # keys / window / scroll / volume / media / click_here / click_text / type / open / focus / control / reply / shot
    label: str           # 灵动岛上显示什么
    arg: Any = None
    instant: bool = True   # 口令是封闭的（后面不会还有半句），听完马上做；False = 稍等一下看主人是不是还没说完


# ---------------------------------------------------------------- 口令表
def _table(rows):
    return [(re.compile(p), a, label) for p, a, label in rows]


KEYS = _table([
    (r"复制|拷贝", "ctrl+c", "复制"),
    (r"粘贴|贴上", "ctrl+v", "粘贴"),
    (r"剪切", "ctrl+x", "剪切"),
    (r"撤销|撤回上一步|后悔", "ctrl+z", "撤销"),
    (r"重做|恢复撤销", "ctrl+y", "重做"),
    (r"全选", "ctrl+a", "全选"),
    (r"保存", "ctrl+s", "保存"),
    (r"刷新(页面|网页)?", "f5", "刷新"),
    (r"(按)?(回车|确定|确认)", "enter", "回车"),
    (r"删除|删掉|按删除", "delete", "删除"),
    (r"退格|退一格|删一个字", "backspace", "退格"),
    (r"取消|按esc|关掉弹窗|关闭弹窗", "esc", "取消"),
    (r"(按)?空格", "space", "空格"),
    (r"(新建|新开|开个?|打开)(一个)?新?标签页?|新标签页?", "ctrl+t", "新标签页"),
    (r"(关闭|关掉|关了)(这个|当前)?标签页?", "ctrl+w", "关闭标签页"),
    (r"(下一个|下个|切换)标签页?", "ctrl+tab", "下一个标签页"),
    (r"(上一个|上个)标签页?", "ctrl+shift+tab", "上一个标签页"),
    (r"(恢复|重新打开)(刚才的?|关闭的|上一个)?标签页?", "ctrl+shift+t", "恢复标签页"),
    (r"后退|返回|(返回|回到?)上一页", "alt+left", "后退"),
    (r"前进", "alt+right", "前进"),
    (r"下一页|(往|向)下翻页?|翻页|下翻", "pagedown", "下一页"),
    (r"上一页|(往|向)上翻页?|上翻", "pageup", "上一页"),
    (r"(页面|字体?)?放大(一?点)?", "ctrl+=", "放大"),
    (r"(页面|字体?)?缩小(一?点)?", "ctrl+-", "缩小"),
    (r"(恢复|原始|实际)(大小|比例)", "ctrl+0", "恢复大小"),
    (r"(显示|回到?|返回)桌面", "win+d", "显示桌面"),
    (r"切换窗口|换个窗口|上一个窗口|切回去|切回上一个(窗口)?", "alt+tab", "切换窗口"),
    (r"(窗口)?(放|靠|贴|移|挪)(到)?左(边|半屏|侧|半边)?", "win+left", "靠左"),
    (r"(窗口)?(放|靠|贴|移|挪)(到)?右(边|半屏|侧|半边)?", "win+right", "靠右"),
    (r"((滚动?|翻|回|跳|拉|去)到|回)(最)?(顶部?|上面|开头|页首|顶上)|最上面|顶部", "ctrl+home", "到顶部"),
    (r"((滚动?|翻|回|跳|拉|去)到)(最)?(底部?|下面|末尾|最后|页尾|底下)|最下面|底部", "ctrl+end", "到底部"),
])
# 单独说「关闭 / 关掉」是关当前窗口
WINDOW = _table([
    (r"(这个|当前)?(窗口)?最小化(窗口)?", "min", "最小化"),
    (r"(这个|当前)?(窗口)?最大化(窗口)?", "max", "最大化"),
    (r"(窗口)?还原(窗口)?|恢复窗口", "restore", "还原窗口"),
    (r"(它|这个|当前)?(窗口|软件|程序|应用)?(关闭|关掉|关了)(它|这个|当前)?(窗口|软件|程序|应用)?", "close", "关闭窗口"),
    (r"锁屏|锁定(电脑|屏幕)", "lock", "锁屏"),
])
MEDIA = _table([
    (r"暂停(播放|音乐|视频)?|(继续)?播放(音乐|视频)?", 0xB3, "播放 / 暂停"),
    (r"下一首|下一曲|切歌|换一首|下首歌?", 0xB0, "下一首"),
    (r"上一首|上一曲|上首歌?", 0xB1, "上一首"),
])
STOP = re.compile(r"停|停下来?|停止|别动|住手|等|等等|等会儿?|打住|不对|错了|stop")
END = re.compile(r"(退出|结束|关闭|关掉|停止)语音(模式|操控|控制|助手)?|再见|拜拜|你?(可以)?(退下|休息)了?|没事了")
YES = re.compile(r"可以|好的?|行|确认|确定|同意|允许|是的?|对的?|嗯|ok|okay|yes|没问题|做吧|继续|执行")
NO = re.compile(r"不|不行|不要|不可以|不用|拒绝|取消|别|no|算了|停")
SHOT = re.compile(r"截图|截个图|截屏")

AMOUNT = r"(?P<amt>一点点?|一些|多一?点|很多|一大段|半页)?"
SCROLL_DOWN = re.compile(rf"(再|继续)?((向|往|朝)下面?(滚动?|滑动?|翻动?|拉|划|走|看)?|下(滚动?|滑动?|拉|划)){AMOUNT}")
SCROLL_UP = re.compile(rf"(再|继续)?((向|往|朝)上面?(滚动?|滑动?|翻动?|拉|划|走|看)?|上(滚动?|滑动?|拉|划)){AMOUNT}")
REPEAT = re.compile(r"继续|再来|再滚|继续滚|接着滚|再多一?点")
NOTCHES = {"一点": 3, "一点点": 2, "一些": 4, "多点": 14, "多一点": 14, "很多": 16, "一大段": 16, "半页": 5}

VOL_UP = re.compile(r"(声音|音量)(调|开|放)?(大|高|响)(一?点|一些)?|大点声|大声(一?点)?|(调|放)大(声音|音量)")
VOL_DOWN = re.compile(r"(声音|音量)(调|开|放)?(小|低|轻)(一?点|一些)?|小点声|小声(一?点)?|(调|放)小(声音|音量)")
VOL_MUTE = re.compile(r"(取消)?静音|(关闭|关掉|打开|恢复)声音")
VOL_SET = re.compile(r"(声音|音量)(调|设|开|放)?(到|成|为)?(百分之)?(?P<n>\d{1,3})(%|％)?")

# 单独一个「点」字太容易被杂音误认出来，必须带上「这里 / 这个」
CLICK_HERE = re.compile(r"(?P<how>点击|单击|双击|右键点击|右击|右键)(这个|这里|这儿|这|此处)?|(?P<how2>点(一?下)?)(这个|这里|这儿|这|此处)")
CLICK_TEXT = re.compile(r"(?P<how>点击|点开|点一下|点下|点|单击|双击|右键点击|右击|右键)(?P<t>.+)")
PRESS = re.compile(r"(按下|按住?|敲)(一下)?(?P<t>.+)")
TYPE = re.compile(r"^(输入文字|输入|打字|键入|写上|写下|打出)[:：，,\s]*(?P<t>[^法].*)$", re.S)
OPEN = re.compile(r"(打开|启动|运行|开启|开)(?P<t>.+)")
FOCUS = re.compile(r"(切换?到|切回|回到|转到|跳到|切)(?P<t>.+)")
SEARCH = re.compile(r"用?(?P<e>百度|谷歌|必应|bing|google)(一下|搜索|搜一下|搜|查一下|查)(?P<q>.+)")
DRIVE = re.compile(r"([a-z])盘")
# 只是读音对上、字不对的时候，这几个动作不直接做（删东西、发出去、关掉、锁屏：做错了收不回来），交给模型去判断
CAREFUL = {"delete", "enter", "close", "ctrl+w", "lock"}
# 这些词出现在「打开 X」的 X 里，说明后面还有别的事：交给模型
COMPOUND = re.compile(r"然后|接着|之后|再|并且?|顺便|给|把|里的|中的|上的|发消息|搜索|查一?下")

SPOKEN_KEYS = {
    "回车": "enter", "enter": "enter", "空格": "space", "退格": "backspace", "删除": "delete", "delete": "delete",
    "tab": "tab", "制表": "tab", "esc": "esc", "退出": "esc", "上": "up", "下": "down", "左": "left", "右": "right",
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift", "win": "win", "windows": "win",
    "home": "home", "end": "end", "pageup": "pageup", "pagedown": "pagedown", "insert": "insert",
    **{f"f{i}": f"f{i}" for i in range(1, 13)},
}

SPECIAL = {  # 「打开 X」里不是软件的东西
    "桌面": "shell:Desktop", "下载": "shell:Downloads", "下载文件夹": "shell:Downloads", "文档": "shell:Personal",
    "我的文档": "shell:Personal", "图片": "shell:My Pictures", "音乐文件夹": "shell:My Music",
    "视频文件夹": "shell:My Video", "回收站": "shell:RecycleBinFolder", "此电脑": "shell:MyComputerFolder",
    "我的电脑": "shell:MyComputerFolder", "设置": "ms-settings:", "系统设置": "ms-settings:",
    "蓝牙设置": "ms-settings:bluetooth", "网络设置": "ms-settings:network", "wifi设置": "ms-settings:network-wifi",
    "显示设置": "ms-settings:display", "声音设置": "ms-settings:sound", "任务管理器": "taskmgr",
    "计算器": "calc", "记事本": "notepad", "资源管理器": "explorer", "文件管理器": "explorer",
    "文件资源管理器": "explorer", "控制面板": "control", "画图": "mspaint", "终端": "wt", "命令行": "wt",
}
SITES = {
    "百度": "https://www.baidu.com", "谷歌": "https://www.google.com", "google": "https://www.google.com",
    "必应": "https://www.bing.com", "b站": "https://www.bilibili.com", "哔哩哔哩": "https://www.bilibili.com",
    "bilibili": "https://www.bilibili.com", "知乎": "https://www.zhihu.com", "微博": "https://weibo.com",
    "youtube": "https://www.youtube.com", "油管": "https://www.youtube.com", "github": "https://github.com",
    "淘宝": "https://www.taobao.com", "京东": "https://www.jd.com", "小红书": "https://www.xiaohongshu.com",
    "豆瓣": "https://www.douban.com", "gmail": "https://mail.google.com", "谷歌邮箱": "https://mail.google.com",
    "谷歌翻译": "https://translate.google.com", "谷歌地图": "https://maps.google.com",
    "维基百科": "https://zh.wikipedia.org", "推特": "https://x.com", "twitter": "https://x.com",
    "chatgpt": "https://chatgpt.com", "claude": "https://claude.ai",
}
APP_ALIAS = {"vscode": "visualstudiocode", "ppt": "powerpoint", "谷歌浏览器": "googlechrome",
             "edge浏览器": "microsoftedge", "资源监视器": "resourcemonitor", "商店": "microsoftstore"}
ENGINES = {"百度": "https://www.baidu.com/s?wd=", "谷歌": "https://www.google.com/search?q=",
           "google": "https://www.google.com/search?q=", "必应": "https://www.bing.com/search?q=",
           "bing": "https://www.bing.com/search?q="}


def _full(pattern: re.Pattern, n: str):
    return pattern.fullmatch(n)


def _spoken_combo(t: str) -> str | None:
    """『ctrl加c』『control shift esc』『f5』『上键』→ pyautogui 的按键写法；认不出就是 None。"""
    t = re.sub(r"键|方向", "", t.replace("＋", "+"))
    parts = [p for p in re.split(r"\+|加|和", t) if p]
    if len(parts) == 1 and parts[0] not in SPOKEN_KEYS:  # 没有「加」：ctrlc / controlshiftesc
        rest, parts = parts[0], []
        while rest:
            hit = next((k for k in sorted(SPOKEN_KEYS, key=len, reverse=True) if rest.startswith(k)), None)
            if hit:
                parts.append(hit)
                rest = rest[len(hit):]
            elif len(rest) == 1 and rest.isalnum() and rest.isascii():
                parts.append(rest)
                rest = ""
            else:
                return None
    keys = []
    for p in parts:
        if p in SPOKEN_KEYS:
            keys.append(SPOKEN_KEYS[p])
        elif len(p) == 1 and p.isalnum() and p.isascii():
            keys.append(p)
        else:
            return None
    return "+".join(keys) if keys else None


class Local:
    """认口令 + 执行。find_app / find_window 可以换成假的来测试。"""

    def __init__(self, find_app=None, find_window=None):
        self.find_app = find_app or self._find_app
        self.find_window = find_window or self._find_window
        self.last_scroll: tuple[int, float] | None = None   # (方向 * 格数, 时间)
        self._apps: dict[str, str] = {}
        self._apps_at = 0.0
        self._apps_lock = threading.Lock()

    # ------------------------------------------------------------ 认
    def parse(self, text: str, pending: bool = False, expecting: bool = False) -> Intent | None:
        """pending：正等主人确认一个高危操作；expecting：Bot 刚问了主人一个问题（这时除了停止，都交给模型）。"""
        n = norm(text)
        if not n:
            return None
        if pending:   # 确认高危操作：必须字字对上，不按读音猜
            if _full(YES, n):
                return Intent("reply", "允许", True)
            if _full(NO, n):
                return Intent("reply", "拒绝", False)
            return None
        it = self._match(text, n, expecting, False)
        if it is None and sound.OK and len(n) > 1:       # 字对不上：按读音再对一次（单独一个字不猜）
            it = self._match(text, n, expecting, True)
        return it or None

    def _match(self, text: str, n: str, expecting: bool, loose: bool) -> Intent | None | bool:
        """loose=False 按字对，loose=True 按读音对。
        返回 None = 哪个口令都不是；False = 是个口令的样子但这里办不了（交给模型，也不用再按读音对了）。"""
        _full = sound.full if loose else globals()["_full"]
        pick = sound.pick if loose else (lambda table, name, default=None: table.get(name, default))
        begins = (lambda s, c: sound.same(s[:1], c)) if loose else (lambda s, c: s.startswith(c))
        if not loose and _full(END, n):   # 结束语音只按字对：读音沾边就退出太烦人
            return Intent("control", "结束语音", "end")
        if _full(STOP, n):
            return Intent("control", "停", "stop")
        if expecting:
            return None
        for pattern, action, label in WINDOW:
            if _full(pattern, n) and not (loose and action in CAREFUL):
                return Intent("window", label, action)
        for pattern, keys, label in KEYS:
            if _full(pattern, n) and not (loose and keys in CAREFUL):
                return Intent("keys", label, keys)
        if _full(SHOT, n):
            return Intent("shot", "截图")
        for pattern, sign in ((SCROLL_DOWN, -1), (SCROLL_UP, 1)):
            m = _full(pattern, n)
            if m:
                return Intent("scroll", "向下滚" if sign < 0 else "向上滚", sign * pick(NOTCHES, m.group("amt") or "", 7))
        if _full(REPEAT, n) and self.last_scroll and time.monotonic() - self.last_scroll[1] < 40:
            return Intent("scroll", "继续滚", self.last_scroll[0])
        m = _full(VOL_SET, n)
        if m and int(m.group("n")) <= 100:
            return Intent("volume", f"音量 {m.group('n')}%", int(m.group("n")))
        if _full(VOL_UP, n):
            return Intent("volume", "音量 +", "up")
        if _full(VOL_DOWN, n):
            return Intent("volume", "音量 −", "down")
        if _full(VOL_MUTE, n):
            return Intent("volume", "静音", "mute")
        for pattern, vk, label in MEDIA:
            if _full(pattern, n):
                return Intent("media", label, vk)
        m = _full(CLICK_HERE, n)
        if m:
            how = m.group("how") or m.group("how2")
            if begins(how, "双"):
                return Intent("click_here", "双击", ("left", 2))
            if begins(how, "右"):
                return Intent("click_here", "右键", ("right", 1))
            return Intent("click_here", "点击", ("left", 1))
        m = _full(PRESS, n)
        if m:
            combo = _spoken_combo(m.group("t"))
            if combo:
                return Intent("keys", "按 " + combo, combo)
        # 「输入 …」要保留原话里的标点和大小写（要打的字不能按读音猜，所以只按字对）
        raw = re.sub("^" + PUNCT, "", LEAD.sub("", re.sub("^" + PUNCT, "", text)))
        m = None if loose else TYPE.match(raw)
        if m:
            words = re.sub(r"[。.\s]+$", "", m.group("t").strip())
            if words:
                return Intent("type", "输入：" + words[:20], words, instant=False)
        m = _full(SEARCH, n)
        if m:
            q, engine = m.group("q"), pick(ENGINES, m.group("e"))
            if q and engine:
                return Intent("open", f"{m.group('e')}搜索：{q[:16]}", engine + quote(q), instant=False)
        m = _full(OPEN, n)
        if m:
            t = re.sub(r"^(一下|一个|这个)|(软件|程序|应用|app|网站|网页)$", "", m.group("t"))
            if 1 < len(t) <= 16 and not COMPOUND.search(t):
                drive = DRIVE.fullmatch(t)
                target = (f"{drive.group(1).upper()}:\\" if drive else None) \
                    or sound.pick(SPECIAL, t) or sound.pick(SITES, t) or self.find_app(t)
                if target:
                    return Intent("open", "打开 " + t, target)
            return False
        m = _full(FOCUS, n)
        if m:
            t = re.sub(r"(窗口|软件|程序|应用|那边|那里)$", "", m.group("t"))
            if 1 < len(t) <= 16 and not COMPOUND.search(t):
                title = self.find_window(t)
                if title:
                    return Intent("focus", "切到 " + t, title)
                target = self.find_app(t)
                if target:
                    return Intent("open", "打开 " + t, target)
            return False
        # 「点击 X」的 X 要在屏幕上按字去找，读音对上没用：只按字对
        m = None if loose else _full(CLICK_TEXT, n)
        if m:
            t = re.sub(r"^(一下|那个|这个)|(按钮|按键|选项|菜单|链接|图标)$", "", m.group("t"))
            how = m.group("how")
            if 0 < len(t) <= 12 and not COMPOUND.search(t):
                opts = ("left", 2) if how.startswith("双") else ("right", 1) if how.startswith("右") else ("left", 1)
                return Intent("click_text", "点击 " + t, (t, *opts), instant=False)
        return None

    # ------------------------------------------------------------ 找软件 / 窗口
    def warm(self) -> None:
        threading.Thread(target=self._load_apps, daemon=True, name="voice-apps").start()
        if sound.OK:   # 拼音表第一次用要加载一下，提前做掉
            threading.Thread(target=sound.key, args=("预热",), daemon=True, name="voice-pinyin").start()

    def _load_apps(self) -> None:
        """开始菜单里所有软件（含商店应用）：名字 → 启动方式。每 5 分钟重读一次。"""
        with self._apps_lock:
            if self._apps and time.monotonic() - self._apps_at < 300:
                return
            apps: dict[str, str] = {}
            try:
                import pythoncom
                import win32com.client
                pythoncom.CoInitialize()
                folder = win32com.client.Dispatch("Shell.Application").NameSpace("shell:AppsFolder")
                for item in folder.Items():
                    name = " ".join((item.Name or "").lower().split())
                    if name and not re.search(r"卸载|uninstall|帮助|help|readme|说明|网站|website", name):
                        apps.setdefault(name, "shell:AppsFolder\\" + item.Path)
            except Exception as e:
                print("语音：读取软件列表失败：", e)
            if not apps:  # 退路：开始菜单和桌面上的快捷方式
                from ..tools.desktop import START_MENU_DIRS
                for d in START_MENU_DIRS:
                    if d.exists():
                        for p in d.rglob("*.lnk"):
                            apps.setdefault(" ".join(p.stem.lower().split()), str(p))
            self._apps, self._apps_at = apps, time.monotonic()

    def _find_app(self, name: str) -> str | None:
        """name 是去掉空格的小写名字。宁可找不到（交给模型去想），也不要打开一个名字只是沾边的软件。"""
        if not self._apps or time.monotonic() - self._apps_at > 300:
            self._load_apps()
        name = APP_ALIAS.get(name, name)
        squashed = {k.replace(" ", ""): v for k, v in self._apps.items()}
        if name in squashed:
            return squashed[name]
        # 名字里完整的一个英文单词：chrome → Google Chrome，edge → Microsoft Edge
        if name.isascii():
            word = re.compile(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])")
            hits = [k for k in self._apps if word.search(k)]
            if hits:
                return self._apps[min(hits, key=len)]
        # 占了名字的一大半：百度网盘 → 百度网盘同步空间；但「微信」不算「微信开发者工具」
        hits = [k for k in squashed if name in k and len(name) * 2 >= len(k)]
        if hits:
            return squashed[min(hits, key=len)]
        # 字对不上：找读音一样的（「微性」→ 微信）。必须整个名字都对上
        if sound.OK and not name.isascii():
            k = sound.key(name)
            hits = [app for app in squashed if not app.isascii() and sound.key(app) == k]
            if hits:
                return squashed[min(hits, key=len)]
        return None

    @staticmethod
    def _find_window(name: str) -> str | None:
        from ..tools.desktop import _windows
        titles = [(w.title, re.sub(r"\s+", "", w.title).lower()) for w in _windows()]
        for title, squashed in titles:
            if name in squashed:
                return title
        for title, squashed in titles:   # 字对不上：标题里有没有读音一样的一段
            if sound.inside(name, squashed):
                return title
        return None

    # ------------------------------------------------------------ 做
    def run(self, it: Intent) -> bool:
        """执行。返回 False 表示这里办不了（比如没找到那个按钮），调用方应该转交给模型。"""
        import pyautogui
        import win32api
        import win32con
        import win32gui
        from ..tools import desktop

        user32 = ctypes.windll.user32

        def tap(vk: int, times: int = 1) -> None:
            for _ in range(times):
                win32api.keybd_event(vk, 0, 0, 0)
                win32api.keybd_event(vk, 0, win32con.KEYEVENTF_KEYUP, 0)

        if it.kind == "keys":
            alias = {"win": "winleft"}
            pyautogui.hotkey(*[alias.get(k, k) for k in it.arg.split("+")])
        elif it.kind == "window":
            hwnd = user32.GetForegroundWindow()
            if it.arg == "lock":
                user32.LockWorkStation()
            elif not hwnd or win32gui.GetClassName(hwnd) in ("Progman", "WorkerW", "Shell_TrayWnd"):
                return True  # 前台是桌面 / 任务栏：没有窗口可动
            elif it.arg == "close":
                win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
            else:
                show = {"min": win32con.SW_MINIMIZE, "max": win32con.SW_MAXIMIZE, "restore": win32con.SW_RESTORE}
                user32.ShowWindow(hwnd, show[it.arg])
        elif it.kind == "scroll":
            self.last_scroll = (it.arg, time.monotonic())
            step = 120 if it.arg > 0 else -120
            with desktop.pointer_action():
                for _ in range(abs(it.arg)):  # 一格一格发，网页会滚得很顺
                    win32api.mouse_event(win32con.MOUSEEVENTF_WHEEL, 0, 0, step, 0)
                    time.sleep(0.008)
        elif it.kind == "volume":
            if it.arg == "mute":
                tap(0xAD)
            elif it.arg in ("up", "down"):
                tap(0xAF if it.arg == "up" else 0xAE, 4)
            else:  # 调到指定音量：先降到 0，再升上去（每按一下 2%）
                tap(0xAE, 50)
                tap(0xAF, round(it.arg / 2))
        elif it.kind == "media":
            tap(it.arg)
        elif it.kind == "click_here":
            button, clicks = it.arg
            with desktop.pointer_action():
                pyautogui.click(clicks=clicks, interval=0.08, button=button)
        elif it.kind == "type":
            desktop._paste(it.arg)
        elif it.kind == "open":
            desktop.open_front(it.arg)
        elif it.kind == "focus":
            return bool(desktop._focus(it.arg))
        elif it.kind == "click_text":
            text, button, clicks = it.arg
            hit = desktop.find_by_name(text, timeout=1.2)
            if not hit:
                return False
            desktop._pointer(hit["cx"], hit["cy"])
            with desktop.pointer_action():
                pyautogui.click(hit["cx"], hit["cy"], clicks=clicks, interval=0.08, button=button)
        elif it.kind == "shot":
            from .. import sop
            if sop.available():
                sop.send("capture")
            else:
                pyautogui.hotkey("winleft", "shift", "s")
        else:
            return False
        return True
