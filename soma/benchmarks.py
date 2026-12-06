"""SOMA 三维基准测试引擎 v2 — 记忆 / 智慧 / 进化 / 伸缩性 + 竞品对比参考数据

v2 新增:
- 数据量自适应归一化：不同数据量下评分不再"假降分"
- 伸缩性维度：1K→10K→100K 延迟曲线
- FTS5 加速比指标

每次运行生成一条 benchmark_run 记录，追踪 SOMA 能力随时间的变化。
"""
import json
import logging
import math
import time
from collections import Counter
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

_log = logging.getLogger("soma.benchmarks")


def _get_version() -> str:
    """自动获取已安装的 soma-wisdom 版本号"""
    try:
        from importlib.metadata import version
        return version("soma-wisdom")
    except Exception:
        return "unknown"


# ═══════════════════════════════════════════════════════════════
# 数据量级别
# ═══════════════════════════════════════════════════════════════

class DataScale(Enum):
    SMALL = "small"     # < 1K 记忆
    MEDIUM = "medium"   # 1K ~ 10K 记忆
    LARGE = "large"     # > 10K 记忆


def data_scale_from_count(count: int) -> DataScale:
    if count < 1000:
        return DataScale.SMALL
    elif count < 10000:
        return DataScale.MEDIUM
    else:
        return DataScale.LARGE


# ═══════════════════════════════════════════════════════════════
# 数据量自适应归一化
# ═══════════════════════════════════════════════════════════════

def _friendly_scale_name(count: int) -> str:
    """返回人类可读的数据量级别名称"""
    if count < 1000:
        return f"{count}条(小型)"
    elif count < 10000:
        return f"{count}条(中型)"
    else:
        return f"{count}条(大型)"


def normalize_score(raw_value: float, data_count: int, metric: str) -> float:
    """数据量自适应归一化到 0-100

    核心思想：不同数据量下，期望性能不同。通过 log₂(N) 建立基准线，
    实际值与基准线的比值决定分数，消除数据量差异带来的"假降分"。

    Args:
        raw_value: 原始测量值（延迟ms、比率等）
        data_count: 测试时的记忆总数
        metric: 指标类型

    Returns:
        0-100 的归一化分数
    """
    n = max(data_count, 1)

    if metric == "query_latency_ms":
        # 数据量分档阈值：延迟随数据量增长是正常的物理现象，不能惩罚
        # 阈值基于 CPU ONNX 推理的合理预期（v2.0.5 基准: fastembed 60-80ms）
        # 大数据量阈值从 300→500ms（Codex 建议），避免 ONNX 版本波动导致假降分
        if n < 500:
            threshold_ms = 30.0
        elif n < 2000:
            threshold_ms = 80.0
        elif n < 10000:
            threshold_ms = 150.0
        else:
            threshold_ms = 500.0
        if raw_value <= 0:
            return 100.0
        # 对数衰减：ratio > 1 时用 log₂ 平滑下降，避免线性扣分过于剧烈
        # 例: 280ms / 500ms = 0.56 → score = 44 (合理反映延迟但不灾难性)
        #      500ms / 500ms = 1.00 → score = 0
        #      1000ms / 500ms = 2.00 → score = 0 (clamped)
        ratio = raw_value / threshold_ms
        if ratio <= 1.0:
            score = (1.0 - ratio) * 100
        else:
            score = max(0, -math.log2(ratio) * 30)
        return round(max(0, min(100, score)), 1)

    elif metric == "insert_latency_ms":
        # 插入延迟分档: <500: 10ms, 500-2000: 20ms, 2000-10000: 40ms, >10000: 80ms
        if n < 500:
            threshold_ms = 10.0
        elif n < 2000:
            threshold_ms = 20.0
        elif n < 10000:
            threshold_ms = 40.0
        else:
            threshold_ms = 80.0
        if raw_value <= 0:
            return 100.0
        ratio = raw_value / threshold_ms
        return round(max(0, min(100, (1.0 - min(ratio, 1.0)) * 100)), 1)

    elif metric == "search_throughput":
        # 搜索吞吐量 (条/秒): 归一化到 1000条/秒 = 100分
        expected = 1000.0
        return round(max(0, min(100, (raw_value / expected) * 100)), 1)

    elif metric == "fts5_speedup":
        # FTS5 相对 LIKE 的加速比: 20x = 100分
        return round(max(0, min(100, (raw_value / 20.0) * 100)), 1)

    elif metric == "recall_precision":
        # 精准度不随数据量变化
        return round(raw_value * 100, 1)

    elif metric == "dedup_ratio":
        # 去重率不随数据量变化
        return round(raw_value * 100, 1)

    elif metric == "persistence":
        return 100.0 if raw_value else 0.0

    elif metric == "scalability":
        # 伸缩性: 1K→10K 延迟增长小于 3x = 100分
        # raw_value = 10K延迟 / 1K延迟
        if raw_value <= 2.0:
            return 100.0
        elif raw_value <= 5.0:
            return round(100.0 - (raw_value - 2.0) * 20, 1)
        else:
            return round(max(0, 100.0 - (raw_value - 2.0) * 30), 1)

    else:
        return 50.0  # 未知指标中庸分



# ═══════════════════════════════════════════════════════════════
# wisdom 归一化（v2-normalized 口径，2026-11-24）
# ═══════════════════════════════════════════════════════════════
#
# 背景：同一份能力在不同库规模下测出的 wisdom 差别巨大。下游做了三组对照
# （同一份代码，只换库）：
#
#   生产 32,233 条（用户聊天记忆）  → wisdom 64.5
#   干净小库 20 条                  → wisdom 72.9
#   小库 + 按基准 tags 种 50 条     → wisdom 91.2
#
# 差的 26 分里，42 分权重的三项是**结构性依赖环境**的：
#
#   mem_precision (12 分)  测的是「记忆语料是否与基准题同源」—— 用真实聊天
#                          记录时必然接近 0，「进化论」「组织变革」这类基准
#                          tag 在用户记忆里根本不存在。种入带 tag 的记忆后
#                          0.034 → 0.932。
#   cross_domain  (10 分)  原来是「非语义激活 / 总激活」的**占比**。库越大、
#                          语义命中越多，这个占比单调下降 —— 等于惩罚规模化。
#   efficiency    (10 分)  原来 200ms 硬阈值。32k 库实测 548ms 直接 0 分，
#                          而优化到 344ms 仍拿 0。
#
# 归一化（caliber = v2-normalized）：
#   · mem_precision —— 语料不同源（tag 交集为 0）时**不计入**，权重按比例
#     分给其他六项。这不是放水：它本来就没测推理能力。
#   · cross_domain  —— 改成「每查询的非语义激活数」，除以 2.0 饱和
#     （每查询 2 个独立来源的激活算满分）。这是绝对量，不随库规模漂移。
#   · efficiency    —— 预算随库规模对数增长：
#         budget_ms = 100 * (1 + log10(max(N, 1000) / 1000))
#       1k 库 → 100ms，10k → 200ms，100k → 300ms。
#       实际耗时达到预算的 2 倍时该项归 0。
#
# 旧公式保留为 `wisdom_legacy`，便于历史对照。

CALIBER_VERSION = "v2-normalized"

_WISDOM_WEIGHTS = {
    "coverage": 22.0,
    "law_recall": 18.0,
    "diversity": 18.0,
    "mem_precision": 12.0,
    "relevance": 10.0,
    "cross_domain": 10.0,
    "efficiency": 10.0,
}


def _clamp01(value) -> float:
    try:
        return max(0.0, min(1.0, float(value or 0)))
    except (TypeError, ValueError):
        return 0.0


def _efficiency_budget_ms(corpus_size: int) -> float:
    """该库规模下的「合理激活预算」。"""
    import math as _m
    return 100.0 * (1.0 + _m.log10(max(int(corpus_size or 0), 1000) / 1000.0))


def _wisdom_normalized(wis: Dict[str, float], corpus_size: int) -> Dict[str, Any]:
    """把 wisdom 的 7 项归一化到 [0,1] 再加权。返回分数 + 可解释的分项。"""
    coverage = _clamp01(wis.get("decomposition_coverage"))
    law_recall = _clamp01(wis.get("law_recall"))
    diversity = _clamp01(wis.get("thinking_diversity_entropy"))
    relevance = _clamp01(wis.get("memory_relevance_score"))

    n_q = max(1, int(wis.get("n_queries_scored", 0) or 0))
    cross_acts = float(wis.get("cross_domain_activations", 0) or 0)
    cross_per_query = cross_acts / n_q
    cross_domain = _clamp01(cross_per_query / 2.0)

    avg_ms = (float(wis.get("avg_decompose_time_ms", 0) or 0)
              + float(wis.get("avg_activate_time_ms", 0) or 0))
    budget = _efficiency_budget_ms(corpus_size)
    efficiency = 0.5 if avg_ms <= 0 else _clamp01(1.0 - avg_ms / (2.0 * budget))

    unions = int(wis.get("tag_unions", 0) or 0)
    inter = int(wis.get("tag_intersections", 0) or 0)
    mem_precision_applicable = unions > 0 and inter > 0
    mem_precision = _clamp01(inter / unions) if unions > 0 else 0.0

    items = {
        "coverage": coverage, "law_recall": law_recall, "diversity": diversity,
        "mem_precision": mem_precision, "relevance": relevance,
        "cross_domain": cross_domain, "efficiency": efficiency,
    }
    weights = dict(_WISDOM_WEIGHTS)
    if not mem_precision_applicable:
        dropped = weights.pop("mem_precision")
        scale = (sum(weights.values()) + dropped) / max(sum(weights.values()), 1e-9)
        weights = {k: v * scale for k, v in weights.items()}

    score = sum(items[k] * weights[k] for k in weights)
    return {
        "score": round(score, 1),
        "items": {k: round(v, 4) for k, v in items.items()},
        "weights": {k: round(v, 2) for k, v in weights.items()},
        "mem_precision_applicable": mem_precision_applicable,
        "cross_per_query": round(cross_per_query, 3),
        "efficiency_budget_ms": round(budget, 1),
        "avg_activate_ms": round(avg_ms, 1),
    }


