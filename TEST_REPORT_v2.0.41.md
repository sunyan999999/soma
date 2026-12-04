# SOMA v2.0.41 测试报告

## 版本
- **soma-wisdom 2.0.41**（拆解置信度 + 框架覆盖不足标记）
- 2026-12-05

## 本次变更

`decompose` 有四条产出路径，可靠性差一个数量级。第 4 条（加权随机兜底）
意味着「问题不在任何规律覆盖范围内，系统仍给出一条视角」——而且完全不可见。

**本版不加任何新规律**，只把「我在硬套」显式说出来。

### 新增 `decompose_with_meta()`

```python
foci, meta = engine.decompose_with_meta(problem)
```

meta 含：confidence / insufficient / source / triggered_laws /
injected_laws / coverage / note。

`decompose()` 返回类型不变，下游无需改动。

### 置信度模型

| 路径 | 基础分 |
|---|---|
| 阶段 1 命中 ≥2 条 | 0.92 |
| 阶段 1 命中 1 条（探索注入） | 0.55 |
| 阶段 3a 语义兜底 | 0.35 |
| 阶段 3b 随机兜底 | 0.20 |

形态修正：极短 ×0.7、算术 ×0.5、事实问句 ×0.6。
`insufficient = confidence < 0.5`。

## 实测

```
系统的矛盾和演化趋势如何影响组织  0.92  direct            命中 3 条规律
什么是第一性原理              0.55  exploratory       只命中 1 条 + 探索注入
今天天气怎么样                0.20  random_fallback   无触发词
17 × 23 等于多少             0.10  random_fallback   + 纯计算提示
明天几点日出                 0.12  random_fallback   + 事实查询提示
团队沟通成本高怎么办           0.20  random_fallback   ← 真实用户问题
```

## 新增测试（+11）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_decompose_confidence.py` | 11 | 多命中/单命中/无命中三档；低置信仍产出 foci；算术/事实/超短惩罚；meta 字段齐全；置信度可复现；`decompose()` 向后兼容；门面返回 dict |

### 注入验证

```
所有路径按高置信算（exploratory/semantic/random 分支关掉）
  → 6 条红

去掉算术惩罚
  → test_arithmetic_is_penalized 红
```

### 既有判据修正

`test_decompose_determinism.py::test_no_bare_module_random` 原来 inspect
`decompose` 的源码；实现移到 `decompose_with_meta` 后该判据失效，
已同步指向新函数（首轮全量因此挂 1 条，修复后重跑）。

## 全量测试（3 轮）

```
1441 passed in 177.10s
1441 passed in 156.11s
1441 passed in 171.20s
```

原有 1430 + 新增 11 = 1441，**三轮零回归**。

## 随本版推送

`scripts/check_downstream_compat.py`（2.0.40 已提交、未发布）——
给下游升级用的 31 项兼容性扫描器。

## 待验证

1. 下游（DSH / Qoder）在真实问题上观察 `insufficient` 的分布
2. 如果某类问题被大量误标为 insufficient，说明触发词表需要扩充——
   但扩充判断依据是数据，不是直觉
