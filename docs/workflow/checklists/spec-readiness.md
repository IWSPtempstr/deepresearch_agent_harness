# Spec 就绪清单（进入实现前逐条打勾）

规范目录：`docs/specs/<slug>/`。任一未过 → 不得进入开发阶段。

## 1. 基线与可归因性

- [ ] `proposal.md` §1 写了基线 `main@<sha>`，且 `<sha>` 是 `git rev-parse --short origin/main` 的实际输出。
- [ ] 基线质量快照已实测并写入：全量 pytest 的 passed / failed / skipped 数（命令：`PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q`）。
- [ ] 既有失败项已逐条列出（或明确写"无"），并给出根因归类（环境依赖 / 真实缺陷）。
- [ ] lint 基线已记录：`ruff check --select F821,F811,F401 <本分支将改动的 .py>`，并注明仓库无 ruff 配置、这是显式规则子集。
- [ ] `git diff --check` 在开工点干净。

## 2. 范围与不可逆操作

- [ ] `proposal.md` §4 非目标 ≥3 条，覆盖性能优化、效果实验、数据清理、跨特性重构。
- [ ] `proposal.md` §5 兼容与数据门禁：历史 Run / checkpoint / 数据库 / 缓存的处置规则明确；涉及处不写"无"。
- [ ] 所有不可逆操作（删除模块、迁移/改写数据、外部服务写、CI 变更）都有：批准入口 + dry-run 方式 + 回滚步骤。
- [ ] 严格度档位（`spec-as-source` / `spec-anchored` / `spec-first-lite`）已按 `docs/workflow/README.md` §0 判定并记录。

## 3. 任务可验证性

- [ ] 每个 `## T-4xx — 标题` 含全部字段：状态、前置、目标、涉及、动作、验收、预期证据、实际证据、风险。
- [ ] 「验收」是可执行命令或可判定断言，不是"完善逻辑""确保稳定"这类描述。
- [ ] 任务前置无环、顺序可实现；拟新增测试路径已标注"实现后才可执行"。
- [ ] 初始状态全部 `pending`，「实际证据」保留占位（`待填写`）而非编造内容。
- [ ] `acceptance.md` §2 矩阵覆盖 `proposal.md` §6 的每个 Gx，结果列允许 `NOT VERIFIED`。

## 4. 机器门可过性

- [ ] `python3 scripts/workflow_gate.py --baseline origin/main --json <path>` 能跑到末行 `VERDICT:`（开工前 spec 项应因占位而 BLOCK 或 skip，属预期）。
- [ ] 已确认 `--all` 不作为本特性门禁口径（历史欠债见 `docs/workflow/README.md` §11）。
- [ ] 无新增依赖需求；若确需新增，走 `requirements-ci.txt` 变更并在 proposal 说明。

## 5. 一致性

- [ ] 与既有 `docs/specs/*/` 的关系写明（替代/补充/无冲突），未原地改写任何历史 spec 的已完成结论。
- [ ] 术语与代码一致（模块名、类名、端点路径按当前代码，不凭印象）。
- [ ] 无密钥、无真实连接串、无 `.env` 内容。

**不能填 done 的信号**：基线快照缺失、验收命令跑不通、不可逆操作无批准、历史 spec 结论被改写。
