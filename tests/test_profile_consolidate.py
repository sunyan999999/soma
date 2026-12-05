"""v2.0.46: L3 画像的语义收敛。

## 背景

2.0.45 实测（100 条记忆，真实 LLM）：`L3=25 > L2=23`，压缩比 0.9:1。
画像在堆积而不是提炼 —— `upsert_entry` 按 `(user_id, trait_type, trait_key)`
精确去重，而 `trait_key` 是 LLM 自由措辞。

## 阈值为什么是 0.92

实测（真 embedder）发现**同话题不同特征的相似度可能比同一特征的不同措辞还高**：

    0.754  不应合并  写作习惯：先列大纲 | 写作习惯：边写边改
    0.722  不应合并  架构偏好：清晰边界 | 架构偏好：性能优先
    0.699  应合并    架构风格偏好：清晰边界 | 对系统边界的重视：清晰边界优先

所以阈值收紧到 0.92：只合并措辞几乎相同的。低阈值会把
「偏好清晰边界」和「偏好性能优先」并掉 —— 那是信息，不是冗余。

## 注入自证

  · 阈值恒为 0 → test_similar_merged 红（会全合并）
  · 阈值恒为 1 → test_similar_merged 红（不会合并）
  · 忽略 trait_type → test_different_type_not_merged 红
  · dry_run 改库 → test_dry_run_no_change 红
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.memory.profile import ProfileStore
from soma.profile_consolidate import (
    DEFAULT_THRESHOLD,
    consolidate_profiles,
    rollback_profiles,
)


class FixedEmbedder:
    """按文本返回预设向量，让相似度完全可控。"""

    def __init__(self, vectors):
        self.vectors = vectors

    def encode(self, text):
        if text not in self.vectors:
            # 未预设的文本给一个正交向量，保证与其它都不相似
            v = [0.0] * 8
            v[hash(text) % 8] = 1.0
            return v
        return self.vectors[text]


# 二维向量，余弦就是归一化后的点积
V_SAME = [1.0, 0.0]                    # 基准
V_SIMILAR = [0.95, 0.312]              # cos ≈ 0.95
V_DIFFERENT = [0.72, 0.694]            # cos ≈ 0.72


@pytest.fixture
def store(tmp_path):
    s = ProfileStore(tmp_path / "profiles")
    yield s
    s.close()


def _add(store, trait_type, key, value, confidence=0.6, evidence=None,
         scenes=None, user_id="u1"):
    return store.upsert_entry(
        trait_type=trait_type, trait_key=key, trait_value=value,
        confidence=confidence, evidence_ids=evidence or [],
        source_scene_ids=scenes or [], user_id=user_id,
    )


def _emb(mapping):
    return FixedEmbedder(mapping)


class TestMerging:
    def test_similar_merged(self, store):
        """★ 措辞几乎相同（cos 0.95 > 0.92）→ 合并。"""
        _add(store, "preference", "架构风格偏好", "清晰边界",
             evidence=["e1"], scenes=["s1"])
        _add(store, "preference", "对系统边界的重视", "边界要清楚",
             evidence=["e2"], scenes=["s2"])

        emb = _emb({
            "架构风格偏好：清晰边界": V_SAME,
            "对系统边界的重视：边界要清楚": V_SIMILAR,
        })
        out = consolidate_profiles(store, emb, dry_run=False, backup_dir="/tmp/pc1")
        assert out["merged"] == 1, out

        entries = store.get_entries(user_id="u1")
        assert len(entries) == 1
        # 证据链取并集（get_entries 返回的已是 list）
        assert set(entries[0]["evidence_ids"]) == {"e1", "e2"}
        assert set(entries[0]["source_scene_ids"]) == {"s1", "s2"}

    def test_different_feature_not_merged(self, store):
        """★ 同话题不同特征（cos 0.72 < 0.92）→ 不合并。

        「偏好清晰边界」和「偏好性能优先」语义接近，但描述人格的不同侧面。
        合并了就丢信息 —— 这是本版最重要的安全边界。
        """
        _add(store, "preference", "架构风格偏好", "清晰边界")
        _add(store, "preference", "架构性能偏好", "性能优先")

        emb = _emb({
            "架构风格偏好：清晰边界": V_SAME,
            "架构性能偏好：性能优先": V_DIFFERENT,
        })
        out = consolidate_profiles(store, emb, dry_run=False, backup_dir="/tmp/pc2")
        assert out["merged"] == 0, out
        assert len(store.get_entries(user_id="u1")) == 2

    def test_different_type_not_merged(self, store):
        """★ 不同 trait_type 即使向量相同也不合并。"""
        _add(store, "preference", "同一句话A", "X")
        _add(store, "habit", "同一句话B", "X")

        emb = _emb({"同一句话A：X": V_SAME, "同一句话B：X": V_SIMILAR})
        out = consolidate_profiles(store, emb, dry_run=False, backup_dir="/tmp/pc3")
        assert out["merged"] == 0, out

    def test_cross_user_not_merged(self, store):
        """★ 跨用户绝不能合并 —— A 的画像并进 B 的账上是灾难。"""
        _add(store, "preference", "A", "x", user_id="u1")
        _add(store, "preference", "B", "y", user_id="u2")

        emb = _emb({"A：x": V_SAME, "B：y": V_SIMILAR})
        out = consolidate_profiles(store, emb, dry_run=False, backup_dir="/tmp/pc_users")

        assert out["merged"] == 0, out
        assert len(store.get_entries(user_id="u1")) == 1
        assert len(store.get_entries(user_id="u2")) == 1

    def test_keeps_highest_confidence(self, store):
        _add(store, "preference", "A", "x", confidence=0.4)
        _add(store, "preference", "B", "y", confidence=0.9)

        emb = _emb({"A：x": V_SAME, "B：y": V_SIMILAR})
        consolidate_profiles(store, emb, dry_run=False, backup_dir="/tmp/pc4")

        entries = store.get_entries(user_id="u1")
        assert len(entries) == 1
        assert entries[0]["trait_value"] == "y", "应保留 confidence 更高的"


class TestSafety:
    def test_dry_run_no_change(self, store):
        _add(store, "preference", "A", "x")
        _add(store, "preference", "B", "y")

        emb = _emb({"A：x": V_SAME, "B：y": V_SIMILAR})
        out = consolidate_profiles(store, emb, dry_run=True)

        assert out["merged"] == 1
        assert len(store.get_entries(user_id="u1")) == 2, "dry_run 改了库"
        assert out["backup_path"] is None

    def test_requires_embedder(self, store):
        _add(store, "preference", "A", "x")
        out = consolidate_profiles(store, None, dry_run=False)
        assert "error" in out
        assert len(store.get_entries(user_id="u1")) == 1, "没有 embedder 却动了库"

    def test_empty_is_noop(self, store):
        out = consolidate_profiles(store, _emb({}), dry_run=False)
        assert out["scanned"] == 0 and out["merged"] == 0

    def test_backup_failure_aborts(self, store, tmp_path):
        _add(store, "preference", "A", "x")
        _add(store, "preference", "B", "y")
        blocker = tmp_path / "blocked"
        blocker.write_text("not a dir", encoding="utf-8")

        emb = _emb({"A：x": V_SAME, "B：y": V_SIMILAR})
        out = consolidate_profiles(store, emb, dry_run=False,
                                   backup_dir=str(blocker))

        assert "error" in out
        assert len(store.get_entries(user_id="u1")) == 2, "备份失败却改了库"

    def test_rollback_restores(self, store, tmp_path):
        _add(store, "preference", "A", "x", evidence=["e1"])
        _add(store, "preference", "B", "y", evidence=["e2"])

        emb = _emb({"A：x": V_SAME, "B：y": V_SIMILAR})
        out = consolidate_profiles(store, emb, dry_run=False,
                                   backup_dir=str(tmp_path / "bk"))
        assert len(store.get_entries(user_id="u1")) == 1

        rollback_profiles(store, out["backup_path"])
        assert len(store.get_entries(user_id="u1")) == 2


class TestDefaults:
    def test_threshold_is_conservative(self):
        """默认阈值必须高于「同话题不同特征」的实测相似度（0.75）。"""
        assert DEFAULT_THRESHOLD >= 0.9, (
            f"阈值 {DEFAULT_THRESHOLD} 太低 —— 0.75 的「清晰边界 vs 性能优先」会被误并")
