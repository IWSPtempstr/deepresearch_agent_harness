# 自查清单（提 PR 前，作者本人执行）

先跑命令再看清单，每条给出证据（命令 + 输出片段），不要凭印象打勾。

## 1. 差异范围

- [ ] `git diff --stat origin/main...HEAD` 只包含本任务的文件；无夹带的格式化、重命名、无关模块。
- [ ] `git log --oneline origin/main..HEAD` 每提交对应 spec 的一个任务，标题符合 `commit-convention.md`。
- [ ] `git status --porcelain` 干净；无 `data/`、`cache/`、`files/`、`outputs/`、`.pytest-tmp/`、`reports/`、`__pycache__/`、`*.db` 被跟踪。
- [ ] 未修改 `.github/workflows/ci.yml`、`requirements*.txt`、`pytest.ini`（若本次确实需要，proposal 已声明并单独提交）。

## 2. 边界条件与失败路径

- [ ] 空输入 / 超长输入 / 未知枚举值 / 并发竞争 / 超时与取消 / 依赖服务不可用，逐条有测试或明确记录"未覆盖 + 原因"。
- [ ] 失败路径不静默降级：异常被记录且状态可判定（不出现"吞异常后返回成功"）。
- [ ] 新增分支的默认值在旧数据上不会改变历史行为（读一条真实历史 Run/checkpoint 验证，或写测试模拟）。

## 3. 性能与成本

- [ ] 新代码路径的复杂度评估（循环内重扫、O(N²)、重复序列化）；有阈值时写明阈值来源。
- [ ] 外部调用/计费计数语义未被无意改变（重复计费、漏计要显式声明方向）。
- [ ] 无新增无界队列/缓存；有界处给出上限与淘汰策略。

## 4. 密钥与安全

- [ ] `python3 scripts/scan_secrets.py --project-root . <变更路径>` 退出 0（该脚本目前未接 CI，属自查）。
- [ ] 代码、日志、spec、PR 描述、提交信息中无 `.env` 内容、真实 Key、真实连接串。
- [ ] 外部文本（搜索结果、用户输入、模型输出）只进数据段，不参与权限决策或拼接为指令。
- [ ] 打印/落盘的诊断信息不含敏感正文；测试用假值且标注 fabricated。

## 5. 文档同步

- [ ] `docs/specs/<slug>/tasks.md` 每任务「实际证据」已回填真实输出（日期 + 基线数 + 新增测试数 + ruff + `git diff --check` + 独立 review 结论）。
- [ ] `docs/specs/<slug>/acceptance.md` 矩阵结果与证据列一致；未验证项写 `NOT VERIFIED`。
- [ ] 行为/入口/配置变化已同步 `README.md`、`docs/RUN-FLOWS.md`、`.env.example`（无涉则说明）。
- [ ] 影响 agent 操作的命令或边界变化已同步根 `AGENTS.md`。
- [ ] `docs/workflow/README.md` §11 历史欠债清单仍然准确（新增欠债要补录，不得删条目掩盖）。

## 6. 历史结论保护（landmine）

- [ ] 未修改任何历史 Run / checkpoint / 已发布报告数据。
- [ ] 未改写既有 `docs/specs/<feature>/` 的已完成结论；需要替代时新开 spec 目录并写明替代关系。
- [ ] 未删除或弱化既有测试来迁就实现。

## 7. 门与验证

- [ ] 三层验证按序跑过：focused → 相关 gate → 全量（见 `docs/workflow/README.md` §5），命令与末行统计已记录。
- [ ] `python3 scripts/workflow_gate.py --baseline origin/main --json <path>` 末行 `VERDICT: PASS`，且已逐条读 `checks[].status`：
      `PASS` 只表示「已执行的检查无失败」，不表示「全部检查都已执行」；应跑而被跳过的项按证据缺失处理，已在 PR 描述声明。
- [ ] `git diff --check` 干净；变更 `.py` 的 `ruff check --select F821,F811,F401` 无新增命中。
- [ ] 无 `--no-verify`、无被跳过的失败测试。

## 8. 独立 review

- [ ] 由不同 agent / 不同会话完成，输入为 diff + spec 路径 + 基线 sha（不给自查结论）。
- [ ] blocker / major 全部闭环并复审确认；minor 有修复或明确不修理由。
- [ ] review 轮次与发现分级已写进对应任务「实际证据」。

**任一未过 → 不开 PR。** 无法完成的项目（环境限制）必须在 PR 描述「未验证项」里显式声明。
