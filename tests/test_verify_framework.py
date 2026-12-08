"""v2.0.51: 检验式框架 —— 给七条规律配镜像自检。

## 背景

2.0.50 消融实验（50 题 × 4 组，双模型盲评）暴露的问题不是「维度多」，
而是**模型为了让每个维度都有内容而编造**。盲评指出的错误全是这一类：

    「所谓指数衰减缺乏依据」
    「无据断言层级协调成本为 n·log n」
    「40%/25% 这类伪精确占比是无依据的」
    「把航空报告保护泛化为匿名免责」        ← 类比过度外推

规律本身是人类验证过的，不该砍。该做的是**在展开之后加一道反向检验**。

## 注入自证

  · 删掉 build_verify_block 里的纪律     → test_prompt_has_discipline 红
  · 类比镜像只写「注意类比」不点名失效处 → test_analogy_mirror_is_specific 红
  · 裸路径也塞检验                       → test_bare_path_clean 红
  · framework_mode 不记 verify           → test_mode_recorded 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA
from soma.verify import (BASE_DISCIPLINE, MAX_MIRROR, MIRROR_QUESTIONS,
                         build_verify_block, pick_mirrors)


class TestPickMirrors:
    def test_analogy_first(self):
        """类比必须优先检验 —— 实验里它是最容易出错的一条。"""
        picked = pick_mirrors(
            ["systems_thinking", "analogical_reasoning", "inversion"])
        assert picked[0] == "analogical_reasoning"

    def test_respects_limit(self):
        picked = pick_mirrors(list(MIRROR_QUESTIONS), limit=2)
        assert len(picked) == 2

    def test_max_default(self):
        picked = pick_mirrors(list(MIRROR_QUESTIONS))
        assert len(picked) == MAX_MIRROR

    def test_unknown_law_ignored(self):
        assert pick_mirrors(["not_a_law"]) == []


class TestBuildBlock:
    def test_empty_when_no_laws(self):
        """没有触发任何规律时返回空串 —— 裸模型路径不该被塞东西。"""
        assert build_verify_block([]) == ""

    def test_has_discipline(self):
        block = build_verify_block(["systems_thinking"])
        assert "写作时请遵守" in block
        # 每条纪律都要在
        for rule in BASE_DISCIPLINE:
            assert rule[:12] in block

    def test_analogy_mirror_is_specific(self):
        """★ 类比那条必须点名「哪里不成立」，不能只说「注意类比」。

        这是实验里最高频的失效方式：跨域映射一定有不成立的地方，
        不强制说出来，模型就会一路外推。

        ⚠️ 判据必须落在**镜像问题本身**，不能只查整个 block ——
        BASE_DISCIPLINE 里也有一句「类比在哪里不成立」，会把它兜底
        （第一版就漏了：把镜像问题改成「注意类比的适用边界」照样绿）。
        """
        q = MIRROR_QUESTIONS["analogical_reasoning"]
        assert "哪里不成立" in q, "类比镜像没有点名失效处"

        # 并且它必须真的被拼进 block
        block = build_verify_block(["analogical_reasoning"])
        assert q in block, "镜像问题没拼进 prompt 块"

    def test_no_numbers_without_source(self):
        block = build_verify_block(["first_principles"])
        assert "没有来源就不要写数字" in block, (
            "没有压住「伪精确占比」这个具体问题")


@pytest.fixture
def soma(tmp_path):
    s = SOMA(llm="mock", persist_dir=str(tmp_path / "d"), use_vector_search=False)
    yield s
    s.close()


def _spy(agent, answer="这是一个足够长的结构化回答。" * 30):
    captured = {}
    orig = agent._do_llm_call

    def spy(prompt):
        captured["prompt"] = prompt
        return answer

    agent._do_llm_call = spy
    return captured, orig


class TestPromptIntegration:
    def test_prompt_has_discipline(self, soma):
        """★ 走 LLM 合成时，prompt 里必须带检验纪律。"""
        captured, orig = _spy(soma._agent)
        try:
            soma.reason("生物进化的自然选择对企业组织变革有什么启示？",
                        user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        prompt = captured.get("prompt", "")
        assert "写作时请遵守" in prompt, "检验纪律没进 prompt"
        assert "依据" in prompt

    def test_prompt_has_mirror(self, soma):
        captured, orig = _spy(soma._agent)
        try:
            soma.reason("围棋的弃子争先策略在产品设计中如何应用？",
                        user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        prompt = captured.get("prompt", "")
        assert "自检" in prompt or "哪里不成立" in prompt, (
            "镜像检验问题没进 prompt")

    def test_mode_recorded(self, soma):
        """trace 要能区分「展开」和「展开+检验」，否则无法对比效果。"""
        captured, orig = _spy(soma._agent)
        try:
            r = soma.reason("热力学熵增能解释大公司官僚化吗？",
                            user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        tr = soma._trace_store.get_trace(r["answer_id"])
        assert tr["framework_mode"] == "verify", (
            f"framework_mode 是 {tr['framework_mode']}，应为 verify")
