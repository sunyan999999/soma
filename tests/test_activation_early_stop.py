"""v2.0.42: 知止不殆 —— 激活的收益-成本停止判据。

## 背景

「知足不辱，知止不殆，可以长久。」——《道德经》44 章

多焦点激活时每多查一个 focus 就多付一次检索成本（32k 库上单次
200~300ms）。当候选池已经饱和、且剩余焦点权重明显更低时，
继续查的边际收益趋近于零。

## 设计：三个条件**同时**满足才停

    1. index >= min_foci              至少处理过 min_foci 个
    2. candidates >= top_k * ratio    候选池已饱和
    3. weight < top_weight * ratio    当前焦点明显更轻

按权重降序处理，所以高权重焦点**一定先被查**，早停只跳尾部。

## 注入自证

  · 去掉第 1/2/3 任一条件       → TestThreeConditions 对应条红
  · 不按权重降序处理            → test_high_weight_always_processed 红
  · 早停改变返回结果            → test_early_stop_preserves_results 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.base import ActivatedMemory, Focus, MemoryUnit
from soma.hub import ActivationHub


# ── 替身 ──────────────────────────────────────────────────────

class DummyCore:
    """ActivationHub 只需要 memory_core._embedder 来构造冲突检测器。"""
    _embedder = None


class FakeRetriever:
    """按 law_id 返回预设的记忆 id；记录实际被查询的焦点顺序。"""

    def __init__(self, mapping):
        self.mapping = mapping
        self.calls = []

    def retrieve(self, focus, top_k=5, **kwargs):
        self.calls.append(focus.law_id)
        out = []
        for mid in self.mapping.get(focus.law_id, []):
            mem = MemoryUnit(
                id=mid, content=f"记忆 {mid}", memory_type="episodic",
                importance=0.8,
            )
            out.append(ActivatedMemory(
                memory=mem, activation_score=0.0,
                source="episodic", match_rationale="test",
            ))
        return out


class WeightScorer:
    """分数 = 焦点权重 × 0.8 —— 让高权重焦点稳定胜出。"""

    def compute_score(self, focus, am):
        return focus.weight * 0.8


class TopKRanker:
    """直接取前 k，不做 MMR —— 让判据只测早停本身。"""

    def rerank(self, pool, k, threshold, mmr_lambda=None):
        return [am for am in pool[:k] if am.activation_score >= threshold]


def _focus(law_id, weight):
    return Focus(law_id=law_id, dimension=f"dim:{law_id}",
                 keywords=[law_id], weight=weight, rationale="t")


def _hub(mapping, top_k=3, threshold=0.0, **kwargs):
    retriever = FakeRetriever(mapping)
    hub = ActivationHub(
        DummyCore(), top_k=top_k, threshold=threshold,
        retriever=retriever, scorer=WeightScorer(), ranker=TopKRanker(),
        **kwargs,
    )
    return hub, retriever


# ── 三个条件 ──────────────────────────────────────────────────

class TestThreeConditions:
    def test_disabled_never_stops(self):
        """early_stop=False → 全部处理。"""
        mapping = {f"f{i}": [f"m{i}"] for i in range(6)}
        hub, retr = _hub(mapping, top_k=1, early_stop=False,
                         saturation_ratio=0.1, weight_ratio=0.99)

        _, meta = hub.activate_with_meta(
            [_focus(f"f{i}", 0.9 - i * 0.1) for i in range(6)])

        assert meta["stopped_early"] is False
        assert meta["foci_processed"] == 6

    def test_insufficient_candidates_does_not_stop(self):
        """候选池没饱和 → 即使权重很低也不停（第 2 条不满足）。"""
        mapping = {"f0": ["m0"], "f1": [], "f2": []}
        hub, retr = _hub(mapping, top_k=10,   # 10×2=20 条才算饱和
                         saturation_ratio=2.0, weight_ratio=0.5)

        _, meta = hub.activate_with_meta(
            [_focus("f0", 1.0), _focus("f1", 0.1), _focus("f2", 0.1)])

        assert meta["stopped_early"] is False, meta
        assert meta["foci_processed"] == 3

    def test_equal_weight_does_not_stop(self):
        """权重不更低 → 不停（第 3 条不满足）。

        同权重的焦点可能带来不同维度的记忆，不能因为池子满了就跳过。
        """
        mapping = {"f0": ["a", "b", "c"], "f1": ["d"], "f2": ["e"]}
        hub, retr = _hub(mapping, top_k=1,   # 1×2=2 条即饱和
                         saturation_ratio=2.0, weight_ratio=0.5)

        _, meta = hub.activate_with_meta(
            [_focus("f0", 1.0), _focus("f1", 1.0), _focus("f2", 1.0)])

        assert meta["stopped_early"] is False, meta
        assert meta["foci_processed"] == 3

    def test_all_conditions_met_stops(self):
        """三条件同时满足 → 停，并如实报告。"""
        mapping = {"f0": ["a", "b", "c"], "f1": ["d"], "f2": ["e"]}
        hub, retr = _hub(mapping, top_k=1,   # 饱和线 = 2
                         saturation_ratio=2.0, weight_ratio=0.5)

        _, meta = hub.activate_with_meta(
            [_focus("f0", 1.0), _focus("f1", 0.1), _focus("f2", 0.1)])

        assert meta["stopped_early"] is True, meta
        assert meta["foci_processed"] == 1
        assert meta["foci_skipped"] == 2
        assert "边际收益递减" in meta["stop_reason"]


# ── 安全性 ────────────────────────────────────────────────────

class TestSafety:
    def test_high_weight_processed_first_then_stop(self):
        """★ 按权重降序处理 —— 高权重先查，低权重被早停跳过。

        ## 为什么这条测的是「顺序」而不是「正确性」

        正确性由权重条件保证：只要 `weight < top_weight × weight_ratio`
        不成立就不停，所以**任何焦点都不会因为位置靠后被误跳**。

        排序的意义是**效率**：高权重先进入候选池，更快达到饱和，
        早停才能生效。不排序时低权重先查，饱和来得晚，早停几乎不触发。

        实测（注入「不排序」）：判据变红 —— 不是因为高权重被跳过，
        而是因为低权重先被查询、饱和推迟、早停没发生。
        """
        mapping = {"high": ["a", "b", "c"], "low": ["d"]}
        hub, retr = _hub(mapping, top_k=1, saturation_ratio=2.0,
                         weight_ratio=0.5)

        # 故意把低权重传在前面
        _, meta = hub.activate_with_meta(
            [_focus("low", 0.1), _focus("high", 1.0)])

        assert retr.calls[0] == "high", (
            f"没有按权重降序处理，实际调用顺序：{retr.calls}")
        assert meta["stopped_early"] is True, (
            f"高权重先查后应该已饱和并早停：{meta}")
        assert "low" not in retr.calls, "低权重焦点应该在早停后被跳过"

    def test_early_stop_preserves_results(self):
        """★ 早停不能改变返回结果 —— 被跳过的焦点必须是冗余的。

        构造：低权重焦点返回的 id 已经被高权重焦点召回过了。
        早停开/关，返回的 top_k 必须完全一致。
        """
        mapping = {"f0": ["a", "b", "c", "d"], "f1": ["a", "b"], "f2": ["c"]}
        foci = [_focus("f0", 1.0), _focus("f1", 0.1), _focus("f2", 0.1)]

        hub_on, _ = _hub(mapping, top_k=2, saturation_ratio=2.0,
                         weight_ratio=0.5, early_stop=True)
        hub_off, _ = _hub(mapping, top_k=2, saturation_ratio=2.0,
                          weight_ratio=0.5, early_stop=False)

        on, meta_on = hub_on.activate_with_meta(list(foci))
        off, _ = hub_off.activate_with_meta(list(foci))

        assert meta_on["stopped_early"] is True
        assert [a.memory.id for a in on] == [a.memory.id for a in off], (
            "早停改变了返回结果 —— 被跳过的焦点不是冗余的")

    def test_unique_low_weight_not_lost_when_not_saturated(self):
        """候选没饱和时，低权重焦点的独特贡献不能被丢。"""
        mapping = {"f0": ["a"], "f1": ["unique"]}
        hub, _ = _hub(mapping, top_k=5, saturation_ratio=2.0,
                      weight_ratio=0.5)

        out, meta = hub.activate_with_meta(
            [_focus("f0", 1.0), _focus("f1", 0.1)])

        assert meta["stopped_early"] is False
        assert "unique" in [a.memory.id for a in out]


# ── 接口与 meta ───────────────────────────────────────────────

class TestInterface:
    def test_activate_still_returns_list(self):
        hub, _ = _hub({"f0": ["a"]}, top_k=1)
        out = hub.activate([_focus("f0", 1.0)])
        assert isinstance(out, list)

    def test_meta_fields(self):
        hub, _ = _hub({"f0": ["a", "b", "c"], "f1": ["d"]},
                      top_k=1, saturation_ratio=2.0, weight_ratio=0.5)

        _, meta = hub.activate_with_meta(
            [_focus("f0", 1.0), _focus("f1", 0.1)])

        for key in ("foci_total", "foci_processed", "foci_skipped",
                    "stopped_early", "stop_reason", "candidates",
                    "returned", "early_stop_enabled"):
            assert key in meta, f"meta 缺字段 {key}"

    def test_meta_recorded_on_last_activation(self):
        hub, _ = _hub({"f0": ["a"]}, top_k=1)
        hub.activate([_focus("f0", 1.0)])
        assert hub.last_activation_meta["foci_processed"] == 1
