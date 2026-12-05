# Acceptance: T-4xx 把 workflow_gate 接进 CI 作为 PR 门禁

## 1. 交付与证据边界

- 实施窗口：2026-12-05（单会话内完成 T-401…T-406；T-407/T-408 依赖 PR 与首个 run，见 §6）。
- 基线：`main@02daa48`（完整 sha `02daa485c2a00d5d9d12bb380df70ffca5bb67bf`）。`git fetch origin main` 后 `git rev-parse --short origin/main` 与 `git merge-base origin/main HEAD` 输出同一短 sha，开工时 0/0 分叉。
- 测试基线与增量：**本次不跑全量 pytest，故无测试计数快照**。理由：本改动不触碰 `src/`、`tests/`、任何运行期 Python，回归面为零；全量回归已由 `backend-tests` / `postgres-compat` / `kafka-compat` 三个 job 承担，gate 的 `--pytest` 目标按 owner 决定**不传**。既有 `6 failed / 679 passed` 是本机无 `OPENAI_API_KEY` 的历史数（CI 注入 `sk-dummy`），非本任务引入、也非本任务修复范围。
- 改动规模（提交后按 `git diff --numstat origin/main..HEAD` 实测，与 `git show --numstat` 一致）：修改既有文件 3 个 —— `.github/workflows/ci.yml` +37/−0（新增 `workflow-gate` job，位于 `backend-tests` 之前）、`requirements-ci.txt` +4/−0（`ruff==0.17.4`）、`.gitignore` +3/−0（`reports/gate/`）；合计 44 行新增、0 行删除。另新增 `docs/specs/wf-ci-gate/` 四件套（`wc -l` 实测 acceptance 229 / design 93 / proposal 69 / tasks 123 = 514 行），全 PR 合计 `558 insertions(+) / 0 deletions(-)`、7 个文件。无删除文件，无 `src/`、`tests/`、`scripts/` 改动。
- 未做（如实）：
  - 未修改 `scripts/workflow_gate.py`、`scripts/scan_secrets.py`、`scripts/evaluation_gate.py` 及任何 `src/`、`tests/`（gate 脚本归方案 owner）。
  - 未修 `docs/workflow/README.md` §11 的历史欠债（4 项既有 ruff 命中、38 处既有 spec 缺「实际证据」），未加 `noqa`、未新建 ruff 配置、未加 `--force-exclude`；原样记录见 §5。
  - 未给其余 5 处 `actions/checkout@v4` 加 `fetch-depth`（无关改动）。
  - 未做 push-to-main 的门禁语义：新 job 用 `if: github.event_name == 'pull_request'` 排除，理由见 `design.md` §4「空集 PASS」。
  - 未在 CI 上实跑：本文件 §3 全部为**本地实跑**输出；CI 首个 run 的实证在 §6（依赖 PR 存在）。
- 证据落盘：CI 用 `--evidence-dir reports/gate/wf-ci-gate/`，凡走到 `Evidence.write()` 的 check 各落一个 `<check_id>.log`（`workflow_gate.py:131`）。本 run 实测 `ls` 只有 **3 个**：`whitespace.log`、`secrets.log`、`spec.log`；`ruff.log`/`pytest.log` 不存在，因为这两项的 skip 分支在调用 `ev.write()` **之前**就 return（`check_ruff` `:264-265`、`check_pytest` `:525-527`），而 `check_secrets` 的 skip 走 `finish()`（`:316-318`）故仍落盘。`reports/gate/` 已进 `.gitignore`，经 `upload-artifact@v4`（`if: always()`）留存，不入库。

## 2. 需求—任务—验收矩阵（最终）

