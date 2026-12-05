# 提交规范（Conventional Commits + 中文摘要）

本仓库现行风格的形式化，不引入新工具、不装 git hook。

**生效范围**：本规范自 `docs/specs/dev-workflow/` 特性合入起生效（`main@02daa48`，2026-12-05），只判定该点之后的新增提交；合入前的历史提交是风格的**来源样本**，不回溯改造，也不按本节判为不合格。

标题格式：

```
<type>(<scope>): <stage> <中文摘要>
```

- `type` 与 `scope` 用 ASCII 小写；冒号后一个空格；`<stage>` 可省略；摘要用中文，≤72 字符可见。
- 生效前的存量标题存在格式差异，属不回溯范围：父提交 `467a4ad` 及之前 60 条 Conventional Commits 风格标题里，有 7 条冒号后无空格（如 `176ba39 feat(phase-2):完成阶段2开发：统一RetrievalProvider 与 Tavily`），`git log --format='%s' 467a4ad | grep -cE '^[a-z]+(\([^)]*\))?!?:[^ ]'` 实测为 7。
- 正文（可选）用中文说明**为什么**与**如何验证**，每行 ≤100 字符。

## type 取值

| type | 用途 |
|---|---|
| `feat` | 新增能力（含新入口、新契约字段） |
| `fix` | 行为缺陷修复 |
| `refactor` | 不改外部行为的结构变更；带破坏性时用 `refactor!` 并在正文写 `BREAKING CHANGE:` |
| `test` | 只增删改用例 |
| `docs` | 文档、spec、README |
| `perf` | 有实测数据支撑的性能改动 |
| `build` | 依赖、打包、镜像 |
| `chore` | 忽略规则、脚本杂项等无行为影响 |
| `revert` | 回滚提交 |

## scope 取值（推荐，非穷举）

推荐取值：`sources`、`runtime`、`harness`、`ui`、`sse`、`entry`、`planner`、`spec`、`readme`、`agents`、`workflow`、`scripts`、`cache`、`deploy`、`pages`。

- 本节是**推荐集合，不是穷举清单**：历史提交里另有 `phase-2`（`176ba39`）、`phase-3`（`86d0335`）、`acceptance`（`ea707f3`）等取值，以及 `phase-4/5`（`ee1b83b`）、`phase-6/7/8`（`252afe8`）、`frontend/ds`（`9d77297`）这类复合写法。实际历史比上面的清单更宽，遇到未列出的模块用新 scope 即可，不必硬塞进推荐值。
- 上面的推荐清单并非全部来自历史：`readme`、`agents`、`scripts` 在合入前基线 `467a4ad` 的历史提交中命中 0 次（`git log --format='%s' 467a4ad | grep -cE '^[a-z]+\((readme|agents|scripts)\)'` 实测为 0），是本特性合入时随清单一并引入的新推荐值。
- 新增 scope 时同步在本文件补一行，并与 `docs/specs/<slug>/` 的模块划分对得上。
- 一次提交只涉及一个主要 scope；跨多个 scope 说明变更该拆分。

## stage 前缀

沿用既有阶段编号，放在摘要最前面，便于从提交反查 spec：

| 前缀 | 来源 | 示例 |
|---|---|---|
| `S<x>` | 来源通道聚合等 S 系列任务 | `feat(sources): S4 多来源验收语义——source_match 集合成员 + provider 一致性` |
| `BC-0<x>` | 业务闭环（Business Closure）任务 | `fix(runtime): BC-02 队列模式暂停/取消由 worker 确认，取消优先且可恢复` |
| `RG-0<x>` | Rubric 指导（Rubric Guidance）任务 | `feat(harness): RG-03 rubric 注入消费与动作前建议门` |
| `T-4<x>` / `T-0<x>` | `docs/specs/<slug>/tasks.md` 的任务号 | `docs(spec): T-401 基线、调用图与存量数据盘点` |

规则：

1. 有 spec 任务的改动，标题必须带 stage 前缀，且前缀与 `tasks.md` 的 `## T-4xx — 标题` 一致。
2. 纯规范提交用 `docs(spec)`；纯工作流/agent 文档用 `docs(workflow)` / `docs(agents)`；门脚本用 `feat(scripts)`。
3. 一个提交对应一个可独立解释、可独立回滚的变更。多阶段特性 → 多提交链，并在 `acceptance.md` §1 列出 SHA 链。

## 禁止事项

- **禁止 `git commit --no-verify`** 或任何绕过校验的方式；hook 失败先修因。
- **禁止跳过失败测试**（删用例、加 `skip`/`xfail`、改断言迁就实现）来让提交通过。
- **禁止混合无关变更**：格式化、重命名、依赖升级与功能改动分开提交。
- **禁止提交生成产物与运行数据**：`data/`、`cache/`、`files/`、`outputs/`、`.pytest-tmp/`、`reports/`、
  `__pycache__/`、`*.db`、`frontend/dist/`、`frontend/node_modules/`。提交前看 `git status --porcelain`。
- **禁止提交密钥**：`.env`、真实连接串、API Key 一律不得出现在代码、文档、提交信息、门日志里。
  可用 `python3 scripts/scan_secrets.py --project-root . <路径>` 自查（该脚本目前未接 CI）。
- **禁止改写已推送历史**（`push --force` 到共享分支、`rebase` 已评审提交）。修正用追加提交。
- **禁止把未验证项写成已验证**：提交信息与 spec「实际证据」只写实际跑过的命令与输出。

## 示例

```
docs(agents): 新增 agent 工作流地图与命令表
docs(workflow): 八阶段流程、spec 模板与自查清单
feat(scripts): 新增 workflow_gate 确定性验收门（stdlib only）
fix(runtime): BC-02 队列模式暂停/取消由 worker 确认，取消优先且可恢复
feat(sources): S4 多来源验收语义——source_match 集合成员 + provider 一致性
docs(readme): 补充本地部署与评测门说明
```
