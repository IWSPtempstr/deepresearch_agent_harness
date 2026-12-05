# Tasks: T-4xx 开发工作流落地

## 执行规则

每阶段：实现 → 正确性测试 → 独立 code review → 修复/复审 → 本地提交；不得用实现本身代替批准、测试或验收。
不自行推送/部署、不自动清库/取消旧 Run；Docker 与真实外部服务使用前询问用户。

通用门禁：`PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q`；变更文件 Ruff `--select F821,F811,F401`；
`git diff --check`。不得把既有测试数量直接抄作本规范结果。

机器门：`python3 scripts/workflow_gate.py --baseline origin/main --json reports/gate/dev-workflow/gate.json --evidence-dir reports/gate/dev-workflow`。
`PASS` 只表示「已执行的检查无失败」，不表示「全部检查都已执行」：`skip` 不进判决、不计入通过计数，一律在该 check 的
`note` 标注并在状态行可见，调用方必须逐条读 `checks[].status`；`warnings` 只解释部分 skip 的原因，不是 skip 清单。

环境事实（影响多条证据口径，全程适用）：本执行工作区 `/root/orca/workspaces/deepresearch_agent_harness/wf-workflow`
**无 `.venv`、无 `.env`**。因此 gate 的 `ruff` 项默认 `skip`（验证时以 `--ruff /home/deepresearch_agent_harness/.venv/bin/ruff`
只读调用另一 checkout 的 ruff 0.17.4），`secrets` 项退化为「仅环境文件路径检查」，值比对未生效。这两点按设计写进证据，**不当成通过**。

## T-401 — 基线冻结与欠债盘点

- 状态：done
- 前置：none
- 目标：确定 `baseline_sha`，跑出全量回归与 lint 的基线数字，并把历史欠债（lint 命中、spec 缺证据）落成可复现清单。
- 涉及：`docs/specs/dev-workflow/proposal.md`、`docs/workflow/README.md` §11。
- 动作：记录 `git merge-base origin/main HEAD`；跑全量回归；跑 ruff 三种口径；用 gate 的 `--all` 摸底既有 spec 目录。
- 验收：基线 sha、pytest 通过/失败/跳过数、ruff 命中数与具体 `文件:行:列`、spec 欠债目录清单均有实际输出，并写入 proposal §1 与 README §11。
- 预期证据：pytest 统计行、ruff 输出、`--all` 模式 gate 输出与 JSON。
- 实际证据（2026-12-05，main@467a4ad）：`git merge-base origin/main HEAD` → `467a4adb8f0182064669029d1a8d0b41fb4434d1`（HEAD 同为该 sha；另一 checkout `/home/deepresearch_agent_harness` 本地 main 领先 1 个未推送提交 `b4bcd88`，已确认不携带）。全量回归 `PYTHONPATH=src:. /home/deepresearch_agent_harness/.venv/bin/python -m pytest tests/ -q` → **6 failed / 679 passed / 4 skipped，13 warnings，约 66s**（首轮日志 `/tmp/wf_base_pytest.log`，交付前复跑日志 `/tmp/wgfinal/full_regression.log`）。6 条失败根因均为本机无 `OPENAI_API_KEY`（CI 以 `sk-dummy` 注入），逐条列于 proposal §1，非本次改动引入。lint（ruff 0.17.4，只读调用）：`ruff check src/` → **2164 项**；`ruff check --select F821,F811,F401 src/` → **3 项**（`base_reporter.py:58:75`、`memory/service.py:94:44`、`memory/service.py:94:60` 均 F811 重定义）；扩到 `tests/` → **4 项**（`tests/acceptance/browser_acceptance.py:29:16` F821 `Page`）。开工点 `git diff --check` 干净。`.github/workflows/` 只有 `ci.yml`，五个 job `backend-tests/frontend-build/postgres-compat/kafka-compat/backup-restore-drill`，无 lint 或 secrets 门。
- 风险：基线数字依赖另一 checkout 的 `.venv`（只读调用），该环境变动则复现值可能漂移，故证据保留日志路径。

## T-402 — 根 `AGENTS.md` 地图与命令实测

