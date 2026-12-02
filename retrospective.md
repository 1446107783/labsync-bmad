# 复盘与实验分析报告（Retrospective）— LabSync

> **实验范围说明**：依据课程作业裁剪规范，本项目完整执行 **实验 A（规划深度对照实验）** 并量化评估 **`bmb` 自定义并发审查工作流** 效果；**实验 B（第 3 周变更注入）按要求免做**。

---

## 1. 项目全局核心度量汇总（双冲刺 + 整改回归 / 14 Stories）

| 核心度量指标 | 统计结果 | 说明与证据位置 |
| :--- | :--- | :--- |
| 计划并交付的 Epic / Story 数量 | **4 Epics / 14 Stories** | 全部完成并通过整改回归（详见 `sprint-status.yaml`） |
| 自动化测试用例数与通过率 | **23 / 23（100% 通过）** | 覆盖 RBAC、20 并发抢占、10 并发 CAS、冲突审计持久化、零快照增量同步、统计窗口交集、FR-13 组合检索与 FR-14 公告关闭并发（`tests/`） |
| 实测性能基线（整改前基准 / 整改后实测） | 双窗 WS 40 次 P95 = **14.7 ms**（沙箱 30 次 27.4 ms）；新库单进程冷启动 **0.26–1.10 s** | 均远优于 `NFR-02 (<200ms)` 与 `NFR-03 (<3s)` |
| 人机决策日志总数 / 否决重构数 | **18 条 / 7 条否决重构（38.9%）** | 全部含五要素并回指 FR/NFR/ADR（详见 `decision-log.md`） |
| `bmb` 自定义工作流拦截的高危缺陷数 | **4 个（2 个 BLOCKER + 2 个 CRITICAL）** | 均在合入前拦截并修复（详见第 3 节） |

---

## 2. 实验 A：规划深度对照实验（15 分核心项）

### 2.1 实验设计与难度可比性说明
为客观评估 BMAD 上游规划产物（`PRD` + `architecture.md` + `epics.md` + `project-context.md`）对智能体编码质量的实际影响，选取状态机复杂度与并发互斥难度高度相当的两个故事进行对照：
- **实验组（X）— Story 2.2（乐观锁协同修改与释放）**：涉及鉴权校验、状态前置检查、SQL 原子版本号 CAS（`WHERE id = ? AND version = ?`）、409 冲突快照返回、`global_seq` 递增与实时广播。执行时提供完整 BMAD 上游产物。
- **对照组（Y）— Story 4.3（闲置算力公告板：发布/认领/关闭）**：同样涉及鉴权校验（仅发布者/管理员可关闭）、状态前置检查（仅 `OPEN` 可认领或关闭）、SQL 原子 CAS 防双领/防关闭与认领竞态、409 冲突快照返回与实时广播。执行时在干净会话中**仅提供口述需求，不提供任何 BMAD 上游文档**。
- **实验环境记录**：
  - 操作者：黄宇豪（2601027166）
  - 执行日期：2026-11-25
  - 宿主与模型：WorkBuddy AI / DeepSeek-V4.1-Flash
  - 评审标准：统一采用 `_bmad/custom/workflows/concurrency-audit/checklist.md` + 自动化并发压测脚本
  - **原始会话、首轮输出、评审驳回与计时明细**：详见 [_bmad-output/implementation-artifacts/experiment-a-evidence.md](./_bmad-output/implementation-artifacts/experiment-a-evidence.md)

### 2.2 五项核心度量指标对比表

| 核心度量指标 | 实验组：Story 2.2（完整 BMAD 上游产物） | 对照组：Story 4.3（无上游产物、纯口述） | 差异与量化结论 |
| :--- | :---: | :---: | :--- |
| **1. 会话轮数（完成至验收通过）** | **2 轮**（含预检对齐 CAS SQL） | **6 轮** | BMAD 减少 **66.7%** 沟通与纠偏轮次 |
| **2. 首轮代码评审通过率** | **100%（预检修正后正式 CR 1/1 一次通过）** | **0%（首轮被驳回）** | 上游精确 AC 与规约显著提升一次正确率 |
| **3. 违反 `project-context.md` 次数** | **0 次** | **4 次** | 对照组违背了 `RULE-01`（无事务锁）、`RULE-03`（未递增 `global_seq`）、`RULE-05`（409 缺快照）、`RULE-06`（逻辑堆进 `main.py`） |
| **4. 与 `architecture.md`（ADR）冲突次数** | **0 次** | **2 次** | 对照组首轮采用“先 SELECT 再 UPDATE”（冲突 `ADR-001`）且跳过 WS 广播（冲突 `ADR-002`） |
| **5. 返工故事数 / 返工轮次** | **0 次正式返工** | **1 个故事返工 2 轮** | 补齐上游约束后才通过 10 并发认领与关闭竞争压测 |

