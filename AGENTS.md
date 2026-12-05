# AGENTS.md

面向 coding agent 的仓库地图：命令、边界、危险面。项目定位、功能列表与架构叙述见 `README.md`，
工作流程见 `docs/workflow/README.md`，本文件不重复它们。

## 工作流入口

完整流程（调研 → 分析 → spec → 开发 → 测试 → review → 提交 → 推送）见 `docs/workflow/README.md`，
spec 四件套模板见 `docs/specs/_TEMPLATE/`，提 PR 前自查见 `docs/workflow/checklists/`。
档位判定：**trivial**（单点、可一眼验证、无接口/数据影响）直接做，PR 描述里写迷你 spec 即可；
**非平凡**（跨模块、改行为、不可逆操作、多轮会话）先在 `docs/specs/<slug>/` 落四件套并等批准，再动代码。

## 命令

除标注「未实测」的行外，下表命令均在本仓库实际执行过（Python 依赖装在 `.venv/`，见 README 安装步骤）。
`pytest.ini` 已设 `addopts = --basetemp=.pytest-tmp`、`asyncio_mode = auto`、`pythonpath = src`，
故测试命令统一显式带 `PYTHONPATH=src:.`，与 CI 同口径。

| 用途 | 命令 |
|---|---|
| 安装（**未在本 worktree 实测**：按任务约束不创建 `.venv`，命令取自 README） | `python -m venv .venv && .venv/bin/pip install -r requirements.txt`（CI 精简依赖：`requirements-ci.txt`） |
| 全量回归 | `PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q` |
| 单个测试文件 | `PYTHONPATH=src:. .venv/bin/python -m pytest tests/harness/test_run_queue.py -q` |
| 单条用例 | `PYTHONPATH=src:. .venv/bin/python -m pytest "tests/harness/test_run_queue.py::test_factory_selects_kafka_over_redis_then_inprocess" -q` |
| 关键字筛选 | `PYTHONPATH=src:. .venv/bin/python -m pytest tests/harness/test_run_queue.py -k "kafka_consumer" -q` |
| lint（显式规则子集，仅变更文件） | `ruff check --select F821,F811,F401 $(git diff --name-only origin/main..HEAD -- '*.py')` |
| 工作流验收门 | `python3 scripts/workflow_gate.py --baseline origin/main --json reports/gate/workflow-gate.json` |
| 评测门（离线） | `python scripts/evaluation_gate.py --output reports/evaluation-gate.json` |
| secrets 扫描（未接 CI） | `python3 scripts/scan_secrets.py --project-root . src/` |
| 前端构建 / 单测（**未实测**：本工作区无 `frontend/node_modules`） | `npm --prefix frontend install && npm --prefix frontend run build` / `npm --prefix frontend test` |
| 后端启动 | `PYTHONPATH=src:. .venv/bin/python -m uvicorn backend.app.main:app --host 127.0.0.1 --port 8000 --workers 1`（实测到 `Application startup complete`；未逐个探测路由） |
| 数据库迁移 | `PYTHONPATH=src:. .venv/bin/python -m alembic upgrade head`（需可达的数据库，未实测） |

lint 口径说明：仓库**没有任何 ruff 配置**（无 `ruff.toml`、`.ruff.toml`、`pyproject.toml`、`Makefile`、
`.pre-commit-config.yaml`），不带 `--select` 的全树 `ruff check src/` 报 2164 项历史命中。因此 lint
门禁必须是「显式规则子集 + 只扫变更的 `.py` 文件」，全仓命中清单见 `docs/workflow/README.md` §11。

## 架构边界

