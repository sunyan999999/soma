"""v2.0.51: 回答级追踪与反馈（可测量性）。

## 为什么需要这套判据

下游生产数据说明了一件事：

    129 个账号、30,436 条消息，**产品里没有点赞/点踩入口**，
    自然语言识别 30,355 条回答只抓到 59-77 条正向信号（0.3%）。

所以「好评率高」在数据上无法验证。同时线上只看得到「候选数」：

    每次激活平均 2.95 条候选，而某用户有 336 条存量记忆

「存了 336 条，用了 3 条」这个断层无法证明也无法证伪。

## 注入自证

  · reason() 不写 trace          → TestTraceRecorded 全红
  · trace 记全部 activated 而非 [:5] → test_records_only_injected 红
  · 覆盖率用「反馈数/trace数」    → test_coverage_never_exceeds_one 红
  · 孤儿反馈不单独统计           → test_orphan_detected 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA


@pytest.fixture
def soma(tmp_path):
    # top_k=10：让 hub.activate 真的能返回 >5 条，
    # 否则测不出「trace 只记 prompt 实际用的前 5 条」这个判据（会全部通过）
    s = SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
             use_vector_search=False, top_k=10)
    yield s
    s.close()


def _seed(soma, n=9, uid="u1"):
    for i in range(n):
        soma.remember(f"经验{i}: 带团队时沟通成本随人数非线性上升，第{i}条观察",
                      {"domain": "管理"}, user_id=uid, auto_capture=False)
    soma.remember("公共知识：系统思维强调要素之间的相互制约",
                  {"domain": "方法论"}, user_id="", auto_capture=False)


class TestTraceRecorded:
    def test_reason_writes_trace(self, soma):
        """每次 reason() 都要落一条 trace。"""
        _seed(soma)
        r = soma.reason("团队沟通成本高怎么办", user_id="u1", use_llm=False)

        assert "answer_id" in r, "reason() 没返回 answer_id，产品层无法挂反馈"
        tr = soma._trace_store.get_trace(r["answer_id"])
        assert tr is not None, "reason() 没写 trace"

    def test_records_only_injected(self, soma):
        """★ trace 记的必须是**真正进 prompt 的**条数，不是激活总数。

        prompt 组装时记忆证据用的是 `activated[:5]`。如果 trace 记全部
        activated，就等于把「候选」当「最终注入」—— 正是下游踩过的坑。

        这里用 `_activated` 精确注入 10 条：靠真实召回凑不够 5 条以上
        （activate 有早停），判据就没有区分力。
        """
        from soma.base import ActivatedMemory, MemoryUnit

        fakes = [
            ActivatedMemory(
                memory=MemoryUnit(id=f"fake{i}", content=f"注入测试记忆{i}",
                                  user_id="u1"),
                activation_score=0.5, source="episodic")
            for i in range(10)
        ]
        r = soma.reason("团队沟通成本高怎么办", user_id="u1",
                        use_llm=False, _activated=fakes, _foci=[])

        assert r["memories"] == 10, "前提：激活了 10 条"
        tr = soma._trace_store.get_trace(r["answer_id"])
        assert len(tr["injected_ids"]) == 5, (
            f"trace 记了 {len(tr['injected_ids'])} 条，但 prompt 只用前 5 条")
        assert tr["personal_count"] + tr["global_count"] == len(tr["injected_ids"])

    def test_tracks_memory_age_and_source(self, soma):
        """要能区分「本人历史」和「全局知识」，并记下记忆年龄。"""
        _seed(soma)
        r = soma.reason("团队沟通成本高怎么办", user_id="u1", use_llm=False)
        tr = soma._trace_store.get_trace(r["answer_id"])

        assert tr["personal_count"] >= 1, "没记下个人记忆来源"
        assert len(tr["injected_ages"]) == len(tr["injected_ids"]), (
            "年龄数组和 id 数组长度不一致")


class TestFeedback:
    def test_feedback_linked_to_trace(self, soma):
        _seed(soma)
        r = soma.reason("团队沟通成本高", user_id="u1", use_llm=False)
        out = soma.feedback(r["answer_id"], True, user_id="u1")

        assert out["traced"] is True

    def test_orphan_detected(self, soma):
        """孤儿反馈（answer_id 对不上）要能识别出来——那是埋点没接通。"""
        out = soma.feedback("no-such-answer", True, user_id="u1")
        assert out["traced"] is False
        assert "检查产品层" in out["note"]

        st = soma.answer_stats()
        assert st["orphan_feedback"] == 1

    def test_coverage_never_exceeds_one(self, soma):
        """★ 覆盖率必须是「有 trace 的反馈 / trace 总数」，不能超过 1。

        用「反馈数 / trace 数」的话，孤儿反馈会把覆盖率撑到 > 1（实测 2.0）。
        """
        _seed(soma)
        r1 = soma.reason("团队沟通成本高", user_id="u1", use_llm=False)
        soma.feedback(r1["answer_id"], True)
        soma.feedback("ghost-1", True)
        soma.feedback("ghost-2", False)

        st = soma.answer_stats()
        assert st["feedback_coverage"] <= 1.0, (
            f"覆盖率 {st['feedback_coverage']} > 1，说明分母用了 trace 数而不是关联数")
        assert st["orphan_feedback"] == 2

    def test_positive_rate_uses_feedback_denominator(self, soma):
        """好评率的分母是有效反馈数，不是回答数。"""
        _seed(soma)
        r1 = soma.reason("问题一", user_id="u1", use_llm=False)
        r2 = soma.reason("问题二", user_id="u1", use_llm=False)
        soma.reason("问题三", user_id="u1", use_llm=False)   # 没反馈

        soma.feedback(r1["answer_id"], True)
        soma.feedback(r2["answer_id"], False)

        st = soma.answer_stats()
        assert st["answers_traced"] == 3
        assert st["feedback_count"] == 2
        assert st["positive_rate"] == 0.5, (
            "好评率应只用有反馈的 2 条做分母，不能除以 3 条回答")

    def test_stats_filter_by_user(self, soma):
        _seed(soma, uid="u1")
        for i in range(3):
            soma.remember(f"u2 的经验{i}", user_id="u2", auto_capture=False)

        r1 = soma.reason("团队成本", user_id="u1", use_llm=False)
        r2 = soma.reason("团队成本", user_id="u2", use_llm=False)
        soma.feedback(r1["answer_id"], True, user_id="u1")
        soma.feedback(r2["answer_id"], False, user_id="u2")

        assert soma.answer_stats(user_id="u1")["positive_rate"] == 1.0
        assert soma.answer_stats(user_id="u2")["positive_rate"] == 0.0
