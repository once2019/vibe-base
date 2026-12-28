#!/usr/bin/env python3
"""foreman.py — vibe-base 执行编排控制面 CLI（仅 Python 标准库）。

条文正本：仓库 docs/governance/orchestration.md；理念：docs/governance/orchestration-doctrine.md。
层级固定：编排通道（hcom/Orca）作事件层、git worktree 作隔离层、.vibe/ 作过程态层。
过程态不入库、随会话消失；归档后事实源是 docs/progress/ 与 docs/decisions/。
所有通道调用收口在 Transport 实现类；过程态唯一事实源是 tasks/<id>/task.json，写入原子化。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NoReturn

EXIT_OK = 0
EXIT_ERROR = 1
AGENTS_BUDGET_LINES = 100  # AGENTS.md §5 双预算（模板契约值，改它是一次治理动作）
AGENTS_BUDGET_TOTAL = 10000  # 总字符数：一次算总数，比单行上限更可判定也更少摩擦
# 记忆档预算（AGENTS.md §5 同一处契约）：存记忆前就该看得见剩余额度
MEMORY_BUDGETS = {"context.md": (40, 3000), "handoff.md": (60, 4000)}
HCOM_LIST_TIMEOUT = 60  # hcom list 的等待上限：doctor 与 init 共用，别各写一个

HEADER_RE = re.compile(r"^\[FOREMAN:([A-Z_]+)\]\s+task=(\S+)\s+dispatch=(\S+)", re.MULTILINE)


def memory_sections(text: str) -> list[tuple[str, int, int]]:
    """按 `## ` 分节统计行数与字符数；首个标题前的内容归入 `(开头)`。

    只报总数的预算检查把「删哪一段」留给写的人猜，于是反复回退；分节后才有个确定的落点。
    """
    sections: list[tuple[str, int, int]] = []
    name: str = "(开头)"
    lines: list[str] = []

    def flush() -> None:
        if lines:
            sections.append((name, len(lines), sum(len(ln) + 1 for ln in lines)))

    for line in text.splitlines():
        if line.startswith("## "):
            flush()
            name, lines = line[3:].strip(), [line]
        else:
            lines.append(line)
    flush()
    return sections
# 任务状态机（见 docs/specs/vibe-foreman-skill.md）。任意状态 → blocked 由 set_status 单独放行。
# 构建/测试产物：写进 .git/info/exclude（本地生效，不入库），避免 merge 复跑验收后
# 主仓库出现未跟踪噪音挡住下一次合并。
LOG_MAX_BYTES = 1_000_000  # 追加型日志超过 1MB 轮转一份 .1，避免无界增长

BUILD_NOISE = ("__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/",
               "node_modules/", ".venv/", "target/", "dist/", "build/", ".metrics/")

# docs 落点：显式登记而非推断（AGENTS.md §3），config.docs 可覆盖
DEFAULT_DOCS = {"progress": "docs/progress", "decisions": "docs/decisions"}

# task.json 状态 → docs/progress 完成状态（两套词表显式对齐，避免"进行中"两种说法）
STATUS_CN = {"completed": "已完成", "blocked": "已阻塞"}
DEFAULT_STATUS_CN = "进行中"


def docs_paths(cfg: dict) -> dict:
    """返回 {progress, decisions} 相对路径；缺省取模板约定。"""
    d = cfg.get("docs") or {}
    return {k: str(d.get(k) or v) for k, v in DEFAULT_DOCS.items()}


def progress_rel_for(cfg: dict, task: dict) -> str:
    """竣工单落点：已登记优先；缺省带任务 id 保证唯一（同一天同名任务不得互相覆盖）。"""
    registered = (task.get("docs") or {}).get("progress")
    if registered:
        return str(registered)
    slug = task.get("slug") or slugify(str(task.get("title") or "task"))
    return f"{docs_paths(cfg)['progress']}/{now_iso()[:10]}-{slug}-{task['id']}.md"

def can_transition(old: str, new: str) -> bool:
    """这条迁移是否合法（blocked 任何状态都能进：交人是逃生门）。"""
    return new in (TRANSITIONS.get(old, set()) | ({"blocked"} if new == "blocked" else set()))


TRANSITIONS: dict[str, set[str]] = {
    "pending": {"ready", "blocked"},
    "ready": {"dispatched", "blocked"},
    "dispatched": {"running", "blocked"},
    "running": {"waiting_answer", "waiting_human", "review", "failed", "blocked"},
    # review：答复可能不经 `foreman reply`（主管直接用通道命令递答案），worker 恢复后直接交 DONE。
    # 2026-11-16 实测：状态停在 waiting_answer，DONE 到达即报「非法状态迁移」，把已交付的成果挡在外面。
    "waiting_answer": {"running", "waiting_human", "review", "failed", "blocked"},
    "waiting_human": {"running", "failed", "blocked"},
    "review": {"merge_ready", "failed", "blocked"},
    # review 不通过会落到 failed；补完测试/验收后要能再审一次。这条边必须有入口，
    # 否则只是表格里的字（2026-11-16 实测：只加边不开入口，等于没修）。
    "failed": {"dispatched", "blocked", "review"},
    # 五轴是在 review 报全绿之后读的，那时状态已是 merge_ready；不能打回就等于审查白读。
    "merge_ready": {"completed", "blocked", "failed"},
    "completed": set(),
    "blocked": {"dispatched", "failed"},   # failed=人工解锁（task unblock，重派须带 retry-note）
}

WORKER_STATUSES = {"waiting_answer", "waiting_human"}  # 这些状态下 worker 在等主管回复

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws access key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github token", re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}")),
    ("openai key", re.compile(r"sk-[A-Za-z0-9_\-]{20,}")),
    ("slack token", re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}")),
    ("assigned credential", re.compile(r"(?i)(password|secret|token)\s*[:=]\s*['\"][^'\"]{8,}")),
]

# 环境前置跳过必须自带标记：`pytest.skip("需要 node …")  # env-skip`。
# 标记写在被审代码里，所以它随仓库分发、diff 里看得见、工具同步覆盖不到。
# 不用 config 清单：.vibe 不入库，放行规则只活在一台机器上，等于把同一个病换个地方。
ENV_SKIP_MARKER = "env-skip"

SKIP_MARKERS = [
    "--no-verify",
    "pytest.skip",
    "@unittest.skip",
    "it.skip(",
    "test.skip(",
    "describe.skip(",
    "t.skip(",
]


# ---------------------------------------------------------------- 基础工具


def eprint(msg: str) -> None:
    print(msg, file=sys.stderr)


def fail(msg: str, code: int = EXIT_ERROR) -> NoReturn:
    eprint(f"Error: {msg}")
    sys.exit(code)


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017 — UTC 别名需 3.11+


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if default is not None:
            return default
        raise


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def run_cmd(args: list[str], cwd: Path | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    """所有外部命令一律参数列表调用，禁止 shell=True。

    超时统一降级成退出码 124 的回执，不抛 `TimeoutExpired`：调用方已有 fail-visible 分支
    （daemon 卡住时应该看到"失败原因"，而不是 Python 栈）。"""
    try:
        return subprocess.run(
            args, cwd=str(cwd) if cwd else None, capture_output=True, text=True,
            timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        def as_text(v: object) -> str:
            if isinstance(v, bytes):
                return v.decode("utf-8", "replace")
            return str(v or "")
        return subprocess.CompletedProcess(args, 124, as_text(exc.stdout),
                                           f"超时 {timeout}s 未返回：{args[0]}")


def out_or_fail(proc: subprocess.CompletedProcess, what: str) -> str:
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        fail(f"{what} 失败（exit {proc.returncode}）：{detail}")
    return proc.stdout


def header_candidates(text: str) -> list[tuple[str, str, str]]:
    """取出文本里全部协议头（去重保序）。同一封里出现多个不同协议头属于歧义，调用方必须失败。"""
    seen: list[tuple[str, str, str]] = []
    for m in HEADER_RE.finditer(text or ""):
        cand = (m.group(1), m.group(2), m.group(3))
        if cand not in seen:
            seen.append(cand)
    return seen


def cli_json(proc: subprocess.CompletedProcess) -> dict:
    """解析 CLI 的 --json 输出：先试整段（Orca 的 --full 是多行 pretty JSON），再退回最后一行。"""
    raw = (proc.stdout or "").strip()
    for candidate in (raw, raw.splitlines()[-1] if raw else ""):
        if not candidate:
            continue
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return {}


def safe_name(raw: object, limit: int = 40) -> str:
    """外部传入的标识（发送者名）不得直接拼进文件路径。"""
    return re.sub(r"[^0-9A-Za-z_.-]+", "_", str(raw or "?"))[:limit] or "?"


IN_FLIGHT_STATUSES = {"dispatched", "running", "waiting_answer", "waiting_human",
                      "review", "merge_ready"}


def scope_pair_hits(a: str, b: str) -> bool:
    """两个 scope 是否相交：同一文件，或一个是另一个的上级目录。"""
    na = a.strip().rstrip("/")
    nb = b.strip().rstrip("/")
    return bool(na and nb) and (na == nb or na.startswith(nb + "/") or nb.startswith(na + "/"))


def scope_conflicts(repo: Repo, task: dict) -> list[str]:
    """本任务与在跑任务 scope 相交的清单（并行改同一处必撞合并冲突）。

    空 scope 视为全库，与任何在跑任务都算相交。
    """
    mine = task.get("scope") or []
    out: list[str] = []
    for tj in sorted(repo.tasks_dir.glob("*/task.json")):
        other = read_json(tj)
        if other.get("id") == task["id"] or other.get("status") not in IN_FLIGHT_STATUSES:
            continue
        theirs = other.get("scope") or []
        if not mine or not theirs:
            out.append(f"{other['id']}（{other['status']}）↔ 全库")
            continue
        for a in mine:
            for b in theirs:
                if scope_pair_hits(a, b):
                    out.append(f"{other['id']}（{other['status']}）：{a} ↔ {b}")
    return out


def unmet_dependencies(repo: Repo, task: dict) -> list[str]:
    """前置任务里还没 completed 的（含已归档的 completed，find_task_dir 两处都找）。"""
    out: list[str] = []
    for dep in task.get("depends_on") or []:
        status = repo.load_task(dep)["status"]
        if status != "completed":
            out.append(f"{dep}={status}")
    return out


def parse_scopes(values: list[str] | None) -> list[str]:
    """把可重复的 --scope（每个可含逗号）摊平去重，保持顺序。"""
    out: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            item = part.strip()
            if item and item not in out:
                out.append(item)
    return out


def slugify(title: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "-", title).strip("-").lower()
    return (slug[:40] or "task").rstrip("-")


def hcom_instances(bin_name: str, cwd: Path, timeout: int = 120) -> list[dict] | None:
    """hcom 实例表；None = 取不到（调用方自己决定 fail 还是退回默认名）。"""
    proc = run_cmd([bin_name, "list", "--json"], cwd=cwd, timeout=timeout)
    if proc.returncode != 0:
        return None
    try:
        data = json.loads((proc.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return None
    if isinstance(data, dict):
        data = data.get("instances") or []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def is_own_dir(directory: object, root: Path) -> bool:
    """实例目录是否属于本仓：按路径边界判断。

    不能用 `str(directory).startswith(root)`：`/repo/api-extra` 会以 `/repo/api` 开头，
    兄弟目录的实例被当成自家的，撞名避让与 doctor 就同时失效。"""
    raw = str(directory or "").strip()
    if not raw:
        return False
    try:
        return Path(raw).resolve().is_relative_to(root)
    except (OSError, ValueError):
        return False


def pick_foreman_names(repo: Repo, bin_name: str = "hcom") -> tuple[str, str]:
    """挑没被别的仓占用的 (主管名, tag)；取不到实例表就退回默认，doctor 会再查。

    名字带路径短哈希，tag 跟着一起带：否则两个同名目录的仓共用 tag，`hcom kill tag:<tag>`
    会跨仓杀、worker 名（`<tag>-*`）也可能重名。同一目录永远同一对。"""
    slug = slugify(repo.root.name)
    digest = hashlib.sha1(str(repo.root).encode("utf-8")).hexdigest()
    pairs = [(f"{slug}-foreman", slug),
             (f"{slug}-{digest[:4]}-foreman", f"{slug}-{digest[:4]}"),
             (f"{slug}-{digest[:8]}-foreman", f"{slug}-{digest[:8]}")]
    if shutil.which(bin_name) is None:
        return pairs[0]
    items = hcom_instances(bin_name, repo.root, timeout=HCOM_LIST_TIMEOUT)
    if items is None:
        return pairs[0]
    taken = {x.get("name") for x in items if not is_own_dir(x.get("directory"), repo.root)}
    return next((p for p in pairs if p[0] not in taken), pairs[-1])


def append_log(path: Path, text: str) -> None:
    """追加一行/多行日志；超过 LOG_MAX_BYTES 先轮转到 .1（只留一份历史）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.stat().st_size >= LOG_MAX_BYTES:
        path.replace(path.with_suffix(path.suffix + ".1"))
    with path.open("a", encoding="utf-8") as fh:
        fh.write(text if text.endswith("\n") else text + "\n")


def emit(args: argparse.Namespace, data: dict, human: str) -> None:
    """--json 输出机器可读 JSON，否则输出人类可读摘要。"""
    if getattr(args, "json", False):
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(human)


# ---------------------------------------------------------------- 仓库与状态层


