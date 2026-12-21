"""密码库同步到自己的服务器：每次改动后把 data/vault.json 原样传上去，电脑丢了也能恢复。

- 传的就是本机那个加密文件，在这里和服务器上都不解密：服务器被人进了，没有主密码也读不出内容。
- 走面板「服务器」页配好的 SSH 连接（server.py）。服务器上放在 ~/.mybot-vault，只有登录用户自己能读：
    vault.json                 最新的一份
    history/<代号>-<日期>.json   每天最后的样子，留最近 30 份（误删了能找回；代号跟着主密码变）
    history/other-<时间>.json    服务器上的那份不是这台电脑传的：覆盖之前先留一份，最多 10 份
- 先传到临时文件，核对 SHA-256 再替换，断网断在半路也不会弄坏服务器上的那份。
- 连不上就过一会儿再试；没传完就退出的，下次启动接着传。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path

from . import server
from .vault import Vault, VaultError

REMOTE_DIR = ".mybot-vault"
NAME = re.compile(r"^(vault|history/([0-9a-f]{8}-\d{8}|other-\d{8}-\d{6}))\.json$")
RETRY = (30, 60, 300, 900, 1800)   # 连不上时隔多久再试（秒）
MAX_SIZE = 50 << 20

# 新文件从标准输入来。@…@ 换成的都是十六进制，不会混进别的命令
UPLOAD = r"""set -e; umask 077
d="$HOME/.mybot-vault"; h="$d/history"; mkdir -p "$h"; chmod 700 "$d" "$h"
t="$d/.upload.$$"; trap 'rm -f "$t"' EXIT
sum() { sha256sum < "$1" | cut -d' ' -f1; }
cat > "$t"
[ "$(sum "$t")" = "@SHA@" ] || { echo "@@BROKEN"; exit 3; }
if [ -f "$d/vault.json" ]; then
  cur="$(sum "$d/vault.json")"
  if [ "$cur" != "@SHA@" ] && [ "$cur" != "@LAST@" ]; then cp -p "$d/vault.json" "$h/other-$(date +%Y%m%d-%H%M%S).json"; fi
