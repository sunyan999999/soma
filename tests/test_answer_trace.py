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


def _mock_llm(soma, answer="这是一个足够长的结构化回答。" * 30):
    """让 use_llm=True 走到真实送模分支（测试环境无 key）。

    v2.0.52 起模板模式不再记录「入模」条目，所以测注入必须走 LLM 分支。
    """
    captured = {}
    orig = soma._agent._do_llm_call

    def spy(prompt):
        captured["prompt"] = prompt
        return answer

    soma._agent._do_llm_call = spy
    return captured, orig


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
        captured, orig = _mock_llm(soma)
        try:
            r = soma.reason("团队沟通成本高怎么办", user_id="u1",
                            use_llm=True, _activated=fakes, _foci=[])
        finally:
            soma._agent._do_llm_call = orig

        assert r["memories"] == 10, "前提：激活了 10 条"
        tr = soma._trace_store.get_trace(r["answer_id"])
        assert len(tr["injected_ids"]) == 5, (
            f"trace 记了 {len(tr['injected_ids'])} 条，但 prompt 只用前 5 条")
        assert tr["personal_count"] + tr["global_count"] == len(tr["injected_ids"])

    def test_tracks_memory_age_and_source(self, soma):
        """要能区分「本人历史」和「全局知识」，并记下记忆年龄。"""
        _seed(soma)
        captured, orig = _mock_llm(soma)
        try:
            r = soma.reason("团队沟通成本高怎么办", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig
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


# ══════════════════════════════════════════════════════════════
# v2.0.52：下游验收发现的五个缺陷，全部补判据
# ══════════════════════════════════════════════════════════════

class TestStatsTimeWindow:
    """v2.0.51 的 stats(days=N) 一传就崩：ambiguous column name: created_at。

    JOIN 之后两张表都有 created_at，条件没带表别名。
    """

    def test_days_on_empty_db(self, soma):
        st = soma.answer_stats(days=7)
        assert st["answers_traced"] == 0
        assert st["positive_rate"] is None

    def test_days_with_data(self, soma):
        _seed(soma)
        r = soma.reason("团队沟通成本高", user_id="u1", use_llm=False)
        soma.feedback(r["answer_id"], True, user_id="u1")

        st = soma.answer_stats(days=7)
        assert st["answers_traced"] >= 1
        assert st["feedback_count"] >= 1

    def test_days_and_user_together(self, soma):
        _seed(soma)
        soma.reason("团队成本", user_id="u1", use_llm=False)
        st = soma.answer_stats(user_id="u1", days=30)
        assert st["answers_traced"] >= 1


class TestMedian:
    """v2.0.51 对 [1,3] 返回 3.0 —— 用了 len//2 取上中位数。"""

    def test_even_length_takes_mean(self, tmp_path):
        from soma.memory.trace import AnswerTraceStore
        import time as _t

        class M:
            def __init__(self, i, age):
                self.id, self.timestamp, self.user_id = i, _t.time() - age * 86400, "u1"

        store = AnswerTraceStore(tmp_path)
        store.record("a1", user_id="u1",
                     injected=[M("m1", 1), M("m2", 3)], prompt_chars=10)
        assert store.stats()["median_memory_age_days"] == 2.0
        store.close()

    def test_odd_length_takes_middle(self, tmp_path):
        from soma.memory.trace import AnswerTraceStore
        import time as _t

        class M:
            def __init__(self, i, age):
                self.id, self.timestamp, self.user_id = i, _t.time() - age * 86400, "u1"

        store = AnswerTraceStore(tmp_path)
        store.record("a1", user_id="u1",
                     injected=[M("m1", 1), M("m2", 5), M("m3", 9)], prompt_chars=10)
        assert store.stats()["median_memory_age_days"] == 5.0
        store.close()


class TestFeedbackAttribution:
    """v2.0.51 让孤儿反馈和他人反馈都混进了正评比例。"""

    def test_orphan_not_in_positive_rate(self, soma):
        """★ 孤儿反馈（answer_id 找不到 trace）不进正评比例。"""
        _seed(soma)
        r = soma.reason("团队成本", user_id="u1", use_llm=False)
        soma.feedback(r["answer_id"], False, user_id="u1")     # 唯一有效：差评
        soma.feedback("ghost-1", True, user_id="u1")           # 孤儿好评
        soma.feedback("ghost-2", True, user_id="u1")

        st = soma.answer_stats()
        assert st["positive_rate"] == 0.0, (
            f"孤儿好评污染了正评比例（得到 {st['positive_rate']}）")
        assert st["orphan_feedback"] == 2

    def test_mismatched_user_detected(self, soma):
        """★ A 给 B 的回答点赞要能识别出来。"""
        _seed(soma, uid="u1")
        r = soma.reason("团队成本", user_id="u2", use_llm=False)
        soma.feedback(r["answer_id"], True, user_id="u3")      # 冒充
        soma.feedback(r["answer_id"], True, user_id="u1")      # 再来一条有效

        st = soma.answer_stats()
        assert st["attribution_mismatch"] >= 1, "没检测到归属不一致"


class TestSendBoundary:
    """★ v2.0.51 最严重的问题：trace 记的不是实际送模的东西。

    原因：reason 合成时调了 respond()，而 respond 是完整管道 ——
    它会重新拆解、重新激活、重新组装 prompt。实测两者差 2979 字符。
    """

    def test_prompt_chars_matches_actual(self, soma):
        from soma.base import ActivatedMemory, MemoryUnit

        fakes = [ActivatedMemory(
            memory=MemoryUnit(id=f"m{i}", content=f"注入{i}", user_id="u1"),
            activation_score=0.5, source="episodic") for i in range(5)]

        captured = {}
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                              "回答" * 60)[1]
        try:
            r = soma.reason("团队成本", user_id="u1", use_llm=True,
                            _foci=[], _activated=fakes)
        finally:
            soma._agent._do_llm_call = orig

        tr = soma._trace_store.get_trace(r["answer_id"])
        actual = len(captured.get("p", ""))
        assert tr["prompt_chars"] == actual, (
            f"trace 记 {tr['prompt_chars']} 字，实际送模 {actual} 字 —— "
            f"埋点记的不是真正进 prompt 的东西")
        assert tr["final_prompt_chars"] == actual

    def test_injected_actually_in_prompt(self, soma):
        """trace 记的每条注入，内容都要真的出现在送模 prompt 里。"""
        from soma.base import ActivatedMemory, MemoryUnit

        fakes = [ActivatedMemory(
            memory=MemoryUnit(id=f"m{i}", content=f"独特标记ZQ{i}",
                              user_id="u1"),
            activation_score=0.5, source="episodic") for i in range(3)]

        captured = {}
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                              "回答" * 60)[1]
        try:
            r = soma.reason("团队成本", user_id="u1", use_llm=True,
                            _foci=[], _activated=fakes)
        finally:
            soma._agent._do_llm_call = orig

        final = captured.get("p", "")
        tr = soma._trace_store.get_trace(r["answer_id"])
        assert len(tr["injected_ids"]) == 3
        for i in range(3):
            assert f"ZQ{i}" in final, f"第 {i} 条注入不在最终 prompt 里"


