# Tasks: 把 workflow_gate 接进 CI 作为 PR 门禁

## 执行规则

每阶段：实现 → 正确性测试 → 独立 code review → 修复/复审 → 本地提交；不得用实现本身代替批准、测试或验收。
不自行推送/部署、不自动清库/取消旧 Run。

允许文件集合（超出即停，不就地扩范围）：`.github/workflows/ci.yml`、`requirements-ci.txt`、
`docs/workflow/README.md`（仅 §11 欠债口径，且不改流程语义）、`docs/specs/wf-ci-gate/`、`.gitignore`（一行）。
**禁改**：`scripts/workflow_gate.py`、`scripts/scan_secrets.py`、`scripts/evaluation_gate.py`、任何 `src/`、`tests/`。

通用门禁：`git diff --check` 干净；变更文件 Ruff `--select F821,F811,F401`（本 PR 无 `.py` 变更，故按作用域 skip）；
机器门 `python3 scripts/workflow_gate.py --baseline origin/main --json reports/gate/wf-ci-gate.json --evidence-dir reports/gate/wf-ci-gate/`。
`PASS` 只表示「已执行的检查无失败」：`skip` 不进判决、不计入通过计数，须逐条读 `checks[].status` 与 `note`。

## T-401 — 基线冻结与现状事实核对

- 状态：done
- 前置：none
- 目标：确定 `baseline_sha`，并核实 ci.yml 的 checkout 数量与 `fetch-depth` 缺失、`requirements-ci.txt` 无 ruff、本机 ruff 实际版本。
- 涉及：`.github/workflows/ci.yml`、`requirements-ci.txt`、`scripts/workflow_gate.py`（只读）。
- 动作：`git fetch origin main`；统计 `actions/checkout@v4` 出现处数与行号；查 `fetch-depth`；查 ruff 是否在依赖清单里；查本机 ruff 可执行位置与版本。
- 验收：基线 sha、checkout 处数与行号、`fetch-depth` 命中数、ruff 版本均有实际输出。
- 预期证据：`git rev-parse` 输出、`grep -n` 输出、`ruff --version` 输出。
- 实际证据（2026-12-05）：`git fetch origin main` 后 `git rev-parse --short origin/main` → `02daa48`（full `02daa485c2a00d5d9d12bb380df70ffca5bb67bf`），`git merge-base origin/main HEAD` → 同一 sha，工作区 0/0 分叉。`grep -n "actions/checkout@v4"` 在 `origin/main` 上是 **5 处**（行 14/33/62/106/158，交接邮件的"六处"不实），`grep -c "fetch-depth"` → **0**。`git grep -i ruff origin/main -- '*.txt' '*.yml' '*.yaml' '*.toml' '*.cfg'` → 零命中。本 worktree 初始**无** `.venv/bin/ruff`（`python3 -m ruff` → No module named ruff），可用的 ruff 0.17.4 在主 worktree `/home/deepresearch_agent_harness/.venv/bin/ruff`。
- 风险：主 worktree 的 ruff 版本若与本 PR 钉的版本漂移，本地结论需重跑校正；故证据保留具体版本号。

## T-402 — `requirements-ci.txt` 钉死 ruff 版本

- 状态：done
- 前置：T-401
- 目标：让 runner 上存在 ruff，消除「ruff 项永远静默 skip 且看不出来」。
- 涉及：`requirements-ci.txt`。
- 动作：在测试段之后加注释与 `ruff==0.17.4`（钉死版本，不用范围号）。
- 验收：`grep -n "^ruff" requirements-ci.txt` 命中且为 `==`；本地装同版本并 `--version` 一致。
- 预期证据：grep 行号与内容、`ruff --version` 输出。
- 实际证据（2026-12-05）：`grep -n "^ruff" requirements-ci.txt` → `48:ruff==0.17.4`。本 worktree 建 `.venv` 并 `pip install ruff==0.17.4`，`.venv/bin/ruff --version` → `ruff 0.17.4`，与钉住版本一致（`python3 -m ruff --version` 亦为 `ruff 0.17.4`）。`.venv/` 已被 `.gitignore` 忽略，不入库。
- 风险：钉版本随 PyPI 下架或 runner 平台 wheel 缺失会装不上 —— 表现为 `ruff --version` step 直接红，早于 gate，属可观测失败而非静默 skip。

## T-403 — ci.yml 新增 `workflow-gate` job

