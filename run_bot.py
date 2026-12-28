"""PyInstaller 打包入口（开发时用 python -m bot）。"""
import sys

if "--cleaner" in sys.argv:  # 缓存清理窗口：单独的进程，不用加载 Bot 的其他部分
    from bot.cleaner.window import main
else:
    from bot.app import main

main()