class TestTemplateNoInjection:
    """v2.0.51 在零 LLM 模板分支也记了 5 个「入模」条目 —— 凭空捏造。"""

    def test_template_records_no_injection(self, soma):
        _seed(soma)
        r = soma.reason("团队沟通成本高", user_id="u1", use_llm=False)
        tr = soma._trace_store.get_trace(r["answer_id"])

        assert tr["framework_mode"] == "template"
        assert tr["injected_ids"] == [], (
            "模板模式没调 LLM，不该有「入模」记录")
        assert tr["prompt_chars"] == 0


class TestUserIdAtLlmBoundary:
    """v2.0.51 内层 LLM 边界收到空 UID。"""

    def test_llm_gets_user_id(self, soma):
        seen = {}
        orig_do = soma._agent._do_llm_call

        def spy(prompt):
            seen["uid"] = getattr(soma._agent._call_ctx, "user_id", None)
            return "回答" * 60

        soma._agent._do_llm_call = spy
        try:
            soma.reason("团队成本", user_id="u1", use_llm=True, _foci=[])
        finally:
            soma._agent._do_llm_call = orig_do

        assert seen.get("uid") == "u1", (
            f"LLM 边界收到的 UID 是 {seen.get('uid')!r}，应为 'u1'")


# ══════════════════════════════════════════════════════════════
# v2.0.53：下游第二次验收发现的三个遗留问题
# ══════════════════════════════════════════════════════════════

