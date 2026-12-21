"""语音操控用的两个离线模型：SenseVoice（把话变成字）+ Silero VAD（判断有没有人在说话）。

约 230 MB，不放在仓库和安装包里；第一次用时从 sherpa-onnx 的 GitHub Release 下载到 voice/models，
按 SHA256 校验，不对就不用。识别全程在本机做，录音不会上传。

另有一个声纹模型（3D-Speaker CAM++，28 MB，认主人的声音用，见 voiceprint.py）：第一次录声纹时才下载。
"""
from __future__ import annotations

import hashlib
import shutil
import tarfile
import threading
import urllib.request
from pathlib import Path
from typing import Callable

from .. import __version__
from ..config import ROOT

DIR = ROOT / "voice" / "models"
BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/"
ASR_TAR = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2"
VAD_FILE = "silero_vad.onnx"
# 压缩包里要的文件 → 存成什么名字
ASR_MEMBERS = {"model.int8.onnx": "sense-voice.int8.onnx", "tokens.txt": "sense-voice-tokens.txt"}
SIZES = {ASR_TAR: 163_002_883, VAD_FILE: 643_854}
SHA256 = {
    ASR_TAR: "7d1efa2138a65b0b488df37f8b89e3d91a60676e416f515b952358d83dfd347e",
    VAD_FILE: "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
}
TOTAL_MB = round(sum(SIZES.values()) / 1048576)

# 声纹模型（注意发布页的名字里 recongition 是他们拼错的，照抄）
SPK_BASE = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
SPK_FILE = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
SPK_SIZE = 28_281_165
SHA256[SPK_FILE] = "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b"
SPK_MODEL = DIR / "speaker-campplus-zh-en.onnx"
SPK_MB = round(SPK_SIZE / 1048576)

ASR_MODEL = DIR / "sense-voice.int8.onnx"
ASR_TOKENS = DIR / "sense-voice-tokens.txt"
VAD_MODEL = DIR / VAD_FILE

_lock = threading.Lock()


def available() -> bool:
    return ASR_MODEL.exists() and ASR_TOKENS.exists() and VAD_MODEL.exists()


def speaker_available() -> bool:
    return SPK_MODEL.exists()


def ensure_speaker(progress: Callable[[int, int], None] | None = None) -> None:
    """声纹模型没有就下载。progress(已下载字节, 总字节)。"""
    with _lock:
        if speaker_available():
            return
        DIR.mkdir(parents=True, exist_ok=True)
        done = 0

        def step(n: int) -> None:
            nonlocal done
            done += n
            if progress:
                progress(min(done, SPK_SIZE), SPK_SIZE)

        tmp = DIR / (SPK_MODEL.name + ".part")
        _fetch(SPK_FILE, tmp, step, SPK_BASE)
        tmp.replace(SPK_MODEL)


def _fetch(name: str, dest: Path, progress: Callable[[int], None], base: str = BASE) -> None:
    """下载到 dest，边下边算 SHA256；校验不过就删掉并报错。"""
    req = urllib.request.Request(base + name, headers={"User-Agent": f"MyAIBot/{__version__}"})
    h = hashlib.sha256()
    with urllib.request.urlopen(req, timeout=30) as r, open(dest, "wb") as f:
        while chunk := r.read(256 * 1024):
            f.write(chunk)
            h.update(chunk)
            progress(len(chunk))
    expected = SHA256.get(name)
    if expected and h.hexdigest() != expected:
        dest.unlink(missing_ok=True)
        raise RuntimeError("下载的模型校验不通过（可能没下完整），请重试")


def ensure(progress: Callable[[int, int], None] | None = None) -> None:
    """没有就下载。progress(已下载字节, 总字节)。"""
    with _lock:
        if available():
            return
        DIR.mkdir(parents=True, exist_ok=True)
        total = sum(SIZES.values())
        done = 0

        def step(n: int) -> None:
            nonlocal done
            done += n
            if progress:
                progress(min(done, total), total)

        if not VAD_MODEL.exists():
            tmp = DIR / (VAD_FILE + ".part")
            _fetch(VAD_FILE, tmp, step)
            tmp.replace(VAD_MODEL)
        else:
            step(SIZES[VAD_FILE])
        tar_path = DIR / (ASR_TAR + ".part")
        _fetch(ASR_TAR, tar_path, step)
        try:
            found = set()
            with tarfile.open(tar_path, "r:bz2") as tar:
                for m in tar:
                    name = Path(m.name).name
                    if not m.isfile() or name not in ASR_MEMBERS:
                        continue
                    src = tar.extractfile(m)
                    tmp = DIR / (ASR_MEMBERS[name] + ".part")
                    with open(tmp, "wb") as f:  # 自己写文件，不用 extract（不信任包里的路径）
                        shutil.copyfileobj(src, f, 1024 * 1024)
                    tmp.replace(DIR / ASR_MEMBERS[name])
                    found.add(name)
            if found != set(ASR_MEMBERS):
                raise RuntimeError("模型压缩包里缺文件")
        finally:
            tar_path.unlink(missing_ok=True)
