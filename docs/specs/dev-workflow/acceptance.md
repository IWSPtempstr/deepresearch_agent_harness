# Acceptance: T-4xx 开发工作流落地

## 1. 交付与证据边界

- 实施窗口：2026-12-05（单会话内完成 T-401…T-407），每阶段 实现 → 正确性测试 → 契约核对 → 本地提交。
- 基线：`main@467a4ad`（完整 sha `467a4adb8f0182064669029d1a8d0b41fb4434d1`，等于 `git merge-base origin/main HEAD` 的实际输出，也是开工时的 HEAD）。
- 测试基线与增量：起点 **6 failed / 679 passed / 4 skipped**（13 warnings，66.11s，日志 `/tmp/wf_base_pytest.log`）；交付前以分离 HEAD 指向同一提交 `467a4ad` 复跑，末行为 `6 failed, 679 passed, 4 skipped, 13 warnings in 70.17s (0:01:10)`（日志 `/tmp/wgfinal/regression_final.log`），两次计数一致。本次改动**不新增测试用例**（纯文档 + 一个 gate 脚本，测试用例属禁改范围），故最终通过/失败/跳过数与基线一致；6 条失败根因是本机无 `OPENAI_API_KEY`（CI 以 `sk-dummy` 注入），逐条列于 `proposal.md` §1，非本次引入。
- 改动规模：新增文档与脚本共 15 个文件、增加 1986 行（`git diff --numstat 467a4ad 02daa48` 与 `gh pr view 8 --json changedFiles,additions,deletions` 一致：15 files / +1986 / −0），删除 0 个文件，修改既有文件 0 个。原记 1985 行是 `74e9e0e` 时点的快照数（该提交后 `wc -l` 合计确为 1985），其后的回填提交 `57c0dc8` 净增 1 行（+4/−3），故合入后终值 1986；此处按合入终值校准。清单：`AGENTS.md`、`docs/workflow/README.md`、`docs/workflow/commit-convention.md`、`docs/workflow/checklists/{spec-readiness,self-review,pr-description}.md`、`docs/specs/_TEMPLATE/{proposal,design,tasks,acceptance}.md`、`docs/specs/dev-workflow/{proposal,design,tasks,acceptance}.md`、`scripts/workflow_gate.py`。
- 未做（如实）：
  - 未修改任何业务代码、测试用例、既有 `docs/specs/*`、`requirements*.txt`、`pytest.ini`、`.github/workflows/ci.yml`；未新增 `ruff.toml`/`pyproject.toml`/`.pre-commit-config.yaml`/`Makefile`；未安装 git hook。
  - 未修复 lint 命中的 4 项既有问题（3 处 F811 重定义 + 1 处 F821），属独立重构任务，清单在 `docs/workflow/README.md` §11。
  - 未回填历史 spec 的「实际证据」欠债（受检 6 目录 / 解析 55 任务块 / 命中 38 处，集中在 4 个目录），只列清单。
  - 未做 gate 对开发速度影响的任何效果实验或基准测试。
  - 未接入 CI：`workflow_gate.py` 与 `scan_secrets.py` 均无 CI job 调用，`proposal.md` 与 README §12 只给可粘贴方案。
- 提交链与 PR（T-407 回填，2026-12-05；2026-12-05 合入后就地校准）：基线 `merge-base origin/main HEAD` = `467a4adb8f0182064669029d1a8d0b41fb4434d1`；分支上五个常规提交 `1720b3e`（`docs(agents)`，根 `AGENTS.md`）→ `35c9c06`（`docs(workflow)`，八阶段主文档 + commit-convention + 三份清单）→ `44be6e3`（`feat(scripts)`，`scripts/workflow_gate.py`）→ `74e9e0e`（`docs(spec)`，`_TEMPLATE` 与 `dev-workflow` 四件套）→ `57c0dc8`（`docs(spec)`，T-407 回填提交链与 PR 链接）；分支 `IWSPtempstr/wf-workflow` 已推送，PR #8 https://github.com/IWSPtempstr/deepresearch_agent_harness/pull/8 （base `main`，15 changed files / +1986 / −0，`gh pr view 8 --json commits` 可列出上述五个 sha）。
  该 PR 由人工以 **squash merge** 合入，`main` 上只有一个合并提交 `02daa485c2a00d5d9d12bb380df70ffca5bb67bf`（父提交即基线 `467a4ad`，树与分支顶点 `57c0dc8` 一致）。因此**分支上的五个 sha 均非 `main` 的祖先**（`git merge-base --is-ancestor <sha> origin/main` 对五者退出码均为 1），本行保留 PR 链接作为反查提交链的查询入口；sha 是否仍可本地解析取决于分支/PR ref 是否留存，不在此断言删分支后必定无法解析。回填后复跑 `--baseline origin/main` 仍为 `VERDICT: PASS`（原样输出见 §6.1）。本特性会话内未 push `main`、未 merge、未 approve 自身 PR。