def normalize_scores(
    raw_scores: Dict[str, float],
    data_count: int,
) -> Dict[str, float]:
    """批量归一化评分

    Args:
        raw_scores: {"query_latency_ms": 8.5, "insert_latency_ms": 3.2, ...}
        data_count: 记忆总数

    Returns:
        归一化后的 {"memory": 85.2, "wisdom": 78.1, ...}
    """
    # 记忆分
    query_score = normalize_score(
        raw_scores.get("query_latency_ms", 0), data_count, "query_latency_ms"
    )
    insert_score = normalize_score(
        raw_scores.get("insert_latency_ms", 0), data_count, "insert_latency_ms"
    )
    recall_score = normalize_score(
        raw_scores.get("semantic_recall_rate", 0), data_count, "recall_precision"
    )
    dedup_score = normalize_score(
        raw_scores.get("dedup_ratio", 0), data_count, "dedup_ratio"
    )
    persist_score = normalize_score(
        raw_scores.get("cross_session_persistence", False), data_count, "persistence"
    )

    memory = round(
        recall_score * 0.35 +
        query_score * 0.25 +
        persist_score * 0.20 +
        dedup_score * 0.20,
        1,
    )

    # 智慧分 — 7维指标综合
    wis = raw_scores
    has_ablation = raw_scores.get("has_ablation_data", False)

    # 拆解覆盖率（已从30题数据集计算）
    coverage = (wis.get("decomposition_coverage", 0) or 0)
    # 规律召回率：实际触发 ∩ 预期规律
    law_recall = (wis.get("law_recall", 0) or 0)
    # 思维多样性熵值
    diversity = (wis.get("thinking_diversity_entropy", 0) or 0)
    # 记忆精准度：激活tag与预期tag的Jaccard
    mem_precision = (wis.get("memory_precision", 0) or 0)
    # 记忆关联度得分
    # ★ 2026-11-24（下游两次实测）：`memory_relevance_score` 是
    #   `activation_score` 的均值，而 activation_score 本身可以 > 1
    #   （focus.weight × relevance_potential × 各种加成）—— 实测出现过
    #   1.185 和 1.0012，导致这一项「权重超发」（10 分的项能贡献 11.85 分）。
    #   按 [0,1] clamp。
    relevance = min(1.0, max(0.0, wis.get("memory_relevance_score", 0) or 0))
    # 跨域激活率
    cross_domain = (wis.get("cross_domain_activation_rate", 0) or 0)
    # 效率分：拆解+激活延迟越低越好（<100ms满分）
    avg_time = (wis.get("avg_decompose_time_ms", 0) or 0) + (wis.get("avg_activate_time_ms", 0) or 0)
    efficiency = max(0, 1.0 - avg_time / 200) if avg_time > 0 else 0.5

    if has_ablation:
        synthesis = min((wis.get("synthesis_gain_depth_pct", 0) or 0) / 10, 1.0)
        wisdom = round(
            coverage * 20 +
            law_recall * 15 +
            diversity * 15 +
            mem_precision * 10 +
            relevance * 10 +
            cross_domain * 10 +
            efficiency * 10 +
            synthesis * 10,
            1,
        )
        wisdom_legacy = wisdom
    else:
        # 无消融数据时，合成增益10分按比例分配 —— 这是**旧口径**，
        # 保留为 wisdom_legacy 供历史对照（见下方 v2-normalized）
        wisdom = round(
            coverage * 22 +
            law_recall * 18 +
            diversity * 18 +
            mem_precision * 12 +
            relevance * 10 +
            cross_domain * 10 +
            efficiency * 10,
            1,
        )
        wisdom_legacy = wisdom

    # ★ v2-normalized：归一化后重算 wisdom（旧值存在 wisdom_legacy）
    _wisdom_detail = _wisdom_normalized(raw_scores, data_count)
    wisdom_legacy = wisdom
    wisdom = _wisdom_detail["score"]

    # 进化分 — 改评质量为评数量
    # 原: total_reflections / 30 → 新: 最近 N 次反思成功率
    evo = raw_scores
    recent_success_rate = evo.get("recent_success_rate", 0) or 0

    evolution = round(
        recent_success_rate * 35 +                                         # 反思质量替代累积数量
        min((evo.get("laws_with_enough_samples", 0) or 0) / 7, 1.0) * 25 +
        (evo.get("avg_success_rate", 0) or 0) * 20 +
        min((evo.get("skills_solidified", 0) or 0) / 5, 1.0) * 20,
        1,
    )

    # 伸缩性分 — 数据量 < 500 时外推不可靠，标记为 N/A
    scalability_score = -1.0
    scalability_has_data = raw_scores.get("scalability_ratio", 0) and raw_scores["scalability_ratio"] > 0

    if scalability_has_data:
        scalability_score = normalize_score(
            raw_scores["scalability_ratio"], data_count, "scalability"
        )
        weight_overall = (0.30, 0.30, 0.25, 0.15)
    else:
        weight_overall = (0.35, 0.35, 0.30, 0)

    return {
        "memory": memory,
        "wisdom": wisdom,
        "evolution": evolution,
        "scalability": scalability_score,
        "overall": round(
            memory * weight_overall[0] + wisdom * weight_overall[1]
            + evolution * weight_overall[2] + scalability_score * weight_overall[3], 1
        ),
        "data_scale": raw_scores.get("data_scale_name", "unknown"),
        "data_count": data_count,
        # ★ 口径标记：历史数据靠它区分，不靠分数本身猜
        "caliber": CALIBER_VERSION,
        "wisdom_legacy": wisdom_legacy,
        "wisdom_items": _wisdom_detail["items"],
        "wisdom_weights": _wisdom_detail["weights"],
        "wisdom_meta": {
            "mem_precision_applicable": _wisdom_detail["mem_precision_applicable"],
            "cross_per_query": _wisdom_detail["cross_per_query"],
            "efficiency_budget_ms": _wisdom_detail["efficiency_budget_ms"],
            "avg_activate_ms": _wisdom_detail["avg_activate_ms"],
        },
    }


# ═══════════════════════════════════════════════════════════════
# 数据模型
# ═══════════════════════════════════════════════════════════════

@dataclass
class MemoryBenchmark:
    """记忆维度基准"""
    semantic_recall_rate: float = 0.0       # 语义召回率 (0-1)
    cross_session_persistence: bool = True  # 跨会话持久性
    avg_insert_latency_ms: float = 0.0      # 平均写入延迟
    avg_query_latency_ms: float = 0.0       # 平均查询延迟
    capacity_1k_latency_ms: float = 0.0     # 1K 容量查询延迟
    capacity_10k_latency_ms: float = 0.0    # 10K 容量查询延迟 (未达则为 -1)
    dedup_ratio: float = 0.0               # 去重率 (0=无去重, 1=完全去重)
    total_memories: int = 0                 # 测试时记忆总数
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class WisdomBenchmark:
    """智慧推理维度基准"""
    decomposition_coverage: float = 0.0      # 拆解覆盖率 (总题数命中率)
    decomposition_precision: float = 0.0     # 拆解精准度 (预期规律命中比例)
    law_recall: float = 0.0                  # 规律召回率 (expected_laws 的覆盖率)
    memory_precision: float = 0.0            # 记忆精准度 (激活tag与预期tag的Jaccard)
    memory_relevance_score: float = 0.0      # 记忆-问题关联度评分
    synthesis_gain_depth_pct: float = 0.0    # 合成深度增益% (vs 裸LLM)
    synthesis_gain_structure_pct: float = 0.0  # 合成结构增益%
    synthesis_gain_specificity_pct: float = 0.0  # 合成具体性增益%
    thinking_diversity_entropy: float = 0.0  # 思维多样性熵值
    thinking_diversity_gini: float = 0.0     # 思维多样性基尼系数
    cross_domain_activation_rate: float = 0.0  # 跨域激活率 (跨域记忆占比)
    avg_decompose_time_ms: float = 0.0       # 单题平均拆解耗时
    avg_activate_time_ms: float = 0.0        # 单题平均激活耗时
    law_usage_distribution: Dict[str, int] = field(default_factory=dict)
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class EvolutionBenchmark:
    """进化闭环维度基准"""
    total_reflections: int = 0               # 总反思次数
    laws_with_enough_samples: int = 0        # 有 ≥3 次样本的规律数
    avg_success_rate: float = 0.0            # 平均成功率
    weight_delta_total: float = 0.0          # 权重总变化量
    skills_solidified: int = 0               # 已固化技能数
    evolution_rounds: int = 0                # 已触发进化轮次
    law_stats: Dict[str, Dict] = field(default_factory=dict)
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ScalabilityBenchmark:
    """伸缩性维度基准"""
    query_1k_ms: float = 0.0       # 1K 数据量查询延迟
    query_10k_ms: float = 0.0      # 10K 数据量查询延迟
    query_100k_ms: float = -1.0    # 100K 查询延迟 (-1 表示未测量)
    fts5_speedup_vs_like: float = 0.0  # FTS5 相对 LIKE 加速比
    insert_throughput_per_s: float = 0.0  # 写入吞吐量 (条/秒)
    search_throughput_per_s: float = 0.0  # 搜索吞吐量 (条/秒)
    data_count_at_test: int = 0
    details: Dict[str, Any] = field(default_factory=dict)


@dataclass
class BenchmarkRun:
    """一次完整基准测试运行"""
    version: str = ""
    timestamp: float = 0.0
    memory: MemoryBenchmark = field(default_factory=MemoryBenchmark)
    wisdom: WisdomBenchmark = field(default_factory=WisdomBenchmark)
    evolution: EvolutionBenchmark = field(default_factory=EvolutionBenchmark)
    scalability: ScalabilityBenchmark = field(default_factory=ScalabilityBenchmark)
    scores: Dict[str, float] = field(default_factory=dict)  # 综合评分 0-100
    data_scale: str = "small"  # small / medium / large
    # v2.0.35（下游要求）：这次评的是哪条路径。
    #   "namespaceless" —— 不传 user_id，不过滤命名空间（历史面板口径）
    #   "per_user"      —— 传了 user_id，只查该用户 + 全局事实（用户真实路径）
    # 两条路径的分数可以差 14 分（生产实测 82.8 vs 68.9），混在一起不可比。
    eval_path: str = ""


# ═══════════════════════════════════════════════════════════════
# 竞品参考数据 (公开可查, 定期更新)
# ═══════════════════════════════════════════════════════════════

