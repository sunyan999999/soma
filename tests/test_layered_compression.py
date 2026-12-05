"""v2.0.43: 分层压缩的度量。

> 「为道日损。损之又损，以至于无为。」——《道德经》48 章

L1（情节）→ L2（场景）→ L3（画像）是一条压缩链，但此前没有任何指标
能说明压缩是否真的发生。没有度量就直接「损」，等于蒙着眼睛删数据。

这一版只度量、不删数据。

## 注入自证

  · coverage 恒为 0                     → TestCoverage 红
  · 压缩比恒为 0                        → TestCompressionRatio 红
  · 不区分「未被覆盖」与「未开始」        → TestNote 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.config import SOMAConfig
from soma.memory.core import MemoryCore
from soma.memory.profile import ProfileStore
from soma.memory.scene import SceneStore


@pytest.fixture
def core(tmp_path):
    cfg = SOMAConfig(episodic_persist_dir=tmp_path / "data")
    scenes = SceneStore(tmp_path / "scenes")
    profiles = ProfileStore(tmp_path / "profiles")
    mc = MemoryCore(cfg, scene_store=scenes, profile_store=profiles)
    yield mc
    mc.close()


def _seed_l1(mc, n, user_id="u1"):
    """直接写情节层，绕开 capture 管道，保证计数可控。"""
    ids = []
    for i in range(n):
        ids.append(mc.episodic.add(
            f"第{i}条情节记忆内容", {"domain": "d"},
            importance=0.6, user_id=user_id))
    return ids


class TestEmptyState:
    def test_no_memories(self, core):
        st = core.layered_compression_stats(user_id="u1")

        assert st["tiers"] == {"L1": 0, "L2": 0, "L3": 0}
        assert st["coverage"]["L1_rate"] == 0.0
        assert st["compression_ratio"]["L1_to_L2"] == 0.0

    def test_l1_without_scenes(self, core):
        """有记忆但没场景 —— 要明确说「提炼还没开始」。"""
        _seed_l1(core, 6)

        st = core.layered_compression_stats(user_id="u1")

        assert st["tiers"]["L1"] == 6
        assert st["tiers"]["L2"] == 0
        assert st["coverage"]["L1_covered"] == 0
        assert "尚未被任何场景概括" in st["note"]

    def test_mock_mode_explained(self, tmp_path):
        """★ mock 模式下 L2 永远为 0 —— 必须说明这是预期，不是故障。

        `SceneExtractor._default_extract` 在无 LLM 时返回空列表，
        CLI（SOMA_LLM 默认 mock）、测试、benchmark 都走这条路。
        不说明的话，用户看到「L1=1078, L2=0」会以为分层坏了。
        """
        cfg = SOMAConfig(episodic_persist_dir=tmp_path / "mock",
                         llm_model="mock")
        mc = MemoryCore(cfg, scene_store=SceneStore(tmp_path / "ms"),
                        profile_store=ProfileStore(tmp_path / "mp"))
        try:
            _seed_l1(mc, 5)
            st = mc.layered_compression_stats(user_id="u1")
            assert "mock" in st["note"], st["note"]
            assert "预期行为" in st["note"], st["note"]
        finally:
            mc.close()


class TestCoverage:
    def test_partial_coverage(self, core):
        """★ 被场景引用的 L1 才算 covered。"""
        ids = _seed_l1(core, 10)
        core.scene_store.add_scene(
            user_id="u1", title="场景A", summary="概括了前四条",
            evidence_ids=ids[:4], importance=0.7,
        )

        st = core.layered_compression_stats(user_id="u1")

        assert st["coverage"]["L1_covered"] == 4, st
        assert st["coverage"]["L1_uncovered"] == 6
        assert st["coverage"]["L1_rate"] == 0.4

    def test_multiple_scenes_union(self, core):
        """多个场景的引用要求并集，重复引用不重复计。"""
        ids = _seed_l1(core, 8)
        core.scene_store.add_scene(
            user_id="u1", title="A", summary="s", evidence_ids=ids[:3])
        core.scene_store.add_scene(
            user_id="u1", title="B", summary="s", evidence_ids=ids[2:5])

        st = core.layered_compression_stats(user_id="u1")

        assert st["coverage"]["L1_covered"] == 5, st  # ids[0..4]

    def test_l3_covers_l2(self, core):
        ids = _seed_l1(core, 6)
        scene_id = core.scene_store.add_scene(
            user_id="u1", title="A", summary="s", evidence_ids=ids[:3])
        core.profile_store.upsert_entry(
            user_id="u1", trait_type="preference", trait_key="k",
            trait_value="v", confidence=0.8, source_scene_ids=[scene_id],
        )

        st = core.layered_compression_stats(user_id="u1")

        assert st["tiers"]["L3"] == 1
        assert st["coverage"]["L2_covered_by_L3"] == 1
        assert st["coverage"]["L2_rate"] == 1.0


class TestCompressionRatio:
    def test_ratio_computed(self, core):
        ids = _seed_l1(core, 20)
        core.scene_store.add_scene(
            user_id="u1", title="A", summary="s", evidence_ids=ids)
        core.scene_store.add_scene(
            user_id="u1", title="B", summary="s", evidence_ids=ids[:2])

        st = core.layered_compression_stats(user_id="u1")

        assert st["compression_ratio"]["L1_to_L2"] == 10.0, st

    def test_no_division_by_zero(self, core):
        _seed_l1(core, 3)
        st = core.layered_compression_stats(user_id="u1")
        assert st["compression_ratio"]["L1_to_L2"] == 0.0
        assert st["compression_ratio"]["L2_to_L3"] == 0.0


class TestNote:
    def test_low_coverage_note(self, core):
        """覆盖率高/低要说清楚，不能只给数字。"""
        ids = _seed_l1(core, 100)
        core.scene_store.add_scene(
            user_id="u1", title="A", summary="s", evidence_ids=ids[:10])

        st = core.layered_compression_stats(user_id="u1")

        assert "孤岛" in st["note"], st["note"]
        assert "90" in st["note"], st["note"]

    def test_healthy_state_note(self, core):
        ids = _seed_l1(core, 10)
        scene_id = core.scene_store.add_scene(
            user_id="u1", title="A", summary="s", evidence_ids=ids)
        core.profile_store.upsert_entry(
            user_id="u1", trait_type="preference", trait_key="k", trait_value="v",
            confidence=0.9, source_scene_ids=[scene_id])

        st = core.layered_compression_stats(user_id="u1")

        assert "压缩" in st["note"]
        assert st["coverage"]["L1_rate"] == 1.0


class TestFacade:
    def test_soma_exposes_method(self):
        import soma
        assert hasattr(soma.SOMA, "layered_compression")