| ID | 验收项（对应 proposal §6 G） | 实施任务 | 证据（命令/测试） | 结果 |
|---|---|---|---|---|
| AC-01 | G1 ci.yml 合法 YAML，`workflow-gate` 存在且在 `backend-tests` 之前、带 `if:`、`needs` 为空 | T-403 | §3 第 1 条 `YAML_OK`；`list(jobs)` → `['workflow-gate', 'backend-tests', ...]`；`ci.yml:15` 为 `if: github.event_name == 'pull_request'`，job 内无 `needs` 键 | PASS |
| AC-02 | G2 仅新 job 的 checkout 有 `fetch-depth: 0`，其余 5 处不变 | T-403 | §3 第 2 条：`grep -n "fetch-depth"` 全文件仅命中 1 行（`:20`）；`grep -c "actions/checkout@v4"` → `6`（原 5 + 新 1） | PASS |
| AC-03 | G3 `requirements-ci.txt` 钉 `ruff==0.17.4` | T-402 | §3 第 3 条 → `48:ruff==0.17.4`（`==` 精确钉，非范围号） | PASS |
| AC-04 | G4 本地正路 `--baseline origin/main` → exit 0、末行 `VERDICT: PASS` | T-405 | §3 第 4 条原样输出；`checks[]` 逐项状态见 §4 表 | PASS（口径修正见 §4：原判据「ruff 不是 skip」经核实不可达，已由 owner 侧 msg_ab8ad7828684 作废并替换） |
| AC-05 | G5 坏基线证伪坑 2 —— ERROR 与 BLOCK 分得开 | T-405 | §3 第 5 条：exit 2、末行 `VERDICT: ERROR`、JSON `verdict=="ERROR"`、九键顺序符合契约 | PASS |
| AC-06 | G6 钉的版本与实机一致 | T-402 | §3 第 6 条：`python3 -m ruff --version` 不可用（No module named ruff，exit 1），按预案改 `.venv/bin/ruff --version` → `ruff 0.17.4`（exit 0） | PASS |
| AC-07 | G7 `reports/gate/` 被忽略、证据不入库 | T-404 | `git check-ignore -v reports/gate/wf-ci-gate.json` → `.gitignore:46:reports/gate/`；跑完 gate 后 `git status --short` 无 `reports/` 条目 | PASS |
| AC-08 | G8 CI 首个 run 实证 gate 真跑起来（三项判据） | T-408 | 需 PR 存在后 `gh run view` + artifact 内 `reports/gate/wf-ci-gate.json`；当前无 run 可观 | NOT VERIFIED（本 PR 唯一未验证项，见 §6） |
| AC-09 | gate 的 `spec` 项在本 PR 上真跑且通过（四件套齐备 + 每任务块两字段） | T-406 | §3 第 4 条 `spec` 行 `PASS ... 解析 8 个任务块 · 命中 0 处`；对照：缺 `acceptance.md` 时同命令判 `FAIL ... 缺少 acceptance.md`（§4 控制组记录） | PASS |
| AC-10 | 未扩范围、未改禁改文件、未回填历史 spec | T-401…T-406 | `git diff --name-only origin/main..HEAD`（提交后）仅含 `ci.yml`/`requirements-ci.txt`/`.gitignore`/`docs/specs/wf-ci-gate/`；`git status --short` 实测同集合 | PASS |

## 3. 六条验收命令原样输出（本地实跑，2026-12-05）

工作目录 `/root/orca/workspaces/deepresearch_agent_harness/snook`，分支 `feat/ci-workflow-gate`（从 `origin/main@02daa48` 起）。输出未删改，仅去 shell 提示符。

### 第 1 条 —— YAML 合法性

```
$ python3 -c "import yaml,sys; yaml.safe_load(open('.github/workflows/ci.yml'))" && echo YAML_OK
YAML_OK
```

### 第 2 条 —— `fetch-depth` 与 gate 调用位置

```
$ grep -n "fetch-depth" .github/workflows/ci.yml
20:          fetch-depth: 0            # 默认 shallow 克隆拿不到 merge-base，基线解析会失败判 ERROR

$ grep -n "workflow_gate.py" .github/workflows/ci.yml
10:    # CI 值守 item 14：把 scripts/workflow_gate.py 接成 PR 门禁。
34:          python3 scripts/workflow_gate.py \
```

补充计数（判据 G2）：

```
$ grep -c "actions/checkout@v4" .github/workflows/ci.yml
6
$ grep -c "fetch-depth" .github/workflows/ci.yml
1
$ grep -n -- "--all\|--pytest" .github/workflows/ci.yml
11:    # 口径是 --baseline <目标分支>，不是 --all（--all 是全仓摸底，会撞上
```

说明（避免误读）：`--all` 在全文件的唯一命中是 `ci.yml:11` 的**说明性注释**，内容正是「不是 --all」，不是命令行参数。结构化核对（`yaml.safe_load` 后取 gate step 的 `run` 原文再查 flag）才是有效判据：

```
$ python3 - <<'PY'
import yaml
job = yaml.safe_load(open('.github/workflows/ci.yml'))['jobs']['workflow-gate']
run = [s for s in job['steps'] if 'workflow_gate.py' in str(s.get('run', ''))][0]['run']
print('GATE_RUN =', repr(run))
print('forbidden flags in gate command:',
      [f for f in ('--all', '--pytest', '--strict-spec') if f in run] or 'none')
print('needs key present:', 'needs' in job)
print('if:', job['if'])
PY
GATE_RUN = 'python3 scripts/workflow_gate.py \\\n  --baseline "origin/$GITHUB_BASE_REF" \\\n  --json reports/gate/wf-ci-gate.json \\\n  --evidence-dir reports/gate/wf-ci-gate/\n'
forbidden flags in gate command: none
needs key present: False
if: github.event_name == 'pull_request'
```

### 第 3 条 —— ruff 钉版本

```
$ grep -n "^ruff" requirements-ci.txt
48:ruff==0.17.4
```

### 第 4 条 —— 本地正路（PR 门禁口径）

按 CI 里新 job 的实际参数跑（`--evidence-dir` 决定证据是否落盘）：

