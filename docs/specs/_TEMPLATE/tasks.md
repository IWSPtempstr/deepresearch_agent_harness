# Tasks: <T-0xx 特性标题>

## 执行规则

每阶段：实现 → 正确性测试 → 独立 code review → 修复/复审 → 本地提交；不得用实现本身代替批准、测试或验收。
不自行推送/部署、不自动清库/取消旧 Run；Docker 与真实外部服务使用前询问用户。拟新增的测试路径在实现前不可执行，
命令仅在实现后运行。

通用门禁：`PYTHONPATH=src:. .venv/bin/python -m pytest tests/ -q`；变更文件 Ruff `--select F821,F811,F401`；
`git diff --check`。不得把既有测试数量直接抄作本规范结果。

机器门：`python3 scripts/workflow_gate.py --baseline origin/main --json reports/gate/<slug>/gate.json --evidence-dir reports/gate/<slug>`。
`PASS` 只表示「已执行的检查无失败」，不表示「全部检查都已执行」：`skip` 不进判决、不计入通过计数，一律在该 check 的
`note` 标注并在状态行可见，调用方必须逐条读 `checks[].status`；`warnings` 只解释部分 skip 的原因，不是 skip 清单。

## T-401 — <任务标题>
- 状态：pending
- 前置：none
- 目标：<一句话，可判定>。
- 涉及：`<文件/模块清单>`。
- 动作：<具体改动，按依赖顺序>。
- 验收：<跑什么命令、看什么断言才算过；含通用门禁>。
- 预期证据：<将要产出的日志/测试名/清单>。
- 实际证据：待填写
- 风险：<残留风险与不做的部分>。

<!-- 填写指引（每个任务块都适用，交付前删除本注释）
- 状态取值：pending / in-progress / done / blocked。写 done 之前必须已经跑完验收命令并有真实输出。
- 「实际证据」格式：`实际证据（YYYY-MM-DD，main@<sha>）：` + 全量 pytest 通过/跳过数 + 新增测试文件与用例数 +
  ruff 命令与结果 + `git diff --check` 结果 + 独立 code review 结论（轮次、发现分级、是否全部修复）。
- 以下情况一律不能填 done：测试没跑、跑失败但"稍后修"、只跑了 focused 子集没跑通用门禁、
  review 有 blocker/major 未闭环、证据是"待填写/待补充/TODO/N/A"之类占位。
  workflow_gate 的 spec 项会把"占位 + done"判失败，`--strict-spec` 会把占位的 pending 也判失败。
- 证据里不要写密钥、真实连接串、`.env` 内容。
-->

## T-402 — <任务标题>
- 状态：pending
- 前置：T-401
- 目标：待填写
- 涉及：待填写
- 动作：待填写
- 验收：待填写
- 预期证据：待填写
- 实际证据：待填写
- 风险：待填写

## 进度

| 任务 | 状态 | 提交 | 备注 |
|---|---|---|---|
| T-401 | pending | — | — |
