"""AI 缓存清理：找出 AI 编程工具在 C 盘留下的缓存、日志、旧版本、会话和模型，按优先级给出清理建议。

原来是单独的软件（390_AI缓存清理，github.com/Liyucheng1997/ai-cache-cleaner），清理规则和界面原样搬进来。
在自己的进程里开一个窗口（`MyAIBot.exe --cleaner`）：扫描几十万个文件时面板不卡，关掉窗口内存就全还了。
"""

ARG = "--cleaner"
TITLE = "缓存清理"  # 和独立版的窗口标题「AI 缓存清理」区分开，Bot 按标题找窗口