```
$ python3 scripts/workflow_gate.py \
    --baseline "origin/main" \
    --json reports/gate/wf-ci-gate.json \
    --evidence-dir reports/gate/wf-ci-gate/; echo "exit=$?"
工作流验收门 · 范围 baseline origin/main (merge-base 02daa48) · 变更 7 个文件
[1/5] whitespace PASS  共执行 3 次空白检查，均干净（变更 7 个文件）
[2/5] ruff       SKIP  变更中无 Python 文件（含 --all 下无 .py 的情形） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
[3/5] secrets    SKIP  无可用 `.env` 密钥值（/root/orca/workspaces/deepresearch_agent_harness/snook/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
[4/5] spec       PASS  1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处
[5/5] pytest     SKIP  未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
WARN    未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效
汇总：通过 2 · 失败 0 · 跳过 3
工作流门通过（3 项跳过，逐条见上方状态行 checks[].status）
JSON 结果已写入 reports/gate/wf-ci-gate.json
VERDICT: PASS
exit=0
```

同一命令在 `acceptance.md` 写出**之前**的原样输出（保留，作为「`spec` 项真跑且会拦」的证据；当时四件套缺第四件，变更集因此少一个文件）：

```
$ python3 scripts/workflow_gate.py \
    --baseline "origin/main" \
    --json reports/gate/wf-ci-gate.json \
    --evidence-dir reports/gate/wf-ci-gate/; echo "exit=$?"
工作流门未通过：spec
工作流验收门 · 范围 baseline origin/main (merge-base 02daa48) · 变更 6 个文件
[1/5] whitespace PASS  共执行 3 次空白检查，均干净（变更 6 个文件）
[2/5] ruff       SKIP  变更中无 Python 文件（含 --all 下无 .py 的情形） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
[3/5] secrets    SKIP  无可用 `.env` 密钥值（/root/orca/workspaces/deepresearch_agent_harness/snook/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
[4/5] spec       FAIL  1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 1 处
        - [spec] 原因：docs/specs/wf-ci-gate：缺少 acceptance.md · 证据文件：reports/gate/wf-ci-gate/spec.log · 被检文件：docs/specs/wf-ci-gate/acceptance.md
[5/5] pytest     SKIP  未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
WARN    未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效
汇总：通过 1 · 失败 1 · 跳过 3
JSON 结果已写入 reports/gate/wf-ci-gate.json
VERDICT: BLOCK
exit=1
```

这条 BLOCK 是门禁按预期工作，不是接线故障：`check_spec()`（`workflow_gate.py:454`）对 `SPEC_REQUIRED_FILES`（`:72`，四件套）逐个 `is_file()` 收集 `missing`（`:486`），非空即 `reasons.append(f"{ref}：缺少 …")`（`:488`）→ `status="fail"` → `verdict BLOCK`、exit 1。注意失败行的「证据文件」字段是 `reports/gate/wf-ci-gate/spec.log`（真实落盘路径）—— 这正是 `--evidence-dir` 必带的理由：不带时该字段恒为 `未落盘（传 --evidence-dir 生成）`（`:116` `Evidence.MISSING`；`:122-124` `write()` 在 `self.dir is None` 时直接 `return ""`），评审方拿到 BLOCK 也追不到原始输出。

### 第 5 条 —— 坏基线（证伪坑 2，ERROR 与 BLOCK 分得开）

```
$ python3 scripts/workflow_gate.py --baseline refs/remotes/origin/nope --json /tmp/gate-err.json; echo "exit=$?"
错误：无法解析基线 refs/remotes/origin/nope: 致命错误：Not a valid object name refs/remotes/origin/nope
VERDICT: ERROR
exit=2
```

JSON 契约核对：

```
$ python3 -c "import json; d=json.load(open('/tmp/gate-err.json')); print('verdict=', d['verdict'], 'exit_code=', d['exit_code']); print('keys=', list(d))"
verdict= ERROR exit_code= 2
keys= ['tool', 'version', 'baseline_ref', 'baseline_sha', 'head_sha', 'verdict', 'exit_code', 'checks', 'warnings']
```

顶层九键顺序与契约一致；`checks[]` 固定顺序 `whitespace,ruff,secrets,spec,pytest`。ERROR 路径 exit 2、BLOCK 路径 exit 1、PASS 路径 exit 0，三者互不混淆。

### 第 6 条 —— 实机 ruff 版本

```
$ python3 -m ruff --version
/root/anaconda3/bin/python3: No module named ruff
$ .venv/bin/ruff --version
ruff 0.17.4
```

按验收预案，`python3 -m ruff` 在本 worktree 不可用时改用 `.venv/bin/ruff`，结果 `ruff 0.17.4`，与 `requirements-ci.txt:48` 钉住的版本一致。

## 4. ruff 项的三项对照与判据更正（如实）

原判据（任务书第 4 条「`checks[]` 里 `ruff` 不是 skip，因为本机 `.venv/bin/ruff` 在」）**不成立**，且原因不是接线故障：`check_ruff()`（`workflow_gate.py:262-265`）先按作用域过滤 `.py`，`targets` 为空即 `return skip`，**发生在 `resolve_ruff()` 之前**。本 PR 允许文件集合内没有任何 `.py`，所以 ruff 项在本 run 里必然 skip，pin 装没装到位在 gate 输出里不可见。

