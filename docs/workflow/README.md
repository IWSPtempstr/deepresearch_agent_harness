# 开发工作流（八阶段）

本文档是本仓库开发流程的**唯一事实来源**：从调研到 PR 合并的八个阶段，每阶段固定给出
**输入 / 动作 / 退出条件（gate）/ 证据 / 回退规则**。配套：

- 规范模板：`docs/specs/_TEMPLATE/{proposal,design,tasks,acceptance}.md`
- 清单：`docs/workflow/checklists/{spec-readiness,self-review,pr-description}.md`
- 提交规范：`docs/workflow/commit-convention.md`
- 机器门：`scripts/workflow_gate.py`（stdlib only、离线、可 CI 化）

既有惯例不变：规范落在 `docs/specs/<feature>/{proposal,design,tasks,acceptance}.md`，
参考真实样例 `docs/specs/coreact-consolidation/`。**不另起一套体系、不重命名既有目录。**

---

## 0. 三档严格度（先定档，再开工）

| 档 | 适用 | 要求 |
|---|---|---|
| `spec-as-source` | 大型重构、删除模块、状态机/持久化语义变更、不可逆数据操作 | 四件套齐全；spec 与代码同 PR 演进；spec 是唯一决策来源，偏离先改 spec；每阶段独立提交 + 独立 review |
| `spec-anchored` | 跨模块特性、新增外部依赖、API/契约变更 | 四件套齐全但 design 可精简；tasks 每任务必须有验收命令与「实际证据」；PR 描述引用 spec 路径 |
| `spec-first-lite` | 单点改动、纯文档、局部 bugfix（≤3 文件、无契约变更、无不可逆操作） | 不建 spec 目录；PR 描述里写迷你 spec（问题 / 改法 / 非目标 / 验证 / 回滚），字段名同 `checklists/pr-description.md` |

判定标准（任一命中即升档）：

- 触碰 `persistence/`、`harness/` 状态机、checkpoint、迁移链 → 至少 `spec-anchored`；含删除或数据改写 → `spec-as-source`。
- 改动跨 3 个以上顶层模块，或需要多人/多 worker 并行 → 至少 `spec-anchored`。
- 需要修改既有 `docs/specs/<feature>/` 的已完成结论 → `spec-as-source`，且必须新开 spec 目录说明替代关系，不得原地改写历史。
- 只改注释/文档/日志文案，且不影响运行行为 → 可直接做（trivial），无需 spec。

**trivial 直做的边界**：无行为变更、无新增依赖、无数据操作、单文件。超出即按上表升档。

---

## 1. 调研（Research）

- **输入**：用户诉求原文；相关模块的当前代码；外部方案（论文/开源实现/厂商文档）。
- **动作**：
  1. 写问题定义（一句话：现状痛点 + 期望结果 + 判定方式）。
  2. 外部检索并记录来源（可复现的 URL/版本，不用二手摘要替代原始出处）。
  3. 盘点既有代码：入口、调用链、测试覆盖、历史 spec 结论。以实际读到的文件与行号为准。
  4. 产出**事实清单**（每条可被代码或命令证伪）。
- **退出条件（gate）**：事实清单覆盖所有拟改动位置；无"未读代码就下的架构结论"；外部结论与本项目现状的区别已标注。
- **证据**：`docs/specs/<slug>/design.md` §1 现状与真实接入点（文件/行号表）；调研笔记或来源列表。
- **回退规则**：事实清单出现互相矛盾 → 停在此阶段，先补运行探针（只读）再进分析；不得用假设填补空白继续推进。

## 2. 分析（Analyze）

- **输入**：阶段 1 的事实清单。
- **动作**：
  1. 候选方案对比（≥2 个，含"不改动"作为基线候选）：正确性、维护成本、可逆性、性能、与既有架构冲突。
  2. 识别**不可逆操作**：删除文件/模块、数据迁移或改写、历史 Run/checkpoint 处置、外部服务写操作、CI 变更。
  3. 切分范围 / 非目标（非目标至少覆盖：性能优化、效果实验、数据清理、跨特性重构）。
  4. 定档（见 §0）。
