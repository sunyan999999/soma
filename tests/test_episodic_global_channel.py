"""v2.0.49: 情节记忆的全局知识通道。

## 问题

语义三元组在 2.0.33 就支持 `include_global`，但**情节记忆的检索路径一直
是单通道** —— `search_utils.py` 三处 SQL 都只有 `user_id = ?`。

后果：`user_id=''` 的公共知识库，对带 user_id 的查询**完全不可见**。

下游（零熵智库）为此自己打了补丁，并在 2.0.48 指出：

> 删掉整套补丁，公共知识库（user_id='' 的文档）会从所有用户的检索里消失 ——
> 这正是 2026-08-24 那次「隔离修太狠、知识检索也跟着没了」的老问题。

## 修复

`search_utils` 的三条路径（FTS / LIKE / 纯 LIKE）都加 `include_global`；
`MemoryCore.query` 的四处调用传 `True`。

## 注入自证

  · 三处 SQL 去掉 `OR ''`  → TestGlobalVisible 全红
  · `MemoryCore` 不传 True  → TestGlobalVisible 全红
  · 把隔离去掉             → TestIsolationPreserved 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA


@pytest.fixture
def soma(tmp_path):
    s = SOMA(llm="mock", persist_dir=str(tmp_path / "data"),
             use_vector_search=False)
    yield s
    s.close()


def _seed(soma):
    soma.remember("公共知识：SOMA 的架构原则是单一二进制零依赖",
                  {"domain": "架构"}, user_id="", auto_capture=False)
    soma.remember("用户A的私人记录：SOMA 项目由我负责",
                  {"domain": "工作"}, user_id="userA", auto_capture=False)
    soma.remember("用户B的私人记录：SOMA 的部署由我操心",
                  {"domain": "工作"}, user_id="userB", auto_capture=False)


class TestGlobalVisible:
    def test_global_visible_to_all_users(self, soma):
        """★ 公共知识（user_id=''）对任何用户的查询都应可见。"""
        _seed(soma)

        for uid in ("userA", "userB", "userC"):
            hits = soma.query_memory("SOMA 架构", user_id=uid, top_k=5)
            assert any("公共知识" in h["content"] for h in hits), (
                f"{uid} 看不到公共知识 —— 全局通道没生效")

    def test_short_keyword_path(self, soma):
        """短词走 LIKE 路径，也要支持全局。"""
        _seed(soma)
        hits = soma.query_memory("架构", user_id="userC", top_k=5)
        assert any("公共知识" in h["content"] for h in hits), (
            "短关键词路径没走全局通道")

    def test_store_level_include_global(self, soma):
        """直接调 store 层，`include_global=True` / `False` 行为要不同。"""
        _seed(soma)
        ep = soma._agent.memory.episodic

        with_g = ep.query_by_keywords(["SOMA", "架构"], top_k=5,
                                      user_id="userC", include_global=True)
        without = ep.query_by_keywords(["SOMA", "架构"], top_k=5,
                                       user_id="userC", include_global=False)

        assert any("公共知识" in m.content for m in with_g)
        assert not any("公共知识" in m.content for m in without), (
            "include_global=False 时不该返回全局知识 —— 默认行为要保持兼容")


class TestIsolationPreserved:
    def test_users_still_isolated(self, soma):
        """★ 全局通道不能把隔离打穿。"""
        _seed(soma)

        a_hits = [h["content"] for h in
                  soma.query_memory("SOMA 项目 部署", user_id="userA", top_k=5)]
        b_hits = [h["content"] for h in
                  soma.query_memory("SOMA 项目 部署", user_id="userB", top_k=5)]

        assert any("用户A的私人" in c for c in a_hits)
        assert not any("用户B的私人" in c for c in a_hits), f"A 看到了 B 的记忆:{a_hits}"
        assert any("用户B的私人" in c for c in b_hits)
        assert not any("用户A的私人" in c for c in b_hits), f"B 看到了 A 的记忆:{b_hits}"

    def test_no_user_id_unaffected(self, soma):
        """user_id 留空时行为不变（本来就不过滤）。"""
        _seed(soma)
        hits = soma.query_memory("SOMA", top_k=10)
        assert len(hits) >= 1