三组对照实跑（同一 worktree、同一 `.venv/bin/ruff`）：

| 对照 | 命令要点 | `checks[]` 中 ruff 原样输出 | 结论 |
|---|---|---|---|
| A. 有 ruff + 作用域含 `.py` | `--baseline 467a4ad`（作用域含 `scripts/workflow_gate.py`） | `[2/5] ruff       PASS  1 个变更 Python 文件 · F821,F811,F401 无命中（ruff: ruff 0.17.4）` | ruff 项本身工作正常，note 会回显实际用的版本 |
| B. 无 ruff + 作用域含 `.py` | `--baseline 467a4ad --ruff /nonexistent/ruff` | `[2/5] ruff       SKIP  探测 ruff 可用性 · PASS 只表示「已执行的检查无失败」…` | 安装缺失时的 note 措辞是「探测 ruff 可用性」/「未找到 ruff」，与 A/C 可区分 |
| C. 有 ruff + 作用域无 `.py`（本 PR） | `--baseline origin/main` | `[2/5] ruff       SKIP  变更中无 Python 文件（含 --all 下无 .py 的情形）…` | 本 PR 的 skip 由作用域决定，属**正确的 skip** |

据此，判「pin 是否生效」不看 ruff 项的 skip/pass，而看 **note 措辞**：落在「变更中无 Python 文件」= 作用域 skip（正常）；落在「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」= 安装没到位（回去改 `requirements-ci.txt`）。为使 pin 在 CI 日志里可直接观测，新 job 单独加 `ruff --version` 一步（`ci.yml:28-29`），它失败会先于 gate 变红。

替换后的首个 run 三项判据（写进 PR 评论，见 §6）：

1. `whitespace == pass` —— 不依赖 `.py`，是「gate 真在 CI 里跑起来了」的唯一硬证据。
2. `verdict != ERROR` 且 `exit_code != 2` —— 证明 `if:` + `origin/$GITHUB_BASE_REF` + `fetch-depth: 0` 三者生效。
3. `ruff` 的 `note` 为「变更中无 Python 文件」，而非「未找到 ruff…」。

五项在本 PR 的真实状态汇总（**两项真跑、三项已知 skip**，不得写成「五项门禁已生效」）：

| check | 状态 | 依据 |
|---|---|---|
| `whitespace` | 真跑，pass | `diff --check` 三轮（工作区/暂存/基线区间） |
| `spec` | 真跑，pass | 变更含 `docs/specs/wf-ci-gate/` → `features` 非空 → 进入校验 |
| `ruff` | skip（作用域） | `:262-265` 先 return，早于 `resolve_ruff()` |
| `secrets` | skip | 本 worktree 无 `.env` → `:335-339` note「无可用 `.env` 密钥值…，值比对未生效」 |
| `pytest` | skip | 未传 `--pytest`（owner 决定，全量回归由三个既有 job 承担） |

`warnings[]` 不作为 skip 清单使用：本 PR 的 warnings 只有一条密钥相关提示，skip 的完整信息在 `checks[].status`/`note`。交付时贴 `--json` 原文或 artifact，不只贴 verdict 行。

失败输出的结构口径（写文档时须准确）：`make_check()`（`:103-110`）的 `details` 是**字符串行列表**，不是对象数组；`:521` 的 `items[:20]` 会截断，全量条数只在 `note` 的「命中 N 处」里。故本文件与 `design.md` 一律按「字符串行 + 前 20 条 + note 给全量」描述，不写成 `details[].reason`。

## 5. `docs/workflow/README.md` §11 历史欠债（原样引用，不修）

本机跑 gate 时若把作用域放大（`--all` 或全树 lint），会撞上 §11 已记录的历史账。**那是历史欠债，不是本 PR 引入**；按 owner 指示不加 `noqa`、不顺手修、不新建 ruff 配置。§11 原文口径：

- Ruff 配置缺失：仓库无 `ruff.toml`/`pyproject.toml`/`Makefile`/`.pre-commit-config.yaml`，不带 `--select` 的全树 `ruff check src/` 报 **2164 项**。实际可执行口径是 `ruff check --select F821,F811,F401 $(git diff --name-only origin/main..HEAD -- '*.py')`（只扫变更 `.py` + 显式规则子集）。
- `--select F821,F811,F401` 全仓现存 **4 项既有命中**：
  - `src/deepresearch_agent/agents/multi_agent/reporter/base_reporter.py:58:75` F811（`ReporterConfig` 重定义，首次 53 行）
  - `src/deepresearch_agent/memory/service.py:94:44` F811（`MemoryRejected` 重定义，首次 14 行）
  - `src/deepresearch_agent/memory/service.py:94:60` F811（`MemoryService` 重定义，首次 18 行）
  - `tests/acceptance/browser_acceptance.py:29:16` F821（Undefined name `Page`）
