"""v2.0.45: 场景 evidence_ids 必须是真实记忆 id，不是 LLM 返回的序号。

## 这是个静默了很久的 bug

`SceneExtractor` 的 prompt 要求 `evidence_ids` 用「记忆序号如 1、2」，
但 `_parse_response` 直接把它原样存进了 `scenes.evidence_ids`。

实测（3 条记忆）：

    L1 真实 id:   c367fed3c0a14ce687635c4575221edd
    evidence_ids: ['1']        ← 序号

两层后果：

1. **场景与记忆的关联是断的** —— 从 L2 追不回任何 L1。
2. **`layered_compression()` 的覆盖率算错了** —— 它统计「evidence_ids
   去重后的个数」。9 条记忆产生序号 1~9，去重后 9 个，看起来像 100%；
   30 条（窗口 20）产生 1~20，去重 20 个，看起来像 67%。
   **那个 67% 不是覆盖率，是序号个数。**

## 注入自证

  · 不做序号映射            → TestMapping 红
  · 集成路径没接上          → TestIntegration 红
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.memory.capture import SceneExtractor, _map_evidence_ids


def _make_extractor(scenes_payload):
    """构造一个返回固定 JSON 的提取器。"""
    return SceneExtractor(
        llm_call=lambda prompt: json.dumps(scenes_payload, ensure_ascii=False))


MEMORIES = [
    {"id": "mem-aaa", "content": "记忆 A"},
    {"id": "mem-bbb", "content": "记忆 B"},
    {"id": "mem-ccc", "content": "记忆 C"},
]


class TestMapping:
    """直接测映射函数 —— 它在管道里（`_capture_locked`），不在 extractor 里。

    设计原因：映射是「LLM 输出 → 存储」的适配，必须对**任何**自定义
    extractor 都生效。放在 SceneExtractor.extract 里的话，换一个提取器
    就绕过了。
    """

    def test_ordinals_become_real_ids(self):
        """★ LLM 返回序号 → 必须映射成真实 id。"""
        scenes = [{"title": "场景", "summary": "概括", "evidence_ids": ["1", "3"]}]
        out = _map_evidence_ids(scenes, MEMORIES)
        assert out[0]["evidence_ids"] == ["mem-aaa", "mem-ccc"], out

    def test_real_ids_preserved(self):
        """模型直接返回 id 时不能破坏。"""
        scenes = [{"title": "场景", "summary": "s", "evidence_ids": ["mem-bbb"]}]
        out = _map_evidence_ids(scenes, MEMORIES)
        assert out[0]["evidence_ids"] == ["mem-bbb"]

    def test_unknown_ordinal_kept_as_is(self):
        """越界序号查不到就原样保留 —— 不静默丢弃证据。"""
        scenes = [{"title": "场景", "summary": "s", "evidence_ids": ["99"]}]
        out = _map_evidence_ids(scenes, MEMORIES)
        assert out[0]["evidence_ids"] == ["99"]

    def test_dedup_preserves_order(self):
        scenes = [{"title": "场景", "summary": "s", "evidence_ids": ["1", "1", "2"]}]
        out = _map_evidence_ids(scenes, MEMORIES)
        assert out[0]["evidence_ids"] == ["mem-aaa", "mem-bbb"]

    def test_empty_evidence(self):
        scenes = [{"title": "场景", "summary": "s", "evidence_ids": []}]
        out = _map_evidence_ids(scenes, MEMORIES)
        assert out[0]["evidence_ids"] == []

    def test_no_memories_is_safe(self):
        """没有记忆时不应崩。"""
        assert _map_evidence_ids([], []) == []


class TestIntegration:
    """端到端：capture 落库后 evidence_ids 是真实 id，覆盖率才算得对。"""

    @pytest.fixture
    def soma(self, tmp_path):
        import tempfile
        from soma import SOMA
        s = SOMA(llm="mock", persist_dir=tempfile.mkdtemp(),
                 use_vector_search=False)
        yield s
        s.close()

    def test_scene_records_real_ids(self, soma):
        """★ 用真实记忆跑一遍 capture，场景里存的必须是 L1 的 id。"""
        class _Extractor:
            """把全部记忆归到一个场景，evidence_ids 用序号（模拟真实 LLM）。"""
            def extract(self, memories, existing_titles):
                return [{
                    "title": "全部记忆", "summary": "概括",
                    "evidence_ids": [str(i + 1) for i in range(len(memories))],
                    "importance": 0.6,
                }]

        soma._scene_store  # 触发分层初始化
        soma._ensure_layered_memory()
        soma._capture_pipeline._scene_extractor = _Extractor()

        # 关掉自动捕获：否则 warmup 会在第 1 条就触发，场景批次不可控
        ids = [soma.remember(f"第{i}条内容", {"domain": "d"}, user_id="u1",
                             auto_capture=False)
               for i in range(3)]

        soma.capture_scenes(user_id="u1", force=True)

        scenes = soma._scene_store.get_scenes(user_id="u1", top_k=5)
        assert scenes, "没有场景"
        stored = scenes[0]["evidence_ids"]

        assert set(stored) == set(ids), (
            f"evidence_ids 不是真实记忆 id：{stored} vs {ids}")

        st = soma.layered_compression(user_id="u1")
        assert st["coverage"]["L1_covered"] == 3, (
            f"覆盖率算错了：{st['coverage']}")
