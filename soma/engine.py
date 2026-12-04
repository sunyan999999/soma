import hashlib
import random
import re
from typing import Any, Dict, List, Tuple

import jieba

from soma.abc import BaseFrameworkEngine
from soma.base import Focus
from soma.config import FrameworkConfig, WisdomLaw

# ── v2.0.41：拆解置信度 ─────────────────────────────────────────
#
# 「知人者智，自知者明」——系统不仅要知道用户什么，还要知道自己这次
# 拆解有多可靠。四条路径的基础可靠度差异极大（见 decompose_with_meta）。
_INSUFFICIENT_THRESHOLD = 0.5

_BASE_CONFIDENCE = {
    "direct_strong": 0.92,      # 阶段1 命中 ≥2 条规律
    "direct_single": 0.75,      # 阶段1 只命中 1 条
    "exploratory": 0.55,        # 阶段1.5 注入探索视角
    "semantic_fallback": 0.35,  # 阶段3a 语义相近兜底
    "random_fallback": 0.20,    # 阶段3b 加权随机兜底 —— 完全没匹配
}

# 纯计算（17×23）不该套思维框架
_ARITHMETIC_RE = re.compile(r"\d+\s*[×xX*+\-/÷]\s*\d+")
# 纯事实问句（几点/多少/是谁）也不该套
_FACTUAL_HINTS = ("几点", "多少人", "什么时候", "多远", "多重", "多长",
                  "叫什么", "是谁", "是多少")

# 中英文停用词
_STOP_WORDS = {
    "的", "了", "在", "是", "我", "有", "和", "就", "不", "人", "都", "一",
    "一个", "上", "也", "很", "到", "说", "要", "去", "你", "会", "着",
    "没有", "看", "好", "自己", "这", "他", "她", "它", "们", "那", "个",
    "the", "a", "an", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "can", "shall", "to", "of", "in", "for",
    "on", "with", "at", "by", "from", "as", "into", "through", "during",
    "before", "after", "above", "below", "between", "under", "again",
    "further", "then", "once", "here", "there", "when", "where", "why",
    "how", "all", "both", "each", "few", "more", "most", "other", "some",
    "such", "no", "nor", "not", "only", "own", "same", "so", "than",
    "too", "very", "just", "because", "but", "and", "or", "if", "while",
    "although", "though", "even", "also", "it", "its", "that", "this",
    "these", "those", "what", "which", "who", "whom",
}

# 标点/空白模式 — 用于过滤纯标点 token
_PUNCT_PATTERN = re.compile(r"^[\s,\.!?;:：；，。！？、\-+()（）\[\]【】/\\\"'""''‘’]+$")


def _extract_keywords(text: str, max_keywords: int = 10) -> List[str]:
    """从文本中提取关键词 — jieba 分词 + 停用词过滤"""
    tokens = jieba.cut(text)
    keywords = []
    for token in tokens:
        token = token.strip().lower()
        if (
            token
            and token not in _STOP_WORDS
            and len(token) >= 2
            and not _PUNCT_PATTERN.match(token)
        ):
            keywords.append(token)
    # 去重保持顺序
    seen = set()
    unique = []
    for kw in keywords:
        if kw not in seen:
            seen.add(kw)
            unique.append(kw)
    return unique[:max_keywords]


# 语义兜底的相似度阈值（2026-11-24 从 0.35 提到 0.42）。
#
# 依据：用 6 类普通问题（技术/排障/优化/业务/编码/运维）实测，
# 0.35 时这些问题一共触发 14 个规律（「这个函数为什么报内存溢出」会
# 匹配到演进视角、「公司明年预算多少」也匹配到演进视角）—— 短问题与
# 规律签名的余弦相似度普遍虚高。
#
# 实测 0.35 / 0.42 / 0.50 / 0.58 四档（50 题基准 + 6 类普通问题）：
#   0.35  recall 0.6319  precision 0.4919  普通问题触发 14
#   0.42  recall 0.6389  precision 0.5027  普通问题触发  8   ← 甜点
#   0.50  recall 0.5347  precision 0.4936  普通问题触发  8
#   0.58  recall 0.5278  precision 0.4872  普通问题触发  8
# 0.42 是唯一「基准不降、误触发降 43%」的档位；再往上 recall 断崖。
_SEMANTIC_MATCH_THRESHOLD = 0.42


