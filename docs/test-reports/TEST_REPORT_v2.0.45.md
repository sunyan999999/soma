# SOMA v2.0.45 测试报告

## 版本
- **soma-wisdom 2.0.45**（evidence_ids 修复 + 捕获游标）
- 2026-12-05

## 本次变更

做「捕获窗口」时先撞到一个更根本的问题。

### 修复 1：`evidence_ids` 存的是序号，不是记忆 id

`SceneExtractor` 的 prompt 要求用序号（1、2），但 `_parse_response`
原样存进了 `scenes.evidence_ids`。

```
L1 真实 id:   c367fed3c0a14ce687635c4575221edd
evidence_ids: ['1']
```

后果：场景与记忆的关联断开；`layered_compression` 的覆盖率算法统计的是序号个数。

修法：映射放在 `_capture_locked`（管道里），对任何自定义 extractor 都生效。

### 修复 2：捕获窗口改增量游标

原来 `list_memories(order_by="recent", limit=20)` 永远只看最近 20 条，
30 条里早写的 10 条永久成孤岛。

改为按 `rowid` 正序、从游标继续：

| 组件 | 改动 |
|---|---|
| `EpisodicStore.list_since_rowid` | 按 rowid 取游标之后 N 条 |
| `SceneStore.capture_cursor / set_capture_cursor` | 新表，只增不减 |
| `_recent_memories_for_capture` | 游标取数，带 `_rowid` |
| `CapturePipeline._advance_cursor` | 处理后推进 |

### ⚠️ 语义变化：`no_new` 触发条件变了

游标推进后不再重复处理同一批，`no_new` 只在「提取标题重复」时出现。
相关测试已改写。

## 实测（真实 LLM）

**30 条同主题，两批：**
```
第 1 批: 游标 20 | 覆盖 20/30 (67%)
第 2 批: 游标 30 | 覆盖 30/30 (100%)
压缩比 6:1 → 15:1
```

**100 条多主题，分 5 批（模拟真实节奏）：**
```
每批都是 100% 覆盖，游标 20→40→60→80→100
最终 L1=100 L2=23 L3=25
  L1→L2 4.3:1   ← 合理
  L2→L3 0.9:1   ← 膨胀（L3 比 L2 还多）
```

### ⚠️ 顺带发现：L3 在堆积

`upsert_entry` 按 `(user_id, trait_type, trait_key)` 精确去重，而
`trait_key` 是 LLM 自由生成的措辞 —— 同一个特征换个说法就是新条目。

「为道日损」真正该作用的是 **L3 的语义收敛**，不是 L1。留给下一版。

## 新增测试（+15）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_evidence_ids.py` | 7 | 序号→id；真实 id 保留；越界保留；去重保序；空记忆；端到端场景存真实 id + 覆盖率正确 |
| `tests/test_capture_cursor.py` | 8 | 游标初始 0；provider 从游标取；成功后推进；不重复返回；30 条分两批全覆盖；空提取也推进；失败不推进；失败后可重试 |

### 注入验证

```
映射原样返回          → 3 条红
管道不调用映射        → 1 条红
provider 取最近 N 条  → 5 条红
不推进游标            → 4 条红
```

## 全量测试（3 轮）

```
1494 passed in 173.93s
1494 passed in 180.48s
1494 passed in 168.56s
```

原有 1479 + 新增 15 = 1494，**三轮零回归**。

首轮挂 2 条既有测试（假设 provider 返回最近 N 条），已按新语义更新。

## 状态

**已提交本地，未推送。**

## 下游需要知道

1. `no_new` 的触发条件变了（不再有「重复处理同一批」）
2. 旧库升级后游标从 0 开始 —— 首次捕获会从最早的历史记忆开始追
3. `layered_compression()` 的覆盖率现在是**真实**的（之前统计的是序号个数）
