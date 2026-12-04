"""v2.0.41: 拆解置信度与「框架覆盖不足」标记。

## 为什么

`decompose` 有四条路径，可靠程度差异极大：

    阶段1   关键词直接命中          → 真的匹配
    阶段1.5 匹配过少时注入探索视角    → 部分猜测
    阶段3a  语义相近兜底            → 关键词没中
    阶段3b  加权随机兜底            → **完全没匹配，硬套一条**

第 4 条就是「蔽于一曲」：问题明明不在任何规律的覆盖范围内，系统仍然
给出一条视角，而调用方和用户都看不出来。

这一版不加任何新规律，只把「我在硬套」显式说出来。

## 注入自证

  · 所有路径都返回高置信度      → TestLowConfidence 红
  · 算术/事实题不做惩罚          → TestProblemShape 红
  · decompose 改返回元组         → TestBackwardCompat 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA


@pytest.fixture(scope="module")
def soma(tmp_path_factory):
    # 关掉向量检索：让无匹配的问题稳定走 3b（random_fallback），
    # 不受 embedder 是否加载影响
    d = tmp_path_factory.mktemp("conf")
    s = SOMA(llm="mock", persist_dir=str(d), use_vector_search=False)
    yield s
    s.close()


class TestStrongTriggers:
    def test_multiple_triggers_high_confidence(self, soma):
        """命中 ≥2 条规律 —— 这是真的匹配，应当高置信。"""
        _, meta = soma._agent.decompose_with_meta("系统的矛盾和演化趋势")

        assert meta["source"] == "direct"
        assert meta["confidence"] >= 0.85, meta
        assert meta["insufficient"] is False
        assert len(meta["triggered_laws"]) >= 2

    def test_single_trigger_is_exploratory(self, soma):
        """★ 只命中 1 条时会触发阶段 1.5 的探索注入 —— 覆盖窄，不该当高置信。

        这是有意的：单条规律覆盖不足，系统会额外补一条探索视角，
        但那条是猜的，所以整体置信度落到 exploratory 档（0.55）。
        """
        _, meta = soma._agent.decompose_with_meta("什么是第一性原理")

        assert meta["source"] == "exploratory", meta
        assert 0.5 <= meta["confidence"] < 0.7, meta
        assert len(meta["triggered_laws"]) == 1
        assert len(meta["injected_laws"]) >= 1, "探索注入没有被记录"


class TestLowConfidence:
    def test_no_trigger_is_flagged(self, soma):
        """★ 完全没命中 —— 必须显式标记，而不是假装正常。"""
        _, meta = soma._agent.decompose_with_meta("今天天气怎么样")

        assert meta["source"] == "random_fallback", meta
        assert meta["confidence"] <= 0.3, meta
        assert meta["insufficient"] is True
        assert meta["triggered_laws"] == []
        assert "兜底" in meta["note"]

    def test_empty_triggers_still_returns_foci(self, soma):
        """低置信也要给结果 —— 只是要标清楚它不可靠。"""
        foci, meta = soma._agent.decompose_with_meta("今天天气怎么样")

        assert len(foci) >= 1, "兜底路径依然要产出焦点"
        assert meta["insufficient"] is True


class TestProblemShape:
    def test_arithmetic_is_penalized(self, soma):
        """纯计算不该套思维框架。"""
        _, meta = soma._agent.decompose_with_meta("17 × 23 等于多少")

        assert meta["confidence"] < 0.2, meta
        assert meta["insufficient"] is True
        assert "计算" in meta["note"]

    def test_factual_question_is_penalized(self, soma):
        _, meta = soma._agent.decompose_with_meta("明天几点日出")

        assert meta["insufficient"] is True
        assert meta["confidence"] < 0.3, meta

    def test_short_question_is_penalized(self, soma):
        _, meta = soma._agent.decompose_with_meta("怎么办")

        assert meta["confidence"] < 0.3, meta


class TestMetaShape:
    def test_required_fields(self, soma):
        _, meta = soma._agent.decompose_with_meta("系统的矛盾和演化趋势")

        for key in ("confidence", "insufficient", "source", "triggered_laws",
                    "injected_laws", "coverage", "note"):
            assert key in meta, f"meta 缺字段 {key}"

        assert 0.0 <= meta["confidence"] <= 1.0
        assert meta["coverage"]["total"] == len(soma._agent.engine.laws)
        assert isinstance(meta["note"], str) and meta["note"]

    def test_confidence_is_reproducible(self, soma):
        """同一问题两次拆解置信度必须一致（问题哈希做种子）。"""
        a = soma._agent.decompose_with_meta("系统的矛盾和演化趋势")[1]
        b = soma._agent.decompose_with_meta("系统的矛盾和演化趋势")[1]
        assert a == b


class TestBackwardCompat:
    def test_decompose_still_returns_list(self, soma):
        """★ `decompose()` 的返回类型不能变 —— 下游按列表用。"""
        foci = soma._agent.decompose("系统的矛盾和演化趋势")
        assert isinstance(foci, list)
        assert foci and hasattr(foci[0], "law_id")

    def test_facade_returns_dict_with_foci(self, soma):
        out = soma.decompose_with_meta("系统的矛盾和演化趋势")
        assert "foci" in out and isinstance(out["foci"], list)
        assert "confidence" in out and "insufficient" in out
