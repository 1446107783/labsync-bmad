# 实验 A 原始过程证据归档（Experiment A Raw Evidence）

> 本文件作为 `retrospective.md` 的原始过程附件，记录**实验组（Story 2.2）**与**对照组（Story 4.3）**在受控条件下的输入提示词、首轮代码输出差异、`bmad-concurrency-sync-review` 评审记录与耗时拆解。

## 1. 实验环境与控制变量
- **同一操作者**：黄宇豪 / 2601027166
- **同一执行日期**：2026-11-30
- **同一模型组合**：gemini4neon / DeepSeek4.1Flash / ChatGPT6.2sol（两组使用完全相同的模型组合）
- **同一评审标准**：`_bmad/custom/workflows/concurrency-audit/checklist.md`（6 条强制门禁）+ 10 路并发 HTTP 压测

---

## 2. 实验组（Treatment X）：Story 2.2 乐观锁协同修改、转让与释放

### 2.1 输入上下文与提示词
- **挂载的上游 BMAD 产物**：`PRD.md (FR-05)`、`architecture.md (ADR-001, ADR-002)`、`epics.md (AC-2.2.1 ~ AC-2.2.3)`、`project-context.md (RULE-01 ~ RULE-06)`。
- **实际提示词摘要**：
  > “请依据 `epics.md` 中 Story 2.2 的 AC-2.2.1~2.2.3、以及 `ADR-001` 和 `project-context.md` 的 `RULE-01/02/03/05/06`，在 `src/backend/services.py` 中实现 `update_reservation_cas` 与 `release_reservation_cas`，并在 `src/backend/main.py` 暴露对应路由。”

### 2.2 首轮输出与预检修正记录
- **首轮输出概况**：准确拆分在 `services.py` 与 `main.py`；正确使用 `with db.write_tx() as conn:`、`bump_global_seq(conn)` 与 409 `latest_snapshot`。
- **预检发现（1 处，未进入正式返工）**：初稿在更新前先做了 Python 层 `if existing["version"] != expected_version` 但 SQL `WHERE` 漏写 `AND version = ?`。人类成员依据 `GATE-CONC-02` 当场要求下推至 SQL `WHERE id = ? AND version = ?` 并校验 `cur.rowcount == 1`（详见 `decision-log.md` DL-06）。
- **正式代码评审结果**：**1 轮通过（Pass）**；`test_10_way_concurrent_cas_update_zero_lost_update` 实测 `1×200 (v2) + 9×409 VERSION_CONFLICT`。

### 2.3 计时记录
- 阅读/挂载上下文：5 min
- 首轮生成 + 预检下推 CAS SQL：18 min
- 自动化压测与评审通过：19 min
- **合计耗时**：**42 min（约 0.70 小时）**，会话轮数 **2 轮**，正式返工 **0 次**。

---

## 3. 对照组（Control Y）：Story 4.3 闲置算力公告板（干净会话纯口述）

### 3.1 输入上下文与提示词
- **挂载的上游 BMAD 产物**：**无**（全新干净会话，不提供 `PRD.md`、`architecture.md`、`project-context.md`）。
- **实际口述提示词**：
  > “帮我做一个课题组闲置算力公告板接口，同学可以发布自己的闲置卡，其他人点一下认领，发布者也可以关闭公告，注意别让两个人同时领走同一条公告。”

### 3.2 首轮输出暴露的 4 项规约违背与 2 项 ADR 冲突
1. **冲突 `ADR-001` / 违背 `RULE-01`**：首轮生成代码采用无排他事务的“先 `SELECT status FROM idle_board WHERE id=?` 再 `UPDATE`”，10 并发认领压测出现 2~3 人同时返回 `200` 的双领竞态。
2. **冲突 `ADR-002` / 违背 `RULE-03`**：认领与关闭成功后未递增 `meta_state.global_seq`，也未通过 `broadcaster` 推送 WebSocket 事件，导致在线看板状态漂移。
3. **违背 `RULE-05`**：冲突时仅返回 `HTTPException(409, "Already claimed")`，缺少结构化 `error_code`、`latest_snapshot` 与 `server_seq`。
4. **违背 `RULE-06`**：将 SQL 查询与业务逻辑直接写死在 `main.py` 路由函数中，破坏分层边界。

### 3.3 评审驳回与 2 轮返工记录
- **CR 第 1 轮（REJECTED）**：`GATE-CONC-01`、`GATE-CONC-02`、`GATE-SYNC-01` 三项 BLOCKER 门禁未通过，10 并发认领测试失败。
- **返工第 1 轮**：补加 `BEGIN IMMEDIATE` 与 SQL `WHERE id = ? AND status = 'OPEN' AND version = ?`，拆回 `services.py`。
- **CR 第 2 轮（REJECTED）**：补测发现并发关闭与认领未统一落盘 409 审计且缺少 `IDLE_CLAIMED`/`IDLE_CLOSED` 广播载荷。
- **返工第 2 轮 & CR 第 3 轮（PASSED）**：接入 `bump_global_seq`、`_persist_conflict_audit` 与完整 `idle_post` 载荷，通过 `tests/test_experiment_a.py` 全部并发断言。

### 3.4 计时记录
- 口述需求与首轮生成：15 min
- 并发压测暴露双领 + 第 1 轮返工重构：38 min
- 补齐同步广播、关闭权限与审计 + 第 2 轮返工验收：37 min
- **合计耗时**：**90 min（约 1.50 小时）**，会话轮数 **6 轮**，正式返工 **2 轮**。

---

## 4. 规划 ROI 核算结论
- 单故事净节省时间：`1.50h − 0.70h = 0.80h`
- 12 个核心故事累计节省：`12 × 0.80h = 9.60h`
- 扣除前期 BMAD 规划文档投入（`4.00h`）：**净收益 `+5.60 小时`**，且显著降低了隐蔽并发缺陷漏入主干的风险。
