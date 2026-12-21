# PyInstaller 配置：.venv\Scripts\pyinstaller MyAIBot.spec（或直接运行 build_exe.ps1）
from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

datas = [("bot/ui", "bot/ui")]
datas += collect_data_files("uiautomation", includes=["bin/*"])
datas += collect_data_files("webview")
datas += collect_data_files("_sounddevice_data")  # 语音操控：麦克风用的 PortAudio
datas += collect_data_files("_soundfile_data")    # 语音操控：解码在线语音的 MP3（libsndfile）
datas += collect_data_files("certifi")            # edge-tts 连微软服务器要用的根证书
datas += collect_data_files("soundcard")          # 语音操控：录「电脑正在播放的声音」要用的头文件（*.py.h）
datas += collect_data_files("livekit.rtc", includes=["resources/*"])  # 回声消除（WebRTC AEC3）的 DLL
# 语音操控：sherpa-onnx 的识别引擎（onnxruntime 等 DLL 在包里的 lib 目录，要原样带上）
binaries = collect_dynamic_libs("sherpa_onnx")

hiddenimports = (
    collect_submodules("claude_agent_sdk")
    + collect_submodules("webview.platforms")
    + collect_submodules("winrt")  # 灵动岛读「正在播放」
    + collect_submodules("sherpa_onnx") + ["sounddevice", "_sounddevice_data", "win32com.client", "pythoncom"]
    + collect_submodules("edge_tts") + ["soundfile", "_soundfile_data", "aiohttp", "certifi"]
    + collect_submodules("livekit.rtc") + ["soundcard", "soundcard.mediafoundation", "cffi", "_cffi_backend"]
    + collect_submodules("pypinyin")  # 语音操控：口令按读音匹配（拼音表是包里的几个大 .py）
    + ["pystray._win32", "clr", "win32timezone", "win32cred", "comtypes.stream",
       "win32file", "win32clipboard", "win32com.shell", "win32com.shell.shellcon",
       "qrcode.image.pil", "zxingcpp", "paramiko", "nacl", "bcrypt"]
)

a = Analysis(
    ["run_bot.py"],
    pathex=["."],
    datas=datas,
    binaries=binaries,
    hiddenimports=hiddenimports,
    excludes=["tkinter", "matplotlib", "numpy.tests", "IPython"],
    noarchive=False,
)
# SDK 自带的 320MB Claude CLI 不打进去：用本机已安装、已登录订阅的 claude
a.datas = [d for d in a.datas if "_bundled" not in d[0]]
a.binaries = [b for b in a.binaries if "_bundled" not in b[0]]

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MyAIBot",
    icon="build/icon.ico",
    console=False,
    upx=False,
    version="build/version.txt",
)
coll = COLLECT(exe, a.binaries, a.datas, name="MyAIBot", upx=False)
