# Epics & User Stories — LabSync（4 Epics / 14 Stories）

> 所有验收标准（Acceptance Criteria, AC）均严格遵循 Given-When-Then 可测格式，并直接映射至 `tests/` 目录下的自动化测试断言。

---

## Epic 1：多维资源池与准入治理（3 Stories）

### Story 1.1：科研身份登录与角色鉴权（关联 FR-01）
- **用户故事**：作为课题组成员或管理员，我希望通过账号登录并获取身份会话，以便区分普通预约权限与管理配置权限。
- **验收标准（AC）**：
  - **AC-1.1.1**：Given 预置学生账号 `alice` 与管理员账号 `admin`，When 调用 `POST /api/auth/login` 传入正确凭据，Then 返回 HTTP `200` 及含 `token`、`role`、`user_id` 的 JSON。
  - **AC-1.1.2**：Given 未携带 `Authorization: Bearer <token>` 请求头，When 访问 `POST /api/reservations`，Then 返回 HTTP `401`。
  - **AC-1.1.3**：Given 学生角色 Token，When 访问管理员专属接口 `POST /api/resources` 或 `PUT /api/quota`，Then 返回 HTTP `403`。

### Story 1.2：GPU 算力节点与仪器建档（关联 FR-02）
- **用户故事**：作为管理员，我希望录入多卡 GPU 服务器单卡/整机与精密实验仪器并切换维护状态，以便精确管理可预约资源池。
- **验收标准（AC）**：
  - **AC-1.2.1**：Given 管理员身份，When 调用 `POST /api/resources` 创建 GPU 节点或仪器，Then 数据库持久化该记录且 `global_seq` 递增 1。
  - **AC-1.2.2**：Given 某资源状态被管理员通过 `PATCH /api/resources/{id}/status` 设为 `MAINTENANCE`，When 学生尝试预约该资源，Then 返回 HTTP `409` 且错误码为 `RESOURCE_UNAVAILABLE`。

### Story 1.3：课题组配额与并发上限规则配置（关联 FR-03）
- **用户故事**：作为管理员，我希望配置单人最大并行占用卡数、单次最长预约时长与夜间闲时放宽策略，以防止少数人垄断算力。
- **验收标准（AC-1.3.1）**：Given 管理员将 `max_concurrent_per_user` 设为 `2`，When 同一学生在重叠时间段成功预约 2 张卡后尝试预约第 3 张卡，Then 返回 HTTP `409` 且错误码为 `QUOTA_EXCEEDED`。
- **AC-1.3.2**：Given 单次最长预约时长 `max_duration_hours=24`，When 提交跨度 30 小时的预约，Then 返回 HTTP `400` 且错误码为 `DURATION_EXCEEDED`。

---

## Epic 2：高并发预约、改期与排队抢占引擎（5 Stories）

### Story 2.1：原子化时段预约（并发核心，关联 FR-04、ADR-001、ADR-006）
- **用户故事**：作为研究生，我希望在高并发抢占热门 GPU 时段时得到原子、无双花的预约结果，并在冲突时立即看到当前占用者。
- **验收标准（AC）**：
  - **AC-2.1.1**：Given 20 个并发协程同时请求同一 GPU 卡的相同时间段，When 全部请求完成，Then **有且仅有 1 个**返回 HTTP `201`，其余 19 个返回 HTTP `409` 且包含 `conflict_holder` 字段，数据库中该时段仅存 1 条有效记录。
  - **AC-2.1.2**：Given 两次请求携带相同 `Idempotency-Key`，When 连续提交相同预约，Then 两次均返回同一预约 `id` 与 `201`，数据库不产生重复记录。

### Story 2.2：乐观锁协同修改与释放（实验 A 实验组，关联 FR-05、ADR-001）
- **用户故事**：作为预约持有人或管理员，我希望修改预约时长、提前释放或转让给同组同学，且在多人同时编辑同一预约单时不会静默覆盖。
- **验收标准（AC）**：
  - **AC-2.2.1**：Given 预约单当前 `version=1`，When 10 个并发请求均携带 `expected_version=1` 修改该预约单，Then **有且仅有 1 个**成功（`200`，新 `version=2`），其余 9 个返回 HTTP `409`（`VERSION_CONFLICT`）并附带 `latest_snapshot`。
  - **AC-2.2.2**：Given 持有人调用 `POST /api/reservations/{id}/release`（携带 `expected_version`），When 释放成功，Then 状态变为 `RELEASED`、`version` 递增、`global_seq` 递增。
  - **AC-2.2.3**：Given 持有人调用转让接口指定合法同组成员 `transfer_to_user_id`，When 版本校验通过，Then 预约 `user_id` 变更为受让人并写入审计日志。

### Story 2.3：智能候补排队与自动递补（关联 FR-06、ADR-001）
- **用户故事**：作为未能抢到卡的研究生，我希望加入候补队列并在前序任务提前释放或超时回收时自动获得资源锁。
- **验收标准（AC）**：
  - **AC-2.3.1**：Given 资源 R 在时段 T 已被占用，学生 B（priority=1）与学生 C（priority=2）先后加入候补，When 原占用者释放资源 R，Then 同一事务内自动为高优先级学生 C 创建新预约，其候补记录标记 `PROMOTED`，并广播 `WAITLIST_PROMOTED` 事件。

