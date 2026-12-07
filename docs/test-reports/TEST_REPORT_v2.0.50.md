# SOMA v2.0.50 测试报告（稳定版）

## 版本
- **soma-wisdom 2.0.50**
- 2026-12-07

## 定位

这是准备长期运行一版的**稳定版**，测试按 5 轮跑。

## 本次变更

### ★ 修复 1：memory 99.8 是口径断点，不是能力提升

DSH 在 2.0.49 验证时发现 memory 从 79.2 跳到 99.8。根因是 2.0.49 的
「基准隔离」修复：

```
2.0.48 前：测试记忆混在全局区，候选 33,000 条，top_k=50 → 0.15%
2.0.49  ：测试记忆在 _benchmark 区，候选 1,592 条，top_k 仍 50 → 3.1%
```

候选集缩 20 倍，必然命中。更根本的是 `adaptive_top_k` 随库增长放大到 50，
**大库永远满分**。

修法：固定 `top_k=10` + 40 条干扰记忆，测「从 50 条里精确定位 10 条」，
与库规模无关。

### 修复 2：向量通道补齐 include_global

2.0.49 只改了关键词通道，`query_by_vector` 仍是单通道。
四层（filter_clause / exact_filtered / similarity_search / query_by_vector）
加参数，`_hybrid_search` 传 True。

### 文档

`docs/guides/operations_zh.md` 新增「四、读懂 memory 维度分数」，
说明 2.0.49/2.0.50 之间的口径断点。

## 新增测试（+6）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_benchmark_recall_calibration.py` | 6 | spy 实际查询确认固定 top_k；干扰 ≥20 条；recall 不平凡满分；spy query_by_vector 确认 include_global；向量 store 层行为；不泄露他人记忆 |

### 注入验证

```
top_k 改回自适应                    → test_top_k_is_fixed 红
_hybrid_search 去掉 include_global  → test_hybrid_search_passes_include_global 红
```

> 两条判据第一版都写错了：一条只看 `bm.details` 字段，一条走 `query_memory`
> 被关键词通道兜底。改成 spy 实际调用后才抓到注入。

## 全量测试（5 轮）

```
1541 passed in 175.83s
1541 passed in 186.67s
1541 passed in 169.66s
1541 passed in 169.86s
1541 passed in 158.07s
```

原有 1535 + 新增 6 = 1541，**五轮零回归**。

## 状态

- 已提交本地，**未推送**
- wheel 投递 `packages/`

## 下游验证重点（稳定版）

1. **memory 分会变**：新的 recall 口径与库规模无关，可能低于 2.0.49 的 99.8
2. **口径**：2.0.49 的 90.0 不可与 2.0.50 直接比
3. **向量通道**：现在也带全局知识，召回构成再看一次
4. 装上去之后如果长期无异常，这版可以作为稳定基线
