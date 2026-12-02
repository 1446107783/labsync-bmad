# 人机决策日志（Decision Log）— LabSync

> 本日志严格记录 BMAD 四阶段开发中的 **18 条关键人机协作决策**，每条均包含完整五要素：**触发轮次、AI 建议、人类判断与依据（回指 FR/NFR/ADR/RULE）、产物改动、事后验证**。其中 **7 条（标注 `[否决/重构]`）** 明确否决或实质修改了智能体的默认输出。

---

### DL-01 `[采纳并收窄]` 课题选题与范围边界裁剪
- **触发轮次**：阶段 1（Product Brief 第 1 轮）
- **AI 建议**：建议在 LabSync 中集成 Slurm 作业提交、SSH 自动杀进程与微信企业号推送，打造“全自动算力调度平台”。
- **人类判断与依据**：采纳科研 GPU 排班方向，但**明确裁掉底层 Slurm/SSH 与微信网关**。依据 `NFR-03`（单命令零复杂运维）与课程 4 周双冲刺周期，外部网关与宿主机权限会导致评审机器无法一键复现。
- **产物改动**：在 `_bmad-output/planning-artifacts/product-brief.md` 新增「明确不做的范围边界（Out of Scope）」章节。
- **事后验证**：评审环境单条 `uvicorn` 命令 < 3 秒冷启动，无外部依赖报错。

### DL-02 `[否决/重构 #1]` 否决无序号 Fire-and-Forget WebSocket 广播
- **触发轮次**：阶段 3（Architecture 第 1 轮）
- **AI 建议**：建议在写接口完成后直接通过 `ws.send_json({"type": "update", "data": ...})` 广播最新预约对象，无需维护全局序列号。
- **人类判断与依据**：**明确否决**。依据 `FR-10`、`NFR-02` 与 `ADR-002`，无序号广播在弱网丢包或浏览器切后台断链时会产生永久状态漂移，客户端无法感知漏消息。要求引入 `meta_state.global_seq` 并在事务内原子递增，配合前端 `seq > last_seq + 1` 触发 `/api/state/snapshot` 自愈。
- **产物改动**：重写 `architecture.md` 的 `ADR-002`、`project-context.md` 的 `RULE-03` 与 `RULE-04`，并落地至 `src/backend/db.py`、`src/frontend/app.js`。
- **事后验证**：`tests/test_ws_sync.py::test_ws_packet_loss_gap_detection_and_out_of_order_idempotency` 模拟丢包后自动触发快照对齐并通过断言。

### DL-03 `[否决/重构 #2]` 否决应用层纯内存锁 + 先查后写预约逻辑
- **触发轮次**：阶段 3（Architecture 第 2 轮）
- **AI 建议**：建议仅使用 Python `asyncio.Lock()` 保护预约检查函数，数据库使用默认事务模式执行 `SELECT` 后再 `INSERT`。
- **人类判断与依据**：**明确否决**。依据 `FR-04`、`NFR-01` 与 `ADR-001`，纯内存锁在多进程扩展或异常重启后失效，且默认 `DEFERRED` 事务在 SQLite 并发写时易抛 `SQLITE_BUSY`。要求统一通过 `BEGIN IMMEDIATE` 排他写事务 + `busy_timeout=5000` + WAL 模式串行化写边界。
- **产物改动**：确立 `ADR-001`、`ADR-003` 与 `RULE-01`，在 `src/backend/db.py` 封装 `Database.write_tx()`。
- **事后验证**：`tests/test_concurrency.py::test_20_way_concurrent_booking_zero_double_spend` 20 协程并发压测 1 成功 19 冲突，零双花、零 `SQLITE_BUSY`。

### DL-04 `[否决/重构 #3]` 否决将全部后端逻辑塞入单个 `main.py`
- **触发轮次**：阶段 3（Project Context 第 1 轮）
- **AI 建议**：为了“减少文件数量方便展示”，建议将数据库建表、认证、路由、WebSocket 广播与业务逻辑全部写入一个 800 行的 `main.py`。
- **人类判断与依据**：**明确否决**。依据可维护性与多智能体并行开发需求，单文件会导致评审边界模糊且极易引发合并冲突。强制拆分 `db.py`、`schemas.py`、`auth.py`、`sync.py`、`services.py`、`main.py` 六大模块。
- **产物改动**：在 `project-context.md` 增设 `RULE-06（模块化目录边界）`。
- **事后验证**：`src/backend/` 严格按 6 个职责单一模块组织，测试可直接注入独立临时数据库路径。

