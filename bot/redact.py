"""截图「AI 自动打码」：把框选的截图发给 Claude Opus 5.5，让它圈出敏感信息的位置。

流程（和 sop.py 的 IPC 配合）：
  SOP 截图遮罩点「码」→ 把选区存成临时 PNG → WM_COPYDATA 发 {"cmd":"redact","path":…} 给 Bot
  → 这里调模型 → 把结果写到 <path>.json（原图像素坐标）→ 遮罩轮询到这个文件后画上马赛克块。
用的是订阅额度（和面板对话同一个登录），图片处理完就删。
"""
from __future__ import annotations

import base64
import io
import json
import math
import os
import time
from pathlib import Path

from .config import DATA_DIR

MODEL = "claude-opus-5-5"
# Claude 4.7 及之后的模型：长边最多 2576 px、最多 4784 个视觉 token（每 28×28 像素一个）
MAX_EDGE, MAX_TOKENS = 2576, 4784

SCHEMA = {
    "type": "object",
    "properties": {
        "boxes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"}, "y1": {"type": "integer"},
                    "x2": {"type": "integer"}, "y2": {"type": "integer"},
                    "kind": {"type": "string", "description": "类别：头像 / 姓名 / 号码 / 金额 / 地址 / 二维码 / 人脸 / 其他"},
                },
                "required": ["x1", "y1", "x2", "y2", "kind"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["boxes"],
    "additionalProperties": False,
}

PROMPT = """这是一张电脑屏幕截图，尺寸 {w}×{h} 像素。主人要把它发给别人或公开发布，发之前需要给隐私信息打马赛克。
请找出图里所有该打码的区域，每个区域给一个矩形框。

该打码的：
- 头像：聊天软件（微信、QQ、钉钉、飞书、Telegram 等）里每个人、每个群的头像，包括主人自己的；
- 人名和称呼：昵称、备注名、真实姓名、群名、聊天窗口标题里的对方名字、@某人、用户名、账号名；
- 号码：手机号、座机、身份证号、银行卡号、微信号 / QQ 号 / 各种账号 ID、订单号、快递单号、车牌号、验证码、邮箱地址、IP 地址；
- 钱：金额、余额、工资、转账数字、价格里能看出主人财务状况的数字；
- 位置：家庭或公司的详细地址、定位信息；
- 凭据：密码、密钥、token、带个人参数的链接；
- 二维码、条形码、真人的脸、证件照片。

不要打码的：软件自带的按钮和菜单文字、时间和日期、页码、普通的聊天正文（正文里夹着上面那些敏感内容时，只框敏感的那一小段）。

画框的要求：
- 坐标是这张图上的绝对像素，原点在左上角，(x1, y1) 是左上角，(x2, y2) 是右下角；
- 框要完整盖住目标，四周各多留两三个像素，但不要把旁边无关的内容盖进去；
- 同一个名字、同一个头像出现多少次就框多少次，一处也别漏；
- 多行文字每行单独一个框；
- 没有需要打码的内容就返回空列表。
"""


def resized_size(width: int, height: int, max_edge: int = MAX_EDGE, max_tokens: int = MAX_TOKENS) -> tuple[int, int]:
    """模型实际看到的图片尺寸（超限的图会被等比缩小）。先自己缩好再发，返回的坐标才对得上。"""
    def fits(w, h):
        return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
                and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)
    if fits(width, height):
        return width, height
    if height > width:
        h, w = resized_size(height, width, max_edge, max_tokens)
        return w, h
    aspect = width / height
    lo, hi = 1, width
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if fits(mid, max(round(mid / aspect), 1)):
            lo = mid
        else:
            hi = mid
    return lo, max(round(lo / aspect), 1)


def _prepare(path: str) -> tuple[str, int, int, int, int]:
    """读图并按模型的限制缩小。返回 (base64 PNG, 原宽, 原高, 发送宽, 发送高)。"""
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert("RGB")
        w, h = im.size
        sw, sh = resized_size(w, h)
        if (sw, sh) != (w, h):
            im = im.resize((sw, sh), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "PNG")
    return base64.standard_b64encode(buf.getvalue()).decode("ascii"), w, h, sw, sh


async def detect(path: str) -> list[dict]:
    """返回原图像素坐标下的敏感区域：[{"x1","y1","x2","y2","kind"}, …]"""
    from claude_agent_sdk import ClaudeAgentOptions, ResultMessage, query

    data, w, h, sw, sh = _prepare(path)

    async def messages():
        yield {"type": "user", "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
            {"type": "text", "text": PROMPT.format(w=sw, h=sh)},
        ]}}

    opts = ClaudeAgentOptions(model=MODEL, effort="low", tools=[], max_turns=3,
                              setting_sources=[], cwd=str(DATA_DIR),
                              output_format={"type": "json_schema", "schema": SCHEMA},
                              extra_args={"no-session-persistence": None})
    result, error = None, None
    async for msg in query(prompt=messages(), options=opts):
        if isinstance(msg, ResultMessage):
            result = msg.structured_output
            if msg.is_error:
                error = msg.result or "模型调用失败"
    if result is None:
        raise RuntimeError(error or "模型没有返回结果")

    fx, fy = w / sw, h / sh
    boxes = []
    for b in result.get("boxes", []):
        x1, x2 = sorted((max(0, min(b["x1"], sw)), max(0, min(b["x2"], sw))))
        y1, y2 = sorted((max(0, min(b["y1"], sh)), max(0, min(b["y2"], sh))))
        if x2 - x1 < 3 or y2 - y1 < 3:
            continue
        boxes.append({"x1": int(x1 * fx), "y1": int(y1 * fy), "x2": math.ceil(x2 * fx), "y2": math.ceil(y2 * fy),
                      "kind": b.get("kind", "")})
    return boxes


async def process(path: str) -> None:
    """SOP 发来的打码请求：结果（或错误）写到 <path>.json，然后删掉截图。"""
    t0 = time.time()
    try:
        boxes = await detect(path)
        out = {"ok": True, "boxes": boxes}
        print(f"自动打码：{len(boxes)} 处，{time.time() - t0:.1f} 秒")
    except Exception as e:
        print("自动打码失败：", repr(e))
        out = {"ok": False, "error": str(e) or type(e).__name__}
    tmp = path + ".json.tmp"
    Path(tmp).write_text(json.dumps(out), encoding="utf-8")  # ASCII 转义，C# 那边不用管编码
    os.replace(tmp, path + ".json")
    try:
        os.remove(path)
    except OSError:
        pass
