"""v2.0.48: `reason()` 必须按 user_id 隔离记忆 —— P0 安全修复。

## 问题

```python
def reason(self, problem, user_id="", ...):
    ...
    activated = self._agent.hub.activate(foci)   # ← user_id 丢了
```

`reason()` 收了 `user_id` 却只用于后面的记账，**激活这一步对所有用户做无
差别召回** —— 跨用户的记忆会被注入 prompt。

## 下游踩过的代价（零熵智库 2026-12-06 报告）

他们在 2026-08-24 自己打了这个补丁。2.0.46 用裸
`pip install --force-reinstall` 升级时**补丁被冲掉**：

- `reason()` 又变成跨用户取记忆并注入 prompt
- 运维盯盘连报 3 次才发现
- **暴露窗口约 13 小时**

这就是「下游靠打补丁修上游的安全缺陷」的代价：每次升级都要重打，
漏打的后果是数据泄露。修在上游，所有下游都不用再维护这份补丁。

## 注入自证

  · 去掉 `user_id=user_id` → test_passes_user_id 红
  · 同上                  → test_does_not_leak_other_users 红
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


class TestUserIsolation:
    def test_passes_user_id(self, soma):
        """★ 白盒：`reason()` 调 activate 时必须把 user_id 传下去。"""
        captured = {}
        orig = soma._agent.hub.activate

        def spy(foci, **kwargs):
            captured.update(kwargs)
            return orig(foci, **kwargs)

        soma._agent.hub.activate = spy
        try:
            soma.reason("测试问题", user_id="userA", use_llm=False)
        finally:
            soma._agent.hub.activate = orig

        assert captured.get("user_id") == "userA", (
            f"reason() 没把 user_id 传给 activate（收到 {captured}）—— "
            f"会跨用户召回记忆并注入 prompt")

    def test_does_not_leak_other_users(self, soma):
        """★ 黑盒：A 有记忆、B 没有，B 的 reason 不该激活 A 的任何记忆。"""
        for i in range(5):
            soma.remember(f"用户A的私密健康记录第{i}条：最近失眠严重",
                          {"domain": "健康"}, user_id="userA",
                          auto_capture=False)

        result_b = soma.reason("失眠怎么办", user_id="userB", use_llm=False)
        assert result_b["memories"] == 0, (
            f"userB 激活了 {result_b['memories']} 条记忆 —— 它们属于 userA")

    def test_own_memories_still_activated(self, soma):
        """隔离不能过头：自己的记忆要照常召回。"""
        for i in range(5):
            soma.remember(f"用户B的健康记录第{i}条：最近失眠严重",
                          {"domain": "健康"}, user_id="userB",
                          auto_capture=False)

        result = soma.reason("失眠", user_id="userB", use_llm=False)
        assert result["memories"] > 0, "自己的记忆没被召回 —— 隔离做过头了"

    def test_empty_user_id_still_works(self, soma):
        """user_id 留空（单租户常态）不应报错。"""
        soma.remember("单租户记忆：架构评审记录", {"domain": "工作"},
                      auto_capture=False)
        result = soma.reason("架构", use_llm=False)
        assert isinstance(result, dict) and "memories" in result


class TestOtherEntryPoints:
    """其它入口本来就在传，这里锁住防回归。"""

    def test_chat_passes_user_id(self, soma):
        captured = {}
        orig = soma._agent.hub.activate

        def spy(foci, **kwargs):
            captured.update(kwargs)
            return orig(foci, **kwargs)

        soma._agent.hub.activate = spy
        try:
            soma.chat("测试", user_id="userC")
        finally:
            soma._agent.hub.activate = orig

        assert captured.get("user_id") == "userC"


class TestDoctor:
    """v2.0.48：`soma doctor` 自检 —— 下游升级后一条命令确认隔离还在。"""

    def test_doctor_reports_ok(self, soma):
        d = soma.doctor()
        assert d["ok"] is True, d
        assert d["checks"]["reason_forwards_user_id"] is True
        assert "source_version" in d

    def test_doctor_detects_regression(self, soma, monkeypatch):
        """★ 注入：reason 不传 user_id 时，doctor 必须报 false。"""
        from soma import SOMA as _SOMA

        def _bad_reason(self, problem, user_id="", use_llm="auto",
                        _foci=None, _activated=None):
            # 复现 2.0.47 的 bug：签名有 user_id，调用没传
            self._agent.hub.activate(self._agent.decompose(problem))
            return {"memories": 0}

        monkeypatch.setattr(_SOMA, "reason", _bad_reason)

        d = soma.doctor()

        assert d["ok"] is False, "doctor 没能发现隔离回退"
        assert d["checks"]["reason_forwards_user_id"] is False, d