- **退出条件（gate）**：不可逆操作全部有批准入口与回滚方案；非目标已显式列出；选定方案的理由可被反驳测试（写清"什么证据会推翻它"）。
- **证据**：`proposal.md` §3/§4/§5；`design.md` §9 假设与取舍。
- **回退规则**：发现不可逆操作无批准路径 → 记为 blocker 上报，不得进入阶段 3 之后的任何实现动作。

## 3. 设定 Spec

- **输入**：阶段 2 的结论。
- **动作**：
  1. `cp -r docs/specs/_TEMPLATE docs/specs/<slug>`（slug 用 kebab-case，与 PR 标题一致）。
  2. 填四件套。**proposal §1 必须写基线 `main@<sha>`**（`git rev-parse --short origin/main` 的实际输出）与基线质量快照（全量 pytest 通过/失败/跳过数、既有失败项、lint 基线）。
  3. tasks 拆成有序任务 `## T-4xx — 标题`，每任务含：状态、前置、目标、涉及、动作、验收、预期证据、实际证据（占位）、风险。
  4. 跑一次 spec 就绪清单 `docs/workflow/checklists/spec-readiness.md`。
- **退出条件（gate）**：清单全绿；每任务的「验收」是可执行命令或可判定断言；无 `T-4xx` 缺前置形成环。
- **证据**：spec 目录本身（可 review、可版本化、跨会话续接）+ 基线快照命令输出。
- **回退规则**：spec 写不出验收命令 → 说明任务粒度或方案未想清，退回阶段 2；**规范本身落在仓库，不落在聊天记录**。

## 4. 开发（Implement）

- **输入**：已批准的 spec + 干净工作区（独立 worktree/分支）。
- **动作**：
  1. 严格按任务编号顺序实现，**一个任务一个提交**（见 `commit-convention.md`）。
  2. 每任务完成后立即回填 `tasks.md` 的「实际证据」（日期 + 基线数 + 新增测试数 + ruff + `git diff --check` + 独立 review 结论）。
  3. 偏离设计 → 先改 `design.md`/`tasks.md` 再改代码。
- **退出条件（gate）**：该任务的验收命令实际跑过且通过；`git diff --check` 干净；变更文件 ruff 目标规则无新增命中；无密钥入库。
- **证据**：提交 SHA + 命令输出（写进「实际证据」）+ `--json` 门产物。
- **回退规则**：
  - 实现失败或代价超预期 → 回退本任务提交，把结论写进 spec 的**风险/限制**段，不静默改目标。
  - **实现不得替代批准、测试或验收**：代码写完 ≠ 任务 done。

## 5. 测试（Test）——风险递增验证阶梯

- **输入**：本任务/本分支的变更集。
- **动作**（顺序不可跳）：
  1. **focused**：只跑受影响用例文件/单条用例。
     ```sh
     PYTHONPATH=src:. .venv/bin/python -m pytest tests/harness/test_coreact_brief_flow.py -q
     PYTHONPATH=src:. .venv/bin/python -m pytest "tests/harness/test_run_queue.py::test_factory_selects_kafka_over_redis_then_inprocess" -q
     ```
  2. **相关 gate**：跑与改动对应的门脚本（评测门 / 备份演练门 / 工作流门）。
     ```sh
     python scripts/evaluation_gate.py --output reports/eval/gate.json
     python3 scripts/workflow_gate.py --baseline origin/main --json reports/gate/<slug>/gate.json --evidence-dir reports/gate/<slug>
     ```
  3. **全量**：`PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q`；前端改动加 `npm --prefix frontend run build`。
- **退出条件（gate）**：三层各自通过或有明确记录；与基线快照对比，**新增失败为 0**；无跳过失败用例、无 `xfail` 掩盖。
- **证据**：三层命令 + 末行统计原文（`N passed / N failed / N skipped`）；门 `--json` 产物路径。
- **回退规则**：
  - 全量出现新失败 → 回到阶段 4 修复；确认是既有失败 → 写进基线快照并在 acceptance §4 说明，不得删除/跳过用例来"修绿"。
  - 环境跑不动（缺 `.venv`、缺服务）→ 如实记录原因与已验证的替代口径，**不得把未验证项写成已验证**。
  - 依赖真实 LLM/Neo4j/PG/Kafka 的路径：本地无服务时标 NOT VERIFIED，交由 CI 对应 job，不在文档里虚构通过。

