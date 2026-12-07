# SOMA v2.0.48 测试报告

## 版本
- **soma-wisdom 2.0.48**（P0 安全修复：reason 跨用户召回 + doctor 自检）
- 2026-12-06

## 本次变更

### P0：`reason()` 丢 user_id

```python
activated = self._agent.hub.activate(foci)   # user_id 收了但没传
```

跨用户记忆会被激活并注入 prompt。

下游（零熵智库）自己打过这个补丁，2.0.46 用裸 pip 升级时被冲掉，
暴露窗口约 13 小时。现修在上游。

全仓库 6 处 `hub.activate` 调用，只有这一处漏传。

### 新增 `soma doctor`

升级后一条命令确认关键隔离还在：

```json
{"ok": true,
 "checks": {"reason_accepts_user_id": true, "activate_accepts_user_id": true,
            "reason_forwards_user_id": true, "episodic_filters_by_user": true},
 "version": "2.0.19", "source_version": "2.0.48"}
```

`reason_forwards_user_id` 是**行为检查**（spy 住 activate 看实际参数），
不只是签名检查 —— 这个 bug 正是「签名有、调用没传」。

`ok=false` 时不要上线。

## 新增测试（+7）

| 文件 | 数量 | 覆盖 |
|------|------|------|
| `tests/test_reason_user_isolation.py` | 7 | 参数传递；跨用户不泄露；自己的记忆仍召回；空 user_id；chat 防回归；doctor ok；doctor 能检出回退 |

### 注入验证

```
去掉 user_id=user_id
  → test_passes_user_id 红
  → test_does_not_leak_other_users 红（实测泄露 3 条 userA 的记忆）
```

## 全量测试（3 轮）

```
1530 passed in 149.89s
1530 passed in 139.82s
1530 passed in 140.08s
```

原有 1523 + 新增 7 = 1530，**三轮零回归**。

## 状态

- 已提交本地，**未推送**
- wheel 投递 `packages/`

## 下游验证重点

1. 升级后**第一件事**跑 `soma doctor`，确认 `ok=true`
2. 他们的 `reason` 补丁可以删了 —— 上游已修
3. 验证 `reason(user_id=A)` 不返回 B 的记忆