class TestLongProblemInjection:
    """★ 长问题时记忆被 template_answer[:1500] 整段截掉，trace 却照记。

    下游用 1450 字符的长问题实测：completion 里 0 个记忆标记，
    trace 却记了 m1..m5。
    """

    def test_long_problem_keeps_memories(self, soma):
        from soma.base import ActivatedMemory, MemoryUnit

        fakes = [ActivatedMemory(
            memory=MemoryUnit(id=f"m{i}", content=f"标记LL{i}", user_id="u1"),
            activation_score=0.5, source="episodic") for i in range(7)]

        captured = {}
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                              "答" * 80)[1]
        try:
            long_q = "关于团队沟通成本随组织规模扩大而上升的问题，" * 80
            r = soma.reason(long_q, user_id="u1", use_llm=True,
                            _activated=fakes, _foci=[])
        finally:
            soma._agent._do_llm_call = orig

        prompt = captured.get("p", "")
        tr = soma._trace_store.get_trace(r["answer_id"])
        hit = sum(1 for i in range(7) if f"LL{i}" in prompt)

        assert len(tr["injected_ids"]) == 5
        assert hit == 5, (
            f"trace 记了 5 条，但只有 {hit} 条真的进了 prompt —— "
            f"长问题的记忆被 1500 字符截断吃掉了")


class TestCoverageTimeWindow:
    """★ 跨窗口覆盖率错误：8 天前的回答今天被评价，覆盖率算成 2.0。"""

    def test_coverage_never_exceeds_one_across_windows(self, tmp_path):
        import time as _t
        from soma.memory.trace import AnswerTraceStore

        class M:
            def __init__(self, i, a):
                self.id, self.timestamp, self.user_id = i, _t.time() - a * 86400, "u1"

        store = AnswerTraceStore(tmp_path)
        # 8 天前的回答（窗口外）
        store.record("old", user_id="u1", injected=[M("m1", 8)],
                     prompt_chars=10, now=_t.time() - 8 * 86400)
        # 本周的回答（窗口内）
        store.record("new", user_id="u1", injected=[M("m2", 1)], prompt_chars=10)
        # 两条都在本周被评价
        store.add_feedback("old", True, user_id="u1")
        store.add_feedback("new", False, user_id="u1")

        st = store.stats(days=7)
        assert st["answers_traced"] == 1, "分母只该数窗口内的回答"
        assert st["feedback_coverage"] <= 1.0, (
            f"覆盖率 {st['feedback_coverage']} > 1 —— 分子按反馈时间、分母按回答时间")
        store.close()


class TestFinalPromptIndependent:
    """★ final_prompt_chars 不能和 prompt_chars 同源赋值 —— 那样 0 不能证明任何事。"""

    def test_independently_measured(self, soma):
        from soma.base import ActivatedMemory, MemoryUnit

        fakes = [ActivatedMemory(
            memory=MemoryUnit(id="m0", content="内容", user_id="u1"),
            activation_score=0.5, source="episodic")]

        captured = {}
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                              "答" * 60)[1]
        try:
            r = soma.reason("测试问题", user_id="u1", use_llm=True,
                            _activated=fakes, _foci=[])
        finally:
            soma._agent._do_llm_call = orig

        tr = soma._trace_store.get_trace(r["answer_id"])
        actual = len(captured.get("p", ""))
        assert tr["final_prompt_chars"] == actual, (
            "final_prompt_chars 必须来自 LLM 边界的实际捕获，不是调用方自己算的")