<!-- 填写指引
本节是"证据边界"：读者要能据此区分已验证与未验证。任何未跑的项目显式写"未验证"，
不得用"应该通过""按设计通过"代替。
-->

## 2. 需求—任务—验收矩阵（最终）

| ID | 验收项 | 实施任务 | 证据（命令/测试） | 结果 |
|---|---|---|---|---|
| AC-01 | 根 `AGENTS.md` 存在，命令表逐条实测或显式标注未实测 | T-402 | `AGENTS.md`（79 行）；实测输出见 `tasks.md` T-402「实际证据」（单文件 `23 passed, 2 skipped`、单用例 `1 passed`、`-k` `1 passed, 24 deselected`、`scan_secrets` 退出 0）；未实测三行（venv 安装 / npm 前端 / alembic）在文件内就地标注原因 | PASS |
| AC-02 | 八阶段 × 五要素齐备 | T-403 | `grep -c` 实测：`^\- \*\*输入`=8、`^\- \*\*动作`=8、`^\- \*\*退出条件`=8、`^\- \*\*证据`=8、`^\- \*\*回退规则`=8（`docs/workflow/README.md`，247 行，§0 + §1–§8 + §9–§12） | PASS |
| AC-03 | `docs/specs/_TEMPLATE/` 四件套齐备且对齐真实样例 | T-404 | `ls docs/specs/_TEMPLATE/` → `acceptance.md design.md proposal.md tasks.md`（45/48/72/52 行）；任务块 `## T-401 — <标题>` 与 `- 状态：` 字段行与 gate 的 `TASK_HEADING`(`:82`)、`FIELD_LINE`(`:83`) 匹配；`_` 前缀被 `check_spec`(`:454`，过滤在 `:471`) 排除。行号锚定 `scripts/workflow_gate.py`@`02daa485`（753 行） | PASS |
| AC-04 | gate 五项检查 / 三值 verdict / 退出码 1:1 / JSON 九键 + `checks[]` 五键契约稳定 | T-405 | `ruff check --select F821,F811,F401 scripts/workflow_gate.py` → `All checks passed!`；schema 断言（见 AC-05 命令）对全部 JSON 输出 `SCHEMA OK`；`--baseline origin/main` 的 `baseline_sha` = merge-base、`head_sha` = HEAD、`verdict` ∈ `PASS|BLOCK|ERROR` | PASS |
| AC-05 | gate 自测覆盖失败 / skip / ERROR 场景且证据可复现 | T-406 | 6 用例实跑（`/tmp/wgcase-1796448169`、`/tmp/wgfinal`）：干净 PASS；空白+ruff `BLOCK`；密钥泄露 `BLOCK` 且证据文件对原始密钥值 `grep -c` = 0；spec done 占位 `BLOCK`；spec 缺 `acceptance.md` `BLOCK`；`--baseline … --all` 退出 2 `VERDICT: ERROR`；无 ruff 用例 `SKIP` + WARN 且判决仍 PASS。断言命令：`python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d['verdict'] in ('PASS','BLOCK','ERROR') and all(c['status'] in ('pass','fail','skip') for c in d['checks']) and len(d['checks'])==5; print('SCHEMA OK', d['verdict'], d['exit_code'])" <json>` | PASS |
| AC-06 | `--baseline origin/main` 在本分支自身变更上 `VERDICT: PASS` 且 `spec` 项为 pass | T-407 | 见 §6 最终 gate 原样输出与 `--json` 产物路径（四件套齐备后复跑） | PARTIAL（本工作区无 `.venv`/`.env`，`ruff`/`secrets` 两项为 skip，故 PASS 仅代表已执行检查无失败，不代表五项全跑） |
| AC-07 | 无新增依赖 / 无 CI 改动 / 无 git hook / 无历史 spec 改写 / 无运行产物入库 | T-407 | `git status --porcelain` 仅列 5 项新增路径（无 `reports/`、`.pytest-tmp/`、`data/`、`cache/`、`outputs/`、`__pycache__/`）；`git diff --name-only origin/main..HEAD` 不含 `.github/workflows/ci.yml` 与既有 spec 目录；`workflow_gate.py` 仅标准库导入 | PASS |
| AC-08 | 密钥零泄露 | T-406、T-407 | `python3 scripts/scan_secrets.py --project-root . AGENTS.md docs/workflow docs/specs/_TEMPLATE docs/specs/dev-workflow scripts/workflow_gate.py` → `Secret scan passed (5 targets, configured values never printed).` 退出 0；密钥值比对在临时仓库 `$W/caseC2` 证明有效（BLOCK 且证据不含明文） | PARTIAL（本工作区无 `.env`，gate 的 `secrets` 项在真实 PR 范围上退化为「仅环境文件路径检查」，值比对仅在临时仓库验证） |

