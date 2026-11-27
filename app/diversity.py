# -*- coding: utf-8 -*-
"""主观题去重与多样性校验。

为什么需要单独一个模块
----------------------
客观题（单选/多选/填空/判断）只有唯一正确答案，多个账号交一样的是正常的。
但简答/论述是「自由发挥」，9 个账号交同一段文字，老师一眼就看出来了。

这里提供三件事：
1. 文本指纹 + 相似度（字符 n-gram Jaccard），用来判断两段答案是不是"换汤不换药"。
2. 开场白检测：中文作文最容易撞的是第一句，单独盯住。
3. 结构特征检测：段落数、句长分布，防止"改几个词"就当成新答案。
"""
from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Iterable

# 相似度阈值：超过这个就算雷同。
# 0.55 是实测调出来的 —— 同一话题的不同写法一般落在 0.15~0.40，
# 换几个词的改写会到 0.65 以上。太高会误杀，太低又拦不住。
SIM_THRESHOLD = 0.55
OPENING_LEN = 14          # 开头这么多字相同就算撞开场


def normalize(text: str) -> str:
    """归一化：去掉空白和标点，全角转半角，只留有效内容。"""
    if not text:
        return ""
    s = unicodedata.normalize("NFKC", text)
    s = re.sub(r"\s+", "", s)
    # 去掉中英文标点。直接写字符类会被引号截断，用显式集合更稳。
    PUNCT = set("，。！？；：、“”‘’（）()《》<>[]【】…—~!?,;:\"'\u00b7")
    s = "".join(ch for ch in s if ch not in PUNCT)
    return s


def ngrams(text: str, n: int = 2) -> set[str]:
    """字符 n-gram 集合。中文用 2-gram 效果最好（单字太碎，3-gram 太严）。"""
    s = normalize(text)
    if len(s) < n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    union = len(a | b)
    return inter / union if union else 0.0


def similarity(a: str, b: str, n: int = 2) -> float:
    """两段文本的相似度 0~1。完全相同返回 1.0。"""
    if not a or not b:
        return 0.0
    if normalize(a) == normalize(b):
        return 1.0
    return jaccard(ngrams(a, n), ngrams(b, n))


def opening(text: str, length: int = OPENING_LEN) -> str:
    """取开头若干个有效字（去标点），用于撞开场检测。"""
    return normalize(text)[:length]


def fingerprint(text: str) -> str:
    """精确指纹：归一化后做哈希，完全相同的文本指纹相同。"""
    return hashlib.sha256(normalize(text).encode("utf-8")).hexdigest()[:16]


def current_threshold() -> float:
    """阈值允许在设置里调，默认 0.55。"""
    try:
        from .config import load_settings
        return float(load_settings().get("diversity_threshold") or SIM_THRESHOLD)
    except Exception:
        return SIM_THRESHOLD


def too_similar(text: str, others: Iterable[str],
                threshold: float | None = None) -> tuple[bool, float, str]:
    """是否与已有答案雷同。返回 (是否雷同, 最高相似度, 最像的那条的开头)。"""
    if threshold is None:
        threshold = current_threshold()
    best = 0.0
    worst = ""
    op = opening(text)
    for o in others:
        if not o:
            continue
        # 开场白撞车直接判雷同 —— 这是中文作业最显眼的雷同信号
        if op and len(op) >= OPENING_LEN and opening(o) == op:
            return True, 1.0, o[:30]
        sim = similarity(text, o, n=2)
        if sim > best:
            best = sim
            worst = o
    return best >= threshold, best, worst[:30]
    return best >= threshold, best, worst[:30]


# ---------- 生成时用的多样化角度 ----------
# 给模型一个"写法种子"，逼它换切入角度，而不是同一套话换个说法。
ANGLES = [
    "从个人亲身经历切入，先讲一个具体场景，再展开道理",
    "先给一个反差或转折的观点，再解释为什么",
    "从一个常见的误解讲起，然后纠正它",
    "用时间线或对比的方式组织内容",
    "围绕一个具体细节展开，以小见大",
    "先提一个问题，再逐层回答",
    "从身边的人或事说起，最后落到宏观层面",
    "用数据和事实开头，再讲道理",
    "先说结论，再举理由支撑",
    "从一次失败的教训或困惑写起",
]

OPENINGS = [
    "直接进入具体场景，不要总结式开头",
    "用一句口语化的感受开头",
    "先摆一个事实或现象",
    "用一个反问开头",
    "直接讲一件事，不要铺垫",
    "先提出一个疑问",
]


def pick_angle(seed: str, tried: int = 0) -> tuple[str, str]:
    """按种子确定性地选一个写法角度。tried 用来在重试时换一个。"""
    h = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16)
    angle = ANGLES[(h + tried) % len(ANGLES)]
    op = OPENINGS[(h // 7 + tried * 3) % len(OPENINGS)]
    return angle, op


def avoid_hint(existing: list[str], max_items: int = 3) -> str:
    """把已有答案的开头片段喂回模型，明确告诉它"别跟这些像"。"""
    if not existing:
        return ""
    bits = []
    for t in existing[:max_items]:
        head = normalize(t)[:18]
        if head:
            bits.append(head)
    if not bits:
        return ""
    return ("以下是已经用过的答案开头，你的回答必须明显不同，"
            "不要用相似的句式、相似的例子、相似的切入角度：\n"
            + "\n".join("- " + b + "…" for b in bits))