### Story 2.4：任务心跳续期与僵尸占用自动回收（关联 FR-07、ADR-005）
- **用户故事**：作为研究生与管理员，我希望支持签到和无冲突一键续期，并自动回收超时未签到的僵尸预约以释放算力。
- **验收标准（AC）**：
  - **AC-2.4.1**：Given 预约状态为 `PENDING` 且已超过 `start_time + grace_minutes`，When 触发回收任务 `reclaim_expired_reservations()`，Then 该预约状态转为 `EXPIRED`、`global_seq` 递增，若有匹配候补则自动递补。
  - **AC-2.4.2**：Given `ACTIVE` 预约在延长 2 小时后无后续时段冲突，When 调用 `POST /api/reservations/{id}/renew`，Then `end_time` 延长、`version` 与 `global_seq` 递增；若与后续预约冲突则返回 `409`。

### Story 2.5：紧急科研插队审批流（关联 FR-08、ADR-001）
- **用户故事**：作为临近顶会截稿的研究生，我希望提交紧急插队申请，经管理员审批后原子重排受影响队列并通知相关同学。
- **验收标准（AC）**：
  - **AC-2.5.1**：Given 学生提交紧急插队申请（`POST /api/emergency-requests`），When 管理员审批通过（`POST /api/emergency-requests/{id}/approve`），Then 受冲突影响的普通预约状态变为 `PREEMPTED`、紧急预约被原子创建、审计日志记录审批人，且广播 `EMERGENCY_PREEMPTED` 事件。

---

## Epic 3：全员实时全局看板与消息强同步（3 Stories）

### Story 3.1：实时全局资源热力图与时间轴看板（关联 FR-09、NFR-02）
- **用户故事**：作为课题组成员，我希望在一个看板上看到所有 GPU 卡与仪器的实时状态及未来 7 天时间轴，且他人操作后页面在 200ms 内实时更新。
- **验收标准（AC）**：
  - **AC-3.1.1**：Given 两个 WebSocket 客户端已连接 `/ws`，When 任一用户创建或释放预约，Then 两个客户端均在 `< 200ms` 内收到含新 `seq` 的变更事件。

### Story 3.2：序列号增量同步与断线自动补帧（关联 FR-10、ADR-002、NFR-02）
- **用户故事**：作为弱网环境下的在线用户，我希望在 WebSocket 丢包或断线重连后页面自动补帧对齐，绝不出现“我看到的空闲卡其实已被别人占了”的状态漂移。
- **验收标准（AC）**：
  - **AC-3.2.1**：Given 客户端本地 `last_seq=10`，When 收到 `seq=10` 或 `seq=9`（重复/乱序旧消息），Then 客户端幂等忽略且 `last_seq` 保持 `10`。
  - **AC-3.2.2**：Given 客户端本地 `last_seq=10`，When 收到 `seq=13`（中间 11、12 丢包），Then 客户端判定缺口并自动请求 `GET /api/state/snapshot`，全量对齐后本地 `last_seq == server.global_seq` 且资源/预约列表 100% 一致。

### Story 3.3：实时变更动态流与个人冲突/递补提醒（关联 FR-11）
- **用户故事**：作为在线科研人员，我希望在侧边栏实时看到组内动态流，并在我的候补递补成功或预约被插队时获得顶部高亮弹窗提醒。
- **验收标准（AC）**：
  - **AC-3.3.1**：Given `GET /api/state/snapshot` 返回最近 50 条 `recent_events`，When 发生预约创建/释放/递补/插队事件，Then 广播载荷包含 `actor_name`、`target_user_id`、`summary` 字段供前端动态流与个人弹窗精准匹配。

---

## Epic 4：算力审计统计与实验对比模块（3 Stories）

### Story 4.1：成员与设备机时利用率统计看板（关联 FR-12）
- **用户故事**：作为管理员，我希望查看按周/月汇总的 GPU 利用率、成员有效机时与爽约率，并一键导出 CSV 报表用于组会汇报。
- **验收标准（AC）**：
  - **AC-4.1.1**：Given 数据库中存在已完成的预约与爽约（`EXPIRED`）记录，When 调用 `GET /api/stats/utilization?days=7`，Then 返回各资源利用小时数、利用率百分比及各成员有效机时与爽约率。
  - **AC-4.1.2**：When 调用 `GET /api/stats/export.csv`，Then 返回 `text/csv` 响应且表头与数值行与统计接口一致。

### Story 4.2：不可篡改操作审计日志（关联 FR-13、NFR-04）
- **用户故事**：作为管理员，我希望检索所有并发冲突拦截、状态流转与管理员干预记录，确保排班争议有据可查。
- **验收标准（AC）**：
  - **AC-4.2.1**：Given 发生预约创建、409 冲突拦截或紧急插队审批，When 调用 `GET /api/audit-logs?resource_id=...`，Then 可检索到对应只增不改的审计条目，且系统不提供任何修改或删除审计日志的接口。

### Story 4.3：【实验 A 对照组】闲置算力公告板 Story Y（关联 FR-14）
- **用户故事**：作为有临时闲置卡的同学，我希望发布闲置算力公告，让其他同学一键认领使用，提高短时碎算力利用率。
- **验收标准（AC）**：
  - **AC-4.3.1**：Given 学生 A 发布闲置算力公告（`POST /api/idle-board`），When 学生 B 与学生 C 并发认领同一公告（`POST /api/idle-board/{id}/claim`），Then 仅 1 人认领成功（`200`），另一人收到 `409 Conflict`，且全员看板收到 `IDLE_CLAIMED` 同步事件。