## 6. Code Review

- **输入**：自认完成的分支差异。
- **动作**：
  1. 自查：跑 `docs/workflow/checklists/self-review.md`（差异范围、边界条件、失败路径、性能、密钥、文档同步、是否误改历史结论）。
  2. **独立 reviewer**：不同 agent / 不同会话，输入为 diff + spec 路径 + 基线 sha，不给自查结论作为前提。
  3. 发现分级并逐条处置：
     - `blocker`：正确性/安全/数据损坏/门禁失效 → 必须修，修完复审；
     - `major`：契约偏差、测试缺口、可复现性破坏 → 必须修，或在 spec 风险段记录批准后的例外；
     - `minor`/`nit`：风格、命名、注释 → 修或明确记录不修理由。
- **退出条件（gate）**：blocker/major 全部闭环（修复并复审确认）；minor 有明确处置记录；review 结论写进对应任务的「实际证据」。
- **证据**：review 记录（轮次 + 发现分级 + 每条处置）；复审结论。
- **回退规则**：review 指出设计层问题 → 回阶段 2/3 改 spec，不在代码里打补丁绕过；reviewer 与作者同一会话 → 视为未做独立 review，重新走。

## 7. 提交（Commit）

- **输入**：通过 review 的变更。
- **动作**：按 `docs/workflow/commit-convention.md` 写 Conventional Commits + 中文摘要；一次提交一个可解释变更；stage 前缀沿用现行风格（`feat(sources): S4 …`、`fix(runtime): BC-02 …`、`docs(readme): …`）。
- **退出条件（gate）**：`git diff --check` 干净；`git status --porcelain` 无意外文件（`data/`、`cache/`、`files/`、`outputs/`、`.pytest-tmp/`、`reports/` 不得入库）；无 `--no-verify`。
- **证据**：提交 SHA 链（写进 acceptance §1 的提交链）。
- **回退规则**：提交里混入无关变更 → `git reset --soft` 重切分，不用"下一个提交再清"；已 push 的历史用追加提交修正，不改写已共享历史。

## 8. 推送与收尾（Push & Handoff）

- **输入**：提交链完整的分支。
- **动作**：
  1. `git push -u origin HEAD`（只 push 功能分支；**不 push `main`、不 merge、不 approve**）。
  2. `gh pr create --base main --title "<type>(<scope>): <中文摘要>" --body-file <PR描述>`，描述用 `checklists/pr-description.md`，字段名 `关联 spec 路径` 必须是中文原名。
  3. `gh pr checks --watch` 观察 CI；失败即修复并 push。
  4. 处理 review 意见直到无未解决项。
  5. 交接：PR 链接、行为变更摘要、已验证项、残留风险（四要素缺一不可）。
- **退出条件（gate）**：checks 绿（或有已声明的环境性失败）；无未解决 review 意见；未验证项已在 PR 描述显式声明；合并由人工决定。
- **证据**：PR 链接 + `gh pr checks` 输出 + 门 `--json` 路径 + 三层测试原文。
- **回退规则**：CI 与本地结论冲突 → 以 CI 口径复现（同 `requirements-ci.txt`、同 Python 版本），不得本地改 CI；发现新回归且无法在本 PR 修复 → 关闭 PR 或标 draft，把风险写进 spec。

---

## 9. 角色分工与并行隔离

- **规划会话（planner）**：定范围、定档、批准 spec、裁决非目标扩张，并判定 spec 层面是否达到合并条件。**不写实现代码**。
- **执行 worker（implementer）**：在已批准 spec 下实现、自测、回填「实际证据」、开 PR。**不擅自扩范围、不自行 merge、不批准自己的 review**。
- **独立 reviewer**：与 worker 不同 agent 或不同会话；输入 diff + spec，输出分级发现。
- **元 bot（编排）**：负责 bot 之间的排程、worker 分派、把跨 bot 状态汇总给 owner，以及 item 的启停。
  **不接管 spec 冻结权**：不定范围、不定档、不批准 spec、不裁决非目标扩张、不判定合并条件——这五项仍归 planner。
  理由：合并的**执行权限**不在任何 bot 手上，而在仓库分支保护与人工批准上（远端 `main` 实测 `required_approving_review_count=1`、
  `strict=true`、`enforce_admins=false`；PR #8 实测 `gh pr view 8 --json reviews` 为空数组，即合入前未收到任何批准评审，是在该设置下由人工直接 squash 合入的）。
