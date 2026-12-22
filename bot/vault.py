"""密码库：网站密码、两步验证码（TOTP）、API 密钥，全部加密存在本机的 data/vault.json。

原理和 1Password 这类软件一样：
- 主密码只在主人脑子里，不存任何地方。scrypt（故意很慢、很吃内存，防暴力猜）把它变成一把「外层钥匙」。
- 真正加密数据的是随机生成的 256 位「库钥匙」，它被外层钥匙锁着放在文件里。改主密码时整库换一把新的库钥匙。
- 加密用 AES-256-GCM：没有钥匙读不出来，文件被改过一个字节也会发现。
- 所以主密码忘了谁也打不开，包括这个程序。

解锁后内容只在内存里；一段时间没用、Windows 锁屏、退出 Bot 都会重新锁上。
AI 没有读密码库的工具：给网页的列表不含密码，复制在这里直接写剪贴板，日志里也不记内容。
"""
from __future__ import annotations

import base64
import binascii
import copy
import csv
import ctypes
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import string
import struct
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from .config import DATA_DIR

VAULT_PATH = DATA_DIR / "vault.json"
KEEP_BACKUPS = 7          # 每天第一次改动前留一份旧的，最多留几份
MIN_PASSWORD = 8
CLIP_SECONDS = 30         # 复制出去的密码多久后从剪贴板清掉
KDF = {"name": "scrypt", "n": 1 << 17, "r": 8, "p": 1}  # 约 128 MB 内存、0.3 秒

# 每一类有哪些字段；SECRET 里的只在主人点「显示 / 编辑」时才交给网页
FIELDS = {
    "login": ("title", "username", "password", "url", "note"),
    "totp": ("title", "account", "secret", "digits", "period", "algo"),
    "api": ("title", "key", "env", "url", "note"),
}
MAX_CAT = 20              # 分类名最多几个字
SECRET = {"password", "secret", "key", "note"}
MAIN_SECRET = {"login": "password", "totp": "secret", "api": "key"}


class VaultError(Exception):
    """给主人看的错误。"""


class Locked(VaultError):
    def __init__(self):
        super().__init__("密码库已锁定")