class Repo:
    """目标仓库内 .vibe/ 过程态层的读写入口。"""

    def __init__(self, repo: Path):
        self.root = repo.resolve()
        self.foreman = self.root / ".vibe"
        self.tasks_dir = self.foreman / "tasks"
        self.worktrees_dir = self.foreman / "worktrees"
        self.archive_dir = self.foreman / "archive"
        self.logs_dir = self.foreman / "logs"
        self.config_path = self.foreman / "config.json"

    # ---- git ----

    def git(self, *args: str, cwd: Path | None = None) -> str:
        proc = run_cmd(["git", *args], cwd=cwd or self.root)
        return out_or_fail(proc, f"git {args[0]}")

    def git_try(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return run_cmd(["git", *args], cwd=cwd or self.root)

    def is_git_repo(self) -> bool:
        return self.git_try("rev-parse", "--is-inside-work-tree").returncode == 0

    def current_branch(self) -> str:
        proc = self.git_try("rev-parse", "--abbrev-ref", "HEAD")
        if proc.returncode == 0:
            return proc.stdout.strip()
        # 空 HEAD（无首次提交，分支未出生）：rev-parse 拿不到名字，但仍由 symbolic-ref 定名
        ref = self.git_try("symbolic-ref", "--short", "HEAD")
        return ref.stdout.strip() if ref.returncode == 0 else ""

    def is_clean(self) -> bool:
        return self.git_try("status", "--porcelain").stdout.strip() == ""

    # ---- 配置 ----

    def config(self) -> dict:
        if not self.config_path.exists():
            fail(".vibe 未初始化（缺 config.json），先运行："
                 "python3 scripts/foreman.py init --repo .")
        cfg = read_json(self.config_path)
        base = cfg.get("base")
        if not base:
            fail(f"config.json 缺少 base 字段：{self.config_path}")
        return cfg

    def load_or_default_config(self) -> dict:
        branch = self.current_branch() if self.is_git_repo() else ""
        defaults = {
            # 名字是 hcom 机器级寻址：同机两个仓都用默认名会互相取走回执，
            # 因此默认带仓库目录名（init 写进 config 后就不再变）
            "foreman_name": f"{slugify(self.root.name)}-foreman",
            "tag": slugify(self.root.name),
            "default_agent": "codex",
            "base": branch or "main",
            "max_attempts": 3,
            "require_human_review": False,
            "hcom_bin": "hcom",
            # reconcile 扫 inbox 的上限：单 run 消息量超过它才该响 WARN（实测 137 条/单 run）
            "inbox_scan_limit": 400,
            # 新树自举：主仓里这些路径（.env/.venv 之类，通常被 gitignore）软链进 worktree。
            # 缺什么因项目而异，只能登记，不能猜；空列表 = 不自举。
            "worktree_links": [],

            "docs": dict(DEFAULT_DOCS),
        }
        if not self.config_path.exists():
            return defaults
        cfg = read_json(self.config_path)
        merged = {**defaults, **cfg}
        merged["docs"] = {**DEFAULT_DOCS, **(cfg.get("docs") or {})}
        return merged

    # ---- 任务 ----

    def task_dir(self, task_id: str, archived: bool = False) -> Path:
        base = self.archive_dir if archived else self.tasks_dir
        return base / task_id

    def find_task_dir(self, task_id: str) -> Path:
        for base in (self.tasks_dir, self.archive_dir):
            d = base / task_id
            if (d / "task.json").exists():
                return d
        fail(f"任务不存在：{task_id}")

    def load_task(self, task_id: str) -> dict:
        task = read_json(self.find_task_dir(task_id) / "task.json")
        if task.get("id") != task_id:
            fail(f"task.json 的 id ({task.get('id')}) 与请求的 {task_id} 不一致")
        return task

    def save_task(self, task: dict) -> None:
        task["updated_at"] = now_iso()
        write_json(self.find_task_dir(task["id"]) / "task.json", task)

    def log_task(self, task: dict, event: str, detail: str) -> None:
        task.setdefault("log", []).append({"at": now_iso(), "event": event, "detail": detail})

    def set_status(self, task: dict, new_status: str) -> None:
        old = task["status"]
        if new_status == old:
            return  # 重复协议消息（如重发 DONE）幂等 no-op
        if not can_transition(old, new_status):
            fail(f"非法状态迁移 {old} → {new_status}（任务 {task['id']}）")
        task["status"] = new_status

    def next_task_id(self) -> str:
        self.tasks_dir.mkdir(parents=True, exist_ok=True)
        nums = [int(p.name.split("-")[1]) for p in self.tasks_dir.iterdir() if re.match(r"T-\d+$", p.name)]
        nums += [int(p.name.split("-")[1]) for p in self.archive_dir.glob("T-*")] if self.archive_dir.exists() else []
        return f"T-{max(nums, default=0) + 1:03d}"

    def next_dispatch_id(self, task: dict) -> str:
        return f"D-{len(task.get('dispatches', [])) + 1:03d}"


# ---------------------------------------------------------------- 编排 Transport 层


AGENT_BINARIES = ("pi", "codex", "claude", "gemini", "opencode", "kilo", "omp", "hermes",
                  "cursor", "kimi", "copilot", "qoder", "grok")
RUNTIME_COMMS = {"node", "bun", "deno", "python"}  # python3.14 之类按前缀识别，见 is_runtime_comm()

DETECT_TIMEOUT = 15  # 运行时探测是旁路判断：daemon 卡住时不能拖住主命令

AGENT_ENV_MARKERS = (
    ("pi", ("PI_CODING_AGENT", "PI_SESSION_ID")),
    ("codex", ("CODEX_THREAD_ID",)),
    ("claude", ("CLAUDECODE",)),
)


def ancestor_commands(limit: int = 16) -> list[str]:
    """由近到远返回当前进程的祖先命令（comm + cmdline 拼接）。/proc 不可用（如 macOS）返回空。

    单独抽出来是为了可测：真实 /proc 不可注入。"""
    if not Path("/proc/self/status").exists():
        return []
    out: list[str] = []
    pid = os.getpid()
    for _ in range(limit):
        try:
            status = Path(f"/proc/{pid}/status").read_text()
            comm = Path(f"/proc/{pid}/comm").read_text().strip()
            cmdline = Path(f"/proc/{pid}/cmdline").read_text().replace("\0", " ").strip()
        except OSError:
            break
        out.append(f"{comm}\t{cmdline}")
        m = re.search(r"^PPid:\s*(\d+)", status, re.MULTILINE)
        if not m or int(m.group(1)) <= 1:
            break
        pid = int(m.group(1))
    return out


def is_runtime_comm(comm: str) -> bool:
    """宿主运行时（node/bun/deno/python/python3.x）——它们的 comm 不是 agent 名，得看 cmdline。"""
    return comm in RUNTIME_COMMS or bool(re.fullmatch(r"python3(\.\d+)?", comm))


def agent_from_commands(commands: list[str]) -> str | None:
    """从祖先命令里认出最近的 agent 进程。

    - comm 直接是 agent 二进制（pi 的 comm 就是 `pi`）
    - 或 comm 是 node/bun/python 这类运行时，而 cmdline 里带着该 agent 的包路径
      （Claude Code 是 `node …/claude-code/cli.js`，comm 只会是 node）"""
    for row in commands:
        comm, _, cmdline = row.partition("\t")
        comm = Path(comm.strip()).name
        if comm in AGENT_BINARIES:
            return comm
        if is_runtime_comm(comm):
            for name in AGENT_BINARIES:
                if re.search(rf"(^|/){name}([-.@/]|$)|/{name}-code(/|$)", cmdline):
                    return name
    return None


def detect_session_agent() -> str | None:
    """当前主管会话是哪个 agent。优先读进程祖先链（继承不来、不撒谎），再退化到环境标记。

    环境标记只认该 agent 运行时自己设的变量；Orca 全局注入的 CLAUDE_CODE_* / ORCA_* 不能作为证据，
    且父会话的环境会被子会话继承（pi 里起 codex 会带着 PI_*），所以进程树优先。"""
    # 跳过第 0 条（自己）：命令行里可能有 `--agent pi` 之类的参数，不能自证
    return agent_from_commands(ancestor_commands()[1:]) or next(
        (agent for agent, keys in AGENT_ENV_MARKERS if any(os.environ.get(k) for k in keys)), None)


def resolve_worker_agent(cfg: dict, task: dict, explicit: str | None,
                         session_agent: str | None) -> tuple[str, str]:
    """worker agent 优先级：--agent > task.json 显式登记 > 与主管同一 agent > config 兜底。

    返回 (agent, 来源)，来源写进 dispatch 记录以便审计。"""
    for value, source in ((explicit, "命令行 --agent"), (task.get("agent"), "任务登记"),
                          (session_agent, "主管会话"), (cfg.get("default_agent"), "config 兜底")):
        if value:
            if shutil.which(value) is None:
                fail(f"worker agent `{value}` 不在 PATH（来源：{source}）；用 --agent 指定已安装的 agent")
            return value, source
    fail("没有可用的 worker agent：传 --agent，或 init --agent 设置兜底")


def resolve_orca_bin() -> str:
    """按 orca-cli 契约解析 CLI：ORCA_CLI_COMMAND → dev checkout 的 orca-dev → orca。"""
    env = os.environ.get("ORCA_CLI_COMMAND")
    if env:
        return env
    if os.environ.get("ORCA_DEV_REPO_ROOT") and shutil.which("orca-dev"):
        return "orca-dev"
    return "orca"


class Transport:
    """编排底座接口：消息/拉起/等待/身份。实现：Hcom（默认）与 Orca。"""

    def available(self) -> bool:
        raise NotImplementedError

    def self_identity(self) -> dict | None:
        raise NotImplementedError

    def send(self, target: str, text: str) -> dict:
        raise NotImplementedError

    def launch(self, agent: str, name: str, prompt: str, worktree: Path | None,
               headless: bool, cfg: dict, reuse_worktree: str | None = None) -> dict:
        """拉起 worker；返回合并进 dispatch 记录的信息（worker_handle/worktree/branch 等）。

        worktree 为 None 时由 transport 自建（Orca 模式）；否则使用已建好的隔离树（hcom 模式）。
        reuse_worktree 是重派时复用的旧树路径（Orca 用 path: selector；hcom 忽略，树本来就复用）。"""
        raise NotImplementedError

    def wait_message(self, timeout: int) -> dict:
        """阻塞等一条 [FOREMAN:*] 消息，归一化为 {id, instance, data:{text,from}}；超时返回 {'timed_out': True}。"""
        raise NotImplementedError

    def has_pending(self) -> bool | None:
        """是否有待消费消息（无损探测）：True/False；None = 该通道不支持探测。"""
        return None

    # Orca 专有：调用点均已按 cfg["transport"] == "orca" 收口，hcom 实现不提供
    def run_id(self, timeout: int = 60) -> str | None:
        raise NotImplementedError

    def inbox(self, timeout: int = 60, limit: int = 100) -> list[dict]:
        raise NotImplementedError

    def gate_create(self, orchestration_task: str, question: str, options: list[str]) -> str:
        raise NotImplementedError

    def gate_resolve(self, gate_id: str, resolution: str) -> dict:
        raise NotImplementedError

    def doctor_checks(self, repo: Repo, cfg: dict) -> list[dict]:
        return []

    def stop_prev_worker(self, repo: Repo, dispatch: dict) -> dict:
        """重派前结算上一 attempt 的 worker（只停人不删树：cherry-pick/累计 diff 还要用）。"""
        return {"notes": []}

    def cleanup(self, repo: Repo, dispatch: dict) -> dict:
        """释放一次派工占用的资源（worktree / 分支 / worker）。

        **绝不抛异常**：调用点在状态落盘之后，这里抛会把「已合并」变成「状态没变」。
        结果结构化，供 task["cleanup"] 留档与 doctor 核对。
        """
        return {"dispatch": dispatch.get("id"), "worktree_removed": None,
                "branch_deleted": None, "worker_released": None, "notes": []}


_CONTEXT_CACHE: dict[str, dict] = {}


def detect_orca_context(repo: Repo, cfg: dict) -> dict:
    """调用时判断本进程的运行时环境：是否跑在 Orca 管辖的终端里、是不是 worker。

    `ORCA_TERMINAL_HANDLE` 由 Orca 按终端注入，所以它既是"在 Orca 里"的证据，也是"我挂在哪块屏"。
    仅凭它有被继承的可能（同终端的子进程理应继承），因此再用 daemon 复核一次：终端仍存活吗、
    我是不是某个 live dispatch 的终端。"""
    handle = (os.environ.get("ORCA_TERMINAL_HANDLE") or "").strip()
    ctx = {"in_orca": bool(handle), "handle": handle or None,
           "terminal_live": False, "run_id": None, "worker_dispatch": None}
    if not handle:
        return ctx
    key = str(repo.root)
    if key in _CONTEXT_CACHE:
        return _CONTEXT_CACHE[key]
    o = Orca(repo, cfg)
    if not o.available():
        return ctx
    ctx["terminal_live"] = o._run("terminal", "show", "--terminal", handle,
                                 "--json", timeout=DETECT_TIMEOUT).returncode == 0
    if not ctx["terminal_live"]:
        _CONTEXT_CACHE[key] = ctx  # 句柄已死：不必再问 Run/worker（省两次往返）
        return ctx
    ctx["run_id"] = o.run_id(timeout=DETECT_TIMEOUT)
    for w in o.workers(timeout=DETECT_TIMEOUT):
        if w.get("terminal") == handle and w.get("liveness") == "live":
            ctx["worker_dispatch"] = w.get("dispatchId")
            break
    _CONTEXT_CACHE[key] = ctx
    return ctx


def assert_coordinator(repo: Repo, cfg: dict) -> dict:
    """控制面命令只能由主管执行：worker 会话（Orca 里某个 live dispatch 的终端）一律拒绝。"""
    ctx = detect_orca_context(repo, cfg)
    if ctx["worker_dispatch"]:
        fail(f"本会话是 Orca worker（dispatch {ctx['worker_dispatch']}）：控制面命令只能在主管会话执行；"
             f"worker 按派工单实现并上报即可")
    return ctx


_TRANSPORT_CACHE: dict[str, tuple[str, str]] = {}


def resolve_transport(repo: Repo, cfg: dict) -> tuple[str, str]:
    """返回 (transport, 来源)。explicit 配置（hcom/orca）优先；否则按运行时自动判定。"""
    raw = str(cfg.get("transport") or "auto").strip().lower()
    if raw in ("hcom", "orca"):
        return raw, "config 显式"
    key = str(repo.root)
    if key not in _TRANSPORT_CACHE:
        ctx = detect_orca_context(repo, cfg)
        if ctx["in_orca"] and ctx["terminal_live"]:
            _TRANSPORT_CACHE[key] = ("orca", "自动：Orca 终端")
        else:
            _TRANSPORT_CACHE[key] = ("hcom", "自动：非 Orca 终端")
    return _TRANSPORT_CACHE[key]


def effective_config(repo: Repo, cfg: dict | None = None) -> dict:
    """把解析出的 transport 写进内存 cfg（不落盘），下游的 `cfg["transport"] == "orca"`
    与 worker_prompt / brief_text 无需改动。"""
    cfg = dict(cfg if cfg is not None else repo.config())
    name, source = resolve_transport(repo, cfg)
    cfg["transport"] = name
    cfg["transport_source"] = source
    return cfg


# 清理结果的四项：False 即未完成。cmd_merge 判断「未完成」与 resource_leaks 报告共用一份定义
CLEANUP_RESULT_KEYS = ("worktree_removed", "branch_deleted", "worker_released",
                       "orchestration_task_settled")
RECONCILE_OPEN_STATUSES = ("dispatched", "running", "waiting_answer", "waiting_human")
PROTOCOL_KIND = {"ASK": "ask", "DONE": "done", "ESCALATE": "escalate"}


def open_dispatches(repo: Repo) -> list[dict]:
    """仍在途的 dispatch：任务状态没到 review/终态的，其派工记录都算未结算。"""
    rows: list[dict] = []
    for tj in sorted(repo.tasks_dir.glob("*/task.json")):
        task = read_json(tj)
        if task.get("status") not in RECONCILE_OPEN_STATUSES:
            continue
        for d in task.get("dispatches") or []:
            rows.append({"task_id": task["id"], "task_status": task["status"],
                         "dispatch_id": d.get("id"), "record": d})
    return rows


def orca_dispatch_key(record: dict) -> str | None:
    """dispatch 记录里的 worker_handle 形如 dispatch:ctx_xxx，取出 Orca 侧的 ctx id。"""
    handle = str(record.get("worker_handle") or "")
    return handle.split(":", 1)[1] if handle.startswith("dispatch:") else None


def reconcile_findings(repo: Repo, cfg: dict, timeout: int = 30,
                       transport: Transport | None = None) -> list[dict]:
    """把在途任务与 Orca 的权威状态对账。

    纯消息驱动的盲区：消息被裸 check 旁路消费、worker 崩溃、DONE 发送失败，任务都会
    永远停在 running 而没人知道。Orca 的 worker-list（dispatch 状态）与 inbox（消息是否
    被读走却没落地）是权威，两者都能给出状态机漏掉的事实。
    """
    findings: list[dict] = []
    by_run: dict[str, list[dict]] = {}
    # 判据看派工记录本身：有 Orca 的 ctx id 才是 Orca 派出去的（hcom 记录是 @实例名），
    # 与当前终端判定出哪种 transport 无关——对账只读 Orca CLI，非 Orca 终端也要能跑。
    for row in open_dispatches(repo):
        if not orca_dispatch_key(row["record"]):
            continue
        run_id = str(row["record"].get("run_id") or "")
        if run_id:
            by_run.setdefault(run_id, []).append(row)
        else:
            findings.append({"level": "warn", "task": row["task_id"], "dispatch": row["dispatch_id"],
                             "problem": "派工记录没有 run_id，无法与 Orca 对账"})
    if not by_run:
        return findings  # hcom 派工或全部缺 run_id：没有可比对的权威事实
    transport = transport or Orca(repo, cfg)
    if not isinstance(transport, Orca):
        return findings
    runs = set(by_run)
    for run_id, run_rows in by_run.items():
        table = {}
        for w in transport.workers(timeout=timeout, run=run_id):
            key = w.get("dispatchId")
            if key:
                table[str(key)] = w
        for row in run_rows:
            key = orca_dispatch_key(row["record"])
            worker = table.get(key) if key else None
            base = {"task": row["task_id"], "dispatch": row["dispatch_id"]}
            if worker is None:
                findings.append(dict(base, level="warn",
                                     problem=f"Orca run {run_id} 里找不到这个 dispatch（记录已清理或 run 变了）"))
                continue
            state = str(worker.get("state") or "")
            live = str(worker.get("liveness") or "")
            if state == "succeeded":
                findings.append(dict(base, level="fail",
                                     problem=f"Orca 报 succeeded，状态机仍停在 {row['task_status']}："
                                             "DONE 没进状态机（被旁路消费、发送失败或协议头写错）",
                                     hint="先 `check --peek` 看有没有遗留的 [FOREMAN:DONE]，再用 events 收；"
                                          "确认丢了就 worker-read 取结论后手工推进 review"))
            elif state == "failed":
                findings.append(dict(base, level="fail",
                                     problem=f"Orca 报 failed，状态机仍停在 {row['task_status']}",
                                     hint="worker-read 看失败原因，再 task abandon 或 dispatch --retry-note 重派"))
            elif state == "ready" and live == "exited":
                findings.append(dict(base, level="fail",
                                     problem=f"worker 已退出但任务仍 {row['task_status']}：结束回合未上报",
                                     hint="worker-read --source terminal 看它停在哪；补发 DONE 或 dispatch 重派"))
            elif state == "ready" and live not in ("live", ""):
                # unverifiable 只是探测不了（如远端终端），不是退出的证据——warn 不 fail
                findings.append(dict(base, level="warn",
                                     problem=f"liveness={live}，无法确认 worker 是否还活着（任务 {row['task_status']}）",
                                     hint="worker-list --include-remote 或 worker-read 复核"))
    scan_limit = int(cfg.get("inbox_scan_limit") or 400)
    messages = transport.inbox(timeout=timeout, limit=scan_limit)
    if len(messages) >= scan_limit:
        findings.append({"level": "warn", "task": "-", "dispatch": "-",
                         "problem": f"inbox 已取满 {scan_limit} 条（更早的消息没扫到），核对结果可能不完整",
                         "hint": "调高 config 的 inbox_scan_limit，或清理已结算的旧消息"})
    for msg in messages:
        if str(msg.get("run_id") or "") not in runs or not msg.get("read"):
            continue
        hit = HEADER_RE.search(str(msg.get("subject") or ""))
        if not hit:
            continue
        kind = PROTOCOL_KIND.get(hit.group(1))
        if not kind:
            continue
        task_id, dispatch_id = hit.group(2), hit.group(3)
        evidence = repo.task_dir(task_id) / "evidence" / f"{kind}-{safe_name(dispatch_id)}.md"
        if not repo.task_dir(task_id).is_dir() or evidence.exists():
            continue
        findings.append({"level": "fail", "task": task_id, "dispatch": dispatch_id,
                         "problem": f"{hit.group(1)} 消息已被读走（read=1）却没有落进状态机（缺 {evidence.name}）",
                         "hint": "别用裸 `orca orchestration check` 读消息（消费式）：排查用 check --peek，"
                                 "收信一律走 foreman events"})
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict] = []
    for f in findings:
        key = (str(f.get("task")), str(f.get("dispatch")), str(f.get("problem")))
        if key not in seen:
            seen.add(key)
            unique.append(f)
    return unique


def make_transport(repo: Repo, cfg: dict) -> Transport:
    if cfg.get("transport") == "orca":
        return Orca(repo, cfg)
    return Hcom(repo, cfg)