- 冲突裁决：spec 与代码不一致时以 spec 为准；spec 需变更时由 planner 批准后再改。
- **并行 worker 隔离规则**：
  1. 每个 worker 一个独立 worktree + 独立分支，禁止共享 dirty 工作区；
  2. 基线统一从 `origin/main` 切出，禁止携带他人未推送提交（包括本地 `main` 领先的提交）；
  3. 任务边界按文件/模块切分，重叠文件必须串行；
  4. 结果目录隔离（`reports/gate/<slug>/`、`outputs/<slug>/`），互不覆盖；
  5. worker 只在 PR 边界汇合，不在工作区手工合并彼此的未提交改动。

## 10. `workflow_gate.py` 调用方契约

- **门禁口径是 `--baseline <目标分支>`（默认 `origin/main`）**，作用域只覆盖本分支变更。
  `--all` 是**全仓摸底模式**：会把历史欠债（见 §11）一并判失败，只用于一次性体检，**不接 CI、不作为 PR 门禁**。
- 退出码与 `verdict` 严格 1:1：`0=PASS`、`1=BLOCK`、`2=ERROR`（用法/环境错误同样写 JSON 并输出末行 `VERDICT: ERROR`）。
- JSON 顶层九键：`tool, version, baseline_ref, baseline_sha, head_sha, verdict, exit_code, checks, warnings`；
  `checks[].id` 固定五项且顺序固定：`whitespace, ruff, secrets, spec, pytest`；未启用项同样出现，`status="skip"` 并在 `note` 写原因。
  `checks[]` 键为 `id, status, evidence, details, note`；`evidence` 是**实际执行过的完整命令**；`baseline_sha` 是 `git merge-base <baseline_ref> HEAD` 的结果。
- **`PASS` 只表示「已执行的检查无失败」，不表示「全部检查都已执行」。**
  `skip` 不进判决、不计入通过计数，一律在该 check 的 `note` 标注并在状态行可见，调用方必须逐条读 `checks[].status`；
  `warnings` 只解释部分 skip 的原因，不是 skip 清单。应跑而被跳过的项按**证据缺失**处理。
- 门**不做回归归因**：不输出基线通过/失败数，不判定是否新引入失败，不冻结基线质量快照文件。
  基线状态由开发写进 `docs/specs/<slug>/proposal.md`（基线 `main@<sha>`）与 `tasks.md`（每任务「实际证据」）；
  `spec` 项只校验这些字段是否还留着模板占位，占位未填则 `fail`。验收矩阵按特性分文件留在 `docs/specs/<slug>/acceptance.md`，不建全仓统一矩阵。
- 失败项的 stdout 行带四要素：check id、失败原因、证据文件路径、被检文件。证据文件只在显式传 `--evidence-dir` 时生成（建议 `reports/gate/<slug>/`，该路径未列入 `.gitignore`，用完清理或自行忽略）。

## 11. 历史欠债清单（跑 `--all` / 全树 lint 时会撞上，非本次改动）

**Ruff 配置缺失**：仓库无任何 ruff 配置文件（无 `ruff.toml`、`.ruff.toml`、`pyproject.toml`、`Makefile`、`.pre-commit-config.yaml`）。
因此不带 `--select` 的全树 `ruff check src/` 报 **2164 项**，属既有欠债。本仓库 lint 门禁的**实际可执行口径**是：

```sh
# 只扫变更的 .py 文件 + 显式规则子集（无配置下的最小可用门）
ruff check --select F821,F811,F401 $(git diff --name-only origin/main..HEAD -- '*.py')
```

`--select F821,F811,F401` 全仓（`src/` + `tests/`）现存 **4 项既有命中**，`--all` 模式会撞上它们：

| 文件:行:列 | 规则 | 说明 |
|---|---|---|
| `src/deepresearch_agent/agents/multi_agent/reporter/base_reporter.py:58:75` | F811 | `ReporterConfig` 重定义（首次 53 行） |
| `src/deepresearch_agent/memory/service.py:94:44` | F811 | `MemoryRejected` 重定义（首次 14 行） |
| `src/deepresearch_agent/memory/service.py:94:60` | F811 | `MemoryService` 重定义（首次 18 行） |
| `tests/acceptance/browser_acceptance.py:29:16` | F821 | Undefined name `Page` |

