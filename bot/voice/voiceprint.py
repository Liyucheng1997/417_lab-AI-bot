"""声纹：认得主人的声音，别人说的话（身边的人、视频里的人声）不当成指令。全程本机离线。

用的是 3D-Speaker 的 CAM++ 模型（28 MB，第一次录声纹时下载）：把一段说话声变成 192 个数，同一个人的两段话这组数很像
（余弦相似度高），不同人的不像。主人先念十几秒话录一份「声纹」存在 data\\voice\\voiceprint.npz；之后每句话算一下
和它有多像，明显不像就不理会。算一句话约 40 毫秒。

只当辅助，不当硬门槛——宁可放进来一句别人的话（后面还有模型判断像不像指令），也不要把主人自己拦在外面：
- 话太短判断不了：1 秒左右的话（「停」「复制」「听到了吗」）本人的相似度能低到 0.27，和别人混在一起。
  所以真正出声不到 MIN_SPEECH 秒的一律放行。
- 门槛要留足余量。录声纹时把那十几秒切成几段互相比，看「自己和自己」有多像——但那是同一次、同一个姿势、
  同一种嗓音录的，比平时高得多：主人头天晚上录的是 0.78，第二天早上正常说三四秒的话只有 0.46～0.49。
  早先门槛定在「自己 − 0.22」、最高 0.55，结果第二天他说的任务一句都没放进来（合成人声测不出这个问题：
  合成的声音每次都一样，本人最低也有 0.79）。现在定在「自己 − MARGIN」，并且只在 FLOOR～CEIL 之间：
  这个模型官方给的判定线是 0.31，不同的人之间一般在 0.3 以下。
- 拦错了要能马上救回来：被拦下的话面板上会显示，主人点「是我说的」就照做，并且把这句的声音也学进声纹里
  （adapt），门槛降到这句能过——换了麦克风、嗓子哑了，点一两次就又认得了。
"""
from __future__ import annotations

import threading

import numpy as np

from ..config import DATA_DIR
from . import models

RATE = 16000
PATH = DATA_DIR / "voice" / "voiceprint.npz"
MIN_SPEECH = 2.0      # 一句话里真正在出声的时间少于这么多秒，就不判断（放行）
NEED = 12.0           # 录声纹要攒够这么多秒的说话声
PIECE = 3.0           # 录声纹时切成这么长的小段互相比
MARGIN = 0.42         # 门槛 = 录的时候自己和自己最不像的那次 − 这么多（平时说话比录的时候低 0.3 左右）
FLOOR, CEIL = 0.30, 0.40   # 录完时门槛最低、最高定到多少
LEARN = 0.3           # 主人说「这句是我说的」：这句的声音在声纹里占这么多
SLACK = 0.06          # ……门槛同时降到比这句的相似度低这么多
LOWEST = 0.22         # ……但最低只降到这里（再低就谁的声音都放进来了）
SPREAD = 0.3          # 录声纹时各小段的分数高低差超过这么多，就当作混进了别人的声音，不收

_lock = threading.Lock()
_extractor = None


def _get():
    """声纹模型；加载一次约 0.2 秒，之后留在内存里。"""
    global _extractor
    with _lock:
        if _extractor is None:
            import sherpa_onnx
            _extractor = sherpa_onnx.SpeakerEmbeddingExtractor(sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                model=str(models.SPK_MODEL), num_threads=2, provider="cpu"))
        return _extractor


