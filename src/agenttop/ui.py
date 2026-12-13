"""btop-style dashboard: layout, views, input loop. Drawing goes to a Canvas so --once shares it."""
from __future__ import annotations

import curses
import os
import pwd
import threading
import time
from collections import deque
from dataclasses import dataclass, field

from . import render as R
from .agents import AgentDetector
from .cloud import CloudMonitor
from .mac import MacSensors, SensorSnapshot
from .render import Canvas, box, cells, clip, fmt_age, fmt_bytes, fmt_mem, fmt_pct, fmt_rate, fmt_rate_short, fmt_tok, fmt_usd
from .render import graph, ljust, meter, rjust, sanitize, spark, tag
from .system import History, SystemSampler, SystemSnapshot, cpu_brand, sort_procs, sysctl
from .usage import BUCKETS, UsageService, UsageSnapshot

VIEWS = {"1": "overview", "2": "processes", "3": "agents", "4": "usage"}
BUCKET_COLOR = {"claude": 209, "codex": 75, "cursor": 141}
SENSOR_SEC = 2.0
HELP = [
    ("Keys", ""),
    ("1 2 3 4", "overview · processes · agents · usage by provider/model"),
    ("↑ ↓  j k", "move selection (PgUp/PgDn, g/G jump)"),
    ("Tab", "overview: switch selection between processes and agents"),
    ("s", "sort processes by CPU or resident memory"),
    ("/  Esc", "filter names, tools, models and IDs · clear filter"),
    ("?  q", "this help · quit"),
    ("Readings", ""),
    ("CPU%", "process: share of one core (can exceed 100%); host: busy % of all cores"),
    ("tree%", "agent CPU including descendant tools; self% is the agent process alone"),
    ("Mem", "used = total − available; RSS per process"),
    ("Net", "active en* interfaces only (tunnels excluded to avoid double counting)"),
    ("Fan/GPU/°C", "read-only Apple SMC and IOAccelerator; — means unavailable"),
    ("tok/min", "5-minute average from local journals; fresh excludes cache reads"),
    ("$/hr", "known 5-min cost × 12; token value from your price table, not invoices"),
    ("partial", "some tokens have no price; unpriced tokens never count as $0"),
    ("Cloud", ""),
    ("AGENTTOP_CURSOR_API_KEY", "Cursor Cloud Agents list (read-only)"),
    ("AGENTTOP_GITHUB_TOKEN", "Copilot agent tasks, needs Agent tasks: read"),
    ("--offline", "never contact cloud providers"),
]


class SensorThread:
    def __init__(self):
        self.sensors = MacSensors()
        self.latest: SensorSnapshot | None = None
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sensors", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        try:
            while not self.stop.is_set():
                self.latest = self.sensors.sample()
                self.stop.wait(SENSOR_SEC)
        finally:
            self.sensors.close()

    def close(self) -> None:
        self.stop.set()
        self.thread.join(timeout=3)


@dataclass
class State:
    view: str = "overview"
    sort: str = "cpu"
    filter: str = ""
    editing: bool = False
    help: bool = False
    sel: dict = field(default_factory=dict)  # list name -> identity
    rows: dict = field(default_factory=dict)  # list name -> identities in display order (last frame)
    offset: dict = field(default_factory=dict)
    focus: str = "procs"


class Monitor:
    """Owns producers; `frame()` gathers the latest immutable snapshots."""

    def __init__(self, offline: bool = False, tokenwatch=None):
        self.sampler = SystemSampler()
        self.detector = AgentDetector()
        self.sensors = SensorThread()
        self.usage = UsageService(tokenwatch)
        self.cloud = CloudMonitor(offline=offline)
        self.offline = offline
        self.brand = cpu_brand().replace("Apple ", "")
        self.model = sysctl("hw.model")
        self.host = sanitize(os.uname().nodename.split(".")[0])
        self.fan_hist = History()
        self.agent_hist: dict[tuple[int, float], deque] = {}
        self.sys: SystemSnapshot | None = None
        self.agents: list = []
        self.cpu_temp_hist = History()
        self.power_hist = History()

    def start(self) -> None:
        self.sensors.start()
        self.usage.start()
        self.cloud.start()

    def close(self) -> None:
        self.cloud.stop.set()
        self.usage.stop.set()
        self.sensors.stop.set()
        self.cloud.close()
        self.usage.close()
        self.sensors.close()

    def tick(self) -> None:
        snap = self.sampler.sample()
        sens = self.sensors.latest
        self.sampler.push_gpu(sens.gpu if sens else None)
        fan = None
        if sens and sens.fans.status == "ok":
            fan = max((r for r in sens.fans.rpms if r is not None), default=None)
        self.fan_hist.push(fan)
        self.cpu_temp_hist.push(sens.temps.cpu_avg if sens else None)
        self.power_hist.push(sens.power if sens else None)
        self.agents = self.detector.update(snap.procs)
        hist = {}
        for a in self.agents:
            key = (a.pid, a.create)
            d = self.agent_hist.get(key) or deque(maxlen=120)
            if a.tree_cpu is not None:
                d.append(a.tree_cpu)
            hist[key] = d
        self.agent_hist = hist
        self.sys = snap


# ====================================================================== drawing helpers


def _username(uid: int | None, cache: dict = {}) -> str:  # noqa: B006 - process-lifetime cache
    if uid is None:
        return "—"
    if uid not in cache:
        try:
            cache[uid] = pwd.getpwuid(uid).pw_name
        except KeyError:
            cache[uid] = str(uid)
    return cache[uid]


def _uptime(sec: float) -> str:
    d, rem = divmod(int(sec), 86400)
    h, rem = divmod(rem, 3600)
    return f"{d}d {h:02d}:{rem // 60:02d}" if d else f"{h:02d}:{rem // 60:02d}"


def _matches(state: State, *texts) -> bool:
    if not state.filter:
        return True
    f = state.filter.lower()
    return any(f in str(t).lower() for t in texts if t)


def _temp_color(t: float | None) -> int:
    return R.DIM if t is None else R.grad("temp", (t - 30) / 70)


def _fmt_temp(t: float | None) -> str:
    return R.DASH if t is None else f"{t:.0f}°C"


def _state_color(status: str) -> int:
    return {"live": R.GREEN, "ready": R.GREEN, "ok": R.GREEN, "stale": R.AMBER, "indexing": R.AMBER,
            "connecting": R.AMBER, "partial": R.AMBER, "paused": R.RED, "unavailable": R.RED,
            "invalid": R.RED}.get(status, R.DIM)