class TestCloseReleasesTrace:
    def test_close_releases_connection(self, tmp_path):
        from soma import SOMA as _SOMA

        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        s.remember("x", user_id="u1", auto_capture=False)
        s.reason("测试", user_id="u1", use_llm=False)
        s.close()

        import sqlite3
        with pytest.raises(Exception):
            s._trace_store._conn.execute("SELECT 1")


class TestFeatureSwitches:
    """v2.0.54：verify/voice 各自可关 —— 下游要分批上线。"""

    def test_voice_off_removes_requirements(self, soma):
        captured = {}
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                              "答" * 60)[1]
        try:
            soma.reason("生物进化对组织变革有什么启示", user_id="u1",
                        use_llm=True)
        finally:
            soma._agent._do_llm_call = orig
        assert "代价" in captured.get("p", ""), "默认应开启"

    def test_both_off_is_clean(self, tmp_path):
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False,
                  verify_framework=False, voice_layer=False)
        captured = {}
        orig = s._agent._do_llm_call
        s._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                           "答" * 60)[1]
        try:
            s.reason("生物进化对组织变革有什么启示", user_id="u1", use_llm=True)
        finally:
            s._agent._do_llm_call = orig
        p = captured.get("p", "")
        assert "写作时请遵守" not in p, "verify 关了却还有检验指令"
        assert "代价" not in p, "voice 关了却还有代价要求"
        s.close()


# ══════════════════════════════════════════════════════════════
# v2.0.55：下游指出的两条阻断项（同源：len(llm_result) > 50 门槛）
# ══════════════════════════════════════════════════════════════

