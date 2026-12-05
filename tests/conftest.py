"""全局测试配置。

## v2.0.44：测试不碰真实 LLM

以前测试套件里大量 `SOMA(...)` 没传 `llm`，默认是 `deepseek-chat`。
那时 litellm 认不出这个裸模型名，调用**静默失败**，所以从来没人发现
「测试其实在尝试调真实 API」。

2.0.44 补了 provider 前缀后，这些调用会真的成功 —— 只要有 API key 在
环境变量里（litellm 自己会读 `DEEPSEEK_API_KEY` 等）：

  · 测试变慢（每次 capture 都是一次真实请求）
  · 花钱
  · 结果依赖网络和模型输出，不再确定
  · 分层管道开始产出 L2，打乱一批「只有 episodic 会被召回」的假设

`test_facade_passthrough` 就是这么挂的。

所以在全局把常见 provider 的 key 清掉：测试要么显式 `llm="mock"`，
要么显式 monkeypatch `completion`（见 `test_model_normalization.py`）。
"""
import pytest

_LLM_KEY_ENVS = (
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "DASHSCOPE_API_KEY",
    "MOONSHOT_API_KEY",
    "ZHIPUAI_API_KEY",
    "SOMA_LLM_API_KEY",
)


@pytest.fixture(autouse=True)
def _isolate_real_llm(monkeypatch):
    """默认移除真实 LLM 凭据，保证测试确定性且不产生费用。

    需要真实调用的测试应当显式 monkeypatch `soma.agent.completion`
    （推荐），而不是依赖环境变量。
    """
    for key in _LLM_KEY_ENVS:
        monkeypatch.delenv(key, raising=False)
    yield