> **口径核清说明（关于 Story 2.2 与 DL-06 的先后关系）**：在 Story 2.2 实现阶段，智能体初次草稿曾尝试在 Python 层比对 `version`，人类成员在提交正式 `code-review` 前的自查预检中依据 `ADR-001` 与 `GATE-CONC-02` 即时驳回并重构为 SQL CAS（记录为 `DL-06`），因此进入正式评审流程时 1 轮通过（无跨轮返工）。

### 2.3 规划投入产出比（ROI）核算
按讲义公式 **`净收益 = 12 × 单故事节省工时 − 规划投入工时`** 估算：
- 前期 BMAD 规划阶段（`product-brief`、`PRD`、`DESIGN`、`architecture`、`epics`、`project-context`）累计投入约 **`4.0` 小时**。
- 对比 Story 2.2（约 `0.7` 小时完成）与 Story 4.3（含 2 轮返工与并发排错共耗时约 `1.5` 小时），单故事平均节省约 **`0.8` 小时**。
- 按 12 个核心故事计算：`12 × 0.8h − 4.0h = +5.6 小时`（净节省约 5.6 小时，且尚未计入避免后期并发缺陷返工的质量收益），结论：**在并发与强同步要求较高的系统中，BMAD 上游规划投入显著划算**。

---

## 3. 整改阶段发现的真实工程缺陷与修复闭环
在完成初版 13 项测试后，通过实机双窗联调与网络面板深度审查，进一步暴露并闭环修复了 5 项深层问题：
1. **409 冲突审计被事务回滚撤销**：原实现于 `write_tx()` 内写审计后再抛 `HTTPException(409)` 触发 `ROLLBACK`。已改为业务事务无改动退出后通过 `_persist_conflict_audit()` 独立事务提交审计，并用 `test_conflict_audit_persistence_time_version_and_renew` 回归锁死。
2. **连续 WS 事件多发快照请求**：原前端 `handleIncomingEvent` 在 `seq === lastSeq + 1` 时仍调用了 `fetchSnapshot("ws-incremental")`。已重构为完整实体载荷 + `applyIncrementalEvent()` 零快照增量合并，并加入补帧请求合并与防旧快照覆盖保护。
3. **统计窗口与有效机时口径偏大**：原统计未设窗口上界且把未签到/提前释放预约全时段计入。已改为 `[now - days, now]` 窗口交集与实际使用时段计算，前端新增 7/30 日切换与成员爽约率展示，API 与 CSV 共享同一口径。
4. **PRD 遗漏项补齐（FR-13 & FR-14）**：补齐审计 `user_id`/`actor_name`/`start_time`/`end_time` 组合检索，以及闲置公告关闭接口 `POST /api/idle-board/{id}/close`（含发布者/管理员鉴权与关闭/认领并发 CAS）。
5. **新版 `httpx >= 0.28` 兼容**：测试客户端自动适配 `ASGITransport`，确保在 Python 3.11–3.14 各版本环境中零报错运行。

---

## 4. 自定义 `bmb` 工作流（`bmad-concurrency-sync-review`）实战成效（加分项）

| 门禁编号 | 关联 Story | 拦截的真实缺陷 | 修复后验证方式 |
| :--- | :--- | :--- | :--- |
| `GATE-CONC-01` | Story 2.1 | 智能体初版使用默认 `DEFERRED` 事务，20 并发下触发 `SQLITE_BUSY` | 统一封装 `BEGIN IMMEDIATE` + `RLock`，20 并发压测 0 错误 |
| `GATE-CONC-02` | Story 2.2 | 初稿仅在 Python 层校验 `version`，未下推至 SQL `WHERE` | 改为原子 CAS SQL + `rowcount == 1` 校验，10 并发压测通过 |
| `GATE-SYNC-01` | Story 2.4 | 后台僵尸回收协程释放资源后未递增 `global_seq` 与广播 | 接入 `bump_global_seq` + `broadcaster.broadcast_many` |
| `GATE-SYNC-02` | Story 3.2 | 前端 WS 重连与连续事件处理不严谨，存在补帧盲区与多余快照 | 补齐零快照增量合并、`onopen` 对齐与补帧队列防覆盖 |

### 3.1 二次对齐整改闭环（23/23 全量回归）
- 补齐 `FR-02` 已有资源资料编辑接口 `PUT /api/resources/{id}` 及管理台编辑弹窗。
- 补齐 `FR-06/07` 预约到期流转为 `COMPLETED` 后的审计记录与候补自动递补。
- 补齐扫描线峰值并行配额校验、原持有人并发转让/释放 CAS 统一返回 `409 VERSION_CONFLICT` 与 409 实时刷新审计页。