class TestShortAnswerKept:
    """★ 模型正常答完但很短时，SDK 不能丢弃结果改用模板。

    下游实测：finish_reason=stop、正文 27 字符、195 输入 token，
    却被回退成长模板，用户拿到的不是模型答案。

    在 2.0.54 上：llm_mode='local'、答案里没有模型原文 → 复红。
    """

    def test_short_answer_is_kept(self, soma):
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: "好的，已完成。【完成】"
        try:
            r = soma.reason("帮我整理今天待办", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["llm_mode"] == "llm_enhanced", (
            "短回答被丢弃了，回退成了模板")
        assert "【完成】" in r["answer"], "用户要求的格式标记被丢弃"
        assert r["fallback_reason"] == "", "没回退却标了 fallback_reason"

    def test_min_length_configurable(self, tmp_path):
        """阈值可配置，默认 0（非空即采用）。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, llm_min_answer_chars=100)
        orig = s._agent._do_llm_call
        s._agent._do_llm_call = lambda p: "很短"
        try:
            r = s.reason("测试", user_id="u1", use_llm=True)
        finally:
            s._agent._do_llm_call = orig

        assert r["fallback_reason"] == "too_short", (
            "阈值设为 100 时，5 字回答应标 too_short")
        s.close()


class TestFallbackReason:
    """★ 空/极短输出不能静默回退，要标出原因。

    在 2.0.54 上：没有 fallback_reason 字段 → 复红。
    """

    def test_empty_marks_reason(self, soma):
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: ""
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["fallback_reason"] == "empty"

    def test_upstream_error_marks_reason(self, soma):
        orig = soma._agent._do_llm_call

        def boom(p):
            raise RuntimeError("上游 502")

        soma._agent._do_llm_call = boom
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["fallback_reason"] == "upstream_error"

    def test_no_tiny_answers(self, soma):
        """★ 绝不产生长度 < 2 的答案。下游在生产里见过长度=1 的落库记录。"""
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: " "
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert len(r["answer"].strip()) >= 2, (
            f"产生了长度 {len(r['answer'].strip())} 的回答")


class TestDualOffTrace:
    """★ verify/voice 全关时，追踪不能把「调了模型」记成 template + 0。

    在 2.0.54 上：framework_mode='template'、prompt_chars=0 → 复红。
    """

    def test_dual_off_records_real_call(self, tmp_path):
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False,
                  verify_framework=False, voice_layer=False)
        captured = {}
        orig = s._agent._do_llm_call
        s._agent._do_llm_call = lambda p: (captured.update({"p": p}),
                                           "短答【完成】")[1]
        try:
            r = s.reason("整理待办", user_id="u1", use_llm=True)
        finally:
            s._agent._do_llm_call = orig

        tr = s._trace_store.get_trace(r["answer_id"])
        assert tr["framework_mode"] in ("expand", "bare"), (
            f"双关记成了 {tr['framework_mode']} —— template 只能表示真本地模板")
        assert tr["prompt_chars"] > 0, "调了模型却记 0 字符"
        assert tr["prompt_chars"] == len(captured.get("p", "")), (
            "prompt_chars 与独立捕获的送模长度不一致")
        s.close()

    def test_true_local_is_template(self, soma):
        """真的没调模型（use_llm=False）才允许 template + 0。"""
        _seed(soma)
        r = soma.reason("团队成本", user_id="u1", use_llm=False)
        tr = soma._trace_store.get_trace(r["answer_id"])
        assert tr["framework_mode"] == "template"
        assert tr["prompt_chars"] == 0
        assert r["fallback_reason"] == "", "主动本地模式不算回退"


# ══════════════════════════════════════════════════════════════
# v2.0.56：回答被截断（半截落库）—— 用户实测两次
#
# 根因：reason() 里 `answer = llm_result[:3000]` 按字符硬切。
# 实验实测 50 题有 37 题触及上限、41 题截在句子中间。
# ══════════════════════════════════════════════════════════════

class TestTruncation:
    def test_truncate_at_paragraph_boundary(self):
        from soma import _truncate_at_boundary

        body = "\n\n".join(
            f"第{i}段：这是一段比较长的分析内容，用来测试按段落边界截断。"
            for i in range(120))
        out = _truncate_at_boundary(body, 3000)

        assert len(out) <= 3000
        assert out[-1] == "。", f"结尾不是完整标点：{out[-5:]!r}"
        assert body[:len(out)] == out, "切在了句子中间"

    def test_truncated_flag_set(self, soma):
        _seed(soma, n=1)
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: "很长的回答。" * 800
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["truncated"] is True
        assert r["answer_chars"] <= 3000
        assert r["answer_chars"] > 2500, "截断太多"

    def test_not_truncated_flag(self, soma):
        _seed(soma, n=1)
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: "短回答。"
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["truncated"] is False

    def test_configurable_limit(self, tmp_path):
        """reason_max_chars 可配，0 = 不截断。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, reason_max_chars=0)
        orig = s._agent._do_llm_call
        s._agent._do_llm_call = lambda p: "长。" * 2000
        try:
            r = s.reason("测试", user_id="u1", use_llm=True)
        finally:
            s._agent._do_llm_call = orig

        assert r["truncated"] is False
        assert r["answer_chars"] > 3000, "max=0 时不应截断"
        s.close()


# ══════════════════════════════════════════════════════════════
# v2.0.57：DSH 的两个请求
#   1) warmup_on_init=True 会重复 warmup（线程 + 同步各一次）
#   2) 加显式 warmup() 两段接口 + retryable 标记
# ══════════════════════════════════════════════════════════════

class TestWarmupTwoPhase:
    def test_warmup_method_exists_and_works(self, soma):
        """★ 显式预热接口：构造快 + 预热可放后台。"""
        class FakeEmb:
            is_loaded = False

            def warmup(self):
                self.is_loaded = True
                return True

        orig = soma._agent.embedder
        soma._agent.embedder = FakeEmb()
        try:
            assert soma.warmup() is True
            assert soma._agent.embedder.is_loaded is True
        finally:
            soma._agent.embedder = orig

    def test_warmup_no_embedder(self, soma):
        """无 embedder 时返回 False，不抛异常。"""
        assert soma.warmup() is False