<!-- 填写指引
- 每个 proposal 的 G 至少一行；一行只判一个结论。
- 结果只允许 PASS / PARTIAL / NOT VERIFIED 三值。PARTIAL 必须在证据列写清缺哪部分。
- 证据列写可复现的测试文件路径或命令，不写"见代码"。
- 矩阵按特性留在本文件，不合并到全仓统一矩阵文件。
-->

## 3. 运行文档交付检查（T-4xx）

- [x] `README.md` / `docs/RUN-FLOWS.md`：本次未改动代码与运行行为，两文件无需同步（已核对：无新增环境变量、无新增入口、无 CLI 变化）。
- [x] `.env.example`：本次无新增/废弃变量，未改动该文件。
- [x] `docs/specs/dev-workflow/tasks.md`：T-401…T-406 状态与「实际证据」已回填真实数据；T-407 在提交链与 PR 产生后回填 sha 与链接。
- [x] `AGENTS.md`：命令表、架构边界、Landmines 与本次交付同步（含 gate 用法、lint 显式规则子集、`scan_secrets.py` 未接 CI 的现状、6 个既有失败基线）。
- [x] `docs/workflow/README.md` §10 与 `scripts/workflow_gate.py` 的 skip 口径在 docstring（`:8`、`:50`）、`--help`（`:559`）、文档（`docs/workflow/README.md:166`，行号按 `main@02daa48`，校准 PR 后顺移至 `:170`）四处措辞一致；交付物上 `grep -rni "见 *warn"` 无命中（退出 1），汇总行改为指向状态行「（N 项跳过，逐条见上方状态行 checks[].status）」。

## 4. 已知限制与回滚交接（如实）

1. **PASS 的语义边界**：`verdict=PASS` 只表示「已执行的检查无失败」。本工作区无 `.venv`、无 `.env`，`ruff`/`secrets` 在默认口径下必然 skip（ruff 通过 `--ruff /home/deepresearch_agent_harness/.venv/bin/ruff` 只读调用另行验证，属跨 checkout 依赖，该环境变动则复现值漂移）。调用方必须逐条读 `checks[].status`，不得只看末行 `VERDICT:`；应跑而被跳过的项按证据缺失处理。
2. **`--all` 不是 PR 门禁口径**：全仓审计会撞上 4 个既有 spec 目录的 38 处「实际证据」欠债与 4 项 lint 历史命中，首次 BLOCK 报的是历史而非本次改动。因此 `--all` 只用于一次性摸底，PR 门禁口径固定为 `--baseline <目标分支>`，且 `--all` 与 `--baseline`/`--staged` 互斥。
3. **spec 占位判定是启发式**：`is_placeholder`(`:432`) 按长度与占位词判定，极短伪证据可能漏判；更严口径由 `--strict-spec` 提供。gate 只报客观检查结果，不做回归归因（不输出 `BLOCKING`/`CLEAN`/`BASELINE ONLY`/`REGRESSION`/`UNRESOLVED` 一类结论词），归因由评审侧按 proposal §1 基线完成。
4. **证据落盘目录未被忽略**：`reports/gate/<slug>/` 不在 `.gitignore` 内，调用方必须自行清理；本次所有自测证据写在 `/tmp` 下，工作区无残留。
5. **回滚**：本 PR 以 **squash merge** 合入，`main` 上只有一个合并提交，因此**合入后回滚整特性用 `git revert 02daa485`**——实测在 `main@02daa485` 上退出 0，撤销全部 15 个文件 / 1986 行，一次即可，无需逐阶段。`git revert <sha1> <sha2>` 的**逐阶段回滚仅适用于合入前的分支**（`1720b3e`/`35c9c06`/`44be6e3`/`74e9e0e`/`57c0dc8` 五个提交各自独立可解释：agents / workflow / scripts / spec / spec 回填）；合入后这五个 sha 已非 `main` 的祖先（`git merge-base --is-ancestor <sha> origin/main` 对五者退出码均为 1），但 sha 本身仍可解析（分支 `fengzhiliang996/wf-workflow` 当前仍在 `57c0dc8`），`git revert --no-commit 1720b3e` 在该检出上退出 0——`git revert` 不要求目标是 HEAD 的祖先，只要求对象可解析。因此要在合入后复现逐阶段回滚，前提是分支或 PR ref 仍留存；若 ref 被删且对象已回收则无法解析，本行不断言删分支必定失败。本特性不写任何运行数据、不改 schema、不动迁移，因此**回滚无需数据修复动作**。
6. **未验证**：前端构建（无 `frontend/node_modules`）、真实 LLM/Neo4j/Postgres/Kafka 端到端路径、`alembic upgrade head`、uvicorn 路由级行为、gate 在 CI 环境下的实际运行（未接入）。这些依赖真实服务或本工作区被禁止创建的环境，按现状只能标未验证。

