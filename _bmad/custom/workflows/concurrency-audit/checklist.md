# bmad-concurrency-sync-review 审查核对清单（Checklist）

在每次 Story 提交 `code-review` 时，评审智能体（Amelia / Dev Reviewer）与人类评审者必须逐项核对以下条目并记录拦截情况：

## 一、并发安全（ADR-001）
- [ ] **GATE-CONC-01**：核心写路径是否均通过 `db.transaction()`（`BEGIN IMMEDIATE`）包裹？
- [ ] **GATE-CONC-01b**：时间片重叠检测条件是否严格使用半开区间 `existing.start_time < new_end AND existing.end_time > new_start` 且过滤掉 `CANCELLED` / `RELEASED` / `EXPIRED` 状态？
- [ ] **GATE-CONC-02**：预约修改、续期、释放、转让是否携带 `expected_version` 并在 SQL 中执行 `UPDATE reservations SET ..., version = version + 1 WHERE id = ? AND version = ?`？
- [ ] **GATE-CONC-02b**：CAS 失败（`rowcount == 0`）时，是否返回 HTTP `409 Conflict` 且响应 JSON 包含 `error_code`、`conflict_holder` 或 `latest_snapshot`？

## 二、全员实时强同步（ADR-002）
- [ ] **GATE-SYNC-01**：写事务内是否调用 `bump_global_seq(conn)` 获取单调递增整数 `seq`？
- [ ] **GATE-SYNC-01b**：WebSocket 广播事件是否仅在数据库事务**提交成功之后**发出（防止未提交脏读推送给客户端）？
- [ ] **GATE-SYNC-02**：前端收到 WS 事件时是否严格执行三分支状态机：
  1. `event.seq <= state.lastSeq` → 幂等忽略；
  2. `event.seq === state.lastSeq + 1` → 应用增量变更并更新 `lastSeq = event.seq`；
  3. `event.seq > state.lastSeq + 1` → 标记 `syncing`，触发 `GET /api/state/snapshot` 全量对齐？

## 三、幂等与运维兜底（ADR-005 / ADR-006）
- [ ] **GATE-IDEM-01**：相同 `Idempotency-Key` 在 24 小时内重复提交预约时，是否返回首次响应而不产生重复记录？
- [ ] **GATE-RECLAIM-01**：超时未签到或到期的僵尸预约回收任务是否同样走事务与 `global_seq` 递增广播？

## 四、本工作流实际拦截统计（同步至 `retrospective.md`）
| 审查轮次 | 关联 Story | 触发门禁 ID | 拦截的真实缺陷描述 | 处置结果 |
| :--- | :--- | :--- | :--- | :--- |
| CR-01 | Story 2.1 | GATE-CONC-01 | 智能体初版使用默认 `DEFERRED` 事务，10 并发下出现 SQLite `database is locked` 与时间片双写 | 改为 `BEGIN IMMEDIATE` + `busy_timeout=5000`，并发压测 100% 通过 |
| CR-02 | Story 2.2 | GATE-CONC-02 | 智能体修改接口仅在 Python 层 `if obj.version != req.version` 判断，未下推至 SQL `WHERE version = ?` | 重构为原子 CAS SQL + 409 返回 `latest_snapshot` |
| CR-03 | Story 2.4 | GATE-SYNC-01 | 后台僵尸回收协程释放资源后未递增 `global_seq`，导致在线页面仍显示已占用 | 接入统一 `emit_state_change` 服务，补齐 `global_seq` 与 WS 广播 |
| CR-04 | Story 3.2 | GATE-SYNC-02 | 前端 WS 重连后直接继续消费新事件，遗漏断网期间的 seq 缺口 | 补充 `onopen` 强制快照校验与 `seq > lastSeq + 1` 自动补帧逻辑 |
