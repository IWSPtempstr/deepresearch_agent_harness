# Proposal: T-4xx 开发工作流落地（AGENTS 地图 + 八阶段流程 + 机器验收门）

## 1. 背景与状态

- 基线：`main@467a4ad`（完整 sha `467a4adb8f0182064669029d1a8d0b41fb4434d1`，等于 `git merge-base origin/main HEAD` 的实际输出），2026-12-05 静态阅读 + 命令实测盘点。
- 基线质量快照（评审侧按此归因，全部为实际执行结果）：
  - 全量回归 `PYTHONPATH=src:. /home/deepresearch_agent_harness/.venv/bin/python -m pytest tests/ -q` → **679 passed / 6 failed / 4 skipped**，13 warnings，耗时 66.11s。日志：`/tmp/wf_base_pytest.log`。
  - 既有失败项 6 条，根因均为环境依赖（本机无 `OPENAI_API_KEY`，CI 以 `sk-dummy` 注入），非真实缺陷：
    `tests/api/test_coreact_only_entry.py::test_factory_path_always_coreact_for_plan_execute_report`、
    `tests/harness/test_coreact_brief_flow.py::test_coreact_bundle_uses_brief_builder_and_structurally_excludes_reflector`、
    `tests/harness/test_coreact_brief_flow.py::test_factory_planner_pipeline_end_to_end`、
    `tests/harness/test_role_injection.py::TestFactoryInjection::test_bundle_components_use_role_models`、
    `tests/harness/test_role_injection.py::TestFactoryInjection::test_no_role_models_falls_back_to_global`、
    `tests/harness/test_role_injection.py::TestDriverControllerWiring::test_coreact_controller_uses_role_model`。
  - lint 基线（ruff 0.17.4，只读调用）：`ruff check src/` → **2164 项**；`ruff check --select F821,F811,F401 src/` → **3 项**；扩到 `src/ tests/ scripts/ backend/` → **4 项**。清单见 `docs/workflow/README.md` §11。
  - `git diff --check` 在开工点干净。
- 用户要求：联网调研后给出完整工作流程（方案调研、分析、设定 spec、开发、测试、code review、提交、推送），并在**本项目落地实施**；沿用既有 SDD 惯例，不另起体系、不重命名既有目录。
- 本次交付范围：规范文档（根 `AGENTS.md`、`docs/workflow/`、`docs/specs/_TEMPLATE/`）+ 一个 stdlib-only 机器门脚本 `scripts/workflow_gate.py` + 本规范目录。**不修改任何业务代码、测试用例、既有 `docs/specs/*`、`requirements*.txt`、`pytest.ini`、`.github/workflows/ci.yml`。**
- 状态：`delivered`（PR #8 已由人工于 2026-12-05 以 **squash merge** 合入 `main`，合并提交 `02daa485c2a00d5d9d12bb380df70ffca5bb67bf`，
  父提交即本节基线 `467a4ad`；分支提交链 `1720b3e`→`35c9c06`→`44be6e3`→`74e9e0e`→`57c0dc8` 不是 `main` 的祖先，
  查询入口见 PR https://github.com/IWSPtempstr/deepresearch_agent_harness/pull/8 。本特性会话内未 push `main`、未 merge、未 approve 自身 PR，合入由人工决定并执行）。

<!-- 填写指引
- 基线 sha 必须是开工那一刻 origin/main 的提交，后续不得改成"当时最新的 main"。
- 基线质量快照必须是实际跑出来的数字。跑不动就写"未跑通 + 原因"，不许留空、不许抄历史数字。
- 没有基线快照 = 评审侧无法判断失败是否新引入，会被打流程 blocker。
-->

## 2. 问题