- 既有 spec 缺「实际证据」：`--all` 实测受检 6 目录 / 解析 55 任务块 / 命中 38 处，集中在 `coreact-orchestration`(8)、`file-splitting`(8)、`production-readiness`(12)、`runtime-hardening`(10)。
- secrets 扫描未接 CI：`scripts/scan_secrets.py` 可用但 `.github/workflows/` 无任何 job 调用；本 PR 接的是 `workflow_gate`，其 `secrets` 项在无 `.env` 时仍 skip，**不得据此写成「secrets 扫描已接 CI」**。

这正是本 PR 坚持 `--baseline`、拒绝 `--all` 的原因：`--all` 是全仓摸底（脚本 `:561`/`:566` 的 help 自己写着「本模式不接 CI」），拿它当 PR 门禁会因历史账恒红而被忽略，等于门禁失效。

## 6. CI run 实证（T-408，已回填：首跑 + 回填形态复跑）

### 6.1 首跑：run 47504341174（变更集为「T-407/T-408 仍写 pending」形态）

- PR #10（base `main` ← head `feat/ci-workflow-gate`，提交 `b6a3c974bffe866bb37bb78b6e3d3022eb652ceb`，7 文件 +558/−0）：https://github.com/IWSPtempstr/deepresearch_agent_harness/pull/10
- run 47504341174（workflow `CI`，event `pull_request`，结论 success）：https://github.com/IWSPtempstr/deepresearch_agent_harness/actions/runs/47504341174
- `workflow-gate` job（id 145625137236）结论 `success`，`gh api repos/<org>/<repo>/actions/jobs/145625137236` 读回 10 个步骤条目全部 success：`Set up job`、`Run actions/checkout@v4`、`Run actions/setup-python@v5`、`Run pip install -r requirements-ci.txt`、`确认 ruff 已安装（钉版本）`、`工作流验收门（PR 门禁口径 --baseline 目标分支）`、`Run actions/upload-artifact@v4`、`Post Run actions/setup-python@v5`、`Post Run actions/checkout@v4`、`Complete job`：https://github.com/IWSPtempstr/deepresearch_agent_harness/actions/runs/47504341174/job/145625137236
- artifact `workflow-gate-report`（id 15925567952，2344 B）实测含 4 个文件：`wf-ci-gate.json` 与 `wf-ci-gate/whitespace.log`、`wf-ci-gate/secrets.log`、`wf-ci-gate/spec.log` —— 是 **3 份日志而非 5 份**，原因见 `design.md` §2（`check_ruff` `:264-265` 与 `check_pytest` `:525-527` 的 skip 分支在 `ev.write()` 之前 return；`check_secrets` 的 skip 经 `finish()` `:316-318` 仍写盘）。
- runner 步骤日志原文（节选，证明 `ruff==0.17.4` 装到位且 gate 真跑）：

```
2026-12-05T09:27:52.5012382Z Successfully installed ... pytest-9.2.0 pytest-asyncio-1.5.0 ... ruff-0.17.4 ...
2026-12-05T09:27:53.2071432Z ruff 0.17.4
2026-12-05T09:27:53.3269722Z VERDICT: PASS
```

- artifact 内 `wf-ci-gate.json` 原文（`gh run download 47504341174 -n workflow-gate-report`）：

```json
{
  "tool": "workflow_gate",
  "version": 1,
  "baseline_ref": "origin/main",
  "baseline_sha": "02daa485c2a00d5d9d12bb380df70ffca5bb67bf",
  "head_sha": "b62cacdc730233ea23996e174be81129a2e4b420",
  "verdict": "PASS",
  "exit_code": 0,
  "checks": [
    {
      "id": "whitespace",
      "status": "pass",
      "evidence": "git diff --check 02daa485c2a00d5d9d12bb380df70ffca5bb67bf..HEAD ; git diff --check ; git diff --cached --check",
      "details": [],
      "note": "共执行 3 次空白检查，均干净（变更 7 个文件）"
    },
    {
      "id": "ruff",
      "status": "skip",
      "evidence": "",
      "details": [],
      "note": "变更中无 Python 文件（含 --all 下无 .py 的情形） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    },
    {
      "id": "secrets",
      "status": "skip",
      "evidence": "/opt/hostedtoolcache/Python/3.11.18/x64/bin/python3 scripts/scan_secrets.py --project-root /home/runner/work/deepresearch_agent_harness/deepresearch_agent_harness .github/workflows/ci.yml .gitignore docs/specs/wf-ci-gate/acceptance.md docs/specs/wf-ci-gate/design.md docs/specs/wf-ci-gate/proposal.md docs/specs/wf-ci-gate/tasks.md requirements-ci.txt",
      "details": [],
      "note": "无可用 `.env` 密钥值（/home/runner/work/deepresearch_agent_harness/deepresearch_agent_harness/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    },
    {
      "id": "spec",
      "status": "pass",
      "evidence": "git diff --name-only 02daa485c2a00d5d9d12bb380df70ffca5bb67bf..HEAD -- docs/specs ; git diff --name-only -- docs/specs ; git diff --cached --name-only -- docs/specs ; git ls-files --others --exclude-standard -- docs/specs",
      "details": [],
      "note": "1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处"
    },
    {
      "id": "pytest",
      "status": "skip",
      "evidence": "",
      "details": [],
      "note": "未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    }
  ],
  "warnings": [
    "未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效"
  ]
}
```