`workflow_gate.py` 只扫**变更文件**，故默认 `--baseline` 模式下这 4 项历史命中不会误报；不要为此加 `noqa`、
`--force-exclude` 或新建 ruff 配置。

**既有 spec 缺「实际证据」**（`--all` 的 `spec` 项实测：受检 6 个目录 / 解析 55 个任务块 / 命中 38 处，
命中集中在 4 个目录；`_TEMPLATE` 按模板前缀排除，`coreact-consolidation` 与本特性 `dev-workflow` 各贡献 0 处）：

| 目录 | 任务块 | 命中 | 情况 |
|---|---|---|---|
| `docs/specs/coreact-consolidation/` | 9 | 0 | 9 个任务块均有非占位「实际证据」，`--all` 下不命中（此处仅作为对照列出） |
| `docs/specs/coreact-orchestration/` | 8 | 8 | T-201…T-208 无「实际证据」字段 |
| `docs/specs/dev-workflow/` | 7 | 0 | 本特性目录，T-401…T-407 均已回填实际证据 |
| `docs/specs/file-splitting/` | 8 | 8 | T-101…T-108 无「实际证据」字段 |
| `docs/specs/production-readiness/` | 13 | 12 | T-002…T-005 等 12 个任务块无「实际证据」字段 |
| `docs/specs/runtime-hardening/` | 10 | 10 | 无「实际证据」字段 |

这些目录是**历史交付记录**，按 landmine 规则不得回填式改写其已完成结论；`--all` 只作摸底，PR 门禁一律用 `--baseline`。

**secrets 扫描未接 CI**：`scripts/scan_secrets.py` 实测可用（`python3 scripts/scan_secrets.py --project-root . src/` 退出 0），
`.github/workflows/` 只有 `ci.yml` 且**没有任何 job 调用**（合入后仍成立：`grep -rn scan_secrets .github/` 退出 1）。
「全仓仅 `docs/runbooks/deploy-migrate-rollback.md` 提到它」是**本特性合入前**的历史状态——在父提交 `467a4ad`
上实测 `git grep -n scan_secrets 467a4ad` 只命中该 runbook 的 `:61`；自 `main@02daa48` 起，根 `AGENTS.md`、
`docs/workflow/`（本文件与 `commit-convention.md`、`checklists/`）和本特性 `docs/specs/dev-workflow/` 同样提到该脚本。
文档一律按"可选接入"描述，不得写成已生效门禁。

## 12. 可选 CI 接入方案（**本次未修改 `.github/workflows/ci.yml`**）

以下仅为方案，接入与否由用户决定。建议新增独立 job 而非改动现有 `backend-tests`：

```yaml
# 可选：粘贴到 .github/workflows/ci.yml 的 jobs: 下
  workflow-gate:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0            # merge-base 需要历史
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"
      - run: pip install -r requirements-ci.txt ruff
      - name: 工作流验收门（PR 门禁口径 = --baseline 目标分支）
        run: |
          python3 scripts/workflow_gate.py \
            --baseline origin/${{ github.base_ref || 'main' }} \
            --json reports/gate/workflow-gate.json \
            --evidence-dir reports/gate
      - uses: actions/upload-artifact@v4
        if: always()
        with:
          name: workflow-gate-report
          path: reports/gate/
```

接入注意事项：

1. `--baseline` 必须传**目标分支**，不要用 `--all`（会因 §11 历史欠债永远红，门禁随即被忽略而失效）。
2. runner 上需存在 `ruff`，否则 `ruff` 项 `skip`；`skip` 不进判决，所以要么保证安装、要么在评审侧按证据缺失处理。
3. PR 场景的 `.env` 通常不存在，`secrets` 项退化为"仅环境文件路径检查"，这是设计内行为，须写进验收证据而不是当成通过。
4. 本地 pre-push hook 同样可选（本次**未安装任何 git hook**）：`python3 scripts/workflow_gate.py --staged` 适合 pre-commit，
   `--baseline origin/main` 适合 pre-push。是否安装由用户决定。