## 5. 来源与边界

- 实现基于本仓库既有能力与既有 SDD 惯例：格式蓝本 `docs/specs/coreact-consolidation/`，门禁命令口径 `pytest.ini` 与 `.github/workflows/ci.yml`（只读参考，未修改），secrets 逻辑复用 `scripts/scan_secrets.py` 的 `configured_secrets`。
- 外部资料（SDD 四要素 Why/What/Constraints/Tasks、AGENTS.md「给地图不给重复 wiki」、安全验证阶梯 focused → 相关 gate → 全量）仅作为方法设计依据，不构成任何效果或性能数据；本特性不含效果实验，不得被引用为性能依据。
- 设计推导见 `docs/specs/dev-workflow/design.md`，任务级证据见 `docs/specs/dev-workflow/tasks.md`，流程事实来源见 `docs/workflow/README.md`。

## 6. 最终 gate 原样输出（T-407 回填）

四件套落盘后复跑。工作区无 `.venv`，ruff 以只读方式指向另一 checkout 的 `/home/deepresearch_agent_harness/.venv/bin/ruff`（ruff 0.17.4）；证据全部写在 `/tmp/wgship/` 下，工作区无残留（`reports/` 未被 `.gitignore` 覆盖，故不使用该目录）。

### 6.1 `--baseline origin/main`（PR 门禁口径）

```console
$ python3 scripts/workflow_gate.py --baseline origin/main --ruff /home/deepresearch_agent_harness/.venv/bin/ruff \
    --json /tmp/wgship/base.json --evidence-dir /tmp/wgship/ev_base
工作流验收门 · 范围 baseline origin/main (merge-base 467a4ad) · 变更 15 个文件
[1/5] whitespace PASS  共执行 3 次空白检查，均干净（变更 15 个文件）
[2/5] ruff       PASS  1 个变更 Python 文件 · F821,F811,F401 无命中（ruff: ruff 0.17.4）
[3/5] secrets    SKIP  无可用 `.env` 密钥值（…/wf-workflow/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
[4/5] spec       PASS  1 个规范目录（dev-workflow）· 解析 7 个任务块 · 命中 0 处
[5/5] pytest     SKIP  未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
WARN    未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效
汇总：通过 3 · 失败 0 · 跳过 2
工作流门通过（2 项跳过，逐条见上方状态行 checks[].status）
JSON 结果已写入 /tmp/wgship/base.json
VERDICT: PASS
$ echo $?
0
```

`spec` 项为 pass：`dev-workflow` 四件套齐备，7 个任务块的「实际证据」均非占位（命中 0 处）。

### 6.2 `--all`（全仓摸底，非门禁口径，预期 BLOCK）