- 状态：done
- 前置：T-402
- 目标：以 `--baseline 目标分支` 口径把 gate 接成 PR 门禁，且不产生 push 上的假绿 run。
- 涉及：`.github/workflows/ci.yml`。
- 动作：在 `jobs:` 内 `backend-tests` 之前插入 `workflow-gate`；`if: github.event_name == 'pull_request'`；`needs` 为空（并行）；仅此处 checkout 加 `fetch-depth: 0`；`setup-python@v5` + `cache: pip`；`pip install -r requirements-ci.txt`；单独一步 `ruff --version` 证明 pin 生效；`python3 scripts/workflow_gate.py --baseline "origin/$GITHUB_BASE_REF" --json reports/gate/wf-ci-gate.json --evidence-dir reports/gate/wf-ci-gate/`；`upload-artifact@v4` + `if: always()`，`path:` 多行同时列 json 与证据目录。明确不带 `--strict-spec`/`--all`/`--pytest`。
- 验收：`yaml.safe_load` 通过；job 顺序首元素为 `workflow-gate`、第二个为 `backend-tests`；`grep -c "fetch-depth"` == 1；`grep -c "actions/checkout@v4"` == 6；gate 命令行内不含 `--all`、`--pytest`、`--strict-spec`。
- 预期证据：YAML 解析输出、job 顺序列表、两处 grep 计数、gate step 的 `run` 原文。
- 实际证据（2026-12-05）：`python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))" && echo YAML_OK` → `YAML_OK`；`list(yaml.safe_load(...)['jobs'])` → `['workflow-gate', 'backend-tests', 'frontend-build', 'postgres-compat', 'kafka-compat', 'backup-restore-drill']`；`grep -c "fetch-depth"` → `1`（仅新 job，行 20）；`grep -c "actions/checkout@v4"` → `6`（原 5 处未动 + 新 1 处）。结构断言（`yaml.safe_load` 后逐项读）：`'needs' in job` → `False`、`job['if']` → `github.event_name == 'pull_request'`、gate step 的 `run` 原文里 `--all`/`--pytest`/`--strict-spec` 三个 flag 均不存在（全文件唯一 `--all` 出现在 `ci.yml:11` 的说明性注释里，写的是"不是 --all"）。行号：`if:` 在 15、checkout 的 `fetch-depth: 0` 在 20、`ruff --version` 在 28-29、gate 调用在 30-37、`upload-artifact@v4` 在 38-44（`if: always()`，`path:` 两行 = json 文件 + 证据目录），`backend-tests` 起于 46。
- 风险：`$GITHUB_BASE_REF` 在 shell 里由 runner 注入而非 `${{ }}` 表达式，若 runner 环境未导出该变量则会退化为 `origin/`（解析失败判 ERROR，是红而非假绿）；由 `if:` 保证只在 PR 上运行，PR 事件该变量必然存在。

## T-404 — `.gitignore` 忽略 gate 证据目录

- 状态：done
- 前置：T-403
- 目标：证据产物经 artifact 留存而不入库，避免 `reports/gate/` 污染工作区与后续变更集。
- 涉及：`.gitignore`。
- 动作：追加一行 `reports/gate/` 并加注释说明由 `upload-artifact` 留存。
- 验收：`git check-ignore -v reports/gate/wf-ci-gate.json` 命中该行；`git status --porcelain` 不出现 `reports/`。
- 预期证据：check-ignore 输出、status 输出。
- 实际证据（2026-12-05）：`git check-ignore -v reports/gate/wf-ci-gate.json` → `.gitignore:46:reports/gate/`；跑完 gate 后 `git status --short` 仅列 `MM .github/workflows/ci.yml`、`M .gitignore`、`M requirements-ci.txt`、`?? docs/specs/wf-ci-gate/`，无 `reports/` 条目。
- 风险：无。回滚只需删该行。

## T-405 — 六条验收命令本地实跑与 ruff skip 归因

