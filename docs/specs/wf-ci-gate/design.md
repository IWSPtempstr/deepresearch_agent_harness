# Design: 把 workflow_gate 接进 CI 作为 PR 门禁

## 1. 现状与真实接入点

| 位置 | 现状职责 | 本次改动 |
|---|---|---|
| `.github/workflows/ci.yml:3-6` | `on: push:[main] + pull_request`，两种事件都触发全部 job | 不改 `on:`；新 job 自带 `if: github.event_name == 'pull_request'` |
| `.github/workflows/ci.yml:8` | `jobs:` 起，首 job 为 `backend-tests` | 在 `backend-tests` 之前插入 `workflow-gate` |
| `.github/workflows/ci.yml` 原 14/33/62/106/158 | 5 处 `actions/checkout@v4`，全文件无 `fetch-depth` | 不动；仅新 job 的 checkout 加 `fetch-depth: 0` |
| `requirements-ci.txt:43-44` | 测试段仅 pytest/pytest-asyncio，无 ruff | 末尾加 `ruff==0.17.4` |
| `scripts/workflow_gate.py:181-183` | 基线解析失败 → `raise RuntimeError` → `fail_open` → `verdict ERROR`/exit 2 | 只读引用，不改 |
| `scripts/workflow_gate.py:262-265` | `check_ruff()` 先按 `.py` 作用域过滤，`targets` 为空即 `return skip`，**发生在 `resolve_ruff()` 之前** | 只读引用，不改 |
| `scripts/workflow_gate.py:454-476` | `check_spec()` 仅当变更集含 `docs/specs/<feature>/` 才进入校验（`features` 为空即在 `:476` `return skip`） | 只读引用，不改 |
| `.gitignore` | 无 `reports/gate/` | 加一行 |

`workflow_gate.py` 本体属方案 owner，本设计只描述如何调用它，不提议改它。

## 2. 目标组件边界

新增单一 job `workflow-gate`，职责是「在 PR 上以 `--baseline 目标分支` 跑一次工作流验收门并留存证据」：

- 输入：PR 的 checkout（`fetch-depth: 0`）+ `GITHUB_BASE_REF`。
- 处理：`python3 scripts/workflow_gate.py --baseline "origin/$GITHUB_BASE_REF" --json reports/gate/wf-ci-gate.json --evidence-dir reports/gate/wf-ci-gate/`。
  `--evidence-dir` 是必带项而非可选：`Evidence.write()`（`workflow_gate.py:122-124`）在 `self.dir is None` 时直接 `return ""`，于是失败行 `Evidence.detail()`（`:141-144`）里的「证据文件」字段恒为 `:116` 的 `MISSING` 常量「未落盘（传 --evidence-dir 生成）」—— 评审方拿到 BLOCK 也只能看到结论、追不到原始命令输出。带上后按 `:131` 的 `self.dir / f"{check_id}.log"` 为**每个执行到 `ev.write()` 的 check** 各落一份日志 —— 注意不是"必然五份"：`check_ruff`（`:264-265`）与 `check_pytest`（`:525-527`）的 skip 分支在调用 `ev.write()` 之前就 return，所以本 PR 的 run 实测只落 `whitespace.log`/`secrets.log`/`spec.log` 三份（`check_secrets` 的 skip 经 `finish()` `:316-318`，仍写盘）。默认值是 `None`（`:573-577`），help 建议 `reports/gate/<slug>/`，故本 job 用 `reports/gate/wf-ci-gate/`；该路径未预置在 `.gitignore` 里，所以忽略规则 `reports/gate/` 必须同步落地（本 PR 已加）。
- 输出：末行 `VERDICT: PASS|BLOCK|ERROR` + `reports/gate/wf-ci-gate.json` 与 `reports/gate/wf-ci-gate/` 证据目录，经 `upload-artifact`（`if: always()`，`path:` 用多行列表同时列 json 与目录）留存 —— BLOCK/ERROR 也要有证据。
- `needs` 为空 → 与其余 job 并行；自身失败即该 check 红，但不 `needs` 阻塞他人。
- 明确**不带**的三个开关：`--strict-spec`（`:569` 定义、`:696` 传入、`:504-510` 生效 —— `is_placeholder(evidence)` 且状态不在 `DONE_STATES` 时只有 strict 才 fail；本 PR 的 `tasks.md` 在合入前必然有 pending 任务，带上就是自己判红）、`--all`（`:567` help 自写「本模式不接 CI」）、`--pytest`（全量回归由既有 job 承担）。