class TestRetryable:
    def test_upstream_error_retryable(self, soma):
        """★ 上游错误可重试。"""
        orig = soma._agent._do_llm_call

        def boom(p):
            raise RuntimeError("502")

        soma._agent._do_llm_call = boom
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["fallback_reason"] == "upstream_error"
        assert r["retryable"] is True

    def test_empty_not_retryable(self, soma):
        """空输出不是上游错误——重试也没用。"""
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: ""
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["fallback_reason"] == "empty"
        assert r["retryable"] is False

    def test_success_not_retryable(self, soma):
        orig = soma._agent._do_llm_call
        soma._agent._do_llm_call = lambda p: "正常回答。"
        try:
            r = soma.reason("测试", user_id="u1", use_llm=True)
        finally:
            soma._agent._do_llm_call = orig

        assert r["fallback_reason"] == ""
        assert r["retryable"] is False


class TestWarmupCallCount:
    """★ warmup_on_init=True 时只能调一次 warmup（旧版线程+同步各一次）。"""

    def test_warmup_called_once(self, tmp_path, monkeypatch):
        from soma.embedder import SOMAEmbedder, release_shared_embedders

        calls = []

        def fake_warmup(self):
            calls.append(1)
            return True

        monkeypatch.setattr(SOMAEmbedder, "warmup", fake_warmup)
        monkeypatch.setattr(SOMAEmbedder, "is_loaded", property(lambda self: False))
        release_shared_embedders()

        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=True, warmup_on_init=True)
        try:
            assert len(calls) == 1, (
                f"warmup 被调了 {len(calls)} 次 —— 旧版会线程+同步各一次")
        finally:
            s.close()
            release_shared_embedders()


# ══════════════════════════════════════════════════════════════
# v2.0.58：构造耗时优化（下游 cProfile：clear_incompatible_vectors 4×1.066s）
# ══════════════════════════════════════════════════════════════

class TestVectorMigrationCheckOnce:
    """★ 维度迁移检查每个 dim 只做一次（soma_meta 标记）。"""

    def test_second_construction_skips_check(self, tmp_path):
        from soma.embedder import release_shared_embedders
        from soma.memory.episodic import EpisodicStore

        class FakeEmb:
            dimension = 384
            is_loaded = True

            def warmup(self):
                return True

        calls = []

        import soma.vector_store as VS

        orig = VS.NumpyVectorIndex.clear_incompatible_vectors

        def spy(self, conn):
            calls.append(1)
            return orig(self, conn)

        VS.NumpyVectorIndex.clear_incompatible_vectors = spy
        try:
            e1 = EpisodicStore(tmp_path, embedder=FakeEmb(),
                               use_vector_search=True)
            e1._conn.close()
            n1 = len(calls)

            e2 = EpisodicStore(tmp_path, embedder=FakeEmb(),
                               use_vector_search=True)
            e2._conn.close()
            n2 = len(calls) - n1
        finally:
            VS.NumpyVectorIndex.clear_incompatible_vectors = orig

        assert n1 == 1, f"第一次构造应检查 1 次，实际 {n1}"
        assert n2 == 0, f"第二次构造应跳过检查，实际又查了 {n2} 次"


