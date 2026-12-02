# LabSync — 课题组 GPU 算力节点与实验设备协同调度及实时看板系统

> 基于 **BMAD-Method v6.12.1** 与多智能体敏捷开发课程作业规范构建（按要求免做「实验 B：第 3 周变更注入」），聚焦**高并发修改防冲突（乐观锁 CAS + 排他事务）**与**全员实时状态强同步（单调递增 `global_seq` + 零快照增量合并 + 缺口自愈）**，配套自定义 `bmb` 并发审查加分工作流。

---

## 1. 一键启动与自动化测试（零复杂运维）

### 环境要求
- Python `3.11+`（内置 SQLite WAL 模式自动建库并加载演示数据，无需外部数据库或消息队列）

### 方式一：局域网多主机一键启动（推荐，支持电脑 + 手机实时联动）
- **Windows**：直接双击根目录的 **`启动局域网LabSync.bat`**
- **macOS / Linux**：在根目录运行 `python3 lan_launcher.py`
- 本机访问 `http://127.0.0.1:8000`，同局域网其他电脑/手机访问终端打印的 `http://<你的局域网IP>:8000`（自动过滤代理虚拟网卡 `198.18.x.x`）。

### 方式二：标准 Uvicorn 启动
```bash
pip install -r requirements.txt
uvicorn src.backend.main:app --host 0.0.0.0 --port 8000 --reload
```

> 预置演示账号（也支持在独立登录页直接注册新成员）：
> - 管理员：`admin` / `admin123`（张教授）
> - 学生：`alice` / `123456`（陈思远）、`bob` / `123456`（李明）、`carol` / `123456`（王雨桐）、`dave` / `123456`（赵子轩）

### 运行全量自动化测试（23 项用例，含 20 路并发抢占与 WS 丢包自愈断言）
```bash
# 方式一：使用 Python 标准库 unittest（零额外测试依赖）
python3 -m unittest discover -s tests -v

# 方式二：使用 pytest
pytest -v
```

### 课程演示录屏
- 文件：`labsync-demo-video.mp4`（9 分 13 秒高清有声字幕版，14.52 MB，基于 v3.0 界面实机录制）
- 覆盖内容：架构取舍与人类否决、独立登录注册、浅/深双主题、双窗实时增量同步、409 弹窗收起与审计实时刷新、7 天时间轴、CAS 编辑转让、P3/P1 候补递补、紧急插队审批、闲置算力板、模拟丢包自愈、`pytest -v` 23/23 实跑、实验 A 量化 ROI 复盘及 `bmb` 加分门禁

---

## 2. 仓库交付物索引（10 项必交物 + Word 版说明 + DESIGN 设计文档 + 1 项 bmb 加分）

| 路径 | 阶段 / 类型 | 核心内容 |
| :--- | :--- | :--- |
| `ReadMe.docx` | 根目录必交（Word 版） | 与 BMAD 智能体交互的完整过程（四阶段实录、7 次否决、实验 A 与 bmb 成效）+ 最终项目完整文件结构与模块追溯 |
| `README.md` | 根目录必交 | 启动与测试步骤、交付物索引、组员分工、AI 使用声明 |
| `decision-log.md` | 根目录必交（25 分） | 18 条人机决策日志（含 7 条否决/实质重构 AI 输出，完整五要素） |
| `retrospective.md` | 根目录必交（15 分） | 5 项核心度量表、实验 A 深度对比与 ROI 核算、bmb 拦截量化成效（注明实验 B 免做） |
| `_bmad/custom/workflows/concurrency-audit/` | **bmb 加分项（≤5 分）** | `bmad-concurrency-sync-review` 并发与同步一致性专项审查工作流与清单 |
| `_bmad-output/planning-artifacts/product-brief.md` | 阶段 1 | 痛点陈述、目标用户、成功度量、明确不做的范围边界 |
| `_bmad-output/planning-artifacts/PRD.md` | 阶段 2 | `FR-01` ~ `FR-14` 功能需求 + `NFR-01` ~ `NFR-04` 可测非功能需求与追溯链路 |
| `_bmad-output/planning-artifacts/DESIGN.md` | 阶段 2 | 实时看板布局、同步状态胶囊与 409 冲突恢复交互规范 |
| `_bmad-output/planning-artifacts/architecture.md` | 阶段 3 | `ADR-001` ~ `ADR-006`（含否决备选方案与 FR/NFR 回指） |
| `_bmad-output/planning-artifacts/epics.md` | 阶段 3 | 4 个 Epic / 14 个 Story，每条 AC 可直接映射为测试断言 |
| `_bmad-output/planning-artifacts/project-context.md` | 阶段 3 | 锁定技术栈版本与 10 条硬性实现规约（`RULE-01` ~ `RULE-10`） |
| `_bmad-output/implementation-artifacts/sprint-status.yaml` | 阶段 3-4 | 双冲刺 14 个故事状态流转、返工与评审轮次记录 |
| `src/` & `tests/` | 阶段 4 | 可运行前后端完整工程（独立登录注册、6 视图双主题、移动端适配）与 23 项自动化测试 |

---

## 3. 组员分工

| 姓名 / 学号 | 负责模块与交付产物 |
| :--- | :--- |
| 黄宇豪 / 2601027166 | 后端实现：`db.py`（SQLite WAL 仓储层与事务封装）、`services.py`（预约 CAS 并发引擎、候补递补、僵尸回收、统计口径）、`main.py` 路由与生命周期、`auth.py` 鉴权、`sync.py` 广播器 |
| 陈乐言 / 2601020057 | 前端与交互：`src/frontend/*`（六视图双主题、序列号增量同步状态机、409 冲突恢复）、`lan_launcher.py` 局域网启动器、`decision-log.md` 与 `retrospective.md` 撰写 |
| 林大豪 / 2601020063 | 规划与质量：`product-brief.md`、`PRD.md`、`DESIGN.md`、`architecture.md`、`epics.md`、`project-context.md`；`tests/*` 23 项自动化用例、实验 A 证据归档与计时、后端生命周期与鉴权的工程化改造 |

---

## 4. AI 使用声明
本项目遵循课程《BMAD-Method 与多智能体敏捷开发》规范，在需求规划、架构评审、代码生成与测试编写环节使用 AI 辅助开发。所用模型：**gemini4neon**、**DeepSeek4.1Flash**、**ChatGPT6.2sol**。所有关键架构决策（`ADR-001` ~ `ADR-006`）、硬性工程约束（`RULE-01` ~ `RULE-10`）、对 AI 默认输出的 7 次否决/重构以及最终代码运行验证均由人类成员主导把关，完整过程记录于 `decision-log.md`。