- 状态：done
- 前置：T-401
- 目标：新增面向 coding agent 的仓库地图（命令表 / 架构边界 / Landmines / 工作流入口），命令表逐条实测或显式标注未实测。
- 涉及：`AGENTS.md`。
- 动作：从 `pytest.ini`、`requirements-ci.txt`、`ci.yml`、既有 spec 样例提取命令；逐条执行；按可发现性过滤删掉 agent 自行可发现的条目；不重复 README 的功能叙述。
- 验收：全量/单文件/单用例/关键字/lint 子集/工作流门/评测门/secrets/后端启动各命令有实际输出或「未实测 + 原因」；架构边界与危险面覆盖历史数据、既有 spec、运行产物、密钥、CI 现状。
- 预期证据：命令执行统计行；文件存在与行数。
- 实际证据（2026-12-05，main@467a4ad）：新增 `AGENTS.md`（79 行）。实测记录：全量回归见 T-401；`PYTHONPATH=src:. .venv/bin/python -m pytest tests/harness/test_run_queue.py -q` → `23 passed, 2 skipped, 7 warnings in 2.28s`；单用例 `...::test_factory_selects_kafka_over_redis_then_inprocess` → `1 passed, 7 warnings in 0.85s`；关键字 `... -k "kafka_consumer" -q` → `1 passed, 24 deselected, 7 warnings in 0.83s`（三行均以 `/home/deepresearch_agent_harness/.venv/bin/python` 代跑，因本工作区无 `.venv`；文档仍写 `.venv/bin/python` 口径以对齐 CI）。`python3 scripts/scan_secrets.py --project-root . src/` → `Secret scan passed (1 targets, configured values never printed).` 退出 0。后端启动实测到 `Application startup complete`，未逐个探测路由。显式标注「未实测」的三行：`python -m venv .venv` 安装（任务约束禁止造 `.venv`）、`npm --prefix frontend install/run build/test`（无 `frontend/node_modules`）、`alembic upgrade head`（需可达数据库）。Landmines 覆盖历史 Run/checkpoint、既有 spec 已完成结论、`docs/specs/` 决策事实来源、离线可复现、`data/`/`cache/`/`outputs/`/`files/`/`reports/` 产物（后两者未被 `.gitignore` 覆盖）、密钥、CI 现状、6 个既有失败基线。
- 风险：命令表依赖 `.venv` 存在这一 README 约定；新 clone 未装依赖时需先执行安装命令。

## T-403 — `docs/workflow/` 八阶段流程、清单与提交规范

- 状态：done
- 前置：T-401
- 目标：把调研结论固化为流程事实来源：八阶段 × 五要素、三档严格度、角色分工与并行隔离、gate 调用方契约、可选 CI 接入方案。
- 涉及：`docs/workflow/README.md`、`docs/workflow/checklists/{spec-readiness,self-review,pr-description}.md`、`docs/workflow/commit-convention.md`。
- 动作：按阶段写输入/动作/退出条件/证据/回退规则；§0 档位判定标准；§9 规划与执行分离；§10 冻结 gate 消费口径；§11 落欠债清单；§12 只给方案不改 `ci.yml`；PR 模板字段名用中文 `关联 spec 路径`。
- 验收：八阶段每阶段五要素齐备；lint 口径给出实际可执行命令（含 `--select F821,F811,F401` + 仅扫变更 `.py` + 无配置说明）；`scan_secrets.py` 按「未接 CI / 可选接入」描述。
- 预期证据：要素计数、章节清单、模板字段名。
- 实际证据（2026-12-05，main@467a4ad）：新增 `docs/workflow/README.md`（247 行：§0 档位、§1–§8 八阶段、§9 角色并行、§10 gate 契约、§11 欠债、§12 可选 CI）。要素计数实测 `grep -c`：`^\- \*\*输入` = 8、`^\- \*\*动作` = 8、`^\- \*\*退出条件` = 8、`^\- \*\*证据` = 8、`^\- \*\*回退规则` = 8（对应 8 个阶段）。新增 `checklists/spec-readiness.md`（40 行）、`checklists/self-review.md`（59 行）、`checklists/pr-description.md`（77 行，字段名 `关联 spec 路径` 为中文原名）、`commit-convention.md`（71 行：type 集合、scope 取自现行历史 `sources/runtime/ui/readme/spec` 等、`Sx`/`BC-0x`/`RG-0x`/`T-4xx` stage 前缀、禁止 `--no-verify`/混合无关变更/提交生成产物）。§11 列 4 项 lint 命中与 spec 目录欠债清单（受检 6 目录 / 解析 55 任务块 / 命中 38 处，集中在 4 个目录；`coreact-consolidation` 与本特性 `dev-workflow` 各贡献 0 处）。§12 明确「本次未修改 `.github/workflows/ci.yml`」，`git diff --name-only origin/main..HEAD` 不含该文件。
- 风险：八阶段要素是人工维护的散文约束，gate 只校验 spec 字段占位，不校验流程文档是否被后续会话稀释。

