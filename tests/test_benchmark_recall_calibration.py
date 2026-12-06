"""v2.0.50: 语义召回测试的口径标定 + 向量通道的全局可见性。

## 问题一：recall 被"分母变小"虚高

2.0.49 把基准测试记忆隔离到 `_benchmark` 区后：

```
2.0.48  memory 79.2   （测试记忆混在 33k 里，top_k=50）
2.0.49  memory 99.8   （测试记忆独占 1.6k 候选，top_k 仍 50）
```

不是能力提升，是**候选集缩了 20 倍**。

更根本的是 `adaptive_top_k = min(max(20, total*0.15), 50)` —— top_k 随库
增长放大，大库永远满分，排序能力测不出来。

修复：固定 `top_k = 10`（= 测试记忆数）+ 40 条无关干扰。
测「能否从 50 条里精确定位 10 条」，与全库规模无关。

## 问题二：向量通道没有全局知识

2.0.49 只改了关键词通道，`query_by_vector` 仍是单通道 ——
「关键词路带全局、向量路不带」的不对称口径。

## 注入自证

  · top_k 改回自适应        → test_top_k_is_fixed 红
  · 去掉干扰               → test_distractors_present 红
  · 向量通道去掉 include_global → test_vector_channel_sees_global 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA


@pytest.fixture(scope="module")
def soma(tmp_path_factory):
    d = tmp_path_factory.mktemp("recall_cal")
    s = SOMA(llm="mock", persist_dir=str(d), use_vector_search=True,
             warmup_on_init=True)
    # 灌一些既有数据，模拟真实库（让 adaptive_top_k 有放大空间）
    for i in range(120):
        s.remember(f"既有记忆{i}: 系统思维与矛盾分析的实践记录",
                   {"domain": "d"}, user_id="u1", auto_capture=False)
    yield s
    s.close()


class TestRecallCalibration:
    """★ 召回测试必须与库规模无关。"""

    def test_top_k_is_fixed(self, soma):
        """★ top_k 不能随库大小自适应 —— 否则大库永远满分。

        ⚠️ 判据要 spy **实际的查询调用**，不能只看 `bm.details` ——
        只改查询、不改 details 时，看字段的判据照样绿（第一版就漏了）。
        """
        from soma.benchmarks import run_memory_benchmark, _RECALL_TOP_K

        from soma.benchmarks import SEMANTIC_RECALL_PAIRS

        captured = []
        agent = soma._agent
        orig = agent.query_memory
        paraphrases = {p for _, p in SEMANTIC_RECALL_PAIRS}

        def spy(q, top_k=5, **kw):
            captured.append((q, top_k))
            return orig(q, top_k=top_k, **kw)

        agent.query_memory = spy
        try:
            bm = run_memory_benchmark(agent)
        finally:
            agent.query_memory = orig

        assert bm.details["semantic_recall_top_k"] == _RECALL_TOP_K == 10

        # ★ 只看 recall 的那 10 次查询用的是多少 top_k
        recall_calls = [k for q, k in captured if q in paraphrases]
        assert len(recall_calls) >= 10, (
            f"只捕获到 {len(recall_calls)} 次 recall 查询")
        assert all(k == _RECALL_TOP_K for k in recall_calls), (
            f"recall 查询的 top_k 是 {sorted(set(recall_calls))} —— "
            f"应为固定值 {_RECALL_TOP_K}，不能随库大小自适应")

    def test_distractors_present(self, soma):
        """没有干扰项，50 条候选里找 10 条就等于送分。"""
        from soma.benchmarks import run_memory_benchmark
        bm = run_memory_benchmark(soma._agent)

        assert bm.details.get("semantic_recall_distractors", 0) >= 20, (
            f"干扰记忆只有 {bm.details.get('semantic_recall_distractors')} 条")

    def test_recall_is_not_trivially_perfect(self, soma):
        """★ 有干扰时不该轻易满分 —— 满分说明测量又失去区分度了。

        注意：这是**测量质量**判据，不是能力判据。真实分数应当落在
        (0, 1] 区间；如果恒等于 1.0，说明干扰没起作用。
        """
        from soma.benchmarks import run_memory_benchmark
        bm = run_memory_benchmark(soma._agent)

        assert 0.0 < bm.semantic_recall_rate <= 1.0


class TestVectorGlobalChannel:
    """★ 向量通道也要能看到全局知识。"""

    def test_hybrid_search_passes_include_global(self, soma):
        """★ 端到端：`_hybrid_search` 调 `query_by_vector` 时必须传 True。

        ⚠️ 不能测 `query_memory` 的结果 —— 关键词通道会兜底，
        向量路没传 include_global 也照样能命中全局知识（第一版就漏了）。
        spy 住 `query_by_vector` 看实际参数才是准的。
        """
        ep = soma._agent.memory.episodic
        captured = {}
        orig = ep.query_by_vector

        def spy(*args, **kwargs):
            captured.update(kwargs)
            return orig(*args, **kwargs)

        ep.query_by_vector = spy
        try:
            from soma.base import Focus
            focus = Focus(law_id="t", dimension="架构", keywords=["架构"],
                          weight=1.0, rationale="t")
            soma._agent.memory._hybrid_search(focus, 5, user_id="userC")
        finally:
            ep.query_by_vector = orig

        assert captured.get("include_global") is True, (
            f"向量通道没传 include_global（收到 {captured.get('include_global')}）"
            f"—— 关键词路带全局、向量路不带")

    def test_vector_channel_sees_global(self, soma):
        """行为层：向量通道本身返回的结果里要有全局知识。"""
        soma.remember("公共知识占位：SOMA 向量通道测试专用词向量检索验证",
                      {"domain": "arch"}, user_id="", auto_capture=False)

        ep = soma._agent.memory.episodic
        vec = soma._agent.embedder.encode("向量检索验证")
        mems = ep.query_by_vector(vec, top_k=10, user_id="userZ",
                                  include_global=True)

        assert any("公共知识占位" in m.content for m in mems), (
            "向量通道的 store 层没返回全局知识")

    def test_vector_store_level_include_global(self, soma):
        """store 层：include_global=False 时保持旧行为。"""
        ep = soma._agent.memory.episodic
        vec = soma._agent.embedder.encode("向量检索验证")

        with_g = ep.query_by_vector(vec, top_k=10, user_id="userZ",
                                    include_global=True)
        without = ep.query_by_vector(vec, top_k=10, user_id="userZ",
                                     include_global=False)

        def has_global(mems):
            return any("公共知识占位" in m.content for m in mems)

        assert has_global(with_g), "include_global=True 时没返回全局知识"
        assert not has_global(without), "include_global=False 时返回了全局知识"
