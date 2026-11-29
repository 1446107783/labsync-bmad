# Architecture — LabSync 系统架构与架构决策记录（ADR-001 ~ ADR-006）

## 1. 总体分层架构
```
+-------------------------------------------------------------------+
|  Browser SPA (src/frontend/index.html + app.js)                   |
|  - State Machine (last_seq, gap detection, idempotency key)       |
|  - WebSocket Client + /api/state/snapshot Auto-Heal               |
+------------------------------+------------------------------------+
                               | HTTP REST + WebSocket (/ws)
+------------------------------v------------------------------------+
|  FastAPI Async Server (src/backend/main.py)                       |
|  - Auth & RBAC Middleware (FR-01)                                 |
|  - Reservation & Optimistic Lock Engine (FR-04~FR-08)             |
|  - GlobalSeq Broadcaster & WS Connection Pool (FR-09~FR-11)       |
|  - Background Zombie Reclaimer Loop (FR-07)                       |
|  - Analytics, Audit & Idle Board Services (FR-12~FR-14)           |
+------------------------------+------------------------------------+
                               | BEGIN IMMEDIATE + CAS + global_seq
+------------------------------v------------------------------------+
|  SQLite WAL Mode Database (labsync.db)                            |
|  - WAL + busy_timeout=5000 + foreign_keys=ON                      |
|  - Tables: users, resources, quota_rules, reservations,           |
|    waitlist, emergency_requests, audit_logs, idle_board,          |
|    idempotency_keys, meta_state(global_seq)                       |
+-------------------------------------------------------------------+
```

## 2. 架构决策记录（Architecture Decision Records）

### ADR-001：高并发预约与协同修改冲突控制
- **决策状态**：已采纳（Accepted）
- **回指需求**：`FR-04`、`FR-05`、`FR-06`、`FR-08`、`NFR-01`
- **选定方案**：采用**数据库排他写事务（`BEGIN IMMEDIATE`）+ 时间片半开区间互斥校验 + 行级版本号乐观锁（CAS：`UPDATE reservations SET ..., version = version + 1 WHERE id = ? AND version = ?`）**。
  - 新建预约在 `BEGIN IMMEDIATE` 事务内串行化写入，严格执行 `start_time < new_end AND end_time > new_start` 冲突检查与配额统计；
  - 修改/释放/转让预约强制校验 `expected_version`，若 `rowcount != 1` 则立即返回 HTTP `409 Conflict` 并附带当前数据库中的 `latest_snapshot`。
- **否决的备选方案与理由**：
  1. **否决「应用层纯内存 `asyncio.Lock`」**：单靠内存锁在服务重启后状态丢失，且无法在未来扩展至多 Worker / PostgreSQL 时保持一致性，违背 `NFR-01` 持久化一致性要求。
  2. **否决「先 `SELECT` 检查再普通 `UPDATE`（无版本号与无排他事务）」**：存在明显的 Check-Then-Act 竞态窗口（TOCTOU），在 20 并发抢占下必然发生时间片双写或后写覆盖先写。

### ADR-002：全员实时更新与防消息不同步机制
- **决策状态**：已采纳（Accepted）
- **回指需求**：`FR-09`、`FR-10`、`FR-11`、`NFR-02`
- **选定方案**：采用**全局单调递增状态序列号（`meta_state.global_seq`）+ 事务提交后 WebSocket 增量广播 + 前端缺口检测（Gap Detection）与 `/api/state/snapshot` 全量自愈**。
  - 任何写事务提交前在同一事务内执行 `UPDATE meta_state SET global_seq = global_seq + 1`，获取连续整数 `seq`；
  - 事务 `COMMIT` 成功后广播 `{seq, event_type, entity, payload, timestamp}`；
  - 前端维护 `last_seq`：收到 `seq <= last_seq` 幂等丢弃；收到 `seq == last_seq + 1` 直接增量合入；收到 `seq > last_seq + 1` 或 WS 重连后立即调用 `GET /api/state/snapshot` 全量重置状态与 `last_seq`。