## T-404 — `docs/specs/_TEMPLATE/` 四件套模板

- 状态：done
- 前置：T-403
- 目标：提供可被 gate 解析、结构对齐真实样例的 spec 四件套模板，含填写指引与「不能填 done 的信号」。
- 涉及：`docs/specs/_TEMPLATE/{proposal,design,tasks,acceptance}.md`。
- 动作：以 `docs/specs/coreact-consolidation/` 为蓝本抽取结构；proposal 写基线 `main@<sha>` 与 G1…Gn；tasks 写执行规则 + 通用门禁 + 机器门 + `## T-4xx — 标题` 九字段块；acceptance 写证据边界 / 需求—任务—验收矩阵 / 运行文档交付检查 / 已知限制与回滚 / 来源与边界。
- 验收：四文件齐备；任务块格式与 gate 的 `TASK_HEADING`、`FIELD_LINE` 解析兼容；`_` 前缀目录被 gate 按模板排除（占位不判失败）。
- 预期证据：`ls` 结果、gate 对 `_TEMPLATE` 的排除行为。
- 实际证据（2026-12-05，main@467a4ad；行号按合入定稿 `scripts/workflow_gate.py`@`02daa485`，753 行校准）：新增 `docs/specs/_TEMPLATE/proposal.md`（72 行）、`design.md`（48 行）、`tasks.md`（52 行）、`acceptance.md`（45 行）；每个占位段落带 `<!-- 填写指引 -->`，tasks 指引列出不能填 done 的五类信号（测试没跑、跑失败"稍后修"、只跑 focused 子集、review 有 blocker/major 未闭环、证据是占位）。排除逻辑实测：`check_spec`（`:454`）以 `features = sorted(name for name in touched if not name.startswith("_"))`（`scripts/workflow_gate.py:471`）跳过 `_TEMPLATE`，`--baseline origin/main` 模式受检目录仅 `dev-workflow`，模板占位不产生命中。任务块标题 `## T-401 — <任务标题>` 与 `TASK_HEADING`（`:82`）匹配，字段行 `- 状态：pending` 与 `FIELD_LINE`（`:83`）匹配。
- 风险：模板与 gate 解析器的耦合是隐式的（靠标题/字段行格式约定），改解析器需同步模板。

## T-405 — `scripts/workflow_gate.py` 实现与契约对齐