```console
$ python3 scripts/workflow_gate.py --all --ruff /home/deepresearch_agent_harness/.venv/bin/ruff \
    --json /tmp/wgship/all.json --evidence-dir /tmp/wgship/ev_all
工作流验收门 · 范围 all · 变更 559 个文件
[1/5] whitespace PASS  共执行 2 次空白检查，均干净（变更 559 个文件）
[2/5] ruff       FAIL  418 个变更 Python 文件 · F821,F811,F401 命中 4 处 · PR 门禁口径为 --baseline <目标分支>；--all 是全仓摸底模式，会一并命中历史欠债，不接 CI
[3/5] secrets    SKIP  无可用 `.env` 密钥值（…/wf-workflow/.env），值比对未生效 · PASS 只表示…
[4/5] spec       FAIL  6 个规范目录（coreact-consolidation, coreact-orchestration, dev-workflow, file-splitting, production-readiness, runtime-hardening）· 解析 55 个任务块 · 命中 38 处 · PR 门禁口径为 --baseline <目标分支>…
[5/5] pytest     SKIP  未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示…
WARN    未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效
WARN    PR 门禁口径为 --baseline <目标分支>；--all 是全仓摸底模式，会一并命中历史欠债，不接 CI
汇总：通过 1 · 失败 2 · 跳过 2
JSON 结果已写入 /tmp/wgship/all.json
VERDICT: BLOCK
$ echo $?
1
```

失败明细（`details` 截断至 20 条，完整原文见证据文件）：ruff 4 项 = `base_reporter.py:58:75` F811、`memory/service.py:94:44` F811、`memory/service.py:94:60` F811、`tests/acceptance/browser_acceptance.py:29:16` F821；spec 38 项集中在 `coreact-orchestration`（T-201…T-208）、`file-splitting`（T-101…T-108）、`production-readiness`（T-002…T-005）等 4 个既有目录。逐行清单见 `docs/workflow/README.md` §11，两类均为历史欠债、非本次改动，清单亦见 `/tmp/wgship/ev_all/ruff.log`（9 行）与 `/tmp/wgship/ev_all/spec.log`（44 行）。

### 6.3 `--staged`（暂存区为空）与 ERROR 路径

```console
$ python3 scripts/workflow_gate.py --staged --ruff /home/deepresearch_agent_harness/.venv/bin/ruff --json /tmp/wgship/staged.json
工作流验收门 · 范围 staged · 变更 0 个文件
汇总：通过 1 · 失败 0 · 跳过 4
工作流门通过（4 项跳过，逐条见上方状态行 checks[].status）
VERDICT: PASS            # 退出码 0；JSON /tmp/wgship/staged.json

$ python3 scripts/workflow_gate.py --baseline origin/main --all --json /tmp/wgship/err.json
workflow_gate.py: error: argument --all: not allowed with argument --baseline
JSON 结果已写入 /tmp/wgship/err.json
VERDICT: ERROR           # 退出码 2；错误路径同样产出九键 JSON
```

### 6.4 schema 自洽断言（四个 JSON 逐个执行）

```console
$ python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d['verdict'] in ('PASS','BLOCK','ERROR') and all(c['status'] in ('pass','fail','skip') for c in d['checks']) and len(d['checks'])==5; print('SCHEMA OK', d['verdict'], d['exit_code'], d['baseline_sha'][:7], d['head_sha'][:7], [(c['id'],c['status']) for c in d['checks']], 'keys', len(d), sorted(d.keys()))" <json>
SCHEMA OK PASS 0 467a4ad 467a4ad [('whitespace','pass'),('ruff','pass'),('secrets','skip'),('spec','pass'),('pytest','skip')] keys 9 ['baseline_ref','baseline_sha','checks','exit_code','head_sha','tool','verdict','version','warnings']   # base.json
SCHEMA OK BLOCK 1 467a4ad 467a4ad [('whitespace','pass'),('ruff','fail'),('secrets','skip'),('spec','fail'),('pytest','skip')] keys 9 [...]                                                                                              # all.json
SCHEMA OK PASS 0 467a4ad 467a4ad [('whitespace','pass'),('ruff','skip'),('secrets','skip'),('spec','skip'),('pytest','skip')] keys 9 [...]                                                                                              # staged.json
SCHEMA OK ERROR 2  467a4ad [('whitespace','skip'),('ruff','skip'),('secrets','skip'),('spec','skip'),('pytest','skip')] keys 9 [...]                                                                                                    # err.json（ERROR 路径 baseline_sha 为空串）
```

`checks[]` 键集合实测为 `details, evidence, id, note, status`（恰好五键），`baseline_sha` 实测等于 `git merge-base origin/main HEAD` = `467a4adb8f0182064669029d1a8d0b41fb4434d1`。
