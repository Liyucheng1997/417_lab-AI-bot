"""按读音比较：口音重、或者识别器把字认成了同音字 / 近音字时，口令照样对得上。

『往下棍』『英亮调小一点』『打开微性』字都不对，读音却和『往下滚』『音量调小一点』『打开微信』一样（或只差口音）。
这里把汉字换成拼音再比。模糊音和输入法里那一套一样：平翘舌（z/zh、c/ch、s/sh）、n/l、r/l、f/h、
前后鼻音（an/ang、en/eng、in/ing），声调不管。英文、数字不动。

做法：每个汉字换成「␟拼音␟」（␟ 是一个不会出现在话里的分隔符），口令的正则也照样换——正则里的每个汉字
变成一个小组，所以原来写在字后面的「?」照旧管用，多音字则几个读音都算。两边都换完，再用换过的正则去对换过的话。
"""
from __future__ import annotations

import functools
import re
from bisect import bisect_left

SEP = "\x1f"
_HU = {"hua": "fa", "huan": "fan", "huang": "fang", "hui": "fei", "hun": "fen", "hu": "fu", "huo": "fo"}

try:
    from pypinyin import Style, lazy_pinyin, pinyin
    OK = True
except Exception as e:   # 没装这个库：不按读音比，只认字完全对上的
    print("语音：拼音库用不了，口令只按字面匹配：", repr(e))
    OK = False


def _han(c: str) -> bool:
    return "\u4e00" <= c <= "\u9fff"


def _loose(s: str) -> str:
    """一个音节的模糊写法：zhuang → zuan，neng → len，hui → fei。"""
    s = _HU.get(s, s)
    if s[:2] in ("zh", "ch", "sh"):
        s = s[0] + s[2:]
    if len(s) > 1 and s[0] in "nr" and s != "ng":
        s = "l" + s[1:]
    if s.endswith(("ang", "eng", "ing")):
        s = s[:-1]
    return s


@functools.lru_cache(maxsize=4096)
def _readings(c: str) -> tuple[str, ...]:
    """一个汉字所有读音的模糊写法（多音字有好几个）。"""
    return tuple(sorted({_loose(s) for s in pinyin(c, style=Style.NORMAL, heteronym=True)[0] if s.isascii()}))


@functools.lru_cache(maxsize=512)
def spell(text: str) -> tuple[str, tuple[int, ...]]:
    """一句话换成读音。返回（换过的字符串，原话每个字在里面的起点；最后多一个总长度）。"""
    out: list[str] = []
    starts: list[int] = []
    at = 0
    i = 0
    while i < len(text):
        if not _han(text[i]):
            starts.append(at)
            out.append(text[i])
            at += 1
            i += 1
            continue
        j = i
        while j < len(text) and _han(text[j]):
            j += 1
        run = text[i:j]
        sounds = lazy_pinyin(run)   # 整段一起转：多音字按上下文取读音（「还原」的还读 huan）
        if len(sounds) != len(run):
            sounds = [lazy_pinyin(c)[0] for c in run]
        for s in sounds:
            piece = SEP + (_loose(s) if s.isascii() else s) + SEP
            starts.append(at)
            out.append(piece)
            at += len(piece)
        i = j
    starts.append(at)
    return "".join(out), tuple(starts)


def key(text: str) -> str:
    """只要读音：两段话 key 一样 = 听起来一样。"""
    return spell(text)[0]


@functools.lru_cache(maxsize=512)
def _pattern(source: str, flags: int) -> re.Pattern | None:
    """口令的正则换成「按读音比」的版本；换不了的（方括号里有汉字）返回 None。"""
    out: list[str] = []
    i = 0
    while i < len(source):
        c = source[i]
        if c == "\\":                      # \d、\s 之类：原样
            out.append(source[i:i + 2])
            i += 2
        elif c == "[":                     # 方括号里的原样抄过去
            j = source.index("]", i + 2) + 1
            if any(_han(x) for x in source[i:j]):
                return None
            out.append(source[i:j])
            i = j
        elif _han(c):
            out.append("(?:" + SEP + "(?:" + "|".join(_readings(c)) + ")" + SEP + ")")
            i += 1
        else:
            out.append(c)
            i += 1
    try:
        return re.compile("".join(out), flags)
    except re.error:
        return None


class Hit:
    """和 re.Match 一样用 group() 取东西，取到的是原话里的那几个字。"""

    def __init__(self, m: re.Match, text: str, starts: tuple[int, ...]):
        self._m, self._text, self._starts = m, text, starts

    def group(self, name: str) -> str | None:
        a, b = self._m.span(name)
        if a < 0:
            return None
        return self._text[bisect_left(self._starts, a):bisect_left(self._starts, b)]


def full(pattern: re.Pattern, text: str) -> Hit | None:
    """整句话的读音对不对得上这个口令。"""
    if not OK:
        return None
    p = _pattern(pattern.pattern, pattern.flags)
    if p is None:
        return None
    spelled, starts = spell(text)
    m = p.fullmatch(spelled)
    return Hit(m, text, starts) if m else None


def units(text: str) -> list[str]:
    """一句话拆成一个个读音：汉字是模糊拼音，连着的英文 / 数字算一个，标点和空格不要。用来比两句话有多像。"""
    out: list[str] = []
    for word in re.findall(r"[\u4e00-\u9fff]+|[a-z0-9]+", text.lower()):
        if not _han(word[0]):
            out.append(word)
        elif OK:
            out.extend(p.strip(SEP) for p in spell(word)[0].split(SEP + SEP))
        else:
            out.extend(word)
    return out


def same(a: str, b: str) -> bool:
    return a == b or (OK and key(a) == key(b))


def pick(table: dict, name: str | None, default=None):
    """在字典里按读音找：『一点点』找不到就找读音一样的『一店点』。"""
    if name is None:
        return default
    if name in table:
        return table[name]
    if OK and name:
        k = key(name)
        for word, value in table.items():
            if key(word) == k:
                return value
    return default


def inside(name: str, text: str) -> bool:
    """text 里有没有一段读起来和 name 一样（按整字对齐，不会从半个音节开始）。"""
    return name in text or bool(OK and name and key(name) in key(text))
