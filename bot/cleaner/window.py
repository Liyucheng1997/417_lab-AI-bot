"""缓存清理的窗口：由 Bot 启动，`MyAIBot.exe --cleaner [--theme dark] [--parent <Bot 的进程号>]`。"""
from __future__ import annotations

import argparse
import ctypes
import os
import sys
import threading

from ..config import DATA_DIR
from . import ARG, TITLE
from .server import serve, web_dir


def _exit_with(pid: int) -> None:
    """Bot 退出（包括意外结束）时跟着退出：两边是同一个 exe，这边不走的话更新覆盖不了程序文件。"""
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    handle = k32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
    if handle:
        k32.WaitForSingleObject(ctypes.c_void_p(handle), 0xFFFFFFFF)
    os._exit(0)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(ARG, action="store_true")
    ap.add_argument("--theme", choices=["light", "dark"], default="light")
    ap.add_argument("--parent", type=int, default=0)
    args, _ = ap.parse_known_args()

    DATA_DIR.mkdir(exist_ok=True)
    sys.stdout = sys.stderr = open(DATA_DIR / "cleaner.log", "w", encoding="utf-8", buffering=1)
    if args.parent:
        threading.Thread(target=_exit_with, args=(args.parent,), daemon=True).start()
    # 任务栏上单独一个图标，不和 Bot 的面板叠在一起
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MyAIBot.Cleaner")

    import webview
    _, httpd, url = serve()
    screen = webview.screens[0]
    webview.create_window(TITLE, f"{url}?theme={args.theme}", min_size=(960, 640),
                          width=min(1360, screen.width - 60), height=min(880, screen.height - 100),
                          background_color="#000000" if args.theme == "dark" else "#f5f5f7")
    webview.start(icon=os.path.join(web_dir(), "icon.ico"))
    httpd.shutdown()
    os._exit(0)
