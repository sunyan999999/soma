"""v2.0.45: 捕获窗口改成增量游标。

## 问题（2.0.43 实测）

`_recent_memories_for_capture` 原来是：

    limit = max(warmup * 4, 20) = 20
    list_memories(order_by="recent", limit=20)

永远只看**最近 20 条**。一次性写入 30 条时，早写的 10 条永远进不了窗口，
之后越写越远，它们永久成为孤岛 —— 实测覆盖率 67%（20/30）。

## 修复

按 `rowid` 正序、从上次的游标继续。单次仍受 limit 约束，但**下一批接着
上次的位置**，而不是重新取最近 20 条。

## 注入自证

  · provider 仍取最近 N 条        → test_cursor_covers_all 红
  · 成功后不推进游标              → test_cursor_advances 红
  · 失败时也推进游标              → test_failure_does_not_advance 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma import SOMA


class _EchoExtractor:
    """把收到的全部记忆归成一个场景（evidence_ids 用序号，模拟真实 LLM）。"""

    def __init__(self):
        self.calls = []

    def extract(self, memories, existing_titles):
        self.calls.append(len(memories))
        return [{
            "title": f"批{len(memories)}",
            "summary": "概括",
            "evidence_ids": [str(i + 1) for i in range(len(memories))],
            "importance": 0.6,
        }]


class _FailingExtractor:
    def extract(self, memories, existing_titles):
        raise RuntimeError("模拟 LLM 失败")


@pytest.fixture
def soma(tmp_path):
    import tempfile
    s = SOMA(llm="mock", persist_dir=tempfile.mkdtemp(),
             use_vector_search=False)
    s._ensure_layered_memory()
    yield s
    s.close()


def _seed(soma, n, user_id="u1"):
    return [soma.remember(f"第{i}条情节内容", {"domain": "d"},
                          user_id=user_id, auto_capture=False)
            for i in range(n)]


class TestCursorBasics:
    def test_initial_cursor_is_zero(self, soma):
        assert soma._scene_store.capture_cursor("u1") == 0

    def test_provider_starts_from_cursor(self, soma):
        ids = _seed(soma, 3)
        mems = soma._recent_memories_for_capture("u1")
        assert [m["id"] for m in mems] == ids, "首次应返回全部（正序）"
        assert all("_rowid" in m for m in mems), "provider 必须带 _rowid"


class TestCursorAdvances:
    def test_cursor_advances_after_success(self, soma):
        soma._capture_pipeline._scene_extractor = _EchoExtractor()
        _seed(soma, 3)

        assert soma._scene_store.capture_cursor("u1") == 0
        soma.capture_scenes(user_id="u1", force=True)

        assert soma._scene_store.capture_cursor("u1") > 0, "成功后游标没推进"

    def test_provider_skips_processed(self, soma):
        """★ 推进后不能再返回已处理的记忆。"""
        soma._capture_pipeline._scene_extractor = _EchoExtractor()
        _seed(soma, 3)
        soma.capture_scenes(user_id="u1", force=True)

        again = soma._recent_memories_for_capture("u1")
        assert again == [], f"重复返回已处理记忆：{again}"


class TestCoverage:
    def test_cursor_covers_all(self, soma):
        """★ 30 条分两批处理，最终必须全覆盖（原来卡在 20/30）。"""
        ext = _EchoExtractor()
        soma._capture_pipeline._scene_extractor = ext
        _seed(soma, 30)

        soma.capture_scenes(user_id="u1", force=True)
        first = soma.layered_compression(user_id="u1")
        assert first["coverage"]["L1_covered"] == 20, first["coverage"]
        assert ext.calls[0] == 20, "单次上限应仍是 20"

        soma.capture_scenes(user_id="u1", force=True)
        second = soma.layered_compression(user_id="u1")
        assert second["coverage"]["L1_covered"] == 30, (
            f"第二批没覆盖剩余：{second['coverage']}")
        assert ext.calls[1] == 10, f"第二批应只有 10 条：{ext.calls}"

    def test_empty_extract_still_advances(self, soma):
        """LLM 说这批没场景，也算看过 —— 否则每次重复喂同一批。"""
        class _Empty:
            def extract(self, memories, existing_titles):
                return []

        soma._capture_pipeline._scene_extractor = _Empty()
        _seed(soma, 5)

        soma.capture_scenes(user_id="u1", force=True)
        assert soma._scene_store.capture_cursor("u1") > 0
        assert soma._recent_memories_for_capture("u1") == []


class TestFailure:
    def test_failure_does_not_advance(self, soma):
        """★ LLM 失败时不能推进 —— 否则这批记忆永远丢了。"""
        soma._capture_pipeline._scene_extractor = _FailingExtractor()
        ids = _seed(soma, 3)

        soma.capture_scenes(user_id="u1", force=True)

        assert soma._scene_store.capture_cursor("u1") == 0, (
            "失败却推进了游标 —— 这批记忆再也不会被处理")
        again = soma._recent_memories_for_capture("u1")
        assert [m["id"] for m in again] == ids, "失败后应能重试同一批"

    def test_retry_succeeds_after_failure(self, soma):
        """失败后换成正常提取器，重试应成功。"""
        soma._capture_pipeline._scene_extractor = _FailingExtractor()
        _seed(soma, 3)
        soma.capture_scenes(user_id="u1", force=True)
        assert soma._scene_store.capture_cursor("u1") == 0

        soma._capture_pipeline._scene_extractor = _EchoExtractor()
        soma.capture_scenes(user_id="u1", force=True)

        assert soma._scene_store.capture_cursor("u1") > 0
        st = soma.layered_compression(user_id="u1")
        assert st["coverage"]["L1_covered"] == 3