### DL-05 `[否决/重构 #4]` 将宽泛的 Story 验收标准重构为可映射测试断言的 Given-When-Then
- **触发轮次**：阶段 3（Epics 第 1 轮）
- **AI 建议**：初版 `epics.md` 中 Story 2.1 的 AC 仅写“系统应能正确处理并发预约，不出现错误”。
- **人类判断与依据**：**实质修改**。依据课程规范“每条验收标准可直接映射为测试断言”及 `NFR-01`，宽泛描述无法指导测试智能体编写断言。将其改写为精确数值断言（如“20 并发抢占同一时段，有且仅有 1 个返回 201，其余 19 个返回 409 且含 `conflict_holder`”）。
- **产物改动**：重写 `_bmad-output/planning-artifacts/epics.md` 全部 14 个 Story 的 AC 条目。
- **事后验证**：`tests/` 下 23 个自动化用例与 `epics.md` 中 AC 编号逐一对应，全部通过。

### DL-06 `[否决/重构 #5]` 否决仅在 Python 内存比对版本号的“伪乐观锁”
- **触发轮次**：阶段 4（Sprint-1 Story 2.2 代码评审）
- **AI 建议**：初版 `update_reservation` 在 Python 中判断 `if existing["version"] != req.expected_version: raise 409`，随后执行不带 `version` 条件的 `UPDATE reservations SET ... WHERE id = ?`。
- **人类判断与依据**：**明确否决**。依据 `ADR-001`、`RULE-02` 与自定义 `bmb` 门禁 `GATE-CONC-02`，应用层比对在事务隔离放宽或迁移至 PostgreSQL READ COMMITTED 时仍存在覆盖写窗口，必须将 `AND version = ?` 下推至 SQL `WHERE` 条件并校验 `cur.rowcount == 1`。
- **产物改动**：重构 `src/backend/services.py::update_reservation_cas` 与 `release_reservation_cas`。
- **事后验证**：`tests/test_concurrency.py::test_10_way_concurrent_cas_update_zero_lost_update` 10 并发更新严格 1 成功 9 返回 `409 VERSION_CONFLICT`。

### DL-07 `[否决/重构 #6]` 补齐后台僵尸回收任务的 `global_seq` 递增与广播
- **触发轮次**：阶段 4（Sprint-1 Story 2.4 代码评审）
- **AI 建议**：初版 `reclaim_expired_reservations` 直接批量执行 `UPDATE reservations SET status = 'EXPIRED'` 后结束，未递增 `global_seq`，也未触发候补递补与 WS 广播。
- **人类判断与依据**：**明确否决**。触发自定义 `bmb` 门禁 `GATE-SYNC-01`（回指 `ADR-002`、`ADR-005`、`RULE-03`）。后台回收同样改变资源占有状态，若不递增 `global_seq` 并推送广播，在线用户看板会永久显示已过期的“僵尸占用”。
- **产物改动**：重构 `reclaim_expired_reservations`，逐条在事务内更新状态、调用 `bump_global_seq`、写入审计日志、触发 `_try_promote_waitlist_in_tx` 并返回事件列表交由 `broadcaster` 推送。
- **事后验证**：`tests/test_core_stories.py::test_story_2_4_checkin_renew_and_zombie_reclaim` 验证回收事件正确发出且状态流转为 `EXPIRED`。

### DL-08 `[否决/重构 #7]` 否决独立 Vite/React 前端构建链路，改用零构建模块化 SPA
- **触发轮次**：阶段 3（Architecture 第 3 轮）
- **AI 建议**：建议在 `frontend/` 初始化独立 `Vite + React + Tailwind + npm` 工程，开发与演示需同时启动 Node 与 Python 两个进程。
- **人类判断与依据**：**明确否决**。依据 `NFR-03`（单条命令零复杂运维），评审机器可能缺少 Node.js 或受限于离线网络。改为 FastAPI 直接托管原生 ES6 + 现代 CSS 单页应用，兼顾实时状态机与一键启动体验。
- **产物改动**：确立 `ADR-004`，编写零构建 `src/frontend/{index.html,styles.css,app.js}` 并挂载于 `src/backend/main.py`。
- **事后验证**：仅运行单条 `uvicorn` 命令即可直接访问完整实时看板，无需任何前端构建步骤。