边界外：不装/不跑 pytest 全量、不改 gate 脚本、不动其余 5 个 job。

## 3. 基线传法：为什么是 `origin/$GITHUB_BASE_REF` 且只在 PR 上跑

这是本设计的核心取舍。三种候选：

| 候选 | push 事件 | PR 事件 | 结论 |
|---|---|---|---|
| A. `--baseline "$GITHUB_BASE_REF"` | `GITHUB_BASE_REF` 为空 → `git merge-base "" HEAD` exit 128 → **ERROR** | 展开为裸 `main` | 否 |
| B. `--baseline "${GITHUB_BASE_REF:-origin/main}"`（回退） | 拿到 `origin/main`，但见下「空集 PASS」 | 需再拼 `origin/` 前缀 | 否 |
| C. `if: github.event_name == 'pull_request'` + `--baseline "origin/$GITHUB_BASE_REF"` | job 不运行 | `origin/main`，merge-base 为真正分叉点 | **采用** |

候选 A 的两个硬伤（均已实测）：

1. push 事件 `GITHUB_BASE_REF=""` → `git merge-base "" HEAD` → exit 128 → 脚本 `raise RuntimeError` → `verdict ERROR`/exit 2。每次合并进 main 都会留一个红的 ERROR run。
2. 即便在 PR 上，裸 `main` 也解析不到。经克隆仓库模拟 GHA checkout（detached @ `02daa485`、删本地 `main`）实测：只有 `refs/remotes/origin/{HEAD,main}`，`git rev-parse main` exit 128、`git merge-base main HEAD` fatal；`git rev-parse origin/main` exit 0。GHA 从不创建本地 `main` 分支。故必须带 `origin/` 前缀。

## 4. 「空集 PASS」——为什么选 `if:` 而不是回退（候选 B 被否的论据）

即便用候选 B 的回退 `${GITHUB_BASE_REF:-origin/main}` 让 push-to-main 也能解析出基线，那个 run 的判决也**没有门禁含义**，原因在变更集为空：

- push-to-main 时 HEAD 已在目标分支上，`git merge-base origin/main HEAD` == HEAD 本身。
- 于是 `git diff --name-only HEAD..HEAD` 为**空集**。
- 四项随之 skip，且 skip 不进判决：
  - `ruff` skip —— note「变更中无 Python 文件」（262-265 行：`targets` 为空先 return，早于 `resolve_ruff`）。
  - `secrets` skip —— 变更集为空，无比对对象。
  - `spec` skip —— note「变更未涉及 `docs/specs/<feature>/`」。
  - `pytest` skip —— 未传 `--pytest` 目标。
  - 只有 `whitespace` pass（`git diff --check HEAD..HEAD` 恒干净）。
- 结果：`verdict: PASS`、exit 0 —— 但这是**空集 PASS**，是「什么都没检查」被误读成「五项全过」。

空集 PASS 比 ERROR 更危险：ERROR 至少是红的、会被看见；空集 PASS 是一个「看起来绿但什么也没检查」的 run，会训练人对门禁脱敏。所以用 `if: github.event_name == 'pull_request'` 让 push 上根本不产生这个假绿 run，而不是用回退把它伪装成通过。

## 5. 本 PR 里五项各自的真实状态（两项真跑、三项已知 skip）

不要写成「五项门禁已生效」。本 PR 变更集为 `ci.yml` / `requirements-ci.txt` / `.gitignore` / `docs/specs/wf-ci-gate/`，据此逐项预判（最终以 `--json` 原文为准）：

