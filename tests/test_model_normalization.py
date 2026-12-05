"""v2.0.44: 模型名的 provider 前缀补全。

## 背景（2.0.43 做分层实验时踩到）

litellm 要求 `<provider>/<model>` 形式，但只认得出部分裸模型名：

    gpt-4o        → openai      ✓ 能识别
    claude-*      → anthropic   ✓ 能识别
    deepseek-chat → 报错 "LLM Provider NOT provided"
    qwen-max      → 报错
    moonshot-*    → 报错

而 `SOMAConfig.llm_model` 的**默认值正是 `deepseek-chat`** ——
默认配置接真实 LLM 必然失败，且报错信息看不出原因。

## 规则

  1. 已含 `/` 或为内部 `mock` → 原样
  2. 配了 `llm_base_url` → `openai/<model>`（自定义端点走 OpenAI 兼容）
  3. 否则按已知裸名前缀映射到原生 provider
  4. 都不匹配 → 原样（保持既有行为）

## 注入自证

  · 删掉 deepseek 映射        → test_deepseek_prefixed / 集成判据红
  · 有 base_url 时不改成 openai/ → test_base_url_wins 红
  · 把已带前缀的名字再补一次   → test_already_prefixed 红
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from soma.config import normalize_model_name


class TestNormalize:
    @pytest.mark.parametrize("raw,expected", [
        ("deepseek-chat", "deepseek/deepseek-chat"),
        ("deepseek-reasoner", "deepseek/deepseek-reasoner"),
        ("qwen-max", "dashscope/qwen-max"),
        ("moonshot-v1-8k", "moonshot/moonshot-v1-8k"),
    ])
    def test_known_bare_names_get_prefix(self, raw, expected):
        assert normalize_model_name(raw) == expected

    @pytest.mark.parametrize("raw", [
        "deepseek/deepseek-chat",
        "openai/gpt-4o",
        "ollama/llama3",
        "mock",
        "",
    ])
    def test_already_valid_untouched(self, raw):
        """已带前缀 / 内部 mock / 空串 —— 一律原样，不能重复补。"""
        assert normalize_model_name(raw) == raw

    @pytest.mark.parametrize("raw", ["gpt-4o", "claude-sonnet-4-5", "some-unknown-model"])
    def test_litellm_recognized_untouched(self, raw):
        """litellm 自己能识别的裸名不要动 —— 加了前缀反而可能改变路由。"""
        assert normalize_model_name(raw) == raw

    def test_base_url_wins(self):
        """★ 配了自定义端点时，走 OpenAI 兼容协议而不是原生 provider。

        vLLM / Ollama / 智谱 / 多数国产兼容端点都是这个套路。
        """
        got = normalize_model_name("qwen-max", "http://localhost:8000/v1")
        assert got == "openai/qwen-max"

    def test_base_url_with_already_prefixed(self):
        """已有前缀时不叠加 base_url 规则。"""
        got = normalize_model_name("dashscope/qwen-max", "http://x/v1")
        assert got == "dashscope/qwen-max"


class TestPassedToLiteLLM:
    """集成：真正传给 completion 的 model 字符串。"""

    @pytest.fixture
    def agent(self, tmp_path):
        import tempfile
        from soma import SOMA
        s = SOMA(llm="deepseek-chat", llm_api_key="test-key",
                 persist_dir=tempfile.mkdtemp(), use_vector_search=False)
        yield s._agent
        s.close()

    def _patch_completion(self, monkeypatch):
        captured = {}

        class _Msg:
            content = "ok"

        class _Choice:
            message = _Msg()

        class _Resp:
            choices = [_Choice()]
            usage = None

        def fake_completion(**kwargs):
            captured.update(kwargs)
            return _Resp()

        import soma.agent as agent_mod
        monkeypatch.setattr(agent_mod, "completion", fake_completion)
        return captured

    def test_do_llm_call_passes_prefixed_model(self, agent, monkeypatch):
        """★ 端到端：`_do_llm_call` 交给 litellm 的必须是带前缀的名字。

        只测 normalize_model_name 不够 —— 接线断了照样绿。
        """
        captured = self._patch_completion(monkeypatch)
        agent._do_llm_call("测试模型名规范化-甲")
        assert captured["model"] == "deepseek/deepseek-chat", captured

    def test_causal_extraction_also_prefixed(self, agent, monkeypatch):
        captured = self._patch_completion(monkeypatch)
        agent._do_causal_extraction("测试模型名规范化-乙")
        assert captured["model"] == "deepseek/deepseek-chat", captured

    def test_base_url_route_used(self, monkeypatch, tmp_path):
        import tempfile
        from soma import SOMA
        s = SOMA(llm="qwen-max", llm_api_key="k",
                 llm_base_url="http://localhost:8000/v1",
                 persist_dir=tempfile.mkdtemp(), use_vector_search=False)
        try:
            captured = self._patch_completion(monkeypatch)
            s._agent._do_llm_call("测试模型名规范化-丙")
            assert captured["model"] == "openai/qwen-max", captured
        finally:
            s.close()