- 状态：done
- 前置：T-403
- 目标：实现 stdlib-only、离线、确定性的机器门，五项检查独立 pass/fail/skip，输出契约与评审侧写死的形状一致。
- 涉及：`scripts/workflow_gate.py`。
- 动作：实现 `whitespace/ruff/secrets/spec/pytest` 五项；`--baseline`/`--staged`/`--all` 三种范围；`--json` 写九键产物、`--evidence-dir` 可选落盘；stdout 末行固定 `VERDICT:`；错误路径同样产出 `verdict=ERROR` 的 JSON；secrets 复用 `scripts/scan_secrets.py` 的 `configured_secrets`（进程内导入，永不打印值）。
- 验收：JSON 顶层恰好九键 `tool,version,baseline_ref,baseline_sha,head_sha,verdict,exit_code,checks,warnings`；`checks[]` 恰好五键 `id,status,evidence,details,note` 且 id 顺序固定；`verdict ∈ PASS|BLOCK|ERROR` 与退出码 `0|1|2` 严格 1:1；`baseline_sha` 为 merge-base；`evidence` 为实际执行命令；skip 不进判决；无新增依赖、无 ruff/pyproject/pre-commit 配置、无 git hook。
- 预期证据：schema 断言命令输出、`--help`、ruff 自检、`git diff --check`。
- 实际证据（2026-12-05，main@467a4ad；行号按合入定稿 `scripts/workflow_gate.py`@`02daa485`，753 行，blob `460b27b8` 自 `44be6e3` 起未变）：新增 `scripts/workflow_gate.py`（753 行，仅 `argparse/json/os/re/shlex/shutil/subprocess/sys/importlib/pathlib` 标准库导入）。`ruff check --select F821,F811,F401 scripts/workflow_gate.py` → `All checks passed!` 退出 0；`git diff --check` 干净。契约实测：`--baseline origin/main` 输出 `范围 baseline origin/main (merge-base 467a4ad)`，JSON `baseline_sha=467a4adb8f0182064669029d1a8d0b41fb4434d1`、`head_sha` 为 HEAD 的 40 位 sha、`checks[]` 五项顺序 `whitespace,ruff,secrets,spec,pytest`（`CHECK_IDS` `:71`，`checks.sort` `:702`）。skip 语义：`failed`/`skipped`/`passed = len(checks) - len(failed) - len(skipped)`、`exit_code = 1 if failed else 0`（`:724-727`）、`verdict = "BLOCK" if failed else "PASS"`（`:734`，九键 `payload` 区间 `:728-738`），故 PASS 可在多项被跳过时打出，且每个 skip 的 `note` 追加 `SKIP_NOTE`（`:78`）、状态行可见。用法错误路径实测：`--baseline origin/main --all` → 退出 2、末行 `VERDICT: ERROR`、JSON 九键齐备（`GateArgumentParser`（`:636`）的 `error`（`:643`）→ `error_payload`（`:582`））。skip 口径文案一致性实测：`grep -rn "不是 skip 清单"` 命中 `scripts/workflow_gate.py:8`、`:50`（docstring）、`:559`（`--help`）、`docs/workflow/README.md:166`（行号按 `main@02daa48`；本目录 2026-12-05 校准 PR 在 README §9 新增一条角色后，该行顺移至 `:170`），同一句话；交付物（`AGENTS.md`、`docs/workflow/`、`docs/specs/_TEMPLATE/`、`scripts/workflow_gate.py`）上 `grep -rni "见 *warn"` 无命中（退出 1），汇总行为「（N 项跳过，逐条见上方状态行 checks[].status）」，即跳过项指向状态行与 `checks[].status` 而非 `warnings`。
- 风险：`spec` 项占位判定是启发式（`is_placeholder:432`），极短伪证据可能漏判，更严口径由 `--strict-spec` 提供；gate 只报客观检查，不做回归归因，评审侧仍需自行比对基线。

## T-406 — gate 自测用例与证据落盘