class Hcom(Transport):
    """hcom 实现。契约见决策记录 2026-11-12-hcom-event-layer-worktree-file-state.md 附录。"""

    def __init__(self, repo: Repo, cfg: dict):
        self.repo = repo
        self.bin = cfg.get("hcom_bin", "hcom")
        self.foreman_name = cfg["foreman_name"]

    def _run(self, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
        return run_cmd([self.bin, *args], cwd=self.repo.root, timeout=timeout)

    def available(self) -> bool:
        return shutil.which(self.bin) is not None

    def self_identity(self) -> dict | None:
        """会话身份：hcom 托管启动的会话用 list self；ad-hoc（hcom start）会话用显式 --name 查询。"""
        proc = self._run("list", "self", "--json")
        if proc.returncode == 0:
            try:
                return json.loads(proc.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                return None
        proc = self._run("list", self.foreman_name, "--json")
        if proc.returncode != 0:
            return None
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None

    def send(self, target: str, text: str) -> dict:
        proc = self._run(
            "send", f"@{target}", "--intent", "request", "--name", self.foreman_name, "--json", "--", text
        )
        if proc.returncode != 0:
            fail(f"hcom send 到 @{target} 失败：{(proc.stderr or proc.stdout).strip()}")
        try:
            return json.loads(proc.stdout.strip().splitlines()[-1])
        except ValueError:
            fail(f"hcom send 回执不是 JSON：{proc.stdout.strip()[:200]}")

    def launch(self, agent: str, name: str, prompt: str, worktree: Path | None,
               headless: bool, cfg: dict, reuse_worktree: str | None = None) -> dict:
        args = [
            self.bin, agent,
            "--name", name,
            "--tag", cfg["tag"],
            "--dir", str(worktree),
            "--hcom-prompt", prompt,
            "--json",
        ]
        if headless:
            args.append("--headless")
        proc = run_cmd(args, cwd=self.repo.root, timeout=300)
        if proc.returncode != 0:
            fail(f"hcom 启动 worker 失败：{(proc.stderr or proc.stdout).strip()}")
        try:
            data = json.loads(proc.stdout.strip().splitlines()[-1])
        except ValueError:
            fail(f"hcom launch 回执不是 JSON：{proc.stdout.strip()[:200]}")
        if data.get("failed"):
            fail(f"hcom 启动 worker 失败：{data.get('errors')}")
        if not data.get("names"):
            fail("hcom 启动 worker 未返回实例名")
        return {"worker_handle": data["names"][0], "batch_id": data.get("batch_id")}

    def wait_message(self, timeout: int) -> dict:
        """hcom events --wait（hcom 自己的阻塞参数）命中输出单行事件 JSON（instance=发送者）；
        stdout 可能先出现 <hcom> 预览行，取最后一行 JSON。"""
        proc = self._run(
            "events", "--wait", str(timeout), "--type", "message", "--name", self.foreman_name,
            "--mention", self.foreman_name, timeout=timeout + 60,
        )
        for raw in reversed((proc.stdout or "").strip().splitlines()):
            line = raw.strip()
            if not line.startswith("{"):
                continue
            try:
                return json.loads(line)
            except ValueError:
                continue
        return {"timed_out": True}

    def has_pending(self) -> bool | None:
        """hcom list --json 里本实例的 unread_count；查不到本实例就返回 None（不拦）。"""
        proc = self._run("list", "--json", timeout=60)
        if proc.returncode != 0:
            return None
        try:
            items = json.loads((proc.stdout or "").strip() or "[]")
        except ValueError:
            return None
        if not isinstance(items, list):
            return None
        for it in items:
            if isinstance(it, dict) and it.get("name") == self.foreman_name:
                try:
                    return int(it.get("unread_count") or 0) > 0
                except (TypeError, ValueError):
                    return None
        return None

    def doctor_checks(self, repo: Repo, cfg: dict) -> list[dict]:
        checks: list[dict] = []
        hcom_bin = shutil.which(self.bin)
        checks.append({"name": "hcom", "ok": hcom_bin is not None,
                       "detail": f"hcom 不在 PATH（{self.bin}）" if hcom_bin is None else f"hcom={hcom_bin}",
                       "fix": "uv tool install hcom（不自动安装）" if hcom_bin is None else ""})
        if hcom_bin:
            ident = self.self_identity()
            checks.append({"name": "hcom-hosted", "ok": ident is not None,
                           "detail": "当前会话未接入 hcom（主管必须由 hcom 启动）" if ident is None
                                     else f"本会话身份：{ident.get('name')}",
                           "fix": "退出后用 hcom codex / hcom pi / hcom start 重启会话" if ident is None else ""})
            checks.append(self._name_owner_check())
            if ident is not None:
                actual = ident.get("name")
                mismatch = bool(actual) and actual != self.foreman_name
                checks.append({"name": "hcom-address", "ok": not mismatch,
                               "detail": (f"本会话实际名 {actual} ≠ 配置 {self.foreman_name}："
                                          f"worker 会发到 @{self.foreman_name}，本会话收不到")
                                         if mismatch else f"配置名 {self.foreman_name} 与本会话一致",
                               "fix": f"init --foreman-name {actual}" if mismatch else ""})
        return checks

    def _name_owner_check(self) -> dict:
        """同名实例若挂在别的仓库目录下，回执会被那个仓的主管取走（同机多仓并行的经典翻车）。"""
        name = self.foreman_name
        items = hcom_instances(self.bin, self.repo.root)
        if items is None:
            return {"name": "hcom-name", "ok": False,
                    "detail": f"hcom list 取不到实例表，无法确认 {name} 是否被别的仓占用",
                    "fix": "手工运行 hcom list --json 核对"}
        foreign = [x for x in items if x.get("name") == name
                   and not is_own_dir(x.get("directory"), self.repo.root)]
        if not foreign:
            return {"name": "hcom-name", "ok": True, "detail": f"{name} 未被其它仓占用", "fix": ""}
        where = foreign[0].get("directory")
        return {"name": "hcom-name", "ok": False,
                "detail": f"{name} 已被 {where} 的会话占用：worker 的 DONE/ASK 会串到那个仓",
                "fix": f"init --foreman-name {slugify(self.repo.root.name)}-foreman（改名后重启会话），或等那个会话结束"}

    def cleanup(self, repo: Repo, dispatch: dict) -> dict:
        res: dict = {"dispatch": dispatch.get("id"), "worktree_removed": None,
                     "branch_deleted": None, "worker_released": None, "notes": []}
        wt_raw = str(dispatch.get("worktree") or "")
        wt = Path(wt_raw)
        branch = str(dispatch.get("branch") or "")
        if wt_raw:
            if not wt.exists():
                # 目录已消失：目的已达成，顺手清掉可能残留的 worktree 元数据
                repo.git_try("worktree", "prune")
                res["worktree_removed"] = True
                res["notes"].append(f"worktree {wt} 已不存在（prune 元数据）")
            else:
                proc = repo.git_try("worktree", "remove", "--force", str(wt))
                if proc.returncode != 0:
                    # 目录在但 .git 丢了（人工删除/恢复备份）：prune 后重试一次
                    repo.git_try("worktree", "prune")
                    proc = repo.git_try("worktree", "remove", "--force", str(wt))
                res["worktree_removed"] = proc.returncode == 0
                res["notes"].append(
                    f"worktree {wt} 已删" if proc.returncode == 0 else
                    f"worktree {wt} 删除失败（{(proc.stderr or '').strip()[:120]}）；"
                    f"人工 `git worktree prune` 后重试")
        if branch:
            proc = repo.git_try("branch", "-D", branch)
            res["branch_deleted"] = proc.returncode == 0
            res["notes"].append(f"分支 {branch} 已删" if proc.returncode == 0 else
                                f"分支 {branch} 删除失败（{(proc.stderr or '').strip()[:120]}）")
        return res



    def stop_prev_worker(self, repo: Repo, dispatch: dict) -> dict:
        """重派前停掉上一 attempt 的 hcom 实例（不删树）。停不掉也不阻断重派。"""
        res: dict = {"notes": []}
        name = str(dispatch.get("worker_handle") or "")
        if not name:
            return res
        proc = self._run("kill", name, timeout=60)
        if proc.returncode == 0:
            res["notes"].append(f"上一派工 {name} 已 kill")
        else:
            res["notes"].append(f"上一派工 {name} kill 未成功（可能已退出，不影响重派）")
        return res


class Orca(Transport):
    """Orca 实现。契约见决策记录 2026-11-13-transport-abstraction-orca-adapter.md。

    launch = task-create + worker-start（Orca 托管 worktree）；
    消息 = orchestration send/check（首行协议头作 subject）；
    T3 = 原生 gate-create/gate-resolve；清理 = worktree rm。
    """

    def __init__(self, repo: Repo, cfg: dict):
        self.repo = repo
        self.bin = resolve_orca_bin()
        self.foreman_name = cfg["foreman_name"]
        self._run_id: str | None = None
        self._run_checked = False

    def _run(self, *args: str, timeout: int = 900) -> subprocess.CompletedProcess:
        return run_cmd([self.bin, *args], cwd=self.repo.root, timeout=timeout)

    def _ok_json(self, proc: subprocess.CompletedProcess, what: str) -> dict:
        if proc.returncode != 0:
            fail(f"{what} 失败（exit {proc.returncode}）：{(proc.stderr or proc.stdout).strip()[:300]}")
        raw = (proc.stdout or "").strip()
        data = None
        for candidate in (raw, raw.splitlines()[-1] if raw else ""):
            try:
                data = json.loads(candidate)
                break
            except (ValueError, IndexError):
                continue
        if not isinstance(data, dict):
            fail(f"{what} 回执不是 JSON：{raw[:200]}")
        if data.get("ok") is False:
            fail(f"{what} 失败：{json.dumps(data.get('error') or data, ensure_ascii=False)[:300]}")
        return data

    def available(self) -> bool:
        return shutil.which(self.bin) is not None

    def run_id(self, timeout: int = 60) -> str | None:
        if not self._run_checked:
            proc = self._run("orchestration", "run-current", "--json", timeout=timeout)
            if proc.returncode == 0:
                try:
                    self._run_id = json.loads((proc.stdout or "").strip().splitlines()[-1])["result"]["runId"]
                except (ValueError, KeyError, IndexError):
                    self._run_id = None
            self._run_checked = True
        return self._run_id

    def self_identity(self) -> dict | None:
        rid = self.run_id()
        return {"name": f"run:{rid}"} if rid else None

    def repo_selector(self) -> str:
        proc = self._run("repo", "list", "--json", timeout=120)
        data = self._ok_json(proc, "orca repo list")
        items = data.get("result") or data
        if isinstance(items, dict):
            items = items.get("repos") or items.get("items") or []
        for it in items or []:
            path = it.get("path") or it.get("absPath") or ""
            if path and Path(path).resolve() == self.repo.root:
                rid = it.get("id") or it.get("repoId")
                if rid:
                    return f"id:{rid}"
        fail(f"仓库 {self.repo.root} 未注册到 Orca；先运行 orca repo add --path {self.repo.root}")

    def send(self, target: str, text: str) -> dict:
        lines = text.split("\n", 1)
        subject = lines[0]
        body = lines[1] if len(lines) > 1 else ""
        proc = self._run("orchestration", "send", "--to", target, "--subject", subject,
                         "--body", body, "--json", timeout=300)
        return self._ok_json(proc, f"orchestration send → {target}")

    def launch(self, agent: str, name: str, prompt: str, worktree: Path | None,
               headless: bool, cfg: dict, reuse_worktree: str | None = None) -> dict:
        run_id = self.run_id()
        if not run_id:
            fail("Orca 模式需要先绑定编排 Run：orca orchestration run-create --objective \"<目标>\" --json")
        sel = self.repo_selector()
        proc = self._run("orchestration", "task-create", "--task-title", name,
                         "--spec", prompt, "--json", timeout=300)
        tdata = self._ok_json(proc, "orchestration task-create")
        task_id = self._find_id(tdata)
        if not task_id:
            fail(f"task-create 回执中未找到任务 id：{json.dumps(tdata, ensure_ascii=False)[:300]}")
        # 重派复用旧树：Orca 每个 attempt 默认建新树，会让 worktree 增殖（实测 -2/-3 后缀），
        # 累计 diff 与 cherry-pick 也就断了。path: selector 指向上一 attempt 的树。
        wt_arg = f"path:{reuse_worktree}" if reuse_worktree else "new-top-level"
        args = ["orchestration", "worker-start", "--task", task_id, "--agent", agent,
                "--worktree", wt_arg, "--repo", sel,
                "--base-branch", cfg["base"], "--name", name, "--json"]
        wt_pos = args.index("--worktree") + 1
        proc = self._run(*args, timeout=600)
        stale_trees: list[str] = []
        if proc.returncode != 0 and reuse_worktree:
            # 旧树已被清理或未注册：降级新建，不阻断重派；旧树留给清理流程收拾
            args[wt_pos] = "new-top-level"
            proc = self._run(*args, timeout=600)
            if proc.returncode == 0:
                stale_trees.append(reuse_worktree)
        if proc.returncode != 0:
            detail = ((proc.stderr or "") + (proc.stdout or "")).strip()
            if "agent-hooks-review-prompt" in detail:
                fail("worker 启动被 agent hooks 信任菜单阻塞（agent_readiness）："
                     "在 Orca worker 终端选择 'Trust all and continue' 后重新 dispatch；"
                     "信任一次后后续 worker 不再询问")
            probe = self._run("orchestration", "worker-list", "--json", timeout=120)
            live = "live" in (probe.stdout or "") if probe.returncode == 0 else False
            hint = ("；注意：worker-list 显示有 live worker，可能已在终端内启动，"
                    "检查其终端后再决定重派或接手") if live else ""
            fail(f"orchestration worker-start 失败：{detail[:300]}{hint}")
        wdata = self._ok_json(proc, "orchestration worker-start")
        dispatch_id, wt_path, wt_sel, branch = self._find_worker(wdata)
        info: dict = {
            "worker_handle": f"dispatch:{dispatch_id}",
            "orchestration_task": task_id,
            "worktree": wt_path,
            "worktree_selector": wt_sel,
            "branch": branch,
        }
        if stale_trees:
            info["stale_worktrees"] = stale_trees  # mypy：info 统一标 dict，值类型才兼容
        return info

    def _find_id(self, data: dict) -> str | None:
        result = data.get("result") or data
        for key in ("taskId", "task_id", "id"):
            if isinstance(result, dict) and result.get(key):
                return str(result[key])
        return None

    def _find_worker(self, data: dict) -> tuple[str, str, str, str]:
        """从 worker-start 回执提取 (dispatchId, worktree 路径, selector, 分支名)。

        真实回执形状：workspace = "<repoId>::<worktreePath>"（即 worktree selector）。"""
        result = data.get("result") or data
        blob = json.dumps(result, ensure_ascii=False)
        dispatch_id = None
        for key in ("dispatchId", "dispatch_id", "id"):
            if isinstance(result, dict) and result.get(key):
                dispatch_id = str(result[key])
                break
        wt_path = wt_sel = branch = ""
        m = re.search(r'"workspace"\s*:\s*"([^"]+)"', blob)
        if m:
            wt_sel = m.group(1)
            if "::" in wt_sel:
                wt_path = wt_sel.split("::", 1)[1]
        if not wt_path:
            m = re.search(r'"(?:worktreePath|path)"\s*:\s*"([^"]+)"', blob)
            if m:
                wt_path = m.group(1)
                wt_sel = f"path:{wt_path}"
        m = re.search(r'"(?:branch|branchName)"\s*:\s*"([^"]+)"', blob)
        if m:
            branch = m.group(1)
        if not dispatch_id or not wt_path:
            fail(f"worker-start 回执缺少 dispatchId/worktree 信息：{blob[:400]}")
        return dispatch_id, wt_path, wt_sel, branch

    def has_pending(self) -> bool | None:
        """check --peek：只读不标记，不影响随后的 check --wait。"""
        proc = self._run("orchestration", "check", "--peek", "--json", timeout=60)
        if proc.returncode != 0:
            return None
        try:
            data = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        return bool(self._extract_messages(data))

    def wait_message(self, timeout: int) -> dict:
        """check --wait：JSON 在 stdout，keepalive 在 stderr（不干扰解析）。

        批次里非协议消息（heartbeat/status）会被 check 标为已处理，
        因此落一行日志保持可追溯，不静默丢弃。escalation 是协议级信号，
        但排在协议头与 Rejected 之后——同批有协议消息时以协议消息为准。
        """
        proc = self._run("orchestration", "check", "--wait", "--timeout-ms", str(timeout * 1000),
                         "--json", timeout=timeout + 60)
        try:
            data = json.loads((proc.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"timed_out": True}
        msgs = self._extract_messages(data)

        def as_text(msg: dict) -> str:
            return "\n".join(x for x in (msg.get("subject"), msg.get("body")) if x)

        def escalation_event(m: dict) -> dict:
            payload = m.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    payload = {}
            payload = payload if isinstance(payload, dict) else {}
            return {"id": m.get("id") or m.get("messageId"),
                    "from": m.get("from") or m.get("from_handle") or "?",
                    "orchestration_task": payload.get("taskId"),
                    "orchestration_dispatch": payload.get("dispatchId"),
                    "stop_reason": payload.get("stopReason"),
                    "subject": str(m.get("subject") or "")[:200],
                    "body": str(m.get("body") or "")}

        # 协议消息优先：check 是消费式的，批内所有消息读完即失效；
        # escalation 若抢先 return，同批的 [FOREMAN:DONE]/[FOREMAN:ASK] 会被静默丢掉
        #（T-010 实测 ASK 与 escalation 只隔 11 秒，完全会同批到达）。
        for i, msg in enumerate(msgs):
            text = as_text(msg)
            if header_candidates(text):
                # 本批其余消息不会再出现，必须留档，不能静默丢
                rest = msgs[:i] + msgs[i + 1:]
                extra = []
                if rest:
                    self._log_unhandled(rest)
                    extra = [m.get("type") for m in rest]
                return {"id": msg.get("id") or msg.get("messageId"),
                        "instance": msg.get("from") or msg.get("sender") or "?",
                        "data": {"text": text, "from": msg.get("from") or "?"},
                        **({"batch_extra": extra} if extra else {})}

        # 通道拒收（例如 worker_done 缺 taskId）的 subject 会被加上 "Rejected " 前缀，
        # 协议头正则匹配不到；当成普通非协议消息跳过会让主管一直等到超时。
        rejected = [m for m in msgs if str(m.get("subject") or "").startswith("Rejected ")]
        if rejected:
            self._log_skipped(rejected)
            m = rejected[0]
            return {"rejected": {"id": m.get("id") or m.get("messageId"),
                                 "from": m.get("from"),
                                 "subject": str(m.get("subject") or "")[:200],
                                 "count": len(rejected)}}

        # Orca 的 escalation 没有 [FOREMAN:*] 头，但 payload 带 taskId/dispatchId/stopReason：
        # 这是"worker 结束回合未上报"的唯一权威信号，当普通消息跳过会让任务永远停在 running。
        # 批内没有协议消息才轮到它；同批其余消息（协议之外）留档 batch-unhandled.log。
        escalations = [m for m in msgs if str(m.get("type")) == "escalation"]
        if escalations:
            rest = [m for m in msgs if str(m.get("type")) != "escalation"]
            if rest:
                self._log_unhandled(rest)
            return {"escalation": escalation_event(escalations[0])}
        if msgs:
            self._log_skipped(msgs)
            return {"timed_out": True,
                    "skipped": [{"type": m.get("type"), "from": m.get("from"),
                                 "subject": (m.get("subject") or "")[:120],
                                 "payload": m.get("payload")} for m in msgs]}
        return {"timed_out": True}

    def _log_skipped(self, msgs: list[dict]) -> None:
        lines = []
        for m in msgs:
            lines.append(f"{now_iso()}\t{m.get('id') or m.get('messageId')}\t"
                         f"{m.get('type')}\t{m.get('from')}\t{(m.get('subject') or '')[:80]}")
        append_log(self.repo.logs_dir / "transport-skipped.log", "\n".join(lines))

    def _log_unhandled(self, msgs: list[dict]) -> None:
        """同批次里未被处理的消息（含协议消息）全文落盘，避免消费式读取丢数据。"""
        lines = [f"=== {now_iso()} {m.get('id') or m.get('messageId')} type={m.get('type')} "
                 f"from={m.get('from')}\n{m.get('subject') or ''}\n{m.get('body') or ''}"
                 for m in msgs]
        append_log(self.repo.logs_dir / "batch-unhandled.log", "\n".join(lines))

    def _extract_messages(self, data: dict) -> list[dict]:
        result = data.get("result") or data
        for key in ("messages", "items", "batch"):
            if isinstance(result, dict) and isinstance(result.get(key), list):
                return [m for m in result[key] if isinstance(m, dict)]
        if isinstance(result, list):
            return [m for m in result if isinstance(m, dict)]
        return []

    def workers(self, timeout: int = 120, run: str | None = None) -> list[dict]:
        """dispatch 列表（worker-list）；失败返回空表（检测用途，不 fail）。

        不传 run 时 Orca 用"当前 Run"，而当前 Run 未必是任务所属的那个（gate-list 踩过这个坑），
        对账一律显式传 run。
        """
        args = ["orchestration", "worker-list", "--json"]
        if run:
            args += ["--run", run]
        proc = self._run(*args, timeout=timeout)
        if proc.returncode != 0:
            return []
        data = cli_json(proc)
        res = data.get("result") or data
        rows = res.get("workers") if isinstance(res, dict) else None
        return [w for w in rows or [] if isinstance(w, dict)]

    def inbox(self, timeout: int = 60, limit: int = 100) -> list[dict]:
        """最近的编排消息（inbox 不支持 --run，只能取全局再本地按 run_id 过滤）。

        必须带 `--full`：不带时 JSON 里没有 `run_id`，无法按 run 隔离（实测）。
        """
        proc = self._run("orchestration", "inbox", "--json", "--full",
                         "--limit", str(limit), timeout=timeout)
        if proc.returncode != 0:
            return []
        return self._extract_messages(cli_json(proc))

    def gate_create(self, orchestration_task: str, question: str, options: list[str]) -> str:
        args = ["orchestration", "gate-create", "--task", orchestration_task,
                "--question", question, "--json"]
        if options:
            args += ["--options", json.dumps(options, ensure_ascii=False)]
        data = self._ok_json(self._run(*args, timeout=300), "orchestration gate-create")
        gate_id = self._find_id(data)
        if not gate_id:
            fail(f"gate-create 回执未找到 gate id：{json.dumps(data, ensure_ascii=False)[:300]}")
        return gate_id

    def gate_resolve(self, gate_id: str, resolution: str) -> dict:
        return self._ok_json(self._run("orchestration", "gate-resolve", "--id", gate_id,
                                       "--resolution", resolution, "--json", timeout=300),
                             "orchestration gate-resolve")

    def doctor_checks(self, repo: Repo, cfg: dict) -> list[dict]:
        checks: list[dict] = []
        checks.append({"name": "orca-cli", "ok": self.available(),
                       "detail": f"orca CLI 不可用（{self.bin}）" if not self.available() else f"orca={self.bin}",
                       "fix": "安装 Orca 或设置 ORCA_CLI_COMMAND" if not self.available() else ""})
        if self.available():
            # daemon 探活用 repo list：不依赖当前目录是否已注册 worktree
            proc = self._run("repo", "list", "--json", timeout=120)
            reachable = proc.returncode == 0
            repos_stdout = proc.stdout or ""
            checks.append({"name": "orca-daemon", "ok": reachable,
                           "detail": "Orca daemon 不可达" if not reachable else "daemon 可达",
                           "fix": "启动 Orca（orca open）" if not reachable else ""})
            rid = self.run_id()
            checks.append({"name": "orca-run", "ok": rid is not None,
                           "detail": "当前会话未绑定编排 Run" if rid is None else f"Run: {rid}",
                           "fix": "orca orchestration run-create --objective \"<目标>\" --json" if rid is None else ""})
            has_identity = bool(os.environ.get("ORCA_TERMINAL_HANDLE"))
            checks.append({"name": "orca-identity", "ok": has_identity,
                           "detail": "缺少 ORCA_TERMINAL_HANDLE：check/send 会报 no_active_sender_terminal，主管收不到信也无法回话"
                                     if not has_identity else "本会话有编排身份（可收发消息）",
                           "fix": "在 Orca 管辖的终端里启动主管会话" if not has_identity else ""})
            if rid is not None:
                registered = reachable and str(repo.root) in repos_stdout
                checks.append({"name": "orca-repo", "ok": registered,
                               "detail": "仓库未注册到 Orca" if not registered else "仓库已注册",
                               "fix": f"orca repo add --path {repo.root}" if not registered else ""})
            if reachable:
                rows = open_dispatches(repo)
                odd = reconcile_findings(repo, cfg, timeout=30, transport=self) if rows else []
                fails = [f for f in odd if f["level"] == "fail"]
                warns = [f for f in odd if f["level"] != "fail"]
                head = (fails[0]["task"] + "/" + str(fails[0]["dispatch"]) + " " + fails[0]["problem"]
                        if fails else (warns[0]["task"] + "/" + str(warns[0]["dispatch"]) + " "
                                       + warns[0]["problem"] if warns else ""))
                checks.append({"name": "orchestration-reconcile", "ok": not fails,
                               "detail": (f"{len(fails)} fail / {len(warns)} warn 与 Orca 状态不一致：{head}"
                                          if odd else
                                          f"{len(rows)} 个在途 dispatch 与 Orca 状态一致"),
                               "fix": "foreman.py reconcile 看明细（消息可能已被旁路消费）" if fails else ""})
        return checks

    def stop_prev_worker(self, repo: Repo, dispatch: dict) -> dict:
        """重派前结算上一 attempt：worker-stop（隔离）+ worker-release（关终端），不删 worktree/分支。

        两条都是本地 daemon 调用，30 秒足够；给 300 秒会让重派卡十分钟。
        """
        res: dict = {"notes": []}
        handle = str(dispatch.get("worker_handle") or "")
        if not handle.startswith("dispatch:"):
            return res
        did = handle.split(":", 1)[1]
        for cmd in ("worker-stop", "worker-release"):
            proc = self._run("orchestration", cmd, "--dispatch", did, "--json", timeout=30)
            if proc.returncode == 0:
                res["notes"].append(f"上一派工 {did} 已 {cmd}")
            else:
                res["notes"].append(f"上一派工 {did} {cmd} 未成功（已结算的会跳过，不影响重派）")
        return res

    def cleanup(self, repo: Repo, dispatch: dict) -> dict:
        res: dict = {"dispatch": dispatch.get("id"), "worktree_removed": None,
                     "branch_deleted": None, "worker_released": None, "notes": []}
        handle = str(dispatch.get("worker_handle") or "")
        if handle.startswith("dispatch:"):
            did = handle.split(":", 1)[1]
            proc = self._run("orchestration", "worker-release", "--dispatch", did, "--json", timeout=300)
            res["worker_released"] = proc.returncode == 0
            res["notes"].append(f"worker {did} 已 release" if proc.returncode == 0 else
                                f"worker {did} release 未成功（可能仍活；用 orca orchestration worker-stop 或 terminal close 兜底）")
        orch_task = dispatch.get("orchestration_task")
        if orch_task:
            proc = self._run("orchestration", "task-update", "--id", orch_task, "--status", "completed",
                             "--result", f"foreman {dispatch.get('id')} 已合并并清理", "--json", timeout=300)
            res["orchestration_task_settled"] = proc.returncode == 0
            res["notes"].append(f"orchestration task {orch_task} 已结算 completed" if proc.returncode == 0 else
                                f"orchestration task {orch_task} 结算失败（orca orchestration task-list 查看）")
        sel = dispatch.get("worktree_selector")
        if sel:
            proc = self._run("worktree", "rm", "--worktree", sel, "--force", "--delete-branch",
                             "--json", timeout=300)
            res["worktree_removed"] = proc.returncode == 0
            res["branch_deleted"] = proc.returncode == 0
            res["notes"].append(f"Orca worktree {sel} 已删（含分支）" if proc.returncode == 0 else
                                f"Orca worktree {sel} 删除失败（{(proc.stderr or proc.stdout or '').strip()[:120]}）；"
                                f"`orca worktree rm --worktree {sel} --force --delete-branch` 重试")
        return res


# ---------------------------------------------------------------- 消息与派工单


def worker_prompt(cfg: dict, task: dict, dispatch: dict, brief_path: Path) -> str:
    foreman = cfg["foreman_name"]
    head = (
        f"你是 vibe-foreman 的 worker，负责任务 {task['id']}（派工记录 {dispatch['id']}）。\n"
        f"1. 阅读并完整遵循仓库 AGENTS.md（若存在）与派工单 {brief_path}（注意：派工单在主仓库目录，不在本 worktree 内）。\n"
        "2. 只做派工单范围内的事；完成后在当前 worktree 提交，每个提交对应一件事，提交信息说明为什么。\n"
        f"3. 发 DONE 之前先自审，这是上报的前置条件：按派工单「自审」节的步骤做（机械四项、五轴、反证一次），"
        "任一条不过就先修，修完重跑，修完才发 DONE。DONE 正文带自审结论。\n"
    )
    if cfg.get("transport") == "orca":
        run_id = dispatch.get("run_id") or "<run_id>"
        proto = (
            f"4. 需要裁决时运行：orca orchestration send --to run:{run_id} --subject "
            f"'[FOREMAN:ASK] task={task['id']} dispatch={dispatch['id']}' "
            f"--body '<问题+选项+推荐项>'，然后结束回合等回复。\n"
            f"5. 自审通过后上报完成。Orca 的 worker_done 必须同时带 taskId 与 dispatchId，"
            f"缺任一个都会被拒（你会看到 'Rejected worker_done'，主管侧收不到任何东西）：先跑 "
            f"`orca orchestration worker-list --json`，取与你启动时一致那条记录的 taskId 和 dispatchId，再发："
            f"orca orchestration send --to run:{run_id} --type worker_done --outcome succeeded "
            f"--task-id <taskId> --dispatch-id <dispatchId> "
            f"--subject '[FOREMAN:DONE] task={task['id']} dispatch={dispatch['id']}' "
            f"--body '<摘要+改动文件+自审四项结论+验证命令与输出+分支提交>'，然后停止。"
            f"（放弃任务时 --outcome failed。万一仍被拒：同一条命令补 --task-id 重发，不要改正文。）\n"
            f"6. 卡住时发 --subject '[FOREMAN:ESCALATE] task={task['id']} dispatch={dispatch['id']}' "
            f"--body '<已尝试方案+阻塞点>'，然后停止。\n"
            "Orca 的协议头放在 --subject，只在协议头里写 task/dispatch，正文放 --body。\n"
            "回复会以 Orca 唤醒到达（\"You have N orchestration messages\"）；先 orca orchestration check --json 读取。\n"
            "唤醒消息只是叫你起来干活，不是任务终点：读到 ANSWER 后在同一回合继续实现，直到 DONE；"
            "读裁决不是回合终点，收到裁决后继续实现（或发新的 ASK/ESCALATE）。"
            "回合以不带工具调用的消息结束。\n"
            "不要用 orca orchestration ask / gate-create：那会在你自己的终端里阻塞，主管侧看不到，"
            "请示一律走上一条的 [FOREMAN:ASK]。\n"
        )
    else:
        proto = (
            f"4. 需要裁决时运行：hcom send @{foreman} --intent request --name <你的实例名> -- "
            f"'[FOREMAN:ASK] task={task['id']} dispatch={dispatch['id']} <问题+选项+推荐项>'，"
            f"然后结束回合等待回复。\n"
            f"5. 自审通过后上报完成：hcom send @{foreman} --intent request --name <你的实例名> -- "
            f"'[FOREMAN:DONE] task={task['id']} dispatch={dispatch['id']} <摘要+改动文件+自审四项结论+验证命令与输出+分支提交>'，"
            f"然后停止。\n"
            f"6. 卡住时发 '[FOREMAN:ESCALATE] task={task['id']} dispatch={dispatch['id']} <已尝试方案+阻塞点>'，"
            f"然后停止。\n"
            "回复会以 hcom 唤醒到达；读到 ANSWER 后在同一回合继续实现，直到 DONE。"
            "读裁决不是回合终点，收到裁决后继续实现（或发新的 ASK/ESCALATE）。"
            "回合以不带工具调用的消息结束。\n"
            "<你的实例名> 用你启动时 [HCOM SESSION] bootstrap 里告知的名字；不要用本段文字里的任何名字。\n"
        )
    return head + proto + ("红线：不 merge、不 push、不删分支、不跨范围改动、不提交密钥；"
                           "不写 docs/memory/ 与 docs/progress/（主管独占）；"
                           "派工单或裁决口径有歧义先发 ASK 列选项与推荐项，不许猜着做。"
                           "消息一律走所选编排通道，首行必须带上面的协议头（Orca 放 --subject，hcom 放正文首行）。")


def brief_text(cfg: dict, task: dict) -> str:
    base = cfg.get("base") or "main"
    scope = "\n".join(f"- {s}" for s in task.get("scope", [])) or "- 全库（谨慎）"
    orca = cfg.get("transport") == "orca"
    dispatches = task.get("dispatches") or []
    run_id = (dispatches[-1].get("run_id") if dispatches else None) or "<run_id>"
    where = (f"上报目标：Orca run:{run_id}（协议头放 --subject，正文放 --body）" if orca
             else f"上报目标：hcom @{cfg['foreman_name']}（协议头放消息正文首行）")
    deps_list = task.get("depends_on") or []
    deps = (f"\n前置任务（已完成、产物已合进 {base}）：" + "、".join(deps_list) + "\n"
            ) if deps_list else ""
    items = [it for it in (task.get("items") or []) if it.get("accept")]
    items_block = ""
    if items:
        rows = []
        for i, it in enumerate(items, start=1):
            title = it.get("title") or f"子项 {i}"
            rows.append(f"{i}. {title}\n   - 验收：`{it['accept']}`")
        items_block = ("\n## 子项（按顺序做，每项一个 commit，逐项跑完再下一项）\n\n"
                       + "\n".join(rows) + "\n\n全部做完再发 DONE，DONE 正文列出每个子项对应的 commit。\n")
    notes = task.get("retry_notes") or []
    # 第几次尝试以 task["attempts"] 为准（brief 在 attempts 落盘后生成）；原先写 attempts+1，重派时多算一次
    attempt_no = task.get("attempts") or (len(dispatches) if dispatches else 0) or 1
    infra_last = bool(dispatches and dispatches[-1].get("infra"))
    label = f"第 {attempt_no} 次尝试" + ("（主管侧修正重跑，不计入尝试次数）" if infra_last else "")
    retry = (f"\n## 重派说明（{label}）\n\n上一次之后主管改了：{notes[-1]['note']}\n") if notes else ""
    # 换树重派（Orca 复用旧树失败降级新建、或旧树已被清）时，前几次尝试的提交不在新树里。
    # 不点名就等于让 worker 以为「这是同一件事的第三次」，从零重做（2026-11-16 实测 w-T-055-a3）。
    prev_tree = str(dispatches[-2].get("worktree") or "") if len(dispatches) >= 2 else ""
    prev_branch = str(dispatches[-2].get("branch") or "") if len(dispatches) >= 2 else ""
    cur_tree = str(dispatches[-1].get("worktree") or "") if dispatches else ""
    carried = ""
    if prev_tree and prev_branch and prev_tree != cur_tree:
        carried = (f"\n## 上一 attempt 的成果不在你这棵树里\n\n"
                   f"本次是新建的空树（基于 {base}）。前 {task['attempts']} 次尝试的提交在分支 "
                   f"`{prev_branch}` 上，先 `git log --oneline {base}..{prev_branch}` 看清已做了什么，"
                   f"要延续就 `git cherry-pick` 过来，不要从零重做。\n")
    proto_head = ("`--subject` 必须是 `[FOREMAN:<TYPE>] task={tid} dispatch=<dispatch-id>`"
                  if orca else
                  "消息正文首行必须是 `[FOREMAN:<TYPE>] task={tid} dispatch=<dispatch-id>`")
    related = task.get("related_decisions") or []
    if related:
        dec_block = ("\n## 相关决策（动手前先读）\n\n"
                     + "\n".join(f"- {d}" for d in related) + "\n")
    else:
        dec_block = ("\n## 相关决策（动手前先读）\n\n"
                     "主管未预填：动手前按本单范围涉及的模块 grep `docs/decisions/README.md`，"
                     "命中的展开读，无命中继续。\n")
    relations = task.get("relations") or ""
    rel_block = ""
    if relations:
        rel_block = ("\n## 关系说明（跨边界改动）\n\n"
                     "五项：上游（权威源）/ 下游（消费者）/ 不变量（两端共同保持什么）/ "
                     "时序与归属（谁先写、谁独占、何时可见）/ 链路验收（用什么输入验证到最终消费者）。\n\n"
                     f"{relations}\n")
    return f"""# 派工单 {task['id']}：{task['title']}

- 派工时间：{now_iso()}
- worker agent：{task.get('agent') or "（dispatch 时按主管会话决定，未定则用 config 兜底）"}
- {where}

## 目标与背景

{task.get('goal', task['title'])}
{f"规格文档：{task['spec']}" if task.get("spec") else ""}

## 范围（只允许改动以下路径）

{scope}
{deps}
{items_block}{f"## 补充说明\\n\\n{task['notes']}\\n" if task.get("notes") else ""}{retry}{carried}{rel_block}{dec_block}## 完成定义（验收命令，完成后必须在 worktree 内真实跑过）

下面是主要证据，不是完成的全部定义：目标达成 + 已知偏差留痕就算完成。带遗留项交付是正常完成，
照实列；遮挡遗留或把偏差说成通过才算没完成。

```bash
{task.get('acceptance') or '（主管尚未定义；开工前先通过 ASK 索要）'}
```

## 自审（发 DONE 之前必须做，修完再上报）

**第一步：机械四项。** 在 worktree 内逐条自查，任一条不通过就先修，修完重跑：

```bash
git diff {base}...HEAD --stat    # 改动面是否都在范围内
git diff {base}...HEAD           # 通读每一行：无调试残留、无注释掉的代码、无密钥
```

- 范围：`git diff --name-only {base}...HEAD` 的每个文件都在上面的范围清单里。
- 验收：上面的验收命令重跑通过，命令与输出原文贴进 DONE。
- 无跳过：没有删测试、没有 skip/only、没有 `--no-verify`。
- 无密钥：diff 里没有 token/key/password 字面量。

**第二步：五轴过一遍自己的 diff。** 每条都要能给出结论，不能写"应该没问题"：

- 正确性：空值/0/超长/并发这类边界；错误路径而不只是顺利路径；测试测的是行为不是实现细节。
- 可读性：命名说得出意图；控制流不绕弯；没有为"以后可能用"加的抽象；没有注释掉的死代码。
- 架构：跟着所在目录的既有模式与命名；特性逻辑没有塞进共用模块；没有近重复的既有工具可用；外部输入的形态判断只许在归一层，消费点第二次猜同一字段的形状即违规。
- 安全：外部输入在边界校验；密钥/凭据不进代码与日志；SQL 参数化。
- 性能：没有 N+1、无界循环、每帧新建大对象。

**第三步：反证一次（改了逻辑才做）。** 先看本次 diff 有没有动条件表达式、断言、边界比较、错误分支；动了就把一个新增条件取反（或删一条断言）跑测试：仍全绿说明缺测试，补上再继续；确认转红后还原。纯文档、文案、常量、重命名、注释的改动免做，DONE 里写一行「无逻辑改动，反证豁免」。拿不准就做。

**第四步：大改动跑质量工具。** 先算改动量：`git diff {base}...HEAD --numstat | awk '{{a+=$1+$2}} END {{print a+0}}'`。大于 300 就跑，把结果贴进 DONE：

```bash
~/tools/crapper/crapper <改动文件>    # 圈复杂度与 CRAP 分
~/tools/dryer/dryer <改动文件>        # 重复片段
```

跑不起来就贴报错原因，不阻断上报；手搓替代要说明为什么。

**结果要消费，不是贴完就算**：crapper 里 CRAP > 30 的函数，如果出现在你这次的 diff 里，二选一——拆分它，
或在 DONE 里写一句为什么这次不拆（例如「只改了一行常量，没碰分支」）。dryer 的候选同理：合并，或说明为什么
两段相似代码是不同概念。只贴数字不作处理，视为自审未完成。

**DONE 正文必须带：** 机械四项结论 + 五轴结论 + 反证结果（取反了什么、哪条测试转红）；带偏差继续的每一处（门名 + 三问怎么判的）；修复或补缺类任务再附一行：症状由哪个机制产出、该机制在现行设计下是否仍该存在；改动超 300 行时附质量工具输出。
遗留项写成可直接派单的形态：改哪、验收命令是什么，各一行。每条结论标严重度——`必须改`（不改不合并）/ `建议`（可另开任务）。主管会独立复跑同样的检查与反证，不采信自报。

## 协议

{proto_head.format(tid=task['id'])}，
TYPE 取 ASK / DONE / ESCALATE。请示用 ASK（附问题、选项、推荐项），等 ANSWER；
完成用 DONE（附摘要、改动文件、验证命令与输出、分支/提交）；卡住用 ESCALATE。

## 红线

- 只改范围内文件；不 merge、不 push、不删分支、不跨范围改动。
- 不提交密钥；不跳过测试；遵循仓库 AGENTS.md 与 Ask-first 清单。
- 不写 `docs/memory/`、不写 `docs/progress/`：会话态与竣工单由主管独占写入；你的结论写进 DONE 正文。
- 发现影响面超出本单范围 → 发 ASK 附影响面清单，不许自行越界。
- 既有守卫（校验/门/断言）挡路时先判影响面：这次失败会改变下游产物吗？会产生用户可见的错误结果吗？
  会掩盖另一个真实缺陷吗？三问全否就记一行偏差后继续，不停工等裁决。指不出真实故障、或条件里只有当次
  输入字面量的守卫按噪声记一行，不跟着扩兼容层。安全、数据破坏、不可逆动作不受三问保护，仍然停下。
- 派工单、裁决、验收口径有任何不确定 → 发 ASK 列选项与推荐项，不许猜。把推论当事实用（「大概是这个
  意思」）即违规。
"""


# ---------------------------------------------------------------- 命令：doctor


DECISION_ENTRY_LINE = re.compile(r"^- \d{4}-\d{2}-\d{2}")
DECISION_LINK = re.compile(r"\]\(([^)]+\.md)(?:#[^)]*)?\)")


def _decision_entries(readme: Path) -> list[str]:
    """索引条目文本：`- YYYY-MM-DD` 开头的行 + 其后的缩进续行（长条目折行时链接落在续行）。"""
    entries: list[str] = []
    for line in readme.read_text(encoding="utf-8").splitlines():
        if DECISION_ENTRY_LINE.match(line):
            entries.append(line)
        elif entries and line[:1] in (" ", "\t") and line.strip():
            entries[-1] += line
    return entries


def resource_leaks(repo: Repo) -> list[dict]:
    """已完成任务仍占着资源（worktree 目录存在 / cleanup 记录失败）的清单。

    资源泄漏只会发生在「合并后」：completed 是终态，不会再有人回头看它，
    所以必须由体检主动查，否则树和分支会一直占着磁盘与 git 元数据。
    """
    leaks: list[dict] = []
    for base in (repo.archive_dir, repo.tasks_dir):
        if not base.is_dir():
            continue
        for p in sorted(base.glob("*/task.json")):
            task = read_json(p)
            if task.get("status") != "completed":
                continue
            for d in task.get("dispatches") or []:
                wt = str(d.get("worktree") or "")
                if wt and Path(wt).exists():
                    leaks.append({"task": task["id"], "dispatch": d.get("id"),
                                  "problem": f"worktree 仍在：{wt}",
                                  "hint": f"git worktree remove --force {wt}；"
                                          f"Orca 托管树用 orca worktree rm --worktree <selector> --force --delete-branch"})
            cleanup = task.get("cleanup") or {}
            bad = [k for k in CLEANUP_RESULT_KEYS if cleanup.get(k) is False]
            if bad:
                leaks.append({"task": task["id"], "dispatch": cleanup.get("dispatch"),
                              "problem": f"清理未完成：{', '.join(bad)}",
                              "hint": " ".join(cleanup.get("notes") or [])[:200]})
    return leaks


def decisions_index_report(decisions_dir: Path) -> dict:
    """决策索引与实际文件的双向核对：孤儿（文件未登记）与死链（索引指向不存在）。

    只认以 `- YYYY-MM-DD` 开头的条目：头部格式示例与说明文字不算。链接按 README 所在
    目录解析相对路径（`file.md#节` 与 `../design/x.md` 都算有效登记），同一文件被多条
    条目引用合法（追记行各带一句改动说明）。一条条目都解析不出时单独报 unreadable，
    不把全部文件说成"未登记"。
    """
    files = {p.name for p in decisions_dir.glob("*.md")} - {"README.md", "_template.md"}
    readme = decisions_dir / "README.md"
    if not readme.exists():
        return {"missing_index": True, "unreadable": False, "files": len(files),
                "entries": 0, "orphans": [], "dead": []}
    entries_text = _decision_entries(readme)
    if not entries_text:
        # 新项目就是空索引：0 条条目 + 0 份决策是正常态；有决策却解析不出才是格式问题
        return {"missing_index": False, "unreadable": bool(files), "files": len(files),
                "entries": 0, "orphans": [], "dead": []}
    base = readme.parent.resolve()
    entries, dead, linked = 0, [], set()
    for text in entries_text:
        for raw in DECISION_LINK.findall(text):
            target = raw.strip()
            entries += 1
            resolved = (base / target).resolve()
            if not resolved.exists():
                dead.append(target)
            elif resolved.parent == base:
                linked.add(resolved.name)
    return {"missing_index": False, "unreadable": False, "files": len(files), "entries": entries,
            "orphans": sorted(files - linked), "dead": sorted(set(dead))}


def cmd_reconcile(args: argparse.Namespace) -> int:
    """对账：把在途任务与 Orca 的权威状态比对，报出状态机漏掉的事实。"""
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    findings = reconcile_findings(repo, cfg, timeout=args.timeout)
    fails = [f for f in findings if f["level"] == "fail"]
    rows = open_dispatches(repo)
    skipped = bool(rows) and not any(orca_dispatch_key(r["record"]) for r in rows)
    if args.json:
        print(json.dumps({"ok": not fails, "open_dispatches": len(rows), "skipped": skipped,
                          "findings": findings}, ensure_ascii=False, indent=2))
    else:
        orca_rows = [r for r in rows if orca_dispatch_key(r["record"])]
        if not rows:
            print("没有在途 dispatch，无需对账")
        elif not orca_rows:
            print(f"跳过：{len(rows)} 个在途 dispatch 都不是 Orca 派的（hcom 通道没有可比对的权威状态）")
        elif not findings:
            print(f"对账通过：{len(orca_rows)} 个 Orca 在途 dispatch 与通道状态一致")
        for f in findings:
            print(f"[{'FAIL' if f['level'] == 'fail' else 'WARN'}] {f['task']}/{f['dispatch']} {f['problem']}")
            if f.get("hint"):
                print(f"       → {f['hint']}")
        if fails:
            print(f"\n{len(fails)} 条分歧需要人工处置（消息可能已被旁路消费，用 events 收信、check --peek 排查）")
    return EXIT_ERROR if fails else EXIT_OK


QUALITY_TOOLS = ("crapper", "dryer", "mutator")


def quality_tools_status(home: Path | None = None) -> list[dict]:
    """可选质量门槛工具的安装状态。装在机器级 ~/tools/<name>/<name>，或 PATH 里。

    它们不是项目依赖（属 AGENTS.md §4 的系统级依赖），缺了只 warn：按人工判据走。
    """
    base = home if home is not None else Path.home()
    out = []
    for name in QUALITY_TOOLS:
        local = base / "tools" / name / name
        found = local.exists() or shutil.which(name) is not None
        out.append({"name": name, "found": found, "path": str(local)})
    return out


def cmd_doctor(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    checks: list[dict] = []

    def check(name: str, ok: bool, detail: str, fix: str, level: str | None = None) -> None:
        # level 三态：ok / warn / fail。warn 不进返回码（可选门槛缺失不该挡初始化）。
        checks.append({"name": name, "ok": ok, "detail": detail, "fix": fix,
                       "level": level or ("ok" if ok else "fail")})

    git_ok = shutil.which("git") is not None
    check("git", git_ok, "PATH 中未找到 git" if not git_ok else "git 可用",
          "安装 git" if not git_ok else "")
    is_repo = git_ok and repo.is_git_repo()
    check("git-repo", is_repo, f"{repo.root} 不是 git 仓库" if not is_repo else f"{repo.root}",
          "在 git 仓库根目录运行" if not is_repo else "")
    cfg = repo.load_or_default_config()
    if is_repo:
        branch = repo.current_branch()
        # 空 HEAD 仓库里分支还没出生，rev-parse 必然失败：与当前分支同名即视为就绪
        base_ok = (repo.git_try("rev-parse", "--verify", cfg["base"]).returncode == 0
                   or cfg["base"] == branch)
        check("base-branch", base_ok, f"base 分支 {cfg['base']} 不存在" if not base_ok else f"base={cfg['base']}",
              f"init --base <分支> 修正（当前分支 {branch}）" if not base_ok else "")
        clean = repo.is_clean()
        check("worktree-clean", clean, "工作区有未提交改动" if not clean else "工作区干净",
              "先提交或 stash" if not clean else "")
        ignored = repo.git_try("check-ignore", "-q", ".vibe").returncode == 0
        check("state-ignored", ignored,
              ".vibe 未被忽略（init 会写入 .git/info/exclude）" if not ignored else ".vibe 已忽略",
              "运行 init" if not ignored else "")
        cfg_docs = docs_paths(cfg)
        progress_ok = (repo.root / cfg_docs["progress"]).is_dir()
        check("docs-progress", progress_ok,
              f"{cfg_docs['progress']} 不存在（竣工单无落点，先跑 vibe-base 初始化）" if not progress_ok
              else cfg_docs["progress"],
              "用 vibe-base 技能初始化项目骨架" if not progress_ok else "")

    transport_name, transport_source = resolve_transport(repo, cfg)
    cfg = dict(cfg, transport=transport_name)
    transport = make_transport(repo, cfg)
    for c in transport.doctor_checks(repo, cfg):
        check(c["name"], c["ok"], c["detail"], c["fix"])
    ctx = detect_orca_context(repo, cfg)
    check("runtime", True,
          ("Orca 终端（worker "
           f"{ctx['worker_dispatch']}，不能跑控制面）") if ctx["worker_dispatch"]
          else ("Orca 终端（主管会话）" if ctx["in_orca"] and ctx["terminal_live"]
                else ("Orca 终端句柄失效" if ctx["in_orca"] else "非 Orca 托管终端（走 hcom 通道）")),
          "")
    detected = detect_session_agent()
    check("session-agent", True,
          f"主管会话识别为 {detected}（worker 默认用它）" if detected
          else "未识别主管会话 agent（/proc 与环境标记都没命中）→ worker 用 config 兜底",
          "")
    # 治理预算：把"定期自查"变成每次体检都能看到的一条（预算值即模板契约，见 AGENTS.md §5）
    agents_md = repo.root / "AGENTS.md"
    if agents_md.exists():
        text = agents_md.read_text(encoding="utf-8")
        lines = text.splitlines()
        detail = (f"{len(lines)} 行（预算 {AGENTS_BUDGET_LINES}）/ 共 {len(text)} 字符"
                  f"（预算 {AGENTS_BUDGET_TOTAL}）")
        if len(lines) > AGENTS_BUDGET_LINES or len(text) > AGENTS_BUDGET_TOTAL:
            check("governance-budget", False, detail + "：超预算先修剪，别压缩措辞",
                  "删「读代码即可获知」的条目，或把细节挪进 docs/governance/")
        else:
            decisions = len({p.name for p in (repo.root / docs_paths(cfg)["decisions"]).glob("*.md")}
                            - {"README.md", "_template.md"})
            due = "，考虑跑一次复盘（governance-review.md）" if decisions >= 20 else ""
            check("governance-budget", True, f"{detail}；决策 {decisions} 条{due}", "")
    # 记忆档预算：写之前就要看得见剩余额度，超了要指出该删哪一节
    mem_dir = repo.root / str((cfg.get("docs") or {}).get("memory") or "docs/memory")
    mem_reports: list[str] = []
    mem_ok = True
    mem_fix = ""
    for fname, (budget_lines, budget_chars) in MEMORY_BUDGETS.items():
        path = mem_dir / fname
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        used_lines, used_chars = len(text.splitlines()), len(text)
        if used_lines > budget_lines or used_chars > budget_chars:
            mem_ok = False
            sections = memory_sections(text)
            name, sec_lines, sec_chars = max(sections, key=lambda s: s[2]) if sections else ("(空)", 0, 0)
            mem_reports.append(
                f"{fname} 超 {max(used_lines - budget_lines, 0)} 行 / "
                f"{max(used_chars - budget_chars, 0)} 字符，最大节「{name}」{sec_lines} 行 / {sec_chars} 字符")
            mem_fix = (f"先删「{name}」节里能按序淘汰的：已完成 → 已失效运行态 →"
                       "已有权威出处的摘要（留指针）→ 最后才压缩措辞；溢出内容迁移到 docs/progress/，不靠压缩腾空间")
        else:
            mem_reports.append(f"{fname} 剩余 {budget_lines - used_lines} 行 / {budget_chars - used_chars} 字符")
    if mem_reports:
        check("memory-budget", mem_ok, "；".join(mem_reports), mem_fix)
    # 可选质量门槛：缺失只 warn（工具属系统级依赖，不装也能按人工判据走）
    tools = quality_tools_status()
    missing = [t["name"] for t in tools if not t["found"]]
    if missing:
        check("quality-tools", True,
              f"未装 {' / '.join(missing)}（可选门槛，缺了按人工判据检查）",
              f"可选：git clone https://github.com/unclebob/{missing[0]} ~/tools/{missing[0]}，"
              "首次运行自建 venv；命令与阈值见 docs/governance/coding-discipline.md",
              level="warn")
    else:
        check("quality-tools", True, "crapper / dryer / mutator 可用", "")

    # 资源泄漏：completed 是终态，没人会回头看，只能靠体检
    leaks = resource_leaks(repo)
    if leaks:
        check("resource-leaks", False,
              f"{len(leaks)} 处资源未释放：" +
              "；".join(f"{x['task']}/{x.get('dispatch') or '-'} {x['problem']}" for x in leaks[:3]),
              "按 hint 手工清理（合并后残留的 worktree / 分支 / worker）；资源不回收会一直占磁盘")
    else:
        check("resource-leaks", True, "已完成任务无 worktree/分支残留", "")

    # 决策索引：新建即登记（§6），索引指向不存在文件 = 索引在说谎
    decisions_dir = repo.root / docs_paths(cfg)["decisions"]
    if not decisions_dir.is_dir():
        check("decisions-index", False,
              f"{docs_paths(cfg)['decisions']} 不存在（决策库是权威记录，缺了等于没有决策史）",
              "用 vibe-base 技能初始化项目骨架")
    else:
        rep = decisions_index_report(decisions_dir)
        if rep["missing_index"]:
            check("decisions-index", False,
                  f"{docs_paths(cfg)['decisions']}/README.md 不存在（索引是决策的唯一可查面）",
                  "按 docs/decisions/_template.md 建索引并逐条登记")
        elif rep["unreadable"]:
            check("decisions-index", False,
                  f"索引里没有可识别的条目（{rep['files']} 份决策一份也没解析到）：条目须以 "
                  "`- YYYY-MM-DD｜…` 开头",
                  "把条目改成 `- YYYY-MM-DD｜模块｜[标题](文件名.md)｜状态` 格式")
        elif rep["orphans"] or rep["dead"]:
            parts = []
            if rep["orphans"]:
                parts.append(f"{len(rep['orphans'])} 份未登记：{'、'.join(rep['orphans'][:3])}")
            if rep["dead"]:
                parts.append(f"{len(rep['dead'])} 条索引指向不存在的文件：{'、'.join(rep['dead'][:3])}")
            check("decisions-index", False, "；".join(parts),
                  "新建决策即登记进 docs/decisions/README.md；死链删掉或补文件")
        else:
            check("decisions-index", True,
                  f"{rep['entries']} 条索引 / {rep['files']} 份文件，双向一致", "")

    levels = [c.get("level") or ("ok" if c["ok"] else "fail") for c in checks]
    ok = "fail" not in levels
    marks = {"ok": "OK ", "warn": "WARN", "fail": "FAIL"}
    emit(args, {"ok": ok, "transport": transport_name, "transport_source": transport_source,
                "checks": checks},
          f"transport：{transport_name}（{transport_source}）\n"
          + "\n".join(f"[{marks.get(level, 'FAIL')}] {c['name']}: {c['detail']}"
                       + (f"（{c['fix']}）" if c["fix"] else "")
                       for c, level in zip(checks, levels))
          + f"\n结果：{'就绪' if ok else '存在问题，按提示处理后重试'}"
          + (f"（{levels.count('warn')} 条提示）" if "warn" in levels else ""))
    return EXIT_OK if ok else EXIT_ERROR


# ---------------------------------------------------------------- 命令：init


def cmd_init(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    if not repo.is_git_repo():
        fail(f"{repo.root} 不是 git 仓库")
    if (repo.root / ".foreman").exists() and not repo.foreman.exists():
        fail("检测到旧版 .foreman/：本版本过程态改为 .vibe/；确认无在跑任务后 `mv .foreman .vibe` 再重试")
    for d in (repo.foreman, repo.tasks_dir, repo.worktrees_dir, repo.archive_dir, repo.logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    before = read_json(repo.config_path) if repo.config_path.exists() else None
    cfg = repo.load_or_default_config()
    if before is None:
        # 只在新仓库上挑名字：已有配置不静默改名（改错更难查，doctor 会提示）
        picked_name, picked_tag = pick_foreman_names(repo, cfg.get("hcom_bin", "hcom"))
        if not args.foreman_name:
            cfg["foreman_name"] = picked_name
        if not args.tag:
            cfg["tag"] = picked_tag
    if args.tag:
        cfg["tag"] = args.tag
    if args.base:
        cfg["base"] = args.base
    if args.agent:
        cfg["default_agent"] = args.agent
    if args.transport:
        if args.transport not in ("hcom", "orca", "auto"):
            fail("--transport 只支持 hcom / orca / auto")
        cfg["transport"] = args.transport
    if args.foreman_name:
        cfg["foreman_name"] = args.foreman_name
    if cfg != before:
        write_json(repo.config_path, cfg)

    exclude = repo.root / ".git" / "info" / "exclude"
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    # .vibe 必须忽略；BUILD_NOISE 是 merge 复跑验收会在主仓库留下的产物，
    # 不忽略会让下一个任务的 merge 被「工作区不干净」挡住（E2E 实测）。
    added = [x for x in [".vibe", *BUILD_NOISE] if x not in lines]
    if added:
        write_text(exclude, "\n".join([*lines, *added]) + "\n")

    ignored = repo.git_try("check-ignore", "-q", ".vibe").returncode == 0
    if not ignored:
        fail("写入 .git/info/exclude 后 .vibe 仍未被忽略，请手工检查")
    shown = cfg.get("transport") or "auto（在 Orca 终端→orca，否则 hcom）"
    emit(args, {"ok": True, "config": cfg, "base": cfg["base"],
                "transport": cfg.get("transport") or "auto"},
         f"init 完成：base={cfg['base']}，transport={shown}，默认 worker agent={cfg['default_agent']}"
         f"（session 优先，见 docs/governance/orchestration.md），.vibe/ 已忽略（幂等，未覆盖已有配置）\n"
         f"docs 落点：progress={docs_paths(cfg)['progress']} decisions={docs_paths(cfg)['decisions']}")
    return EXIT_OK


# ---------------------------------------------------------------- 命令：task


def parse_depends_on(values: list[str] | None) -> list[str]:
    """--depends-on 可重复、可逗号分隔；去重保序。"""
    out: list[str] = []
    for raw in values or []:
        for part in str(raw).split(","):
            item = part.strip()
            if item and item not in out:
                out.append(item)
    return out


def cmd_task_new(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    assert_coordinator(repo, effective_config(repo))
    cfg = effective_config(repo)
    task_id = repo.next_task_id()
    items, items_acceptance = build_items(args.item, args.accept)
    notes_out = []
    if not items_acceptance:
        notes_out.append("注意：未定义验收命令，dispatch 前用 task set-acceptance 补上")
    if items:
        notes_out.append(f"{len(items)} 个子项逐项验收")
    notes_out.append("范围自检：goal 里提到的每个落点都在 --scope 里吗？漏了 worker 只能撞 scope 门发 ASK，"
                     "比事先扩范围贵一轮（2026-11-16 实测两单）")
    notes_out.append("关系自检：跨模块/共享资源/权威源或契约/提示词技能/跨副本，任一命中就用 --relations 写五项"
                     "（上游、下游、不变量、时序与归属、链路验收）；都不命中就不写")
    for acc in [*(a for a in (args.accept or [])), *([items_acceptance] if items_acceptance else [])]:
        hint = shell_hint(acc)
        if hint:
            notes_out.append(f"验收命令含 shell 语法：{hint}")
            break
    items_note = "；".join(notes_out)
    task = {
        "id": task_id,
        "title": args.title,
        "slug": slugify(args.title),
        "spec": args.spec,
        "agent": args.agent,  # None = dispatch 时按主管会话决定
        "scope": parse_scopes(args.scope),
        "acceptance": items_acceptance,
        "items": items,
        "notes": args.notes,
        "relations": args.relations,
        "related_decisions": list(args.decisions or []),
        "goal": args.goal or args.title,
        "depends_on": parse_depends_on(args.depends_on),
        "docs": {"progress": None, "decisions": []},
        "status": "ready" if items_acceptance else "pending",
        "attempts": 0,
        "dispatches": [],
        "asks": [],
        "gates": [],
        "decisions": [],
        "review": None,
        "merge": None,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "log": [{"at": now_iso(), "event": "created", "detail": f"task new：{args.title}"}],
    }
    tdir = repo.task_dir(task_id)
    task["docs"]["progress"] = progress_rel_for(cfg, task)
    write_json(tdir / "task.json", task)
    write_text(tdir / "brief.md", brief_text(cfg, task))
    emit(args, {"id": task_id, "status": task["status"], "dir": str(tdir)},
         f"已创建 {task_id}（{task['status']}）：{tdir}\n{items_note}")
    return EXIT_OK


def cmd_task_set_acceptance(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    assert_coordinator(repo, effective_config(repo))
    task = repo.load_task(args.task_id)
    hint = shell_hint(args.accept)
    if hint:
        print(f"警告：{hint}")
    task["acceptance"] = args.accept
    task["items"] = []  # 单条命令替换掉子项清单，避免两份验收口径打架
    if task["status"] == "pending":
        repo.set_status(task, "ready")
        repo.log_task(task, "ready", f"定义验收命令：{args.accept}")
    repo.save_task(task)
    write_text(repo.find_task_dir(task["id"]) / "brief.md", brief_text(repo.config(), task))
    emit(args, {"id": task["id"], "status": task["status"], "acceptance": args.accept},
         f"{task['id']} 验收命令已设为：{args.accept}（状态 {task['status']}）")
    return EXIT_OK


def cmd_task_unblock(args: argparse.Namespace) -> int:
    """人工解锁 blocked → failed。blocked 是交人不是死端：判明根因后从这里回到可重派。

    原因必填并进 task.log（审计不缺口）。--reset-attempts 重置阶梯计数，只给
    「人工判明根因、需要重新走满三次」的场合用。
    """
    repo = Repo(Path(args.repo))
    assert_coordinator(repo, effective_config(repo))
    task = repo.load_task(args.task_id)
    if task["status"] != "blocked":
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有 blocked 可解锁")
    if args.reset_attempts:
        task["attempts"] = 0
        note = f"人工解锁并重置重派计数：{args.reason}"
    else:
        note = f"人工解锁：{args.reason}"
    repo.set_status(task, "failed")
    repo.log_task(task, "failed", note)
    repo.save_task(task)
    emit(args, {"id": task["id"], "status": "failed", "attempts": task["attempts"]},
         f"{task['id']} 已解锁为 failed（重派须带 --retry-note）：{note}")
    return EXIT_OK


def cmd_task_abandon(args: argparse.Namespace) -> int:
    """放弃当前派工（worker 死亡/不可恢复），置 failed 以便重派或交人类。"""
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in {"dispatched", "running", "waiting_answer", "waiting_human", "review"}:
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有 worker 活动阶段可 abandon")
    if task["attempts"] >= repo.config().get("max_attempts", 3):
        repo.set_status(task, "blocked")
    else:
        repo.set_status(task, "failed")
    repo.log_task(task, task["status"], f"主管放弃本派工：{args.reason}")
    dispatch = task["dispatches"][-1] if task["dispatches"] else None
    if task["status"] == "blocked" and dispatch:
        # blocked 不会再重派：worktree 与 worker 留着就是永久泄漏
        repo.save_task(task)  # 先落盘，清理失败不影响状态
        cleaned = make_transport(repo, cfg).cleanup(repo, dispatch)
        task["cleanup"] = dict(cleaned, at=now_iso())
        # 前几次 attempt 的树同样没用了：只清最后一次就是泄漏（T-027 三次 attempt 留了两棵）。
        # cleanup 没删干净时（worktree_removed=False）最后一次的树也残留，交给 stale 一并兜底。
        stale = remove_stale_attempts(
            repo, task, dispatch.get("id", ""),
            keep_worktree=(Path(dispatch["worktree"])
                           if dispatch.get("worktree") and cleaned.get("worktree_removed") is not False
                           else None),
            keep_branch=dispatch.get("branch") or "")
        if stale:
            task["cleanup"]["stale_attempts"] = stale
        repo.log_task(task, "cleaned", "; ".join(cleaned.get("notes") or []) or "无清理动作")
    elif dispatch:
        repo.log_task(task, "cleanup-skipped",
                      f"worktree {dispatch.get('worktree')} 保留待重派复用；"
                      f"worker {dispatch.get('worker_handle')} 若仍存活需手工 stop")
    repo.save_task(task)
    tail = ("尝试次数已用尽，交人类解锁后再 dispatch；资源已清理" if task["status"] == "blocked"
            else f"可 dispatch 重派（尝试 {task['attempts']}/{repo.config().get('max_attempts', 3)}），"
                 "worktree 保留复用")
    emit(args, {"id": task["id"], "status": task["status"], "reason": args.reason,
                "cleanup": task.get("cleanup")},
         f"{task['id']} 已放弃本派工（{args.reason}）→ {task['status']}；{tail}")
    return EXIT_OK


def cmd_task_set_scope(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    assert_coordinator(repo, effective_config(repo))
    task = repo.load_task(args.task_id)
    scopes = parse_scopes(args.scope)
    if not scopes:
        fail("--scope 至少给一个路径")
    if task["status"] == "completed":
        fail(f"任务 {task['id']} 已合并归档，不能改范围")
    if task["status"] == "merge_ready":
        fail(f"任务 {task['id']} 已审查待合并，此时改范围会让 review 证据失效；"
             f"要么直接 merge，要么 task abandon 后重派（review 只在收到 DONE 后可跑）")
    task["scope"] = scopes
    if task["status"] == "pending" and task.get("acceptance"):
        repo.set_status(task, "ready")
    repo.log_task(task, task["status"], f"调整范围：{', '.join(scopes)}")
    repo.save_task(task)
    write_text(repo.find_task_dir(task["id"]) / "brief.md", brief_text(repo.config(), task))
    emit(args, {"id": task["id"], "status": task["status"], "scope": scopes},
         f"{task['id']} 范围已设为：{', '.join(scopes)}（状态 {task['status']}）")
    return EXIT_OK


def cmd_task_list(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    tasks = []
    for base in (repo.tasks_dir, repo.archive_dir):
        if not base.exists():
            continue
        for p in sorted(base.iterdir()):
            tj = p / "task.json"
            if tj.exists():
                t = read_json(tj)
                tasks.append({"id": t["id"], "title": t["title"], "status": t["status"],
                              "attempts": t["attempts"], "archived": base == repo.archive_dir})
    emit(args, {"tasks": tasks},
         "\n".join(f"{t['id']}  {t['status']:<14} attempts={t['attempts']}  {t['title']}"
                   + ("（已归档）" if t["archived"] else "") for t in tasks) or "（无任务）")
    return EXIT_OK


def cmd_task_show(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    task = repo.load_task(args.task_id)
    if args.json:
        print(json.dumps(task, ensure_ascii=False, indent=2))
    else:
        d = repo.find_task_dir(task["id"])
        dispatches = "\n".join(
            f"  {x['id']}  {x.get('worker_handle')}  attempts={x.get('attempt')}" for x in task["dispatches"])
        print(f"{task['id']} [{task['status']}] {task['title']}")
        print(f"目录：{d}\n验收：{task.get('acceptance')}\n派工：\n{dispatches or '  （无）'}")
        print("最近事件：\n" + "\n".join(f"  {x['at']} {x['event']}  {x['detail']}" for x in task["log"][-8:]))
    return EXIT_OK


# ---------------------------------------------------------------- 命令：dispatch


def link_local_deps(repo: Repo, tree: Path, cfg: dict) -> dict:
    """把主仓的本地配置软链进新树（隔离的代价要配套自举）。

    带什么由 config 的 worktree_links 登记：新树缺 .env/.venv 是通用现象，
    缺哪个文件是项目知识，猜不得（AGENTS.md §3「不推断未登记的集合」）。
    只建软链，不执行命令，不给 shell 执行面。
    """
    linked: list[str] = []
    missing: list[str] = []
    not_ignored: list[str] = []
    invalid: list[str] = []
    for raw in cfg.get("worktree_links") or []:
        rel = str(raw).strip().strip("/")
        if not rel:
            continue
        if Path(rel).is_absolute() or ".." in Path(rel).parts:
            invalid.append(str(raw))  # 与 --decision-doc 同口径：不许跳出仓库
            continue
        src = repo.root / rel
        dst = tree / rel
        if not src.exists():
            missing.append(rel)
            continue
        if dst.exists() or dst.is_symlink():
            continue  # 重派复用同一棵树：幂等
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.symlink_to(src.resolve())
        linked.append(rel)
        if repo.git_try("-C", str(tree), "check-ignore", "-q", rel).returncode != 0:
            not_ignored.append(rel)  # 没被忽略的软链会被 worker 的 git add 带进提交
    return {"linked": linked, "missing": missing, "not_ignored": not_ignored, "invalid": invalid}


def worktree_link_notes(repo: Repo, tree: Path, cfg: dict) -> list[str]:
    deps = link_local_deps(repo, tree, cfg)
    notes: list[str] = []
    if deps["linked"]:
        notes.append("已把主仓的 " + ", ".join(deps["linked"]) + " 软链进新树")
    if deps["missing"]:
        notes.append("worktree_links 登记了但主仓不存在：" + ", ".join(deps["missing"]))
    if deps["invalid"]:
        notes.append("worktree_links 含非法路径（不许绝对路径或 ..）：" + ", ".join(deps["invalid"]))
    if deps["not_ignored"]:
        notes.append("软链未被忽略，worker 的 git add 可能把它带进提交：" + ", ".join(deps["not_ignored"]))
    return notes


def cmd_dispatch(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in ("ready", "failed"):
        fail(f"任务 {task['id']} 状态为 {task['status']}，只允许 ready/failed 派工"
             + ("；failed 需先处理失败原因" if task["status"] == "failed" else ""))
    if not task.get("acceptance"):
        fail(f"任务 {task['id']} 未定义验收命令，先 task set-acceptance")
    infra_reason = (args.infra or "").strip()
    max_attempts = cfg.get("max_attempts", 3)
    if infra_reason and not task.get("dispatches"):
        fail("--infra 只用于重跑：本次是首次派工，没有上一 attempt 可修正")
    if infra_reason and task["status"] != "failed":
        fail(f"任务 {task['id']} 状态为 {task['status']}，--infra 只用于 failed 任务的主管侧修正重跑")
    if infra_reason and (args.retry_note or "").strip():
        fail("--infra 与 --retry-note 二选一：infra 的理由本身就是重派说明，两个来源会互相盖")
    if task["attempts"] >= max_attempts and not infra_reason:
        repo.set_status(task, "blocked")
        repo.log_task(task, "blocked", f"尝试 {task['attempts']}/{max_attempts} 次后仍失败，交人类处理")
        repo.save_task(task)
        fail(f"任务 {task['id']} 已尝试 {task['attempts']}/{max_attempts} 次，进入 blocked，不得继续自动重派")

    is_retry = task["status"] == "failed"
    unmet = unmet_dependencies(repo, task)
    if unmet:
        fail(f"前置任务未完成：{'、'.join(unmet)}；depends_on 只做门槛不做调度，先合并前置再派工")
    conflicts = scope_conflicts(repo, task)
    if conflicts and not args.allow_overlap:
        fail("scope 与在跑任务相交，并行会撞同一批文件：" + "；".join(conflicts[:5])
             + "（确要并行且已知怎么收合并冲突，加 --allow-overlap）")
    retry_note = (args.retry_note or "").strip()
    if infra_reason:
        retry_note = (f"主管侧修正（不计入尝试次数）：{infra_reason}"
                      "。上一 attempt 的代码方向未被否决，按需只改验收环境或范围登记。")
    if is_retry and not retry_note:
        fail(f"任务 {task['id']} 是重派：必须在 --retry-note 里写清这次改了什么"
             "（缩 scope / 补背景 / 换 agent / 换验收口径），原样重派只会再失败一次")
    if retry_note:
        task.setdefault("retry_notes", []).append({"at": now_iso(), "note": retry_note})
        # 机械防范：重派说明点名的仓内路径若不在 scope，worker 一改就撞 scope 门。
        # 只警告不阻断（也可能是描述性提及）。路径按「含斜杠的片段」认，不硬编码目录名。
        mentioned = {m.group(0) for m in re.finditer(r"(?<![\w:/~.])(?:[\w.-]+/)+[\w.-]+", retry_note)}
        outside = sorted(p for p in mentioned if not in_scope(p, task.get("scope", [])))
        if outside:
            print(f"警告：重派说明点名了 scope 外路径 {', '.join(outside)}"
                  "——若需 worker 改动，先 task set-scope 扩入")

    # 重派先结算上一 attempt：停 worker 终端，不删树（cherry-pick 与累计 diff 还要用）。
    # 不结算就是僵尸会话：旧 worker 占树，还可能发混淆协议消息（2026-11-15 实测）。
    prev = task["dispatches"][-1] if task.get("dispatches") else None
    if is_retry and prev and prev.get("id"):
        stopped = make_transport(repo, cfg).stop_prev_worker(repo, prev)
        if stopped.get("notes"):
            print("; ".join(stopped["notes"]))

    wt = repo.worktrees_dir / task["id"]
    branch = f"foreman/{task['id']}-{task['slug']}"

    dispatch_id = repo.next_dispatch_id(task)
    # 名字带 attempt：重派不复用旧名，否则新旧 worker 同名，协议消息会混（实测 w-T-036）。
    # infra 不推进 attempt，所以另加 -i<n> 后缀，避免与同 attempt 的上一个 worker 撞名。
    if infra_reason:
        infra_n = sum(1 for d in task["dispatches"] if d.get("infra")) + 1
        attempt_no = max(1, task["attempts"])
        worker_handle = f"w-{task['id']}-a{attempt_no}-i{infra_n}"
    else:
        attempt_no = task["attempts"] + 1
        worker_handle = f"w-{task['id']}-a{attempt_no}"
    dispatch = {
        "id": dispatch_id, "attempt": attempt_no, "at": now_iso(),
        "agent": None, "agent_source": None, "headless": bool(args.headless),
        "worktree": str(wt), "branch": branch, "worker_handle": worker_handle,
    }

    transport = make_transport(repo, cfg)
    if not transport.available():
        fail(f"编排通道 {cfg.get('transport', 'hcom')} 不可用；先处理环境再派工（任务保持 " + task["status"] + "）")
    ident = transport.self_identity()
    session_agent = (ident.get("tool") if isinstance(ident, dict) else None) or detect_session_agent()
    agent, agent_source = resolve_worker_agent(cfg, task, args.agent, session_agent)
    if cfg.get("transport") == "orca":
        run_id = transport.run_id()
        if not run_id:
            fail("Orca 模式需要先绑定编排 Run：orca orchestration run-create --objective \"<目标>\" --json")
        dispatch["run_id"] = run_id
    dispatch.update(agent=agent, agent_source=agent_source)
    prompt = worker_prompt(cfg, task, dispatch, repo.find_task_dir(task["id"]) / "brief.md")

    created_tree = False
    link_notes: list[str] = []
    if cfg.get("transport") == "orca":
        # Orca 托管隔离：不手工建树，worker-start 自建托管 worktree
        tree_note = (f"{dispatch_id} 复用上一 attempt 的托管树 {prev.get('worktree')}" if is_retry and prev
                     else f"{dispatch_id} 由 Orca 创建托管 worktree（base={cfg['base']}）")
    else:
        # 建树：base 上开分支 + worktree；重派（failed）时复用既有树，不重建，不改状态
        branch_exists = repo.git_try("rev-parse", "--verify", branch).returncode == 0
        if wt.exists():
            if not is_retry or not branch_exists:
                fail(f"worktree 已存在（{wt}）但任务不是可重派状态：不重复建树；请人工检查后处理旧树")
            tree_note = f"{dispatch_id} 复用既有树 {branch} @ {wt}"
        else:
            if branch_exists:
                fail(f"分支 {branch} 已存在但 worktree 缺失：状态不一致，请人工处理")
            repo.git("branch", branch, cfg["base"])
            repo.git("worktree", "add", str(wt), branch)
            tree_note = f"{dispatch_id} 建树 {branch} @ {wt}"
            created_tree = True
        link_notes = worktree_link_notes(repo, wt, cfg)

    prev_status = task["status"]
    repo.set_status(task, "dispatched")
    repo.log_task(task, "dispatched", tree_note)
    try:
        info = transport.launch(agent, worker_handle, prompt,
                                None if cfg.get("transport") == "orca" else wt,
                                headless=bool(args.headless), cfg=cfg,
                                reuse_worktree=(str(prev.get("worktree")) if is_retry and prev
                                                and prev.get("worktree") else None))
    except SystemExit:
        if created_tree:
            # 本次新建的空树无 worker 产出，失败即清理，避免 ready 态残留孤儿树
            repo.git("worktree", "remove", "--force", str(wt))
            repo.git("branch", "-D", branch)
            tree_note_extra = "，已清理本次新建的空树"
        else:
            tree_note_extra = ""
        task["status"] = prev_status
        repo.log_task(task, "dispatch-failed",
                      f"{dispatch_id} worker 启动失败，任务回到 {prev_status}{tree_note_extra}")
        repo.save_task(task)
        raise
    dispatch.update(info)
    if cfg.get("transport") == "orca" and info.get("worktree"):
        # Orca 自建托管树：路径只有 worker-start 回执里有，只能启动后补链（worker 可能已跑起来）
        link_notes = worktree_link_notes(repo, Path(str(info["worktree"])), cfg)
    if infra_reason:
        dispatch["infra"] = infra_reason
    task["dispatches"].append(dispatch)
    # infra 的 attempt 号从 attempts 派生（见上面 attempt_no），所以这里不需要分支：
    # 结构上就不可能推进计数，不靠 if 判断。
    task["attempts"] = dispatch["attempt"]
    repo.set_status(task, "running")
    repo.log_task(task, "running", f"{dispatch_id} worker={dispatch['worker_handle']}（{agent}{' headless' if args.headless else ''}）"
                  + ("；主管侧修正重跑，不计入尝试次数" if infra_reason else "")
                  + ("；" + "；".join(link_notes) if link_notes else ""))
    repo.save_task(task)

    write_text(repo.find_task_dir(task["id"]) / "brief.md", brief_text(cfg, task))
    emit(args, {"id": task["id"], "dispatch": dispatch_id, "worker": dispatch["worker_handle"],
                "branch": dispatch.get("branch"), "worktree": dispatch["worktree"], "status": task["status"]},
         f"{task['id']} {dispatch_id} 已派工：worker={dispatch['worker_handle']}（{agent}，来自{agent_source}），"
         f"分支 {dispatch.get('branch')}，worktree {dispatch['worktree']}\n"
         + (("".join("；" + n + "\n" for n in link_notes)) if link_notes else "")
         + "主管现在结束回合，等唤醒（ASK/DONE/ESCALATE）。")
    return EXIT_OK


# ---------------------------------------------------------------- 命令：events / reply / ask


def save_evidence(repo: Repo, task_id: str, name: str, text: str) -> Path:
    path = repo.task_dir(task_id) / "evidence" / name
    write_text(path, text)
    return path


def apply_protocol_event(repo: Repo, cfg: dict, event: dict) -> dict:
    """把一条 hcom 消息事件按协议头落到任务状态机。"""
    data = event.get("data", {})
    text = data.get("text", "")
    sender = event.get("instance", data.get("from", "?"))
    cands = header_candidates(text)
    if not cands:
        raw = save_evidence(repo, "_unparsed",
                            f"unparsed-{now_iso().replace(':', '')}-{safe_name(sender)}.md", text)
        fail(f"消息缺协议头（来自 {sender}）：{text[:120]!r}；全文已留档 {raw}；"
             f"worker 必须用 [FOREMAN:<TYPE>] task=... dispatch=... 首行")
    if len(cands) > 1:
        raw = save_evidence(repo, "_unparsed",
                            f"ambiguous-{now_iso().replace(':', '')}-{safe_name(sender)}.md", text)
        fail(f"消息含 {len(cands)} 个不同协议头（来自 {sender}）：{cands}；全文已留档 {raw}；"
             f"一次只报一个 task/dispatch，引述他任务的消息要删掉协议头")
    parsed = cands[0]
    ptype, task_id, dispatch_id = parsed
    dref = f"{dispatch_id}（来自 {sender}）"
    result: dict = {"event_id": event.get("id"), "type": ptype, "task": task_id,
                    "dispatch": dispatch_id, "from": sender}
    # 噪声不能堵队列：通道是消费式的，一条 fail 就让同批后面的 ASK/DONE 全部搁浅，
    # 而主管看不到它们（只落 batch-unhandled.log）。落在未知任务或已收口任务上的消息
    # 一律记一行、留原文、返回 ignored，继续处理后面的。
    if not any((d / "task.json").exists() for d in (repo.tasks_dir / task_id,
                                                    repo.archive_dir / task_id)):
        raw = save_evidence(repo, "_unparsed",
                            f"unknown-{safe_name(task_id)}-{now_iso().replace(':', '')}.md", text)
        result.update(task_status="unknown",
                      ignored=f"{ptype} 指向不存在的任务 {task_id}（{dref}）",
                      evidence=str(raw),
                      hint=f"多半是别的仓的任务号或协议头笔误；原文已留档 {raw}")
        return result
    task = repo.load_task(task_id)
    if str(task.get("status")) in {"completed", "abandoned"}:
        raw = save_evidence(repo, "_unparsed",
                            f"late-{safe_name(task_id)}-{safe_name(dispatch_id)}.md", text)
        result.update(task_status=task["status"],
                      ignored=f"{ptype} 落在已 {task['status']} 的任务上（{dref}）",
                      evidence=str(raw),
                      hint="任务已收口，本条按噪声忽略；真要继续干就从新任务开始")
        return result
    # 发送者不在本任务的派工记录里：名字撞线的残留信号（协议头仍是权威，只记不拦）。
    # Orca 通道的 from 是终端句柄（term_*）而非 dispatch id，那是正常的，不算异常。
    known = sorted({d.get("worker_handle") for d in task.get("dispatches", []) if d.get("worker_handle")})
    orca_terminal = cfg.get("transport") == "orca" and str(sender).startswith("term_")
    if known and sender not in known and not orca_terminal:
        result["sender_unexpected"] = known
        repo.log_task(task, task["status"],
                      f"消息来自 {sender}，不在本任务派工记录（{', '.join(known)}）里："
                      f"疑跨仓串线，已按协议头 {task_id}/{dispatch_id} 处理")

    if ptype == "ASK":
        # 证据先落盘：状态机一旦拒收，消息已从通道消费掉，没落盘就等于丢
        ev = save_evidence(repo, task_id, f"ask-{safe_name(dispatch_id)}.md", text)
        if task["status"] != "waiting_answer" and not can_transition(task["status"], "waiting_answer"):
            # 交付之后还在提问的 worker 是旧会话：忽略而不是 fail，否则同批后面的消息全搁浅
            repo.log_task(task, task["status"], f"{dref} 交付后仍提问，按噪声忽略（原文已存 {ev}）")
            repo.save_task(task)
            result.update(task_status=task["status"],
                          ignored=f"ASK 落在 {task['status']} 的任务上（{dref}）",
                          evidence=str(ev),
                          hint="worker 已交付仍在提问，疑为旧会话；要它继续就 reply 后重新唤醒")
            return result
        repo.set_status(task, "waiting_answer")
        entry = {"dispatch": dispatch_id, "from": sender, "at": now_iso(), "question": text}
        task.setdefault("asks", []).append(entry)
        repo.log_task(task, "waiting_answer", dref)
        result["status"] = "waiting_answer"
        result["hint"] = "T1 直接答；T2 拍板后 reply；涉及 T3 先 ask 进等待人类"
    elif ptype == "DONE":
        # 先落证据再迁状态：状态机拒收时消息已经消费掉，没落盘就等于丢（2026-11-16 实测 T-049，
        # 当时只能手工从 check --all 取原文补登）。补边只去掉一种触发条件，顺序才是根因。
        ev = save_evidence(repo, task_id, f"done-{safe_name(dispatch_id)}.md", text)
        # 已经在 review 说明是重发的 DONE（幂等），不算非法迁移
        if task["status"] != "review" and not can_transition(task["status"], "review"):
            repo.log_task(task, task["status"],
                          f"{dref} DONE 被拒收（当前 {task['status']}），原文已存 {ev}")
            repo.save_task(task)
            fail(f"任务 {task['id']} 状态为 {task['status']}，DONE 不能推进到 review；"
                 f"原文已存 {ev}，先处理阻塞（答复 / 裁决）再让它重发 DONE")
        repo.set_status(task, "review")
        repo.log_task(task, "review", f"{dref} 上报完成，待审查")
        result["status"] = "review"
        result["hint"] = "运行 review " + task_id
    elif ptype == "ESCALATE":
        save_evidence(repo, task_id, f"escalate-{safe_name(dispatch_id)}.md", text)
        if task["status"] in WORKER_STATUSES:
            # worker 发了 ASK 后结束回合等人：escalation 与那封 ASK 同源，别把等待降级成失败
            repo.log_task(task, task["status"], f"{dref} 结束回合等待答复（escalation 同源，不降级）")
            result["status"] = task["status"]
            result["hint"] = "worker 在等你的答复：reply 或 ask 后重新唤醒它"
        elif task["status"] in ("review", "merge_ready"):
            # 晚到的 escalation（worker_done 以普通 status 发出时 Orca 仍会报停止）：交付已在手上，别回退
            repo.log_task(task, task["status"], f"{dref} 晚到的 escalation，任务已交付在审，忽略")
            result["status"] = task["status"]
            result["hint"] = "任务已在审查流程，escalation 疑为误报；可用 worker-list 复核"
        elif task["attempts"] >= cfg.get("max_attempts", 3):
            repo.set_status(task, "blocked")
            repo.log_task(task, "blocked", f"{dref} 第 {task['attempts']} 次失败，交人类")
            result["status"] = "blocked"
        else:
            repo.set_status(task, "failed")
            repo.log_task(task, "failed", dref)
            result["status"] = "failed"
            result["hint"] = "处理后可重新 dispatch（计入尝试次数）"
    elif ptype == "ANSWER":
        result["status"] = task["status"]
        result["hint"] = "主管不该收到 ANSWER；仅记录"
    else:
        result["status"] = task["status"]
        result["hint"] = "未触发状态迁移"

    repo.save_task(task)
    result["task_status"] = task["status"]
    return result


def find_dispatch_by_orchestration(repo: Repo, orchestration_task: str | None,
                                  orchestration_dispatch: str | None) -> tuple[str, str] | None:
    """用 Orca 的 taskId / dispatchId 反查本仓的 (task_id, dispatch_id)。

    escalation 这类通道消息只带 Orca 侧 id，没有 [FOREMAN:*] 头，靠 dispatch 记录里的
    `orchestration_task` 与 `worker_handle` 认领。dispatchId 指认的派工更精确，先于 taskId——
    单 id 短路会在多次派工的任务上配错 dispatch（task 对、dispatch 错）。
    """
    candidates: list[tuple[str, str, dict]] = []
    for tj in sorted(repo.tasks_dir.glob("*/task.json")):
        task = read_json(tj)
        for d in task.get("dispatches") or []:
            candidates.append((task["id"], str(d.get("id")), d))
    handle = f"dispatch:{orchestration_dispatch}" if orchestration_dispatch else None

    def first(pred) -> tuple[str, str] | None:
        for tid, did, d in candidates:
            if pred(d):
                return tid, did
        return None

    if handle:
        got = first(lambda d: d.get("worker_handle") == handle)
        if got:
            return got
    if orchestration_task:
        got = first(lambda d: d.get("orchestration_task") == orchestration_task)
        if got:
            return got
    return None


MAX_EMPTY_WAITS = 2  # 连续空等上限：超过就别再开窗口，结束回合等唤醒
WAIT_STREAK_TTL_MIN = 30  # 计数保鲜期：隔了这么久就不是"连着开窗口"了，重新计数


def wait_streak_path(repo: Repo) -> Path:
    return repo.logs_dir / "events-waits.json"


def read_wait_streak(repo: Repo) -> int:
    """连续空等次数。超过保鲜期视为 0：上一个会话留下的计数不该拦住这个会话的第一次等待。"""
    p = wait_streak_path(repo)
    if not p.exists():
        return 0
    try:
        data = read_json(p)
        streak = max(0, int(data.get("empty_waits", 0)))
        at = datetime.strptime(str(data.get("at", "")), "%Y-%m-%dT%H:%M:%SZ")
    except (ValueError, TypeError):
        return 0
    now = datetime.now(timezone.utc)  # noqa: UP017 — UTC 别名需 3.11+
    age_min = (now - at.replace(tzinfo=timezone.utc)).total_seconds() / 60  # noqa: UP017
    return streak if age_min <= WAIT_STREAK_TTL_MIN else 0


def write_wait_streak(repo: Repo, n: int) -> None:
    write_json(wait_streak_path(repo), {"empty_waits": n, "at": now_iso()})


def pending_human_decisions(repo: Repo) -> list[dict]:
    """当前等人拍板的事项：waiting_human 任务 + 未关的 gate。

    会话滚动不可靠：主管处理 worker 交接时，之前问人类的裁决会被滚走遗忘（2026-11-15 实测）。
    状态在 task.json 里，缺的是每回合把它们拎出来重申。waiting_answer 是等 worker 回话，不算。
    """
    out: list[dict] = []
    now = datetime.now(timezone.utc)  # noqa: UP017 — UTC 别名需 3.11+
    for tj in sorted(repo.tasks_dir.glob("*/task.json")):
        task = read_json(tj)
        if task.get("status") != "waiting_human":
            continue
        for g in task.get("gates") or []:
            if g.get("resolved"):
                continue
            try:
                at = datetime.strptime(str(g.get("at", "")), "%Y-%m-%dT%H:%M:%SZ")
                waited = now - at.replace(tzinfo=timezone.utc)  # noqa: UP017 — UTC 别名需 3.11+
            except ValueError:
                waited = None
            out.append({"task": task["id"], "title": task.get("title") or "",
                        "question": str(g.get("question") or ""),
                        "options": g.get("options") or [],
                        "waited_min": int(waited.total_seconds() // 60) if waited else None})
    return out


def human_decisions_line(items: list[dict]) -> str:
    if not items:
        return ""
    lines = [f"\n⚠ {len(items)} 项等你拍板（处理 worker 交接时别把它们滚忘了）："]
    for x in items:
        wait = f"，已等 {x['waited_min']} 分钟" if x["waited_min"] is not None else ""
        opts = f"（选项：{' / '.join(x['options'])}）" if x["options"] else ""
        q = x["question"][:80]
        lines.append(f"  {x['task']}「{x['title']}」：{q}{opts}{wait}")
    lines.append("  答复：reply <任务> --body \"<裁决与理由>\"（Ask-first 裁决须 --decision-doc）")
    return "\n".join(lines)


def cmd_events(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    transport = make_transport(repo, cfg)
    if not transport.available():
        fail(f"编排通道 {cfg.get('transport', 'hcom')} 不可用")
    streak = read_wait_streak(repo)
    if streak >= MAX_EMPTY_WAITS:
        pending = transport.has_pending()
        if pending is None:
            print(f"注意：已连续 {streak} 轮空等（本通道无法无损探测待收消息，不拦截）。"
                  "该结束回合了：在 handoff 运行态写一行「在等什么」，等唤醒后再跑 events。")
        elif not pending:
            fail(f"已连续 {streak} 轮空等（上限 {MAX_EMPTY_WAITS}）：不要再开等待窗口。\n"
                 "结束这个回合，在 docs/memory/handoff.md 运行态写一行"
                 "「<任务> 在等 <dispatch> 的 <消息类型>」，等通道唤醒后再跑 events 消费。\n"
                 "主管空闲时消息自己会叫醒你，主动开窗口只是把自己锁住；"
                 "worker 迟迟不来消息就用 worker-read / send / task abandon 处理，别靠继续等。")
    event = transport.wait_message(args.timeout)
    if event.get("timed_out"):
        skipped = event.get("skipped") or []
        hint = ""
        if skipped:
            kind_set = {str(x.get("type")) for x in skipped}
            kinds = ", ".join(sorted(kind_set))
            warn = "escalation" in kind_set
            hint = (f"\n本批 {len(skipped)} 条非协议消息（{kinds}）已记入 logs/transport-skipped.log"
                    + ("；escalation 说明 worker 结束回合未上报：用 worker-read 看它停在哪，"
                       "再 send --to dispatch:<orcaId> 给指引或 task abandon 后重派" if warn else ""))
        streak += 1
        write_wait_streak(repo, streak)
        left = MAX_EMPTY_WAITS - streak
        tail = (f"\n这是连续第 {streak}/{MAX_EMPTY_WAITS} 轮空等：结束回合，"
                "在 docs/memory/handoff.md 运行态写一行「在等什么」，等通道唤醒后再跑 events。"
                + ("" if left <= 0 else f"（还要继续等的话，还剩 {left} 轮余量，别连开窗口）"))
        pend = pending_human_decisions(repo)
        dec = human_decisions_line(pend)
        emit(args, {"timed_out": True, "skipped": skipped, "empty_waits": streak,
                    "pending_human": pend},
             "等待超时，无匹配协议消息" + hint + tail + dec)
        return EXIT_ERROR
    if event.get("escalation"):
        esc = event["escalation"]
        found = find_dispatch_by_orchestration(repo, esc.get("orchestration_task"),
                                               esc.get("orchestration_dispatch"))
        if not found:
            raw = save_evidence(repo, "_unparsed",
                                f"escalation-{now_iso().replace(':', '')}-{safe_name(esc.get('id'))}.md",
                                f"{esc['subject']}\n\n{esc['body']}")
            fail(f"收到 escalation（{esc['subject']}）但认不出是本仓哪个任务："
                 f"Orca task={esc.get('orchestration_task')} dispatch={esc.get('orchestration_dispatch')}。"
                 f"多半是别的仓的 worker，或任务已归档；全文已留档 {raw}")
        task_id, dispatch_id = found
        text = (f"[FOREMAN:ESCALATE] task={task_id} dispatch={dispatch_id}\n"
                f"{esc['subject']}\n{esc['body']}")
        write_wait_streak(repo, 0)
        result = apply_protocol_event(repo, cfg, {"instance": esc["from"],
                                                  "data": {"text": text, "from": esc["from"]}})
        result["escalation"] = esc
        result["pending_human"] = pending_human_decisions(repo)
        emit(args, result,
             f"[ESCALATE] {task_id}/{dispatch_id} 来自 {esc['from']} → 任务状态 {result['task_status']}"
             f"（Orca 报 worker 结束回合未上报，stopReason={esc.get('stop_reason')}）"
             + (f"\n建议：{result['hint']}" if result.get("hint") else "")
             + human_decisions_line(result["pending_human"]))
        return EXIT_OK

    if event.get("rejected"):
        r = event["rejected"]
        fail(f"通道拒收了 worker 的上报（{r['subject']}）：{r['count']} 条。"
             "多半是 worker_done 缺 --task-id，任务仍停在原状态。"
             "给 worker 发 ANSWER 让它补 --task-id 重发，或 task abandon 后重派；"
             "排查细节见 docs/governance/orchestration-orca.md", EXIT_ERROR)
    write_wait_streak(repo, 0)  # 消费到消息即清零
    extra = event.get("batch_extra") or []
    result = apply_protocol_event(repo, cfg, event)
    if extra:
        result["batch_extra"] = extra
    result["pending_human"] = pending_human_decisions(repo)
    emit(args, result,
         f"[{result['type']}] {result['task']}/{result['dispatch']} 来自 {result['from']} → 任务状态 {result['task_status']}"
         + (f"\n已忽略：{result['ignored']}（原文 {result['evidence']}）"
            if result.get("ignored") else "")
         + (f"\n建议：{result['hint']}" if result.get("hint") else "")
         + (f"\n注意：消息来自 {result['from']}，不在本任务派工记录（"
            f"{', '.join(result['sender_unexpected'])}）里：疑跨仓串线，核对协议头 task/dispatch"
            if result.get("sender_unexpected") else "")
         + (f"\n注意：同批还有 {len(result['batch_extra'])} 条消息未处理"
            f"（{', '.join(str(x) for x in result['batch_extra'])}），全文已留档 "
            f"{repo.logs_dir / 'batch-unhandled.log'}" if result.get("batch_extra") else "")
         + human_decisions_line(result["pending_human"]))
    return EXIT_OK


def cmd_reply(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in WORKER_STATUSES:
        fail(f"任务 {task['id']} 状态为 {task['status']}，只在 waiting_answer/waiting_human 时 reply")
    dispatches = task["dispatches"]
    target = None
    if args.dispatch:
        target = next((d for d in dispatches if d["id"] == args.dispatch), None)
        if target is None:
            fail(f"派工记录 {args.dispatch} 不存在于 {task['id']}")
    else:
        target = dispatches[-1] if dispatches else None
    if target is None:
        fail(f"任务 {task['id']} 没有派工记录，无法回复")

    # Ask-first（原 T3）裁决必须同时落决策记录：过程态会消失，决策库不会（AGENTS.md §5）
    was_human_gate = task["status"] == "waiting_human"
    dec_docs = []
    for raw in args.decision_doc or []:
        p = Path(raw)
        if p.is_absolute() or ".." in p.parts:
            fail(f"决策记录必须是仓库内相对路径（不允许绝对路径或 ..）：{raw}")
        rel = p.as_posix()
        allowed = docs_paths(cfg)["decisions"].rstrip("/") + "/"
        if not rel.startswith(allowed):
            fail(f"决策记录必须落在 {allowed} 下：{rel}")
        dec_docs.append(rel)
    if was_human_gate:
        if not dec_docs:
            fail(f"这是 Ask-first 裁决：必须同时落决策记录。先写好 "
                 f"{docs_paths(cfg)['decisions']}/<日期>-<主题>.md，再 reply --decision-doc <路径>（AGENTS.md §5）")
        missing = [p for p in dec_docs if not (repo.root / p).exists()]
        if missing:
            fail("决策记录不存在：" + ", ".join(missing) + f"（落点目录 {docs_paths(cfg)['decisions']}/）")

    body = f"[FOREMAN:ANSWER] task={task['id']} dispatch={target['id']}\n{args.body}"
    transport = make_transport(repo, cfg)
    receipt = transport.send(target["worker_handle"], body)
    if was_human_gate:
        for g in task.get("gates", []):
            if not g.get("resolved"):
                g.update(resolved=True, decision=args.body, resolved_at=now_iso())
                if cfg.get("transport") == "orca" and g.get("native_id"):
                    try:
                        transport.gate_resolve(g["native_id"], args.body)
                    except SystemExit:
                        # 答复已经发出去了，此处失败不能反过来把任务留在 waiting_human
                        eprint(f"警告：原生 gate {g['native_id']} 未关闭（{args.task_id} 状态照常推进），"
                               f"必要时手工 `orca orchestration gate-resolve --gate {g['native_id']}`")
        task.setdefault("decisions", []).append({"level": "T3", "at": now_iso(), "note": args.body})
        task.setdefault("docs", {}).setdefault("decisions", [])
        for rel in dec_docs:
            if rel not in task["docs"]["decisions"]:
                task["docs"]["decisions"].append(rel)
    else:
        task.setdefault("decisions", []).append({"level": "T2", "at": now_iso(), "note": args.body})
    # asks[] 记「问过」，答复也要记「答过」：只写不答的账，人读 task.json 会以为还在等。
    # 按 dispatch 配对：迟到的答复不能记到别的 attempt 的请示上。
    pending_ask = next((a for a in reversed(task.get("asks") or [])
                        if a.get("dispatch") == target["id"] and not a.get("answered_at")), None)
    if pending_ask:
        pending_ask.update(answered_at=now_iso(), answer=args.body)
    repo.set_status(task, "running")
    repo.log_task(task, "running", f"ANSWER → {target['id']}（{'T3 人类裁决' if was_human_gate else 'T2 主管裁决'}）：{args.body[:80]}")
    repo.save_task(task)
    write_text(repo.find_task_dir(task["id"]) / "brief.md", brief_text(cfg, task))
    emit(args, {"id": task["id"], "receipt_id": receipt.get("id") or receipt.get("messageId")
                or (receipt.get("result") or {}).get("messageId"), "status": task["status"],
                "level": "T3" if was_human_gate else "T2"},
         f"已答复 {target['worker_handle']}（{'Ask-first 人类裁决，决策记录已登记' if was_human_gate else '主管拍板'}），任务回到 running")
    return EXIT_OK


def cmd_ask(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in ("running", "waiting_answer"):
        fail(f"任务 {task['id']} 状态为 {task['status']}，只在 running/waiting_answer 时可设 T3 闸门")
    options = [o.strip() for o in args.options.split(",") if o.strip()] if args.options else []
    repo.set_status(task, "waiting_human")
    gate = {
        "question": args.question, "options": options, "at": now_iso(), "resolved": False,
        "dispatch": task["dispatches"][-1]["id"] if task["dispatches"] else None,
    }
    if cfg.get("transport") == "orca":
        orch_task = (task["dispatches"][-1].get("orchestration_task") if task["dispatches"] else None)
        if not orch_task:
            fail(f"任务 {task['id']} 没有 orchestration task id（需先在 Orca 模式下 dispatch）")
        transport = make_transport(repo, cfg)
        gate["native_id"] = transport.gate_create(orch_task, args.question, options)
    task.setdefault("gates", []).append(gate)
    repo.log_task(task, "waiting_human", f"T3 决策门：{args.question}" + (f"（原生 gate {gate.get('native_id')}）" if gate.get("native_id") else ""))
    repo.save_task(task)
    opts = " / ".join(options) if options else "（自由回答）"
    native = "\n原生决策门已创建，可在 Orca UI 中裁决。" if gate.get("native_id") else ""
    emit(args, {"id": task["id"], "status": "waiting_human", "question": args.question, "options": options},
         f"T3 决策门已立起，{task['id']} 挂起，等待人类裁决前不放行任何分支操作。{native}\n问人类：{args.question}\n选项：{opts}\n人类答复后：reply {task['id']} --body \"<裁决与理由>\"")
    return EXIT_OK


# ---------------------------------------------------------------- 命令：review


def in_scope(rel: str, scope: list[str]) -> bool:
    if not scope:
        return True
    return any(rel == s or rel.startswith(s.rstrip("/") + "/") for s in scope)


def scan_added_lines(diff_text: str) -> tuple[list[str], list[str], list[str]]:
    """扫描 diff 新增行：返回 (secret_hits, skip_hits, allowed_skips)。

    带 `env-skip` 标记的跳过放行，但单独返回而不是丢掉：审查要看得到「哪几行被放过去了」，
    否则放行等于失明。密钥不参与放行——凭据没有「环境依赖」这种正当理由。
    """
    secrets: list[str] = []
    skips: list[str] = []
    allowed: list[str] = []
    for line in diff_text.splitlines():
        if not line.startswith("+") or line.startswith("+++"):
            continue
        body = line[1:]
        for label, pat in SECRET_PATTERNS:
            if pat.search(body):
                secrets.append(f"{label}: {body.strip()[:80]}")
        # 每行只判一次：SKIP_MARKERS 有嵌套子串（pytest.skip 里含 test.skip( 与 t.skip(），
        # 逐个 marker 计会把一行数成三行，[:5] 截断后就看不到真正的第二处违规。
        if any(marker in body for marker in SKIP_MARKERS):
            if ENV_SKIP_MARKER in body:
                allowed.append(body.strip()[:80])
            else:
                skips.append(body.strip()[:80])
    return secrets, skips, allowed


def diff_vs_base(repo: Repo, base: str, cwd: Path) -> tuple[str, str, str]:
    """在 worktree 内取 HEAD 对 base 的 (name-only, full, shortstat) diff。"""
    mb = repo.git("merge-base", f"refs/heads/{base}", "HEAD", cwd=cwd).strip()
    names = repo.git("diff", "--name-only", mb, "HEAD", cwd=cwd).strip()
    full = repo.git("diff", mb, "HEAD", cwd=cwd)
    stat = repo.git("diff", "--shortstat", mb, "HEAD", cwd=cwd).strip()
    return names, full, stat


def run_acceptance(repo: Repo, cmd: str, cwd: Path, task_id: str, label: str) -> dict:
    argv = shlex.split(cmd)
    proc = run_cmd(argv, cwd=cwd, timeout=1800)
    log = f"$ {cmd}\nexit={proc.returncode}\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}\n"
    save_evidence(repo, task_id, f"acceptance-{label}.log", log)
    return {"cmd": cmd, "exit": proc.returncode,
            "stdout_tail": proc.stdout[-2000:], "stderr_tail": proc.stderr[-2000:]}


def acceptance_items(task: dict) -> list[dict]:
    """验收项：有 items 就逐项跑，否则退回单条 acceptance（老任务兼容）。"""
    items = [it for it in (task.get("items") or []) if it.get("accept")]
    if items:
        return items
    if task.get("acceptance"):
        return [{"title": None, "accept": task["acceptance"]}]
    return []


def run_acceptance_set(repo: Repo, task: dict, cwd: Path, label: str) -> list[dict]:
    """逐项跑验收，每项各存一份证据（acceptance-<label>-NN.log），失败项单独可见。"""
    results: list[dict] = []
    items = acceptance_items(task)
    for i, item in enumerate(items, start=1):
        # 单条验收保持老证据名（acceptance-<dispatch>.log），多条才带序号
        tag = label if len(items) == 1 else f"{label}-{i:02d}"
        res = run_acceptance(repo, item["accept"], cwd, task["id"], tag)
        res["index"] = i
        res["title"] = item.get("title")
        results.append(res)
    return results


SHELL_META = re.compile(r"&&|\|\||[|;<>]")


def shell_hint(cmd: str) -> str:
    """验收命令不经 shell（run_cmd 一律参数列表调用）：裸写 && / | / 重定向会被当参数。

    实测 T-027：`pytest -q && ruff check .` 里的 && 变成 pytest 的参数，验收静默失效。
    要 shell 语义就显式包一层 `bash -lc '...'`，或拆成多个 --item。
    """
    try:
        argv = shlex.split(cmd)
    except ValueError:
        return ""
    if not argv:
        return ""
    head = Path(argv[0]).name
    if head in {"bash", "sh", "zsh", "dash"} and any(
            a.startswith("-") and "c" in a[1:] for a in argv[1:2]):
        return ""
    if SHELL_META.search(cmd):
        return ("验收命令不经 shell，`&&` / `|` / 重定向会被当参数传给第一个命令；"
                "要 shell 语义写成 bash -lc '<命令>'，或拆成多个 --item")
    return ""


def build_items(titles: list[str] | None, accepts: list[str] | None) -> tuple[list[dict], str | None]:
    """把 --item / --accept 按顺序配对成子项；单条验收命令保持老形态（items 为空）。"""
    ts = [t.strip() for t in (titles or []) if str(t).strip()]
    as_ = [a.strip() for a in (accepts or []) if str(a).strip()]
    if ts and len(ts) != len(as_):
        fail(f"--item 与 --accept 数量不一致：{len(ts)} 个标题 vs {len(as_)} 条验收命令；"
             "每个子项配一条命令，顺序对应")
    if not as_:
        return [], None
    if len(as_) == 1 and not ts:
        return [], as_[0]
    items = [{"title": ts[i] if ts else None, "accept": as_[i]} for i in range(len(as_))]
    return items, " && ".join(as_)


def cmd_reject(args: argparse.Namespace) -> int:
    """主管审查不通过（质量原因，不是验收红）：review/merge_ready → failed，记裁决原文。

    存在理由：`review` 只在机械检查或验收红时自己落 failed，五轴读出的「必须改」没有落点，
    只能手改 task.json（2026-11-16 实测两次）。状态收两个：review（读完再跑 review）与
    merge_ready（review 先跑、再读 diff，这是常态）。裁决原文进事件日志，重派时用
    `dispatch --retry-note` 把要改什么交给下一次 attempt。
    """
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in ("review", "merge_ready", "failed"):
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有 review / merge_ready / failed 可裁决不通过")
    # --body 是 --note 的别名：兄弟命令 reply 用 --body，写错一次的代价是一轮派工（2026-11-16 实测）
    note = (args.note or args.body or "").strip()
    if not note:
        fail("必须写 --note（也可用 --body）：说清要改什么（进事件日志，也是重派 --retry-note 的依据）")
    prev = task["status"]
    if prev != "failed":
        repo.set_status(task, "failed")
    repo.log_task(task, "failed", f"审查不通过（主管裁决，自 {prev}）：{note}")
    repo.save_task(task)
    emit(args, {"id": task["id"], "status": task["status"], "from": prev, "note": note},
         f"{task['id']} {prev} → failed（审查不通过）：{note}\n"
         f"修正后用 dispatch {task['id']} --retry-note '<要点>' 重派（failed 可直接重派，也能 review 再审）。")
    return EXIT_OK


def cmd_review(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] not in ("review", "failed"):
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有收到 DONE（review）或审查未通过（failed）后可审查")
    if task["status"] == "failed":
        repo.set_status(task, "review")
        repo.log_task(task, "review", "审查未通过后补完修复，再审一次")
    dispatch = task["dispatches"][-1]
    wt = Path(dispatch["worktree"])
    if not wt.exists():
        fail(f"worktree 不存在：{wt}；先查 dispatch 记录")

    names, full_diff, shortstat = diff_vs_base(repo, cfg["base"], wt)
    files = [n for n in names.splitlines() if n.strip()]
    out_scope = [f for f in files if not in_scope(f, task.get("scope", []))]
    secrets, skips, allowed_skips = scan_added_lines(full_diff)

    checks = [
        {"name": "scope", "ok": not out_scope,
         "detail": "越界文件：" + ", ".join(out_scope) if out_scope else f"改动 {len(files)} 个文件全部在范围内"},
        {"name": "secrets", "ok": not secrets, "detail": "; ".join(secrets[:5]) if secrets else "未发现密钥痕迹"},
        {"name": "no-skip", "ok": not skips,
         "detail": ("; ".join(skips[:5]) if skips
                    else "未发现跳测试/--no-verify 痕迹"
                    + (f"（{len(allowed_skips)} 条带 env-skip 标记，按环境前置放行）" if allowed_skips else ""))},
        {"name": "non-empty", "ok": bool(files), "detail": f"{shortstat or '无改动'}"},
    ]
    acceptances = run_acceptance_set(repo, task, wt, safe_name(dispatch["id"]))
    if not acceptances:
        checks.append({"name": "acceptance", "ok": False, "detail": "任务未定义验收命令"})
    for res in acceptances:
        label = f"acceptance:{res['index']}" + (f" {res['title']}" if res.get("title") else "")
        checks.append({"name": label, "ok": res["exit"] == 0,
                       "detail": f"{res['cmd']} exit={res['exit']}"})

    # Ask-first（原 T3）裁决必须落决策库：过程态会消失，决策库不会（AGENTS.md §5）
    t3 = [x for x in task.get("decisions", []) if x.get("level") == "T3"]
    dec_docs = list((task.get("docs") or {}).get("decisions") or [])
    missing = [p for p in dec_docs if not (repo.root / p).exists()]
    if t3 and not dec_docs:
        dec_ok = False
        dec_detail = (f"本任务有 {len(t3)} 条 Ask-first 裁决但未登记决策记录："
                      f"写好 {docs_paths(cfg)['decisions']}/ 下的文件后用 reply --decision-doc 登记，再重跑 review")
    elif missing:
        dec_ok, dec_detail = False, "决策记录文件不存在：" + ", ".join(missing)
    elif t3:
        dec_ok, dec_detail = True, f"Ask-first 裁决已落决策库：{', '.join(dec_docs)}"
    else:
        dec_ok, dec_detail = True, "无 Ask-first 裁决，无需决策记录"
    checks.append({"name": "docs-decisions", "ok": dec_ok, "detail": dec_detail})

    progress_rel = progress_rel_for(cfg, task)

    review = {
        "at": now_iso(), "dispatch": dispatch["id"], "files": files, "shortstat": shortstat,
        "checks": checks, "allowed_skips": allowed_skips,
        "acceptance": acceptances[0] if acceptances else None,
        "acceptances": acceptances,
        "manual_items": [
            ("五轴读 diff：正确性（边界/错误路径/测试是否测行为）、可读性、架构（是否跟既有模式、"
             "有无近重复、有无为将来加的抽象）、安全、性能"),
            ("反证一次：取反本次新增的一个条件或删一条断言，确认对应测试转红再还原；"
             "全绿说明缺测试，补测试前不许 merge"),
            ("逐条结论标严重度：必须改 / 建议；不带严重度的评论视为审查未完成，"
             "作者无法判断是否必改"),
            "逐个提交核对：每个提交对应一件事，提交信息说明为什么",
            f"merge 后 report 会把竣工单写到 {progress_rel}（progress 是归档后的唯一事实源）",
            "全量映射/枚举/单位类改动核对覆盖数 n/n 或点名未覆盖项",
        ],
    }
    task["review"] = review
    ok = all(c["ok"] for c in checks)
    if ok:
        repo.set_status(task, "merge_ready")
        repo.log_task(task, "merge_ready",
                      f"审查通过：{shortstat}；验收 {len(acceptances)} 项全过")
    else:
        if task["attempts"] >= cfg.get("max_attempts", 3):
            repo.set_status(task, "blocked")
            repo.log_task(task, "blocked", f"审查不通过且已达 {task['attempts']} 次尝试")
        else:
            repo.set_status(task, "failed")
            failed = [str(c["name"]) for c in checks if not c["ok"]]
            repo.log_task(task, "failed", f"审查不通过：{', '.join(failed)}；修正后重新 dispatch")
    repo.save_task(task)

    summary = ("审查通过，可 merge" if ok else "审查不通过："
               + ", ".join(str(c["name"]) for c in checks if not c["ok"]))
    emit(args, {"id": task["id"], "status": task["status"], "ok": ok, "checks": checks,
                "manual_items": review["manual_items"], "shortstat": shortstat},
         f"{task['id']} 审查：{summary}（{shortstat}）\n"
         + "\n".join(f"  [{'OK ' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}" for c in checks)
         + "\n人工复核项（主管自行判断）：\n" + "\n".join(f"  - {m}" for m in review["manual_items"]))
    return EXIT_OK if ok else EXIT_ERROR


# ---------------------------------------------------------------- 命令：merge


def _drop_tree(repo: Repo, path: str) -> bool:
    proc = repo.git_try("worktree", "remove", "--force", path)
    if proc.returncode != 0:
        repo.git_try("worktree", "prune")
        proc = repo.git_try("worktree", "remove", "--force", path)
    return proc.returncode == 0


def remove_stale_attempts(repo: Repo, task: dict, keep_dispatch_id: str,
                          keep_worktree: Path | None = None,
                          keep_branch: str = "") -> list[str]:
    """删掉被淘汰 attempt 的树与分支（任务完成或 blocked 后没有再用处）。

    Orca 每个 attempt 建一棵新树，只清最后一次就是永久泄漏（实测 T-036 的 D-001/D-002）。
    hcom 模式所有 attempt 共用同一棵树与同一个分支名，按值跳过（否则会删掉在用的分支）。
    降级新建留下的旧树记在 dispatch["stale_worktrees"]，一并清。失败只记结果，不抛。
    """
    notes: list[str] = []
    keep_wt = keep_worktree.resolve() if keep_worktree else None
    keep_br = keep_branch or (task.get("merge") or {}).get("branch") or ""
    for d in task.get("dispatches", []):
        if d.get("id") == keep_dispatch_id:
            continue
        # 同一个 dispatch 内降级新建时留下的旧树（path: selector 失败）
        for extra in d.get("stale_worktrees") or []:
            if keep_wt and Path(extra).resolve() == keep_wt:
                continue
            if Path(extra).exists() and _drop_tree(repo, str(extra)):
                notes.append(f"{d['id']} 旧树 {extra} 已删")
        old_wt = str(d.get("worktree") or "")
        old_branch = d.get("branch") or ""
        if not old_wt or old_wt == "." or (keep_wt and Path(old_wt).resolve() == keep_wt):
            continue
        if Path(old_wt).exists():
            notes.append(f"{d['id']} 树已删" if _drop_tree(repo, old_wt)
                         else f"{d['id']} 树删除失败（已 prune 重试）")
        if old_branch and old_branch != keep_br:
            proc = repo.git_try("branch", "-D", old_branch)
            notes.append(f"{d['id']} 分支已删" if proc.returncode == 0
                         else f"{d['id']} 分支删除失败（{(proc.stderr or '').strip()[:120]}）")
    return notes


def cmd_merge(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    cfg = effective_config(repo)
    assert_coordinator(repo, cfg)
    task = repo.load_task(args.task_id)
    if task["status"] != "merge_ready":
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有 merge_ready 可合并")
    if cfg.get("require_human_review"):
        fail("config.require_human_review=true：目标仓库要求人类评审，主管只做到 merge_ready，合并需人类执行")
    if cfg["base"] != repo.current_branch():
        fail(f"当前分支 {repo.current_branch()} 不是 base（{cfg['base']}），先切回 base")
    if not repo.is_clean():
        fail("工作区不干净，先提交或 stash")
    dispatch = task["dispatches"][-1]
    branch = dispatch.get("branch") or ""
    wt = Path(dispatch["worktree"])
    if not branch:
        if not wt.exists():
            fail(f"派工记录缺分支名且 worktree 不存在：{wt}")
        branch = repo.git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt).strip()
        dispatch["branch"] = branch
        repo.save_task(task)
    if not wt.exists():
        fail(f"worktree 不存在：{wt}；先查 dispatch 记录")

    merge_msg = f"Merge {branch}: {task['title']} (foreman {task['id']}/{dispatch['id']})"
    repo.git("merge", "--no-ff", branch, "-m", merge_msg)
    acceptances = run_acceptance_set(repo, task, repo.root, f"post-merge-{safe_name(dispatch['id'])}")
    failed = [r for r in acceptances if r["exit"] != 0]
    if failed:
        which = "；".join(f"第 {r['index']} 项 {r.get('title') or ''} exit={r['exit']}".strip() for r in failed)
        repo.log_task(task, "merge-verify-failed",
                      f"合并后复跑验收失败：{which}；保持 merge_ready，人工决定回退或修复")
        repo.save_task(task)
        fail(f"合并后复跑验收未通过（{which}）：合并提交已存在，任务保持 merge_ready；"
             "请人工决定 revert 或在 base 上修复（不要自动重跑）", EXIT_ERROR)
    merge_commit = repo.git("rev-parse", "--short", "HEAD").strip()
    task["merge"] = {
        "at": now_iso(), "branch": branch, "commit": merge_commit,
        "acceptance": acceptances[0] if acceptances else None,
        "acceptances": acceptances, "dispatch": dispatch["id"],
    }
    repo.set_status(task, "completed")
    repo.log_task(task, "completed", f"合并 {merge_commit}，复跑验收通过，开始清理")
    # 先落盘：合并已经是既成事实，清理失败不能把任务退回 merge_ready（否则会二次合并）
    repo.save_task(task)

    # 清理：删 worktree / 分支 / 结算 worker。失败只记结果，由 task["cleanup"] 与 doctor 暴露
    cleaned = make_transport(repo, cfg).cleanup(repo, dispatch)
    task["cleanup"] = dict(cleaned, at=now_iso())
    # 被淘汰 attempt 的树：任务已完成，前几次的树没有再用处
    stale = remove_stale_attempts(repo, task, dispatch.get("id", ""), keep_worktree=wt,
                                  keep_branch=branch)
    if stale:
        task["cleanup"]["stale_attempts"] = stale
    repo.log_task(task, "cleaned", "; ".join(cleaned.get("notes") or []) or "无清理动作")
    leftover = [k for k in CLEANUP_RESULT_KEYS if cleaned.get(k) is False]
    if leftover:
        repo.log_task(task, "cleanup-incomplete",
                      f"清理未完成：{', '.join(leftover)}；见 task['cleanup']['notes']")
    repo.save_task(task)

    # 归档：把任务目录移到 archive/，后续 report/show 自动从 archive 读
    src = repo.task_dir(task["id"])
    dst = repo.archive_dir / task["id"]
    if src.exists() and src != dst:
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.exists():
            shutil.rmtree(dst)
        shutil.move(str(src), str(dst))
    clean_word = "worktree/分支已删" if not leftover else f"清理未完成（{', '.join(leftover)}）"
    emit(args, {"id": task["id"], "status": "completed", "commit": merge_commit,
                "branch": branch, "cleanup": task.get("cleanup")},
         f"{task['id']} 完成：合并 {merge_commit}（--no-ff），复跑验收通过，{clean_word}，"
         f"任务归档到 {dst}\n收尾运行 report {task['id']} 生成竣工单。默认不 push。")
    return EXIT_OK


# ---------------------------------------------------------------- 命令：report


def cmd_report(args: argparse.Namespace) -> int:
    repo = Repo(Path(args.repo))
    task = repo.load_task(args.task_id)
    if task["status"] != "completed":
        # 竣工单是归档后的事实源：未合并就写进 docs/progress/ 会被当成已完成
        fail(f"任务 {task['id']} 状态为 {task['status']}，只有 completed 才能出竣工单；"
             f"先 merge，或用 task show 看过程态")
    d = repo.find_task_dir(task["id"])
    merge = task.get("merge") or {}
    review = task.get("review") or {}
    acc_logs = sorted((d / "evidence").glob("acceptance-*.log")) if (d / "evidence").exists() else []

    def gates_line() -> str:
        rows = [f"- [{g['at']}] {g['question']} → {g.get('decision', '（未裁决）')}"
                for g in task.get("gates", [])]
        return "\n".join(rows) or "- 无（全程 T2 内解决）"

    def decisions_line() -> str:
        rows = [f"- [{x['at']}] {x['level']}：{x['note']}" for x in task.get("decisions", [])]
        return "\n".join(rows) or "- 无记录"

    def docs_line() -> str:
        rows = [f"- {p}" for p in (task.get("docs") or {}).get("decisions") or []]
        return "\n".join(rows) or "- 无（无 Ask-first 裁决）"

    def evidence_line() -> str:
        files = sorted(p.name for p in (d / "evidence").glob("*")) if (d / "evidence").exists() else []
        return "\n".join(f"- evidence/{f}" for f in files) or "- 无"

    items = [it for it in (task.get("items") or []) if it.get("accept")]
    item_rows = []
    if items:
        got = {r["index"]: r for r in (review.get("acceptances") or merge.get("acceptances") or [])}
        for i, it in enumerate(items, start=1):
            res = got.get(i) or {}
            verdict = "未跑" if not res else ("通过" if res["exit"] == 0 else f"失败 exit={res['exit']}")
            item_rows.append(f"| {i} | {it.get('title') or '（无标题）'} | `{it['accept']}` | {verdict} |")
    items_block = ("## 子项\n\n| # | 子项 | 验收 | 结果 |\n|---|---|---|---|\n"
                   + "\n".join(item_rows) + "\n\n") if item_rows else ""

    acc_summary = []
    for lg in acc_logs:
        first = lg.read_text(encoding="utf-8").splitlines()
        cmd_line = next((x for x in first if x.startswith("$ ")), "?")
        exit_line = next((x for x in first if x.startswith("exit=")), "exit=?")
        acc_summary.append(f"- `{cmd_line[2:]}` {exit_line}（evidence/{lg.name}）")

    branch = merge.get('branch') or (task['dispatches'][-1]['branch'] if task['dispatches'] else '（无）')
    status_cn = STATUS_CN.get(task['status'], DEFAULT_STATUS_CN)
    report = f"""# {task['id']}：{task['title']}

- 任务描述：{task.get('goal', task['title'])}
- 完成状态：{status_cn}（尝试 {task['attempts']} 次，派工 {len(task['dispatches'])} 次）
- 生成时间：{now_iso()}
- 分支：{branch}｜合并提交：{merge.get('commit', '（未合并）')}｜改动面：{review.get('shortstat', '（未审查）')}

{items_block}## 验证方式（可复现）

{chr(10).join(acc_summary) or '- 无验收记录'}

合并后复跑验收的日志同样在 evidence/ 下（`post-merge-*.log`）；归档前完整清单：

{evidence_line()}

## 裁决与决策

### 主管拍板（T2）

{decisions_line()}

### 人类闸（Ask-first）

{gates_line()}

### 决策记录（docs/decisions/）

{docs_line()}

## 遗留问题

- 无
"""
    rel = progress_rel_for(repo.load_or_default_config(), task)
    path = repo.root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, report)
    # 过程态会消失，留一个指针，让清理后仍能从 archive 找到落点
    write_text(d / "report.path", rel + "\n")
    emit(args, {"id": task["id"], "status": task["status"], "report": str(path), "rel": rel},
         report + f"\n竣工单已写入：{rel}（入库；默认不 push。过程态副本：archive/{task['id']}/）")
    return EXIT_OK


# ---------------------------------------------------------------- CLI 装配


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="foreman", description="vibe-base 执行编排控制面 CLI")
    sub = p.add_subparsers(dest="command", required=True)

    def add_json(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    sp = sub.add_parser("doctor", help="环境与仓库体检")
    sp.add_argument("--repo", default=".")
    add_json(sp)
    sp.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("init", help="初始化 .vibe/ 与忽略规则（幂等）")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--base", help="base 分支，默认当前分支")
    sp.add_argument("--agent", help="兜底 worker agent（默认按主管会话自动选择）")
    sp.add_argument("--transport", choices=["hcom", "orca", "auto"],
                    help="编排通道：auto（默认，Orca 终端→orca 否则 hcom）/ hcom / orca")
    sp.add_argument("--foreman-name", help="主管在编排通道里的身份（hcom 模式=会话名；worker 上报目标）")
    sp.add_argument("--tag", help="hcom 分组标签（worker 名变成 tag-*，默认取仓库目录名）")
    add_json(sp)
    sp.set_defaults(func=cmd_init)

    sp = sub.add_parser("task", help="任务管理")
    tsub = sp.add_subparsers(dest="task_command", required=True)

    sp2 = tsub.add_parser("new", help="新建任务")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("--title", required=True)
    sp2.add_argument("--goal", help="目标与背景描述，默认用 title")
    sp2.add_argument("--spec", help="规格文档路径")
    sp2.add_argument("--scope", action="append",
                     help="允许改动的路径，可多次传或逗号分隔；缺省=全库")
    sp2.add_argument("--accept", action="append",
                     help="验收命令（在 worktree 内运行）；给多条即按子项逐项验收")
    sp2.add_argument("--item", action="append", help="子项标题（与 --accept 按顺序配对）")
    sp2.add_argument("--agent", help="worker agent，默认取 config")
    sp2.add_argument("--notes", help="补充说明")
    sp2.add_argument("--depends-on", action="append",
                     help="前置任务 id（可逗号分隔或重复给）：未 completed 时 dispatch 拒绝")
    sp2.add_argument("--decisions", action="append",
                     help="相关决策行：按范围模块 grep docs/decisions/README.md 的命中行，可多次传；缺省=派工单渲染自行 grep 的占位")
    sp2.add_argument("--relations",
                     help="关系说明五项（上游/下游/不变量/时序与归属/链路验收）；仅跨模块、共享资源、权威源或契约、提示词技能、跨副本时传，缺省=派工单不渲染该节")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_new)

    sp2 = tsub.add_parser("set-acceptance", help="定义/修改验收命令")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("task_id")
    sp2.add_argument("--accept", required=True)
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_set_acceptance)

    sp2 = tsub.add_parser("unblock", help="人工解锁 blocked 任务 → failed（须带原因）")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("task_id")
    sp2.add_argument("--reason", required=True, help="解锁原因（写入 task.log）")
    sp2.add_argument("--reset-attempts", action="store_true",
                     help="同时重置重派计数（人工判明根因后显式重启阶梯）")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_unblock)

    sp2 = tsub.add_parser("abandon", help="放弃当前派工（worker 死亡/不可恢复）")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("task_id")
    sp2.add_argument("--reason", required=True, help="放弃原因（写入 task.log）")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_abandon)

    sp2 = tsub.add_parser("set-scope", help="调整允许改动的范围（T2 裁决落地）")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("task_id")
    sp2.add_argument("--scope", action="append", required=True,
                     help="允许改动的路径，可多次传或逗号分隔")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_set_scope)

    sp2 = tsub.add_parser("list", help="任务列表")
    sp2.add_argument("--repo", default=".")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_list)

    sp2 = tsub.add_parser("show", help="任务详情")
    sp2.add_argument("--repo", default=".")
    sp2.add_argument("task_id")
    add_json(sp2)
    sp2.set_defaults(func=cmd_task_show)

    sp = sub.add_parser("dispatch", help="建 worktree/branch 并拉起 worker")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--agent", help="worker agent，默认取任务/config")
    sp.add_argument("--headless", action="store_true", help="无终端环境必须显式开启")
    sp.add_argument("--retry-note", help="重派时必须写：这次改了什么（进派工单，worker 能看到）")
    sp.add_argument("--infra", metavar="REASON",
                    help="主管侧缺陷重跑（验收命令写错/环境缺文件/scope 漏登记）：不计入尝试次数，REASON 必填")
    sp.add_argument("--allow-overlap", action="store_true",
                    help="scope 与在跑任务相交仍要派工（已知如何处理合并冲突才用）")
    add_json(sp)
    sp.set_defaults(func=cmd_dispatch)

    sp = sub.add_parser("reconcile", help="对账：在途任务 vs Orca 的 dispatch 状态与消息落地")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--timeout", type=int, default=30)
    add_json(sp)
    sp.set_defaults(func=cmd_reconcile)

    sp = sub.add_parser("events", help="阻塞等待 worker 的协议消息并落状态机")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--timeout", type=int, default=300,
                    help="单轮等待上限秒数；一次调用算一轮，连续两轮空等后不再开窗口")
    add_json(sp)
    sp.set_defaults(func=cmd_events)

    sp = sub.add_parser("reply", help="把裁决（T2/T3）作为 ANSWER 发回 worker")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--dispatch", help="目标派工记录，默认最近一次")
    sp.add_argument("--body", required=True, help="裁决与理由")
    sp.add_argument("--decision-doc", action="append",
                    help="Ask-first 裁决对应的 docs/decisions/ 文件（相对仓库根，可多次；缺登记 review 会拦 merge）")
    add_json(sp)
    sp.set_defaults(func=cmd_reply)

    sp = sub.add_parser("ask", help="立起 T3 决策门（任务挂起等人类）")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    sp.add_argument("--question", required=True)
    sp.add_argument("--options", help="逗号分隔的选项")
    add_json(sp)
    sp.set_defaults(func=cmd_ask)

    sp = sub.add_parser("review", help="审 diff + 跑验收 + 存证据")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    add_json(sp)
    sp.set_defaults(func=cmd_review)

    sp = sub.add_parser("reject", help="审查不通过（质量原因）：review/merge_ready → failed，记裁决原文")
    sp.add_argument("task_id")
    sp.add_argument("--note", help="要改什么（进事件日志，也是重派 retry-note 的依据）")
    sp.add_argument("--body", help="--note 的别名（与 reply --body 对齐）")
    sp.add_argument("--repo", default=".")
    add_json(sp)
    sp.set_defaults(func=cmd_reject)

    sp = sub.add_parser("merge", help="--no-ff 合并、复跑验收、删树、归档")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    add_json(sp)
    sp.set_defaults(func=cmd_merge)

    sp = sub.add_parser("report", help="生成竣工单")
    sp.add_argument("task_id")
    sp.add_argument("--repo", default=".")
    add_json(sp)
    sp.set_defaults(func=cmd_report)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        eprint("中断")
        sys.exit(130)