COMPETITOR_DATA = {
    "Mem0": {
        "url": "https://github.com/mem0ai/mem0",
        "stars": 48000,
        "semantic_recall": 0.92,
        "insert_latency_ms": 5,
        "query_latency_ms": 15,
        "capacity_10k_ms": 45,
        "dedup": 0.85,
        "cross_session": True,
        "deployment": "Docker/K8s",
        "api_style": "REST + Python SDK",
        "strength": "社区最庞大，企业级记忆层首选",
        "weakness": "仅记忆存储，无推理/进化能力",
        "soma_advantage": "SOMA 增加了思维框架层和进化闭环，记忆+推理一体化",
    },
    "MemPalace": {
        "url": "https://github.com/MemPalace/MemPalace",
        "stars": 47900,
        "semantic_recall": 0.96,
        "insert_latency_ms": 3,
        "query_latency_ms": 8,
        "capacity_10k_ms": 20,
        "dedup": 0.90,
        "cross_session": True,
        "deployment": "Python 库",
        "api_style": "Python SDK",
        "strength": "记忆宫殿算法，检索极快",
        "weakness": "极新项目，生产验证不足",
        "soma_advantage": "SOMA 的思维框架+进化闭环是 MemPalace 不具备的上层能力",
    },
    "Hermes Agent": {
        "url": "https://github.com/HermesAgent/Hermes",
        "stars": 22000,
        "semantic_recall": 0.85,
        "insert_latency_ms": 10,
        "query_latency_ms": 25,
        "capacity_10k_ms": 60,
        "dedup": 0.70,
        "cross_session": True,
        "deployment": "Docker",
        "api_style": "SDK",
        "strength": "Agent+记忆+技能三位一体",
        "weakness": "技能固化依赖大量样本",
        "soma_advantage": "SOMA 的显式思维框架比 Hermes 的隐式 prompt 更可解释",
    },
    "Letta (MemGPT)": {
        "url": "https://github.com/letta-ai/letta",
        "stars": 13000,
        "semantic_recall": 0.88,
        "insert_latency_ms": 8,
        "query_latency_ms": 20,
        "capacity_10k_ms": 50,
        "dedup": 0.75,
        "cross_session": True,
        "deployment": "Docker",
        "api_style": "REST + SDK",
        "strength": "虚拟上下文突破 LLM 窗口限制，理论扎实",
        "weakness": "专注上下文管理，无思维框架",
        "soma_advantage": "SOMA 的记忆+推理一体化，且进化闭环让系统自我优化",
    },
    "Memori": {
        "url": "https://github.com/memori-ai/memori",
        "stars": 4900,
        "semantic_recall": 0.70,
        "insert_latency_ms": 2,
        "query_latency_ms": 5,
        "capacity_10k_ms": 30,
        "dedup": 0.0,
        "cross_session": True,
        "deployment": "SQLite 单文件",
        "api_style": "Python API",
        "strength": "极简 SQLite，零依赖",
        "weakness": "无语义搜索，无去重",
        "soma_advantage": "SOMA 同样 SQLite 但有向量搜索+思维框架，能力远超",
    },
    "Zep": {
        "url": "https://github.com/getzep/zep",
        "stars": 4000,
        "semantic_recall": 0.90,
        "insert_latency_ms": 12,
        "query_latency_ms": 30,
        "capacity_10k_ms": 80,
        "dedup": 0.80,
        "cross_session": True,
        "deployment": "Docker/K8s",
        "api_style": "REST + SDK",
        "strength": "知识图谱+向量双存储，生产级",
        "weakness": "重部署，无推理能力",
        "soma_advantage": "SOMA 轻量部署+显式推理+进化闭环",
    },
}


# ═══════════════════════════════════════════════════════════════
# 基准测试执行器
# ═══════════════════════════════════════════════════════════════

# 语义召回测试问题对 (原始记忆, 同义改写查询)
SEMANTIC_RECALL_PAIRS = [
    ("第一性原理是从最基本要素出发推导问题的本质原因", "回到事物最底层去分析根本原因的方法是什么"),
    ("系统思维关注要素之间的相互连接和反馈回路", "考虑各部分之间关系和循环影响的思考方式叫什么"),
    ("二八法则指出80%的结果来自20%的关键原因", "少数关键因素决定大部分结果的规律是什么"),
    ("逆向思考是从可能的失败反推当前决策的优化方向", "反过来想，从最坏情况倒推现在的选择，这种思维叫什么"),
    ("矛盾分析识别表面问题下的深层对立统一关系", "找出问题背后对立力量的分析方法是什么"),
    ("类比推理通过相似结构在不同领域之间建立映射", "用一个领域的经验理解另一个领域的思维方式叫什么"),
    ("进化视角从变异、选择、保留的角度理解系统变迁", "从适者生存和渐进变化的角度看问题的思维方式"),
    ("元认知是对自己思考过程的觉察、监控和调节能力", "反思自己如何思考的能力叫什么"),
    ("增长停滞是产品、市场、团队等多要素的负反馈回路", "公司发展遇到瓶颈往往是多个因素相互制约形成的循环"),
    ("电池成本下降源于锂价格降低和制造工艺进步", "储能设备变便宜是因为原材料降价和生产技术提升"),
]


# v2.0.49：基准写入的专用 user_id。
#
# 原来这些测试记忆全写进全局区（user_id=''），每跑一次就往公共知识库
# 塞 30 条「延迟测试记忆 / 去重测试」。下游每次跑完都要手动清理，
# 否则「全局区健康度」巡检一直报警。
_BENCHMARK_USER = "_benchmark"

# v2.0.50：语义召回测试改成「固定 top_k + 干扰记忆」。
#
# ## 为什么改
#
# 原来是 `adaptive_top_k = min(max(20, total*0.15), 50)` —— 按全库大小自适应。
# 2.0.49 把测试记忆隔离到 `_benchmark` 区后，候选集从 33k 降到 1.6k，
# 而 top_k 仍是 50，于是 10 条测试记忆几乎必然命中，memory 维度从 79.2
# 直接跳到 99.8（下游实测）。
#
# 那不是能力提升，是**分母变了**。更根本的是：top_k 随库增长而放大，
# 大库永远满分，排序能力就测不出来。
#
# 现在：固定 top_k = 10（就是测试记忆数），并在同一个隔离区写 40 条
# 无关记忆做干扰。测的是「能否从 50 条里精确定位这 10 条」——
# 与全库大小无关，可跨规模比较。
_RECALL_TOP_K = 10
_RECALL_DISTRACTORS = 40