class WisdomEngine(BaseFrameworkEngine):
    """思维框架引擎 — 基于规律图谱拆解问题为分析焦点"""

    # 规律组合模板：(law_id_a, law_id_b) → (组合名, 组合描述)
    _COMBINATIONS: dict = {
        ("first_principles", "systems_thinking"): (
            "根因系统分析",
            "将第一性原理的底层回归与系统思维的全局关联结合，从最基本要素出发，"
            "追踪其在系统网络中的传导路径，定位深层杠杆点。",
        ),
        ("systems_thinking", "contradiction_analysis"): (
            "动态张力分析",
            "将系统思维的结构化视角与矛盾分析的对立统一结合，识别系统中"
            "相互制衡的力量，找到主要矛盾和系统演化的动力来源。",
        ),
        ("contradiction_analysis", "inversion"): (
            "辩证反思",
            "将矛盾分析的对立统一与逆向思考的反方向审视结合，从正反两面"
            "检验假设，避免单方面思维导致的盲区。",
        ),
        ("first_principles", "pareto_principle"): (
            "要素优先级排序",
            "将第一性原理的底层回归与二八法则的少数关键结合，从最基本的"
            "构成要素中识别出起决定性作用的20%，集中精力突破。",
        ),
        ("systems_thinking", "evolutionary_lens"): (
            "系统演进洞察",
            "将系统思维的结构分析与演进视角的时间维度结合，理解系统在不同"
            "阶段的动态变化规律，预判下一阶段的演化方向。",
        ),
        ("analogical_reasoning", "first_principles"): (
            "跨域本质映射",
            "将类比推理的跨领域迁移与第一性原理的底层回归结合，从其他领域"
            "的成功模式中提取基本原理，映射到当前问题。",
        ),
    }

    def __init__(self, framework: FrameworkConfig, embedder=None):
        self.laws: List[WisdomLaw] = framework.laws
        self.embedder = embedder
        # 按权重降序排列
        self.laws.sort(key=lambda law: law.weight, reverse=True)

    def decompose(self, problem: str) -> List[Focus]:
        """将问题按思维规律拆解为分析焦点（接口不变，见 `decompose_with_meta`）。"""
        return self.decompose_with_meta(problem)[0]

    def decompose_with_meta(
        self, problem: str,
    ) -> Tuple[List[Focus], Dict[str, Any]]:
        """
        将问题按思维规律拆解为分析焦点，**并报告这次拆解的可靠程度**。

        ## 为什么需要 meta（v2.0.41）

        `decompose` 有四条路径，可靠程度差异极大：

            阶段1   关键词直接命中          → 真的匹配，可信
            阶段1.5 匹配过少时注入探索视角    → 部分猜测
            阶段3a  语义相近兜底            → 关键词没中，靠向量相似
            阶段3b  加权随机兜底            → **完全没匹配，硬套一条**

        第 4 条就是「蔽于一曲」——问题明明不在任何规律的覆盖范围内，
        系统仍然给出一条视角，而调用方和用户都看不出来。

        荀子说「凡人之患，蔽于一曲，而暗于大理」。这一版不加任何新规律，
        只做一件事：**把「我在硬套」这件事显式说出来**。

        Args:
            problem: 待拆解的问题

        Returns:
            (foci, meta)。meta 形如::

                {
                  "confidence": 0.20,        # 0~1
                  "insufficient": True,      # confidence < 0.5
                  "source": "random_fallback",
                  "triggered_laws": [],      # 阶段1 真正命中的规律
                  "injected_laws": ["inversion"],  # 其余路径补进来的
                  "coverage": {"triggered": 0, "total": 7},
                  "note": "问题中没有命中任何规律的触发词……",
                }
        """
        foci: List[Focus] = []
        # v2.0.41：拆解路径与命中情况的记录
        triggered_laws: List[str] = []
        injected_laws: List[str] = []
        source = "direct"
        problem_lower = problem.lower()
        # 关键词只提取一次，多个 focus 复用，避免重复 jieba 分词
        problem_keywords = _extract_keywords(problem)

        # ★ 2026-11-18: 以**问题文本**为随机种子，替代全局 random。
        #
        #   原来这里用的是模块级 `random`，于是同一个问题每次 decompose
        #   结果都可能不同。实测（15 题基准，同一份代码连跑 10 次）：
        #     recall 在 0.5476 ~ 0.6667 之间跳动，**极差 11.9 个百分点**
        #   后果：任何小于 ~12 个百分点的改进都测不出来，基准形同虚设。
        #
        #   用问题哈希做种子后：
        #     · 同一个问题 → 永远同样的结果（可复现、可比较）
        #     · 不同问题 → 仍然有不同的探索/抖动（多样性保留）
        _seed = int.from_bytes(
            hashlib.sha256(problem.encode("utf-8")).digest()[:8], "big")
        _rng = random.Random(_seed)

        # ── 阶段1: 关键词直接匹配 ────────────────────────
        for law in self.laws:
            matched_triggers = [
                t for t in law.triggers if t.lower() in problem_lower
            ]
            if matched_triggers:
                dimension = f"从「{law.name}」出发：{law.description}。应用于问题：「{problem}」"
                keywords = list(dict.fromkeys(law.triggers + problem_keywords))
                focus = Focus(
                    law_id=law.id,
                    dimension=dimension,
                    keywords=keywords,
                    weight=law.weight,
                    rationale=f"问题中出现触发词：{', '.join(matched_triggers)}",
                )
                foci.append(focus)
                triggered_laws.append(law.id)

        # ── 阶段1.5: 探索因子 — 匹配规律过少时注入未触发规律 ──
        if 1 <= len(foci) <= 2 and len(foci) < len(self.laws):
            triggered_ids = {f.law_id for f in foci}
            unexplored = [l for l in self.laws if l.id not in triggered_ids]
            if unexplored:
                chosen = _rng.choice(unexplored)
                foci.append(Focus(
                    law_id=chosen.id,
                    dimension=(
                        f"从「{chosen.name}」出发（探索性视角）："
                        f"{chosen.description}。应用于问题：「{problem}」"
                    ),
                    keywords=list(dict.fromkeys(chosen.triggers + problem_keywords)),
                    weight=round(chosen.weight * 0.7, 4),
                    rationale=f"探索因子：直接匹配规律较少（{len(foci)}条），主动引入「{chosen.name}」拓宽思维维度",
                ))
                injected_laws.append(chosen.id)
                source = "exploratory"

        # ── 阶段2: 规律链传播 — relations 激活关联规律 ─────
        if foci:
            directly_triggered = {f.law_id for f in foci}
            propagated_ids: set = set()
            for focus in list(foci):
                law = next((l for l in self.laws if l.id == focus.law_id), None)
                if not law or not law.relations:
                    continue
                for related_id in law.relations:
                    if related_id in directly_triggered or related_id in propagated_ids:
                        continue
                    propagated_ids.add(related_id)
                    rlaw = next((l for l in self.laws if l.id == related_id), None)
                    if not rlaw:
                        continue
                    # 加成系数：部分命中时提高（v0.7.0 提高基准以增强低权重规律参与度）
                    partial = sum(1 for t in rlaw.triggers if t.lower() in problem_lower)
                    bonus = 0.60 if partial > 0 else 0.45
                    foci.append(Focus(
                        law_id=rlaw.id,
                        dimension=(
                            f"从「{rlaw.name}」出发（由「{law.name}」关联激活）："
                            f"{rlaw.description}。应用于问题：「{problem}」"
                        ),
                        keywords=list(dict.fromkeys(rlaw.triggers + problem_keywords)),
                        weight=round(rlaw.weight * bonus, 4),
                        rationale=f"规律链推理：{law.name} → {rlaw.name}"
                        + (f"（{partial}个触发词部分命中）" if partial > 0 else ""),
                    ))

            # ── 阶段2.5: 规律组合模板 — 双规律同时触发则合成视角 ──
            for (a_id, b_id), (combo_name, combo_desc) in self._COMBINATIONS.items():
                if a_id in directly_triggered and b_id in directly_triggered:
                    law_a = next(l for l in self.laws if l.id == a_id)
                    law_b = next(l for l in self.laws if l.id == b_id)
                    combo_weight = round((law_a.weight + law_b.weight) / 2 * 1.1, 4)
                    combo_dimension = (
                        f"从「{combo_name}」出发（{law_a.name} × {law_b.name}）："
                        f"{combo_desc}。应用于问题：「{problem}」"
                    )
                    combo_keywords = list(dict.fromkeys(
                        law_a.triggers + law_b.triggers + problem_keywords
                    ))
                    foci.append(Focus(
                        law_id=f"combo_{a_id}_{b_id}",
                        dimension=combo_dimension,
                        keywords=combo_keywords,
                        weight=combo_weight,
                        rationale=f"规律组合：{law_a.name} + {law_b.name} → {combo_name}",
                    ))

        # ── 阶段3: 兜底 — 无匹配时加权随机选取 ─────────────
        if not foci:
            # 3a: 向量语义匹配兜底（仅当 embedder 已加载时走，避免请求热路径
            # 触发模型加载卡 30-100s；未预热时直接跳过走加权随机）
            embedder_ready = self.embedder and getattr(self.embedder, "is_loaded", True)
            semantic_matches = self._semantic_match(problem) if embedder_ready else []
            if semantic_matches:
                foci.extend(semantic_matches)
                source = "semantic_fallback"
                injected_laws.extend(f.law_id for f in semantic_matches)

            # 3b: 语义也匹配不到则加权随机选取
            if not foci:
                weights = [law.weight for law in self.laws]
                top_law = _rng.choices(self.laws, weights=weights, k=1)[0]
                dimension = f"从「{top_law.name}」视角审视：{top_law.description}。应用于问题：「{problem}」"
                keywords = problem_keywords + top_law.triggers
                foci.append(
                    Focus(
                        law_id=top_law.id,
                        dimension=dimension,
                        keywords=keywords,
                        weight=top_law.weight,
                        rationale="无特定规律匹配，加权随机选取思维规律",
                    )
                )
                source = "random_fallback"
                injected_laws.append(top_law.id)

        # 动态语境排序：weight × (1 + context_relevance) + 微小抖动
        def _context_score(focus: Focus) -> float:
            if not focus.keywords:
                return 0.0
            hits = sum(1 for kw in focus.keywords if kw.lower() in problem_lower)
            return (hits / len(focus.keywords)) * 0.3  # max 0.3 bonus

        foci.sort(
            key=lambda f: f.weight * (1.0 + _context_score(f))
            + _rng.uniform(-0.003, 0.003),
            reverse=True,
        )
        meta = self._build_decompose_meta(
            problem, source, triggered_laws, injected_laws)
        return foci, meta

    def _build_decompose_meta(
        self, problem: str, source: str,
        triggered: List[str], injected: List[str],
    ) -> Dict[str, Any]:
        """计算这次拆解的置信度与可读说明。

        置信度不是「答案有多对」，而是「这次拆解有多贴合问题」——
        一个 0.2 的拆解不代表结论错，代表**不该把这个结论当主要依据**。
        """
        n_triggered = len(set(triggered))

        # 兜底与探索路径的基础分由 source 决定；direct 再看命中条数
        if source in ("exploratory", "semantic_fallback", "random_fallback"):
            base = _BASE_CONFIDENCE[source]
        elif n_triggered >= 2:
            base = _BASE_CONFIDENCE["direct_strong"]
        elif n_triggered == 1:
            base = _BASE_CONFIDENCE["direct_single"]
        else:
            base = _BASE_CONFIDENCE["exploratory"]

        # 问题形态修正 —— 越不像「需要反思的问题」，越不该套框架
        penalty = 1.0
        stripped = (problem or "").strip()
        if len(stripped) < 6:
            penalty *= 0.7
        if _ARITHMETIC_RE.search(stripped):
            penalty *= 0.5
        if not triggered and any(h in stripped for h in _FACTUAL_HINTS):
            penalty *= 0.6

        confidence = round(min(1.0, base * penalty), 2)
        insufficient = confidence < _INSUFFICIENT_THRESHOLD

        if source == "random_fallback":
            note = ("问题中没有命中任何规律的触发词，当前视角是兜底选择，"
                    "不代表最合适 —— 请把它当成参考而不是主要依据。")
        elif source == "semantic_fallback":
            note = ("关键词未命中，视角靠语义相近选出，覆盖度有限。")
        elif source == "exploratory":
            note = f"只命中 {n_triggered} 条规律，额外注入了一条探索性视角。"
        elif n_triggered >= 2:
            note = f"命中 {n_triggered} 条规律。"
        else:
            note = "只命中 1 条规律，覆盖较窄。"

        if confidence < base * 0.99:
            if _ARITHMETIC_RE.search(stripped):
                note += " 该问题看起来是纯计算，思维框架未必适用。"
            elif len(stripped) < 6:
                note += " 问题较短，信息不足以稳定判断。"
            elif not triggered:
                note += " 该问题看起来是事实查询，思维框架未必适用。"

        return {
            "confidence": confidence,
            "insufficient": insufficient,
            "source": source,
            "triggered_laws": list(dict.fromkeys(triggered)),
            "injected_laws": list(dict.fromkeys(injected)),
            "coverage": {"triggered": n_triggered, "total": len(self.laws)},
            "note": note,
        }

    def _semantic_match(self, problem: str) -> List[Focus]:
        """向量语义匹配兜底：当关键词无匹配时，用嵌入相似度寻找相关规律。

        将问题文本与每条规律的描述+触发词拼接做语义编码，
        余弦相似度 > 阈值则视为语义匹配成功。
        """
        import numpy as np

        if not self.embedder:
            return []

        problem_keywords = _extract_keywords(problem)
        problem_vec = np.array(self.embedder.encode(problem))
        problem_norm = np.linalg.norm(problem_vec)
        if problem_norm == 0:
            return []

        matches = []
        for law in self.laws:
            # 构造规律的语义签名：名称 + 描述 + 触发词
            sig_text = f"{law.name}：{law.description} {' '.join(law.triggers)}"
            sig_vec = np.array(self.embedder.encode(sig_text))
            sig_norm = np.linalg.norm(sig_vec)
            if sig_norm == 0:
                continue

            sim = float(np.dot(problem_vec, sig_vec) / (problem_norm * sig_norm))
            if sim > _SEMANTIC_MATCH_THRESHOLD:
                matches.append((law, sim))

        # 按相似度 × 权重排序，取前3个
        matches.sort(key=lambda x: x[1] * x[0].weight, reverse=True)

        foci = []
        for law, sim in matches[:3]:
            dimension = (
                f"从「{law.name}」视角审视（语义匹配）："
                f"{law.description}。应用于问题：「{problem}」"
            )
            keywords = problem_keywords + law.triggers
            foci.append(Focus(
                law_id=law.id,
                dimension=dimension,
                keywords=keywords,
                weight=round(law.weight * sim, 4),
                rationale=f"向量语义匹配（相似度: {sim:.3f}）",
            ))
        return foci