- §4 三项判据逐条指认（全部取自上面 JSON 原文）：
  1. `whitespace == pass` —— `checks[0].status` 为 `pass`，note「共执行 3 次空白检查，均干净（变更 7 个文件）」，`evidence` 列出三条 `git diff --check` 命令。
  2. `verdict != ERROR` 且 `exit_code != 2` —— 顶层 `verdict: "PASS"`、`exit_code: 0`；五条 note 均不含「门未执行：」前缀（该前缀只来自 `error_payload` `:582-594` 的 `fail_open` 路径），`warnings` 只有 1 条且是密钥值降级说明、不是「门未执行」。
  3. `ruff` 的 note 以「变更中无 Python 文件」开头、`details: []` —— 即作用域 skip，**不是**「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」；配合上面 `ruff 0.17.4` 步骤日志，可确认 pin 已安装、skip 只因本 PR 变更集无 `.py`。
- 另外两项的真实状态：`secrets` `skip`（note「无可用 `.env` 密钥值（/home/runner/work/…/.env），值比对未生效」，但 `evidence` 里有完整 `scan_secrets.py` 命令行，`secrets.log` 记录其退出码 0 与「受检文件 7 个」）；`pytest` `skip`（未传 `--pytest`，全量回归由 `backend-tests` 等既有 job 承担）。
- `spec` 项在 runner 上真跑并 pass：note「1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处」，`spec.log` 末段为 `(无命中)`。
- 如实记录的两条边界：
  - 顶层 `head_sha` 是 PR 的 merge ref 提交 `b62cacdc730233ea23996e174be81129a2e4b420`（`gh api …/git/commits/b62cacdc…` 读回 parents 为 `02daa485c2a00d5d9d12bb380df70ffca5bb67bf` 与 `b6a3c974bffe866bb37bb78b6e3d3022eb652ceb`），不是分支头 `b6a3c974…`；GHA 的 PR checkout 本就是 `refs/pull/10/merge`。基线解析与变更集仍按 `origin/main` 的 merge-base 计算，不受影响。
  - 本 run 只证明**绿路径接线正确**（job 跑到、基线解析成功、`--json`/`--evidence-dir` 落盘并被上传）。`BLOCK` 分支在 CI 上未被触发过，首个 `BLOCK` 实证要等下一个 `docs/specs/` 证据不合格或带尾随空白的 PR；本地已用「缺 `acceptance.md`」的对照复现过 `VERDICT: BLOCK`/exit 1（见 §3）。
- 复跑核对：把 T-407/T-408 回填为 `done` 后本地再跑同一命令，`spec` 仍为 `pass`（`命中 0 处`）、`VERDICT: PASS`/exit 0 —— 说明「done + 真实长句证据」不会因 `is_placeholder`（`:431-437`：先剥 `` ` `` `*` `_` `>` `#`，<4 字符直接算占位，否则仅在 ≤40 字符时比对 `PLACEHOLDER_TOKENS`）被判红。

### 6.2 回填形态复跑：run 47506739768（推送 `d0ddf3a7f47e62084398cceff5f393ac1ab251d7` 触发）

§6.1 那一跑的证据形态是「T-407/T-408 仍写 pending」；回填之后同一命令在 runner 上又跑了一次，**这一跑才是 gate 第一次在「T-407/T-408 已回填为 `done`」形态下校验 `spec` 项**。

- run 47506739768（workflow `CI`，event `pull_request`，结论 `success`）：https://github.com/IWSPtempstr/deepresearch_agent_harness/actions/runs/47506739768
- `workflow-gate` job（id 145632618745）结论 `success`，09:55:47Z 起、09:56:27Z 结束；`gh api repos/<org>/<repo>/actions/jobs/145632618745` 读回 10 个步骤条目全部 success，名称与顺序与 §6.1 完全一致：https://github.com/IWSPtempstr/deepresearch_agent_harness/actions/runs/47506739768/job/145632618745
- 同 run 其余五个 job（`backend-tests`/`frontend-build`/`postgres-compat`/`kafka-compat`/`backup-restore-drill`）与 `GitGuardian Security Checks` 亦全部 success —— 新 job `needs` 为空、既不被他人阻塞也不阻塞他人，在这一跑上得到旁证。
- artifact `workflow-gate-report`（id 15926997926，2345 B）与首跑同构：`wf-ci-gate.json`（2586 B）+ `wf-ci-gate/whitespace.log`（345 B）、`secrets.log`（520 B）、`spec.log`（556 B），仍是 **3 份日志**（原因见 `design.md` §2）。
- runner 日志原文（节选；`gh api …/jobs/145632618745/logs` 下载后剥 ANSI 转义；安装行与 `ruff --version` 行，`Successfully installed` 整行很长，此处按 §6.1 同口径截取中段，`ruff-0.17.4` 为原行实有内容）：

