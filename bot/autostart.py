"""开机自动启动：用「登录时触发」的计划任务。

以前放在「启动」文件夹里（一个 .vbs）：Windows 要等桌面加载完、把注册表和商店应用的自启动程序一个接一个
启动完，最后才轮到这个文件夹，实测登录后要等近两分钟。计划任务在登录的那一刻就执行，不用排队。
"""
from __future__ import annotations

import os
import sys
import threading
import winreg
from pathlib import Path
from xml.sax.saxutils import escape

import pythoncom
import pywintypes
import win32api
import win32com.client
import win32security

from .config import FROZEN, ROOT

STARTUP_LINK = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup/我的 AI Bot.vbs"
LAUNCHER = ROOT / "启动 Bot.vbs"
TASK = f"MyAIBot {win32api.GetUserName()}"  # 任务库是整台电脑共用的，带上用户名；卸载程序也按这个名字删
NOT_FOUND = -2147024894                      # 0x80070002


def launcher_script() -> str:
    """隐藏控制台窗口启动 Bot 的 VBS（子进程继承隐藏的控制台，不会闪黑框）。exe 版直接启动 exe。"""
    if FROZEN:
        command = f'"""{sys.executable}"""'
    else:
        command = f'"""{ROOT / ".venv" / "Scripts" / "python.exe"}"" -m bot"'
    return (f'Set sh = CreateObject("WScript.Shell")\r\n'
            f'sh.CurrentDirectory = "{ROOT}"\r\n'
            f'sh.Run {command}, 0, False\r\n')


def write_launcher(path: Path) -> None:
    path.write_text(launcher_script(), encoding="utf-16")  # 中文路径必须用 UTF-16


def _command() -> tuple[str, str]:
    """(程序, 参数)。源码版经过「启动 Bot.vbs」，不闪黑框。"""
    if FROZEN:
        return sys.executable, ""
    return str(Path(os.environ["SystemRoot"]) / "System32" / "wscript.exe"), f'"{LAUNCHER}"'


# ---------------------------------------------------------------- 计划任务
def _root():
    service = win32com.client.Dispatch("Schedule.Service")
    service.Connect()
    return service.GetFolder("\\")


def _missing(e: pywintypes.com_error) -> bool:
    return e.hresult == NOT_FOUND or bool(e.excepinfo and e.excepinfo[5] == NOT_FOUND)


def _read() -> tuple[bool, str, str] | None:
    """(是否启用, 程序, 参数)；没有这个任务时返回 None。"""
    try:
        task = _root().GetTask(TASK)
    except pywintypes.com_error as e:
        if _missing(e):
            return None
        raise
    action = task.Definition.Actions.Item(1)
    return bool(task.Enabled), action.Path.strip('"'), action.Arguments or ""


def _xml() -> str:
    """默认值里有几项必须改：Priority 默认 7（CPU 和磁盘都低优先级，Bot 打开的程序也会继承），
    默认用电池时不启动，默认运行三天后强行结束。"""
    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), 8)  # TOKEN_QUERY
    sid = win32security.ConvertSidToStringSid(win32security.GetTokenInformation(token, win32security.TokenUser)[0])
    exe, args = _command()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>登录时启动「我的 AI Bot」。可在 Bot 面板的设置里关闭。</Description></RegistrationInfo>
  <Triggers><LogonTrigger><Enabled>true</Enabled><UserId>{sid}</UserId></LogonTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>{sid}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>false</AllowHardTerminate>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>4</Priority>
  </Settings>
  <Actions Context="Author"><Exec><Command>{escape(exe)}</Command><Arguments>{escape(args)}</Arguments><WorkingDirectory>{escape(str(ROOT))}</WorkingDirectory></Exec></Actions>
</Task>"""


def _write() -> None:
    if not FROZEN and not LAUNCHER.exists():
        write_launcher(LAUNCHER)
    _root().RegisterTask(TASK, _xml(), 6, None, None, 3)  # 6 = 新建或更新；3 = 用当前登录的用户身份


def _delete() -> None:
    try:
        _root().DeleteTask(TASK, 0)
    except pywintypes.com_error as e:
        if not _missing(e):
            raise


# ---------------------------------------------------------------- 对外
def _link_active() -> bool:
    """「启动」文件夹里有旧的 .vbs，而且没有在任务管理器里被停用。"""
    if not STARTUP_LINK.exists():
        return False
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer"
                                                      r"\StartupApproved\StartupFolder") as k:
            state = winreg.QueryValueEx(k, STARTUP_LINK.name)[0]
        return not (state and state[0] & 1)
    except OSError:
        return True


def enabled() -> bool:
    pythoncom.CoInitialize()
    try:
        task = _read()
        return bool(task and task[0]) or _link_active()
    except Exception as e:
        print("读取开机自启状态失败：", e)
        return _link_active()
    finally:
        pythoncom.CoUninitialize()


def set_enabled(on: bool) -> bool:
    pythoncom.CoInitialize()
    try:
        if on:
            try:
                _write()
                STARTUP_LINK.unlink(missing_ok=True)
            except Exception as e:  # 有的电脑不允许建计划任务：退回「启动」文件夹，慢一点但能用
                print("建立计划任务失败，改用启动文件夹：", e)
                write_launcher(STARTUP_LINK)
        else:
            STARTUP_LINK.unlink(missing_ok=True)
            _delete()
    except Exception as e:
        print("设置开机自启失败：", e)
    finally:
        pythoncom.CoUninitialize()
    return enabled()


def maintain() -> None:
    """启动后在后台：把旧版留在「启动」文件夹里的换成计划任务；程序换了位置时让任务跟过来。"""
    def run():
        pythoncom.CoInitialize()
        try:
            task = _read()
            moved = bool(task and task[0]) and (task[1].lower(), task[2]) != (_command()[0].lower(), _command()[1])
            if moved or _link_active():
                set_enabled(True)
        except Exception as e:
            print("检查开机自启失败：", e)
        finally:
            pythoncom.CoUninitialize()
    threading.Thread(target=run, daemon=True, name="autostart").start()
