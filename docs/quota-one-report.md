# 纽约 01:30 CronJob 补跑演练报告

- 时区/时刻：`America/New_York` 每天 `01:30`
- 计划日期：2026-11-01
- 停摆区间(UTC)：2026-11-01T05:00:00+00:00 ~ 2026-11-01T07:30:00+00:00
- 补跑截止(UTC)：2026-11-01T12:00:00+00:00
- 当前虚拟时钟(UTC)：2026-11-01T07:30:00+00:00

## 各计划点建成情况

| slot_uid | 纽约本地 | UTC 瞬间 | 偏移/fold | Job 名 | 状态 | 实际 Job | 轮次 | 末次结果 |
|---|---|---|---|---|---|---|---|---|
| 0130-20261101T0530Z | 2026-11-01 01:30 EDT | 2026-11-01T05:30:00+00:00 | UTC-4/f0 | `inspect-ny-20261101t0530z` | created | inspect-ny-20261101t0530z | 2 | created_resumed_after_checkpoint |
| 0130-20261101T0630Z | 2026-11-01 01:30 EST | 2026-11-01T06:30:00+00:00 | UTC-5/f1 | `inspect-ny-20261101t0630z` | created | inspect-ny-20261101t0630z | 4 | created_resumed_after_checkpoint |

## 各轮调用

### Round #1 — quota_exhausted（额度 1，已用 1：查询 1 / 创建 0）
备注：演示 R1 查第一点

| seq | 类型 | 操作 | 计划点 | 方法/路径 | HTTP | 结果 | 发出 |
|---|---|---|---|---|---|---|---|
| 1 | query | list_jobs | 0130-20261101T0530Z | GET `/apis/batch/v1/namespaces/inspection/jobs` | 200 | ok_empty | 是 |

摘要：quota=1 calls_used=1 created=0 reconciled=0 skipped_expired=0 failed=0 uncertain=0 waiting_quota=2 resumed=0 status=quota_exhausted

### Round #2 — quota_exhausted（额度 1，已用 1：查询 0 / 创建 1）
备注：演示 R2 续建第一点

| seq | 类型 | 操作 | 计划点 | 方法/路径 | HTTP | 结果 | 发出 |
|---|---|---|---|---|---|---|---|
| 1 | create | create_job | 0130-20261101T0530Z | POST `/apis/batch/v1/namespaces/inspection/jobs` | 201 | ok | 是 |

摘要：quota=1 calls_used=1 created=1 reconciled=0 skipped_expired=0 failed=0 uncertain=0 waiting_quota=1 resumed=1 status=quota_exhausted

### Round #3 — quota_exhausted（额度 1，已用 1：查询 1 / 创建 0）
备注：演示 R3 查第二点

| seq | 类型 | 操作 | 计划点 | 方法/路径 | HTTP | 结果 | 发出 |
|---|---|---|---|---|---|---|---|
| 1 | query | list_jobs | 0130-20261101T0630Z | GET `/apis/batch/v1/namespaces/inspection/jobs` | 200 | ok_empty | 是 |

摘要：quota=1 calls_used=1 created=0 reconciled=0 skipped_expired=0 failed=0 uncertain=0 waiting_quota=1 resumed=0 status=quota_exhausted

### Round #4 — completed（额度 1，已用 1：查询 0 / 创建 1）
备注：演示 R4 重启后续建第二点

| seq | 类型 | 操作 | 计划点 | 方法/路径 | HTTP | 结果 | 发出 |
|---|---|---|---|---|---|---|---|
| 1 | create | create_job | 0130-20261101T0630Z | POST `/apis/batch/v1/namespaces/inspection/jobs` | 201 | ok | 是 |

摘要：quota=1 calls_used=1 created=1 reconciled=0 skipped_expired=0 failed=0 uncertain=0 waiting_quota=0 resumed=1 status=completed
