# Project Context — LabSync 技术栈版本与 10 条硬性实现规约

> 本文件作为所有编码与评审智能体的强制上下文约束（Guardrails），任何违反下列规约的代码提交均在 `code-review` 阶段驳回返工。

## 1. 锁定技术栈与运行时版本
- **语言与运行时**：Python `3.11+` / `3.12`
- **Web 与实时框架**：FastAPI (`>=0.92.0`) + Starlette WebSocket + Uvicorn
- **数据校验**：Pydantic（兼容 v1/v2，序列化统一通过 `model_to_dict()` 封装函数）
- **数据库**：Python 标准库 `sqlite3` 开启 WAL 模式（`PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA foreign_keys=ON;`）
- **前端**：原生 ES6 模块化 JavaScript + 现代 CSS（挂载于 FastAPI 静态目录，零构建工具依赖）
- **测试框架**：`pytest` + `pytest-asyncio` + `httpx`（同时兼容标准库 `unittest` 运行）

## 2. 10 条硬性实现规约（Hard Implementation Rules）

1. **RULE-01（排他写事务铁律）**：所有涉及资源占用、预约修改、释放、候补递补、僵尸回收、紧急插队与闲置认领的数据库写操作，必须封装在 `with db.write_tx() as conn:`（内部执行 `BEGIN IMMEDIATE` + 线程互斥锁）中，严禁先查询再在事务外写入。
2. **RULE-02（乐观锁 CAS 强制下推 SQL）**：所有修改、续期、释放、转让预约的接口必须要求客户端传入 `expected_version: int`，并在 SQL 中显式执行 `WHERE id = ? AND version = ?`，禁止仅在 Python 内存中比对版本号。
3. **RULE-03（统一序列号与事务后广播）**：任何写事务成功修改业务状态时，必须在同一事务内调用 `bump_global_seq(conn)` 获取单调递增 `seq`；WebSocket 广播必须在 `COMMIT` 之后执行，严禁在事务未提交前广播或跳过 `global_seq` 递增。
4. **RULE-04（前端严格三态序列号状态机）**：前端 `SyncEngine` 收到 WS 事件时必须判断：`seq <= lastSeq` 幂等忽略、`seq === lastSeq + 1` 增量更新、`seq > lastSeq + 1` 立即请求 `/api/state/snapshot` 全量重置；WebSocket 断线重连 `onopen` 后必须执行快照对齐。
5. **RULE-05（409 冲突结构化响应体）**：所有并发冲突（时段重叠、版本过期、配额超限、资源维护、闲置已被认领）必须返回 HTTP `409`，JSON 结构统一包含 `error_code`、`message`、`latest_snapshot`（或 `conflict_holder`）与 `server_seq`。
6. **RULE-06（模块化目录边界）**：严禁将所有业务塞进单个 `main.py`。后端必须清晰拆分为 `db.py`（持久化与事务）、`schemas.py`（数据模型）、`auth.py`（认证鉴权）、`sync.py`（WebSocket 连接池与广播器）、`services.py`（核心并发与调度引擎）、`main.py`（路由与生命周期）。
7. **RULE-07（写接口幂等性支持）**：`POST /api/reservations` 必须读取 `Idempotency-Key` 请求头并查表去重，同一 Key 重复请求返回首次持久化响应体。
8. **RULE-08（审计日志只增不改）**：`audit_logs` 表仅允许 `INSERT` 和 `SELECT`，禁止任何 `UPDATE` / `DELETE` 语句及对应 API 路由；409 并发冲突拦截同样必须写入审计日志。
9. **RULE-09（可测试性与无外网依赖）**：数据库路径支持通过环境变量 `LABSYNC_DB_PATH` 覆盖（便于测试隔离使用临时库）；所有时间计算统一使用 UTC ISO-8601 字符串，后台回收逻辑必须暴露可同步调用的服务函数供测试直接触发。
10. **RULE-10（统一时间片半开区间语义）**：所有预约起止时间 `[start_time, end_time)` 采用左闭右开语义，相邻预约（如 `10:00-12:00` 与 `12:00-14:00`）合法不冲突；重叠判定公式恒为 `existing.start_time < new_end AND existing.end_time > new_start`。