| check | 本 PR 状态 | 原因 |
|---|---|---|
| `whitespace` | **pass（真跑）** | 不依赖 `.py`，是「gate 真在 CI 里跑起来了」的硬证据 |
| `spec` | **真跑**，pass 或 fail | 变更含 `docs/specs/wf-ci-gate/` → `features` 非空 → 进入校验（四件套齐全 + 每任务块有 `状态`/`实际证据`，且 done 不留占位）。这是唯一能让本 PR 红的实质项 |
| `ruff` | **skip（正确的 skip）** | 变更集无 `.py` → 262-265 行先 return skip，早于 `resolve_ruff`。note 应为「变更中无 Python 文件」，**而非**「未找到 ruff…」；后者才说明 pin 没装到位 |
| `secrets` | **skip** | 无 `.env` → 335-339 行 `finish("skip", "无可用 .env 密钥值…，值比对未生效")` |
| `pytest` | **skip** | 未传 `--pytest`（全量回归由 backend-tests 等承担） |

关键推论：`ruff==0.17.4` 装没装到位，在本 PR 的 gate run 里**看不出来**（因为 ruff 项按作用域 skip，不按安装状态）。故：

- 判「pin 是否生效」不能看 ruff 项的 skip/pass，要看它 skip 的 **note 措辞**：「变更中无 Python 文件」= 作用域 skip（正常）；「未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）」= 安装缺失（要回去改）。
- 为让 pin 在 CI 日志里可观测，新 job 单独加 `ruff --version` 一步，直接证明 runner 上装的是钉住的版本。

## 6. 失败路径与降级

- 基线解析失败（坏 ref / shallow）→ 脚本 `raise RuntimeError` → `verdict ERROR`、exit 2、JSON 仍写出、末行 `VERDICT: ERROR`。`upload-artifact` 用 `if: always()` 保证 ERROR/BLOCK 都能拿到证据。
- `spec` 判 fail → `verdict BLOCK`、exit 1 → 该 step 红 → job 红。修法只能是补 spec 内容，不得改 gate 脚本、不得加 `noqa`、不得回填历史 spec。
- `ruff --version` 失败（pin 没装上）→ 该 step 先红，早于 gate，直接暴露安装问题。
- 无 `--all`：全仓摸底会命中 README §11 历史欠债（4 项 ruff 既有命中 + 38 处 spec 缺证据），门禁随即恒红被忽略，等于失效。
- 失败输出的结构口径（本设计与 acceptance.md 一致按此描述）：`make_check()`（`:103-110`）的 `details` 是 `list[str]` —— 字符串行列表，不是对象数组；`spec` 项在 `:521` 以 `items[:20]` 截断落 JSON，全量条数只出现在 `note` 的「命中 N 处」里（`:226`/`:286`/`:320` 同样截断）。故读失败只能按「字符串行 + 前 20 条 + note 给全量」，不存在 `details[].reason` 这种字段；要拿全部命中就得读 `--evidence-dir` 落盘的 `<check_id>.log`（`:131`）。

## 7. 验证与已知取舍

- 验证：六条验收命令本地实跑（见 acceptance.md 原样输出），其中坏基线一条专门证伪坑 2（ERROR 与 BLOCK 分得开）。
- 取舍 1：本 PR 无法实证「ruff 项 pass/fail」——变更集无 `.py`，ruff 必然按作用域 skip。改以「note 措辞 + 独立 `ruff --version` step」证明 pin 生效，这是当前允许文件集合内能拿到的最强证据。
- 取舍 2：不给 gate 传 `--pytest`，接受 pytest 项 skip；全量回归由既有三个 job 覆盖，重复跑既慢又会在无 `OPENAI_API_KEY` 的 job 引入既有本地失败（非回归，不修）。
- 取舍 3：`fetch-depth: 0` 只加在新 job；其余 5 处不加（无关改动，评审会挡）。代价是新 job 拿全历史（.git 约 15M），可接受。
- 假设：GHA PR checkout 为 `refs/pull/N/merge`，`origin/main` 远程跟踪名在 `fetch-depth: 0` 下必然存在 —— 由 §3 的克隆模拟佐证。
