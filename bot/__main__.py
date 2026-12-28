import sys

if "--cleaner" in sys.argv:  # 缓存清理窗口：单独的进程，不用加载 Bot 的其他部分
    from .cleaner.window import main
else:
    from .app import main

main()