```
2026-12-05T09:56:24.2659913Z Successfully installed … ruff-0.17.4 …
2026-12-05T09:56:24.8656742Z ruff 0.17.4
2026-12-05T09:56:24.8694146Z ##[group]Run python3 scripts/workflow_gate.py \
```

- gate 步骤的调用与输出原文（证明走的是 `--baseline` 而非 `--all`，且末行判决为 PASS）：

```
2026-12-05T09:56:24.8694578Z python3 scripts/workflow_gate.py \
2026-12-05T09:56:24.8694915Z   --baseline "origin/$GITHUB_BASE_REF" \
2026-12-05T09:56:24.8695264Z   --json reports/gate/wf-ci-gate.json \
2026-12-05T09:56:24.8695609Z   --evidence-dir reports/gate/wf-ci-gate/

2026-12-05T09:56:25.0238923Z 工作流验收门 · 范围 baseline origin/main (merge-base 02daa48) · 变更 7 个文件
2026-12-05T09:56:25.0239976Z [1/5] whitespace PASS  共执行 3 次空白检查，均干净（变更 7 个文件）
2026-12-05T09:56:25.0241169Z [2/5] ruff       SKIP  变更中无 Python 文件（含 --all 下无 .py 的情形） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
2026-12-05T09:56:25.0242919Z [3/5] secrets    SKIP  无可用 `.env` 密钥值（/home/runner/work/deepresearch_agent_harness/deepresearch_agent_harness/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
2026-12-05T09:56:25.0244202Z [4/5] spec       PASS  1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处
2026-12-05T09:56:25.0245221Z [5/5] pytest     SKIP  未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理
2026-12-05T09:56:25.0246179Z WARN    未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效
2026-12-05T09:56:25.0246774Z 汇总：通过 2 · 失败 0 · 跳过 3
2026-12-05T09:56:25.0247484Z 工作流门通过（3 项跳过，逐条见上方状态行 checks[].status）
2026-12-05T09:56:25.0247984Z JSON 结果已写入 reports/gate/wf-ci-gate.json
2026-12-05T09:56:25.0248438Z VERDICT: PASS
```

- 上传步骤原文（证明 `path:` 两行都生效、4 个文件进 artifact）：

```
2026-12-05T09:56:25.2347533Z With the provided path, there will be 4 files uploaded
2026-12-05T09:56:25.5128017Z Uploaded bytes 2345
```

- 本 run 的 `wf-ci-gate.json` 原文（`gh run download 47506739768 -n workflow-gate-report`）：

```json
{
  "tool": "workflow_gate",
  "version": 1,
  "baseline_ref": "origin/main",
  "baseline_sha": "02daa485c2a00d5d9d12bb380df70ffca5bb67bf",
  "head_sha": "1d163523e5ba03233296fa77d0946efe417ef675",
  "verdict": "PASS",
  "exit_code": 0,
  "checks": [
    {
      "id": "whitespace",
      "status": "pass",
      "evidence": "git diff --check 02daa485c2a00d5d9d12bb380df70ffca5bb67bf..HEAD ; git diff --check ; git diff --cached --check",
      "details": [],
      "note": "共执行 3 次空白检查，均干净（变更 7 个文件）"
    },
    {
      "id": "ruff",
      "status": "skip",
      "evidence": "",
      "details": [],
      "note": "变更中无 Python 文件（含 --all 下无 .py 的情形） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    },
    {
      "id": "secrets",
      "status": "skip",
      "evidence": "/opt/hostedtoolcache/Python/3.11.18/x64/bin/python3 scripts/scan_secrets.py --project-root /home/runner/work/deepresearch_agent_harness/deepresearch_agent_harness .github/workflows/ci.yml .gitignore docs/specs/wf-ci-gate/acceptance.md docs/specs/wf-ci-gate/design.md docs/specs/wf-ci-gate/proposal.md docs/specs/wf-ci-gate/tasks.md requirements-ci.txt",
      "details": [],
      "note": "无可用 `.env` 密钥值（/home/runner/work/deepresearch_agent_harness/deepresearch_agent_harness/.env），值比对未生效 · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    },
    {
      "id": "spec",
      "status": "pass",
      "evidence": "git diff --name-only 02daa485c2a00d5d9d12bb380df70ffca5bb67bf..HEAD -- docs/specs ; git diff --name-only -- docs/specs ; git diff --cached --name-only -- docs/specs ; git ls-files --others --exclude-standard -- docs/specs",
      "details": [],
      "note": "1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处"
    },
    {
      "id": "pytest",
      "status": "skip",
      "evidence": "",
      "details": [],
      "note": "未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行） · PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——本项未执行，须由调用方按证据缺失处理"
    }
  ],
  "warnings": [
    "未取到已配置密钥值（.env 不存在或无长度>=8 的受检变量）——仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效"
  ]
}
```

