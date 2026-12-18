"""Local AI agent detection from the shared process sample (no second process scan).

Evidence is the executable path, argv[0] and the launcher script path only; prompts and other
arguments are never inspected, stored or displayed.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass

import psutil

INTERPRETERS = {"node", "bun", "deno", "python", "python3"}
HOME = os.path.expanduser("~")
WINDOWS_USER = psutil.Process().username() if sys.platform == "win32" else None


@dataclass(frozen=True)
class Kind:
    tool: str  # display label
    role: str  # "client" | "service"
    launcher: bool = False  # a script that only starts the same tool's native binary


@dataclass(frozen=True)
class Agent:
    tool: str
    role: str
    pid: int
    create: float
    state: str
    self_cpu: float | None
    tree_cpu: float | None
    rss: int | None
    tree_rss: int | None
    children: int
    wrapped: int  # collapsed same-client wrapper processes


def _base(path: str) -> str:
    if sys.platform == "win32":
        path = path.replace("\\", "/")
    name = path.rstrip("/").rsplit("/", 1)[-1]
    return name.lower().removesuffix(".exe") if sys.platform == "win32" else name


def _script(argv: list[str]) -> str:
    """First non-option argument after an interpreter (the script it runs)."""
    for a in argv[1:]:
        if not a.startswith("-"):
            return a
    return ""


def classify(exe: str, argv: list[str]) -> Kind | None:
    """Agent kind from executable path and launcher argv. Arguments beyond argv[1] are never read."""
    if sys.platform == "win32":
        exe = exe.replace("\\", "/")
    a0 = _base(argv[0]) if argv else ""
    eb = _base(exe) if exe else ""
    sub = argv[1] if len(argv) > 1 else ""
    if a0 in INTERPRETERS or eb in INTERPRETERS:
        raw_script = _script(argv)
        script = raw_script.replace("\\", "/") if sys.platform == "win32" else raw_script
        if script.endswith("@openai/codex/bin/codex.js"):
            return Kind("Codex", "client", launcher=True)
        if script.endswith("/packages/coding-agent/src/cli.ts"):
            tail = argv[argv.index(raw_script) + 1:]
            nxt = tail[0] if tail else ""
            return Kind("Antler", "service" if nxt.startswith("__omp_worker") else "client")
        sb = _base(script)
        if sb in ("gemini", "opencode", "claude", "codex") and "/bin/" in script:
            return Kind({"gemini": "Gemini", "opencode": "OpenCode", "claude": "Claude Code",
                         "codex": "Codex"}[sb], "client", launcher=True)
        if script.endswith("@google/gemini-cli/dist/index.js"):
            return Kind("Gemini", "client", launcher=True)
        return None
    if "/.local/share/claude/versions/" in exe or a0 == "claude" or eb == "claude":
        return Kind("Claude Code", "client")
    if eb == "codex" or a0 == "codex":
        if sub == "app-server":
            return Kind("Codex app server", "service")
        return Kind("Codex", "client")
    if "/.grok/downloads/agent-host-" in exe or a0 in ("grok", "cursor-agent") or eb in ("grok", "cursor-agent"):
        return Kind({"grok": "Grok", "cursor-agent": "Cursor Agent"}.get(a0, "Agent host"), "client")
    if eb == "omp" or eb.startswith("omp.") or a0 == "omp":
        return Kind("omp worker" if sub.startswith("__omp_worker") else "omp",
                    "service" if sub.startswith("__omp_worker") else "client")
    if eb == "ollama" or a0 == "ollama":
        if sub == "run":
            return Kind("Ollama", "client")
        if sub in ("serve", "runner"):
            return Kind(f"ollama {sub}", "service")
        return None
    if eb == "gemini" or a0 == "gemini":
        return Kind("Gemini", "client")
    if eb == "opencode" or a0 == "opencode":
        return Kind("OpenCode", "client")
    return None


def read_evidence(pid: int, create: float) -> tuple[str, list[str]] | None:
    """exe + argv for one live identity, or None if gone, reused or denied."""
    try:
        p = psutil.Process(pid)
        if p.create_time() != create:
            return None
        with p.oneshot():
            if WINDOWS_USER is not None and p.username() != WINDOWS_USER:
                return None
            try:
                exe = p.exe() or ""
            except (psutil.AccessDenied, psutil.ZombieProcess, OSError):
                exe = ""
            argv = p.cmdline()
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
        return None
    return exe, argv[:4]  # nothing past the launcher/script/subcommand is retained


class AgentDetector:
    """Classifies each same-user process identity once; recomputes the tree attribution every tick."""

    def __init__(self, uid: int | None = None, evidence=read_evidence):
        self.uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
        self.evidence = evidence
        self.kinds: dict[tuple[int, float], Kind | None] = {}
        self.owner: dict[int, str] = {}  # pid -> tool of the agent tree it belongs to (last update)
        self.root_of: dict[int, int] = {}  # pid -> agent root pid (last update)

    @staticmethod
    def _helper_of_client(pid: int, kind_of: dict, by_pid: dict) -> bool:
        """A service process started by an agent client is part of that client's tree, not its own row."""
        if kind_of[pid].role != "service":
            return False
        cur = by_pid[pid].ppid
        for _ in range(64):
            k = kind_of.get(cur)
            if k is not None and k.role == "client":
                return True
            p = by_pid.get(cur)
            if p is None or p.ppid in (0, cur):
                return False
            cur = p.ppid
        return False

    def update(self, procs) -> list[Agent]:
        live: dict[tuple[int, float], Kind | None] = {}
        by_pid = {p.pid: p for p in procs}
        kind_of: dict[int, Kind] = {}
        for p in procs:
            key = (p.pid, p.create)
            if key in self.kinds:
                k = self.kinds[key]
            elif p.uid is not None and p.uid != self.uid:
                k = None
            else:
                ev = self.evidence(p.pid, p.create)
                k = classify(*ev) if ev else None
            live[key] = k
            if k is not None:
                kind_of[p.pid] = k
        self.kinds = live  # exited identities drop out

        # Collapse a launcher into its direct same-tool child: the child is the wrapper's payload.
        folded: dict[int, int] = {}  # child pid -> root pid
        for pid, k in kind_of.items():
            parent = by_pid.get(by_pid[pid].ppid)
            pk = kind_of.get(parent.pid) if parent else None
            if pk and pk.launcher and pk.tool == k.tool and parent.pid != pid:
                folded[pid] = parent.pid
        roots = {pid for pid in kind_of if pid not in folded and not self._helper_of_client(pid, kind_of, by_pid)}

        # Nearest agent root per process (helpers under an agent count toward it, never twice).
        owner: dict[int, int | None] = {}

        def find(pid: int) -> int | None:
            chain = []
            cur = pid
            res = None
            for _ in range(64):
                if cur in owner:
                    res = owner[cur]
                    break
                chain.append(cur)
                if cur in folded:
                    res = folded[cur]
                    break
                if cur in roots:
                    res = cur
                    break
                p = by_pid.get(cur)
                if p is None or p.ppid in (0, cur):
                    break
                cur = p.ppid
            for c in chain:
                owner[c] = res
            return res

        tree_cpu: dict[int, float] = {r: 0.0 for r in roots}
        tree_rss: dict[int, int] = {r: 0 for r in roots}
        kids: dict[int, int] = {r: 0 for r in roots}
        wrapped: dict[int, int] = {r: 0 for r in roots}
        for p in procs:
            r = find(p.pid)
            if r is None:
                continue
            tree_cpu[r] += p.cpu or 0.0
            tree_rss[r] += p.rss or 0
            if p.pid != r:
                if p.pid in folded:
                    wrapped[r] += 1
                else:
                    kids[r] += 1
        self.root_of = {pid: r for pid, r in owner.items() if r is not None}
        self.owner = {pid: kind_of[r].tool for pid, r in self.root_of.items()}
        out = []
        for r in roots:
            p, k = by_pid[r], kind_of[r]
            out.append(Agent(k.tool, k.role, r, p.create, p.status, p.cpu,
                             tree_cpu[r] if p.cpu is not None else None, p.rss, tree_rss[r], kids[r], wrapped[r]))
        out.sort(key=lambda a: (a.role != "client", -(a.tree_cpu or 0.0), a.pid))
        return out