- 状态：done
- 前置：T-403
- 目标：证明 YAML 合法、改动到位、正路 PASS、坏基线判 ERROR（与 BLOCK 分得开）、钉版本与实机一致；并查清 ruff 项 skip 的真实成因。
- 涉及：`scripts/workflow_gate.py`（只读调用）、`docs/specs/wf-ci-gate/acceptance.md`。
- 动作：按 spec 给的六条命令逐条实跑并保存原样输出；针对 ruff 项做三组对照（有 ruff + 作用域含 `.py`；无 ruff + 作用域含 `.py`；有 ruff + 作用域无 `.py`）。
- 验收：第 4 条 exit 0 且末行 `VERDICT: PASS`；第 5 条 exit 2 且末行 `VERDICT: ERROR`、JSON `verdict=="ERROR"`；第 6 条版本为 `ruff 0.17.4`。
- 预期证据：六条命令原样输出 + 三组对照的 `checks[]` 中 ruff 的 `status`/`note`。
- 实际证据（2026-12-05）：六条命令原样输出见 `acceptance.md` §3。第 4 条 `python3 scripts/workflow_gate.py --baseline origin/main --json /tmp/gate-ok.json` → exit 0、末行 `VERDICT: PASS`，但 `ruff` 为 **skip**，note 是「变更中无 Python 文件」而非「未找到 ruff」——与 spec 原写的「因为本机 `.venv/bin/ruff` 在，所以不该 skip」不符。根因经 262-265 行核对 + 三组对照证实：`targets` 只收 `.py` 且 `is_file()`，为空时**先 return skip，早于 `resolve_ruff()`**，故 skip 由作用域决定、与安装状态无关。第 5 条 → exit 2、`VERDICT: ERROR`、JSON `verdict=="ERROR"`。第 6 条 → `ruff 0.17.4`。
- 风险：本 PR 的允许文件集合内无任何 `.py`，因此「ruff 项显示为 pass/fail」这一判据在本 run 里不可达；已按更正后的判据（whitespace pass + verdict≠ERROR + ruff note 措辞）替代，见 design.md §5。

## T-406 — SDD 四件套落地并通过 gate 的 spec 项

- 状态：done
- 前置：T-405
- 目标：把本任务的基线、取舍（尤其「空集 PASS」）、验收矩阵落成仓库内可 review 的规范，并通过 `check_spec()` 的真实校验。
- 涉及：`docs/specs/wf-ci-gate/{proposal,design,tasks,acceptance}.md`。
- 动作：按 `docs/specs/_TEMPLATE/` 写四件套；proposal §1 写基线 `main@02daa48` 与基线质量快照（并如实说明回归面为零、不以全量 pytest 数字作快照）；design 写「空集 PASS」取舍与「两项真跑、三项已知 skip」；tasks 每块用列表项写 `状态：` 与 `实际证据：`，标题匹配 `^#{2,6} [A-Z]{1,4}-\d{2,3} —`。
- 验收：`python3 scripts/workflow_gate.py --baseline origin/main` 的 `spec` 项 `status=="pass"` 且 note 显示命中 0 处；四件套齐备。
- 预期证据：gate 输出的 `spec` 行与 JSON `checks[]` 中 spec 的 `status`/`note`。
- 实际证据（2026-12-05）：四件套均已写出，8 个任务块标题全部匹配 `TASK_HEADING`（`^#{2,6}\s+([A-Z]{1,4}-\d{2,3})(\s*[—–·-]\s*.*)?\s*$`，实测 `grep -cE` → 8）、每块含 `- 状态：` 与 `- 实际证据（2026-12-05）：` 两个列表项字段。gate 实跑 `spec` 项 `status=pass`，note 为「1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处」，原文见 `acceptance.md` §3 第 4 条。
- 风险：`spec` 项是本 PR 唯一可能判 fail 的实质项；若后续编辑引入缺字段或 done+占位，CI 会红 —— 修法是补内容，不得改 gate 脚本或加排除配置。

## T-407 — 提交、推送分支并开 PR

- 状态：done
- 前置：T-406
- 目标：把代码改动与 spec 产物作为同一批提交落到 `feat/ci-workflow-gate`，并向 `main` 开 PR。
- 涉及：git 分支与远端。
- 动作：从 fetch 后的 `origin/main` 起的分支上提交，信息 `ci(workflow): 把 workflow_gate 接进 CI 作为 PR 门禁`，body 指回 CI 值守 item 14 与 owner 决定；`git push -u origin HEAD`；`gh pr create --base main` 同标题；开出来先把链接报 coordinator。
- 验收：`gh pr view` 能读到 PR，base 为 `main`，未 merge、未 push main。
- 预期证据：提交 sha、PR 链接。
- 实际证据（2026-12-05）：单提交 `b6a3c974bffe866bb37bb78b6e3d3022eb652ceb`（标题 `ci(workflow): 把 workflow_gate 接进 CI 作为 PR 门禁`，body 指回 CI 值守 item 14 与 owner 决定）已落在 `feat/ci-workflow-gate` 并经 `git push -u origin HEAD` 推送成功（`git rev-parse origin/feat/ci-workflow-gate` 与本地 HEAD 同为该 sha）；PR #10 base `main` ← head `feat/ci-workflow-gate`，`git diff --shortstat origin/main..HEAD` 在该提交上为 `7 files changed, 558 insertions(+)`（回填提交 `d0ddf3a7…` 之后累计 `7 files changed, 631 insertions(+)`，两者均为纯新增零删除、文件集合不变），链接 https://github.com/IWSPtempstr/deepresearch_agent_harness/pull/10；`gh pr view 10` 读回 state=OPEN、mergeable=MERGEABLE（mergeStateStatus=BLOCKED，即仓库要求评审批准），未 merge、未 push main。
- 风险：不 merge、不 push main；PR 归本 worker 值守到 ready to merge。