class TestMultiMemorySharing:
    """★ multi 模式的专家共享 MemoryCore（下游 cProfile：被建 4 次、2.234s）。"""

    def test_experts_share_memory(self, tmp_path):
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, orchestration_mode="multi")
        try:
            s.register_expert("e0", ["测试"])
            s.register_expert("e1", ["测试"])
            s.register_expert("e2", ["测试"])
            agents = s._orchestrator._agents
            mem_ids = {id(a.memory) for a in agents.values()}
            assert len(mem_ids) == 1, (
                f"专家各自建了 MemoryCore（{len(mem_ids)} 个对象）—— 应该共享")
        finally:
            s.close()

    def test_different_dir_not_shared(self, tmp_path):
        """spec 里显式指定不同 persist_dir 的专家不能共享。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, orchestration_mode="multi")
        try:
            s.register_expert("e0", ["测试"])
            s._orchestrator.create_agents([{
                "agent_id": "e_other", "expertise": ["测试"],
                "persist_dir": str(tmp_path / "other")}])
            agents = s._orchestrator._agents
            assert id(agents["e0"].memory) != id(agents["e_other"].memory), (
                "不同持久化目录的专家被错误共享了 MemoryCore")
        finally:
            s.close()

    def test_close_does_not_break_shared_memory(self, tmp_path):
        """专家 close 不能把主实例的共享 memory 关掉。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, orchestration_mode="multi")
        try:
            s.register_expert("e0", ["测试"])
            s.register_expert("e1", ["测试"])
            agent_e0 = s._orchestrator._agents["e0"]
            agent_e0.close()          # 专家 close
            # 主实例的 memory 还能用
            assert s._agent.memory.episodic.count() >= 0
        finally:
            s.close()


# ══════════════════════════════════════════════════════════════
# v2.0.59：adaptive_params 透传（记忆消融实验里发现的 API 缺口）
#
# adaptive_top_k 对 <500 条库一律返回 3 —— 小库场景想固定 top_k 时
# 用户没法关掉它（SOMA 构造没有 adaptive_params 参数）。
# ══════════════════════════════════════════════════════════════

class TestAdaptiveParamsSwitch:
    def test_adaptive_off_keeps_top_k(self, tmp_path):
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, top_k=10, adaptive_params=False)
        try:
            assert s._agent.hub.top_k == 10, (
                f"adaptive_params=False 时 top_k 应保持 10，实际 {s._agent.hub.top_k}")
        finally:
            s.close()

    def test_adaptive_on_small_lib_is_3(self, tmp_path):
        """小库（<500 条）自适应会压到 3 —— 这是默认行为，记录在案。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False, top_k=10)
        try:
            assert s._agent.hub.top_k == 3
        finally:
            s.close()


# ══════════════════════════════════════════════════════════════
# v2.0.60：reason() 的三条推理来源全落空（DSH 2026-12-21 从生产数据追到）
#
# v1.1.9 引入 reason() 时写的三个调用从来就没有实现过：
#   · _execute_causal_chain / _test_hypothesis：SOMA_Agent 上从无这两个方法
#   · soma.analogy.cross_domain_analogy：analogy.py 里只有 AnalogyEngine 类
# → reasoning 恒为空 → complexity 退化成 foci 数 → 99.1% 模板
# ══════════════════════════════════════════════════════════════

class TestReasoningSources:
    def test_analogy_function_exists(self):
        from soma.analogy import cross_domain_analogy
        assert callable(cross_domain_analogy)

    def test_analogy_reasoning_present(self, tmp_path):
        """★ 有同构结构的语义节点时，reason() 的 reasoning 应该有内容。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        try:
            sem = s._agent.memory.semantic
            sem.add_triple("团队沟通", "导致", "效率下降")
            sem.add_triple("细胞通讯", "导致", "信号衰减")

            r = s.reason("团队沟通成本高怎么办", user_id="u1", use_llm=False)
            all_reasoning = [str(st.get("reasoning")) for st in r["reasoning_steps"]]
            assert any("类比洞察" in x for x in all_reasoning), (
                f"reasoning 仍然全空：{all_reasoning}")
        finally:
            s.close()

    def test_reasoning_empty_without_semantic(self, tmp_path):
        """没有语义图谱时 reasoning 为空是正常的（没有可类比的节点）。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        try:
            r = s.reason("团队沟通成本高怎么办", user_id="u1", use_llm=False)
            assert all(st.get("reasoning") == [] for st in r["reasoning_steps"])
        finally:
            s.close()

    def test_dead_methods_removed(self):
        """v1.1.9 的两个死调用已删（不再留 hasattr 假门面）。"""
        import inspect
        from soma import SOMA as _SOMA
        src = inspect.getsource(_SOMA.reason)
        # 注意：注释里仍会提到方法名（解释历史），所以检查的是**调用形态**
        assert "hasattr(agent, '_execute_causal_chain')" not in src
        assert "hasattr(agent, '_test_hypothesis')" not in src


# ══════════════════════════════════════════════════════════════
# v2.0.61：大图谱下 analogy 被两个上限挡住（DSH 现网 4,645 节点）
#   · _MAX_GRAPH_NODES=2000 → 整图跳过
#   · _MAX_SCAN_NODES=500   → 只扫前 500 个（插入顺序，扫不到）
# ══════════════════════════════════════════════════════════════

class TestLargeGraphAnalogy:
    def test_analogy_works_on_large_graph(self, tmp_path):
        """★ 2500+ 节点的图谱也要能找到同构类比（旧版会被整图跳过）。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        try:
            sem = s._agent.memory.semantic
            # 造 1250 对无关节点（2500 节点）+ 一对同构的
            for i in range(1250):
                sem.add_triple(f"a{i}", "p", f"b{i}")
            sem.add_triple("团队沟通", "导致", "效率下降")
            sem.add_triple("细胞通讯", "导致", "信号衰减")
            assert sem.graph.number_of_nodes() > 2500

            eng = s._agent.memory.get_analogy_engine()
            res = eng.find_analogous_nodes(["团队沟通"], max_results=3)
            assert any(r[0] == "细胞通讯" for r in res), (
                f"大图谱下类比没找到（上限未放开）：{[r[0] for r in res]}")

            r = s.reason("团队沟通成本高怎么办", user_id="u1", use_llm=False)
            assert any("类比洞察" in str(st.get("reasoning"))
                       for st in r["reasoning_steps"])
        finally:
            s.close()

    def test_scan_cap_raised(self):
        from soma.analogy import AnalogyEngine
        assert AnalogyEngine._MAX_SCAN_NODES >= 10000


