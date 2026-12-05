# Proposal: 把 workflow_gate 接进 CI 作为 PR 门禁

## 1. 背景与状态

- 基线：`main@02daa48`（`git rev-parse --short origin/main` 实际输出，full `02daa485c2a00d5d9d12bb380df70ffca5bb67bf`），2026-12-05 静态阅读 + 运行探针（本地实跑 `workflow_gate.py` 与克隆仓库模拟 GHA ref 布局）。
- 基线质量快照：本改动**不触碰 `src/`、`tests/`、任何运行期 Python**，回归面为零，故不以全量 pytest 数字作基线快照。改用门禁自身作快照：
  - 开工时（`docs/specs/wf-ci-gate/` 尚未落盘）`python3 scripts/workflow_gate.py --baseline origin/main` → `VERDICT: PASS`、exit 0、`通过 1 · 失败 0 · 跳过 4`（whitespace pass；ruff/secrets/spec/pytest 全 skip，原因见 §2）。
  - 四件套落盘后复跑同一口径 → `VERDICT: PASS`、exit 0、`通过 2 · 失败 0 · 跳过 3`（`spec` 转为真跑且 pass，解析 8 个任务块、命中 0 处）。原样输出见 `acceptance.md` §3 第 4 条。
  - 中间态如实记录：只写了 proposal/design/tasks、缺 `acceptance.md` 时，同一命令为 `VERDICT: BLOCK`、exit 1、`spec FAIL ... 缺少 acceptance.md`（`acceptance.md` §3 第 4 条保留了这段原样输出）—— 这是 `spec` 项真在生效的证据，不是接线故障。
  - lint 基线：`.venv/bin/ruff check --select F821,F811,F401 $(git diff --name-only origin/main..HEAD -- '*.py')` 在本分支命中 0 个文件（无 `.py` 变更）。
  - 既有失败项：`无`（本改动无测试可跑；全量回归仍由 backend-tests / postgres-compat / kafka-compat 三个 job 承担，非本任务范围）。
- 用户要求：把 `scripts/workflow_gate.py` 接进 `.github/workflows/ci.yml` 作为 PR 门禁，`--baseline` 传目标分支；owner 已定（CI 值守 item 14 e147）。
- 本次交付范围：仅 CI 配置（新增 job）+ 依赖清单（钉 ruff）+ `.gitignore` 一行 + 本规范四件套。**不改** `scripts/workflow_gate.py` 及任何 `src/`、`tests/`。
- 状态：`delivered`（待 PR checks 通过后转正式交付）。

## 2. 问题

1. `requirements-ci.txt` 无 ruff（`git grep -i ruff origin/main -- '*.txt' '*.yml' '*.yaml' '*.toml' '*.cfg'` 零命中），`resolve_ruff()` 三处探测全失败返回 `None`，`check_ruff()` 记 `skip`；判决口径 `exit_code = 1 if failed else 0` 使 skip 既不算 fail 也不算 pass —— 门禁少一项且 CI 日志不显眼。
2. `origin/main` 的 ci.yml 有 **5 处** `actions/checkout@v4`（行 14/33/62/106/158），**全文件无 `fetch-depth`**。默认 shallow 克隆拿不到 merge-base，baseline 模式 `collect_scope()` 走 else 分支 `git merge-base <baseline> HEAD` 失败 → `raise RuntimeError`（脚本 183 行）→ `main()` 捕获 → `fail_open` → `VERDICT: ERROR`、exit 2。这是"门禁自己没跑成"，不是 BLOCK。
3. `on:` 块是 `push: branches:[main]` + 裸 `pull_request:`（ci.yml 原 3-6 行），两种事件都触发。`GITHUB_BASE_REF` 仅 pull_request 有值，push 事件为空串；`git merge-base "" HEAD` → exit 128 → 同样判 `ERROR`。且经克隆仓库实测：GHA checkout 后**只有 `refs/remotes/origin/main`，没有本地 `main` 分支**（`git rev-parse main` exit 128，`git rev-parse origin/main` exit 0），故 `--baseline "$GITHUB_BASE_REF"`（展开为裸 `main`）即便在 PR 上也会 `ERROR`。
4. 本机 worktree 无 `.venv/bin/ruff`、无 `.env`，且本 PR 变更集不含 `.py` —— 因此 ruff 项按作用域 skip、secrets 项按无密钥值 skip；又因本 PR 会提交 `docs/specs/wf-ci-gate/`，`spec` 项**不会** skip 而是真跑。净效果是「两项真跑（whitespace、spec）、三项已知 skip」，不得写成"五项 enforce 通过"。

## 3. 目标架构与范围

目标形态：ci.yml 新增一个独立、并行、仅 PR 触发的 `workflow-gate` job，用 `--baseline origin/$GITHUB_BASE_REF` 跑门禁，命令为
`python3 scripts/workflow_gate.py --baseline "origin/$GITHUB_BASE_REF" --json reports/gate/wf-ci-gate.json --evidence-dir reports/gate/wf-ci-gate/`
（`--evidence-dir` 必带，理由见 design.md §2），产物落 `reports/gate/wf-ci-gate.json` 与 `reports/gate/wf-ci-gate/` 并一起 `upload-artifact`。