## T-408 — 首个 run 实证并写 PR 评论

- 状态：done
- 前置：T-407
- 目标：用 CI 真实 run 证明接线生效，而非只靠本地推断。
- 涉及：GitHub Actions run 与 PR 评论。
- 动作：`gh run view` 读 `workflow-gate` job 的 `reports/gate/wf-ci-gate.json` artifact，逐条核对三项判据：`whitespace == pass`、`verdict != ERROR` 且 `exit_code != 2`、`ruff` 的 note 是「变更中无 Python 文件」而不是「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」；把结论与 `--json` 原文（不只 verdict 行）写进 PR 评论。
- 验收：三项判据在 run 日志/JSON 中可指认；若 ruff note 落在「未找到 ruff」则说明 pin 未装到位，回去修 `requirements-ci.txt`。
- 预期证据：`gh run view` 输出、artifact 内 JSON 的 `checks[]` 摘录。
- 实际证据（2026-12-05）：run 47504341174 的 `workflow-gate` job（id 145625137236）结论 `success`，`gh api` 读回 10 个步骤条目全部 success（含 `确认 ruff 已安装（钉版本）` 与 `工作流验收门（PR 门禁口径 --baseline 目标分支）`）；artifact `workflow-gate-report`（id 15925567952，2344 B）含 `wf-ci-gate.json` 与 `whitespace.log`/`secrets.log`/`spec.log` 三份日志（`check_ruff` `:264-265` 与 `check_pytest` `:525-527` 的 skip 在 `ev.write()` 之前 return，故不是五份）。末行 `VERDICT: PASS`、JSON `exit_code: 0`、`baseline_sha: 02daa485c2a00d5d9d12bb380df70ffca5bb67bf`、`baseline_ref: origin/main`。三项判据实测值：`whitespace` 为 `pass`（note「共执行 3 次空白检查，均干净（变更 7 个文件）」）；`verdict != ERROR` 且 `exit_code != 2`，五条 note 中无「门未执行：」前缀；`ruff` 的 note 以「变更中无 Python 文件」开头且 `details: []`，不是「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」，同 run 步骤日志另有 `ruff 0.17.4` 一行佐证 pin 已装到位。两条边界如实记录：JSON 的 `head_sha` 是 PR merge ref 提交 `b62cacdc730233ea23996e174be81129a2e4b420`（parents 为 `02daa485…` 与 `b6a3c974…`），不是分支头；本 run 只证明绿路径接线正确，`BLOCK` 分支未被触发过，首个 `BLOCK` 实证要等下一个 `docs/specs/` 证据不合格或带尾随空白的 PR。回填推送触发的第二个 run 47506739768（job 145632618745、artifact 15926997926，2345 B）是 gate 第一次在「T-407/T-408 已回填为 done」形态下跑 `spec` 项，10 个步骤全部 success，结论仍是 `VERDICT: PASS`/exit 0、`spec` note「1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处」，其 JSON 与首跑逐字段对比只差顶层 `head_sha`（`1d163523e5ba03233296fa77d0946efe417ef675`，parents 为 `02daa485…` 与 `d0ddf3a7…`，仍是 merge ref）。全部原文见 `acceptance.md` §6.2。
- 风险：首个 run 可能因 `spec` 内容问题判 BLOCK —— 属正常门禁行为，按提示补 spec，不改脚本。

## 进度

| 任务 | 状态 | 提交 | 备注 |
|---|---|---|---|
| T-401 | done | — | 基线 `02daa48`；checkout 5 处无 fetch-depth |
| T-402 | done | — | `requirements-ci.txt:48` 钉 `ruff==0.17.4` |
| T-403 | done | — | 新 job 在 `backend-tests` 之前，`fetch-depth` 全文件仅 1 处 |
| T-404 | done | — | `.gitignore:46` |
| T-405 | done | — | 六条命令已跑；ruff skip 归因为作用域 |
| T-406 | done | — | 四件套齐备，spec 项 pass |
| T-407 | done | b6a3c974 + d0ddf3a | 分支已 push，PR #10 已开（base `main`，7 文件纯新增，回填后累计 +631/−0，OPEN 未 merge） |
| T-408 | done | 同上 | run 47504341174 与回填后的 47506739768 两个 `workflow-gate` job 均 success，`VERDICT: PASS`/exit 0，三项判据实测通过 |
