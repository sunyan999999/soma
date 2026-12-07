# 运维与自检 —— 升级后先跑医生

*适用于 soma-wisdom ≥ 2.0.48；其中「四、memory 维度分数」的口径以 2.0.50 为准*

这一页讲三个**只读或默认不落盘**的运维接口。它们回答的是同一类问题：

> 我的 SOMA 现在状态对吗？有没有悄悄坏掉的地方？

## 一、`soma doctor` —— 升级后第一件事

```bash
soma doctor
```

```json
{
  "ok": true,
  "checks": {
    "reason_accepts_user_id": true,
    "activate_accepts_user_id": true,
    "reason_forwards_user_id": true,
    "episodic_filters_by_user": true
  },
  "version": "2.0.48",
  "source_version": "2.0.48"
}
```

**`ok=false` 时不要上线。**

### 它防的是什么

下游（零熵智库）曾自己给 `reason()` 打 user 隔离补丁。某次用裸
`pip install --force-reinstall` 升级，**补丁被静默冲掉**：

- `reason()` 又变成跨用户召回记忆并注入 prompt
- 运维盯盘连报 3 次才发现
- 暴露窗口约 13 小时

2.0.48 把这个修复收敛到上游了，但「升级后关键隔离还在不在」仍然值得
一条命令确认 —— 尤其是你还维护着别的本地补丁时。

### 为什么 `reason_forwards_user_id` 是行为检查

它 spy 住 `hub.activate`，看**实际传了什么参数**，而不是只看函数签名。

这个 bug 正是「签名有 `user_id`、调用时没传」—— 查签名查不出来。

### 两个版本号

| 字段 | 含义 |
|---|---|
| `version` | 运行时导入的包的版本（读已安装包的元数据） |
| `source_version` | 源码 `pyproject.toml` 里的版本 |

在源码目录跑、而环境里还装着旧版时，两者会不同 —— 这时**以 `source_version`
为准**判断你实际跑的是哪份代码。

## 二、`layered_compression()` —— 量清楚「提炼」有没有发生

```python
soma.layered_compression(user_id="u1")
```

```json
{
  "tiers": {"L1": 1200, "L2": 35, "L3": 12},
  "compression_ratio": {"L1_to_L2": 34.3, "L2_to_L3": 2.9},
  "coverage": {
    "L1_covered": 980, "L1_uncovered": 220, "L1_rate": 0.817,
    "L2_covered_by_L3": 20, "L2_rate": 0.571
  },
  "note": "L1→L2 压缩 34.3:1，L2→L3 压缩 2.9:1，情节覆盖 82%。"
}
```

### 怎么读

| 现象 | 含义 |
|---|---|
| L1 很大，L2 = 0 | 分层提炼还没开始（或捕获关着） |
| `L1_rate` < 30% | 大量记忆是孤岛 —— 捕获窗口可能没覆盖到 |
| L2→L3 接近 1:1 | 「每个场景提炼一个人格侧面」，是正常粒度，不是冗余 |
| `note` 提到 mock 模式 | 当前没有 LLM，场景提取被跳过，**不是故障** |

### ⚠️ 两个已知的读数陷阱

**1. 新进程可能读到 0/0**

分层组件是懒初始化的。一个刚创建、还没触发过捕获的实例直接调用，
可能返回 `{"L1": 33334, "L2": 0, "L3": 0}`，而真实数据里 L2/L3 有几十条。

先调用一次任何会触发分层的方法（如 `capture_scenes()`），或显式
`_ensure_layered_memory()`，再读。

**2. mock 模式下 L2/L3 永远是 0**

`SceneExtractor._default_extract` 在无 LLM 时返回空列表。CLI（`SOMA_LLM`
默认 `mock`）、测试、benchmark 都走这条路 —— `note` 会明确说明这是
预期行为。

## 三、`consolidate_profiles()` —— 合并措辞重复的画像

```python
soma.consolidate_profiles(user_id="u1", dry_run=True)    # 默认只预览
soma.consolidate_profiles(user_id="u1", dry_run=False)   # 自动备份
soma.rollback_profiles(backup_path)                      # 还原
```

### 阈值为什么是 0.92

实测（真 embedder）：