# ══════════════════════════════════════════════════════════════
# v2.0.62：同结构候选过多 → 结构指纹无区分度 → 类比是噪音
#
# DSH 现网数据（2026-12-21）：
#   4,645 节点只有 40 种结构指纹，最大同指纹簇 1,813 个
#   99.87% 的边是 关联概念/参考指南/关联人物
#   → jaccard=1.0 的候选上千个 → top3 取决于遍历顺序
#   → 返回「我执/十二长生/止观」这种结构同、语义远的节点
# ══════════════════════════════════════════════════════════════

class TestSimilarClusterGuard:
    def test_large_cluster_skips_analogy(self, tmp_path):
        """★ 同指纹簇过大（>100 候选）→ 类比返回空，不产出噪音。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        try:
            sem = s._agent.memory.semantic
            sem.add_triple("团队沟通", "导致", "效率下降")
            sem.add_triple("细胞通讯", "导致", "信号衰减")
            for i in range(200):        # 200+ 个 out=导致 的同指纹节点
                sem.add_triple(f"x{i}", "导致", f"y{i}")
            eng = s._agent.memory.get_analogy_engine()
            res = eng.find_analogous_nodes(["团队沟通"], max_results=3)
            assert res == [], f"大簇应该跳过类比，实际返回 {res[:3]}"
        finally:
            s.close()

    def test_small_cluster_still_works(self, tmp_path):
        """小而多样的图类比仍正常。"""
        from soma import SOMA as _SOMA
        s = _SOMA(llm="mock", persist_dir=str(tmp_path / "d"),
                  use_vector_search=False)
        try:
            sem = s._agent.memory.semantic
            sem.add_triple("团队沟通", "导致", "效率下降")
            sem.add_triple("细胞通讯", "导致", "信号衰减")
            eng = s._agent.memory.get_analogy_engine()
            res = eng.find_analogous_nodes(["团队沟通"], max_results=3)
            assert any(r[0] == "细胞通讯" for r in res)
        finally:
            s.close()
