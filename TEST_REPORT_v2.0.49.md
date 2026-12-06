# SOMA v2.0.49 测试报告

## 版本
- **soma-wisdom 2.0.49**（全局知识通道 + 两个下游报来的缺陷）
- 2026-12-06

## 本次变更

三条都来自 DSH 在 2.0.48 验证时的逐行核对。

### 修复 1：情节记忆的全局知识通道

`search_utils.py` 三处 SQL（:88 / :145 / :236）都只有 `user_id = ?`，
`user_id=''` 的公共知识对带 user 的查询完全不可见。

修复：三条路径加 `include_global`，`MemoryCore.query` 四处传 `True`。

```sql
AND (t.user_id = ? OR t.user_id = '')
```

**行为变化**：带 user_id 的召回会多出全局知识（设计意图）。
`include_global` 默认 False，直接调 store 层行为不变。

### 修复 2：layered_compression 懒初始化误报 0/0

新实例未 `_ensure_layered_memory()` 时读到 `L2=0, L3=0`，而磁盘上有数据。

修复：`layered_compression_stats()` 内部先 `_ensure_layered_stores()`（只读）。

### 修复 3：基准写全局区

30 条测试记忆（含 20 条从未清理的延迟测试）写进 `user_id=''`。

修复：改用 `user_id="_benchmark"` + 延迟测试测完删除。

## 实测

```
跑一次 memory benchmark：全局区新增 0 条（修复前 30 条）
全局可见性：
  userA 查询 → 公共知识 + 自己的私有 ✓
  userB 查询 → 公共知识，看不到 A 的私有 ✓
新实例直接读 layered_compression → L2=1（修复前 0）
```

## 新增测试（+5）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_episodic_global_channel.py` | 5 | 全局对任何用户可见；短词 LIKE 路径；store 层 include_global=False 兼容；**用户仍隔离**；user_id 留空 |

### 注入验证

```
关掉 include_global → 3 条红
```

## 全量测试（3 轮）

```
1535 passed in 134.39s
1535 passed in 139.30s
1535 passed in 140.59s
```

原有 1530 + 新增 5 = 1535，**三轮零回归**。

## 状态

- 已提交本地，**未推送**
- wheel 投递 `packages/`

## 下游验证重点

1. 你们的 **search_utils 补丁现在可以删了** —— 上游已含「本人 OR 全局」
2. 基准跑完检查全局区是否还有新增（应该 0）
3. 新进程直接调 `layered_compression()` 应该读到真实 L2/L3
4. **带 user_id 的召回会变多** —— 这是全局通道生效，注意对比召回构成