- 状态：done
- 前置：T-405
- 目标：用可复现用例证明门在真实缺陷上会 BLOCK、在干净变更上 PASS、在环境缺依赖时诚实 skip，并验证 JSON schema 自洽。
- 涉及：`scripts/workflow_gate.py`（临时仓库副本全部写在 `/tmp` 下，不动 `/home` checkout）。
- 动作：构造 6 个用例（干净通过 / 空白错误 + lint 命中 / 密钥泄露 / spec done 无证据 / spec 缺文件 / ERROR 路径），每个记录命令、退出码、`VERDICT` 行、JSON 与证据文件路径；对每个 JSON 跑 schema 断言。
- 验收：失败用例均为 `VERDICT: BLOCK` 且失败行带四要素；密钥用例证明证据文件不含明文密钥；ERROR 用例退出码 2 且仍写 JSON；schema 断言全部通过。
- 预期证据：`/tmp` 下各用例 JSON 与 `ev*/<check>.log` 证据文件、断言输出。
- 实际证据（2026-12-05，main@467a4ad）：6 个用例全部实跑（用例目录 `W=/tmp/wgcase-1796448169` 等，证据均在 `/tmp`，工作区无残留）。
  1. 干净通过：本工作区 `python3 scripts/workflow_gate.py --baseline origin/main --ruff /home/deepresearch_agent_harness/.venv/bin/ruff --json ...` → 退出 0、`VERDICT: PASS`。四件套落盘**前**的复跑为 `whitespace PASS / ruff PASS / secrets SKIP / spec SKIP / pytest SKIP`（`/tmp/wgfresh18/base_pre.json`、`/tmp/wg_a.json`）；落盘**后**的最终复跑 `spec` 转为 pass（1 目录 · 7 任务块 · 命中 0 处），汇总「通过 3 · 失败 0 · 跳过 2」，见 `/tmp/wgship/base.json` 与 acceptance.md §6.1。
  2. 空白错误 + lint 命中：临时仓库 `$W/caseB` 写入行尾空格与 `import os` + `undefined_name` → 退出 1、`VERDICT: BLOCK`，`[whitespace] ... src/mod.py:1: trailing whitespace`、`[ruff] src/mod.py:1:8 F401`、`src/mod.py:3:12 F821`，证据 `$W/evB/whitespace.log`、`$W/evB/ruff.log`。
  3. 密钥泄露：`$W/caseC2` 造 `.env` 并在 `src/leak.py` 泄露其值 → 退出 1、`VERDICT: BLOCK`，`[secrets] src/leak.py（工作区）含已配置密钥值（值不打印）`，证据 `$W/evC2/secrets.log`；对证据文件与 JSON `grep -c` 原始密钥值 → **0 命中**，证明不落明文。
  4. spec done 无证据：`$W/caseD` 写 `## T-401` + `- 状态：done` + `- 实际证据：待填写` → 退出 1、`VERDICT: BLOCK`，`[spec] ... 状态为 done 但“实际证据”仍为空/模板占位`，证据 `$W/evD/spec.log`。
  5. spec 缺文件：`$W/caseD2b` → 退出 1、`VERDICT: BLOCK`，`[spec] docs/specs/demo：缺少 acceptance.md`。本工作区在 tasks/acceptance 落盘前复现同形态：`VERDICT: BLOCK`，`[spec] 原因：docs/specs/dev-workflow：缺少 tasks.md、acceptance.md · 证据文件：/tmp/wgfinal/ev_pre/spec.log · 被检文件：docs/specs/dev-workflow/tasks.md`（JSON `/tmp/wgfinal/pre_spec.json`，汇总「通过 2 · 失败 1 · 跳过 2」）。
  6. ERROR 路径：`--baseline origin/main --all` → 退出 2、`VERDICT: ERROR`，JSON `warnings` 含「参数错误：argument --all: not allowed with argument --baseline」。
  skip 用例：`$W/caseC`（无 ruff 可执行）→ `ruff SKIP` + 1 条 WARN「ruff 检查未执行…需人工补跑…」，判决仍 PASS，证明 skip 既不被静默当作通过也不阻断。
  schema 自洽断言（对每个 JSON 执行）：`python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d['verdict'] in ('PASS','BLOCK','ERROR') and all(c['status'] in ('pass','fail','skip') for c in d['checks']) and len(d['checks'])==5; print('SCHEMA OK', d['verdict'], d['exit_code'])" <path>` → 各用例输出 `SCHEMA OK`（逐条结果见 acceptance.md §2 AC-05）。
- 风险：用例 2–5 建在临时 git 仓库（gate 从脚本位置解析仓库，副本必须放在 `<repo>/scripts/` 下），与真实 PR 的变更规模不同；`--all` 全仓审计口径只作摸底、不接 CI。

## T-407 — 验收回填、提交与推送开 PR

