# 个人学习空间（Learning Space）

[![CI](https://github.com/ycl-berserk/2026Database/actions/workflows/ci.yml/badge.svg)](https://github.com/ycl-berserk/2026Database/actions/workflows/ci.yml)

《数据库系统概论》大作业 · 选题 2：把与大模型的聊天记录变成可检索、可批注、可复习的课程资料库。

技术上是一个 **PostgreSQL 16 + pgvector 的完整数据库应用**：28 张表、23 个只读权限视图、21 个触发器、22 个函数、86 个索引、基线 + 16 个编号迁移，配套 AST 守卫 + 只读角色的 Text2SQL。上层是 FastAPI + Jinja2 服务端渲染，全部手写参数化 SQL，不使用 ORM。

> 演示数据全部是围绕课程知识点生成的模拟聊天记录，不含真实个人信息。

**规模**：481 项 pytest（265 单元 + 216 集成）· 44/44 数据库验收 · 15 项 Playwright E2E · 演示库 30 个会话 / 420 条消息

---

## 一、数据库设计（主线）

| 对象 | 数量 | 位置 |
| --- | --- | --- |
| 基表 | 28（12 张基线 + 16 张迁移新增） | `sql/schema.sql`、`sql/migrations/` |
| 只读权限视图 | 23（全部 `security_barrier`） | `sql/views.sql` |
| 触发器 | 21（约束、审计、掌握度聚合、群组） | schema + 迁移 |
| 函数 | 22（可见性判定与触发器函数） | schema + 迁移 |
| 索引 | 86（B-tree、部分唯一、GIN、HNSW） | schema + 迁移 |
| 迁移 | 基线 + 16 个编号迁移（001–016） | `sql/migrations/` |
| 数据库角色 | 2（`ls_app` 只 DML / `t2s_reader` 只读视图） | `sql/roles.sql` |

### 1. 概念与逻辑设计

- **E-R**：用户—来源—会话—消息的主干，下游挂课程、成员、标签、批注、复习项。Chen 记法图见 `docs/er-chen.svg`，Mermaid 见 `docs/er.mmd`。
- **关系模式与范式**：所有关系满足 3NF；会话摘要、标签、来源分别拆表，避免多值依赖；`messages.seq_no` 加 `(conversation_id, seq_no)` 唯一约束保证顺序。
- **完整性**：外键全部显式 `ON DELETE` 策略；`CHECK` 约束覆盖角色枚举、评分区间、复习间隔；跨表规则交给触发器（见下）。

### 2. 约束与触发器：把规则放进数据库

| 规则 | 实现 |
| --- | --- |
| 每门课恰好一个 owner | 延迟约束触发器 `courses_enforce_single_owner`（迁移 012），支持同一事务内建课 + 加成员 |
| 知识先修图无环且同属主 | `tag_edges` 触发器做环检测与 owner 校验 |
| 掌握度按答题滚动更新 | `quiz_attempts` 评分触发器按 `0.6×旧分 + 0.4×本次` 聚合到 `knowledge_mastery` |
| 审计只记结构变更 | `SECURITY DEFINER` 触发器写入 `audit_log`：对象、动作、主键、变更列名，不记值、不记密码列 |
| 会话内消息序号连续 | 唯一约束 + 导入事务内按序写入 |

### 3. 索引

- **检索**：`pg_trgm` GIN 支持中文子串（`ILIKE '%关键词%'`）；`vector(1536)` + HNSW 支持可选语义召回。
- **列表**：`(sort_at, id)` 复合索引与游标分页的排序键完全对齐，深分页不做 OFFSET 扫描。
- **唯一性**：部分唯一索引只约束有效记录（如“每用户同平台同账号的来源”）。
- **验证**：`SET enable_seqscan = off` 对比计划写入 `docs/sql-showcase.md`；`scripts/verify.py` 检查索引与数据一致性（排序规则变更防护）。

### 4. 事务与并发

- **导入**：单个会话的写入（来源、会话、消息、批次状态）在一个事务内完成，失败整体回滚；重复导入靠 `ON CONFLICT` 与内容哈希幂等。
- **复习调度**：先 `SELECT … FOR UPDATE` 锁住复习项，再算 FSRS 间隔并回写，避免并发打卡重复推进。
- **并发导入**：`pg_advisory_xact_lock` 串行化同一来源的批次写入。
- **验收**：`scripts/verify.py` 有专门的“异常回滚后计数不变”和“验收写入整体回滚”两项。

### 5. 权限：应用层、SQL 层、数据库层三层防护

1. **应用层**：`require_learner` / `require_course_role` 判定 owner / editor / viewer。
2. **SQL 层**：所有查询都带可见范围过滤（本人来源，或共享课程成员）。
3. **数据库层**：`security_barrier` 视图 + `t2s_reader` 只读角色 + 只读事务 + 3 秒超时；审计触发器兜住结构变更。

`docs/sql-showcase.md` 第 11、12 节给出“同一条 SQL，alice 30 行 / bob 12 行 / admin 0 行”的真实输出；`scripts/rls_experiment.py` 在临时事务里对比 RLS、`security_barrier` 视图与应用层 WHERE 三种隔离方式（全部回滚）。

### 6. 群组共享

账号之间可以建学习群组：建群者自动成为组长，可按用户名/昵称搜索并加入成员，组长可转移或移除成员。共享分三类——课程、会话、知识点，权限为 `read` / `comment`（只读 + 可写自己的批注）。**共享课程会派生其会话与知识点的可见性**，不需要物化共享行；撤销共享只删一行共享记录，不影响内容本身。

可见性只写一份：`app.can_read_course` / `app.can_read_conversation` / `app.can_read_knowledge_point` 四个 `SECURITY DEFINER` 函数，应用层查询与 22 个 `t2s` 视图都调用它们；`t2s_reader` 只被授予这四个函数的 EXECUTE，仍然进不了 `app` schema。

组内讨论用批注线程实现：`annotations.group_id` + `parent_id`，只有同组成员可见；触发器校验“作者是组员、会话已共享给该组、回复同一条消息”。

群组页还有一块**组内掌握度看板**：把共享课程里的知识点按组员作答聚合成平均分，按最薄弱排序；少于 2 人作答的知识点只显示“样本不足”，不暴露个人分数。聚合逻辑在 `app.v_group_mastery`，`t2s.v_my_group_mastery` 供 Text2SQL 使用。

### 7. 知识点与掌握度

知识点是**课程级实体**（`knowledge_points`），不再借用标签；会话通过 `conversation_knowledge_points` 关联，可标注来源 `manual` / `llm` 与置信度。掌握度 `knowledge_mastery(user_id, course_id, knowledge_point_id)` 只由出题练习的评分触发器更新（`0.6×旧分 + 0.4×本次`），理论学习对话永远不写分数。

两类对话在数据库层彻底分开：`app.v_theory_dialogues`（`platform='learning_space'` 且 `mode='theory'`）、`app.v_quiz_dialogues`（`mode='quiz'`）与 `app.v_imported_conversations`（外部导入资料）；对应的 `t2s.v_my_*` 视图共用同一套可见性规则。

AI 抽取知识点走“建议 + 人工确认”：模型返回候选名称、依据与置信度，用户勾选后才写入；无模型时退化为“课程知识点关键词命中 + 会话标签”。

---

## 二、关键 SQL（摘录）

完整 23 段含真实输出的 SQL 见 [`docs/sql-showcase.md`](docs/sql-showcase.md)。

| # | 场景 | 关键技巧 |
| --- | --- | --- |
| 1 | 行级权限视图 | `security_barrier` + `current_setting('app.user_id')`，应用无需拼 WHERE |
| 2 | 会话列表游标分页 | 行值比较 `(sort_at, id) < (:ts, :id)` + 窗口函数一次取总数 |
| 3 | 导入幂等 | `ON CONFLICT (source_id, external_id) DO NOTHING` + 消息内容哈希去重 |
| 4 | 每门课恰好一个 owner | 延迟约束触发器，事务提交时统一校验 |
| 5 | 复习调度 | `SELECT … FOR UPDATE` 锁行 → 计算 FSRS 间隔 → 回写并记事件流水 |
| 6 | 知识先修闭包 | `WITH RECURSIVE` 求全部先修路径与最短深度 |
| 7 | 混合检索 | `pg_trgm` 词法候选 + HNSW 向量候选，RRF 融合两路排名 |

---

## 三、Text2SQL：自然语言查库

自然语言 → SQL → 四道关卡 → 只读执行 → 表格结果 + 审计记录：

1. **AST 守卫**：`sqlglot` PostgreSQL 方言解析，只允许单条 `SELECT` / `WITH`，拒绝嵌套 DML、表函数、锁与危险函数，限定 `t2s` 视图与 CTE 白名单。
2. **EXPLAIN 预检**：估算代价超阈值直接拦截（默认 200 万），避免笛卡尔积拖垮演示库。
3. **只读角色**：`t2s_reader` 只能 `SELECT` 视图，默认只读事务、3 秒语句超时。
4. **行级范围**：视图按 `app.user_id` 过滤，同一句 SQL 换账号就看不到别人的数据。

金标准评测：30 题 + 10 条恶意 SQL + 2 条跨用户用例；当前离线 mock 为 **17/30（56.7%）**，金标准与生成 SQL 合法率 **100%**，越权拦截 **12/12**。配置模型后可用 `--provider llm` 复测。`TEXT2SQL_MODE=auto|mock|llm` 三档可切换。

---

## 四、验收证据

```bash
# 全量测试：481 项（265 单元 + 216 集成，集成测试需先初始化测试库）
.venv/Scripts/python.exe -m pytest

# 数据库验收：44 项 PASS/FAIL，覆盖约束、权限、事务、检索、Text2SQL
.venv/Scripts/python.exe scripts/verify.py --json data/verification/report.json

# 页面 E2E：15 项（需先启动网站）
npm run e2e

# 检索效果：Recall@K / MRR 对照
.venv/Scripts/python.exe scripts/evaluate_retrieval.py --user alice --k 10

# Text2SQL 金标准评测
.venv/Scripts/python.exe scripts/eval_text2sql.py
```

除功能验收外，还有三项可复核的实验：`scripts/rls_experiment.py`（三种隔离方式对比）、`scripts/stats_experiment.py`（实时聚合 vs 物化视图）、`docs/sql-showcase.md`（关键 SQL 的执行计划与真实结果）。

### 4.1 测试分工（3 人）

| 测试人 | 主责模块 | 交叉职责 |
| --- | --- | --- |
| A | 登录/停用/退出、学生与管理员权限、群组邀请与只读共享 | 桌面端安装、覆盖升级、本地/服务器空间切换 |
| B | 建课/改课/删课、JSON/Markdown/粘贴导入、预览确认与去重、会话与检索 | 重启、备份恢复、数据持久化 |
| C | 批注、复习与 FSRS 评分、知识点、出题掌握度、Text2SQL 与 AI 降级 | Chrome/Edge/Safari、390px 移动端 |

三轮执行：

1. **冒烟（P0）**：登录 → 建课 → 导入 → 预览确认 → 打开会话 → 加批注 → 加入复习 → 搜索 → 群组共享，全链路必须一次通过。
2. **模块深测**：各自模块的负向、边界、权限与并发；结束后三人交换模块互测一次，避免“自己测自己”。
3. **回归签收**：重启与备份恢复、跨浏览器/移动端、桌面覆盖升级；S1/S2 清零后签收。

缺陷分 S1 阻塞、S2 严重、S3 一般、S4 视觉；每条附环境、账号、步骤、预期/实际和截图。测试只用模拟数据，使用独立测试实例，每人固定一个账号，不改他人密码、不删他人数据。

---

## 五、快速开始

前置：Docker Desktop、Python 3.12+（Node 20+ 仅 E2E 需要）。

```bash
# A. 一条命令：数据库 + 网站（首次自动建库、迁移、播种）
docker compose up -d --build        # 打开 http://127.0.0.1:8000

# B. 本机开发
docker compose up -d db
uv sync
uv run python scripts/init_db.py --reset   # 演示库 + 测试库
uv run python scripts/seed_demo.py         # 3 账号 / 5 课程 / 30 会话 / 420 消息
uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

| 账号 | 密码 | 身份 |
| --- | --- | --- |
| `alice` | `Alice123!` | 学生；5 门课程 owner |
| `bob` | `Bob123!` | 学生；数据库 viewer、操作系统 editor |
| `admin` | `Admin123!` | 管理员；只看用户、聚合统计、审计与数据库观测 |

密码以 PBKDF2-HMAC-SHA256（210,000 次迭代）存储。迁移：`scripts/migrate.py` / `--check`。备份：`scripts/backup.py`。

### 校内服务器测试账号

> 仅用于课程演示，所有数据都是模拟数据。服务器地址由管理员提供，例如 `http://10.47.242.126:8000`。

登录页底部有 **「查看课程测试账号 →」** 入口（`/demo-accounts`），列出当前可用的测试账号与密码，组员打开这个页面就能自助登录，不需要管理员逐个转发。

- 学生账号：`team01`–`team05`、`student01`（可以建课程、导入、建群、共享）
- 管理员账号不公开，密码只保存在服务器 `~/.admin-credentials`
- 账号密码**不写进本仓库**：本仓库是公开的；服务器上的账号文件是 `deploy/accounts/demo-accounts.csv`（权限 **644**，容器内 `app` 用户需要读权限，已在 `.gitignore` 中），由 `/demo-accounts` 页面读取展示

服务器开启方式（部署时已配好）：`SHOW_DEMO_ACCOUNTS=1`，并把 `deploy/accounts/` 只读挂进容器的 `/accounts`；关闭时把该变量改回 0 即可，页面会返回 404。

---

## 六、扩展能力（非数据库主线）

这些是同一套数据库之上的产品化外壳，答辩时可以一句话带过：

- **AI 学习**：`conversations.mode` 区分理论答疑 / 出题练习，上下文取该课程**已导入**的对话、教材摘录与已保存问答（AI 会话不自我引用），可选向 Crossref 联网补充书目摘要；评分写入 1–10 分掌握度。无模型时退回离线检索与模板题；课程没有可用资料时不开出题练习，长回答无法可靠判定时拒绝打分而不是猜分。
- **错题本**：把未解决的疑问（×3）、标记过 AI 答错的地方（×2）、出题 ≤5 分的题（×2）和复习答错过的卡（×2，逾期再 +1）按知识点聚合排序；可以直接「弄懂了」、出复习卡或跳回原消息，空库也会随答题和批注自动长出内容。
- **整理建议**：一键生成会话摘要与标签建议，只回填表单，用户确认后才落库。
- **采集闭环**：平台导出适配（ChatGPT / Qoder / DeepSeek）、本地工具会话直读（Codex / opencode / Qoder CLI）、采集令牌 + Bearer `/api/ingest`、MV3 浏览器扩展、PWA 分享导入。
- **离线与移动端**：IndexedDB 快照 + 离线批注草稿 + 复习 outbox（事件 ID 幂等同步）；390px 优先的响应式布局，手机底部五个主 tab 与桌面侧栏一致。
- **对外接口**：`ls search` / `ls import` 命令行，以及只读 MCP stdio 工具（令牌显式授予 `annotate` 才能写批注）。
- **桌面个人模式（双空间）**：Tauri v2 安装包（Windows NSIS / macOS DMG），内置裁剪版 PostgreSQL 16 与 PyInstaller sidecar。首次启动先选空间：
  - **本地空间**：数据只在本机、离线可用，界面是「本地书房」：纸面、宋体标题、细线分区、手写便签与朱印，暖光缓慢移动；
  - **服务器空间**：直接打开课程服务器地址，功能与网页端完全一致，身份和课程数据都在服务器上。
  两个空间各自登录、互不影响，本地数据不会自动上传；托盘菜单「切换空间…」可随时切换。最新安装包见 [GitHub Releases](https://github.com/ycl-berserk/2026Database/releases/latest)，打包细节见 [`docs/desktop-packaging.md`](docs/desktop-packaging.md)。

> 边界：AI 能力全部可降级（无 Key 时按钮隐藏或走离线规则，页面标注当前模式）；向量能力默认关闭，未配置 `EMBEDDING_API_KEY` 时检索完全在本地数据库内完成。

---

## 七、文档索引

| 文档 | 用途 |
| --- | --- |
| [`docs/report.md`](docs/report.md) | 课程报告：概念设计 → 逻辑设计 → 关键 SQL → 权限 → 验收 |
| [`docs/design.md`](docs/design.md) | 数据库设计说明：E-R、关系模式、范式、约束、索引、权限、事务 |
| [`docs/sql-showcase.md`](docs/sql-showcase.md) | 23 段关键 SQL 与真实执行结果 |
| [`docs/requirements.md`](docs/requirements.md) | 需求 → 表/视图/触发器 → 验收项 对照表 |
| [`docs/demo-script.md`](docs/demo-script.md) | 8 分钟数据库版演示脚本 |
| [`docs/ai-collaboration.md`](docs/ai-collaboration.md) | AI 协作记录与被否决的方案 |
| [`docs/desktop-packaging.md`](docs/desktop-packaging.md) | 桌面打包、体积预算与发版记录 |
| [`docs/deployment.md`](docs/deployment.md) | 校内服务器部署：环境、备份、升级、防火墙 |
| [`docs/student-guide.md`](docs/student-guide.md) | 学生上手指南：登录 → 建课 → 导入 → AI 学习 |
| [`docs/handoff.md`](docs/handoff.md) | 交接：当前基线、代码地图、下一步 |
| [`docs/archive/roadmap.md`](docs/archive/roadmap.md) | 归档：v2 路线图（不再维护） |

---

## 八、已知限制

- 单机课程项目，未做分布式部署与高并发压测；并发导入依靠唯一键与 `pg_advisory_xact_lock`。
- 中文检索默认 `pg_trgm` + `ILIKE`；演示库只有 420 条消息，规划器通常选顺序扫描，索引能力通过 `SET enable_seqscan = off` 的对比计划验证。
- 向量能力需部署方配置 `EMBEDDING_API_KEY`；未配置或调用失败时自动退回词法检索，页面标注当前模式。
- 模拟数据中多个会话共享常用追问句，因此“重复消息检测”会命中这些模板句，属刻意保留的演示素材。
- macOS 安装包由 CI 构建并做过冒烟，尚未在真机人工验收；安装包未签名/未公证。