### DL-09 `[采纳并补充]` 明确时间片半开区间语义 `[start, end)`
- **触发轮次**：阶段 2（PRD 第 2 轮）
- **AI 建议**：使用 `existing.start_time <= new_end AND existing.end_time >= new_start` 判断时间片重叠。
- **人类判断与依据**：**实质修正**。使用闭区间会导致 `10:00-12:00` 与 `12:00-14:00` 相邻预约被误判冲突，影响科研连续排班。改为严格半开区间 `existing.start_time < new_end AND existing.end_time > new_start`。
- **产物改动**：在 `project-context.md` 新增 `RULE-10`，并在 `src/backend/services.py::_check_overlap` 严格落实。
- **事后验证**：连续相邻时段预约均正常通过，重叠时段精准触发 409。

### DL-10 `[采纳并强化]` 引入写接口 `Idempotency-Key` 幂等表
- **触发轮次**：阶段 3（Architecture 第 3 轮）
- **AI 建议**：建议仅通过前端禁用提交按钮防止用户双击重复预约。
- **人类判断与依据**：**补充服务端幂等保障**。依据 `ADR-006` 与 `RULE-07`，前端置灰无法应对弱网超时重传。在数据库新增 `idempotency_keys` 表并在 `POST /api/reservations` 校验 `Idempotency-Key` 请求头。
- **产物改动**：新增 `ADR-006`、`RULE-07` 及 `idempotency_keys` 持久化表。
- **事后验证**：`tests/test_concurrency.py::test_idempotency_key_prevents_duplicate_booking` 连续两次同 Key 请求返回同一预约 ID。

### DL-11 `[采纳]` 409 冲突响应体强制附带 `latest_snapshot` 与 `conflict_holder`
- **触发轮次**：阶段 2（DESIGN 第 1 轮）
- **AI 建议**：409 冲突时仅返回 `{"detail": "Conflict"}`。
- **人类判断与依据**：**强化交互体验**。依据 `DESIGN.md` 与 `RULE-05`，明确要求 409 响应携带 `error_code`、`conflict_holder`、`latest_snapshot` 与 `server_seq`，前端可直接渲染冲突提示并无缝对齐画面。
- **产物改动**：统一 `services.py` 所有 409 异常结构与 `app.js` 冲突横幅处理。
- **事后验证**：所有 409 测试断言均校验 `error_code` 与 `conflict_holder`/`latest_snapshot`。

### DL-12 `[采纳]` 候补队列采用“优先级优先 + 同级 FIFO”排序递补
- **触发轮次**：阶段 4（Sprint-1 Story 2.3）
- **AI 建议**：仅按 `id ASC`（纯 FIFO）递补候补队列。
- **人类判断与依据**：**调整排序策略**。依据 `FR-06`，科研场景需兼顾紧急度与公平性，改为 `ORDER BY priority DESC, id ASC`，并确保被管理员插队的原预约自动进入最高优先级（`priority=5`）候补。
- **产物改动**：更新 `services.py::_try_promote_waitlist_in_tx` 与 `approve_emergency_request`。
- **事后验证**：`test_story_2_3_waitlist_priority_auto_promotion` 验证高优先级用户 Carol 优先于先排队的 Bob 获得递补。

### DL-13 `[采纳并整改修复]` 审计日志只增不改，且 409 冲突审计须独立事务持久化
- **触发轮次**：阶段 4（Sprint-2 Story 4.2 + 整改回归审查）
- **AI 建议**：初版仅记录成功操作；补加冲突审计后又将其放在同一 `write_tx()` 内并在随后抛出 `HTTPException(409)`，导致事务回滚时一并撤销了冲突审计。
- **人类判断与依据**：**拒绝清理接口并修复回滚撤销缺陷**。依据 `FR-13`、`AC-4.2.1` 与 `RULE-08`，409 冲突必须在不改动业务表的前提下持久落盘，且 `/api/audit-logs` 需补齐 `user_id`/`actor_name` 与 `start_time`/`end_time` 组合检索。
- **产物改动**：在 `src/backend/services.py` 新增 `_persist_conflict_audit()`，在业务事务无写入退出后以独立事务提交冲突审计；在 `src/backend/main.py` 扩展多维查询参数。
- **事后验证**：`tests/test_core_stories.py::test_conflict_audit_persistence_time_version_and_renew` 与 `test_story_4_2_audit_combined_filters_fr13` 均 100% 通过。

