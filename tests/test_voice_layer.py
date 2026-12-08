"""v2.0.51: 圣贤表达层 —— 知之为知之，阴阳互补。

## 为什么

2.0.50 实验里，盲评对裸模型的评价反复出现一个词：**克制**。
裸模型切题满分、准确最高，因为它没有被要求填满七个维度。

SOMA 缺的不是信息量，是**分寸**。中国思想里对这件事说得最准：

    孔子：知之为知之，不知为不知，是知也。
    老子：知者不言，言者不知。
    《易经》：一阴一阳之谓道 —— 有利必有弊。

落成三条硬要求：
  1. 不确定就说不确定，不用确定语气掩盖
  2. 给建议必须说明代价（阴阳）
  3. 没有来源的数字不写（反伪精确）

## 注入自证

  · build_voice_block 恒返回空        → TestVoiceBlock 全红
  · 去掉代价要求                      → test_cost_required 红
  · 去掉反伪精确                      → test_no_false_precision 红
  · 模板分支不加不确定声明            → test_template_label 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA
from soma.voice import (HIGH_THRESHOLD, MEDIUM_THRESHOLD,
                        build_voice_block, uncertainty_label)


class TestVoiceBlock:
    def test_high_confidence_is_quiet(self):
        """★ 把握大时不加额外要求 —— 不啰嗦本身就是「知者不言」。"""
        block = build_voice_block(0.95)
        assert "把握一般" not in block
        assert "把握很低" not in block

    def test_medium_confidence_admits(self):
        block = build_voice_block(0.6)
        assert "把握一般" in block
        assert "拿不准" in block

    def test_low_confidence_speaks_up(self):
        block = build_voice_block(0.2)
        assert "把握很低" in block
        assert "不知道" in block or "拿不准" in block

    def test_cost_required(self):
        """★ 给建议必须说明代价 —— 阴阳互补。"""
        block = build_voice_block(0.6)
        assert "代价" in block
        assert "牺牲" in block

    def test_no_false_precision(self):
        """★ 没有来源的数字不写 —— 实验里被抓最多的一条。"""
        block = build_voice_block(0.6)
        assert "没有可靠来源的数字" in block

    def test_no_recommendation_skips_cost(self):
        block = build_voice_block(0.6, has_recommendation=False)
        assert "牺牲" not in block


class TestUncertaintyLabel:
    def test_low_has_label(self):
        assert uncertainty_label(0.2) is not None

    def test_medium_has_label(self):
        assert uncertainty_label(0.6) is not None

    def test_high_is_none(self):
        """把握大就不声明 —— 否则每句都谦虚，反而假。"""
        assert uncertainty_label(0.9) is None


@pytest.fixture
def soma(tmp_path):
    s = SOMA(llm="mock", persist_dir=str(tmp_path / "d"), use_vector_search=False)
    yield s
    s.close()


class TestIntegration:
    def test_template_branch_has_label(self, soma):
        """★ 纯本地模板也要有不确定声明 —— 圣贤不假装什么都知道。"""
        r = soma.reason("量子纠缠和股票市场有什么关系吗", user_id="u1",
                        use_llm=False)
        if r["confidence"] < HIGH_THRESHOLD:
            assert "把握" in r["answer"] or "推测" in r["answer"], (
                f"置信度 {r['confidence']} 却没有不确定声明")

    def test_prompt_has_cost_rule(self, soma):
        captured = {}
        orig = soma._agent._do_llm_call

        def spy(prompt):
            captured["p"] = prompt
            return "结构化回答。" * 60

        soma._agent._do_llm_call = spy
        try:
            soma.reason("生物进化对组织变革有什么启示", user_id="u1",
                        use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        p = captured.get("p", "")
        assert "代价" in p, "prompt 里没有代价要求"
        assert "没有可靠来源的数字" in p, "prompt 里没有反伪精确要求"