fi
cp "$t" "$h/@LINE@-$(date +%Y%m%d).json"
mv -f "$t" "$d/vault.json"
for p in @PURGE@; do rm -f "$h/$p"-*.json; done
ls -1t "$h"/[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f]-*.json 2>/dev/null | tail -n +31 | while read -r f; do rm -f "$f"; done
ls -1t "$h"/other-*.json 2>/dev/null | tail -n +11 | while read -r f; do rm -f "$f"; done
echo "@@SAVED"
"""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def line_of(salt: str) -> str:
    """一个主密码对应一个代号（盐的哈希，看不出密码）。换了主密码，按代号把旧密码能开的历史删掉。"""
    return _sha(salt.encode())[:8]


class VaultSync:
    def __init__(self, vault: Vault, server_id, emit=lambda ev: None):
        self.vault, self._server_id, self._emit = vault, server_id, emit
        self.state_path: Path = vault.path.with_name("vault_sync.json")   # 上次传到哪台、传的是哪一版
        self._wake = threading.Event()
        self._lock = threading.RLock()
        self._pushing = threading.Lock()
        self._error = ""
        self._busy = False
        vault.on_change = self.changed

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="vault-sync").start()
        self._wake.set()      # 上次没传完的接着传

    # ---------------- 本机记的状态
    def _load(self) -> dict:
        try:
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _update(self, **kw) -> None:
        with self._lock:
            st = {**self._load(), **kw}
            self.state_path.write_text(json.dumps(st), encoding="utf-8")

    def _server(self) -> dict | None:
        sid = self._server_id()
        return next((s for s in server.load() if s["id"] == sid), None) if sid else None

    def _dirty(self, sid: str) -> bool:
        try:
            data = self.vault.path.read_bytes()
        except OSError:
            return False
        st = self._load()
        return st.get("server") != sid or st.get("sha") != _sha(data) or bool(st.get("purge"))

    def status(self) -> dict:
        sid = self._server_id()
        s = self._server()
        out = {"servers": [{"id": x["id"], "name": x["name"]} for x in server.load()], "server": sid or "",
               "name": s["name"] if s else "", "error": self._error, "at": 0}
        if not sid:
            return {**out, "state": "off", "error": ""}
        if not s:
            return {**out, "state": "error", "error": "这台服务器已经从列表里删掉了"}
        st = self._load()
        if st.get("server") == sid:
            out["at"] = st.get("at", 0)
        out["state"] = "error" if self._error else "syncing" if self._busy or self._dirty(sid) else "ok"
        return out

    def _tell(self) -> None:
        self._emit({"type": "vault", "state": "sync", "sync": self.status()})

    # ---------------- 上传
    def changed(self, old_salt: str | None = None) -> None:
        """密码库文件刚写过。old_salt：换了主密码，旧密码能开的历史要从服务器上清掉。"""
        if old_salt:
            with self._lock:
                self._update(purge=sorted({*self._load().get("purge", []), line_of(old_salt)}))
        self._wake.set()

    def _loop(self) -> None:
        fails = 0
        while True:
            self._wake.wait(RETRY[min(fails, len(RETRY)) - 1] if fails else None)
            time.sleep(1.5)            # 连着改几条就合成一次传
            self._wake.clear()
            fails = 0 if self.push() else fails + 1

    def push(self) -> bool:
        """有改动就传。返回 False = 没传成，要重试。"""
        with self._pushing:
            s = self._server()
            if not s:
                self._error = ""
                return True
            if not self._dirty(s["id"]):
                if self._error:
                    self._error = ""
                    self._tell()
                return True
            self._busy = True
            self._tell()
            try:
                self._upload(s)
                self._error = ""
            except Exception as e:
                self._error = str(e) if isinstance(e, VaultError) else server.friendly_error(e)
                print("密码库同步失败：", self._error)
            finally:
                self._busy = False
            self._tell()
            return not self._error

    def _upload(self, s: dict) -> None:
        data = self.vault.path.read_bytes()
        st = self._load()
        sha, purge = _sha(data), st.get("purge", [])
        line = line_of(json.loads(data)["kdf"]["salt"])
        last = st.get("sha", "") if st.get("server") == s["id"] else ""
        script = UPLOAD
        for k, v in {"SHA": sha, "LAST": last, "LINE": line, "PURGE": " ".join(p for p in purge if p != line)}.items():
            if not re.fullmatch(r"[0-9a-f ]*", v):
                raise VaultError("同步状态文件坏了")
            script = script.replace(f"@{k}@", v)
        c = server.Conn(s)
        try:
            code, out = c.run(script, 60, data.decode("utf-8"))
        finally:
            c.close()
        if code != 0 or "@@SAVED" not in out:
            raise VaultError("传输中断，稍后重试" if "@@BROKEN" in out or code == -1
                             else f"服务器没存成：{out.strip()[-120:] or code}")
        with self._lock:
            left = [p for p in self._load().get("purge", []) if p not in purge]
            self._update(server=s["id"], sha=sha, at=int(time.time()), purge=left)

    def flush(self, timeout: float = 6) -> None:
        """退出前：还有没传的就抓紧传一下。"""
        s = self._server()
        if s and self._dirty(s["id"]):
            t = threading.Thread(target=self.push, daemon=True)
            t.start()
            t.join(timeout)

    # ---------------- 从服务器恢复
    @staticmethod
    def _find(sid: str) -> dict:
        s = next((x for x in server.load() if x["id"] == sid), None)
        if not s:
            raise VaultError("没有这台服务器")
        return s

    def versions(self, sid: str) -> list[dict]:
        """服务器上有哪些版本，最新的在前。"""
        c = server.Conn(self._find(sid))
        try:
            c.connect()
            with c.client.open_sftp() as ftp:
                out = []
                for folder in ("", "history/"):
                    try:
                        for a in ftp.listdir_attr(f"{REMOTE_DIR}/{folder}".rstrip("/")):
                            if NAME.match(folder + a.filename):
                                out.append({"name": folder + a.filename, "at": int(a.st_mtime or 0)})
                    except FileNotFoundError:
                        pass
        except Exception as e:
            raise VaultError(server.friendly_error(e)) from None
        finally:
            c.close()
        return sorted(out, key=lambda v: (v["name"] != "vault.json", -v["at"]))

    def restore(self, sid: str, name: str) -> None:
        if not NAME.match(name):
            raise VaultError("没有这个版本")
        c = server.Conn(self._find(sid))
        tmp = self.vault.path.with_name("vault_download.tmp")
        try:
            c.connect()
            with c.client.open_sftp() as ftp:
                path = f"{REMOTE_DIR}/{name}"
                if (ftp.stat(path).st_size or 0) > MAX_SIZE:
                    raise VaultError("这不是密码库文件，或者文件坏了")
                tmp.parent.mkdir(parents=True, exist_ok=True)
                ftp.get(path, str(tmp))
            self.vault.restore_from(str(tmp))
        except VaultError:
            raise
        except Exception as e:
            raise VaultError(server.friendly_error(e)) from None
        finally:
            c.close()
            tmp.unlink(missing_ok=True)
        if name == "vault.json":      # 和服务器上的一样，不用再传一遍
            self._update(server=sid, sha=_sha(self.vault.path.read_bytes()), at=int(time.time()), purge=[])