- 与首跑 JSON 的逐字段对比（两份原文在 `/tmp` 下 diff 实测）：顶层九键及其顺序相同、`checks[]` 五项顺序相同、五项 `status`/`note`/`details` 全部相同、`warnings` 相同；**唯一差异是顶层 `head_sha`** —— 首跑 `b62cacdc…`，本跑 `1d163523e5ba03233296fa77d0946efe417ef675`（`gh api …/git/commits/1d163523…` 读回 parents 为 `02daa485c2a00d5d9d12bb380df70ffca5bb67bf` 与 `d0ddf3a7f47e62084398cceff5f393ac1ab251d7`，仍是 `refs/pull/10/merge` 的合并提交）。
- 结论：把 T-407/T-408 从 pending 回填为 `done` + 真实长句证据后，`spec` 项在 runner 上仍 `pass`（note「1 个规范目录（wf-ci-gate）· 解析 8 个任务块 · 命中 0 处」）、判决不变。**回填消除的是一句假话，不是 gate 的一次命中**：`extract_field`（`:412-428`，会把后续无标签行拼接进同一取值）拿到的旧 pending 句子剥掉 markdown 符号后长度为 66 与 62 字符，`is_placeholder`（`:432-437`：先剥 `` ` `` `*` `_` `>` `#`，<4 字符直接算占位，否则仅在长度 ≤40 时比对 `PLACEHOLDER_TOKENS` `:73`）对 >40 字符的取值根本不查 token 表；且 `状态：pending` 不在 `DONE_STATES`（`:74`）里，`:506-508` 的 done+占位 fail 路径也走不到；本 PR 未传 `--strict-spec`，`:509-510` 的「未完成即占位也 fail」分支同样惰性。故两跑 `命中 0 处` 都是真实读数。
- 附带实证：gate 每次 push 到 PR 都会重跑（不只是开 PR 时一次），这是值守 #10 到 ready to merge 的机制基础。
- 累计口径修正：`git diff --shortstat origin/main..HEAD` 在首跑提交 `b6a3c974…` 上是 `7 files changed, 558 insertions(+)`，回填提交 `d0ddf3a7…` 之后是 `7 files changed, 631 insertions(+)`；两者都是纯新增零删除、文件集合不变（仍是那 7 个）。§1/§6.1 与 T-407 证据里的 558 是「首跑提交」口径，不是 PR 当前总量；实时总量以 `gh pr view 10 --json additions,deletions` 为准。

## 7. 已知限制与回滚交接（如实）

1. **本 PR 无法实证「ruff 项 pass/fail」**：允许文件集合内无 `.py`，ruff 必然按作用域 skip。已用「note 措辞判别 + 独立 `ruff --version` step + §4 三组对照」替代，这是当前范围内能拿到的最强证据；真正的 ruff 门禁效果要等下一个含 `.py` 变更的 PR 才能观测。
2. **`secrets` 项在本 worktree 与 CI runner 上都退化为路径检查**：两处均无 `repo/.env`，`scan_secrets.py` 的 `configured_secrets`（`:15-16`）在文件不存在时返回空集，`sk|tvly` 正则只在 `--strict-patterns`（`:29`、`:40`）下启用，而 gate 在 `:331` 拼的命令行没有该 flag；`secrets.log` 记录的「退出码 0」证明的是子进程跑起来了，**不是值比对生效**。README §11 的「secrets 扫描未接 CI」结论**未被本 PR 推翻**，两项 skip 与 secrets 降级都应按证据缺失上报而非当绿。
3. **`if: github.event_name == 'pull_request'` 的代价**：合并进 main 后不再有 gate run。这是刻意取舍（见 `design.md` §4），门禁语义本就属于 PR；不要「顺手」加 push 触发去换一个假绿。
4. **回滚**：`git revert <本 PR 提交>` 单步撤销全部改动（CI 编排 + 依赖 + `.gitignore` + spec 目录），零数据动作。仅删 `ruff==0.17.4` 一行可单独退 pin；仅删 `reports/gate/` 一行可单独退忽略。
5. **原「未验证」三项已在首个 run 中转为实证**（见 §6）：GitHub Actions 上 `workflow-gate` job 真实执行且 success；`$GITHUB_BASE_REF` 在 runner 上展开为 `main`，`--baseline "origin/$GITHUB_BASE_REF"` 解析出 `baseline_ref: origin/main`、`baseline_sha: 02daa485c2a00d5d9d12bb380df70ffca5bb67bf`（等于 `origin/main`，即真正的分叉点）；`fetch-depth: 0` 后 `origin/main` 远程跟踪名存在、`git merge-base` 成功，未出现坑 2 的 `VERDICT: ERROR`/exit 2。仍未验证的只剩 `BLOCK` 分支的 CI 实证与「含 `.py` 变更时 ruff 项真跑」，两者都超出本 PR 的允许文件集合。
6. **「门禁」的另一半不在本 PR 内**：`gh api repos/<org>/<repo>/branches/main/protection` 读回 required status checks 列表**不含** `workflow-gate`（`strict: true`、需 1 个 approving review，`rulesets` 为 null）。即本 job 变红不会自动挡住合并，红的作用目前是评审可见而非机器强制。改仓库设置超出允许文件集合与 worker 权限，已作为 CI 值守 item 14 的遗留项交回 owner/协调方。