1. 仓库已有成熟的 SDD 实践（`docs/specs/coreact-consolidation/` 四件套 + 逐任务「实际证据」），但**没有任何一处把它写成可执行流程**：`AGENTS.md` 不存在，`docs/workflow/` 不存在，新会话/新 worker 只能靠模仿历史 spec 猜格式。
2. 「做完了」没有机器判据。`scripts/evaluation_gate.py` 只管评测阈值，`scripts/scan_secrets.py` 有脚本但**无任何 CI job 调用**（`.github/workflows/` 只有 `ci.yml`，五个 job：`backend-tests`/`frontend-build`/`postgres-compat`/`kafka-compat`/`backup-restore-drill`），空白错误、lint、密钥、spec 占位全靠人眼。
3. 命令口径在文档里不一致：`pytest.ini` 设了 `addopts = --basetemp=.pytest-tmp`、`asyncio_mode = auto`、`pythonpath = src`，但 agent 常漏 `PYTHONPATH=src:.` 而跑到另一套解析路径；单测试文件/单用例的变体无人记录。
4. lint 无配置（无 `ruff.toml`/`pyproject.toml`/`Makefile`/`.pre-commit-config.yaml`），全树 `ruff check src/` 报 2164 项，导致"跑 lint"这一动作在实践里不可用——必须收窄成显式规则子集 + 只扫变更文件。
5. 历史 spec 有欠债：`--all` 口径下受检 6 个目录 / 解析 55 个任务块 / 命中 38 处缺「实际证据」（集中在 4 个目录）。若不写清，第一次 BLOCK 报的是历史而非本次改动，门禁随即被忽略而失效。

## 3. 目标架构与范围

目标形态：**一份地图（`AGENTS.md`）+ 一份流程事实来源（`docs/workflow/README.md`）+ 一套模板与清单 + 一个确定性机器门**，四者互相引用、口径一致，且机器门的输出契约可被评审侧写死消费。

- `AGENTS.md`（新增，仓库根）：命令表（安装/全量/单文件/单用例/关键字/lint 子集/工作流门/评测门/secrets/前端/后端/迁移，逐条实测或显式标注未实测）、架构边界表、Landmines、工作流入口与档位判定。唯一入口，不重复 README 的功能叙述。
- `docs/workflow/README.md`（新增）：八阶段（调研→分析→spec→开发→测试→code review→提交→推送收尾），每阶段固定 输入/动作/退出条件/证据/回退规则；§0 三档严格度；§9 角色分工与并行隔离；§10 机器门调用方契约；§11 历史欠债清单；§12 可选 CI 接入方案（**只写方案，不改 `ci.yml`**）。
- `docs/workflow/commit-convention.md`（新增）：现行 Conventional Commits + 中文摘要的形式化（type 集合、scope 取值、`Sx`/`BC-0x`/`RG-0x`/`T-4xx` stage 前缀、禁止事项）。
- `docs/workflow/checklists/`（新增）：`spec-readiness.md`、`self-review.md`、`pr-description.md`（PR 字段名 `关联 spec 路径` 为中文，评审侧按此读取）。
- `docs/specs/_TEMPLATE/`（新增）：`proposal/design/tasks/acceptance` 四件套，结构对齐 `docs/specs/coreact-consolidation/`，含 `<!-- 填写指引 -->` 与"不能填 done 的信号"。`_` 前缀目录由机器门按模板排除。
- `scripts/workflow_gate.py`（新增）：五项检查 `whitespace/ruff/secrets/spec/pytest`，独立 pass/fail/skip，stdout 末行 `VERDICT: PASS|BLOCK|ERROR`，`--json` 写九键机器可读产物，`--evidence-dir` 可选落盘。stdlib only。

## 4. 非目标

- **不改任何业务代码与测试用例**：本特性只新增文档与一个 gate 脚本；lint 命中的 4 项既有问题（3 处 F811 重定义 + 1 处 F821）不在本次修复范围，修复属独立重构任务。
- **不做效果实验与性能优化**：不评估 gate 对开发速度的影响，不做基准测试。
- **不清理/回填历史 spec 的「实际证据」**：`coreact-orchestration`、`file-splitting`、`production-readiness`、`runtime-hardening` 的结论是当时的记录，按 landmine 规则不得改写，只在 `docs/workflow/README.md` §11 列清单。
- **不新建 ruff 配置、不新增依赖、不装 git hook、不改 CI**：`ruff.toml`/`pyproject.toml`/`.pre-commit-config.yaml`/`Makefile` 均不引入（会一次性改变全仓 lint 语义，需单独批准）。
- **不做跨特性重构**：不合并 `docs/acceptance/` 与 `docs/specs/`，不建全仓统一验收矩阵文件。

## 5. 兼容与数据门禁