- 状态：done
- 前置：T-402、T-403、T-404、T-405、T-406
- 目标：回填四件套真实证据，按提交规范分提交，推送分支并开 PR（base `main`），PR 描述含 gate 原样输出。
- 涉及：`docs/specs/dev-workflow/acceptance.md`、git 提交链、GitHub PR。
- 动作：写 acceptance 矩阵（每行一个结论，未跑项显式 NOT VERIFIED）；`git status --porcelain` 确认无产物入库；分 4 个提交；`git push -u origin HEAD`；`gh pr create --base main` 用 `checklists/pr-description.md` 填写。
- 验收：提交信息符合 `commit-convention.md`；无 `--no-verify`；未 push `main`、未 merge、未 approve；PR 描述含至少一条 gate 原样输出（末行 `VERDICT:`）与 `--json` 产物路径；`--baseline origin/main` 在四件套齐备后为 `VERDICT: PASS`。
- 预期证据：提交链 sha、PR 链接、最终 gate JSON 与状态行原文。
- 实际证据（2026-12-05 回填，基线 `merge-base origin/main HEAD` = `467a4adb8f0182064669029d1a8d0b41fb4434d1`；回归 6 failed / 679 passed / 4 skipped，与开工基线一致，本次不新增测试用例；gate 自检 `ruff check --select F821,F811,F401 scripts/workflow_gate.py` → `All checks passed!`；`git diff --check` 干净）。提交链五个提交，全部常规提交（无 `--no-verify`）：`1720b3e` `docs(agents): 新增 agent 工作流地图与命令实测表`（`AGENTS.md`，79 行）；`35c9c06` `docs(workflow): 八阶段流程、spec 模板与自查清单`（`docs/workflow/README.md` 247 行 + `commit-convention.md` 71 行 + `checklists/{spec-readiness 40,self-review 59,pr-description 77}.md`）；`44be6e3` `feat(scripts): 新增 workflow_gate 确定性验收门`（`scripts/workflow_gate.py`，753 行，stdlib only）；`74e9e0e` `docs(spec): 落地 dev-workflow 四件套与验收证据`（该提交时点 `docs/specs/_TEMPLATE/` 217 行 + `docs/specs/dev-workflow/` 442 行）；`57c0dc8` `docs(spec): T-407 回填提交链与 PR 链接`（改 `tasks.md`/`acceptance.md`，+4/−3，净 +1 行，正是合入终值 1986 与 1985 快照之差）。分支 `IWSPtempstr/wf-workflow` 已推送，PR https://github.com/IWSPtempstr/deepresearch_agent_harness/pull/8 （base `main`，15 changed files / +1986 / -0，`gh pr view 8 --json changedFiles,additions,deletions,commits` 核对；原记 +1985 是早一个提交 `74e9e0e` 时点的准确快照（`git diff --shortstat 467a4ad 74e9e0e` → 15 files changed, 1985 insertions(+)），`57c0dc8` 净增 1 行后合入终值为 1986，非计数失误），描述按 `docs/workflow/checklists/pr-description.md` 填写（含中文字段名 `关联 spec 路径`），内含 `--baseline origin/main` 与 `--all` 两条 gate 原样输出（末行 `VERDICT: PASS` / `VERDICT: BLOCK`）及 `--json` 产物路径。回填后复跑 `python3 scripts/workflow_gate.py --baseline origin/main --ruff /home/deepresearch_agent_harness/.venv/bin/ruff --json /tmp/wgt407/base.json --evidence-dir /tmp/wgt407/ev_base` → 退出 0，`汇总：通过 3 · 失败 0 · 跳过 2`，末行 `VERDICT: PASS`，`spec PASS（1 个规范目录 · 解析 7 个任务块 · 命中 0 处）`，`ruff PASS（1 个变更 Python 文件 · 无命中 · ruff 0.17.4）`，`secrets`/`pytest` 为 SKIP（本工作区无 `.env`、未传 `--pytest`），故 PASS 仅代表已执行检查无失败。本特性会话内未 push `main`、未 merge、未 approve 自身 PR；PR 其后由人工以 **squash merge** 合入，`main` 上只有合并提交 `02daa48`（父提交 = 基线 `467a4ad`），上述五个分支提交均非 `main` 祖先，反查以 PR 链接为入口。
- 风险：PR 的 CI 结果由 `ci.yml` 既有 job 决定，本特性未接入任何 CI job；6 个既有失败在无 key 环境会复现，评审侧需按 proposal §1 基线归因。

## 进度

| 任务 | 状态 | 提交 | 备注 |
|---|---|---|---|
| T-401 | done | `docs(spec)` 回填提交 | 基线 `main@467a4ad`，6 failed / 679 passed / 4 skipped |
| T-402 | done | `docs(agents): 新增 agent 工作流地图与命令实测表` | 命令表逐条实测或标注未实测 |
| T-403 | done | `docs(workflow): 八阶段流程、spec 模板与自查清单` | 八阶段 × 五要素，实测计数各 8 |
| T-404 | done | 同 T-403 提交 | `_` 前缀被 gate 按模板排除 |
| T-405 | done | `feat(scripts): 新增 workflow_gate 确定性验收门` | stdlib only，ruff 自检通过 |
| T-406 | done | 同 T-405 提交 | 6 用例实跑，证据在 `/tmp` |
| T-407 | done | `docs(spec): T-407 回填提交链与 PR 链接` | 提交链 `1720b3e`/`35c9c06`/`44be6e3`/`74e9e0e`，PR #8 |