| 目录 | 职责 | 改动前先看 |
|---|---|---|
| `src/deepresearch_agent/` | 核心库：`harness/`（run 生命周期、checkpoint、driver、runtime）、`agents/`（planner/worker/reporter/multi_agent）、`retrieval/`、`search/`、`graph/`、`pipelines/`、`llm_gateway/`、`persistence/`、`memory/`、`evaluation/`、`observability/`、`sessions/`、`evolution/`、`queueing.py`/`worker.py`/`events_*.py`（Kafka/Redis 传输层） | `docs/specs/coreact-consolidation/`（编排语义事实来源）、`docs/RUN-FLOWS.md` |
| `backend/app/` | FastAPI 边界：`api/`（路由）、`services/`（用例编排）、`schemas/`（契约）、`tenancy.py`（租户隔离） | 路由改动同步 `frontend/src/api/` 与 `docs/specs/*/acceptance.md` 契约条目 |
| `frontend/` | Vite + React + TS 单页应用；`npm run build` 先跑 `tsc --noEmit` | 类型错误即门禁失败，无独立 lint 步骤 |
| `tests/` | 按域分目录：`harness/` `api/` `retrieval/` `persistence/` `memory/` `llm_gateway/` `observability/` `evaluation/` `evolution/` `models/` `acceptance/` `smoke/` | 新增行为要有对应域的测试，不接受只靠手工验证 |
| `docs/specs/` | 每个特性一个目录：`proposal.md`（Why）、`design.md`（What/如何）、`tasks.md`（逐任务验收 + 实际证据）、`acceptance.md`（需求—任务—验收矩阵） | **决策事实来源**，与代码冲突时以 spec 为准并显式改 spec |
| `scripts/` | gate 风格脚本（确定性、离线、退出码表达结论）：`workflow_gate.py`、`evaluation_gate.py`、`scan_secrets.py`、`backup_drill_gate.py`、`migrate.py` | 新 gate 保持 stdlib only + `--json` 产物 |
| `evals/`、`perf/`、`observability/` | 评测集与阈值、性能基线、监控面板配置 | 阈值改动会影响 `scripts/evaluation_gate.py` 结论 |

## Landmines（危险面）

- **历史 Run / checkpoint 数据不可改写**：`data/`、`cache/`、`outputs/` 里的既有 run、checkpoint、
  事件日志是历史证据。修复要前向兼容（新 run 生效、旧 run 只读迁移脚本处理），不要就地改 JSON。
- **既有 spec 的已完成结论不可回填式改写**：`docs/specs/` 下已交付目录（尤其 `coreact-consolidation/`、
  `coreact-orchestration/`、`file-splitting/`、`production-readiness/`、`runtime-hardening/`）的结论、
  基线数、验收判定是当时的记录。新工作开新目录，不要在旧 `tasks.md` 里补写"已完成"。
- **`docs/specs/` 是决策事实来源**：范围、非目标、兼容门禁只在聊天记录里说过 = 不存在。
- **离线可复现原则**：`scripts/evaluation_gate.py` 与 `scripts/workflow_gate.py` 不得依赖真实 LLM、
  Neo4j、Postgres、Kafka 或网络。引入外部依赖即破坏门禁。
- **运行产物不入库**：`data/`、`cache/`、`outputs/`、`.pytest-tmp/`、`__pycache__/`、`*.db` 已被
  `.gitignore` 覆盖；**`files/` 和 `reports/` 未被忽略**（`files/` 仅跟踪 1 个演示 PDF）。
  把 gate 证据写到 `reports/gate/<slug>/` 后必须自行清理，别让它进 `git add -A`。
- **secrets**：`.env` 内容（真实 `OPENAI_API_KEY`、数据库口令、Kafka 凭据）不得出现在代码、文档、
  测试夹具、提交信息或日志里。`.env.example` 只放占位值。`scripts/scan_secrets.py` 只报命中位置，
  永不打印密钥值——扩展检查时保持这个性质。
- **CI 现状**：`.github/workflows/ci.yml` 有 `backend-tests`、`frontend-build`、`postgres-compat`、
  `kafka-compat`、`backup-restore-drill` 五个 job。`scripts/evaluation_gate.py` 是已生效门禁；
  `scripts/scan_secrets.py` 与 `scripts/workflow_gate.py` **未接入 CI**，文档一律按"可选接入"描述。
  改 CI 需要用户明确决定，不要顺手加。
- **测试基线**：全量回归在无 `OPENAI_API_KEY` 的环境会有 6 个既有失败（工厂路径需要 key，CI 用
  `sk-dummy` 注入）。看到这 6 个不要当成自己改坏的，也不要靠加假 key 掩盖。

## 写作与提交

- 提交信息：Conventional Commits + 中文摘要，`type(scope): <阶段标记> <中文摘要>`，
  如 `feat(sources): S4 多来源验收语义`、`docs(readme): 补充评测口径`。规则与 scope 取值见
  `docs/workflow/commit-convention.md`。该规范自 `docs/specs/dev-workflow/` 特性合入起生效
  （`main@02daa48`，2026-12-05），只判定该点之后的新增提交；合入前的历史提交（如 `176ba39`
  `feat(phase-2):完成阶段2开发：…`，冒号后无空格）不回溯改造，也不按该规范判为不合格。
- 一次提交一个可解释的变更；不混无关文件。禁止 `git commit --no-verify`。
- 文档与代码同步：改行为要同步对应 `docs/specs/<slug>/`，否则 `workflow_gate.py` 的 `spec` 项会 BLOCK。