# ------------------------------------------------------------------ 加密
def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _derive(password: str, kdf: dict) -> bytes:
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    n, r, p = int(kdf["n"]), int(kdf["r"]), int(kdf["p"])
    if kdf.get("name") != "scrypt" or not (1 << 14 <= n <= 1 << 20 and 1 <= r <= 16 and 1 <= p <= 4):
        raise VaultError("密码库文件的格式不认识")  # 也防止动过手脚的备份文件把内存吃光
    return Scrypt(salt=base64.b64decode(kdf["salt"]), length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def _seal(key: bytes, data: bytes, aad: bytes) -> dict:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    nonce = os.urandom(12)
    return {"nonce": _b64(nonce), "data": _b64(AESGCM(key).encrypt(nonce, data, aad))}


def _open(key: bytes, box: dict, aad: bytes) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(key).decrypt(base64.b64decode(box["nonce"]), base64.b64decode(box["data"]), aad)


def _key_aad(kdf: dict) -> bytes:
    return b"MyAIBot vault v1 key " + json.dumps(kdf, sort_keys=True).encode()


BODY_AAD = b"MyAIBot vault v1 body"


def _read_file(path: Path) -> dict:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if doc["v"] != 1 or not all(k in doc for k in ("kdf", "key", "body")):
            raise ValueError
        return doc
    except (OSError, ValueError, KeyError, TypeError):
        raise VaultError("这不是密码库文件，或者文件坏了") from None


# ------------------------------------------------------------------ 两步验证码（RFC 6238）
def clean_secret(s: str) -> str:
    """整理成标准 Base32；不合法就报错。"""
    s = re.sub(r"[\s\-=]", "", str(s)).upper()
    try:
        if not s or not base64.b32decode(s + "=" * (-len(s) % 8)):
            raise ValueError
    except (binascii.Error, ValueError):
        raise VaultError("密钥不对：应该是一串字母 A–Z 和数字 2–7") from None
    return s


def totp(secret: str, digits: int = 6, period: int = 30, algo: str = "SHA1", now: float | None = None) -> str:
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    msg = struct.pack(">Q", int((time.time() if now is None else now) // period))
    h = hmac.new(key, msg, getattr(hashlib, algo.lower())).digest()
    i = h[-1] & 15
    return str((struct.unpack(">I", h[i:i + 4])[0] & 0x7FFFFFFF) % 10 ** digits).zfill(digits)


def _totp_item(title, account, secret, digits=6, period=30, algo="SHA1") -> dict:
    algo = re.sub(r"[^A-Z0-9]", "", str(algo or "SHA1").upper()).removeprefix("HMAC")
    try:
        digits, period = int(digits or 6), int(period or 30)
    except (TypeError, ValueError):
        raise VaultError("位数和周期要填数字") from None
    if algo not in ("SHA1", "SHA256", "SHA512") or digits not in (6, 7, 8) or not 10 <= period <= 300:
        raise VaultError("不支持这种验证码（算法、位数或周期不常见）")
    return {"kind": "totp", "title": str(title or "").strip(), "account": str(account or "").strip(),
            "secret": clean_secret(secret), "digits": digits, "period": period, "algo": algo}


def parse_otpauth(uri: str) -> dict:
    """otpauth://totp/GitHub:me?secret=…&issuer=GitHub"""
    u = urlsplit(uri)
    if u.netloc.lower() != "totp":
        raise VaultError("只支持按时间变化的验证码（TOTP），这条是计数器式的")
    q = {k.lower(): v[0] for k, v in parse_qs(u.query).items()}
    issuer, sep, account = unquote(u.path.lstrip("/")).partition(":")
    if not sep:
        issuer, account = "", issuer
    return _totp_item(q.get("issuer") or issuer or account, account, q.get("secret", ""),
                      q.get("digits"), q.get("period"), q.get("algorithm"))


def _protobuf(data: bytes):
    """只够读谷歌迁移码的 protobuf：逐个给出 (字段号, 值)。"""
    i = 0

    def varint():
        nonlocal i
        n = shift = 0
        while True:
            b = data[i]
            i += 1
            n |= (b & 127) << shift
            shift += 7
            if b < 128:
                return n
    while i < len(data):
        tag = varint()
        if tag & 7 == 0:
            yield tag >> 3, varint()
        elif tag & 7 == 2:
            size = varint()
            if i + size > len(data):
                raise ValueError("truncated")
            yield tag >> 3, data[i:i + size]
            i += size
        else:
            raise ValueError("wire type")


def parse_migration(uri: str) -> tuple[list[dict], int]:
    """谷歌身份验证器「转移账号」的二维码（otpauth-migration://offline?data=…），一个码里有多条。"""
    items, bad = [], 0
    try:
        raw = parse_qs(urlsplit(uri).query)["data"][0].replace(" ", "+")
        entries = [v for k, v in _protobuf(base64.b64decode(raw + "=" * (-len(raw) % 4))) if k == 1]
        for e in entries:
            f = dict(_protobuf(e))
            try:
                if f.get(6, 2) != 2:
                    raise VaultError("HOTP")
                name, issuer = f.get(2, b"").decode("utf-8", "replace"), f.get(3, b"").decode("utf-8", "replace")
                head, sep, rest = name.partition(":")
                account = rest if sep else name
                items.append(_totp_item(issuer or (head if sep else name), account,
                                        base64.b32encode(f.get(1, b"")).decode(), {2: 8}.get(f.get(5), 6), 30,
                                        {0: "SHA1", 1: "SHA1", 2: "SHA256", 3: "SHA512"}.get(f.get(4, 1), "MD5")))
            except VaultError:
                bad += 1
    except (KeyError, IndexError, ValueError, TypeError, AttributeError):
        raise VaultError("这个迁移二维码读不懂") from None
    return items, bad


# ------------------------------------------------------------------ 导入
CSV_COLUMNS = {
    "title": ("title", "name", "名称", "标题"),
    "url": ("url", "website", "login_uri", "urls", "网址"),
    "username": ("username", "login_username", "user", "login", "用户名", "账号"),
    "password": ("password", "login_password", "密码"),
    "note": ("notes", "note", "extra", "备注"),
    "otp": ("otpauth", "login_totp", "totp", "otp", "one-time password"),
}
ENV_LINE = re.compile(r"^\s*(?:export\s+|set\s+|\$env:)?([A-Za-z_]\w*)\s*=\s*(.+?)\s*$")
ENV_NAME = re.compile(r"key|token|secret|passw|credential|(^|_)(pat|pwd|dsn)($|_)", re.I)
OTP_URI = re.compile(r"otpauth(?:-migration)?://[^\s\"'<>,]+", re.I)


def _host(url: str) -> str:
    return re.sub(r"^www\.", "", urlsplit(url if "://" in url else "//" + url).netloc.split("@")[-1])


def _from_uris(text: str) -> tuple[list[dict], int]:
    items, bad = [], 0
    for uri in dict.fromkeys(OTP_URI.findall(text)):
        try:
            if uri.lower().startswith("otpauth-migration"):
                more, n = parse_migration(uri)
                items += more
                bad += n
            else:
                items.append(parse_otpauth(uri))
        except (VaultError, ValueError):
            bad += 1
    return items, bad


def _from_json(node) -> tuple[list[dict], int]:
    """Aegis、2FAS、andOTP 等验证器导出的 JSON：找出所有带 secret 的条目。"""
    items, bad = [], 0
    if isinstance(node, list):
        for x in node:
            a, b = _from_json(x)
            items += a
            bad += b
    elif isinstance(node, dict):
        d = {**node, **{k: v for sub in ("info", "otp") if isinstance(node.get(sub), dict) for k, v in node[sub].items()}}
        d = {k.lower(): v for k, v in d.items() if isinstance(v, (str, int))}
        if isinstance(d.get("secret"), str) and d["secret"]:
            try:
                if str(d.get("type") or d.get("tokentype") or "totp").lower() != "totp":
                    raise VaultError("HOTP")
                account = d.get("account") or d.get("label") or d.get("username") or d.get("name") or ""
                items.append(_totp_item(d.get("issuer") or d.get("name") or account, account, d["secret"],
                                        d.get("digits"), d.get("period"), d.get("algorithm") or d.get("algo")))
            except VaultError:
                bad += 1
        else:
            for v in node.values():
                a, b = _from_json(v)
                items += a
                bad += b
    return items, bad


def _from_csv(text: str) -> tuple[list[dict], int] | None:
    """浏览器、1Password、Bitwarden 导出的 CSV。不是密码 CSV 就返回 None。"""
    rows = csv.DictReader(io.StringIO(text, newline=""))
    names = {(n or "").strip().lower(): n for n in rows.fieldnames or []}
    col = {k: next((names[a] for a in al if a in names), None) for k, al in CSV_COLUMNS.items()}
    if not col["password"]:
        return None
    items, bad = [], 0
    for row in rows:
        v = {k: (row.get(c) or "") if c else "" for k, c in col.items()}
        title = v["title"].strip() or _host(v["url"]) or v["username"].strip()
        if v["password"] or v["note"].strip():
            items.append({"kind": "login", "title": title or "未命名", "username": v["username"].strip(),
                          "password": v["password"], "url": v["url"].strip(), "note": v["note"].strip()})
        elif not v["otp"].strip():
            bad += 1
        if v["otp"].strip():
            try:
                otp = v["otp"].strip()
                items.append(parse_otpauth(otp) if "://" in otp else _totp_item(title, v["username"], otp))
            except (VaultError, ValueError):
                bad += 1
    return items, bad


def _from_env(text: str) -> list[dict]:
    """.env 文件：只收名字像密钥的（带 KEY、TOKEN、SECRET…），PORT=3000 这种不要。"""
    items = []
    for line in text.splitlines():
        m = ENV_LINE.match(line)
        if not m or not ENV_NAME.search(m[1]):
            continue
        value = m[2]
        if value[0] in "\"'" and value.find(value[0], 1) > 0:
            value = value[1:value.find(value[0], 1)]
        else:
            value = re.sub(r"\s+#.*$", "", value)
        if value:
            items.append({"kind": "api", "title": m[1], "key": value, "env": m[1], "url": "", "note": ""})
    return items


def parse_text(text: str) -> tuple[list[dict], int]:
    """认出文字里的账号，返回 (条目, 认不出或不支持的条数)。"""
    text = text.lstrip("\ufeff").strip()
    if text[:1] in "{[" and text:
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if isinstance(doc, dict) and (isinstance(doc.get("db"), str) or doc.get("servicesEncrypted")):
            raise VaultError("这份备份是加密的：在验证器里导出时选「不加密」，导入后马上删掉那个文件")
        if doc is not None:
            items, bad = _from_json(doc)
            if items or bad:
                return items, bad
    table = _from_csv(text)
    if table is not None:
        return table
    items, bad = _from_uris(text)
    if items or bad:
        return items, bad
    return _from_env(text), 0


def read_qr(image) -> list[str]:
    import zxingcpp
    return [r.text for r in zxingcpp.read_barcodes(image.convert("RGB")) if r.text]


def generate(length: int = 20, symbols: bool = True) -> str:
    """随机密码：大小写、数字（和符号）至少各一个；去掉容易看错的 l I 1 O 0。"""
    length = max(8, min(64, int(length)))
    groups = ["".join(c for c in g if c not in "lI1O0o") for g in
              (string.ascii_lowercase, string.ascii_uppercase, string.digits)] + (["!@#$%^&*-_=+?"] if symbols else [])
    while True:
        pw = "".join(secrets.choice("".join(groups)) for _ in range(length))
        if all(any(c in g for c in pw) for g in groups):
            return pw


# ------------------------------------------------------------------ 剪贴板
def _clipboard(text: str | None) -> int:
    """写剪贴板（None = 清空），返回写完后的序号。标记成「不进剪贴板历史、不同步到云端」。"""
    import win32clipboard as wc
    for i in range(20):
        try:
            wc.OpenClipboard()
            break
        except Exception:
            if i == 19:
                raise VaultError("剪贴板被别的软件占着，再试一次") from None
            time.sleep(0.03)
    try:
        wc.EmptyClipboard()
        if text is not None:
            for name in ("ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory",
                         "CanUploadToCloudClipboard"):
                wc.SetClipboardData(wc.RegisterClipboardFormat(name), struct.pack("I", 0))
            wc.SetClipboardText(text, wc.CF_UNICODETEXT)
    finally:
        wc.CloseClipboard()
    return ctypes.windll.user32.GetClipboardSequenceNumber()


def windows_locked() -> bool:
    """Windows 现在是不是在锁屏（WTSSessionInfoEx 的 SessionFlags：0 = 锁着，1 = 没锁）。"""
    buf, size = ctypes.c_void_p(), ctypes.c_uint32()
    wts = ctypes.windll.wtsapi32
    if not wts.WTSQuerySessionInformationW(None, ctypes.c_uint32(-1), 25, ctypes.byref(buf), ctypes.byref(size)):
        return False
    try:
        return size.value >= 20 and struct.unpack_from("<i", ctypes.string_at(buf, 20), 16)[0] == 0
    finally:
        wts.WTSFreeMemory(buf)


# ------------------------------------------------------------------ 密码库
class Vault:
    def __init__(self, emit=lambda ev: None, minutes=lambda: 10, path: Path = VAULT_PATH):
        self.path = path
        self.backups = path.parent / "vault_backup"
        self._emit, self._minutes = emit, minutes
        self._lock = threading.RLock()
        self._key: bytes | None = None      # 库钥匙，只在解锁期间有
        self._items: list[dict] = []        # 顺序就是主人在界面上排的顺序
        self._cats: list[dict] = []         # 主人自己建的分类 {id, name}，三个标签页共用；条目的 cat 指向它，没有就是未分类
        self._head: dict = {}               # 文件里的 kdf 和 key 两段
        self._used = 0.0
        self._clip = 0                      # 我们写进剪贴板那一次的序号
        self.on_change = lambda old_salt=None: None   # 文件写过之后叫一声（vaultsync 接在这里）

    # ---------------- 锁
    def status(self) -> dict:
        return {"exists": self.path.exists(), "unlocked": self._key is not None, "min_password": MIN_PASSWORD}

    def touch(self) -> None:
        self._used = time.monotonic()

    def _need(self) -> None:
        if self._key is None:
            raise Locked

    @staticmethod
    def _check_new(password: str) -> None:
        if len(password) < MIN_PASSWORD:
            raise VaultError(f"主密码至少 {MIN_PASSWORD} 个字符")

    def _new_head(self, password: str) -> None:
        kdf = {**KDF, "salt": _b64(os.urandom(16))}
        key = os.urandom(32)
        self._head = {"kdf": kdf, "key": _seal(_derive(password, kdf), key, _key_aad(kdf))}
        self._key = key

    def create(self, password: str) -> None:
        with self._lock:
            if self.path.exists():
                raise VaultError("已经有密码库了")
            self._check_new(password)
            self._new_head(password)
            self._items, self._cats = [], []
            try:
                self._write([])
            except Exception:
                self._key, self._head = None, {}
                raise
            self._unlocked()

    def _decrypt(self, doc: dict, password: str) -> tuple[bytes, dict]:
        from cryptography.exceptions import InvalidTag
        try:
            key = _open(_derive(password, doc["kdf"]), doc["key"], _key_aad(doc["kdf"]))
        except InvalidTag:
            raise VaultError("主密码不对") from None
        except (KeyError, ValueError, TypeError):
            raise VaultError("密码库文件坏了，可以从备份恢复") from None
        try:
            body = json.loads(_open(key, doc["body"], BODY_AAD))
            if "cats" not in body:      # 1.17.2 及以前没有分类、也不能排序，一直按名字显示：照那个顺序接着排
                body = {"items": sorted(body["items"], key=lambda i: i["title"].lower()), "cats": []}
            return key, body
        except (InvalidTag, KeyError, ValueError, TypeError):
            raise VaultError("密码库文件坏了，可以从备份恢复") from None

    def unlock(self, password: str) -> None:
        with self._lock:
            doc = _read_file(self.path)
            self._key, body = self._decrypt(doc, password)
            self._items, self._cats = body["items"], body["cats"]
            self._head = {"kdf": doc["kdf"], "key": doc["key"]}
            self._unlocked()

    def _unlocked(self) -> None:
        self.touch()
        threading.Thread(target=self._watch, args=(self._key,), daemon=True, name="vault-lock").start()

    def _watch(self, key: bytes) -> None:
        while True:
            time.sleep(3)
            with self._lock:
                if self._key is not key:     # 已经锁上，或者改过主密码 / 重新解锁（那边另起了一个线程）
                    return
                minutes = float(self._minutes() or 0)
                if windows_locked() or (minutes > 0 and time.monotonic() - self._used > minutes * 60):
                    self.lock()
                    return

    def lock(self) -> None:
        with self._lock:
            if self._key is None:
                return
            self._key, self._items, self._cats, self._head = None, [], [], {}
        self._emit({"type": "vault", "state": "locked"})

    def change_password(self, old: str, new: str) -> None:
        """换主密码：连库钥匙一起换。用旧主密码能打开的本机备份也删掉，不然换了等于没换。"""
        with self._lock:
            self._need()
            self._decrypt(_read_file(self.path), old)
            self._check_new(new)
            before = self._key, self._head
            self._new_head(new)
            try:
                self._write(self._items, backup=False, old_salt=before[1]["kdf"]["salt"])
            except Exception:
                self._key, self._head = before
                raise
            shutil.rmtree(self.backups, ignore_errors=True)
            self._unlocked()

    # ---------------- 文件
    def _write(self, items: list[dict], cats: list[dict] | None = None, backup: bool = True, old_salt: str | None = None) -> None:
        body = json.dumps({"items": items, "cats": self._cats if cats is None else cats}, ensure_ascii=False).encode()
        doc = {"v": 1, **self._head, "body": _seal(self._key, body, BODY_AAD)}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if backup and self.path.exists():
            self._backup()
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:   # 先写完整再替换：写到一半断电也不会丢库
            json.dump(doc, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self._changed(old_salt)

    def _changed(self, old_salt: str | None = None) -> None:
        try:
            self.on_change(old_salt)
        except Exception as e:      # 同步出问题不能影响本机保存
            print("密码库同步出错：", type(e).__name__)

    def _backup(self) -> None:
        dst = self.backups / f"vault-{time.strftime('%Y%m%d')}.json"
        if dst.exists():
            return
        self.backups.mkdir(exist_ok=True)
        shutil.copy2(self.path, dst)
        for old in sorted(self.backups.glob("vault-*.json"))[:-KEEP_BACKUPS]:
            old.unlink(missing_ok=True)

    def _commit(self, items: list[dict], cats: list[dict] | None = None) -> None:
        self._write(items, cats)       # 写成功了才换内存里的
        self._items = items
        if cats is not None:
            self._cats = cats
        self.touch()

    def export_to(self, dst: str) -> None:
        """加密备份：就是密码库文件本身，要用主密码打开。"""
        if Path(dst).resolve() == self.path.resolve():
            raise VaultError("换个位置保存")
        with self._lock:
            shutil.copyfile(self.path, dst)

    def restore_from(self, src: str) -> None:
        with self._lock:
            if self.path.exists():
                raise VaultError("已经有密码库了")
            _read_file(Path(src))
            self.path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, self.path)
            self._changed()

    def set_aside(self) -> str:
        """忘了主密码：把打不开的库改名留着（万一想起来了），腾出位置重新建。"""
        with self._lock:
            self.lock()
            dst = self.path.with_name(f"vault_old_{time.strftime('%Y%m%d_%H%M%S')}.json")
            os.replace(self.path, dst)
            return dst.name

    # ---------------- 条目
    def _find(self, iid: str) -> dict:
        self._need()
        for it in self._items:
            if it["id"] == iid:
                return it
        raise VaultError("这一条已经不在了")

    @staticmethod
    def _public(it: dict) -> dict:
        out = {k: v for k, v in it.items() if k not in SECRET}
        main = it.get(MAIN_SECRET[it["kind"]]) or ""
        out["has_secret"], out["has_note"] = bool(main), bool(it.get("note"))
        if it["kind"] == "api" and len(main) >= 16:
            out["tail"] = main[-4:]          # 同一家有好几个密钥时靠末 4 位分辨
        return out

    def items(self) -> list[dict]:
        with self._lock:
            self._need()
            return [self._public(i) for i in self._items]

    def cats(self) -> list[dict]:
        with self._lock:
            self._need()
            return copy.deepcopy(self._cats)

    def get(self, iid: str) -> dict:
        with self._lock:
            it = copy.deepcopy(self._find(iid))
            self.touch()
            return it

    def codes(self) -> list[dict]:
        """当前所有验证码。界面每到换码时自动来取，所以不算「在用」，不推迟自动锁定。"""
        with self._lock:
            self._need()
            return [{"id": i["id"], "period": i["period"], "code": totp(i["secret"], i["digits"], i["period"], i["algo"])}
                    for i in self._items if i["kind"] == "totp"]

    @staticmethod
    def _clean(form: dict) -> dict:
        kind = form.get("kind")
        if kind not in FIELDS:
            raise VaultError("不认识的类型")
        if kind == "totp":
            secret = str(form.get("secret") or "").strip()
            if secret.lower().startswith("otpauth://"):
                it = parse_otpauth(secret)
                it.update({k: str(form[k]).strip() for k in ("title", "account") if str(form.get(k) or "").strip()})
            else:
                it = _totp_item(form.get("title"), form.get("account"), secret,
                                form.get("digits"), form.get("period"), form.get("algo"))
            it["title"] = it["title"] or it["account"]
        else:
            it = {k: str(form.get(k) or "") for k in FIELDS[kind]}
            it = {k: v if k in ("password", "note") else v.strip() for k, v in it.items()}
            it["kind"] = kind
            it["title"] = it["title"] or _host(it["url"]) or it.get("env", "") or it.get("username", "")
            if kind == "api" and not it["key"]:
                raise VaultError("还没填密钥")
            if kind == "login" and not (it["password"] or it["username"] or it["note"]):
                raise VaultError("还没填账号或密码")
        if not it["title"]:
            raise VaultError("起个名字")
        return it

    def save(self, form: dict) -> str:
        with self._lock:
            self._need()
            it = self._clean(form)
            now = int(time.time())
            old = self._find(form["id"]) if form.get("id") else {}
            was = old.get("cat", "")
            cat = self._known_cat(form.get("cat", was))
            if cat:
                it["cat"] = cat
            if old:
                it.update(id=old["id"], created=old["created"], updated=now)
                if cat == was:
                    self._commit([it if x is old else x for x in self._items])
                else:      # 换了分类：排到新分类的最后
                    self._commit([x for x in self._items if x is not old] + [it])
            else:
                it.update(id=uuid.uuid4().hex, created=now, updated=now)
                self._commit(self._items + [it])
            return it["id"]

    def delete(self, iid: str) -> None:
        with self._lock:
            it = self._find(iid)
            self._commit([x for x in self._items if x is not it])

    # ---------------- 分类和排序
    def _known_cat(self, cid) -> str:
        cid = str(cid or "")
        if cid and not any(c["id"] == cid for c in self._cats):
            raise VaultError("这个分类已经不在了")
        return cid

    @staticmethod
    def _placed(rows: list[dict], row: dict, before: str) -> list[dict]:
        """把 row 放到编号是 before 的那个前面；before 是空的（或已经不在了）就放最后。"""
        rows = [x for x in rows if x["id"] != row["id"]]
        at = next((n for n, x in enumerate(rows) if x["id"] == before), len(rows))
        return rows[:at] + [row] + rows[at:]

    def move(self, iid: str, cat: str = "", before: str = "") -> None:
        """拖动条目：放进分类 cat（空 = 未分类），排在 before 前面（空 = 这个分类的最后）。"""
        with self._lock:
            it = {k: v for k, v in self._find(iid).items() if k != "cat"}
            cat = self._known_cat(cat)
            self._commit(self._placed(self._items, {**it, "cat": cat} if cat else it, before))

    def cat_save(self, name: str, cid: str = "") -> str:
        """新建分类；给了 cid 就是改名。"""
        with self._lock:
            self._need()
            name, cid = " ".join(str(name or "").split()), self._known_cat(cid)
            if not name:
                raise VaultError("给分类起个名字")
            if len(name) > MAX_CAT:
                raise VaultError(f"分类名最多 {MAX_CAT} 个字")
            if name == "未分类" or any(c["name"].lower() == name.lower() and c["id"] != cid for c in self._cats):
                raise VaultError(f"已经有「{name}」了")
            new = {"id": cid or uuid.uuid4().hex, "name": name}
            self._commit(self._items, [new if c["id"] == cid else c for c in self._cats] if cid else self._cats + [new])
            return new["id"]

    def cat_move(self, cid: str, before: str = "") -> None:
        with self._lock:
            self._need()
            self._known_cat(cid)
            cat = next((c for c in self._cats if c["id"] == cid), None)
            if cat:
                self._commit(self._items, self._placed(self._cats, cat, before))

    def cat_delete(self, cid: str) -> None:
        """只删分类，里面的条目变成未分类。"""
        with self._lock:
            self._need()
            self._commit([{k: v for k, v in i.items() if k != "cat"} if i.get("cat") == cid else i for i in self._items],
                         [c for c in self._cats if c["id"] != cid])

    @staticmethod
    def _same(it: dict) -> tuple:
        who = it.get("username") or it.get("account") or ""
        return it["kind"], who if it["kind"] != "api" else "", it.get("url", "") if it["kind"] == "login" else "", \
            it.get(MAIN_SECRET[it["kind"]])

    def add_many(self, found: list[dict], bad: int = 0) -> dict:
        """导入：一模一样的（账号和密码都相同）跳过。"""
        with self._lock:
            self._need()
            seen, new, dup, now = {self._same(i) for i in self._items}, [], 0, int(time.time())
            for f in found:
                try:
                    it = self._clean(f)
                except VaultError:
                    bad += 1
                    continue
                if self._same(it) in seen:
                    dup += 1
                    continue
                seen.add(self._same(it))
                new.append({**it, "id": uuid.uuid4().hex, "created": now, "updated": now})
            if new:
                self._commit(self._items + sorted(new, key=lambda i: i["title"].lower()))
            kinds = {k: sum(i["kind"] == k for i in new) for k in FIELDS}
            return {"added": len(new), "kinds": kinds, "dup": dup, "bad": bad}

    def import_text(self, text: str) -> dict:
        self._need()
        found, bad = parse_text(text)
        if not found and not bad:
            raise VaultError("没认出账号：支持 otpauth:// 链接、验证器导出的文件、密码 CSV、.env")
        return self.add_many(found, bad)

    def import_file(self, path: str) -> dict:
        self._need()
        p = Path(path)
        if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".bmp", ".webp", ".gif"):
            from PIL import Image
            try:
                with Image.open(p) as im:
                    return self.import_images([im.copy()])
            except OSError:
                raise VaultError("这张图片打不开") from None
        try:
            if p.stat().st_size > 20 << 20:
                raise VaultError("文件太大了，不像是导出的密码")
            raw = p.read_bytes()
        except OSError:
            raise VaultError("文件打不开") from None
        for enc in ("utf-16",) if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "gb18030"):
            try:
                return self.import_text(raw.decode(enc))
            except UnicodeDecodeError:
                continue
        raise VaultError("文件读不懂：可能是加密的备份，导出时要选不加密的格式")

    def import_images(self, images: list) -> dict:
        self._need()
        texts = [t for im in images for t in read_qr(im)]
        found, bad = _from_uris("\n".join(texts))
        if not found and not bad:
            raise VaultError("二维码里不是两步验证的账号" if texts else "没找到二维码：让它完整、清楚地显示出来再试")
        return self.add_many(found, bad)

    def import_clipboard(self) -> dict:
        """剪贴板里的截图（或复制的图片文件、otpauth 链接）。"""
        self._need()
        from PIL import Image, ImageGrab
        got = ImageGrab.grabclipboard()
        if isinstance(got, Image.Image):
            return self.import_images([got])
        if isinstance(got, list) and got:
            return self.import_file(got[0])
        import pyperclip
        text = pyperclip.paste()
        if not text.strip():
            raise VaultError("剪贴板是空的：先截图或复制二维码图片")
        return self.import_text(text)

    def import_screen(self) -> dict:
        """在所有屏幕上找二维码（网站开启两步验证时显示的那种）。"""
        self._need()
        from PIL import ImageGrab
        return self.import_images([ImageGrab.grab(all_screens=True)])

    # ---------------- 复制
    def copy(self, iid: str, field: str) -> int:
        """直接写进剪贴板，不经过网页。敏感内容返回多少秒后清掉，普通内容返回 0。"""
        with self._lock:
            it = self._find(iid)
            if it["kind"] == "totp" and field == "code":
                text = totp(it["secret"], it["digits"], it["period"], it["algo"])
            elif field in FIELDS[it["kind"]]:
                text = str(it.get(field) or "")
            else:
                raise VaultError("没有这个字段")
            self.touch()
            if not text:
                raise VaultError("这一项是空的")
            seq = _clipboard(text)
            if field not in SECRET and field != "code":
                return 0
            self._clip = seq
        t = threading.Timer(CLIP_SECONDS, self.clear_clipboard, args=(seq,))
        t.daemon = True
        t.start()
        return CLIP_SECONDS

    def clear_clipboard(self, seq: int | None = None) -> None:
        """清掉我们复制的密码；主人后来又复制了别的就不动。"""
        seq = seq or self._clip
        if seq and ctypes.windll.user32.GetClipboardSequenceNumber() == seq:
            try:
                _clipboard(None)
            except VaultError:
                pass

    def url(self, iid: str) -> str:
        with self._lock:
            url = self._find(iid).get("url", "")
            self.touch()
        url = url if "://" in url else "https://" + url
        if not re.match(r"https?://[^\s/]", url, re.I):   # 导入的数据里可能有 file:// 之类的，不能照着打开
            raise VaultError("网址不对")
        return url