- `.github/workflows/ci.yml`：在 `jobs:` 内 `backend-tests` 之前新增 `workflow-gate`（`needs` 为空、并行、自身失败即红但不 `needs` 阻塞他人）；仅此处 checkout 加 `fetch-depth: 0`，其余 5 处不动。
- `requirements-ci.txt`：末尾钉 `ruff==0.17.4`（与本机 `.venv/bin/ruff` 实测版本一致，不用范围号）。
- `.gitignore`：加 `reports/gate/` 一行，避免证据入库。
- `docs/specs/wf-ci-gate/`：本四件套（spec 产物与代码改动同批提交）。
- 唯一入口：`workflow_gate.py` 的 `--baseline` 分支；不改脚本本体。

## 4. 非目标

- 不给 `--pytest` 目标：`check_pytest()` 无目标返回 skip，note 已写明"全量回归仍由 CI/人工门禁执行"；全量回归已由 backend-tests / postgres-compat / kafka-compat 覆盖，重复跑既慢又会在无 `OPENAI_API_KEY` 的 job 引入既有本地失败（非回归，不修）。
- 不改 `scripts/workflow_gate.py` / `scan_secrets.py` / `evaluation_gate.py` / `src/` / `tests/`：gate 脚本归方案 owner。
- 不修 §11 历史欠债（既有 ruff 命中、既有 spec 缺"实际证据"）：`--baseline` 作用域只覆盖本分支变更，历史账不回填、不加 `noqa`。
- 不做 push-to-main 的门禁语义：push 事件 merge-base 即 HEAD，变更集为空 → 空集 PASS 无门禁含义，故用 `if: github.event_name == 'pull_request'` 排除。
- 不给其余 5 处 checkout 加 `fetch-depth`：无关改动，评审会挡。

## 5. 兼容与数据门禁

- 零 DDL、零运行期行为变更：只动 CI 编排与依赖清单，不碰数据库、checkpoint、已发布 spec 结论。
- 新增依赖 `ruff==0.17.4` 仅进 `requirements-ci.txt`（CI 精简清单），不进 `requirements.txt`（运行期部署清单），不影响生产。
- `reports/gate/` 是 CI 证据产物目录，经 `upload-artifact` 留存、`.gitignore` 忽略，不入库、不回滚。
- 回滚：`git revert` 本 PR 单提交即可完全撤销（无数据动作）。

## 6. 验收目标

- G1：ci.yml 是合法 YAML，且 `workflow-gate` job 存在、位于 `backend-tests` 之前、`if: github.event_name == 'pull_request'`、`needs` 为空。判定：`python3 -c "import yaml; yaml.safe_load(open('.github/workflows/ci.yml'))"` + 读结构。
- G2：仅新 job 的 checkout 有 `fetch-depth: 0`（全文件恰 1 处），其余 5 处 checkout 不变。判定：`grep -c "fetch-depth"` == 1、`grep -c "actions/checkout@v4"` == 6。
- G3：`requirements-ci.txt` 钉 `ruff==0.17.4`。判定：`grep -n "^ruff" requirements-ci.txt`。
- G4：本地正路 `--baseline origin/main` 跑通，`VERDICT: PASS`、exit 0。判定：实跑输出。
- G5：坏基线证伪坑 2 —— `--baseline refs/remotes/origin/nope` → exit 2、`VERDICT: ERROR`、JSON `verdict=="ERROR"`（证明 ERROR 与 BLOCK 分得开）。判定：实跑输出。
- G6：钉的版本与实机一致 —— `.venv/bin/ruff --version` = `ruff 0.17.4`。判定：实跑输出。
- G7：`reports/gate/` 已被 `.gitignore` 忽略。判定：`git check-ignore -v reports/gate/wf-ci-gate.json`。
- G8：CI 第一个 run 实证接线生效。原写法「(a) ruff 项状态与 (b) gate 未判 ERROR」中的 (a) 已作废 —— `check_ruff()`（`workflow_gate.py:262-265`）先按 `.py` 作用域过滤、`targets` 为空即 `return skip`，**早于 `resolve_ruff()`**，而本 PR 变更集无 `.py`，故 ruff skip 是正确行为、不能作判据。替换为三条：(1) `whitespace == pass`；(2) `verdict != ERROR` 且 `exit_code != 2`；(3) `ruff` 的 note 是「变更中无 Python 文件」而不是「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」。判定：`gh run view` + artifact 内 `--json` 原文（贴原文，不只贴 verdict 行）+ PR 评论。

## 7. 交付方式

依照 tasks.md 分阶段：实现（改三文件）→ 正确性测试（六条验收命令本地实跑）→ 独立 code review → 修复/复审 → 提交开 PR → 盯 CI 首个 run 实证 → 回评审至 ready to merge。不 merge、不 push main。spec 产物与代码改动同一批提交。

## 8. 与既有规范关系

- 补充 `docs/workflow/README.md` §12「可选 CI 接入方案」：该节给出的是**未接入的草案**（`pip install ... ruff`、`origin/${{ github.base_ref || 'main' }}`、无 `if:` 事件限定）。本 PR 是**实际接入**，并修正草案两处不足：(1) 草案用 `github.base_ref || 'main'` 回退到裸 `main`，经实测 GHA checkout 无本地 `main`，会 `ERROR`；(2) 草案未限定事件，push 上会得空集 PASS。本接入用 `origin/$GITHUB_BASE_REF` + `if: github.event_name == 'pull_request'`。
- 不重写 §11 历史欠债清单的既有结论；本 PR 只在 §11 的「secrets 扫描未接 CI」等口径不变前提下新增一个 job。
- 与 `docs/specs/dev-workflow/`（定义 workflow_gate 的规范）无冲突：本规范是其 §12 的下游落地。
