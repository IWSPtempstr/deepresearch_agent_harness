# Design: T-4xx 开发工作流落地

## 1. 现状与真实接入点

按实际读到的文件与行号列出（2026-12-05，`main@467a4ad`）：

> 行号锚定版本：本节及 §3–§6 引用的 `workflow_gate.py` 行号一律以**合入后的定稿**为准，即
> `main@02daa485c2a00d5d9d12bb380df70ffca5bb67bf` 上的 `scripts/workflow_gate.py`（753 行，
> blob `460b27b8b89230f98134f51736d69acb045a94d2`）。该 blob 自 `44be6e3` 起未再变动
> （`44be6e3`/`74e9e0e`/`57c0dc8`/`02daa485` 四处 `git rev-parse <c>:scripts/workflow_gate.py` 同一 sha），
> 因此行号与开工时点一致；下表与 §3 的旧行号偏移已在 2026-12-05 的文档校准中按定稿源码逐条改正。

| 位置 | 现状职责 | 本次改动 |
|---|---|---|
| `AGENTS.md` | 不存在 | 新增：命令表 + 架构边界 + Landmines + 工作流入口 |
| `docs/workflow/` | 不存在 | 新增：八阶段主文档 + 3 份清单 + 提交规范 |
| `docs/specs/_TEMPLATE/` | 不存在（`docs/specs/` 下只有 5 个真实 spec 目录） | 新增：四件套模板，`_` 前缀被 gate 按模板排除 |
| `docs/specs/coreact-consolidation/tasks.md` | 真实样例：`## T-401 — 标题` + 九字段任务块，「实际证据」含日期/基线数/测试数/ruff/`git diff --check`/review 结论 | 只读引用为模板蓝本，不修改 |
| `scripts/evaluation_gate.py` | 已生效评测门（CI 调用），docstring 写用法 + `--output` 落 JSON | 只对齐其脚本风格，不修改 |
| `scripts/scan_secrets.py:13 configured_secrets(env_path) -> set[str]`；`:27 scan(root, paths, *, strict_patterns=False) -> list[str]` | 从 `.env` 取真实密钥值、按位置报命中、永不打印值 | gate 以 `importlib` 进程内导入复用（`workflow_gate.py:289 load_scan_secrets`），不修改 |
| `.github/workflows/ci.yml:9,30,44,73,141` | 五个 job：`backend-tests`/`frontend-build`/`postgres-compat`/`kafka-compat`/`backup-restore-drill`；无 secrets/lint gate job | **不修改**，只在 `docs/workflow/README.md` §12 给可选方案 |
| `pytest.ini` | `addopts = --basetemp=.pytest-tmp`、`asyncio_mode = auto`、`pythonpath = src` | 不修改；命令表与 gate 的 `--pytest` 均显式带 `PYTHONPATH=src:.` |
| `.gitignore` | 覆盖 `data/`、`cache/`、`outputs/`、`.pytest-tmp/`、`__pycache__/`、`*.db`；**未覆盖 `reports/`、`files/`** | 不修改；改为在 AGENTS.md/README 明示"证据目录需自行清理" |

## 2. 目标组件边界

- `AGENTS.md`：**地图**。只放 agent 无法自行发现且影响结果/成本/安全的条目。lint/测试/CI 已强制的规则不重复写。不叙述项目功能（归 `README.md`），不叙述流程细节（归 `docs/workflow/README.md`）。
- `docs/workflow/README.md`：**流程事实来源**。八阶段 × 五要素；§0 档位；§9 角色/并行；§10 gate 契约；§11 欠债；§12 可选 CI。
- `docs/specs/_TEMPLATE/`：**填空骨架**。结构必须能被 gate 的 `spec` 项解析（任务块标题与字段行格式是硬约束），同时保留 `<!-- 填写指引 -->`。
- `scripts/workflow_gate.py`：**判决器**。只报客观检查结果，不做回归归因、不冻结基线快照、不生成统一矩阵。
- 职责切分原则：文档解释"为什么/怎么做"，gate 校验"字段是否还在占位、变更文件是否有客观问题"。gate 不判断证据内容真假——那仍是 reviewer 的工作。