```
0.949  应合并    架构偏好：清晰边界 | 架构偏好：边界要清楚
0.932  应合并    对系统边界的重视：清晰边界优先 | 重视系统边界：边界清晰是首要
─────────────────────────────────────────────────
0.754  不应合并  写作习惯：先列大纲 | 写作习惯：边写边改
0.722  不应合并  架构偏好：清晰边界 | 架构偏好：性能优先
0.699  应合并    架构风格偏好：清晰边界 | 对系统边界的重视：清晰边界优先
```

**同话题不同特征的相似度，可能比同特征的不同措辞还高。**

所以阈值收紧到 0.92：只合并措辞几乎相同的。「偏好清晰边界」和
「偏好性能优先」语义接近，但那是人格的不同侧面 —— 合并了就丢信息。

### 合并规则

- 只在**同一用户 + 同一 trait_type** 内合并（跨用户绝不合并）
- 保留 confidence 最高的
- `evidence_ids` / `source_scene_ids` 取并集，信息不丢
- 落盘前写备份；**备份失败就中止**

### 什么时候用

真实数据里不一定有冗余。某下游生产库 49 条画像里只有 1 组（同一品牌
理念的两种表述）。跑 dry-run 看 `merged` 是不是 0，是就说明不用管。

## 四、读懂 memory 维度分数 —— 2.0.49/2.0.50 之间的口径断点

如果你在看历史基准数据，这里有个坑：

| 版本 | memory | 原因 |
|---|---:|---|
| 2.0.48 及之前 | 79.2 | 测试记忆混在全局区，候选 33k，top_k=50 |
| **2.0.49** | **99.8** | 测试记忆隔离到 `_benchmark`，候选 1.6k，top_k 仍 50 |
| **2.0.50 起** | **98.0**（33k 生产库实测） | 固定 top_k=10 + 40 条干扰，与库规模无关 |

**2.0.49 的 99.8 不是能力提升，是候选集缩了 20 倍。**

2.0.50 把测量改成「能否从 50 条候选里精确定位 10 条」，不再随库大小放大
top_k —— 否则大库永远满分，排序能力根本测不出来。

跨 2.0.49 比较 memory 分没有意义，请标注口径。

### 规模解耦已实证（2.0.50，下游生产验证）

同一份代码、只换 persist 目录，各跑 3 轮 memory 维度：

```
小型（空库）        recall 10/10、10/10、10/10
大型（33,391 条）   recall 10/10、10/10、10/10
```

两边的候选池恒为「10 条测试 + 40 条干扰 = 50」，与全库规模无关。

完整 4 轮基准里出现一次 9/10 —— 是 `_benchmark` 命名空间里历史遗留条目的
干扰，不是规模效应。可以用这句查：

```sql
SELECT COUNT(*) FROM episodic_memories WHERE user_id = '_benchmark';
```

### 顺带一个观察：全局知识在真实查询里的占比

2.0.50 把向量通道也接上全局知识后，30 题抽样（141 次激活）：

| 查询类型 | 本人记忆 | 全局知识 |
|---|---:|---:|
| 个人提问 | 97.3% | 2.7% |
| 知识类问题 | 72.9% | **27.1%** |

「问自己的事给个人的，问知识给公共的」——这是全局通道该有的行为。
2.0.49 时全局只占 0.8%，因为向量通道还没接上。

## 五、`decompose_with_meta()` / `activate_with_meta()` —— 看系统「怎么想的」

```python
out = soma.decompose_with_meta("团队沟通成本高怎么办")
# {"confidence": 0.2, "insufficient": true, "source": "random_fallback",
#  "triggered_laws": [], "note": "问题中没有命中任何规律的触发词…", "foci": [...]}
```

`insufficient=true` 表示**这个问题框架覆盖不足** —— 结果可以看，但别当主要依据。

```python
acts, meta = hub.activate_with_meta(foci)
# meta: {"foci_processed": 5, "foci_skipped": 2, "stopped_early": true,
#        "stop_reason": "候选已达 6 条（≥ top_k×2.0），剩余焦点权重低于阈值…"}
```

`stopped_early=true` 说明收益递减时提前停了检索 —— 返回结果不受影响。

---

## 一页速查

| 场景 | 命令 |
|---|---|
| 升级后确认安全隔离 | `soma doctor` |
| 看分层提炼是否发生 | `soma.layered_compression(user_id)` |
| 合并重复画像 | `soma.consolidate_profiles(user_id, dry_run=True)` |
| 排查「为什么给出这个判断」 | `soma.decompose_with_meta(problem)` |
| 排查「为什么召回这些」 | `hub.activate_with_meta(foci)` |
