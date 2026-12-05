#!/usr/bin/env python
"""工作流验收门（workflow gate）：把"这一轮改动是否真的做完"变成确定性、可 CI 化的检查。

只依赖标准库，不联网、不启动 LLM/Neo4j/后端服务，因此本地、执行 worker 会话与 CI 可用
同一口径复现。五项检查各自独立给出 pass/fail/skip，末尾汇总，并以退出码表达结论：
0=PASS、1=BLOCK、2=ERROR（用法/环境错误）。`skip` 不进判决、不计入通过计数，一律在该 check 的
`note` 标注并在状态行可见，调用方必须逐条读 `checks[].status`；`warnings` 只解释部分 skip 的原因，
不是 skip 清单。

  1. whitespace —— `git diff --check`（基线区间 / 工作区 / 暂存区）的空白错误与冲突标记；
  2. ruff —— 变更 Python 文件的 F821/F811/F401。仓库全树有历史命中，故只判**变更文件**；
     ruff 不存在时明确记 `skip` 并计入警告，绝不静默通过；
  3. secrets —— 变更文件与暂存内容是否含 `.env` 里的真实密钥值。复用
     `scripts/scan_secrets.py` 的 `configured_secrets` 逻辑，任何情况下都不打印密钥值本身；
  4. spec —— 变更涉及的 `docs/specs/<feature>/` 四件套齐全，且 `tasks.md` 每个任务块
     （`## T-4xx — 标题` / `### T-0xx — 标题` 等等价形态）含非空"实际证据"字段；
     任务标 `done` 而"实际证据"仍是模板占位 → 失败。`_` 前缀目录（如 `_TEMPLATE`）按模板处理；
  5. pytest —— 可选，`--pytest <目标>` 原样运行并沿用其退出码（可重复传入）。

本门**不做**回归归因（不输出基线通过/失败数、不判定是否新引入失败），也不冻结基线质量快照：
基线状态由开发写进 `docs/specs/<slug>/proposal.md`（基线 `main@<sha>`）与 `tasks.md`
（每个任务的"实际证据"），`spec` 项只校验这些字段是否还留着模板占位。验收矩阵按特性分文件
留在 `docs/specs/<slug>/acceptance.md`，本门不生成统一矩阵。

输出约定：人类可读摘要打到 stdout，末行固定为机器可判的 `VERDICT: PASS|BLOCK|ERROR`
（错误路径同样输出该行并写 JSON）；机器可读结果只写 `--json` 指定的文件，不混进 stdout。
默认不往工作区写任何产物；如需把每项检查的原始输出留成证据文件（评审侧要按路径复核），
显式传 `--evidence-dir <目录>`（建议 `reports/gate/<slug>/`，该路径未列入 .gitignore，
用完自行清理或加入忽略列表）。失败项的 stdout 行固定带四要素：check id、失败原因、
证据文件路径、被检文件。

"实际证据"占位判定是启发式：去掉 markdown 强调符后长度 < 4 视为空；命中占位词
（待填写/待补充/待补/占位/TODO/FIXME/`{{`/`<填写`/N/A/暂无）且长度 <= 40 视为模板未替换。
真实证据通常包含命令输出与计数，不会被误判；如需更严可加 `--strict-spec`。

用法：
    python scripts/workflow_gate.py                       # 相对 origin/main 的本分支变更
    python scripts/workflow_gate.py --baseline HEAD~3     # 指定基线引用
    python scripts/workflow_gate.py --staged              # 只查暂存区（pre-commit 场景）
    python scripts/workflow_gate.py --all --json gate.json
    python scripts/workflow_gate.py --pytest tests/harness/test_coreact_brief_flow.py

`--all` 的语义是「扫全仓」而不是「加严门禁」：它会把历史欠债（无 ruff 配置时的树级命中、
早期 spec 目录未回填的"实际证据"）一起判失败，只适合一次性摸底。作为提交/PR 门禁请用
`--baseline <目标分支>`（默认 `origin/main`），其作用域只覆盖本分支变更。

`verdict` 的口径：`PASS` 只表示「已执行的检查无失败」，**不表示「全部检查都已执行」**。
`skip`（ruff 不可用、无 `.env`、未传 `--pytest` 等）不进判决、不计入通过计数，一律在该
check 的 `note` 标注并在状态行可见，调用方必须逐条读 `checks[].status`，不得只看末行
`VERDICT:`；应跑而被跳过的项按证据缺失处理。`warnings` 只解释部分 skip 的原因，不是 skip 清单。

退出码：0=通过，1=存在失败项，2=用法/环境错误（基线不可解析、仓库不是 git 工作区等）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

TOOL_NAME = "workflow_gate"
TOOL_VERSION = 1
RUFF_RULES = "F821,F811,F401"
CHECK_IDS = ("whitespace", "ruff", "secrets", "spec", "pytest")
SPEC_REQUIRED_FILES = ("proposal.md", "design.md", "tasks.md", "acceptance.md")
PLACEHOLDER_TOKENS = ("待填写", "待补充", "待补", "占位", "TODO", "FIXME", "{{", "<填写", "N/A", "暂无")
DONE_STATES = ("done", "完成", "closed", "已交付", "passed")
ALL_MODE_NOTE = ("PR 门禁口径为 --baseline <目标分支>；--all 是全仓摸底模式，"
                 "会一并命中历史欠债，不接 CI")
ALL_MODE_NOTE_CHECKS = ("ruff", "spec")
SKIP_NOTE = ("PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」——"
             "本项未执行，须由调用方按证据缺失处理")

HEADING = re.compile(r"^(#{1,6})[ \t]")
TASK_HEADING = re.compile(r"^(#{2,6})[ \t]+([A-Z]{1,4}-\d{2,3})(?:[ \t]*[—–·-][ \t]*[^ \t].*)?[ \t]*$")
FIELD_LINE = re.compile(r"^[-*][ \t]+([^：:]+)[：:](.*)$")
DIAGNOSTIC_LINE = re.compile(r"^[^\s:]+:\d+:\d+: [FEW]\d+")


def git(repo: Path, *args: str) -> tuple[int, str, str, str]:
    """执行 git 命令，返回 (退出码, stdout, stderr, 实际命令字符串)。"""
    argv = ["git", *args]
    proc = subprocess.run(argv, cwd=str(repo), capture_output=True, text=True, errors="replace")
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip(), shlex.join(argv)


def git_show_staged(repo: Path, rel: str) -> bytes | None:
    proc = subprocess.run(["git", "show", f":{rel}"], cwd=str(repo), capture_output=True)
    return proc.stdout if proc.returncode == 0 else None


def split_lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def make_check(check_id: str, status: str, evidence: str = "", details: list[str] | None = None, note: str = "") -> dict:
    return {
        "id": check_id,
        "status": status,
        "evidence": evidence,
        "details": list(details or []),
        "note": note,
    }


class Evidence:
    """可选证据写入器：仅当传入 --evidence-dir 时把原始输出落盘，否则不产生任何文件。"""

    MISSING = "未落盘（传 --evidence-dir 生成）"

    def __init__(self, directory: str | None, repo: Path) -> None:
        self.dir = Path(directory).expanduser() if directory else None
        self.repo = repo

    def write(self, check_id: str, commands: list[str], body: str) -> str:
        if self.dir is None:
            return ""
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            path = self.dir / f"{check_id}.log"
            chunks = [f"# workflow_gate evidence · check={check_id}"]
            chunks += [f"$ {command}" for command in commands if command]
            chunks.append(body.rstrip() or "(无原始输出)")
            path.write_text("\n".join(chunks) + "\n", encoding="utf-8")
        except OSError:
            return ""
        resolved = path.resolve()
        try:
            return resolved.relative_to(self.repo).as_posix()
        except ValueError:
            return resolved.as_posix()

    @staticmethod
    def detail(check_id: str, reason: str, evidence_file: str, target: str = "") -> str:
        """失败行的四要素：check id + 原因 + 证据文件路径 + 被检文件。"""
        line = f"[{check_id}] 原因：{reason} · 证据文件：{evidence_file or Evidence.MISSING}"
        return f"{line} · 被检文件：{target}" if target else line


def resolve_head_sha(repo: Path) -> str:
    code, out, _, _ = git(repo, "rev-parse", "HEAD")
    return out if code == 0 else ""


def resolve_baseline_sha(repo: Path, baseline_ref: str) -> str:
    code, out, _, _ = git(repo, "merge-base", baseline_ref, "HEAD")
    if code == 0 and out:
        return out
    code, out, _, _ = git(repo, "rev-parse", baseline_ref)
    return out if code == 0 else ""


def collect_scope(repo: Path, args: argparse.Namespace) -> tuple[dict, list[str]]:
    """返回（范围元信息, 归一化的变更文件相对路径列表）。"""
    meta = {"mode": "baseline", "baseline_ref": args.baseline, "baseline_sha": "", "head_sha": resolve_head_sha(repo)}
    files: list[str] = []

    if args.all:
        meta["mode"] = "all"
        meta["baseline_sha"] = resolve_baseline_sha(repo, args.baseline)
        for sub in (["ls-files"], ["ls-files", "--others", "--exclude-standard"]):
            code, out, err, _ = git(repo, *sub)
            if code != 0:
                raise RuntimeError(f"git {shlex.join(sub)} 失败: {err}")
            files.extend(split_lines(out))
    elif args.staged:
        meta["mode"] = "staged"
        meta["baseline_sha"] = resolve_baseline_sha(repo, args.baseline)
        code, out, err, _ = git(repo, "diff", "--cached", "--name-only")
        if code != 0:
            raise RuntimeError(f"git diff --cached --name-only 失败: {err}")
        files.extend(split_lines(out))
    else:
        code, merge_base, err, _ = git(repo, "merge-base", args.baseline, "HEAD")
        if code != 0 or not merge_base:
            raise RuntimeError(f"无法解析基线 {args.baseline}: {err or '空 merge-base'}")
        meta["baseline_sha"] = merge_base
        for sub in (
            ["diff", "--name-only", f"{merge_base}..HEAD"],
            ["diff", "--name-only"],
            ["diff", "--cached", "--name-only"],
            ["ls-files", "--others", "--exclude-standard"],
        ):
            code, out, _, _ = git(repo, *sub)
            if code == 0:
                files.extend(split_lines(out))

    normalized = {Path(item.replace("\\", "/")).as_posix() for item in files if item.strip()}
    return meta, sorted(normalized)


def check_whitespace(repo: Path, meta: dict, files: list[str], ev: Evidence) -> dict:
    if meta["mode"] == "all":
        invocations = [["diff", "--check"], ["diff", "--cached", "--check"]]
    elif meta["mode"] == "staged":
        invocations = [["diff", "--cached", "--check"]]
    else:
        base = meta["baseline_sha"]
        invocations = [["diff", "--check", f"{base}..HEAD"], ["diff", "--check"], ["diff", "--cached", "--check"]]

    commands: list[str] = []
    raw: list[str] = []
    reasons: list[tuple[str, str]] = []
    for sub in invocations:
        code, out, _, cmd = git(repo, *sub)
        commands.append(cmd)
        raw.append(f"$ {cmd}\n退出码 {code}\n{out or '(无输出)'}")
        if code not in (0, 1, 2):
            reasons.append((f"{cmd} 非预期退出码 {code}", ""))
        elif out:
            first = split_lines(out)
            reasons.append((f"{cmd} -> " + " | ".join(first[:3]), first[0].split(":", 1)[0] if first else ""))

    evidence_file = ev.write("whitespace", commands, "\n\n".join(raw))
    items = [Evidence.detail("whitespace", reason, evidence_file, target) for reason, target in reasons]
    note = f"共执行 {len(commands)} 次空白检查，命中 {len(items)} 处" if items else (
        f"共执行 {len(commands)} 次空白检查，均干净（变更 {len(files)} 个文件）"
    )
    return make_check("whitespace", "fail" if items else "pass", " ; ".join(commands), items[:20], note)


def resolve_ruff(repo: Path, explicit: str | None) -> tuple[list[str] | None, str, str]:
    """返回 (可执行前缀, 版本或原因说明, 实际探测命令)。"""
    if explicit:
        if Path(explicit).exists():
            probe = subprocess.run([explicit, "--version"], cwd=str(repo), capture_output=True, text=True)
            if probe.returncode == 0:
                return [explicit], probe.stdout.strip(), shlex.join([explicit, "--version"])
            return None, f"指定的 ruff 不可用: {explicit}", shlex.join([explicit, "--version"])
        found = shutil.which(explicit)
        if found:
            probe = subprocess.run([found, "--version"], cwd=str(repo), capture_output=True, text=True)
            if probe.returncode == 0:
                return [found], probe.stdout.strip(), shlex.join([found, "--version"])
        return None, f"指定的 ruff 不存在: {explicit}", shlex.join([explicit, "--version"])

    attempts: list[str] = []
    venv_ruff = repo / ".venv" / "bin" / "ruff"
    candidates = [str(venv_ruff)] if venv_ruff.exists() else []
    found = shutil.which("ruff")
    if found:
        candidates.append(found)
    candidates.append(f"{sys.executable} -m ruff")
    for candidate in candidates:
        argv = candidate.split()
        cmd = shlex.join([*argv, "--version"])
        attempts.append(cmd)
        probe = subprocess.run([*argv, "--version"], cwd=str(repo), capture_output=True, text=True)
        if probe.returncode == 0:
            return argv, probe.stdout.strip(), cmd
    return None, "未找到 ruff（.venv/bin/ruff、PATH、python -m ruff 均不可用）", " ; ".join(attempts)


def check_ruff(repo: Path, files: list[str], ruff_bin: str | None, ev: Evidence) -> tuple[dict, list[str]]:
    warnings: list[str] = []
    targets = [item for item in files if item.endswith(".py") and (repo / item).is_file()]
    if not targets:
        return make_check("ruff", "skip", note="变更中无 Python 文件（含 --all 下无 .py 的情形）"), warnings

    argv, note, probe_cmd = resolve_ruff(repo, ruff_bin)
    if argv is None:
        warnings.append(f"ruff 检查未执行（{note}）——skip 不计入通过，需人工补跑 "
                        f"`ruff check --select {RUFF_RULES} <变更文件>`")
        return make_check("ruff", "skip", probe_cmd, [note], "探测 ruff 可用性"), warnings

    cmd_argv = [*argv, "check", "--select", RUFF_RULES, "--output-format", "concise", *targets]
    proc = subprocess.run(cmd_argv, cwd=str(repo), capture_output=True, text=True, errors="replace")
    evidence = shlex.join(cmd_argv)
    lines = split_lines(proc.stdout + "\n" + proc.stderr)
    items = [line for line in lines if DIAGNOSTIC_LINE.match(line)]
    if not items and proc.returncode not in (0, 1):
        items = [f"ruff 非预期退出码 {proc.returncode}: {lines[0] if lines else '无输出'}"]
    evidence_file = ev.write("ruff", [evidence], f"退出码 {proc.returncode}\n" + "\n".join(lines))
    items = [Evidence.detail("ruff", line, evidence_file, line.split(":", 1)[0]) for line in items]
    if items:
        note = f"{len(targets)} 个变更 Python 文件 · {RUFF_RULES} 命中 {len(items)} 处"
    else:
        note = f"{len(targets)} 个变更 Python 文件 · {RUFF_RULES} 无命中（ruff: {note}）"
    return make_check("ruff", "fail" if items else "pass", evidence, items[:20], note), warnings


def load_scan_secrets(repo: Path):
    path = repo / "scripts" / "scan_secrets.py"
    if not path.is_file():
        return None, "scripts/scan_secrets.py 不存在"
    try:
        spec = spec_from_file_location("workflow_gate_scan_secrets", path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        return module, ""
    except Exception as exc:  # pragma: no cover - 依赖异常路径
        return None, f"导入 scripts/scan_secrets.py 失败: {exc}"


def check_secrets(repo: Path, files: list[str], env_file: str | None, meta: dict, ev: Evidence) -> tuple[dict, list[str]]:
    warnings: list[str] = []
    reasons: list[tuple[str, str]] = []
    commands: list[str] = []
    env_path = Path(env_file).resolve() if env_file else repo / ".env"
    module, import_error = load_scan_secrets(repo)
    if module is None:
        warnings.append(f"secrets 检查未执行（{import_error}）——skip 不计入通过")
        return make_check("secrets", "skip", note=import_error), warnings

    for rel in files:
        name = Path(rel).name
        if (name == ".env" or name.startswith(".env.")) and name != ".env.example":
            reasons.append((f"变更集中包含环境文件 `{rel}`（密钥载体，不得入库）", rel))

    def finish(status: str, note: str, evidence: str = "") -> tuple[dict, list[str]]:
        evidence_file = ev.write("secrets", commands, f"env 文件：{env_path}\n受检文件 {len(files)} 个\n" + "\n".join(reason for reason, _ in reasons))
        items = [Evidence.detail("secrets", reason, evidence_file, target) for reason, target in reasons]
        return make_check("secrets", status, evidence, items[:20], note), warnings

    if not files:
        return finish("skip", "变更集为空，无需扫描")

    secrets = module.configured_secrets(env_path) if env_path.is_file() else set()
    if not secrets:
        warnings.append(
            f"未取到已配置密钥值（{env_path.name} 不存在或无长度>=8 的受检变量）——"
            "仅执行环境文件路径检查与 scan_secrets 目标扫描，值比对未生效"
        )
        cmd_argv = [sys.executable, "scripts/scan_secrets.py", "--project-root", str(repo), *files]
        cross_cmd = shlex.join(cmd_argv)
        if env_path.parent == repo:
            proc = subprocess.run(cmd_argv, cwd=str(repo), capture_output=True, text=True, errors="replace")
            commands.append(f"{cross_cmd}  # 退出码 {proc.returncode}")
        return finish(
            "fail" if reasons else "skip",
            f"无可用 `.env` 密钥值（{env_path}），值比对未生效",
            cross_cmd if env_path.parent == repo else "",
        )

    # 进程内比对：工作区内容 + 暂存区内容（值一律不打印）
    scan_root = env_path.parent
    staged_commands: list[str] = []
    for rel in files:
        if Path(rel).name == ".env.example":
            continue
        blobs: list[tuple[str, bytes]] = []
        on_disk = scan_root / rel
        if on_disk.is_file():
            try:
                blobs.append(("工作区", on_disk.read_bytes()))
            except OSError:
                pass
        if meta["mode"] in ("baseline", "staged"):
            staged = git_show_staged(repo, rel)
            if staged is not None:
                command = f"git show :{rel}"
                staged_commands.append(command)
                if len(commands) < 8:
                    commands.append(command)
                blobs.append(("暂存区", staged))
        hit = next((value for _, blob in blobs for value in secrets if value.encode("utf-8") in blob), None)
        if hit is not None:
            origins = "、".join(origin for origin, blob in blobs if hit.encode("utf-8") in blob)
            reasons.append((f"`{rel}`（{origins}）含已配置密钥值（值不打印）", rel))

    # 复用 CI 门本身作为交叉验证命令（仅当 --env-file 就是仓库根 .env 时口径一致）
    evidence = ""
    if env_path.parent == repo:
        cmd_argv = [sys.executable, "scripts/scan_secrets.py", "--project-root", ".", *files]
        proc = subprocess.run(cmd_argv, cwd=str(repo), capture_output=True, text=True, errors="replace")
        evidence = shlex.join(cmd_argv)
        commands.append(f"{evidence}  # 退出码 {proc.returncode}")
        for line in split_lines(proc.stdout + "\n" + proc.stderr):
            if line.startswith("Secret scan failed in:"):
                for hit in line.split(":", 1)[1].split(","):
                    name = hit.strip()
                    if name and not any(name == target for _, target in reasons):
                        reasons.append((f"`{name}` 被 scripts/scan_secrets.py 判定含密钥值（值不打印）", name))

    note = f"{len(secrets)} 个已配置密钥值 · 比对 {len(files)} 个变更文件"
    if staged_commands:
        note += f"（含 {len(staged_commands)} 个暂存内容，读取命令示例 {staged_commands[0]}）"
    if not evidence:
        note += "；--env-file 不在仓库根，未调用 scan_secrets 子进程，仅进程内比对"
    return finish("fail" if reasons else "pass", note, evidence)


def parse_task_blocks(text: str) -> list[dict]:
    lines = text.splitlines()
    headings = []
    for index, line in enumerate(lines):
        match = HEADING.match(line)
        if match:
            headings.append((index, len(match.group(1))))
    blocks = []
    for index, line in enumerate(lines):
        match = TASK_HEADING.match(line)
        if not match:
            continue
        level = len(match.group(1))
        end = len(lines)
        for other_index, other_level in headings:
            if other_index > index and other_level <= level:
                end = other_index
                break
        blocks.append({"id": match.group(2), "heading": line.strip(), "lines": lines[index + 1:end]})
    return blocks


def extract_field(block_lines: list[str], name: str) -> str | None:
    for index, raw in enumerate(block_lines):
        match = FIELD_LINE.match(raw.strip())
        if not match:
            continue
        label = match.group(1).strip().strip("*_ ").replace("（", "(")
        if not label.startswith(name):
            continue
        value = match.group(2).strip()
        cursor = index + 1
        while cursor < len(block_lines):
            following = block_lines[cursor].strip()
            if not following or following.startswith("#") or FIELD_LINE.match(following):
                break
            value = f"{value} {following}".strip()
            cursor += 1
        return value
    return None


def is_placeholder(value: str | None) -> bool:
    text = re.sub(r"[`*_>#]", "", value or "").strip()
    if len(text) < 4:
        return True
    lowered = text.lower()
    return len(text) <= 40 and any(token.lower() in lowered for token in PLACEHOLDER_TOKENS)


def spec_scope_commands(meta: dict) -> list[list[str]]:
    if meta["mode"] == "all":
        return [["ls-files", "--", "docs/specs"]]
    if meta["mode"] == "staged":
        return [["diff", "--cached", "--name-only", "--", "docs/specs"]]
    base = meta["baseline_sha"]
    return [
        ["diff", "--name-only", f"{base}..HEAD", "--", "docs/specs"],
        ["diff", "--name-only", "--", "docs/specs"],
        ["diff", "--cached", "--name-only", "--", "docs/specs"],
        ["ls-files", "--others", "--exclude-standard", "--", "docs/specs"],
    ]


def check_spec(repo: Path, files: list[str], strict: bool, meta: dict, ev: Evidence) -> tuple[dict, list[str]]:
    commands: list[str] = []
    touched: set[str] = set()
    for sub in spec_scope_commands(meta):
        code, out, _, cmd = git(repo, *sub)
        commands.append(cmd)
        if code != 0:
            continue
        for rel in split_lines(out):
            parts = Path(rel).parts
            if len(parts) >= 3 and parts[0] == "docs" and parts[1] == "specs":
                touched.add(parts[2])
    # --all 之外，工作区里未跟踪但已写入的规范目录同样要查（变更清单已含 untracked）
    for rel in files:
        parts = Path(rel).parts
        if len(parts) >= 3 and parts[0] == "docs" and parts[1] == "specs":
            touched.add(parts[2])
    features = sorted(name for name in touched if not name.startswith("_"))

    warnings: list[str] = []
    if not features:
        note = "变更未涉及 docs/specs/<feature>/（`_` 前缀目录按模板处理，不计入）"
        return make_check("spec", "skip", " ; ".join(commands), [], note), warnings

    reasons: list[tuple[str, str]] = []
    task_count = 0
    for feature in features:
        spec_dir = repo / "docs" / "specs" / feature
        ref = f"docs/specs/{feature}"
        if not spec_dir.is_dir():
            reasons.append((f"{ref}：目录不存在（已删除？四件套须整体处置）", ref))
            continue
        missing = [name for name in SPEC_REQUIRED_FILES if not (spec_dir / name).is_file()]
        if missing:
            reasons.append((f"{ref}：缺少 {'、'.join(missing)}", f"{ref}/{missing[0]}"))
        tasks_path = spec_dir / "tasks.md"
        if not tasks_path.is_file():
            continue
        try:
            text = tasks_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            reasons.append((f"{ref}/tasks.md：读取失败 {exc}", f"{ref}/tasks.md"))
            continue
        for block in parse_task_blocks(text):
            prefix = f"{ref}/tasks.md {block['heading']}"
            target = f"{ref}/tasks.md"
            task_count += 1
            evidence = extract_field(block["lines"], "实际证据")
            status_raw = (extract_field(block["lines"], "状态") or "").strip().strip("`*_ ").lower()
            if evidence is None:
                reasons.append((f"{prefix}：缺少“实际证据”字段", target))
                continue
            if is_placeholder(evidence):
                if status_raw.startswith(DONE_STATES):
                    reasons.append((f"{prefix}：状态为 done 但“实际证据”仍为空/模板占位", target))
                elif strict:
                    reasons.append((f"{prefix}：--strict-spec 下“实际证据”仍为空/模板占位", target))
            if not status_raw:
                reasons.append((f"{prefix}：缺少“状态”字段", target))

    body = [f"受检规范目录：{', '.join(features) or '(无)'}", f"解析任务块：{task_count} 个", ""]
    body += [f"$ {command}" for command in commands]
    body += [f"{reason}（{target}）" for reason, target in reasons] or ["(无命中)"]
    evidence_file = ev.write("spec", commands, "\n".join(body))
    items = [Evidence.detail("spec", reason, evidence_file, target) for reason, target in reasons]
    note = f"{len(features)} 个规范目录（{', '.join(features)}）· 解析 {task_count} 个任务块 · 命中 {len(items)} 处"
    status = "fail" if items else "pass"
    return make_check("spec", status, " ; ".join(commands), items[:20], note), warnings


def check_pytest(repo: Path, targets: list[str], ev: Evidence) -> dict:
    if not targets:
        note = "未指定 --pytest 目标（全量回归仍由 CI/人工门禁执行）"
        return make_check("pytest", "skip", note=note)

    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"src:.{os.pathsep}{existing}" if existing else "src:."
    commands: list[str] = []
    reasons: list[tuple[str, str]] = []
    raw: list[str] = []
    failed = 0
    for target in targets:
        cmd_argv = [sys.executable, "-m", "pytest", target, "-q"]
        cmd = shlex.join(cmd_argv)
        commands.append(cmd)
        proc = subprocess.run(cmd_argv, cwd=str(repo), capture_output=True, text=True, errors="replace", env=env)
        lines = split_lines(proc.stdout + "\n" + proc.stderr)
        tail = lines[-6:]
        raw.append(f"$ {cmd}\n退出码 {proc.returncode}\n" + "\n".join(lines))
        if proc.returncode != 0:
            failed += 1
            reasons.append((f"{cmd} 退出码 {proc.returncode}：" + " | ".join(tail), target))
    note = f"{len(targets)} 个 pytest 目标，失败 {failed} 个"
    evidence_file = ev.write("pytest", commands, "\n\n".join(raw))
    items = [Evidence.detail("pytest", reason, evidence_file, target) for reason, target in reasons]
    return make_check("pytest", "fail" if failed else "pass", " ; ".join(commands), items, note)


def build_parser(parser_class: type[argparse.ArgumentParser] = argparse.ArgumentParser) -> argparse.ArgumentParser:
    parser = parser_class(
        prog="workflow_gate.py",
        description="工作流验收门：空白/ruff/secrets/spec 完整性/可选 pytest 的确定性检查。"
        " PASS 只表示「已执行的检查无失败」，不表示「全部检查都已执行」："
        "`skip` 不进判决、不计入通过计数，一律在该 check 的 `note` 标注并在状态行可见，"
        "调用方必须逐条读 `checks[].status`；`warnings` 只解释部分 skip 的原因，不是 skip 清单。"
        "应跑而被跳过的项按证据缺失处理。"
        " PR 门禁口径为 --baseline <目标分支>；--all 是全仓摸底，会命中历史欠债，不接 CI。",
    )
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--baseline", default="origin/main", help="基线引用（默认 origin/main）")
    scope.add_argument("--staged", action="store_true", help="只检查暂存区")
    scope.add_argument("--all", action="store_true", help="检查全仓受版本控制 + 未跟踪文件（全仓摸底模式；PR 门禁口径为 --baseline <目标分支>，本模式不接 CI）")
    parser.add_argument("--repo", default=None, help="仓库根目录（默认脚本上级目录）")
    parser.add_argument("--pytest", action="append", default=[], metavar="目标", help="追加一个 pytest 目标（可重复）")
    parser.add_argument("--strict-spec", action="store_true", help="pending 任务的占位证据也判失败")
    parser.add_argument("--ruff", default=None, help="ruff 可执行文件路径")
    parser.add_argument("--env-file", default=None, help="密钥来源 .env 路径（默认仓库根 .env）")
    parser.add_argument("--json", dest="json_path", default=None, help="写出机器可读结果到此路径")
    parser.add_argument(
        "--evidence-dir",
        default=None,
        metavar="目录",
        help="把每项检查的原始输出落盘到该目录（建议 reports/gate/<slug>/），默认不写任何文件",
    )
    return parser


def error_payload(message: str, args: argparse.Namespace, repo: Path) -> dict:
    checks = [make_check(check_id, "skip", note=f"门未执行：{message}") for check_id in CHECK_IDS]
    return {
        "tool": TOOL_NAME,
        "version": TOOL_VERSION,
        "baseline_ref": getattr(args, "baseline", "origin/main"),
        "baseline_sha": "",
        "head_sha": resolve_head_sha(repo),
        "verdict": "ERROR",
        "exit_code": 2,
        "checks": checks,
        "warnings": [message],
    }


def write_json(path: str, payload: dict) -> str:
    out = Path(path)
    if str(out.parent) not in ("", "."):
        out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out.as_posix()


def default_args() -> argparse.Namespace:
    return argparse.Namespace(baseline="origin/main", json_path=None, repo=None)


def probe_argv(argv: list[str]) -> argparse.Namespace:
    """用法错误时不重新走 argparse（互斥组会递归调用 error），只扫需要的三个键。"""
    args = default_args()

    def value_at(index: int) -> str | None:
        if index < len(argv):
            return argv[index]
        return None

    for index, token in enumerate(argv):
        if token.startswith("--json="):
            args.json_path = token.split("=", 1)[1]
        elif token == "--json":
            args.json_path = value_at(index + 1)
        elif token.startswith("--json ") and len(token) > 7:
            args.json_path = token[7:]
        elif token.startswith("--repo="):
            args.repo = token.split("=", 1)[1]
        elif token == "--repo":
            args.repo = value_at(index + 1)
        elif token.startswith("--baseline="):
            args.baseline = token.split("=", 1)[1]
        elif token == "--baseline":
            args.baseline = value_at(index + 1) or args.baseline
    return args


class GateArgumentParser(argparse.ArgumentParser):
    """用法错误也必须满足输出契约：写 verdict=ERROR 的 JSON 并打印 `VERDICT: ERROR`。

    原生 ArgumentParser.error 直接 SystemExit(2)，会让评审侧拿不到 JSON。这里在打印用法
    后，从本次 argv 里扫出 `--json` / `--repo` / `--baseline`，再落 ERROR 载荷。
    """

    def error(self, message: str) -> None:
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        args = probe_argv(getattr(self, "gate_argv", sys.argv[1:]))
        repo = Path(args.repo).resolve() if getattr(args, "repo", None) else Path(__file__).resolve().parents[1]
        payload = error_payload(f"参数错误：{message}", args, repo)
        if getattr(args, "json_path", None):
            try:
                write_json(args.json_path, payload)
                print(f"JSON 结果已写入 {args.json_path}")
            except OSError as exc:
                print(f"错误：JSON 写入失败 {exc}", file=sys.stderr)
        print("VERDICT: ERROR")
        raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser(GateArgumentParser)
    parser.gate_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(argv)
    repo = Path(args.repo).resolve() if args.repo else Path(__file__).resolve().parents[1]

    def fail_open(message: str) -> int:
        print(f"错误：{message}", file=sys.stderr)
        if args.json_path:
            payload = error_payload(message, args, repo)
            print(f"JSON 结果已写入 {write_json(args.json_path, payload)}")
        print("VERDICT: ERROR")
        return 2

    if not repo.is_dir():
        return fail_open(f"{repo} 不存在")
    code, _, _, _ = git(repo, "rev-parse", "--is-inside-work-tree")
    if code != 0:
        return fail_open(f"{repo} 不是 git 工作区")

    try:
        meta, files = collect_scope(repo, args)
    except RuntimeError as exc:
        return fail_open(str(exc))
    if meta["mode"] == "baseline" and not meta["baseline_sha"]:
        return fail_open(f"无法解析基线 {args.baseline}（merge-base 与 rev-parse 均失败）")

    checks: list[dict] = []
    warnings: list[str] = []
    ev = Evidence(args.evidence_dir, repo)
    checks.append(check_whitespace(repo, meta, files, ev))
    ruff_check, ruff_warnings = check_ruff(repo, files, args.ruff, ev)
    checks.append(ruff_check)
    warnings.extend(ruff_warnings)
    secret_check, secret_warnings = check_secrets(repo, files, args.env_file, meta, ev)
    checks.append(secret_check)
    warnings.extend(secret_warnings)
    spec_check, spec_warnings = check_spec(repo, files, args.strict_spec, meta, ev)
    checks.append(spec_check)
    warnings.extend(spec_warnings)
    checks.append(check_pytest(repo, args.pytest, ev))

    order = {check_id: index for index, check_id in enumerate(CHECK_IDS)}
    checks.sort(key=lambda item: order[item["id"]])
    for check in checks:
        if check["status"] == "skip" and SKIP_NOTE not in check["note"]:
            check["note"] = f"{check['note']} · {SKIP_NOTE}" if check["note"] else SKIP_NOTE
        if meta["mode"] == "all" and check["id"] in ALL_MODE_NOTE_CHECKS:
            check["note"] = f"{check['note']} · {ALL_MODE_NOTE}" if check["note"] else ALL_MODE_NOTE
    if meta["mode"] == "all":
        warnings.append(ALL_MODE_NOTE)

    scope_label = {
        "baseline": f"baseline {args.baseline} (merge-base {meta['baseline_sha'][:7]})",
        "staged": "staged",
        "all": "all",
    }[meta["mode"]]
    print(f"工作流验收门 · 范围 {scope_label} · 变更 {len(files)} 个文件")
    for index, check in enumerate(checks, start=1):
        print(f"[{index}/{len(checks)}] {check['id']:<10} {check['status'].upper()}  {check['note']}")
        for line in check["details"]:
            print(f"        - {line}")
    for warning in warnings:
        print(f"WARN    {warning}")

    failed = [check["id"] for check in checks if check["status"] == "fail"]
    skipped = [check["id"] for check in checks if check["status"] == "skip"]
    passed = len(checks) - len(failed) - len(skipped)
    exit_code = 1 if failed else 0
    payload = {
        "tool": TOOL_NAME,
        "version": TOOL_VERSION,
        "baseline_ref": args.baseline,
        "baseline_sha": meta["baseline_sha"],
        "head_sha": meta["head_sha"],
        "verdict": "BLOCK" if failed else "PASS",
        "exit_code": exit_code,
        "checks": checks,
        "warnings": warnings,
    }
    print(f"汇总：通过 {passed} · 失败 {len(failed)} · 跳过 {len(skipped)}")
    if failed:
        print(f"工作流门未通过：{', '.join(failed)}", file=sys.stderr)
    else:
        print("工作流门通过" + (f"（{len(skipped)} 项跳过，逐条见上方状态行 checks[].status）" if skipped else ""))

    if args.json_path:
        print(f"JSON 结果已写入 {write_json(args.json_path, payload)}")

    print(f"VERDICT: {payload['verdict']}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