### DL-14 `[采纳]` 夜间闲时配额放宽策略参数化配置
- **触发轮次**：阶段 4（Sprint-1 Story 1.3）
- **AI 建议**：硬编码每人最多 2 张卡，不区分白天与夜间。
- **人类判断与依据**：依据 `FR-03`，高校课题组普遍在夜间（22:00–08:00）算力空闲，应支持管理员动态调整 `night_bonus_slots`，提升夜间 GPU 利用率。
- **产物改动**：在 `quota_rules` 表增加 `night_bonus_slots`、`night_start_hour`、`night_end_hour` 并接入 `_check_user_quota`。
- **事后验证**：`test_story_1_3_quota_enforcement` 验证配额规则动态生效。

### DL-15 `[采纳]` 看板内置“模拟丢包补帧”演示按钮
- **触发轮次**：阶段 4（Sprint-2 Story 3.2）
- **AI 建议**：仅在单元测试中验证丢包自愈，前端界面不暴露触发入口。
- **人类判断与依据**：为了在 10 分钟课程答辩中让评委肉眼直观看到 `SyncEngine` 缺口检测与快照对齐过程，在顶栏新增「模拟丢包补帧」按钮（人为注入 `lastSeq + 3` 跳号事件）。
- **产物改动**：在 `src/frontend/index.html` 与 `app.js` 增设演示按钮及琥珀色同步状态胶囊反馈。
- **事后验证**：点击按钮后顶部状态胶囊切换为补帧状态并立即拉取 `/api/state/snapshot` 对齐。

### DL-16 `[采纳]` Pydantic v1/v2 双向兼容封装
- **触发轮次**：阶段 4（Sprint-1 环境适配）
- **AI 建议**：直接调用 Pydantic v2 专属方法 `req.model_dump()`。
- **人类判断与依据**：考虑到评审机器可能同时存在 Python 3.11 + Pydantic v1 与 Python 3.12 + Pydantic v2，统一在 `schemas.py` 封装 `model_to_dict()` 兼容函数。
- **产物改动**：新增 `src/backend/schemas.py::model_to_dict`。
- **事后验证**：在 Pydantic 1.10.4 沙箱环境零报错运行通过全部 23 项测试。

### DL-17 `[采纳]` 定制 `bmb` 并发与同步专项审查工作流（加分项）
- **触发轮次**：阶段 3 末期（Sprint-1 启动前）
- **AI 建议**：沿用 BMAD 默认通用 `code-review` 模板即可。
- **人类判断与依据**：通用评审容易遗漏 `BEGIN IMMEDIATE`、`WHERE version = ?` 与 `global_seq` 递增三类隐蔽并发缺陷。基于 `bmb` 模块创建 `bmad-concurrency-sync-review` 专项门禁工作流。
- **产物改动**：新增 `_bmad/custom/workflows/concurrency-audit/{workflow.yaml,checklist.md}` 并在 `_bmad/config.yaml` 注册为 Epic 2/3 强制门禁。
- **事后验证**：在双冲刺中实际拦截 4 个高危并发与同步缺陷（详见 `retrospective.md`）。

### DL-18 `[采纳]` 实验 A 对照组（Story 4.3）隔离执行与事后规范对齐
- **触发轮次**：阶段 4（Sprint-2 实验 A）
- **AI 建议**：直接读取 `architecture.md` 和 `project-context.md` 实现 Story 4.3。
- **人类判断与依据**：为保证实验 A 对照数据客观真实，首轮实现 Story 4.3（闲置算力公告板）时**刻意不提供任何 BMAD 上游产物，仅用口述需求驱动 AI**，采集完整的规范违背与返工数据；采集完毕后再按 `RULE-01~03` 重构合入主干，确保最终工程代码 100% 符合生产规范。
- **产物改动**：记录原始实验对比数据至 `retrospective.md`，并最终落地原子 CAS 认领版 `claim_idle_post` 与 `tests/test_experiment_a.py`。
- **事后验证**：`test_story_4_3_idle_board_10_way_concurrent_claim` 10 并发认领严格 1 成功 9 冲突。
