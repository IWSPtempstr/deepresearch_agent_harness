# PR 描述模板

标题：`<type>(<scope>): <stage> <中文摘要>`（见 `docs/workflow/commit-convention.md`）
base 分支：`main`。字段名固定，**`关联 spec 路径` 用中文原名**，评审侧按此字段读取。

````markdown
## 变更摘要

- <行为层面改了什么，2–5 条；不写"重构了代码"这种无信息量描述>
- 不变的部分：<显式说明未触碰的契约/数据/入口>

## 关联 spec 路径

- `docs/specs/<slug>/`（proposal / design / tasks / acceptance）
- 严格度档：`spec-as-source` / `spec-anchored` / `spec-first-lite`
- 基线：`main@<sha>`（`git merge-base origin/main HEAD` 的实际输出）
- 基线质量快照：pytest `<N> passed / <N> failed / <N> skipped`；既有失败项：<清单或"无">

## 测试与 gate 结果原文

focused：
```
$ PYTHONPATH=src:. .venv/bin/python -m pytest <路径> -q
<末行统计原文>
```
相关 gate：
```
$ python3 scripts/workflow_gate.py --baseline origin/main --json <path>
<末两行原文，含 VERDICT: PASS|BLOCK>
```
```
$ python3 scripts/workflow_gate.py --baseline origin/main --json <path>
$ python3 -c "import json,sys; d=json.load(open(sys.argv[1])); assert d['verdict'] in ('PASS','BLOCK','ERROR') and all(c['status'] in ('pass','fail','skip') for c in d['checks']) and len(d['checks'])==5; print('SCHEMA OK', d['verdict'])" <path>
```
JSON 产物路径：`<path>`（`--evidence-dir` 产物：`<dir>`，未入库）
全量回归：
```
$ PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q
<末行统计原文>
```
静态检查：
```
$ git diff --check
<原文或"干净">
$ ruff check --select F821,F811,F401 <变更的 .py>
<原文>
```

## 未验证项

- <依赖真实 LLM / Neo4j / PostgreSQL / Kafka 的路径：本地未跑，交由 CI 对应 job>
- <被 gate 记为 skip 的检查项及原因（例如 workspace 无 `.venv` → ruff skip；无 `.env` → secrets 值比对未生效）>
- <前端构建/测试未跑的原因>

## 回滚方式

- 合入前（分支上逐提交）：`git revert <sha1> <sha2>`（每阶段独立提交，可单阶段回滚）
- 合入后（PR 被 squash 为单个合并提交时）：`git revert <合并提交 sha>` —— 一次撤销该 PR 的全部文件，
  此时分支上的分阶段 sha 已非目标分支祖先，能否逐阶段回滚取决于这些对象是否仍留存（分支或 PR ref 在，即可按 sha 引用）
- 数据动作：<无 / 具体步骤与验证>

## 残留风险

1. <已知窗口/限制 + 影响方向（低估、高估、未覆盖场景）>
2. <本次刻意不做的部分与后续归属>

## 需用户决定

- <是否接入 CI（`.github/workflows/ci.yml` 本次未改动）>
- <是否安装 pre-push/pre-commit hook（本次未装）>
- <其他越界事项>
````

## 硬性要求

- 「测试与 gate 结果原文」必须是**实际执行**的输出，逐字粘贴；跑不了的项目进「未验证项」，不得留空或写成已通过。
- 至少一条 gate 命令的原样输出且末行为 `VERDICT: PASS` 或 `VERDICT: BLOCK`，并给出 `--json` 产物路径（评审前置条件）。
- 不得出现密钥、`.env` 内容、真实连接串。
- 不 push `main`、不自行 merge、不 approve 自己的 PR。