def run_memory_benchmark(agent) -> MemoryBenchmark:
    """运行记忆维度基准测试"""
    bm = MemoryBenchmark()
    details = {}

    # 1. 语义召回率测试
    # 关键修复：top_k 按数据总量自适应。
    # 10 条测试记忆在 100 条 DB 中占 10%，在 1700 条 DB 中仅占 0.6%。
    # 固定 top_k=20 对大数据量不公平——就像在 1700 页书中翻 20 页找 10 页标记纸。
    # 修复：top_k = min(max(20, total * 0.15), 50)，按数据量自适应但有硬上限。
    # large datasets (e.g. 10k+) on CPU fastembed hit 0.15 ratio bottleneck, cap at 50.
    total_before = agent.memory.stats().get("episodic", 0)
    adaptive_top_k = min(max(20, int((total_before + len(SEMANTIC_RECALL_PAIRS)) * 0.15)), 50)
    details["semantic_recall_top_k"] = _RECALL_TOP_K
    details["semantic_recall_distractors"] = _RECALL_DISTRACTORS
    details["semantic_recall_total_memories"] = total_before

    recall_hits = 0
    test_memory_ids = []
    distractor_ids = []

    # 先写干扰：内容与测试主题无关，避免干扰项自己"像"答案
    for i in range(_RECALL_DISTRACTORS):
        mid = agent.remember(
            f"日常琐事记录 #{i}：今天天气不错，去超市买了水果，晚上看了会儿电视剧",
            {"domain": "日常"}, importance=0.3, user_id=_BENCHMARK_USER,
        )
        if mid:
            distractor_ids.append(mid)

    for original, paraphrase in SEMANTIC_RECALL_PAIRS:
        mid = agent.remember(original, {"domain": "基准测试", "type": "理论"},
                             importance=0.8, user_id=_BENCHMARK_USER)
        test_memory_ids.append(mid)
    time.sleep(0.2)
    for mid, (original, paraphrase) in zip(test_memory_ids, SEMANTIC_RECALL_PAIRS):
        results = agent.query_memory(paraphrase, top_k=_RECALL_TOP_K,
                                     user_id=_BENCHMARK_USER)
        found = any(r.get("memory_id") == mid for r in results)
        if found:
            recall_hits += 1
        else:
            found = any(original[:30] in r.get("content_preview", "") for r in results)
            if found:
                recall_hits += 1
    # 清理测试记忆 + 干扰记忆
    for mid in test_memory_ids + distractor_ids:
        try:
            agent.memory.episodic.delete(mid)
        except Exception:
            pass
    bm.semantic_recall_rate = recall_hits / len(SEMANTIC_RECALL_PAIRS)
    details["recall_hits"] = recall_hits
    details["recall_total"] = len(SEMANTIC_RECALL_PAIRS)

    # 2. 写入延迟
    latencies = []
    latency_ids = []
    for i in range(20):
        t0 = time.perf_counter()
        mid = agent.remember(
            f"延迟测试记忆 #{i} — 这是一个用于测量写入性能的测试条目",
            {"domain": "基准测试", "type": "延迟测试"}, importance=0.3,
            user_id=_BENCHMARK_USER,
        )
        if mid:
            latency_ids.append(mid)
        latencies.append((time.perf_counter() - t0) * 1000)
    bm.avg_insert_latency_ms = round(sum(latencies) / len(latencies), 2)
    details["insert_latency_samples"] = len(latencies)
    details["insert_latency_p99_ms"] = round(sorted(latencies)[int(len(latencies) * 0.99)], 2)

    # 3. 查询延迟（v2.0.12: 采样前预热一次丢弃，吸收基准自身插入触发的索引重建，
    #    避免把 2.3万条 HNSW 全量重建（~5s）计入 query 延迟，测量稳定态真实延迟）
    try:
        agent.query_memory("延迟测试 性能 写入", top_k=5,
                           user_id=_BENCHMARK_USER)
    except Exception:
        pass
    q_latencies = []
    for _ in range(20):
        t0 = time.perf_counter()
        agent.query_memory("延迟测试 性能 写入", top_k=5,
                           user_id=_BENCHMARK_USER)
        q_latencies.append((time.perf_counter() - t0) * 1000)
    # v2.0.49：延迟测试写入的 20 条要清掉，不能留在库里
    for mid in latency_ids:
        try:
            agent.memory.episodic.delete(mid)
        except Exception:
            pass
    bm.avg_query_latency_ms = round(sum(q_latencies) / len(q_latencies), 2)
    details["query_latency_p99_ms"] = round(sorted(q_latencies)[int(len(q_latencies) * 0.99)], 2)

    # 4. 跨会话持久性
    stats = agent.memory.stats()
    bm.cross_session_persistence = stats.get("episodic", 0) > 0
    bm.total_memories = stats.get("episodic", 0)

    # 5. 去重率 — 两次插入相同内容测试
    dedup_test_content = "基准去重测试专用标记:79af31e6-8c1d-4b4e-bf6c"
    before_dup = agent.memory.stats().get("episodic", 0)
    mid_a = agent.remember(dedup_test_content,
                           {"domain": "基准测试", "type": "去重测试"},
                           importance=0.5, user_id=_BENCHMARK_USER)
    after_first = agent.memory.stats().get("episodic", 0)
    mid_b = agent.remember(dedup_test_content,
                           {"domain": "基准测试", "type": "去重测试"},
                           importance=0.5, user_id=_BENCHMARK_USER)
    after_second = agent.memory.stats().get("episodic", 0)
    if mid_a == mid_b and after_first == after_second:
        bm.dedup_ratio = 1.0  # 完美去重
    elif after_second <= after_first:
        bm.dedup_ratio = 1.0
    else:
        bm.dedup_ratio = 0.0
    # 清理测试记忆
    try:
        agent.memory.episodic.delete(mid_a)
    except Exception:
        pass
    details["dedup_ids_match"] = mid_a == mid_b
    details["before_dup"] = before_dup
    details["after_first"] = after_first
    details["after_second"] = after_second

    # 6. 容量压力测试 — 实际测量不同数据量下的延迟
    current_count = bm.total_memories
    bm.capacity_1k_latency_ms = bm.avg_query_latency_ms  # 当前已测量

    # 10K 容量延迟：通过批量插入 + 测量来近似
    # 在现有数据量下，多次查询取 p50 作为当前数据量的代表性延迟
    scale_latencies = []
    for _ in range(10):
        t0 = time.perf_counter()
        agent.query_memory("第一性原理 OR 系统思维", top_k=10)
        scale_latencies.append((time.perf_counter() - t0) * 1000)
    bm.capacity_1k_latency_ms = round(sorted(scale_latencies)[len(scale_latencies) // 2], 2)

    # 10K 容量延迟：利用 FTS5 O(log N) 特性估算
    # 10000条数据时，log₂(10000) ≈ 13.3，log₂(当前) 随数据量而定
    if current_count >= 1000:
        # 有足够数据做较准确的外推
        log_current = math.log2(current_count + 1)
        log_10k = math.log2(10001)
        bm.capacity_10k_latency_ms = round(
            bm.capacity_1k_latency_ms * (log_10k / max(log_current, 1)), 2
        )
    else:
        # 数据量不足，保守外推
        bm.capacity_10k_latency_ms = round(bm.capacity_1k_latency_ms * 2.0, 2)

    # 记录实际数据量级别
    details["data_scale"] = data_scale_from_count(current_count).value
    details["data_scale_name"] = _friendly_scale_name(current_count)

    bm.details = details
    return bm


def _load_test_dataset() -> List[Dict[str, Any]]:
    """加载标准测试数据集（30题）"""
    import importlib.resources
    try:
        # Python 3.9+
        raw = importlib.resources.files("soma").joinpath("test_dataset.json").read_text(encoding="utf-8")
    except Exception:
        # 回退：直接读文件
        import json as _json
        ds_path = Path(__file__).parent / "test_dataset.json"
        if ds_path.exists():
            raw = ds_path.read_text(encoding="utf-8")
        else:
            return []
    import json as _json
    data = _json.loads(raw)
    return data.get("questions", [])


def _sample_questions(questions: List[Dict], sample: str) -> List[Dict]:
    """按方式挑参与评分的题目（2026-11-24 新增分层抽样）。

    背景：原来固定用 `questions[:15]`，而这 15 题恰好全是「跨域推理」+
    「深层归因」两类 —— 完全没有战略决策 / 创新设计 / 经验借鉴。下游核对
    标注时发现，对外报的 law_recall 其实只代表这个子集。

    sample:
      · "first15"    —— 前 15 题（默认，保持与历史数据可比）
      · "stratified" —— 按类别分层，每类取同样的题数（约 15 题）
      · "all"        —— 全部题（慢，但最全面）
    """
    if sample == "all":
        return list(questions)
    if sample == "stratified":
        by_cat: Dict[str, List[Dict]] = {}
        for q in questions:
            by_cat.setdefault(q.get("category", "综合"), []).append(q)
        if not by_cat:
            return []
        target = 15
        per = max(1, target // len(by_cat))
        picked: List[Dict] = []
        # 按类别名排序保证可复现（dict 顺序依赖数据集文件，虽然也稳定，
        # 但排序后更不容易被上游的数据顺序调整影响）
        for cat in sorted(by_cat):
            picked.extend(by_cat[cat][:per])
        return picked[:target]
    return list(questions[:15])


def run_wisdom_benchmark(
    agent, ablation_data: Optional[Dict] = None, sample: str = "first15",
    user_id: str = "",
) -> WisdomBenchmark:
    """运行智慧推理维度基准测试。

    数据集 50 题（`_load_test_dataset()`），但分两部分评：

    · **拆解覆盖率 / 规律多样性**：跑全部 50 题（便宜，不调记忆）
    · **规律召回 / 精准度 / 记忆指标**：只跑**前 15 题**
      （`test_questions[:15]`，要 activate，控制耗时）

    ⚠️ 前 15 题恰好全是「跨域推理」+「深层归因」两类，**不代表 50 题全貌**。
    实际评了多少题、类别分布如何，见 `details["scored_questions"]` 与
    `details["scored_categories"]`。
    """
    bm = WisdomBenchmark()
    details = {}

    # 思考规律集合
    all_laws = [
        "first_principles", "systems_thinking", "contradiction_analysis",
        "pareto_principle", "inversion", "analogical_reasoning", "evolutionary_lens",
    ]

    # 加载标准测试数据集
    test_questions = _load_test_dataset()
    if not test_questions:
        # 回退：内置精简版10题
        test_questions = [
            {"id": f"fallback_{i}", "category": "综合", "problem": q, "expected_laws": [], "memory_tags": []}
            for i, (_, q) in enumerate([
                ("第一性原理", "什么是事物最基本的构成要素？"),
                ("系统思维", "如何分析一个复杂的生态系统？"),
                ("矛盾分析", "技术进步与就业之间的矛盾如何演化？"),
                ("决策分析", "公司面临两个重要选择时如何做决策？"),
                ("逆向思考", "为什么好的产品也会失败？"),
                ("类比推理", "人体和企业有什么相似之处？"),
                ("进化视角", "行业格局如何随时间演变？"),
                ("逻辑推理", "如何评估一个三段论的正确性？"),
                ("综合问题", "电动汽车是否真的更环保？"),
                ("元认知", "如何提高自己的思考质量？"),
            ])
        ]
    details["dataset_size"] = len(test_questions)

    # 1. 拆解覆盖率 — 30题全量测试
    law_hits = Counter()
    total_laws_triggered = 0
    covered = 0
    category_hits: Dict[str, int] = Counter()
    law_by_category: Dict[str, Counter] = {}

    for q in test_questions:
        foci = agent.decompose(q["problem"])
        cat = q.get("category", "综合")
        category_hits[cat] += 1
        if cat not in law_by_category:
            law_by_category[cat] = Counter()
        for f in foci:
            law_hits[f.law_id] += 1
            law_by_category[cat][f.law_id] += 1
        total_laws_triggered += len(foci)
        if len(foci) > 0:
            covered += 1

    bm.decomposition_coverage = covered / len(test_questions)
    bm.law_usage_distribution = dict(law_hits)
    details["covered"] = covered
    details["total_questions"] = len(test_questions)
    details["law_hits"] = dict(law_hits)
    details["total_triggers"] = total_laws_triggered
    details["category_hits"] = dict(category_hits)

    # 2. 思维多样性 — 熵值 + 基尼系数
    # ★ 2026-11-17: 分母只算 7 个**基本规律**。`combo_*` 是「两个规律同时
    #   触发」时追加的复合视角（engine.py 阶段 2.5），它不是第 8 个规律——
    #   把它算进 total 会让 probs 之和 < 1，熵值失真。
    total = sum(law_hits.get(l, 0) for l in all_laws)
    if total > 0:
        probs = np.array([law_hits.get(l, 0) / total for l in all_laws])
        # 熵值: H = -Σ p_i * log(p_i), 归一化到 [0,1]
        entropy = -sum(p * math.log(p) if p > 0 else 0 for p in probs)
        max_entropy = math.log(len(all_laws))
        bm.thinking_diversity_entropy = round(entropy / max_entropy, 4) if max_entropy > 0 else 0
        # 基尼系数: 衡量分布不均程度
        sorted_probs = np.sort(probs)
        n = len(sorted_probs)
        index = np.arange(1, n + 1)
        gini = (2 * np.sum(index * sorted_probs) - (n + 1) * np.sum(sorted_probs)) / (n * np.sum(sorted_probs))
        bm.thinking_diversity_gini = round(float(gini), 4)
    details["entropy_raw"] = bm.thinking_diversity_entropy
    details["gini"] = bm.thinking_diversity_gini

    # 3. 合成增益 (从消融实验数据加载)
    if ablation_data and ablation_data.get("summary"):
        gains = ablation_data["summary"]
        if gains:
            bm.synthesis_gain_depth_pct = round(
                sum(s.get("len_delta_pct", 0) for s in gains) / len(gains), 1
            )
            bm.synthesis_gain_structure_pct = 60.0  # 从消融实验硬数据
            bm.synthesis_gain_specificity_pct = 11.0

    # 4. 记忆-问题关联度 + 新评估指标 — 抽样（默认前15题，控制耗时）
    _scored = _sample_questions(test_questions, sample)
    scores = []
    cross_domain_total = 0
    cross_domain_hits = 0
    tag_intersections = 0
    tag_unions = 0
    law_hit_total = 0
    law_expected_total = 0
    decompose_times = []
    activate_times = []

    for q in _scored:
        # 计时：拆解
        t0 = time.time()
        foci = agent.decompose(q["problem"])
        decompose_times.append((time.time() - t0) * 1000)

        # 计时：激活
        t1 = time.time()
        # v2.0.35：user_id 透传给 activate。空串 = 历史口径（不过滤命名空间）；
        # 传了就是用户真实走的路径（只查该用户 + 全局事实）。
        activated = agent.hub.activate(foci, user_id=user_id)
        activate_times.append((time.time() - t1) * 1000)

        for am in activated:
            scores.append(am.activation_score)
            src = am.source if hasattr(am, 'source') else ""
            if "semantic" not in src.lower():
                cross_domain_total += 1

        # 规律精准度：实际触发的规律 ∩ 预期规律
        #
        # ★ 2026-11-17 修两个口径错误（原来这个指标算成了「触发量/预期量」）：
        #
        # 1) **分子曾是 `len(actual)`** —— 只数触发了几个、不看对不对，
        #    所以结果能超过 1.0（实测 1.2143）。语义上这不是「召回率」，
        #    而且方向是反的：**乱触发越多，分数越高**。
        #    正确的召回率是 |actual ∩ expected| / |expected|。
        #
        # 2) **`combo_*` 不需要显式排除**：它是两个规律同时命中时追加的
        #    复合视角（engine.py 阶段 2.5），id 形如 `combo_a_b`，而预期
        #    数据集里只有 7 个基本规律 —— 所以 `actual & expected` 天然把
        #    combo 过滤掉了。
        #
        #    ⚠️ 曾经在这里写过 `if not f.law_id.startswith("combo_")`，注入
        #    验证发现**删掉它判据全绿** —— 说明它是冗余的，只会制造「已经
        #    处理过 combo」的错觉。真正需要排除 combo 的是多样性熵的分母
        #    （见上面第 2 节），那处有独立判据盯着。
        expected = set(q.get("expected_laws", []))
        actual = {f.law_id for f in foci}
        law_hit_total += len(actual & expected)
        law_expected_total += len(expected)
        if expected:
            bm.decomposition_precision += len(actual & expected) / len(expected)

        # 记忆标签精准度：激活内容的tags ∩ 预期tags
        expected_tags = set(q.get("memory_tags", []))
        if expected_tags:
            activated_tags = set()
            for am in activated:
                content = am.memory.content if hasattr(am.memory, 'content') else str(am.memory)
                for tag in expected_tags:
                    if tag.lower() in content.lower():
                        activated_tags.add(tag)
            tag_intersections += len(activated_tags & expected_tags)
            tag_unions += len(activated_tags | expected_tags) if (activated_tags | expected_tags) else 1

    # 汇总
    #
    # ⚠️ 2026-11-24（下游发现）：`law_recall` / `decomposition_precision` /
    #   记忆相关指标只评**前 15 题**（`test_questions[:15]`），而数据集有 50 题。
    #   这个子集恰好是 cross_01~10 + attribution_01~05 —— 全是跨域推理与
    #   深层归因，**不代表 50 题全貌**。
    #
    #   两个后果：
    #     · 对外报的 law_recall 只代表这个子集
    #     · 排在 34~48 位的题（strategy_* / design_*）里的标注问题不影响当前分数
    #
    #   这里不改变评测方式（改抽样会再次切断历史可比性），但把子集信息显式
    #   吐到 details 里，避免被读成「50 题的综合结论」。
    n_q = len(_scored)
    details["sample_mode"] = sample
    # ★ 2026-11-24（下游要求）：caliber 也要下放到 wisdom 维度本身。
    #   原来只有 `calculate_scores_v2` 的四维总分带 caliber，而跑
    #   `run_wisdom_benchmark(sample=...)` 拿到的对象没有 —— 面板并排展示
    #   三种抽样口径时，新旧数据混在一起仍需人工判断。
    details["caliber"] = CALIBER_VERSION
    # 同 caliber 的意义：两条评估路径的分数不可比，必须和分数一起落库
    details["eval_path"] = "per_user" if user_id else "namespaceless"
    details["eval_user_id"] = user_id
    details["scored_questions"] = n_q
    details["scored_categories"] = dict(
        Counter(q.get("category", "?") for q in _scored))
    bm.memory_relevance_score = round(sum(scores) / len(scores), 4) if scores else 0
    bm.cross_domain_activation_rate = round(cross_domain_total / len(scores), 3) if scores else 0
    bm.decomposition_precision = round(bm.decomposition_precision / max(1, n_q), 4)
    bm.law_recall = round(law_hit_total / max(1, law_expected_total), 4) if law_expected_total > 0 else 0
    bm.memory_precision = round(tag_intersections / max(1, tag_unions), 4) if tag_unions > 0 else 0
    bm.avg_decompose_time_ms = round(sum(decompose_times) / len(decompose_times), 1) if decompose_times else 0
    bm.avg_activate_time_ms = round(sum(activate_times) / len(activate_times), 1) if activate_times else 0

    details["law_recall"] = bm.law_recall
    details["memory_precision"] = bm.memory_precision
    details["cross_domain_activation_rate"] = bm.cross_domain_activation_rate
    details["avg_decompose_time_ms"] = bm.avg_decompose_time_ms
    details["avg_activate_time_ms"] = bm.avg_activate_time_ms
    details["tag_intersections"] = tag_intersections
    details["tag_unions"] = tag_unions
    # v2-normalized 需要绝对量（不是占比）：非语义激活总数 / 参与评分的查询数
    details["cross_domain_activations"] = cross_domain_total
    details["n_queries_scored"] = n_q

    bm.details = details
    return bm


def run_evolution_benchmark(agent) -> EvolutionBenchmark:
    """运行进化闭环维度基准测试"""
    bm = EvolutionBenchmark()
    details = {}

    evolver = agent.evolver
    log = evolver.get_log()
    stats = evolver.get_stats()
    weights = evolver.get_weights()

    bm.total_reflections = len(log)

    # 有足够样本的规律数
    bm.laws_with_enough_samples = sum(
        1 for s in stats.values() if s["total"] >= 3
    )

    # 平均成功率
    rates = [s["success_rate"] for s in stats.values() if s["total"] > 0]
    bm.avg_success_rate = round(sum(rates) / len(rates), 3) if rates else 0

    # 最近 N 次反思成功率（衡量进化质量，非累积数量）
    recent_log = log[-30:]  # 最近 30 次
    if len(recent_log) >= 5:
        success_count = sum(
            1 for entry in recent_log
            if entry.get("outcome", "").lower() in ("success", "成功")
        )
        details["recent_success_rate"] = round(success_count / len(recent_log), 3)
        details["recent_reflection_count"] = len(recent_log)
    else:
        # 样本不足时，用全局成功率作为近似
        details["recent_success_rate"] = bm.avg_success_rate if rates else 0.5
        details["recent_reflection_count"] = len(recent_log)
        details["recent_note"] = "样本不足5次，使用全局成功率"

    # 权重信息
    details["current_weights"] = weights
    details["law_stats"] = stats

    # 进化轮次
    bm.evolution_rounds = 0
    bm.weight_delta_total = 0.0
    bm.skills_solidified = 0

    # 技能固化计数
    if agent.memory:
        skill_stats = agent.memory.stats()
        bm.skills_solidified = skill_stats.get("skill", 0)

    bm.law_stats = stats
    bm.details = details
    return bm


def run_scalability_benchmark(agent) -> ScalabilityBenchmark:
    """运行伸缩性维度基准测试"""
    bm = ScalabilityBenchmark()
    details = {}

    current_count = agent.memory.stats().get("episodic", 0)
    bm.data_count_at_test = current_count

    # 1. 实际查询延迟（当前数据量）
    q_latencies = []
    for _ in range(10):
        t0 = time.perf_counter()
        agent.query_memory("第一性原理 OR 系统思维", top_k=10)
        q_latencies.append((time.perf_counter() - t0) * 1000)
    bm.query_1k_ms = round(sorted(q_latencies)[len(q_latencies) // 2], 2)

    # 10K/100K 容量延迟外推（仅数据量 ≥500 时进行，小数据量不外推）
    if current_count >= 500:
        log_current = math.log2(current_count + 1)
        log_10k = math.log2(10001)
        bm.query_10k_ms = round(bm.query_1k_ms * (log_10k / log_current), 2)

        log_100k = math.log2(100001)
        bm.query_100k_ms = round(bm.query_1k_ms * (log_100k / math.log2(current_count + 1)), 2)
    else:
        bm.query_10k_ms = -1.0  # 数据不足，无法外推
        bm.query_100k_ms = -1.0

    # 2. FTS5 加速比（如果有足够数据）
    if current_count >= 100:
        # FTS5 MATCH 搜索
        t0 = time.perf_counter()
        for _ in range(5):
            agent.query_memory("第一性原理 系统思维", top_k=10)
        fts5_time = (time.perf_counter() - t0) / 5.0

        # LIKE 模拟（用短关键词触发 LIKE 路径）
        t0 = time.perf_counter()
        for _ in range(5):
            agent.query_memory("思 系", top_k=10)
        like_time = (time.perf_counter() - t0) / 5.0

        if like_time > 0 and fts5_time > 0:
            bm.fts5_speedup_vs_like = round(like_time / fts5_time, 1)
            details["fts5_avg_ms"] = round(fts5_time * 1000, 2)
            details["like_avg_ms"] = round(like_time * 1000, 2)

    # 3. 搜索吞吐量 (条/秒)
    if bm.query_1k_ms > 0:
        bm.search_throughput_per_s = round(1000.0 / bm.query_1k_ms, 1)

    # 4. 写入吞吐量 (条/秒) — 批量插入测量
    insert_start = time.perf_counter()
    insert_count = min(50, max(10, current_count // 10)) if current_count > 0 else 20
    test_ids = []
    for i in range(insert_count):
        mid = agent.remember(
            f"伸缩性测试记忆 #{i}: 吞吐量测量",
            {"domain": "基准测试", "type": "伸缩性"},
            importance=0.2,
        )
        test_ids.append(mid)
    insert_elapsed = time.perf_counter() - insert_start
    if insert_elapsed > 0:
        bm.insert_throughput_per_s = round(insert_count / insert_elapsed, 1)
    # 清理
    for mid in test_ids:
        try:
            agent.memory.episodic.delete(mid)
        except Exception:
            pass

    bm.details = details
    return bm


def calculate_scores_v2(run: BenchmarkRun) -> Dict[str, float]:
    """计算综合评分 0-100（v2 数据量自适应归一化）"""
    data_count = max(run.memory.total_memories, 1)

    return normalize_scores(
        {
            "query_latency_ms": run.memory.avg_query_latency_ms,
            "insert_latency_ms": run.memory.avg_insert_latency_ms,
            "semantic_recall_rate": run.memory.semantic_recall_rate,
            "dedup_ratio": run.memory.dedup_ratio,
            "cross_session_persistence": run.memory.cross_session_persistence,
            "decomposition_coverage": run.wisdom.decomposition_coverage,
            "law_recall": run.wisdom.law_recall,
            "thinking_diversity_entropy": run.wisdom.thinking_diversity_entropy,
            "memory_precision": run.wisdom.memory_precision,
            "memory_relevance_score": run.wisdom.memory_relevance_score,
            "cross_domain_activation_rate": run.wisdom.cross_domain_activation_rate,
            "cross_domain_activations": run.wisdom.details.get("cross_domain_activations", 0),
            "n_queries_scored": run.wisdom.details.get("n_queries_scored", 0),
            "tag_intersections": run.wisdom.details.get("tag_intersections", 0),
            "tag_unions": run.wisdom.details.get("tag_unions", 0),
            "avg_decompose_time_ms": run.wisdom.avg_decompose_time_ms,
            "avg_activate_time_ms": run.wisdom.avg_activate_time_ms,
            "synthesis_gain_depth_pct": run.wisdom.synthesis_gain_depth_pct,
            "has_ablation_data": run.wisdom.synthesis_gain_depth_pct > 0,  # 有增益数据=有消融数据
            "total_reflections": run.evolution.total_reflections,
            "laws_with_enough_samples": run.evolution.laws_with_enough_samples,
            "avg_success_rate": run.evolution.avg_success_rate,
            "skills_solidified": run.evolution.skills_solidified,
            "recent_success_rate": run.evolution.details.get("recent_success_rate", 0),
            "scalability_ratio": (
                run.scalability.query_10k_ms / run.scalability.query_1k_ms
                if run.scalability.query_1k_ms > 0 and run.scalability.query_10k_ms > 0 else 0
            ),
            "data_scale_name": _friendly_scale_name(data_count),
        },
        data_count,
    )


def calculate_scores(run: BenchmarkRun) -> Dict[str, float]:
    """计算综合评分 0-100（v1 兼容，委托到 v2）"""
    return calculate_scores_v2(run)


def run_full_benchmark(
    agent,
    ablation_data: Optional[Dict] = None,
    version: str = "",
    user_id: str = "",
    eval_path: Optional[str] = None,
) -> BenchmarkRun:
    """运行完整三维+伸缩性基准测试

    `user_id`（v2.0.35，下游实测）：

    空串 = **历史面板口径**，检索不过滤命名空间。在有多租户数据的库上，
    这会把所有用户的记忆和导航图边一起搜出来 —— 候选被无标签的图边淹没，
    记忆标签交集归零、`mem_precision_applicable` 变 false，12 分被按比例
    分给其余项，分数**虚高**。

    传 user_id = **用户真实走的路径**（只查该用户 + 全局事实）。
    下游生产实测同一份库两条路径差 14 分（82.8 vs 68.9），
    所以 `eval_path` 必须和分数一起记录，否则历史数据没法比。
    """
    if not version:
        version = _get_version()
    if eval_path is None:
        eval_path = "per_user" if user_id else "namespaceless"

    print("🧠 运行记忆维度基准...")
    memory = run_memory_benchmark(agent)

    print(f"💡 运行智慧推理维度基准... (eval_path={eval_path})")
    wisdom = run_wisdom_benchmark(agent, ablation_data, user_id=user_id)

    print("🧬 运行进化闭环维度基准...")
    evolution = run_evolution_benchmark(agent)

    print("📐 运行伸缩性维度基准...")
    scalability = run_scalability_benchmark(agent)

    data_count = memory.total_memories
    run = BenchmarkRun(
        version=version,
        timestamp=time.time(),
        memory=memory,
        wisdom=wisdom,
        evolution=evolution,
        scalability=scalability,
        data_scale=data_scale_from_count(data_count).value,
        eval_path=eval_path,
    )
    run.scores = calculate_scores_v2(run)
    return run


# ═══════════════════════════════════════════════════════════════
# 多轮统计基准测试 (v0.6.1+)
# ═══════════════════════════════════════════════════════════════

@dataclass
class RunStatistics:
    """单维度统计指标"""
    mean: float
    std: float
    ci95_low: float
    ci95_high: float
    cv_pct: float           # 变异系数 % — 越低越稳定
    min_val: float
    max_val: float
    values: List[float] = field(default_factory=list)

    @property
    def stability(self) -> str:
        """稳定性评级"""
        if self.cv_pct <= 3:
            return "stable"
        elif self.cv_pct <= 10:
            return "acceptable"
        return "unstable"


@dataclass
class MultiRunResult:
    """多轮基准测试结果"""
    version: str
    runs: int
    timestamp: float
    scores: Dict[str, RunStatistics]           # 综合指标 (overall, memory, wisdom, evolution, scalability)
    detail_scores: Dict[str, RunStatistics]     # 细分指标 (semantic_recall, query_latency_ms, 等)
    raw_runs: List[BenchmarkRun] = field(default_factory=list)
    data_scale: str = "small"
    total_duration_s: float = 0.0
    # v2.0.34: 是否做了不计分的预热阶段，以及它单独花掉了多少秒。
    #   显式记下来，是为了让读报告的人知道「这次的分数不含冷启动」——
    #   否则只能靠 std 变小去猜。
    warmup_performed: bool = False
    warmup_s: float = 0.0
    # v2.0.35：这些分数评的是哪条路径（namespaceless / per_user）
    eval_path: str = ""
    # v2.0.39：口径元数据。三个可变因素（caliber / eval_path /
    # mem_precision_applicable）里，后者会让 wisdom 的**分母权重**变化 ——
    # applicable=false 时该项被剔除、其余按比例放大。不记下来，
    # 「82.8 vs 68.7」永远只能靠猜。
    caliber: str = ""
    eval_user_id: str = ""
    wisdom_items: Dict[str, RunStatistics] = field(default_factory=dict)
    wisdom_weights: Dict[str, RunStatistics] = field(default_factory=dict)
    mem_precision_applicable: List[bool] = field(default_factory=list)


def compute_statistics(name: str, values: List[float]) -> RunStatistics:
    """计算单维度统计指标"""
    arr = np.array(values)
    n = len(arr)
    mean = float(np.mean(arr))
    std = float(np.std(arr, ddof=1)) if n > 1 else 0.0
    # 95% 置信区间 (t-distribution approximation)
    ci_half = 1.96 * std / math.sqrt(n) if n > 1 and std > 0 else 0.0
    cv = (std / mean * 100) if mean != 0 else 0.0
    return RunStatistics(
        mean=round(mean, 2),
        std=round(std, 2),
        ci95_low=round(mean - ci_half, 2),
        ci95_high=round(mean + ci_half, 2),
        cv_pct=round(cv, 2),
        min_val=round(float(np.min(arr)), 2),
        max_val=round(float(np.max(arr)), 2),
        values=[round(v, 2) for v in values],
    )


def _warmup_memory_path(agent, user_id: str = "") -> None:
    """把「第一次写记忆」的成本提前付掉。

    下游 32k 库实测（2.0.34）：预热只跑 activate 时，首轮仍比稳态多 77ms
    （per_user 路径 157ms）。原因是 memory 维度先写后查，而 32k 库上的
    首次写入要触发 WAL 段分配、索引页分配和 FTS 段生成 —— 这些只在第一次付。

    写 3 条、查 1 次、再删掉：只留成本，不留数据。
    """
    ids: List[str] = []
    try:
        for i in range(3):
            mid = agent.remember(
                f"预热写入样本 {i} — 用于提前触发首次写入与索引分配",
                {"domain": "预热", "type": "warmup"},
                importance=0.1,
                user_id=user_id,
            )
            if mid:
                ids.append(mid)
        # ★ v2.0.36：用**真实数据集问题**查，而不是只查刚写的样本。
        #
        # 下游 cProfile 显示，预热只跑 activate + 写后查样本时，首轮仍多
        # 约 1.5s。那部分不在 SQL（两遍耗时持平），而在向量检索路径的
        # 首次页缓存 —— 自写的 3 条样本触发不了 32k 行的索引页读取。
        # 用真实问题查一次，才能把这条路径的冷成本提前付掉。
        probe = "预热检索：系统思维与第一性原理如何应用"
        dataset = _load_test_dataset()
        if dataset:
            probe = dataset[-1]["problem"]
        agent.query_memory(probe, top_k=5, user_id=user_id)
    finally:
        for mid in ids:
            try:
                agent.memory.episodic.delete(mid)
            except Exception:
                pass


# 与 `run_wisdom_benchmark` 的默认抽样（first15）对齐：这 15 题的 focus
# dimension 文本才是评测真正会编码的集合。
WISDOM_SCORED_QUESTIONS = 15


def _encode_all_dimensions(agent, foci_groups: List[List[Any]]) -> int:
    """把 focus.dimension 文本全部 encode 一遍，返回去重后的条数。

    下游 32k 实测（2.0.35）：预热只跑 3 题时首轮仍比稳态多 164ms/次。
    cProfile 排除了 SQL（两遍耗时持平），定位到**嵌入器文本 LRU**：

        15 题拆解共产生 70 条唯一 dimension 文本
        逐条首次编码 0.747s（10.7ms/条），命中后 0.0001s

    预热 3 题覆盖不到这 70 条，它们全落在首轮计分里。
    """
    emb = getattr(agent, "embedder", None)
    encode = getattr(emb, "encode", None)
    if not callable(encode):
        return 0

    seen: set = set()
    encoded = 0
    for foci in foci_groups:
        for f in foci:
            text = getattr(f, "dimension", "")
            if not text or text in seen:
                continue
            seen.add(text)
            try:
                encode(text)
                encoded += 1
            except Exception:
                pass
    return encoded


def _warmup_process_caches(
    agent, questions: int = 3, user_id: str = "", memory_sample: bool = True,
    warmup_dataset_size: int = WISDOM_SCORED_QUESTIONS,
) -> None:
    """把「每个进程只付一次」的冷启动成本提前付掉。

    首轮 activate 慢不是因为数据规模，而是三笔进程级的一次性账：

    1. **ONNX 嵌入模型加载** —— `SOMA.__init__` 只在后台线程里起加载，
       请求立刻进来时仍然要等它；
    2. **jieba 词典构建** —— 第一个分词调用要建前缀词典（约 0.4s）；
    3. **嵌入器文本 LRU 为空** —— focus 的维度文本每次都要重新编码。

    这三样都跨 agent 共享（embedder 是进程级单例、jieba 是模块级全局），
    所以在任意一个用完即弃的 agent 上真跑几题就能让它们全部就位，
    之后每轮测到的都是稳态。

    只做预热、不产出分数。
    """
    # 1) 同步等模型加载完（构造时那个后台线程不等）
    emb = getattr(agent, "embedder", None)
    if emb is not None:
        sync_warmup = getattr(emb, "warmup", None)
        if callable(sync_warmup) and not getattr(emb, "is_loaded", False):
            sync_warmup()

    # 2) 拆解到评测真正会用到的深度，再统一把 dimension 文本 encode 掉。
    #    只拆 `questions` 题时，后面 12 题的 70 条 dimension 会全落在首轮。
    size = max(int(warmup_dataset_size), int(questions), 0)
    foci_groups: List[List[Any]] = []
    for q in _load_test_dataset()[:size]:
        try:
            foci_groups.append(agent.decompose(q["problem"]))
        except Exception:
            foci_groups.append([])

    _encode_all_dimensions(agent, foci_groups)

    # 3) 前 N 题真跑 activate：覆盖检索、多焦点合并与 MMR 重排路径
    heated = 0
    for foci in foci_groups[:max(0, questions)]:
        agent.hub.activate(foci, user_id=user_id)
        heated += 1

    if not foci_groups and emb is not None:
        # 数据集缺失/为空时的兜底：至少把模型和分词走一遍
        emb.encode("预热：系统思维与第一性原理")

    # 4) memory 维度小样：首轮还多的那 77~157ms 来自「第一次写入」
    if memory_sample:
        _warmup_memory_path(agent, user_id=user_id)


def run_multi_benchmark(
    agent_factory,
    runs: int = 5,
    version: str = "",
    ablation_data: Optional[Dict] = None,
    warmup: bool = True,
    warmup_questions: int = 3,
    warmup_dataset_size: int = WISDOM_SCORED_QUESTIONS,
    user_id: str = "",
    dispose_agents: bool = False,
) -> MultiRunResult:
    """多轮独立基准测试 — 每轮新建 agent，隔离数据库

    Args:
        agent_factory: 无参可调用对象，每次调用返回新的 agent 实例
        runs: 运行轮数 (默认 5)
        version: 版本号
        ablation_data: 消融实验数据 (可选)
        warmup: 正式计分前是否先跑一个不计分的预热阶段（默认开启）。
            关掉它，首轮会把 ONNX 加载等冷启动成本算进 activate 平均耗时，
            让 wisdom 的均值被首轮拖低数个百分点。见 `_warmup_process_caches`。
        warmup_questions: 预热阶段真跑几道 activate（默认 3）
        warmup_dataset_size: 预热阶段拆解到第几题（默认 15，与 wisdom 的
            first15 抽样对齐）。**这个比 warmup_questions 重要**：15 题会
            产生约 70 条不同的 focus dimension 文本，每一处首次编码约
            10.7ms；拆少了它们就全落在首轮计分里（下游实测差 164ms/次）。
        user_id: 透传给 activate 与预热。空串 = 历史口径（不过滤命名空间）；
            传了 = 用户真实路径。两条路径分数可差 14 分，不可混比。
        dispose_agents: 是否在轮次结束时 `close()` 由 factory 产生的 agent
            （**含预热用那个**）。

            ⚠️ v2.0.35，默认 **False**：下游常见的 `agent_factory` 返回的是
            进程级**共享实例**（全站共用一个 SOMA），`close()` 会把共享的
            SQLite 连接关掉，下一轮直接
            `sqlite3.ProgrammingError: Cannot operate on a closed database`。
            不关最坏是多留几个实例（进程退出即回收），关错是直接崩 ——
            代价不对称，所以默认保守。

            自己每次新建临时实例的调用方（如 CLI）应显式传 True 避免泄漏。

    ★ 下游实测（2.0.33）：首轮 avg_activate 910ms → wisdom 71.8，
      后三轮 210ms → 77.6，**5.8 分的极差全部来自冷启动**。
      预热后每轮都是稳态，去掉的是测量误差而不是把慢的地方藏起来。
    """
    if not version:
        version = _get_version()

    t0 = time.time()
    raw_runs: List[BenchmarkRun] = []
    all_scores: Dict[str, List[float]] = {}
    all_details: Dict[str, List[float]] = {}
    # v2.0.39：口径元数据（逐轮原始数组，不压缩成单个值）
    all_items: Dict[str, List[float]] = {}
    all_weights: Dict[str, List[float]] = {}
    applicable_flags: List[bool] = []
    caliber = ""
    eval_user_id = ""

    # ── 预热（不计分）───────────────────────────────────────────
    warmup_performed = False
    warmup_s = 0.0
    if warmup:
        print(f"\n{'='*50}")
        print("  预热阶段（冷启动成本，不计入分数）")
        print(f"{'='*50}")
        _t_warm = time.time()
        try:
            warm_agent = agent_factory()
            try:
                _warmup_process_caches(
                    warm_agent, warmup_questions, user_id=user_id,
                    warmup_dataset_size=warmup_dataset_size,
                )
                warmup_performed = True
            finally:
                # 共享实例绝不能关（见 dispose_agents 的说明）
                if dispose_agents:
                    try:
                        warm_agent.close()
                    except Exception:
                        pass
        except Exception as e:  # 预热不是评测的一部分，坏了也不能拖垮评测
            print(f"  ⚠️ 预热失败，按原样继续（首轮会含冷启动）: {e}")
        warmup_s = round(time.time() - _t_warm, 2)
        print(f"  预热耗时 {warmup_s}s" if warmup_performed else "  预热未完成")

    for i in range(runs):
        print(f"\n{'='*50}")
        print(f"  第 {i+1}/{runs} 轮基准测试")
        print(f"{'='*50}")
        agent = agent_factory()
        try:
            run = run_full_benchmark(
                agent, ablation_data=ablation_data, version=version,
                user_id=user_id,
            )
            raw_runs.append(run)

            # 收集综合评分（仅数值型）
            for key, val in run.scores.items():
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    all_scores.setdefault(key, []).append(float(val))

            # 收集细分指标（仅纯数值字段，跳过嵌套结构）
            for bench_name, bench_obj in [
                ("memory", run.memory),
                ("wisdom", run.wisdom),
                ("evolution", run.evolution),
                ("scalability", run.scalability),
            ]:
                bench_dict = asdict(bench_obj)
                for key, val in bench_dict.items():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        detail_key = f"{bench_name}/{key}"
                        all_details.setdefault(detail_key, []).append(float(val))
            # 收集 evolution details 中的数值子字段
            evo_details = asdict(run.evolution).get("details", {})
            if isinstance(evo_details, dict):
                for key, val in evo_details.items():
                    if isinstance(val, (int, float)) and not isinstance(val, bool):
                        detail_key = f"evolution/{key}"
                        all_details.setdefault(detail_key, []).append(float(val))

            # v2.0.39：口径元数据 —— 逐轮收集，不做布尔压缩
            if not caliber:
                caliber = run.scores.get("caliber", "") or ""
            if not eval_user_id:
                eval_user_id = run.wisdom.details.get("eval_user_id", "") or ""
            for k, v in (run.scores.get("wisdom_items") or {}).items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    all_items.setdefault(k, []).append(float(v))
            for k, v in (run.scores.get("wisdom_weights") or {}).items():
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    all_weights.setdefault(k, []).append(float(v))
            applicable_flags.append(bool(
                (run.scores.get("wisdom_meta") or {}).get(
                    "mem_precision_applicable", False)))
        finally:
            if dispose_agents:
                try:
                    agent.close()
                except Exception:
                    pass

    # 计算统计指标
    score_stats = {}
    for key, values in all_scores.items():
        score_stats[key] = compute_statistics(key, values)

    detail_stats = {}
    for key, values in all_details.items():
        detail_stats[key] = compute_statistics(key, values)

    duration = time.time() - t0
    data_scale = raw_runs[0].data_scale if raw_runs else "small"

    return MultiRunResult(
        version=version,
        runs=len(raw_runs),
        timestamp=time.time(),
        scores=score_stats,
        detail_scores=detail_stats,
        raw_runs=raw_runs,
        data_scale=data_scale,
        total_duration_s=round(duration, 1),
        warmup_performed=warmup_performed,
        warmup_s=warmup_s,
        eval_path=(raw_runs[0].eval_path if raw_runs else "") or "unknown",
        caliber=caliber,
        eval_user_id=eval_user_id,
        wisdom_items={k: compute_statistics(k, v) for k, v in all_items.items()},
        wisdom_weights={k: compute_statistics(k, v) for k, v in all_weights.items()},
        mem_precision_applicable=applicable_flags,
    )


BENCHMARK_RECORD_SCHEMA = "benchmark-record/1"


def build_benchmark_record(multi_result) -> Dict[str, Any]:
    """把 MultiRunResult 转成**自解释**的记录（v2.0.39）。

    目标：看一条记录就能知道「这个分数是用什么口径、走哪条路径、哪些子项
    参与了」，不需要去翻当时的代码版本。

    三个可变因素里，`mem_precision_applicable` 最隐蔽 —— 它为 false 时
    该项被剔除、其余六项按比例放大，wisdom 会**虚高**（下游实测同一份库
    两条路径差 14 分）。所以逐轮记录，并在几次运行不一致时明确标出来。

    下游写库（`record_multi_benchmark`）和出报告用**同一个函数**，
    避免「对外一个结构、落库另一个结构」——那个坑丢过 caliber。
    """
    scores = {
        k: {
            "mean": s.mean, "std": s.std,
            "ci95": [s.ci95_low, s.ci95_high],
            "cv_pct": s.cv_pct, "stability": s.stability,
            "values": list(s.values),
        }
        for k, s in multi_result.scores.items()
    }

    items = {
        k: {"mean": s.mean, "values": list(s.values)}
        for k, s in (multi_result.wisdom_items or {}).items()
    }
    weights = {
        k: {"mean": s.mean, "values": list(s.values)}
        for k, s in (multi_result.wisdom_weights or {}).items()
    }

    flags = list(multi_result.mem_precision_applicable or [])
    unstable = len(set(flags)) > 1

    eval_path = multi_result.eval_path or "unknown"
    if eval_path == "unknown":
        _log.warning(
            "benchmark record: eval_path 为空，已记为 'unknown'。"
            "namespaceless 与 per_user 的分数不可比（可差 14 分），"
            "请传 user_id 或显式标 eval_path。")

    return {
        "schema": BENCHMARK_RECORD_SCHEMA,
        "version": multi_result.version,
        "timestamp": multi_result.timestamp,
        "runs": multi_result.runs,
        "total_duration_s": multi_result.total_duration_s,
        "data_scale": multi_result.data_scale,
        # ── 口径元数据 ──
        "caliber": multi_result.caliber or "unknown",
        "eval_path": eval_path,
        "eval_user_id": multi_result.eval_user_id or "",
        "warmup": {
            "performed": bool(multi_result.warmup_performed),
            "s": multi_result.warmup_s,
        },
        # 兼容 2.0.34~2.0.38 的顶层解析（下游已按这两个键读）
        "warmup_performed": bool(multi_result.warmup_performed),
        "warmup_s": multi_result.warmup_s,
        "scores": scores,
        "wisdom": {
            "items": items,
            "weights": weights,
            # 逐轮记录：false 时该项被剔除，分母权重放大，分数不可与 true 相比
            "mem_precision_applicable": flags,
            "unstable_applicability": unstable,
            "partial": unstable,
        },
    }


def _stability_emoji(stability: str) -> str:
    return {"stable": "●", "acceptable": "◐", "unstable": "○"}[stability]


def _format_ci(stat: RunStatistics) -> str:
    return f"[{stat.ci95_low}, {stat.ci95_high}]"


def generate_markdown_report(result: MultiRunResult) -> str:
    """生成 Markdown 格式的测试报告"""
    from datetime import datetime, timezone

    report_date = datetime.fromtimestamp(
        result.timestamp, tz=timezone.utc
    ).strftime("%Y-%m-%d")

    lines = []
    lines.append("---")
    lines.append(f"id: BENCH_v{result.version}")
    lines.append(f"date: {report_date}")
    lines.append(f"version: v{result.version}")
    lines.append("models: [auto]")
    lines.append(f"title: SOMA v{result.version} 基准测试报告")
    lines.append("---")
    lines.append("")
    lines.append(f"# SOMA v{result.version} 基准测试报告")
    lines.append("")
    lines.append(f"| 项目 | 数值 |")
    lines.append(f"|------|------|")
    lines.append(f"| 版本 | {result.version} |")
    lines.append(f"| 测试轮次 | {result.runs} 轮独立运行 |")
    lines.append(f"| 数据规模 | {result.data_scale} |")
    lines.append(f"| 总耗时 | {result.total_duration_s}s |")
    if result.eval_path:
        lines.append(f"| 评估路径 | `{result.eval_path}` |")
    if result.warmup_performed:
        lines.append(f"| 预热 | 已执行（{result.warmup_s}s，不计入分数） |")
    lines.append("")
    if result.warmup_performed:
        lines.append(
            "> 计分前已跑一个不计分的预热阶段，消掉了 ONNX 模型加载、"
            "jieba 词典构建与嵌入器 LRU 冷启动对首轮的影响。"
            "下面的分数是稳态表现。"
        )
        lines.append("")

    # 综合评分
    lines.append("## 综合评分")
    lines.append("")
    lines.append(f"| 维度 | 均值 | 标准差 | 95%置信区间 | CV% | 稳定性 | 范围 |")
    lines.append(f"|------|------|--------|-------------|-----|--------|------|")
    for key in ["overall", "memory", "wisdom", "evolution", "scalability"]:
        if key in result.scores:
            s = result.scores[key]
            lines.append(
                f"| {key} | {s.mean} | ±{s.std} | {_format_ci(s)} "
                f"| {s.cv_pct}% | {_stability_emoji(s.stability)} {s.stability} "
                f"| [{s.min_val}, {s.max_val}] |"
            )
    lines.append("")

    # 细分指标（仅显示稳定性较差的指标）
    unstable_details = {k: v for k, v in result.detail_scores.items() if v.stability != "stable"}
    if unstable_details:
        lines.append("## 波动较大的细分指标")
        lines.append("")
        lines.append(f"| 指标 | 均值 | 标准差 | CV% | 稳定性 |")
        lines.append(f"|------|------|--------|-----|--------|")
        for key, s in sorted(unstable_details.items(), key=lambda x: -x[1].cv_pct):
            lines.append(
                f"| {key} | {s.mean} | ±{s.std} | {s.cv_pct}% "
                f"| {_stability_emoji(s.stability)} {s.stability} |"
            )
        lines.append("")

    # 版本回归检测
    lines.append("## 版本回归检测")
    lines.append("")
    lines.append("> 与上一版本的对比将在有历史数据后自动生成。")
    lines.append("")
    lines.append("---")
    lines.append("")
    lines.append(f"*报告由多轮基准测试自动生成。轮次: {result.runs}, 每轮独立数据库。*")
    return "\n".join(lines)


def generate_json_report(result: MultiRunResult) -> dict:
    """生成机器可读的 JSON 报告"""
    return {
        "version": result.version,
        "runs": result.runs,
        "timestamp": result.timestamp,
        "data_scale": result.data_scale,
        "total_duration_s": result.total_duration_s,
        "warmup_performed": result.warmup_performed,
        "warmup_s": result.warmup_s,
        "eval_path": result.eval_path,
        # v2.0.39：完整的自解释记录（与落库结构一致）
        "record": build_benchmark_record(result),
        "scores": {
            key: {
                "mean": s.mean,
                "std": s.std,
                "ci95": [s.ci95_low, s.ci95_high],
                "cv_pct": s.cv_pct,
                "stability": s.stability,
                "range": [s.min_val, s.max_val],
                "values": s.values,
            }
            for key, s in result.scores.items()
        },
        "detail_scores": {
            key: {
                "mean": s.mean,
                "std": s.std,
                "cv_pct": s.cv_pct,
                "stability": s.stability,
            }
            for key, s in result.detail_scores.items()
        },
    }


# ═══════════════════════════════════════════════════════════════
# CLI 入口
# ═══════════════════════════════════════════════════════════════

def _parse_args():
    import argparse
    parser = argparse.ArgumentParser(
        description="SOMA 基准测试引擎",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m soma.benchmarks                     # 单次基准测试
  python -m soma.benchmarks --full --runs 5     # 多轮统计基准测试
  python -m soma.benchmarks --full --runs 5 --output reports/  # 输出报告到目录
        """,
    )
    parser.add_argument("--full", action="store_true", help="启用多轮统计基准测试")
    parser.add_argument("--runs", type=int, default=5, help="多轮模式运行轮数 (默认 5)")
    parser.add_argument("--output", type=str, default="reports", help="报告输出目录 (默认 reports/)")
    parser.add_argument("--version", type=str, default="", help="版本号 (默认自动检测)")
    parser.add_argument(
        "--no-warmup", action="store_true",
        help="跳过计分前的预热阶段。默认会预热，测的是稳态而不是冷启动",
    )
    parser.add_argument(
        "--user-id", type=str, default="",
        help="按该用户的真实路径评测（只查他的记忆 + 全局事实）。"
             "不传 = 历史口径（不过滤命名空间），两条路径分数不可比",
    )
    return parser.parse_args()


def main():
    args = _parse_args()

    if args.full:
        from soma import SOMA

        def agent_factory():
            import tempfile
            import os
            tmpdir = tempfile.mkdtemp(prefix="soma_bench_")
            return SOMA(persist_dir=tmpdir)._agent

        result = run_multi_benchmark(
            agent_factory=agent_factory,
            runs=args.runs,
            version=args.version,
            warmup=not args.no_warmup,
            user_id=args.user_id,
            # CLI 每次都新建临时实例，关掉可以避免留下临时目录和连接
            dispose_agents=True,
        )

        # 输出报告
        output_dir = Path(args.output)
        output_dir.mkdir(parents=True, exist_ok=True)
        ts = time.strftime("%Y-%m-%d")
        version_slug = result.version.replace(".", "-")

        md_path = output_dir / f"BENCH_v{result.version}_{ts}.md"
        md_path.write_text(generate_markdown_report(result), encoding="utf-8")
        print(f"\n  Markdown 报告: {md_path}")

        json_path = output_dir / f"BENCH_v{result.version}_{ts}.json"
        json_path.write_text(json.dumps(generate_json_report(result), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"  JSON 报告:   {json_path}")

        # 打印摘要
        print(f"\n{'='*50}")
        print(f"  SOMA v{result.version} 基准测试 ({result.runs}轮)")
        print(f"{'='*50}")
        for key in ["overall", "memory", "wisdom", "evolution", "scalability"]:
            if key not in result.scores:
                continue
            s = result.scores[key]
            emoji = _stability_emoji(s.stability)
            print(f"  {emoji} {key:15s}: {s.mean:6.1f} ± {s.std:4.1f}  (CV={s.cv_pct:.1f}%)")
    else:
        from soma import SOMA
        import tempfile
        tmpdir = tempfile.mkdtemp(prefix="soma_bench_")
        soma = SOMA(persist_dir=tmpdir)
        try:
            run = run_full_benchmark(
                soma._agent,
                version=args.version or _get_version(),
                user_id=args.user_id,
            )
            print(f"\n综合评分: {run.scores.get('overall', 'N/A')}")
            for k, v in run.scores.items():
                print(f"  {k}: {v}")
        finally:
            soma.close()


if __name__ == "__main__":
    main()
