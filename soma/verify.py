"""v2.0.51: 检验式框架 —— 给七条思维规律配「镜像自检」。

## 为什么需要

2.0.50 的四组消融实验（50 题 × 4 组，两个顶级模型盲评）暴露了一个具体问题：

    七条规律本身没问题 —— 它们是人类验证过的思考方式。
    问题在**模型为了让每个维度都有内容，开始编造**。

盲评模型指出的错误，全部属于这一类：

    「所谓指数衰减缺乏依据」
    「无据断言层级协调成本为 n·log n」
    「40%/25% 这类伪精确占比是无依据的」
    「把亏损自我放大的循环称为负反馈」          ← 术语都用错
    「把航空报告保护泛化为匿名免责」            ← 类比过度外推
    「把'先查最近改动'的排障经验误当成普遍的变革原则」← 经验误用

所以方向不是砍维度（那会把人类验证过的框架一起砍掉），
而是**给展开加一道反向检验**：

    现在：从「演化视角」看这个问题是……      （要求生成）
    新增：你刚才的结论，从演化视角看有什么漏洞？（要求检验）

## 为什么不做成二次 LLM 调用

那样成本会从现在的 231× 涨到 400×+。这里走低成本路线：
把检验指令写进**同一次**生成的 prompt，让模型边写边自检。

## 哪一条最关键

`analogical_reasoning`。实验里被指出的错误大半是类比过度外推 ——
类比天然要求跨域映射，而映射一定有不成立的地方。
**强制模型说出「这个类比在哪里不成立」，是单条性价比最高的修改。**
"""
from __future__ import annotations

from typing import Iterable, List, Sequence

# ── 七条规律的镜像问题 ──────────────────────────────────
#
# 每条都针对该规律最典型的失效方式：
#   · first_principles  → 以为拆到底了，其实是换了个说法
#   · systems_thinking  → 画了边界，但漏了关键要素
#   · contradiction     → 找到了矛盾，但不是主要矛盾
#   · pareto            → 以为抓了关键，其实只是看起来重要
#   · inversion         → 反过来也想得通，说明原结论不唯一
#   · analogical        → 类比外推到它不适用的地方 ← 实验里最常出错
#   · evolutionary      → 编了一条听起来合理的演化路径

MIRROR_QUESTIONS = {
    "first_principles": "你拆到的这个「基本事实」，真的不能再拆了吗？还是只是换了个说法？",
    "systems_thinking": "有没有漏掉的要素？你画的边界对吗？边界外的什么会影响它？",
    "contradiction_analysis": "这个矛盾真的主要吗？换个视角看，主要矛盾还是它吗？",
    "pareto_principle": "这个「关键」真的有杠杆，还是只是看起来重要？放大它能撬动什么？",
    "inversion": "反向的结论站得住吗？如果反过来也说得通，说明原结论缺了什么？",
    "analogical_reasoning": "这个类比在**哪里不成立**？两边哪一处差异会让结论失效？",
    "evolutionary_lens": "这条演化路径有证据，还是你编了一个听起来合理的故事？",
}

# 通用写作纪律（不管命中哪条规律都加）
BASE_DISCIPLINE = [
    "每给出一个推断，用半句话说明它的依据：来自规律推导、来自记忆、还是你的推测",
    "如果用了类比，明确说出这个类比在哪里不成立",
    "出现具体数字时说明来源；没有来源就不要写数字，用「相当一部分」「可能需要先看数据」代替",
    "确定度低的地方，直接说「这点我拿不准」，不要用确定语气掩盖",
]

# 最多带几条镜像问题 —— 全带上会让 prompt 变长且互相稀释
MAX_MIRROR = 3

# 规律按这个优先级挑镜像问题：越容易产生幻觉的越优先
_PRIORITY = [
    "analogical_reasoning",
    "evolutionary_lens",
    "first_principles",
    "systems_thinking",
    "contradiction_analysis",
    "pareto_principle",
    "inversion",
]


def pick_mirrors(law_ids: Iterable[str], limit: int = MAX_MIRROR) -> List[str]:
    """从触发的规律里挑出最该检验的几条（按易出错程度排序）。"""
    triggered = set(x for x in law_ids if x)
    picked: List[str] = []
    for law in _PRIORITY:
        if law in triggered and law in MIRROR_QUESTIONS:
            picked.append(law)
            if len(picked) >= limit:
                break
    return picked


def build_verify_block(law_ids: Sequence[str], limit: int = MAX_MIRROR) -> str:
    """生成要拼进 synthesis_prompt 的检验指令块。

    没有触发任何规律时返回空串 —— 裸模型路径（D 组）不该被塞这些。
    """
    mirrors = pick_mirrors(law_ids, limit=limit)
    if not mirrors and not law_ids:
        return ""

    lines = ["", "写作时请遵守以下纪律："]

    for i, rule in enumerate(BASE_DISCIPLINE, 1):
        lines.append(f"{i}. {rule}")

    if mirrors:
        lines.append("")
        lines.append("写完后，用这几句话自检一遍，发现问题就在正文里修正或标注：")
        for law in mirrors:
            lines.append(f"· {MIRROR_QUESTIONS[law]}")

    lines.append("")
    return "\n".join(lines)


def verify_summary(law_ids: Sequence[str], limit: int = MAX_MIRROR) -> dict:
    """给追踪用的元信息：这次带了哪几条镜像检验。"""
    mirrors = pick_mirrors(law_ids, limit=limit)
    return {
        "verify_enabled": bool(mirrors),
        "verify_mirrors": mirrors,
        "verify_count": len(mirrors),
    }