## 3. 数据与接口（gate 输出契约，已冻结）

JSON 顶层**恰好九键**，顺序即语义分组：

```json
{"tool":"workflow_gate","version":1,"baseline_ref":"origin/main",
 "baseline_sha":"<git merge-base <baseline_ref> HEAD>","head_sha":"<HEAD>",
 "verdict":"PASS|BLOCK|ERROR","exit_code":0,
 "checks":[{"id":"whitespace","status":"pass","evidence":"<实际执行的完整命令>","details":[],"note":""}],
 "warnings":[]}
```

- `checks[]` **恰好五键**：`id, status, evidence, details, note`；`id` 取值固定且顺序固定：`whitespace, ruff, secrets, spec, pytest`（`CHECK_IDS`，`workflow_gate.py:71`；末尾 `checks.sort` 保证顺序，见 `:702`）。
- `status ∈ pass|fail|skip`（小写）；`verdict ∈ PASS|BLOCK|ERROR`（大写），与退出码严格 1:1：`0=PASS`、`1=BLOCK`、`2=ERROR`。
- `evidence` 必须是**实际执行过的命令字符串**（`shlex.join`），不是描述文字。
- `details` 是字符串数组，每条失败行带四要素：check id + 原因 + 证据文件路径 + 被检文件（`Evidence.detail`，`:141`）。
- 未启用的检查也出现：`status="skip"` + `note` 写原因。`skip` 不进判决、不计入通过计数（`failed`/`skipped`/`passed`/`exit_code` 的推导在 `:724-727`），因此 PASS 可以在 4/5 项被跳过时打出——汇总行与 `--help` 都必须把这层含义写死，调用方须逐条读 `checks[].status`。
- stdout 只放人类可读摘要，**末行固定** `VERDICT: PASS|BLOCK|ERROR`（九键 `payload` 在 `:728-738`，`verdict` 字段在 `:734`）；错误路径（用法/环境错误）同样写 JSON 并输出 `VERDICT: ERROR`（`GateArgumentParser.error`（`:643`，类定义 `:636`）→ `error_payload`，`:582`）。JSON 只写 `--json` 文件，不混入 stdout。
- 明确不做：不输出 `CLEAN/BASELINE ONLY/REGRESSION/UNRESOLVED` 等归因词；不写基线质量快照文件；不建 `docs/acceptance/acceptance-matrix.md`。

## 4. 执行、并发与重试所有权

- 单进程顺序执行五项检查，无并发、无重试、无网络。每项自行捕获子进程退出码，一项异常不影响其余项产出。
- 子进程调用统一走 `git()`（`:87`）返回 `(code, stdout, stderr, 实际命令字符串)`，保证 `evidence` 与真实 argv 一致。
- `ruff` 定位顺序：`--ruff` 显式路径 → `PATH` → `<repo>/.venv/bin/ruff`（`resolve_ruff`）。全部不可用 → `skip` + 一条 `warnings`，绝不静默 pass。
- `--pytest` 用 `sys.executable -m pytest <target> -q`，注入 `PYTHONPATH=src:.`，透传退出码。

## 5. 状态、提交与恢复

- gate 无状态：不落盘任何仓库内文件，除非显式传 `--json` / `--evidence-dir`。两者都写外部路径时按仓库相对路径归一化（`Evidence.write:122`），仓库外则写绝对路径。
- 提交链设计：一个任务一个提交，按 `docs/workflow/commit-convention.md`；每提交独立可 `git revert`。文档提交先于脚本提交会导致中间提交自身 gate 不过，故顺序为 `AGENTS.md` → `docs/workflow/` + `_TEMPLATE/` → `scripts/workflow_gate.py` → `docs/specs/dev-workflow/`（证据回填必须在脚本与文档稳定后，否则证据里的 sha/输出会自相矛盾）。
- 崩溃/中断恢复：任何一步中断后重跑 `--baseline origin/main` 即可，无残留状态需清理（证据在 `/tmp`）。

## 6. 失败路径与降级