- **否决的备选方案与理由**：
  1. **否决「纯前端短轮询（每 3 秒 `setInterval` 拉取）」**：同步延迟高达数秒，无法满足 `NFR-02` 的 `< 200ms` 要求，且在多终端在线时产生大量无效查询负载。
  2. **否决「无序号 Fire-and-Forget WebSocket 广播」**：弱网抖动、移动端切后台或代理短暂断链会导致部分消息静默丢失，客户端永远不知道自己漏掉了哪条变更，产生不可自愈的状态漂移。

### ADR-003：数据库引擎选型与可运维性设计
- **决策状态**：已采纳（Accepted）
- **回指需求**：`NFR-01`、`NFR-03`、`NFR-04`
- **选定方案**：默认采用 **Python 标准库 `sqlite3` 开启 WAL 模式（`PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA busy_timeout=5000;`）**，并通过独立仓储层 `src/backend/db.py` 封装连接与事务接口，支持通过环境变量切换 PostgreSQL 连接串。
- **否决的备选方案与理由**：
  1. **否决「强制依赖 Docker + PostgreSQL + Redis 集群」**：评审机器可能未安装 Docker 或无外网拉取镜像，违背 `NFR-03` 单命令零复杂运维启动要求。
  2. **否决「SQLite 默认 Rollback Journal 模式」**：默认模式下读写互斥严重，并发查询与写入易触发 `SQLITE_BUSY`，开启 WAL 模式后读不阻塞写、写不阻塞读，完美适配课题组百人级并发场景。

### ADR-004：前后端分离轻量架构（零构建单页应用）
- **决策状态**：已采纳（Accepted）
- **回指需求**：`FR-09`、`FR-10`、`FR-11`、`NFR-03`
- **选定方案**：后端 FastAPI 直接挂载静态前端资源（`src/frontend/index.html`、`app.js`、`styles.css`），前端使用原生模块化 ES6 JavaScript + 现代响应式 CSS（无需 `npm install` 或 Webpack 打包编译）。
- **否决的备选方案与理由**：
  1. **否决「独立 Next.js / Vite 前端工程强绑定构建链路」**：在无外网或缺少 Node.js 环境的评审机上难以一键复现，增加额外端口与 CORS 运维复杂度。
  2. **否决「传统服务端 Jinja2 整页刷新」**：无法实现 `< 200ms` 无闪烁增量更新与前端 WebSocket 序列号状态机。

### ADR-005：任务心跳续期与僵尸占用自动回收机制
- **决策状态**：已采纳（Accepted）
- **回指需求**：`FR-06`、`FR-07`、`FR-13`
- **选定方案**：在 FastAPI 生命周期（`lifespan` / `startup`）中启动轻量级 `asyncio` 后台巡检任务（同时暴露手动触发/测试钩子 `reclaim_expired_reservations()`），每 30 秒扫描一次超期未签到（`PENDING` 且 `now > start_time + grace_minutes`）与已结束预约，在同一 `BEGIN IMMEDIATE` 事务内完成状态回收、候补队首自动递补、审计日志写入与 `global_seq` 递增广播。
- **否决的备选方案与理由**：
  1. **否决「引入 Celery + Redis 分布式定时任务」**：过重且违背 `NFR-03` 零外部中间件约束。
  2. **否决「仅在用户查询时惰性清理（Lazy Cleanup）」**：若无人访问接口，候补同学将无法在第一时间收到递补通知，且全员看板会滞留过期的占用色块。

### ADR-006：写接口幂等 Token 防重复提交机制
- **决策状态**：已采纳（Accepted）
- **回指需求**：`FR-04`、`FR-05`、`NFR-01`
- **选定方案**：在数据库中维护 `idempotency_keys(key PRIMARY KEY, endpoint, user_id, status_code, response_json, created_at)` 表。当预约创建或修改请求携带 `Idempotency-Key` 请求头时，在事务内先查询该 Key；若已存在则直接返回原缓存响应，保证网络重传或用户双击不会重复建单或误报冲突。
- **否决的备选方案与理由**：
  1. **否决「仅靠前端按钮置灰防重」**：无法抵御网络超时后的客户端自动重试、代理重放或脚本并发请求。
  2. **否决「无幂等控制」**：用户弱网重试时第二次请求会因自身第一次请求已占位而收到令人困惑的 409 冲突报错。
