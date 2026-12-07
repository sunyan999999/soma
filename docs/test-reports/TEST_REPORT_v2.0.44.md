# SOMA v2.0.44 测试报告

## 版本
- **soma-wisdom 2.0.44**（模型名 provider 前缀自动补全 + 测试 LLM 隔离）
- 2026-12-05

## 本次变更

`SOMAConfig.llm_model` 默认是 `deepseek-chat`，而 litellm 要求
`deepseek/deepseek-chat` —— **默认配置接真实 LLM 必然失败**。

### 修复：`normalize_model_name(model, base_url="")`

| 输入 | 输出 |
|---|---|
| `deepseek-chat` | `deepseek/deepseek-chat` |
| `qwen-max` | `dashscope/qwen-max` |
| `moonshot-v1-8k` | `moonshot/moonshot-v1-8k` |
| `gpt-4o` / `claude-*` | 原样（litellm 能认） |
| 已带 `/` 或 `mock` | 原样 |
| 配了 `llm_base_url` | `openai/<model>` |

接入 `_do_llm_call` 与 `_do_causal_extraction` 两处。

### ★ 连锁发现：测试一直在尝试调真实 API

修好前缀后 `test_remember_nature_roundtrip` 挂了 —— 返回结果里出现了
`memory_type='scene'` 的 L2 场景。

原因：那个 fixture 没传 `llm`，默认 `deepseek-chat`。**以前 litellm 认不出，
调用静默失败 → 场景提取永远空 → 断言恰好通过。**

修复：
1. fixture 显式 `llm="mock"`
2. 新增 `tests/conftest.py`，全局移除 LLM 凭据环境变量
   （litellm 会自动读 `DEEPSEEK_API_KEY` 等）

否则测试套件在有 key 的机器上会真花钱调 API，结果依赖网络。

## 新增测试（+17）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_model_normalization.py` | 17 | 已知裸名补前缀（4）；已带前缀/`mock`/空串原样（5）；litellm 能识别的不动（3）；base_url 走 openai/（2）；**端到端传给 completion 的名字**（3） |

### 注入验证

```
删掉 deepseek 映射              → 4 条红（含 2 条端到端）
_do_llm_call 不调用 normalize   → 2 条端到端红
```

## 真实调用验证

```
SOMA(llm="deepseek-chat", llm_api_key=key)._agent._call_llm("只回复两个字：收到")
→ '收到'
```

默认模型名现在直接可用，无需手写 provider 前缀。

## 全量测试（3 轮）

```
1479 passed in 160.38s
1479 passed in 159.10s
1479 passed in 163.65s
```

原有 1462 + 新增 17 = 1479，**三轮零回归**。

## 状态

**已提交本地，未推送。**

## 需要下游注意

1. 升级后默认 `llm="deepseek-chat"` 能直接工作，不再需要写 `deepseek/` 前缀
2. 如果配置了 `llm_base_url`，模型名会自动走 `openai/` 前缀
3. 测试环境请显式 `llm="mock"`，不要依赖环境变量里的 key