| 失败 | 预期行为 |
|---|---|
| 非 git 工作区 / 基线不可解析 | `verdict=ERROR`、`exit_code=2`、写 JSON、末行 `VERDICT: ERROR` |
| 互斥参数同时给（`--baseline --all`） | argparse 报错路径同样产出 ERROR JSON |
| 变更中无 `.py` | `ruff=skip`，note 写明原因，不追加 warning（skip 已由状态行可见） |
| ruff 不可用 | `ruff=skip` + 1 条 warning 提示人工补跑命令 |
| 无 `.env` / `scan_secrets.py` 导入失败 | `secrets=skip`，退化为"仅环境文件路径检查"，写进证据不当成通过 |
| 密钥命中 | `secrets=fail`，只报文件与位置，**永不打印值** |
| 变更未涉及真实 spec 目录 | `spec=skip`（`_` 前缀目录不计入） |
| spec 缺文件 / 任务缺「实际证据」/ done + 占位 | `spec=fail`，逐条列原因与被检文件 |
| `--all` | 保留全仓审计语义（选项 b）：`warnings` 追加 `ALL_MODE_NOTE`，`ruff`/`spec` 的 `note` 同步标注"非 PR 门禁、不接 CI" |

## 7. 删除/合并清单与门禁

本次零删除、零重命名。刻意**不合并**的东西及理由：

- 不建全仓统一验收矩阵：矩阵按特性留在各自 `acceptance.md`，否则历史 spec 结论会被新数据污染。
- 不把 gate 变成 lint 配置替代品：无 ruff 配置是既有欠债，加 `--force-exclude`/`noqa` 会把欠债伪装成合规。
- 不给 `_TEMPLATE/` 目录做特例豁免开关：靠 `_` 前缀约定（`check_spec:454`，实际过滤在 `:471` 的 `features = sorted(...)`），模板本身允许保留占位。

## 8. 数据库/API 与模型兼容

零 DDL、零 API 变更、零模型角色改动。gate 不连数据库、不调 LLM、不读写 run 产物，因此不引入任何兼容性风险；这也使它可在无凭据的 CI runner 上运行。

## 9. 验证与已知取舍

- 每项设计如何被证明：见 `tasks.md` T-406 的六个用例（干净通过 / 空白错误 / 密钥泄露 / spec done 无证据 / ruff skip / schema 自洽断言），每个用例附实际命令、退出码、`VERDICT` 行与 JSON 路径。
- **占位判定是启发式**（`is_placeholder:432`）：去 markdown 强调符后长度 < 4 视为空；命中占位词且长度 ≤ 40 视为未替换。取舍是"宁可放过极短的伪证据，也不误伤含数字的真实长证据"。更严口径由 `--strict-spec` 提供（pending 任务的占位也判失败）。
- **skip 不进判决**是有意的取舍：本工作区无 `.venv`/`.env`，若 skip 计入判决则门禁第一次跑就红、报的是环境问题而非改动本身，之后所有人会忽略其输出。代价是 PASS 可能只覆盖 1/5 项，因此把"逐条读 `checks[].status`、应跑而被跳过按证据缺失处理"写进 `--help`、脚本 docstring 与 `docs/workflow/README.md` §10 三处，用文档诚实性换门禁可用性。
- **`--all` 会永远红**（既有 spec 欠债 + 全树 lint 命中）：选择保留语义 + 文档写死"不接 CI"，而不是收窄成 baseline 作用域。理由是全仓摸底确有需求，且收窄会让"欠债清单"失去可复现的产出命令。
- 不验证的部分：CI 上的真实运行（本次不改 `ci.yml`）、pre-push hook 行为（未安装）、前端构建（工作区无 `node_modules`）、真实 LLM/Neo4j/Postgres/Kafka 路径。逐项列在 `acceptance.md` §4。
- 假设：`reports/` 与 `files/` 未被忽略这一现状短期不变；若日后加入 `.gitignore`，需同步 `AGENTS.md` Landmines 与 README §10 的措辞。

<!-- 填写指引
- design 只写"怎么做与为什么这样做"，不写进度、不写结果。
- 任何"应该/大概"的表述必须落到本节的假设条目里，并在实施阶段被证实或推翻。
- 实施中若偏离本设计，先改本节再改代码，不得只改代码留文档过期。
-->
