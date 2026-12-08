"""v2.0.51: 圣贤表达层 —— 知之为知之，阴阳互补。

## 为什么是「圣贤」而不是「更礼貌的措辞」

2.0.50 实验里，盲评模型对裸模型的评价有一个反复出现的词：**克制**。
裸模型切题满分、准确最高，因为它没有被迫填满七个维度。

这不是说 SOMA 该退回裸模型，而是说它缺了一种「知道分寸」的表达。

中国思想里对这件事说得比任何现代提示词工程都精辟：

    孔子：「知之为知之，不知为不知，是知也。」
    老子：「知者不言，言者不知。」
    庄子：「吾生也有涯，而知也无涯。」

翻译成对模型的要求就是三件事：

    1. 不确定就说不确定，不要用确定语气掩盖（孔子）
    2. 拿不准时**少说**，不要铺满七个维度（老子）
    3. 承认自己的知识边界（庄子）

再加一条来自《易经》的结构性约束：

    4. 任何结论都有反面 —— 有利必有弊，给出建议必须说明代价（阴阳）

## 为什么「说明代价」是硬要求

实验里 SOMA 组的建议往往比裸模型更像「标准答案」——完整、周全、无懈可击。
但真实世界没有无代价的方案。

**不给代价的建议，看起来专业，实际不可执行。**

所以这一层强制：给建议 → 必须跟一句它牺牲了什么。
"""
from __future__ import annotations

from typing import Optional

# ── 置信度分级（孔子：知之为知之）──────────────────────

HIGH_THRESHOLD = 0.8
MEDIUM_THRESHOLD = 0.5

_HIGH = ""      # 把握大，不加额外要求，避免啰嗦

_MEDIUM = (
    "【表达要求】这次分析把握一般。有不确定的地方请直接说「这点我拿不准」，"
    "不要用确定语气把它盖过去。宁可说得少一点，也不要把没把握的说成有把握。"
)

_LOW = (
    "【表达要求】这次分析把握很低。请明确区分：哪些是有依据的、哪些是推测、"
    "哪些你确实不知道。宁可告诉用户「这个问题我拿不准」，也不要编一个"
    "听起来合理的答案 —— 给错的答案比给不出答案更糟。"
)

# ── 阴阳（任何结论都有反面）────────────────────────────

_COST_RULE = (
    "【代价要求】给出任何建议时，用一句话说明它的代价或副作用。"
    "有利必有弊：任何方案都会牺牲掉一些东西，说清楚牺牲的是什么。"
    "如果这个代价你也不确定，就把不确定说出来。"
)

# ── 反伪精确（实验里被抓最多次的一条）──────────────────

_NO_FALSE_PRECISION = (
    "【数字要求】没有可靠来源的数字，不要写。用「相当一部分」「多数情况」"
    "「可能需要先看数据」代替。凭空的百分比和倍数会让人误以为有依据。"
)


def build_voice_block(confidence: float,
                      has_recommendation: bool = True) -> str:
    """按置信度生成表达要求块。

    `has_recommendation=True` 时附上「建议必须说明代价」——
    纯分析类回答不需要，但 SOMA 的大多数场景都在给建议。

    把握高时返回空串：**不啰嗦本身就是「知者不言」**。
    """
    parts = []

    if confidence < MEDIUM_THRESHOLD:
        parts.append(_LOW)
    elif confidence < HIGH_THRESHOLD:
        parts.append(_MEDIUM)

    if has_recommendation:
        parts.append(_COST_RULE)

    parts.append(_NO_FALSE_PRECISION)

    return "\n\n".join(p for p in parts if p)


def uncertainty_label(confidence: float) -> Optional[str]:
    """模板模式（不调 LLM）下，追加到答案末尾的不确定声明。

    圣贤不会假装什么都知道 —— 纯本地模板也要有这个。
    """
    if confidence < MEDIUM_THRESHOLD:
        return "> 说明：这次拆解的把握不高，以上更多是推测方向，请你自己判断。"
    if confidence < HIGH_THRESHOLD:
        return "> 说明：这次拆解把握一般，其中有些推断可能不成立。"
    return None


def voice_summary(confidence: float) -> dict:
    """给追踪用的元信息。"""
    if confidence < MEDIUM_THRESHOLD:
        level = "low"
    elif confidence < HIGH_THRESHOLD:
        level = "medium"
    else:
        level = "high"
    return {"voice_level": level, "voice_confidence": round(confidence, 3)}