- 历史 Run / checkpoint / `data/`、`cache/`、`outputs/`、`files/` 一律**只读**：本特性不读写任何运行产物，gate 亦不得触碰（保持离线、无外部服务依赖）。
- 既有 `docs/specs/<feature>/` 的已完成结论不可回填式改写；本目录是**新增**，与既有 spec 无冲突，仅引用 `coreact-consolidation/` 作为格式样例。
- CI 变更是需批准动作：`.github/workflows/ci.yml` 本次**未修改**，§12 只给可粘贴方案；接入与否由用户决定。
- git hook 安装（pre-commit/pre-push）会改变所有开发者的本地提交行为，属需批准动作，本次不装。
- gate 的证据落盘目录 `reports/gate/<slug>/` **未被 `.gitignore` 覆盖**：调用方必须自行清理或加入忽略列表，禁止把证据文件提交入库。本次所有自测证据写在 `/tmp` 下，工作区无残留。
- 密钥门禁：`.env` 内容（真实 key、口令、凭据）严禁出现在文档、代码、测试夹具、gate 输出、提交信息与 PR 描述中。`scripts/scan_secrets.py` 只报命中位置、永不打印值，gate 复用该性质。

## 6. 验收目标

- G1：根 `AGENTS.md` 存在，命令表每条命令要么实测通过要么显式标注「未实测」+ 原因。判定方式：人工读 + 逐条执行记录（见 tasks T-402 实际证据）。
- G2：`docs/workflow/README.md` 八阶段齐备，每阶段含输入/动作/退出条件/证据/回退规则五要素。判定方式：`grep -c "回退规则" docs/workflow/README.md` ≥ 8 且逐节人工核对。
- G3：`docs/specs/_TEMPLATE/` 四件套齐备且结构与 `docs/specs/coreact-consolidation/` 对齐。判定方式：`ls docs/specs/_TEMPLATE/` = 4 个文件；对照样例逐节核对。
- G4：`scripts/workflow_gate.py` 五项检查、三值 verdict、退出码 0/1/2 严格 1:1，且 JSON 九键 + `checks[]` 五键契约稳定。判定方式：`--json` 产物 + schema 断言命令（tasks T-406）。
- G5：gate 自测覆盖 4 个失败场景 + 1 个 skip 场景，每个都有实际命令与输出。判定方式：tasks T-406「实际证据」中的用例清单与 JSON 路径。
- G6：`--baseline origin/main` 在本分支自身变更上输出 `VERDICT: PASS`，`spec` 项因本目录证据齐备而为 `pass`。判定方式：gate 原样输出。
- G7：无新增依赖、无 CI 改动、无 git hook、无历史 spec 改写、无运行产物入库。判定方式：`git status --porcelain` + `git diff --stat origin/main...HEAD` 文件清单。
- G8：密钥零泄露。判定方式：gate `secrets` 项 + `python3 scripts/scan_secrets.py --project-root . <新增文件>` 退出 0。

## 7. 交付方式

依照 tasks.md 分阶段：实现 → 正确性测试 → 独立 code review → 修复/复审 → 本地提交 → 推送开 PR。
本目录四件套在实现完成后回填真实「实际证据」（非占位）；未验证项在 `acceptance.md` §4 与 PR 描述「未验证项」中如实列出，不得写成已验证。
本工作区无 `.venv`、无 `.env`，因此 gate 的 `ruff`/`secrets` 两项在默认口径下为 `skip`（ruff 验证通过 `--ruff /home/deepresearch_agent_harness/.venv/bin/ruff` 只读调用完成），这一环境事实已写进证据而非当成通过。

## 8. 与既有规范关系

- 与 `docs/specs/coreact-consolidation/`：**补充而非替代**。该目录是四件套的真实格式样例（基线写法、`## T-4xx — 标题` + 九字段任务块、验收矩阵），本特性的 `_TEMPLATE/` 以它为模板；其编排语义结论与本特性无关。
- 与 `docs/specs/{coreact-orchestration,file-splitting,production-readiness,runtime-hardening}/`：无冲突。这些目录缺「实际证据」属历史欠债，本特性只在 `docs/workflow/README.md` §11 记录清单，不改写其内容。
- 与 `docs/runbooks/deploy-migrate-rollback.md`：**在本特性合入前的基线 `main@467a4ad` 上**，该 runbook 是全仓唯一提到 `scripts/scan_secrets.py` 的文档（`git grep -n scan_secrets 467a4ad` 仅命中 `docs/runbooks/deploy-migrate-rollback.md:61`）；本特性沿用其"未接 CI"的事实描述，不把它写成已生效门禁。合入后该"唯一"不再成立——根 `AGENTS.md`、`docs/workflow/` 与本目录同样提到该脚本，而 `.github/workflows/ci.yml` 依旧没有任何 job 调用它。
- 既有规范的历史交付记录不重写；冲突处以本规范明确标注的**未来目标**（如可选 CI 接入）为准，不把目标当现状。