class Painter:
    """Draws one frame of the selected view into a canvas."""

    def __init__(self, mon: Monitor, state: State, cv: Canvas, now: float | None = None):
        self.m, self.s, self.cv = mon, state, cv
        self.now = time.time() if now is None else now
        self.sys = mon.sys
        self.sens = mon.sensors.latest
        self.usage: UsageSnapshot = mon.usage.snapshot
        self.cloud = mon.cloud.snapshot()

    # ---------------------------------------------------------------- layout
    def draw(self) -> None:
        cv, w, h = self.cv, self.cv.w, self.cv.h
        if w < 40 or h < 10:
            msg = ["Terminal too small", f"{w}×{h} — need 40×10", "resize · q quits"]
            for i, line in enumerate(msg):
                cv.put(h // 2 - 1 + i, max(0, (w - cells(line)) // 2), line, R.AMBER if i == 0 else R.MAIN, i == 0)
            return
        v = self.s.view
        if w >= 110 and h >= 30:
            {"overview": self.full_overview, "processes": self.view_procs, "agents": self.view_agents,
             "usage": self.view_usage}[v]()
        elif w >= 80 and h >= 24:
            {"overview": self.compact_overview, "processes": self.view_procs, "agents": self.view_agents,
             "usage": self.view_usage}[v]()
        else:
            {"overview": self.small_summary, "processes": lambda: self.procs_box(0, 0, w, h),
             "agents": lambda: self.agents_box(0, 0, w, h), "usage": lambda: self.usage_table(0, 0, w, h)}[v]()
        if self.s.help:
            self.help_overlay()

    def full_overview(self) -> None:
        w, h = self.cv.w, self.cv.h
        top = max(12, int(h * 0.34))
        mid = max(10, int(h * 0.30))
        self.cpu_box(0, 0, w, top)
        mw = max(30, int(w * 0.25))
        nw = max(30, int(w * 0.27))
        self.mem_box(top, 0, mw, mid)
        self.net_box(top, mw, nw, mid)
        self.burn_box(top, mw + nw, w - mw - nw, mid)
        bottom = h - top - mid
        pw = int(w * 0.55)
        self.procs_box(top + mid, 0, pw, bottom)
        self.agents_box(top + mid, pw, w - pw, bottom)

    def compact_overview(self) -> None:
        w, h = self.cv.w, self.cv.h
        self.cpu_box(0, 0, w, 8, compact=True)
        self.burn_box(8, 0, w, 6, compact=True)
        rest = h - 14
        pw = w // 2
        self.procs_box(14, 0, pw, rest, compact=True)
        self.agents_box(14, pw, w - pw, rest, compact=True)

    def view_procs(self) -> None:
        w, h = self.cv.w, self.cv.h
        head = 8 if h >= 24 else 0
        if head:
            self.cpu_box(0, 0, w, head, compact=True)
        self.procs_box(head, 0, w, h - head)

    def view_agents(self) -> None:
        w, h = self.cv.w, self.cv.h
        if w >= 100:
            lw = int(w * 0.56)
            self.agents_box(0, 0, lw, h, wide=True)
            self.detail_box(0, lw, w - lw, h)
        else:
            self.agents_box(0, 0, w, h, wide=True)

    def detail_box(self, y: int, x: int, w: int, h: int) -> None:
        """Selected agent's process tree, or metadata of the selected session/job."""
        cv, st = self.cv, self.s
        box(cv, y, x, w, h, "detail")
        ix, iw = x + 1, w - 2
        sel = st.sel.get("agents")
        if not sel:
            cv.put(y + 1, ix + 1, "select a row with ↑↓", R.DIM)
            return
        if sel[0] == "agent" and self.sys is not None:
            _, pid, create = sel
            agent = next((a for a in self.m.agents if a.pid == pid and a.create == create), None)
            if agent is None:
                cv.put(y + 1, ix + 1, "process exited", R.DIM)
                return
            root_of = self.m.detector.root_of
            mine = {p.pid: p for p in self.sys.procs if root_of.get(p.pid) == pid}
            kids: dict[int, list] = {}
            for p in mine.values():
                if p.pid != pid:
                    kids.setdefault(p.ppid if p.ppid in mine else pid, []).append(p)
            head = f"{agent.tool} · pid {pid} · {agent.role} · up {fmt_age(self.now - agent.create)}"
            cv.put(y + 1, ix, clip(head, iw), R.GREEN, True)
            stats = (f"self {fmt_pct(agent.self_cpu)} · tree {fmt_pct(agent.tree_cpu)} · RSS {fmt_mem(agent.rss)}"
                     f" · tree RSS {fmt_mem(agent.tree_rss)} · {len(mine)} procs")
            cv.put(y + 2, ix, clip(stats, iw), R.MAIN)
            hist = self.m.agent_hist.get((pid, create), ())
            gh = max(3, min(6, h // 5))
            graph(cv, y + 3, ix, iw, gh, list(hist), max(100.0, max(hist, default=0)), "cpu")
            ty = y + 3 + gh
            cv.put(ty, ix, ljust("process tree", iw - 22) + rjust("pid", 7) + rjust("cpu%", 7) + rjust("mem", 7),
                   R.TITLE, True)
            lines: list[tuple[str, object]] = []

            def walk(p, prefix: str, last: bool, depth: int):
                branch = "" if depth == 0 else prefix + ("└─" if last else "├─")
                lines.append((branch, p))
                ch = sorted(kids.get(p.pid, []), key=lambda q: (-(q.cpu or 0), q.pid))
                for i, c in enumerate(ch):
                    walk(c, "" if depth == 0 else prefix + ("  " if last else "│ "), i == len(ch) - 1, depth + 1)
            root = mine.get(pid)
            if root is not None:
                walk(root, "", True, 0)
            for i, (branch, p) in enumerate(lines[: y + h - 2 - ty]):
                yy = ty + 1 + i
                cv.put(yy, ix, branch, R.FAINT)
                name_w = iw - 22 - cells(branch)
                cv.put(yy, ix + cells(branch), clip(sanitize(p.name), name_w), R.GREEN if p.pid == pid else R.MAIN)
                cv.put(yy, ix + iw - 21, rjust(str(p.pid), 7), R.DIM)
                cv.put(yy, ix + iw - 14, rjust("—" if p.cpu is None else f"{p.cpu:.1f}", 7),
                       R.grad("cpu", min(1.0, (p.cpu or 0) / 100)))
                cv.put(yy, ix + iw - 7, rjust(fmt_mem(p.rss), 7), R.CYAN)
            if len(lines) > y + h - 2 - ty:
                cv.put(y + h - 1, x + w - 12, f" +{len(lines) - (y + h - 2 - ty)} more ", R.DIM)
            return
        if sel[0] == "sess":
            s = next((s for s in self.usage.sessions if ("sess", s.bucket, s.source, s.key) == sel), None)
            if s is None:
                return
            info = [("bucket", s.bucket), ("journal", s.source), ("model", sanitize(s.model)), ("session", s.key),
                    ("tokens 1h", fmt_tok(s.tokens)), ("last usage", fmt_age(self.now - s.last) + " ago"),
                    ("note", "metered sessions are never joined to PIDs")]
        else:
            job = next((j for src in self.cloud for j in src.jobs if (j.provider, j.id) == sel), None)
            if job is None:
                return
            info = [("provider", job.provider), ("id", sanitize(job.id)), ("state", job.state),
                    ("created", job.created.astimezone().strftime("%Y-%m-%d %H:%M") if job.created else "—"),
                    ("updated", job.updated.astimezone().strftime("%Y-%m-%d %H:%M") if job.updated else "—"),
                    ("note", "remote job: no local PID, CPU or token estimate")]
        for i, (k, v) in enumerate(info[: h - 2]):
            cv.put(y + 1 + i, ix, ljust(k, 12), R.DIM)
            cv.put(y + 1 + i, ix + 13, clip(v, iw - 13), R.MAIN)

    def view_usage(self) -> None:
        w, h = self.cv.w, self.cv.h
        bh = max(8, min(14, h // 2 - 2))
        self.burn_box(0, 0, w, bh, wide=True)
        self.usage_table(bh, 0, w, h - bh)

    # ---------------------------------------------------------------- cpu
    def header_tags(self, y: int, x: int, w: int) -> None:
        cv = self.cv
        clock = time.strftime("%H:%M:%S", time.localtime(self.now))
        tag(cv, y, x + (w - cells(clock)) // 2 - 1, clock, fg=R.TITLE, bold=True)
        right = f"agenttop · {self.m.model} · 1000ms" if w >= 80 else "agenttop"
        rx = x + w - 4 - cells(right)
        if rx > x + (w + cells(clock)) // 2 + 1:
            tag(cv, y, rx, right, fg=R.DIM)
        b = self.sys.battery if self.sys else None
        label = f"BAT{'▲' if b[1] else '▼'} {b[0]:.0f}% " if b else ""
        bw = cells(label) + 10
        bx = rx - bw - 3
        if b and bx > x + (w + cells(clock)) // 2 + 1:
            pct = b[0]
            cv.put(y, bx, "┐", R.BORDER)
            cv.put(y, bx + 1, label, R.MAIN)
            meter(cv, y, bx + 1 + cells(label), 10, pct / 100, "mem")
            cv.put(y, bx + 1 + bw, "┌", R.BORDER)
        if self.s.filter or self.s.editing:
            f = f"filter: {self.s.filter}{'_' if self.s.editing else ''}"
            tag(cv, y, x + 12, clip(f, max(8, w // 2 - 24)), fg=R.AMBER)

    def cpu_box(self, y: int, x: int, w: int, h: int, compact: bool = False) -> None:
        cv, snap, sens = self.cv, self.sys, self.sens
        box(cv, y, x, w, h, "cpu", "1")
        iw = min(max(34, int(w * 0.36)), 58) if not compact else min(44, w // 2)
        self.header_tags(y, x, w if not compact else w - iw - 2)
        if snap is None:
            return
        gx, gy, gw, gh = x + 1, y + 1, w - iw - 3, h - 2
        hist = snap.history
        if gh >= 4 and gw > 10:
            up = max(2, int(round(gh * 0.62)))
            down = gh - up - 1
            graph(cv, gy, gx, gw, up, hist["cpu"], 100, "cpu")
            label = "─ cpu total ▲ ▼ gpu ─"
            cv.put(gy + up, gx, "─" * gw, R.FAINT)
            cv.put(gy + up, gx + max(0, (gw - cells(label)) // 2), label, R.DIM)
            if down > 0:
                graph(cv, gy + up + 1, gx, gw, down, hist["gpu"], 100, "gpu", mirror=True)
        elif gw > 10:
            graph(cv, gy, gx, gw, gh, hist["cpu"], 100, "cpu")
        cv.put(y + h - 1, x + 2, f" up {_uptime(self.now - snap.boot)} ", R.DIM)
        # inset
        ix = x + w - iw - 2
        if h > 8:
            box(cv, y + 1, ix, iw + 1, h - 2, sanitize(self.m.brand), color=R.FAINT, title_color=R.CYAN)
            self.cpu_inset(y + 2, ix + 1, iw - 1, h - 4)
        else:
            tag(cv, y, ix, sanitize(self.m.brand), fg=R.CYAN, bold=True)
            for r in range(1, h - 1):
                cv.put(y + r, ix, "│", R.FAINT)
            self.cpu_inset(y + 1, ix + 1, iw, h - 2)

    def cpu_inset(self, y: int, x: int, w: int, h: int) -> None:
        cv, snap, sens = self.cv, self.sys, self.sens
        temps = sens.temps if sens else None
        rows: list = []
        sp = 6 if w >= 40 else 0

        def bar_line(label: str, frac, pct, gradient, hist, top, tail: str, tail_color: int):
            def draw(yy):
                cv.put(yy, x, label, R.CYAN, True)
                mw = w - 4 - 5 - (sp + 1 if sp else 0) - cells(tail) - 1
                meter(cv, yy, x + 4, max(3, mw), frac, gradient)
                cv.put(yy, x + 4 + max(3, mw), rjust(fmt_pct(pct), 5), R.MAIN)
                xx = x + 4 + max(3, mw) + 6
                if sp:
                    spark(cv, yy, xx, sp, hist, top, gradient)
                    xx += sp + 1
                cv.put(yy, xx, tail, tail_color)
            return draw

        rows.append(bar_line("CPU", (snap.cpu_total or 0) / 100 if snap.cpu_total is not None else None,
                             snap.cpu_total, "cpu", snap.history["cpu"], 100,
                             _fmt_temp(temps.cpu_avg if temps else None), _temp_color(temps.cpu_avg if temps else None)))
        cores = snap.per_core
        avail = h - 4
        cols = next((c for c in (1, 2, 3, 4) if w // c >= 13 and (len(cores) + c - 1) // c <= avail), 0)
        need = (len(cores) + cols - 1) // cols if cols else 0
        if cores and cols:
            cw = w // cols
            for r in range(need):
                def core_row(yy, r=r):
                    for c in range(cols):
                        i = r + c * need
                        if i >= len(cores):
                            continue
                        cx = x + c * cw
                        cv.put(yy, cx, f"C{i}", R.DIM)
                        sw = max(3, cw - 4 - 6 - (1 if c < cols - 1 else 0))
                        hist = snap.history["cores"][i] if i < len(snap.history["cores"]) else []
                        spark(cv, yy, cx + 3, sw, hist, 100, "cpu")
                        cv.put(yy, cx + 3 + sw, rjust(fmt_pct(cores[i]), 5), R.grad("cpu", cores[i] / 100))
                rows.append(core_row)
        elif cores:
            def cores_compact(yy):
                cv.put(yy, x, "Cores", R.DIM)
                xx = x + 6
                for v in cores:
                    if xx >= x + w:
                        break
                    ch = " ▁▂▃▄▅▆▇█"[min(8, int(v / 100 * 8 + 0.5))] if cv.unicode else str(min(9, int(v / 10)))
                    cv.put(yy, xx, ch, R.grad("cpu", v / 100))
                    xx += 1
            rows.append(cores_compact)
        la = snap.load

        def load_row(yy):
            load = f"Load avg: {la[0]:.2f} {la[1]:.2f} {la[2]:.2f}"
            cv.put(yy, x, rjust(load, w), R.MAIN)
            watts = sens.power if sens else None
            free = w - cells(load) - 1
            if watts is not None and free >= 10:
                txt = f"PWR {watts:.1f}W"
                cv.put(yy, x, "PWR", R.CYAN, True)
                cv.put(yy, x + 4, txt[4:], R.MAIN)
                vals = [v for v in self.m.power_hist.values() if v is not None]
                sw = min(8, free - cells(txt) - 2)
                if sw >= 3:
                    spark(cv, yy, x + cells(txt) + 1, sw, self.m.power_hist.values(), max(vals + [30.0]), "temp")
        rows.append(load_row)
        gpu = sens.gpu if sens else None
        rows.append(bar_line("GPU", gpu / 100 if gpu is not None else None, gpu, "gpu", snap.history["gpu"], 100,
                             _fmt_temp(temps.gpu_avg if temps else None), _temp_color(temps.gpu_avg if temps else None)))

        def fan_row(yy):
            cv.put(yy, x, "FAN", R.CYAN, True)
            fans = sens.fans if sens else None
            if fans is None:
                cv.put(yy, x + 4, "reading…", R.DIM)
            elif fans.status == "no fans":
                cv.put(yy, x + 4, "No fans", R.DIM)
            elif fans.status == "unavailable":
                cv.put(yy, x + 4, clip(f"unavailable · {fans.reason}", w - 4), R.AMBER)
            else:
                txt = " ".join("—" if r is None else ("stopped" if r == 0 else f"{r:.0f}") for r in fans.rpms) + " rpm"
                cv.put(yy, x + 4, txt, R.MAIN)
                vals = [v for v in self.m.fan_hist.values() if v is not None]
                top = max(vals + [3000.0])
                sw = w - 4 - cells(txt) - 2 - 7
                if sw > 3:
                    spark(cv, yy, x + 5 + cells(txt), sw, self.m.fan_hist.values(), top, "temp")
                mx = temps.cpu_max if temps else None
                cv.put(yy, x + w - 7, rjust(f"↑{_fmt_temp(mx)}" if mx else "", 7), _temp_color(mx))
        rows.append(fan_row)
        for i, draw in enumerate(rows[:h]):
            draw(y + i)

    # ---------------------------------------------------------------- mem / net
    def mem_box(self, y: int, x: int, w: int, h: int) -> None:
        cv, snap = self.cv, self.sys
        box(cv, y, x, w, h, "mem")
        if snap is None:
            return
        iw = w - 2
        ix = x + 1
        tot = snap.mem_total
        lines = []

        def kv(label, value, color=R.MAIN):
            def d(yy):
                cv.put(yy, ix, label, R.DIM)
                cv.put(yy, ix + iw - cells(value), value, color)
            return d

        def bar(frac, gradient):
            def d(yy):
                meter(cv, yy, ix, iw - 5, frac, gradient)
                cv.put(yy, ix + iw - 4, rjust(fmt_pct(frac * 100 if frac is not None else None), 4), R.MAIN)
            return d

        def hist_graph(name, gradient, rows):
            def d(yy):
                graph(cv, yy - rows + 1, ix, iw, rows, snap.history[name], 100, gradient)
            return d

        used_f = snap.mem_used / tot if tot else None
        lines.append((1, kv("Total:", fmt_bytes(tot))))
        lines.append((1, kv("Used:", fmt_bytes(snap.mem_used), R.grad("mem", used_f or 0))))
        lines.append((1, bar(used_f, "mem")))
        lines.append((1, kv("Available:", fmt_bytes(snap.mem_available))))
        if snap.mem_wired is not None:
            lines.append((1, kv("Wired:", fmt_bytes(snap.mem_wired))))
        sw_f = snap.swap_used / snap.swap_total if snap.swap_total else None
        lines.append((1, kv("Swap:", f"{fmt_bytes(snap.swap_used)} / {fmt_bytes(snap.swap_total)}" if snap.swap_total else "off")))
        if snap.swap_total:
            lines.append((1, bar(sw_f, "swap")))
        df = snap.disk_used / snap.disk_total if snap.disk_used is not None and snap.disk_total else None
        lines.append((1, kv("Disk:", f"{fmt_bytes(snap.disk_used, 0)} / {fmt_bytes(snap.disk_total, 0)}")))
        lines.append((1, bar(df, "disk")))
        avail = h - 2
        used_rows = sum(n for n, _ in lines)
        yy = y + 1
        for n, d in lines:
            if yy >= y + 1 + avail:
                break
            d(yy)
            yy += n
        extra = y + h - 1 - yy
        if extra >= 2:
            graph(cv, yy, ix, iw, extra, snap.history["mem"], 100, "mem")
        del used_rows

    def net_box(self, y: int, x: int, w: int, h: int) -> None:
        cv, snap = self.cv, self.sys
        scope = "+".join(snap.net_ifaces) if snap and snap.net_ifaces else "no link"
        box(cv, y, x, w, h, "net", right=clip(scope, max(6, w // 2 - 4)))
        if snap is None:
            return
        ix, iw = x + 1, w - 2
        sw = min(22, max(16, iw // 2))
        gw = iw - sw - 1
        gh = h - 2
        rx_hist, tx_hist = snap.history["net_rx"], snap.history["net_tx"]
        top = max([v for v in rx_hist + tx_hist if v] + [1024.0])
        up = max(1, gh // 2)
        if gw > 4:
            graph(cv, y + 1, ix, gw, up, rx_hist, top, "down")
            graph(cv, y + 1 + up, ix, gw, gh - up, tx_hist, top, "up", mirror=True)
            cv.put(y + 1, ix, fmt_bytes(top, 0) + "/s", R.FAINT)
        sx = ix + gw + 1
        peak_rx = max([v for v in rx_hist if v is not None], default=None)
        peak_tx = max([v for v in tx_hist if v is not None], default=None)
        rows = [
            ("▼", fmt_rate(snap.net_rx), R.grad("down", 0.8)),
            ("top", fmt_rate(peak_rx), R.DIM),
            ("▲", fmt_rate(snap.net_tx), R.grad("up", 0.8)),
            ("top", fmt_rate(peak_tx), R.DIM),
            ("Σ", f"{fmt_bytes(snap.net_rx_total, 0)}▼ {fmt_bytes(snap.net_tx_total, 0)}▲", R.DIM),
            ("disk R", fmt_rate_short(snap.disk_read), R.grad("disk", 0.8)),
            ("disk W", fmt_rate_short(snap.disk_write), R.grad("disk", 0.5)),
        ]
        for i, (k, v, col) in enumerate(rows[: gh]):
            cv.put(y + 1 + i, sx, k, col, k in ("▼", "▲"))
            if v:
                v = clip(v, sw - cells(k) - 1)
                cv.put(y + 1 + i, sx + sw - cells(v), v, R.MAIN if k in ("▼", "▲") or k.startswith("disk") else R.DIM)
        if gh > len(rows) + 1:
            dh = gh - len(rows)
            dtop = max([v for v in snap.history["disk_r"] + snap.history["disk_w"] if v] + [1 << 20])
            graph(cv, y + 1 + len(rows), sx, sw, dh, snap.history["disk_r"], dtop, "disk")

    # ---------------------------------------------------------------- tokens
    def _usage_tag(self) -> tuple[str, int]:
        u = self.usage
        if u.status == "unavailable":
            return "unavailable", R.RED
        if u.status == "indexing":
            return "indexing", R.AMBER
        if u.total and u.total.today.tokens and u.total.today.unpriced_share > 0:
            return "partial", R.AMBER
        if u.malformed:
            return "partial data", R.AMBER
        return "live", R.GREEN

    def burn_box(self, y: int, x: int, w: int, h: int, compact: bool = False, wide: bool = False) -> None:
        cv, u = self.cv, self.usage
        label, color = self._usage_tag()
        box(cv, y, x, w, h, "token burn", "4")
        tag(cv, y, x + w - 4 - cells(label), label, fg=color, bold=True)
        ix, iw, ih = x + 1, w - 2, h - 2
        if u.status == "unavailable" or u.total is None:
            cv.put(y + 1, ix + 1, clip(u.reason or "waiting for Tokenwatch…", iw - 2), R.AMBER if u.status != "unavailable" else R.RED)
            return
        t = u.total
        sw = min(34, max(26, iw * 2 // 5)) if not compact else min(40, iw // 2)
        gw = iw - sw - 1
        # 60 one-minute buckets stretched to the graph width
        hist = list(u.history)
        if gw > 4:
            rep = max(1, (gw * 2) // max(1, len(hist)))
            vals = [v for v in hist for _ in range(rep)]
            top = max(hist + [1])
            graph(cv, y + 1, ix, gw, ih, vals, top, "tok")
            if top > 1:
                cv.put(y + 1, ix, f"{fmt_tok(top)}/min", R.FAINT)
            cv.put(y + h - 2, ix, "−60m", R.FAINT)
            cv.put(y + h - 2, ix + gw - 3, "now", R.FAINT)
        sx = ix + gw + 1
        usd_hr = t.usd_hr
        partial = t.m5.tokens and t.m5.unpriced_share > 0
        rows = [
            ("tok/min", fmt_tok(t.tpm), R.grad("tok", 0.8), True),
            ("fresh/min", fmt_tok(t.fresh_tpm), R.MAIN, False),
            ("$/hr", fmt_usd(usd_hr) + (" partial" if partial and usd_hr is not None else ""), R.AMBER if partial else R.GREEN, True),
            ("1h", f"{fmt_tok(t.h1.tokens)}  {self._usd(t.h1)}", R.MAIN, False),
            ("today", f"{fmt_tok(t.today.tokens)}  {self._usd(t.today)}", R.MAIN, False),
            ("last", fmt_age(self.now - u.last_event) if u.last_event else "—", R.DIM, False),
        ]
        if compact:
            rows = rows[:4]
        for i, (k, v, col, bold) in enumerate(rows[:ih]):
            cv.put(y + 1 + i, sx, k, R.DIM)
            cv.put(y + 1 + i, sx + sw - cells(v), clip(v, sw - 7), col, bold)
        line = y + 1 + len(rows)
        for b in BUCKETS:
            if line >= y + h - 1:
                break
            bb = u.buckets.get(b)
            if bb is None:
                continue
            cv.put(line, sx, b, BUCKET_COLOR[b])
            v = f"{fmt_tok(bb.tpm)}/m {fmt_usd(bb.usd_hr)}/h"
            cv.put(line, sx + sw - cells(v), v, R.MAIN if bb.m5.tokens else R.DIM)
            line += 1
        if line < y + h - 1:
            meta = f"prices {u.prices}" + (f" · cursor {fmt_age(u.cursor_age)}" if u.cursor_age is not None else "")
            cv.put(line, sx, clip(meta, sw), _state_color("ready" if u.prices == "loaded" else "partial"))

    @staticmethod
    def _usd(win) -> str:
        if not win.any_priced:
            return "—" if win.tokens else "$0"
        s = fmt_usd(win.known_usd)
        return s + ("*" if win.unpriced_share > 0 else "")

    # ---------------------------------------------------------------- lists
    def _list(self, name: str, ids: list, visible: int) -> tuple[int, int]:
        """Resolve selection by identity and scroll offset. Returns (selected index, first row)."""
        st = self.s
        st.rows[name] = ids
        if not ids:
            return -1, 0
        sel = st.sel.get(name)
        idx = ids.index(sel) if sel in ids else 0
        st.sel[name] = ids[idx]
        off = st.offset.get(name, 0)
        if idx < off:
            off = idx
        elif idx >= off + visible:
            off = idx - visible + 1
        off = max(0, min(off, max(0, len(ids) - visible)))
        st.offset[name] = off
        return idx, off

    def procs_box(self, y: int, x: int, w: int, h: int, compact: bool = False) -> None:
        cv, snap, st = self.cv, self.sys, self.s
        sort_label = "cpu ↓" if st.sort == "cpu" else "mem ↓"
        box(cv, y, x, w, h, "proc", "2")
        tag(cv, y, x + w - 4 - cells(sort_label), sort_label, fg=R.TITLE, bold=True)
        if snap is None:
            return
        owner = self.m.detector.owner
        procs = [p for p in sort_procs(snap.procs, st.sort)
                 if _matches(st, p.name, p.pid, owner.get(p.pid))]
        ix, iw = x + 1, w - 2
        show_user = iw >= 70
        show_thr = iw >= 60
        show_spark = iw >= 52
        agent_w = 11 if iw >= 64 else 0
        cols = [("Pid", 7, True), ("Program", 0, False)]
        if agent_w:
            cols.append(("Agent", agent_w, False))
        if show_thr:
            cols.append(("Thr", 4, True))
        if show_user:
            cols.append(("User", 9, False))
        cols.append(("MemB", 6, True))
        if show_spark:
            cols.append(("", 8, False))
        cols.append(("Cpu%", 6, True))
        fixed = sum(c[1] + 1 for c in cols if c[1])
        prog_w = max(8, iw - fixed - 1)
        widths = [c[1] or prog_w for c in cols]
        xx = ix
        for (name, _, right), cw in zip(cols, widths):
            cv.put(y + 1, xx, rjust(name, cw) if right else ljust(name, cw), R.TITLE, True)
            xx += cw + 1
        visible = h - 3
        ids = [(p.pid, p.create) for p in procs]
        idx, off = self._list("procs", ids, visible)
        for row, p in enumerate(procs[off: off + visible]):
            yy = y + 2 + row
            selected = off + row == idx and st.focus == "procs"
            agent = owner.get(p.pid, "")
            cpu = p.cpu
            vals = [
                (str(p.pid), R.DIM),
                (sanitize(p.name), R.GREEN if agent else R.MAIN),
            ]
            if agent_w:
                vals.append((agent, R.GREEN))
            if show_thr:
                vals.append(("—" if p.threads is None else str(p.threads), R.DIM))
            if show_user:
                vals.append((_username(p.uid), R.DIM))
            vals.append((fmt_mem(p.rss), R.CYAN))
            if show_spark:
                vals.append(("", R.DIM))
            vals.append(("—" if cpu is None else (f"{cpu:.1f}" if cpu < 100 else f"{cpu:.0f}"),
                         R.grad("cpu", min(1.0, (cpu or 0) / 100))))
            xx = ix
            for (name, _, right), cw, (text, col) in zip(cols, widths, vals):
                if name == "" and show_spark:
                    spark(cv, yy, xx, cw, p.spark, max(100.0, max(p.spark, default=0)), "cpu")
                else:
                    cv.put(yy, xx, rjust(text, cw) if right else ljust(text, cw), col)
                xx += cw + 1
            if selected:
                cv.fill_bg(yy, ix, iw, R.SELECT_BG)
        pos = f"{idx + 1 if idx >= 0 else 0}/{len(procs)}"
        cv.put(y + h - 1, x + w - 2 - cells(pos), pos, R.DIM)
        hint = "↑↓ select · s sort · / filter · ? help" if not compact else "s sort · / filter"
        if w > cells(hint) + cells(pos) + 6:
            tag(cv, y + h - 1, x + 2, hint, fg=R.DIM)

    def agents_box(self, y: int, x: int, w: int, h: int, compact: bool = False, wide: bool = False) -> None:
        cv, st = self.cv, self.s
        box(cv, y, x, w, h, "agents", "3")
        ix, iw = x + 1, w - 2
        lines: list = []  # (identity or None, draw(yy))
        agents = [a for a in self.m.agents if _matches(st, a.tool, a.pid)]
        clients = [a for a in agents if a.role == "client"]
        services = [a for a in agents if a.role == "service"]
        tree_cpu = sum(a.tree_cpu or 0 for a in clients)

        def header(text, color, right=""):
            right = clip(right, max(0, iw - cells(text) - 2))

            def d(yy):
                cv.put(yy, ix, text, color, True)
                cv.put(yy, ix + cells(text) + 1, "─" * max(0, iw - cells(text) - cells(right) - 2), R.FAINT)
                if right:
                    cv.put(yy, ix + iw - cells(right), right, R.DIM)
            return d

        lines.append((None, header("local", R.CYAN, f"{len(clients)} clients · {len(services)} services · {tree_cpu:.0f}% tree")))
        tool_w = 14 if iw >= 60 else 11
        show_spark = iw >= 58
        show_rss = iw >= 52
        show_up = iw >= 44

        def agent_row(a):
            def d(yy):
                xx = ix
                col = R.MAIN if a.role == "client" else R.DIM
                cv.put(yy, xx, ljust(a.tool, tool_w), R.GREEN if a.role == "client" else R.DIM, a.role == "client")
                xx += tool_w + 1
                cv.put(yy, xx, rjust(str(a.pid), 6), R.DIM)
                xx += 7
                if show_up:
                    cv.put(yy, xx, rjust(fmt_age(self.now - a.create), 5), R.DIM)
                    xx += 6
                cv.put(yy, xx, rjust(fmt_pct(a.self_cpu), 5), col)
                xx += 6
                tc = a.tree_cpu
                cv.put(yy, xx, rjust(fmt_pct(tc), 5), R.grad("cpu", min(1.0, (tc or 0) / 100)), True)
                xx += 6
                if show_spark:
                    hist = self.m.agent_hist.get((a.pid, a.create), ())
                    spark(cv, yy, xx, 6, hist, max(100.0, max(hist, default=0)), "cpu")
                    xx += 7
                if show_rss:
                    cv.put(yy, xx, rjust(fmt_mem(a.tree_rss), 6), R.CYAN)
                    xx += 7
                extra = a.state
                if a.children:
                    extra += f" +{a.children}"
                cv.put(yy, xx, clip(extra, ix + iw - xx), R.DIM)
            return d

        def colhead(yy):
            xx = ix
            cv.put(yy, xx, ljust("tool", tool_w), R.TITLE, True)
            xx += tool_w + 1
            for label, cw in (("pid", 6), ("up", 5), ("self", 5), ("tree", 5)):
                if label == "up" and not show_up:
                    continue
                cv.put(yy, xx, rjust(label, cw), R.TITLE, True)
                xx += cw + 1
            if show_spark:
                xx += 7
            if show_rss:
                cv.put(yy, xx, rjust("RSS", 6), R.TITLE, True)
                xx += 7
            cv.put(yy, xx, "state", R.TITLE, True)
        lines.append((None, colhead))
        for a in clients + services:
            lines.append((("agent", a.pid, a.create), agent_row(a)))
        if not agents:
            lines.append((None, lambda yy: cv.put(yy, ix + 1, "no local agent processes" + (" match" if st.filter else ""), R.DIM)))
        # cloud
        live_jobs = sum(len(s.jobs) for s in self.cloud if s.status == "live")
        lines.append((None, header("cloud", R.CYAN, f"{live_jobs} remote jobs")))
        for src in self.cloud:
            def src_line(yy, src=src):
                cv.put(yy, ix, ljust(src.provider, 8), R.MAIN, True)
                txt = src.status
                if src.fetched_at:
                    txt += f" · {fmt_age(self.now - src.fetched_at)} ago"
                if src.detail and src.status != "live":
                    txt += f" · {src.detail}"
                if src.truncated:
                    txt += " · truncated"
                if src.status in ("live", "stale"):
                    txt += f" · {len(src.jobs)} jobs"
                cv.put(yy, ix + 9, clip(sanitize(txt), iw - 9), _state_color(src.status))
            lines.append((None, src_line))
            for j in src.jobs:
                if not _matches(st, src.provider, j.id, j.state):
                    continue

                def job_line(yy, j=j, src=src):
                    stale = src.status != "live"
                    cv.put(yy, ix + 2, sanitize(j.id)[:10], R.DIM)
                    jc = {"running": R.GREEN, "needs input": R.AMBER, "failed": R.RED, "unknown": R.AMBER}.get(j.state, R.DIM)
                    cv.put(yy, ix + 13, ljust(j.state + (" (stale)" if stale else ""), 18), R.AMBER if stale else jc)
                    upd = j.updated.timestamp() if j.updated else None
                    cv.put(yy, ix + 32, f"upd {fmt_age(self.now - upd)}" if upd else "", R.DIM)
                lines.append(((j.provider, j.id), job_line))
        # metered sessions
        u = self.usage
        sessions = [s for s in u.sessions if _matches(st, s.bucket, s.source, s.model, s.key)]
        lines.append((None, header("metered", R.CYAN, "Tokenwatch buckets · last hour")))
        if u.status == "unavailable":
            lines.append((None, lambda yy: cv.put(yy, ix + 1, clip(u.reason, iw - 2), R.RED)))
        elif not sessions:
            lines.append((None, lambda yy: cv.put(yy, ix + 1, "indexing journals…" if u.status == "indexing" else "no metered usage in the last hour", R.DIM)))
        for s in sessions:
            def sess_line(yy, s=s):
                xx = ix
                cv.put(yy, xx, ljust(s.bucket, 7), BUCKET_COLOR.get(s.bucket, R.MAIN))
                xx += 8
                cv.put(yy, xx, ljust(s.source, 7), R.DIM)
                xx += 8
                cv.put(yy, xx, s.key, R.DIM)
                xx += 7
                cv.put(yy, xx, rjust(fmt_age(self.now - s.last), 4), R.GREEN if self.now - s.last < 120 else R.DIM)
                xx += 5
                cv.put(yy, xx, rjust(fmt_tok(s.tokens), 6), R.grad("tok", 0.7))
                xx += 7
                cv.put(yy, xx, clip(sanitize(s.model), ix + iw - xx), R.MAIN)
            lines.append((("sess", s.bucket, s.source, s.key), sess_line))
        visible = h - 2
        ids = [i for i, _ in lines if i is not None]
        idx, _ = self._list("agents", ids, visible)
        sel_id = ids[idx] if idx >= 0 else None
        # scroll so the selected identity is visible (header lines scroll with it)
        pos = next((n for n, (i, _) in enumerate(lines) if i == sel_id), 0)
        off = st.offset.get("agents_lines", 0)
        if st.focus == "agents":
            if pos < off:
                off = max(0, pos - 1)
            elif pos >= off + visible:
                off = pos - visible + 1
        off = max(0, min(off, max(0, len(lines) - visible)))
        st.offset["agents_lines"] = off
        for row, (ident, d) in enumerate(lines[off: off + visible]):
            yy = y + 1 + row
            d(yy)
            if ident is not None and ident == sel_id and st.focus == "agents":
                cv.fill_bg(yy, ix, iw, R.SELECT_BG)
        if len(lines) > visible:
            more = f"{off + 1}-{min(len(lines), off + visible)}/{len(lines)}"
            cv.put(y + h - 1, x + w - 2 - cells(more), more, R.DIM)

    def usage_table(self, y: int, x: int, w: int, h: int) -> None:
        cv, u, st = self.cv, self.usage, self.s
        box(cv, y, x, w, h, "usage by provider / model")
        ix, iw = x + 1, w - 2
        if u.status == "unavailable" or u.total is None:
            cv.put(y + 1, ix + 1, clip(u.reason or "waiting…", iw - 2), R.RED if u.status == "unavailable" else R.AMBER)
            return
        cols = [("bucket", 8, False), ("model", 0, False), ("tok/min", 9, True), ("today", 9, True),
                ("known $", 10, True), ("unpriced", 9, True)]
        fixed = sum(c[1] + 1 for c in cols if c[1])
        mw = max(10, iw - fixed - 1)
        widths = [c[1] or mw for c in cols]

        def row(yy, vals, colors, bold=False):
            xx = ix
            for (_, _, right), cw, v, c in zip(cols, widths, vals, colors):
                cv.put(yy, xx, rjust(v, cw) if right else ljust(v, cw), c, bold)
                xx += cw + 1

        row(y + 1, [c[0] for c in cols], [R.TITLE] * 6, True)
        lines = []
        for b in BUCKETS:
            bb = u.buckets[b]
            lines.append((("bucket", b), [b, "all models", fmt_tok(bb.tpm), fmt_tok(bb.today.tokens),
                                          self._usd(bb.today), f"{bb.today.unpriced_share * 100:.0f}%" if bb.today.tokens else "—"],
                          [BUCKET_COLOR[b], R.TITLE, R.grad("tok", 0.8), R.MAIN, R.GREEN, R.DIM], True))
            for mrow in u.models:
                if mrow.bucket != b or not _matches(st, b, mrow.model):
                    continue
                lines.append((("model", b, mrow.model), ["", sanitize(mrow.model), fmt_tok(mrow.tpm), fmt_tok(mrow.today.tokens),
                                                       self._usd(mrow.today),
                                                       f"{mrow.today.unpriced_share * 100:.0f}%" if mrow.today.tokens else "—"],
                              [R.DIM, R.MAIN, R.grad("tok", 0.6), R.MAIN, R.GREEN if mrow.today.any_priced else R.AMBER, R.DIM], False))
        t = u.total
        lines.append((("total",), ["total", "", fmt_tok(t.tpm), fmt_tok(t.today.tokens), self._usd(t.today),
                                   f"{t.today.unpriced_share * 100:.0f}%" if t.today.tokens else "—"],
                      [R.TITLE] * 6, True))
        visible = h - 4
        ids = [i for i, *_ in lines]
        idx, off = self._list("usage", ids, visible)
        for r, (ident, vals, colors, bold) in enumerate(lines[off: off + visible]):
            yy = y + 2 + r
            row(yy, vals, colors, bold)
            if off + r == idx and st.focus == "usage":
                cv.fill_bg(yy, ix, iw, R.SELECT_BG)
        foot = (f"sources: {', '.join(u.sources) or 'none'} · prices {u.prices}"
                + (f" · cursor cache {fmt_age(u.cursor_age)} old" if u.cursor_age is not None else "")
                + (f" · {u.malformed} malformed lines skipped" if u.malformed else "")
                + " · * partial: some tokens unpriced · token value, not invoices")
        cv.put(y + h - 2, ix, clip(foot, iw), R.DIM)

    # ---------------------------------------------------------------- small
    def small_summary(self) -> None:
        cv, snap, sens, u = self.cv, self.sys, self.sens, self.usage
        w, h = cv.w, cv.h
        box(cv, 0, 0, w, h, "agenttop", "1")
        if snap is None:
            return
        fans = sens.fans if sens else None
        fan = ("reading…" if fans is None else fans.status if fans.status != "ok"
               else " ".join("—" if r is None else f"{r:.0f}" for r in fans.rpms) + " rpm")
        t = u.total
        label, color = self._usage_tag()
        items = [
            ("CPU", fmt_pct(snap.cpu_total), R.grad("cpu", (snap.cpu_total or 0) / 100)),
            ("Load", " ".join(f"{v:.2f}" for v in snap.load), R.MAIN),
            ("Mem", f"{fmt_bytes(snap.mem_used)} / {fmt_bytes(snap.mem_total)}", R.MAIN),
            ("GPU", fmt_pct(sens.gpu if sens else None), R.MAIN),
            ("Fan", fan, R.MAIN),
            ("Temp", _fmt_temp(sens.temps.cpu_avg if sens else None), R.MAIN),
            ("Net", f"▼{fmt_rate(snap.net_rx)} ▲{fmt_rate(snap.net_tx)}", R.MAIN),
            ("Tokens", f"{fmt_tok(t.tpm)}/min · {fmt_usd(t.usd_hr)}/hr" if t else label, color),
            ("Today", f"{fmt_tok(t.today.tokens)} · {self._usd(t.today)}" if t else "—", R.MAIN),
            ("Agents", f"{sum(1 for a in self.m.agents if a.role == 'client')} local", R.GREEN),
        ]
        for s in self.cloud:
            items.append((s.provider, s.status, _state_color(s.status)))
        visible = h - 2
        ids = [k for k, *_ in items]
        _, off = self._list("summary", ids, visible)
        for i, (k, v, c) in enumerate(items[off: off + visible]):
            cv.put(1 + i, 2, ljust(k, 8), R.DIM)
            cv.put(1 + i, 11, clip(v, w - 13), c)

    def help_overlay(self) -> None:
        cv = self.cv
        w = min(cv.w - 4, 92)
        h = min(cv.h - 2, len(HELP) + 3)
        x, y = (cv.w - w) // 2, (cv.h - h) // 2
        for r in range(h):
            cv.put(y + r, x, " " * w, R.MAIN)
        box(cv, y, x, w, h, "help", "?", color=R.CYAN)
        for i, (k, v) in enumerate(HELP[: h - 3]):
            yy = y + 1 + i
            if not v:
                cv.put(yy, x + 2, k, R.CYAN, True)
                continue
            cv.put(yy, x + 3, ljust(k, 24), R.TITLE, True)
            cv.put(yy, x + 28, clip(v, w - 30), R.MAIN)
        cv.put(y + h - 2, x + 2, "press any key to return", R.DIM)


# ====================================================================== input


LIST_FOR_VIEW = {"overview": "procs", "processes": "procs", "agents": "agents", "usage": "usage"}


def handle_key(state: State, key: int | str) -> bool:
    """Apply one keypress. Returns False to quit."""
    if state.help:
        state.help = False
        return True
    if state.editing:
        if key in (27,):
            state.filter, state.editing = "", False
        elif key in (10, 13, curses.KEY_ENTER):
            state.editing = False
        elif key in (curses.KEY_BACKSPACE, 127, 8):
            state.filter = state.filter[:-1]
        elif isinstance(key, str) and key.isprintable():
            state.filter = (state.filter + key)[:40]
        elif isinstance(key, int) and 32 <= key < 127:
            state.filter = (state.filter + chr(key))[:40]
        return True
    ch = chr(key) if isinstance(key, int) and 0 <= key < 0x110000 else key
    if ch in ("q", "Q"):
        return False
    if ch in VIEWS:
        state.view = VIEWS[ch]
        state.focus = LIST_FOR_VIEW[state.view]
        return True
    if ch == "?":
        state.help = True
    elif ch == "s":
        state.sort = "rss" if state.sort == "cpu" else "cpu"
    elif ch == "/":
        state.editing = True
    elif key == 27:
        state.filter = ""
    elif ch == "\t" and state.view == "overview":
        state.focus = "agents" if state.focus == "procs" else "procs"
    else:
        step = {curses.KEY_DOWN: 1, "j": 1, curses.KEY_UP: -1, "k": -1, curses.KEY_NPAGE: 10,
                curses.KEY_PPAGE: -10, "g": -10**9, "G": 10**9}.get(key if isinstance(key, int) and key > 255 else ch)
        if step:
            name = state.focus if state.view == "overview" else LIST_FOR_VIEW[state.view]
            ids = state.rows.get(name) or []
            if ids:
                cur = state.sel.get(name)
                idx = ids.index(cur) if cur in ids else 0
                state.sel[name] = ids[max(0, min(len(ids) - 1, idx + step))]
    return True


# ====================================================================== curses


class Screen:
    def __init__(self, stdscr):
        self.scr = stdscr
        self.pairs: dict[tuple[int, int], int] = {}
        self.color = curses.has_colors() and not os.environ.get("NO_COLOR")
        if self.color:
            curses.start_color()
            try:
                curses.use_default_colors()
            except curses.error:
                pass
        self.full = self.color and curses.COLORS >= 256

    def attr(self, style) -> int:
        fg, bold, bg = style
        a = curses.A_BOLD if bold else 0
        if not self.color:
            return a | (curses.A_REVERSE if bg != -1 else 0)
        if not self.full:
            fg = R.basic_color(fg)
            bg = -1 if bg == -1 else 0
            if bg == 0:
                a |= curses.A_REVERSE
                bg = -1
        key = (fg, bg)
        if key not in self.pairs:
            n = len(self.pairs) + 1
            if n >= curses.COLOR_PAIRS:
                return a
            curses.init_pair(n, fg, bg)
            self.pairs[key] = n
        return a | curses.color_pair(self.pairs[key])

    def blit(self, cv: Canvas) -> None:
        self.scr.erase()
        for y in range(cv.h):
            for x, text, style in cv.runs(y):
                try:
                    self.scr.addstr(y, x, text, self.attr(style))
                except curses.error:
                    pass  # writing the bottom-right cell always raises
        self.scr.noutrefresh()
        curses.doupdate()


def unicode_ok() -> bool:
    import locale

    return "utf" in (locale.getpreferredencoding(False) or "").lower()


def run(stdscr, mon: Monitor) -> None:
    curses.set_escdelay(25)
    curses.curs_set(0)
    stdscr.keypad(True)
    scr = Screen(stdscr)
    uni = unicode_ok()
    state = State()
    next_tick = time.monotonic()
    while True:
        now = time.monotonic()
        if now >= next_tick:
            mon.tick()
            next_tick += 1.0
            if next_tick <= now:  # skip missed ticks instead of bursting
                next_tick = now + 1.0
        h, w = stdscr.getmaxyx()
        cv = Canvas(w, h, uni)
        Painter(mon, state, cv).draw()
        scr.blit(cv)
        stdscr.timeout(max(1, int((next_tick - time.monotonic()) * 1000)))
        try:
            key = stdscr.get_wch()
        except curses.error:
            continue
        if key == curses.KEY_RESIZE:
            continue
        if not handle_key(state, key if isinstance(key, int) else (ord(key) if len(key) == 1 and ord(key) < 32 else key)):
            return


def once(mon: Monitor, width: int, height: int, wait: float = 5.0) -> str:
    """One plain-text frame after a 1 s delta sample; background sources get up to `wait` seconds."""
    mon.tick()
    time.sleep(1.0)
    deadline = time.monotonic() + wait - 1.0
    while time.monotonic() < deadline:
        u = mon.usage.snapshot
        cloud_ready = all(s.status not in ("connecting",) for s in mon.cloud.snapshot())
        if u.status != "indexing" and mon.sensors.latest is not None and cloud_ready:
            break
        time.sleep(0.1)
    mon.tick()
    cv = Canvas(width, height, unicode_ok())
    Painter(mon, State(), cv).draw()
    late = []
    if mon.usage.snapshot.status == "indexing":
        late.append("usage still indexing")
    if mon.sensors.latest is None:
        late.append("sensors")
    late += [f"{s.provider} {s.status}" for s in mon.cloud.snapshot() if s.status == "connecting"]
    out = cv.text()
    if late:
        out += "\nlate data: " + ", ".join(late)
    return out