def speech(samples: np.ndarray) -> np.ndarray:
    """只留出声的部分（去掉句子前后和中间的停顿）：声纹只该看说话声，静音和底噪会把它带偏。"""
    n = RATE // 50   # 20 毫秒一格
    frames = samples[:len(samples) // n * n].reshape(-1, n)
    if not len(frames):
        return samples[:0]
    level = np.sqrt((frames * frames).mean(axis=1))
    loud = level > max(0.004, float(level.max()) * 0.06)
    keep = np.convolve(loud, np.ones(5), "same") > 0   # 每格前后各多留两格，不把字头字尾切掉
    return frames[keep].reshape(-1)


def embed(samples: np.ndarray) -> np.ndarray | None:
    """一段说话声 → 声纹向量（长度为 1）。太短算不出来就是 None。"""
    ex = _get()
    stream = ex.create_stream()
    stream.accept_waveform(RATE, samples)
    stream.input_finished()
    if not ex.is_ready(stream):
        return None
    v = np.array(ex.compute(stream), dtype=np.float32)
    return v / (float(np.linalg.norm(v)) + 1e-9)


def threshold_for(self_score: float) -> float:
    """录声纹时「自己和自己」有这么像，门槛该定在哪。"""
    return float(min(CEIL, max(FLOOR, self_score - MARGIN)))


class VoicePrint:
    def __init__(self):
        self.profile: np.ndarray | None = None
        self.threshold = CEIL
        self.self_score = 0.0     # 录的时候「自己和自己」最不像的那次有多像
        self.load()

    @property
    def enrolled(self) -> bool:
        return self.profile is not None

    def load(self) -> None:
        try:
            with np.load(PATH) as f:
                self.profile = f["profile"].astype(np.float32)
                self.self_score = float(f["self_score"])
                # 没有 v 的是旧版本存的：那时门槛定得太高（把主人自己拦在外面），按现在的算法重定
                self.threshold = float(f["threshold"]) if "v" in f.files else threshold_for(self.self_score)
        except Exception:
            self.profile = None

    def clear(self) -> None:
        self.profile = None
        PATH.unlink(missing_ok=True)

    def score(self, samples: np.ndarray) -> float | None:
        """这句话和主人的声纹有多像（-1～1）。没录声纹、话太短，返回 None（判断不了，放行）。"""
        if self.profile is None:
            return None
        voiced = speech(samples)
        if len(voiced) < MIN_SPEECH * RATE:
            return None
        v = embed(voiced)
        return None if v is None else float(self.profile @ v)

    def enroll(self, clips: list[np.ndarray]) -> dict:
        """用录下来的几句话建声纹。返回 {ok, message, threshold, self_score}。"""
        voiced = np.concatenate([speech(c) for c in clips]) if clips else np.zeros(0, dtype=np.float32)
        size = int(PIECE * RATE)
        pieces = [voiced[i:i + size] for i in range(0, len(voiced) - size + 1, size)]
        vectors = [v for v in (embed(p) for p in pieces) if v is not None]
        if len(vectors) < 3:
            return {"ok": False, "message": "录到的说话声太少了，再录一次，多说几句。"}
        # 每一小段和「其余几段合起来」比：这就是以后主人说一句 3 秒的话大概能得多少分
        scores = []
        for i, v in enumerate(vectors):
            rest = np.mean([u for j, u in enumerate(vectors) if j != i], axis=0)
            scores.append(float(v @ (rest / np.linalg.norm(rest))))
        lowest = min(scores)
        # 同一个人的几段话，分数应该都差不多高。有哪段特别低、或者高低差得远，就是混进了别人的声音
        if lowest < 0.3 or max(scores) - lowest > SPREAD:
            return {"ok": False, "message": "这几句话听起来不像同一个人说的（旁边有别人的声音，或者电脑在放声音？）。安静一点再录一次。"}
        profile = np.mean(vectors, axis=0)
        self.profile = (profile / np.linalg.norm(profile)).astype(np.float32)
        self.self_score = lowest
        self.threshold = threshold_for(lowest)
        self._save()
        return {"ok": True, "message": "", "threshold": self.threshold, "self_score": lowest}

    def adapt(self, samples: np.ndarray) -> float | None:
        """主人说「这句是我说的」：把这句的声音也学进声纹，门槛降到它能过。返回学之前这句有多像；学不了是 None。"""
        if self.profile is None or samples is None:
            return None
        voiced = speech(samples)
        v = embed(voiced) if len(voiced) >= RATE else None   # 不到 1 秒的声音太不稳，学进去反而带偏
        if v is None:
            return None
        score = float(self.profile @ v)
        mixed = self.profile * (1 - LEARN) + v * LEARN
        self.profile = (mixed / np.linalg.norm(mixed)).astype(np.float32)
        self.threshold = float(max(LOWEST, min(self.threshold, score - SLACK)))
        self._save()
        return score

    def _save(self) -> None:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        np.savez(PATH, profile=self.profile, threshold=self.threshold, self_score=self.self_score, v=2)
