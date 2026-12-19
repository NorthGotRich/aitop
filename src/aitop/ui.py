"""btop-style dashboard: layout, views, input loop. Drawing goes to a Canvas so --once shares it."""
from __future__ import annotations

import curses
import heapq
import math
import os
import socket
import sys
import threading
import textwrap
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta

if os.name == "posix":
    import pwd

from . import config
from .health import inspector
from . import limits as LM
from . import layout as L
from . import render as R
from .agents import AgentDetector
from .cloud import CloudMonitor
from .mac import MacSensors, SensorSnapshot
from .render import Canvas, box, cells, clip, fmt_age, fmt_bytes, fmt_mem, fmt_pct, fmt_rate, fmt_rate_short, fmt_tok, fmt_usd
from .render import graph, ljust, meter, rjust, sanitize, spark, tag
from .system import History, SystemSampler, SystemSnapshot, cpu_brand, sort_procs, sysctl
from .usage import BUCKETS, UsageService, UsageSnapshot

VIEWS = {"1": "overview", "2": "processes", "3": "agents", "4": "usage", "5": "fans"}
LAYOUTS = tuple(L.PRESETS)
MENU_ACTIONS = (("Options", "o"), ("Fans & thermals", "5"), ("Help", "?"), ("Quit", "q"))
LOGO = ("▄▀█ █ ▀█▀ █▀█ █▀█",
        "█▀█ █  █  █▄█ █▀▀")
# Options dialog: category -> [(key, label)]. Values and changes go through option_value / change.
OPTIONS = {
    "general": [("theme", "Color theme"), ("theme_bg", "Theme background"), ("graph_symbol", "Graph symbol"),
                ("interval_ms", "Update ms"), ("ascii", "Force ASCII")],
    "cpu": [("auto_scale", "CPU graph scale"), ("height_delta", "CPU panel height")],
    "layout": [("layout", "Preset"), ("split", "Left width"),
               *[(f"show:{b}", f"Show {L.BOX_NAMES[b].lower()}") for b in L.BOXES], ("reset", "Reset layout")],
    "agents": [("metered_first", "First section"), ("session_order", "Session order"), ("sort", "Process sort")],
    "accounts": [("limits_refresh", "Limits refresh")],  # + one "acct:<provider>" row per provider (option_items)
}
SYMBOLS = ("braille", "block", "tty")
OPTION_HELP = {
    "theme": f"Use ← → to preview {len(R.THEMES)} themes. Try GitHub Dark, Graphite, Slate, Monochrome or Paper. "
             "Light themes always paint their background. Use a 256-color terminal for full color.",
    "theme_bg": "Paint the theme's own background color. Set to False to keep your terminal background "
                "(and transparency).",
    "graph_symbol": "braille: 2x4 dots per cell, the most detail. block: solid half-block bars. "
                    "tty: plain ASCII levels for fonts without these symbols.",
    "limits_refresh": "How often connected providers are asked for live plan limits, 5 to 300 s. New local usage "
                      "for a provider also triggers a re-read (at most every 5 s; Claude at most once a minute, its "
                      "endpoint rate-limits faster polling). Errors back off automatically.",
    "interval_ms": "System and process sampling interval, 50 to 10000 ms. Type digits then Enter, or use "
                   "the arrows. Lower values update faster and cost more CPU. Sensors (1 s), journals and "
                   "cloud polling run independently.",
    "ascii": "Replace all box drawing, meters and graphs with ASCII. Use when the terminal font cannot show "
             "Unicode symbols.",
    "auto_scale": "Fixed draws CPU and GPU on 0-100%. Auto zooms each to its recent peak (10/25/50/75/100%); "
                  "the scale is printed beside the plot.",
    "height_delta": "Rows added to or removed from the CPU panel. The final height is limited by the space "
                    "the other panels need.",
    "layout": "balanced: everything. processes / agents: one list gets the full right column. stacked: "
              "full-width rows. lists: tables only. telemetry: charts only. studio: charts left, tables right.",
    "split": "Width of the left column in side-by-side layouts. Panels keep a minimum width and reflow if "
             "they cannot fit.",
    "show": "Show or hide this panel. Hidden panels give their space to the rest of the layout; panels that "
            "cannot fit are hidden automatically.",
    "reset": "Restore the balanced preset, every panel, equal columns and automatic CPU height.",
    "metered_first": "Order of the Agents panel: local processes first, or metered sessions (token pace and "
                     "spend) first.",
    "session_order": "Sort metered sessions by most recent activity, five-minute token pace, or known spend "
                     "today.",
    "sort": "Rank processes by CPU or by resident memory. A process using several cores can exceed 100% CPU.",
}
MODE_LABEL = {"off": "off", "app": "app login", "token": "pasted token"}
REFRESH_STEPS = (5, 10, 15, 20, 30, 45, 60, 120, 300)


def fmt_dur(sec: float) -> str:
    """Time until a reset: 42m, 3h05m, 6d16h."""
    m = max(0, int(sec // 60))
    if m < 60:
        return f"{m}m"
    if m < 1440:
        return f"{m // 60}h{m % 60:02d}m"
    return f"{m // 1440}d{m % 1440 // 60}h"


# agenthealth statuses, most urgent first; "steady" and "idle" are not flagged.
HEALTH_RANK = {"blocked": 0, "looping": 1, "context break": 2, "degrading": 3, "idle": 5, "steady": 6}
HEALTH_MAX = 8  # overview rows for session health before the rest fold into a summary line
SENSOR_SEC = 1.0  # one SMC + IOKit sample costs ~5 ms
INTERVAL_MIN = 50
HELP = [
    ("Keys", ""),
    ("m   o   < >", "menu · options · change refresh by 100 ms"),
    ("5   f", "fan RPM history, temperatures and sensor access"),
    ("p", "switch between local processes and metered sessions first"),
    ("1 2 3 4", "overview · processes · agents · usage by provider/model"),
    ("↑ ↓  j k", "move selection (PgUp/PgDn, g/G jump)"),
    ("Tab", "overview: switch selection between processes and agents"),
    ("l", "cycle layouts; Studio puts system charts beside the lists"),
    ("[ ]   { }   0", "adjust left width, CPU height, reset layout"),
    ("- +", "faster/slower sampling (50 ms steps below 0.5 s, down to 50 ms)"),
    ("r", "refresh now: sample, re-read usage logs and connected plan limits"),
    ("a", "switch between Unicode and plain ASCII"),
    ("s", "sort processes by CPU or resident memory"),
    ("/  Esc", "filter names, tools, models and IDs · clear filter"),
    ("?  q", "this help · quit"),
    ("Readings", ""),
    ("CPU%", "process: share of one core (can exceed 100%); host: busy % of all cores"),
    ("tree%", "agent CPU including descendant tools; self% is the agent process alone"),
    ("Mem", "used = total − available; app/wired/comp/cache as Activity Monitor; RSS per process"),
    ("Swap in/out", "swap traffic only; file pageins and compressor rates are listed separately"),
    ("Net", "active en* interfaces only (tunnels excluded to avoid double counting)"),
    ("Fan/GPU/°C", "read-only Apple SMC and IOAccelerator; — means unavailable"),
    ("tok/min", "5-minute average from local journals; fresh excludes cache reads"),
    ("$/hr", "known 5-min cost × 12; token value from your price table, not invoices"),
    ("partial", "some tokens have no price; unpriced tokens never count as $0"),
    ("Cloud", ""),
    ("AITOP_CURSOR_API_KEY", "Cursor Cloud Agents list (read-only)"),
    ("AITOP_GITHUB_TOKEN", "Copilot agent tasks, needs Agent tasks: read"),
    ("--offline", "never contact cloud providers"),
]


class SensorThread:
    def __init__(self):
        self.sensors = MacSensors()
        self.health = ()
        try:
            from agenthealth.live import Live
        except ModuleNotFoundError as e:
            if e.name != "agenthealth":
                raise
            self.classifier = None
        else:
            self.classifier = Live()
        self.latest: SensorSnapshot | None = None
        self.history: deque[SensorSnapshot] = deque(maxlen=300)  # five minutes at SENSOR_SEC
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name="sensors", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _run(self) -> None:
        try:
            while not self.stop.is_set():
                sample = self.sensors.sample()
                self.history.append(sample)
                self.latest = sample
                if self.classifier is not None:
                    self.health = self.classifier.poll(sample)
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
    layout: str = "balanced"
    split: int = 50
    height_delta: int = 0
    ascii: bool = False
    interval_ms: int = 1000
    theme: str = "Default"
    metered_first: bool = False
    session_order: str = "Recent"
    menu: str = ""
    menu_row: int = 0
    interval_entry: str = ""
    auto_scale: bool = False
    hits: list = field(default_factory=list)
    fan_index: int = 0
    inspecting: bool = False
    health_key: tuple | None = None
    health_step: int = 0
    health_offset: int = 0
    theme_bg: bool = False
    graph_symbol: str = "braille"
    hidden: set = field(default_factory=set)  # panels switched off in Options › layout
    opt_cat: str = "general"
    opt_off: int = 0
    limits_refresh: int = 15
    accounts: dict = field(default_factory=dict)  # provider -> "app" | "token"; absent = off
    providers: list = field(default_factory=list)  # [(name, label, can reuse app login)] from the Monitor
    prompt: str = ""  # provider whose token is being pasted
    prompt_buf: str = ""
    notice: str = ""
    poll_request: str = ""  # provider name, or "*" for every connected provider
    expanded: set = field(default_factory=set)  # Agents groups unfolded with Enter: "agents", "sessions"
    refresh_now: bool = False


class Monitor:
    """Owns producers; `frame()` gathers the latest immutable snapshots."""

    def __init__(self, offline: bool = False, tokenwatch=None):
        self.sampler = SystemSampler()
        self.detector = AgentDetector()
        self.sensors = SensorThread()
        self.usage = UsageService(tokenwatch)
        self.cloud = CloudMonitor(offline=offline)
        providers = [cls() for cls in LM.BUILTIN] + LM.custom_providers(config.path()) if sys.platform == "darwin" else []
        self.limits = LM.LimitsService(providers=providers)
        self.limits_applied = None
        self.bucket_seen: dict[str, int] = {}
        self.offline = offline
        self.brand = cpu_brand().replace("Apple ", "")
        self.model = sysctl("hw.model")
        # Apple Silicon core clusters (e.g. "Super"/"Efficiency"); absent on other Macs.
        self.clusters = [(sysctl(f"hw.perflevel{i}.name"), sysctl(f"hw.perflevel{i}.logicalcpu")) for i in (0, 1)]
        self.clusters = [(n, int(c)) for n, c in self.clusters if c.isdigit()]
        self.host = sanitize(socket.gethostname().split(".")[0])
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
        if not self.offline:
            self.limits.start()

    def apply_accounts(self, st: "State") -> None:
        """Push Options › accounts to the limits poller when it changed; serve one "refresh now" request."""
        want = (tuple(sorted(st.accounts.items())), st.limits_refresh)
        if want != self.limits_applied:
            self.limits.configure(dict(st.accounts), st.limits_refresh)
            self.limits_applied = want
        if st.poll_request:
            names = list(st.accounts) if st.poll_request == "*" else [st.poll_request]
            for name in names:
                self.limits.poll_now(name)
            st.poll_request = ""

    def close(self) -> None:
        self.limits.close()
        self.cloud.stop.set()
        self.usage.stop.set()
        self.sensors.stop.set()
        self.cloud.close()
        self.usage.close()
        self.sensors.close()

    def tick(self, *, force_processes: bool = False) -> None:
        sens = self.sensors.latest
        self.sampler.push_gpu(sens.gpu if sens else None)
        snap = self.sampler.sample(force_processes=force_processes)
        fan = None
        if sens and sens.fans.status == "ok":
            fan = max((r for r in sens.fans.rpms if r is not None), default=None)
        self.fan_hist.push(fan)
        self.cpu_temp_hist.push(sens.temps.cpu_avg if sens else None)
        self.power_hist.push(sens.power if sens else None)
        if self.sys is None or snap.proc_sampled_at != self.sys.proc_sampled_at:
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
        for bucket, burn in (self.usage.snapshot.buckets or {}).items():  # new local usage: limits moved
            seen = burn.today.tokens
            if seen > self.bucket_seen.get(bucket, seen):
                self.limits.nudge(bucket)
            self.bucket_seen[bucket] = seen


# ====================================================================== drawing helpers


def _username(uid: int | None, cache: dict = {}) -> str:  # noqa: B006 - process-lifetime cache
    if uid is None:
        return "—"
    if os.name != "posix":
        return str(uid)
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


def _log_scale(values, peak: float) -> list:
    """Shared log scale per pair; keep background traffic low and leave missing samples blank."""
    span = math.log1p(max(16384, peak) / 4096)
    return [None if v is None else math.log1p(v / 4096) / span for v in values]


def _short_window(label: str) -> str:
    short = label.split(" (")[0].replace("-hour", "h").replace("-day", "d")
    short = short.replace("seven day", "7d").replace("five hour", "5h")
    short = short.replace("cycle ", "").replace("month ", "").replace("extra usage", "extra")
    return short.replace("premium interactions", "premium")[:9]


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
        self.live = mon.limits.snapshot()
        self.height = cv.h - 2  # toolbar and command strip
        # Host histories share a fixed-size ring, padded with unknowns at startup.
        # Use a common time origin so CPU, GPU and I/O stay aligned.
        self.start = next((i for i, v in enumerate(self.sys.history["cpu"]) if v is not None), 0) if self.sys else 0

    # ---------------------------------------------------------------- layout
    def draw(self) -> None:
        cv, w, h = self.cv, self.cv.w, self.cv.h
        self.s.hits.clear()
        if w < 40 or h < 10:
            msg = ["Terminal too small", f"{w}×{h} — need 40×10", "resize · q quits"]
            for i, line in enumerate(msg):
                cv.put(h // 2 - 1 + i, max(0, (w - cells(line)) // 2), line, R.AMBER if i == 0 else R.MAIN, i == 0)
            return
        st = self.s
        small = w < 80 or h < 24
        if st.view == "overview":
            if small:
                st.focus = "summary"
                self.small_summary()
            else:
                if st.focus == "summary":
                    st.focus = "procs"
                self.overview()
        elif st.view == "processes":
            self.view_procs()
        elif st.view == "agents":
            if st.inspecting:
                classifier = getattr(self.m.sensors, "classifier", None)
                if classifier is None:
                    box(cv, 1, 0, w, self.height, "Session health", right="H back")
                    cv.put(3, 2, clip("Install the optional agenthealth package to inspect sessions.", w - 4), R.DIM)
                else:
                    inspector(cv, st, classifier.reports)
            else:
                self.view_agents()
        elif st.view == "fans":
            self.fans_view()
        elif small:
            self.usage_table(1, 0, w, self.height)
        else:
            self.view_usage()
        self.toolbar()
        self.commands()
        if st.menu or st.help:
            st.hits.clear()
            for row in cv.st:
                for i in range(len(row)):
                    row[i] = (R.BORDER, False, -1)
            if st.help:
                self.help_overlay()
            elif st.menu == "main":
                self.main_menu()
            else:
                self.settings()

    def logo(self, y: int) -> None:
        cv = self.cv
        x = (cv.w - cells(LOGO[0])) // 2
        for r, line in enumerate(LOGO):
            for i, ch in enumerate(line):
                if ch != " ":
                    cv.put(y + r, x + i, ch, R.grad("temp", 0.55 + 0.45 * i / len(line)), True)

    def button(self, y, x, label, action, color=None, selected=False):
        bg = R.SELECT_BG if selected else -1
        width = self.cv.put(y, x, label, R.CYAN if color is None else color, True, bg=bg)
        self.s.hits.append((y, x, x + width, action))
        return x + width

    def toolbar(self):
        cv, st = self.cv, self.s
        x = self.button(0, 0, " m Menu ", "m", R.TITLE, True)
        if cv.w >= 66:
            x = self.button(0, x + 1, f" l {st.layout} " if st.view == "overview" else " 1 Overview ",
                            "l" if st.view == "overview" else "1")
        fans = self.sens.fans if self.sens else None
        rpm = max((r for r in fans.rpms if r is not None), default=None) if fans else None
        fan = f" {rpm:.0f} rpm" if rpm is not None and cv.w >= 82 else ""
        x = self.button(0, x + 1, f" f Fans{fan} ", "f", R.AMBER if fans and fans.status == "unavailable" else R.GREEN)
        right = cv.w - 16
        self.button(0, right, " - ", "<", R.HOTKEY)
        self.button(0, right + 3, f"{st.interval_ms}ms".center(10), "o", R.TITLE)
        self.button(0, right + 13, " + ", ">", R.HOTKEY)
        if right - x >= 10:
            cv.put(0, right - 9, "refresh", R.DIM)
        clock = time.strftime("%H:%M:%S", time.localtime(self.now))
        if x + 1 < cv.w // 2 - 4 and cv.w // 2 + 4 < right - 9:
            cv.put(0, cv.w // 2 - 4, clock, R.TITLE, True)
        if cv.w >= 112:
            cv.put(0, right - 20, "aitop", R.CYAN, True)

    def main_menu(self):
        """btop-style: gradient logo, then large centered choices."""
        cv, st = self.cv, self.s
        items = len(MENU_ACTIONS)
        block = 3 + items * 2 + 2
        y = max(0, (cv.h - block) // 2)
        cw = cells(LOGO[0]) + 8
        for row in range(max(0, y - 1), min(cv.h - 1, y + block + 1)):  # solid backdrop under the menu
            cv.put(row, (cv.w - cw) // 2, " " * cw)
        self.logo(y)
        w = 30
        x = (cv.w - w) // 2
        for i, (name, key) in enumerate(MENU_ACTIONS):
            row = y + 4 + i * 2
            selected = i == st.menu_row
            label = f"{name}".center(w - 6)
            if selected:
                cv.put(row, x, " " * w, R.TITLE, bg=R.SELECT_BG)
                cv.put(row, x + 1, "▶", R.HOTKEY, True, bg=R.SELECT_BG)
            self.button(row, x + 3, label, ("action", key), R.TITLE if selected else R.DIM, selected)
            cv.put(row, x + w - 3, key, R.HOTKEY if selected else R.FAINT, True, bg=R.SELECT_BG if selected else -1)
        cv.put(y + 4 + items * 2, (cv.w - 26) // 2, "↑↓ select · Enter · Esc back", R.DIM)

    def settings(self) -> None:
        """btop-style options: category tabs, two-line entries (name / ← value →), help pane."""
        cv, st = self.cv, self.s
        w = min(92, cv.w - 2)
        h = min(cv.h - 7, 30) if cv.h >= 24 else cv.h - 2
        x = (cv.w - w) // 2
        y = max(0, (cv.h - h) // 2 + (1 if cv.h - h >= 6 else 0))
        if y >= 3:
            self.logo(y - 3)
        for row in range(y, y + h):
            cv.put(row, x, " " * w)
        box(cv, y, x, w, h, "Options", color=R.CYAN)
        self.button(y, x + w - 10, " Esc × ", "esc", R.HOTKEY)
        col = x + 2
        for n, cat in enumerate(OPTIONS, 1):
            active = cat == st.opt_cat
            label = f"[{n}{cat}]" if active else f" {n}{cat} "
            col = self.button(y + 1, col, label, ("tab", cat), R.TITLE if active else R.DIM, active) + 2
        cv.put(y + 2, x + 1, "─" * (w - 2), R.BORDER)
        items = option_items(st)
        st.menu_row = max(0, min(st.menu_row, len(items) - 1))
        lw = 32 if w >= 70 else w - 2
        visible = max(1, (h - 5) // 2)
        if st.menu_row < st.opt_off:
            st.opt_off = st.menu_row
        elif st.menu_row >= st.opt_off + visible:
            st.opt_off = st.menu_row - visible + 1
        st.opt_off = max(0, min(st.opt_off, max(0, len(items) - visible)))
        for i, (key, label) in enumerate(items[st.opt_off: st.opt_off + visible], st.opt_off):
            row = y + 3 + (i - st.opt_off) * 2
            selected = i == st.menu_row
            value = self.option_value(key)
            bg = R.SELECT_BG if selected else -1
            if selected:
                cv.put(row, x + 1, " " * lw, R.TITLE, bg=bg)
                cv.put(row + 1, x + 1, " " * lw, R.TITLE, bg=bg)
            self.button(row, x + 1 + (lw - cells(label)) // 2, label, ("row", i), R.TITLE if selected else R.MAIN, selected)
            vx = x + 1 + (lw - cells(value)) // 2
            cv.put(row + 1, vx, value, R.CYAN if selected else R.DIM, selected, bg=bg)
            self.s.hits.append((row + 1, vx, vx + cells(value), ("row", i)))
            if selected:
                self.button(row + 1, x + 2, " ← ", ("change", i, -1), R.HOTKEY, True)
                self.button(row + 1, x + lw - 3, " → ", ("change", i, 1), R.HOTKEY, True)
        if st.opt_off:
            cv.put(y + 3, x + lw - 1, "↑", R.DIM)
        if st.opt_off + visible < len(items):
            cv.put(y + h - 3, x + lw - 1, "↓", R.DIM)
        key = items[st.menu_row][0]
        if lw < w - 2:
            for row in range(y + 3, y + h - 1):
                cv.put(row, x + lw + 1, "│", R.BORDER)
            px, pw = x + lw + 3, w - lw - 5
            cv.put(y + 3, px, items[st.menu_row][1], R.CYAN, True)
            text = self.account_help(key[5:]) if key.startswith("acct:") else OPTION_HELP[key.split(":")[0]]
            hy = y + 5
            for para in text.split("\n"):
                for line in textwrap.wrap(para, pw) or [""]:
                    if hy < y + h - 2:
                        cv.put(hy, px, line, R.MAIN)
                    hy += 1
            if key == "theme":  # live preview of the theme's ramps
                for i, g in enumerate(("cpu", "mem", "down", "tok", "temp")):
                    meter(cv, y + h - 8 + i, px, pw, 1, g)
            elif key == "interval_ms":
                cv.put(y + h - 4, px, f"≈ {1000 / st.interval_ms:.1f} samples per second", R.GREEN)
        hint = ("Enter paste token  ←→ source  d forget  r refresh  Esc close" if key.startswith("acct:")
                else f"Tab/1-{len(OPTIONS)} category  ↑↓ select  ←→ change  Esc close")
        tag(cv, y + h - 1, x + 2, clip(hint, w - 4), fg=R.DIM)
        if st.notice:
            tag(cv, y + h - 1, x + w - 4 - cells(st.notice), st.notice, fg=R.GREEN, bold=True)
        if st.prompt:
            self.token_prompt(x, y, w, h)

    def account_help(self, name: str) -> str:
        p = next((p for p in self.m.limits.providers if p.name == name), None)
        if p is None:
            return ""
        rd = self.live.get(name)
        lines = [f"Live plan limits from {p.endpoint}"]
        if self.m.offline:
            lines.append("Disabled: aitop was started with --offline.")
        if p.app_hint:
            lines.append(f"app login: reuses your {p.app_hint}; read-only, never refreshed or rewritten.")
        lines.append(f"pasted token: {p.token_hint}. Stored in the macOS Keychain (service \"aitop\").")
        if rd and rd.status == "live":
            lines.append(f"Status: live, {fmt_age(self.now - rd.fetched_at)} ago"
                         + (f" · plan {rd.plan}" if rd.plan else "") + f" · {len(rd.windows)} windows")
        elif rd and rd.status in ("error", "stale"):
            lines.append(f"Status: {rd.status} · {rd.error}")
        elif rd and rd.status == "connecting":
            lines.append("Status: connecting…")
        return "\n".join(lines)

    def token_prompt(self, x: int, y: int, w: int, h: int) -> None:
        cv, st = self.cv, self.s
        p = next((p for p in self.m.limits.providers if p.name == st.prompt), None)
        pw = min(w - 6, 70)
        px, py = x + (w - pw) // 2, y + h // 2 - 3
        for row in range(py, py + 7):
            cv.put(row, px, " " * pw)
        box(cv, py, px, pw, 7, f"{p.label if p else st.prompt} token", color=R.AMBER)
        cv.put(py + 1, px + 2, clip(p.token_hint if p else "", pw - 4), R.DIM)
        n = len(st.prompt_buf)
        masked = ("•" * min(n, pw - 18)) + (f"  {n} chars" if n else "")
        cv.put(py + 3, px + 2, "> ", R.HOTKEY, True)
        cv.put(py + 3, px + 4, clip(masked, pw - 6) + "_", R.MAIN)
        cv.put(py + 5, px + 2, clip("paste, then Enter saves to Keychain · Esc cancels", pw - 4), R.DIM)

    def option_value(self, key: str) -> str:
        st = self.s
        if key.startswith("show:"):
            return "False" if key[5:] in st.hidden else "True"
        if key == "limits_refresh":
            return f"{st.limits_refresh} s"
        if key.startswith("acct:"):
            mode = st.accounts.get(key[5:], "off")
            rd = self.live.get(key[5:])
            if mode == "off" or rd is None:
                return MODE_LABEL[mode]
            state = {"live": f"live {fmt_age(self.now - rd.fetched_at)}" if rd.fetched_at else "live",
                     "stale": "stale", "error": "error", "connecting": "connecting…"}.get(rd.status, rd.status)
            return f"{MODE_LABEL[mode]} · {state}"
        if key == "interval_ms":
            return f"{st.interval_entry}_" if st.interval_entry else str(st.interval_ms)
        if key == "auto_scale":
            return "Auto" if st.auto_scale else "Fixed"
        if key == "height_delta":
            return f"{st.height_delta:+d} rows"
        if key == "split":
            return f"{st.split}%"
        if key == "metered_first":
            return "Metered sessions" if st.metered_first else "Local processes"
        if key == "sort":
            return "CPU" if st.sort == "cpu" else "Memory"
        if key == "reset":
            return "Enter"
        value = getattr(st, key)
        return str(value)

    def commands(self) -> None:
        cv, st = self.cv, self.s
        y = cv.h - 1
        if st.editing or st.filter:
            text = f" / {st.filter}{'_' if st.editing else ''}"
            cv.put(y, 0, clip(text, cv.w - 12), R.AMBER, True)
            cv.put(y, cv.w - 11, "Esc", R.HOTKEY, True)
            cv.put(y, cv.w - 7, "clear", R.MAIN)
            return
        overview = st.view == "overview" and st.focus != "summary"
        label = st.layout if overview else st.view
        x = cv.put(y, 0, f" {label} ", R.CYAN, True)
        keys = [("m", "menu"), ("o", "options")]
        if st.view == "agents":
            keys.insert(0, ("H", "back" if st.inspecting else "health"))
        sel = st.sel.get("agents")
        if (st.focus == "agents" or st.view == "agents") and isinstance(sel, tuple) and sel[0] == "fold":
            keys.insert(0, ("⏎", "collapse" if sel[1] in st.expanded else "expand"))
        if overview:
            keys.append(("l", "preset"))
            if st.layout not in ("stacked", "telemetry"):
                keys.append(("[]", "width"))
            keys.append(("{}", "height"))
            if st.layout != "telemetry":
                keys.append(("Tab", "focus"))
        if st.view == "agents" or (overview and st.layout != "telemetry"):
            keys.append(("p", "pace"))
        keys.append(("1-5", "views"))
        keys.append(("r", "refresh"))
        if st.view != "fans":
            keys += [("↑↓", "select"), ("/", "filter")]
        else:
            keys += [("↑↓", "fan"), ("1", "overview")]
        if overview or st.view == "processes":
            keys.append(("s", "sort"))
        keys.append(("a", "symbols"))
        if overview:
            keys.append(("0", "reset"))
        end = cv.w - 16
        for key, desc in keys:
            if x + len(key) + len(desc) + 3 > end:
                break
            x += cv.put(y, x, f" {key} ", R.HOTKEY, True)
            x += cv.put(y, x, desc + " ", R.MAIN)
        cv.put(y, end + 1, "?", R.HOTKEY, True)
        cv.put(y, end + 3, "help", R.MAIN)
        cv.put(y, end + 9, "q", R.HOTKEY, True)
        cv.put(y, end + 11, "quit", R.MAIN)

    def overview(self) -> None:
        """Panels come from the declarative preset (layout.py); hidden or cramped panels reflow."""
        w, h, st = self.cv.w, self.height, self.s
        full = w >= 104 and h >= 28
        cpu_h = (min(24, max(8, h // 3)) if full else 7) if st.layout != "lists" else 7
        cpu_h = max(6, cpu_h + st.height_delta)
        draw = {
            "cpu": lambda bx, by, bw, bh: self.cpu_box(by, bx, bw, bh, compact=bh <= 8 or bw < 104),
            "mem": lambda bx, by, bw, bh: self.mem_box(by, bx, bw, bh),
            "net": lambda bx, by, bw, bh: self.net_box(by, bx, bw, bh),
            "burn": lambda bx, by, bw, bh: self.burn_box(by, bx, bw, bh, compact=bh < 8),
            "proc": lambda bx, by, bw, bh: self.procs_box(by, bx, bw, bh),
            "agents": lambda bx, by, bw, bh: self.agents_box(by, bx, bw, bh),
            "fans": lambda bx, by, bw, bh: self.fans_box(by, bx, bw, bh),
            "limits": lambda bx, by, bw, bh: self.limits_panel(by, bx, bw, bh),
            "health": lambda bx, by, bw, bh: self.health_box(by, bx, bw, bh),
        }
        groups = self._limit_groups()
        fit = {"health": 2 + max(1, min(HEALTH_MAX, len(getattr(self.m.sensors, "health", ())))),
               "limits": 3 + sum(1 + len(rows) for *_, rows, _ in groups) + max(0, len(groups) - 1)}
        placed = L.plan(st.layout, w, h, st.hidden, st.split, cpu_h, fit)
        shown = {b for b, *_ in placed}
        lists = [f for b, f in (("proc", "procs"), ("agents", "agents")) if b in shown]  # panel → focus name
        if lists and st.focus not in lists:
            st.focus = lists[0]
        for box_name, bx, by, bw, bh in placed:
            draw[box_name](bx, by + 1, bw, bh)
            if box_name == "burn" and "limits" not in shown and "limits" not in st.hidden:
                # On small screens keep the first provider's main quotas in the burn panel's bottom rule.
                for name, head, color, rows, _ in self._limit_groups():
                    if not rows:
                        continue
                    label = self._provider_label(name)
                    if head.startswith("stale"):
                        label += " stale"
                    parts = [f"{_short_window(lab)} {fmt_pct(pct)}" for lab, pct, *_ in rows[:2]]
                    text = f"{label}  {'  '.join(parts)}"
                    if cells(text) <= bw - 4:
                        tag(self.cv, by + bh, bx + 1, text, fg=color)
                    break
        if not placed:
            self.cv.put(h // 2, 2, "All panels are hidden · o → layout to show them", R.AMBER)

    def view_procs(self) -> None:
        w, h = self.cv.w, self.height
        head = 8 if h >= 23 and w >= 80 else 0
        if head:
            self.cpu_box(1, 0, w, head, compact=True)
        self.procs_box(head + 1, 0, w, h - head)

    def view_agents(self) -> None:
        w, h = self.cv.w, self.height
        rows = getattr(self.m.sensors, "health", ())
        count = min(len(rows), max(0, h - 12))
        if count:
            h -= count + 2
            self.health_box(h + 1, 0, w, count + 2)
        if w >= 100:
            lw = int(w * 0.56)
            self.agents_box(1, 0, lw, h)
            self.detail_box(1, lw, w - lw, h)
        else:
            self.agents_box(1, 0, w, h)

    def health_box(self, y: int, x: int, w: int, h: int) -> None:
        """agenthealth records, most urgent first. Built for many sessions: the header counts every status and,
        when rows run out, the calmest sessions fold into one summary line instead of being cut off silently."""
        cv = self.cv
        rows = sorted(getattr(self.m.sensors, "health", ()),
                      key=lambda r: (HEALTH_RANK.get(r.status, 4), r.provider, r.project))
        counts: dict[str, int] = {}
        for r in rows:
            counts[r.status] = counts.get(r.status, 0) + 1
        flagged = sum(n for s, n in counts.items() if HEALTH_RANK.get(s, 4) < 5)
        order = sorted(counts, key=lambda s: HEALTH_RANK.get(s, 4))
        summary = " · ".join(f"{counts[s]} {s}" for s in order) or "0 sessions"
        right = f"{summary} · H inspect"
        if cells(right) > w - 23:
            right = f"{flagged} flagged · {len(rows)} total" if flagged else f"{len(rows)} sessions"
            if cells(right) > w - 23:
                right = "H" if w < 32 else "H inspect"
        box(cv, y, x, w, h, "Session health", right=right, title_color=R.AMBER if flagged else R.GREEN)
        if not rows:
            cv.put(y + 1, x + 2, "No requests in 5 min", R.DIM)
            return
        room = h - 2
        shown = rows if len(rows) <= room else rows[: max(0, room - 1)]
        pw = min(24, w // 5, w - 26)
        for yy, row in enumerate(shown, y + 1):
            rank = HEALTH_RANK.get(row.status, 4)
            color = R.RED if rank == 0 else R.AMBER if rank < 5 else R.DIM if row.status == "idle" else R.GREEN
            cv.put(yy, x + 2, clip(row.provider, 6), R.PROVIDERS.get(row.provider, R.MAIN), True)
            xx = x + 9
            if pw >= 5:
                cv.put(yy, xx, clip(sanitize(row.project), pw), R.MAIN)
                xx += pw + 2
            cv.put(yy, xx, clip(row.status, 13), color, rank < 5)
            if xx + 15 <= x + w - 7:
                cv.put(yy, xx + 15, clip(sanitize(row.cause), x + w - 2 - xx - 15), R.DIM)
        rest = rows[len(shown):]
        if rest:
            left: dict[str, int] = {}
            for r in rest:
                left[r.status] = left.get(r.status, 0) + 1
            txt = f"+{len(rest)} more · " + " · ".join(f"{n} {s}" for s, n in left.items()) + " · H inspect"
            cv.put(y + 1 + len(shown), x + 2, clip(txt, w - 4), R.DIM)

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
            cache = 1 - s.m5.fresh / s.m5.tokens if s.m5.tokens else None
            if h >= 19:
                chart_h = min(10, h - 15)
                self.token_graph(y + 1, ix, iw, chart_h, s.history)
                y, h = y + chart_h, h - chart_h
            info = [("session", f"{s.source} · {s.key} · {s.bucket}"), ("last model", sanitize(s.model)),
                    ("last usage", fmt_age(self.now - s.last) + " ago"),
                    ("5m pace", f"{fmt_tok(s.m5.tokens / 5)} tok/min · {self._rate(s.m5)}/hr"),
                    ("fresh/min", fmt_tok(s.m5.fresh / 5)),
                    ("cache reads", f"{cache:.0%} of 5m tokens" if cache is not None else "—"),
                    ("last hour", f"{fmt_tok(s.h1.tokens)} tokens · {self._usd(s.h1)}"),
                    ("today", f"{fmt_tok(s.today.tokens)} tokens · {self._usd(s.today)} · {s.today.events} events"),
                    ("1h reported", fmt_usd(s.h1.reported_usd) if s.h1.reported_usd else "—"),
                    ("1h events", str(s.h1.events)),
                    ("unpriced", f"{s.h1.unpriced_share:.1%} of 1h tokens"),
                    ("note", "Token value, not invoices or PID spend.")]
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

    def fans_view(self) -> None:
        cv, w, h = self.cv, self.cv.w, self.height
        samples = tuple(self.m.sensors.history)
        head = 7 if h >= 11 else h
        box(cv, 1, 0, w, head, "Fans & thermals", "5", right="Read only", color=R.CYAN)
        if not samples:
            cv.put(2, 2, "Waiting for Apple SMC…", R.AMBER)
            return
        latest = samples[-1]
        fans = latest.fans
        age = fmt_age(time.monotonic() - latest.t)
        status = {"ok": "connected", "no fans": "no fans", "unavailable": "unavailable"}[fans.status]
        cv.put(2, 2, f"Apple SMC · {status} · {age} ago", R.GREEN if fans.status == "ok" else R.AMBER, maxw=w - 4)
        if w >= 78:
            label = f"Sensor interval: {SENSOR_SEC:g} s"
            cv.put(2, w - 4 - cells(label), label, R.DIM)
        if fans.status != "ok":
            cv.put(3, 2, clip(fans.reason or "No fans reported by this Mac", w - 4), R.AMBER)
        self.s.fan_index = max(0, min(self.s.fan_index, len(fans.rpms) - 1))
        idx = self.s.fan_index
        if fans.status == "ok":
            start = max(0, idx - 1)
            if len(fans.rpms) == 1:
                cv.put(4, 2, "F0Ac · actual speed · read only", R.DIM)
            for i, rpm in enumerate(fans.rpms[start:start + 2], start):
                row = 3 + i - start
                txt = "unavailable" if rpm is None else "stopped" if rpm == 0 else f"{rpm:.0f} rpm"
                self.button(row, 2, f" Fan {i + 1}   {txt:<12}", ("fan", i), R.CYAN, i == idx)
                vals = [s.fans.rpms[i] if i < len(s.fans.rpms) else None for s in samples]
                peak = max((v for v in vals if v is not None), default=None)
                if peak is not None:
                    spark(cv, row, 23, w - 38, vals, max(1, peak), "cpu")
                    cv.put(row, w - 14, f"peak {peak:.0f}", R.DIM)
        temps = latest.temps
        cv.put(5, 2, clip(f"CPU {_fmt_temp(temps.cpu_avg)}  hot {_fmt_temp(temps.cpu_max)}  GPU {_fmt_temp(temps.gpu_avg)}", w - 4))
        watts = f"{latest.power:.1f} W" if latest.power is not None else "—"
        cv.put(6, 2, clip(f"System {watts}  ·  Fan control: macOS", w - 4), R.DIM)
        remaining = h - head
        if remaining < 4:
            return
        # Each point is one actual hardware read, not a repeated UI sample.
        charts = []
        if fans.rpms:
            charts.append((f"Fan {idx + 1}", "rpm", "cpu",
                           [s.fans.rpms[idx] if idx < len(s.fans.rpms) else None for s in samples]))
        charts.append(("CPU die", "°C", "temp", [s.temps.cpu_avg for s in samples]))
        charts.append(("GPU die", "°C", "gpu", [s.temps.gpu_avg for s in samples]))
        charts.append(("System power", "W", "disk", [s.power for s in samples]))
        cols = 2 if w >= 96 else 1
        charts = charts[:max(1, remaining // 5) * cols]
        rows = (len(charts) + cols - 1) // cols
        times = [s.t for s in samples]
        for i, (name, unit, gradient, values) in enumerate(charts):
            r, c = divmod(i, cols)
            y = head + 1 + r * remaining // rows
            height = (r + 1) * remaining // rows - r * remaining // rows
            x = c * (w // cols)
            width = w - x if c == cols - 1 or i == len(charts) - 1 else w // cols
            gutter = 7 if height >= 7 else 0
            plot = width - 2 - gutter
            values = values[-2 * plot:]
            valid = [v for v in values if v is not None]
            reading = f"{values[-1]:.0f} {unit}" if values[-1] is not None else "unavailable"
            box(cv, y, x, width, height, name, right=reading, title_color=R.grad(gradient, .75))
            if not valid:
                cv.put(y + 1, x + 2, "No sensor readings", R.DIM)
                continue
            low, peak = min(valid), max(valid)
            stats = f"min {low:.0f}   avg {sum(valid)/len(valid):.0f}   max {peak:.0f}"
            if len(valid) > 1 and width >= 52:
                stats += f"   change {valid[-1] - valid[0]:+.0f}"
            cv.put(y + 1, x + 2, clip(stats, width - 4), R.DIM)
            # A bounded local range reveals small changes without magnifying
            # sensor noise. Keep an explicit zero reading on the baseline.
            floor, ceiling = 0, max(1, peak * 1.1)
            if gutter:
                pad = max(25 if unit == "rpm" else 2, (peak - low) * .12)
                floor, ceiling = max(0, int(low - pad)), int(peak + pad + .99)
                cv.put(y + 2, x + 1, f"{ceiling:5} ", R.DIM)
                cv.put(y + height - 2, x + 1, f"{floor:5} ", R.DIM)
                values = [None if v is None else v - floor for v in values]
            graph(cv, y + 2, x + 1 + gutter, plot, height - 3, values, ceiling - floor, gradient)
            R.time_axis(cv, y + height - 1, x + 1 + gutter, plot, len(values), times)

    def view_usage(self) -> None:
        w, h = self.cv.w, self.height
        bh = max(8, min(14, h // 2 - 2))
        if w >= 110:  # limits beside the burn graph
            lw = min(58, w // 3)
            self.burn_box(1, 0, w - lw, bh)
            self.limits_box(1, w - lw, lw, bh)
            self.usage_table(bh + 1, 0, w, h - bh)
        else:
            need = 9 + len(self.usage.limits) + len(self.usage.limit_notes)
            lh = min(need, max(0, h - bh - 8))
            self.burn_box(1, 0, w, bh)
            if lh >= 4:
                self.limits_box(bh + 1, 0, w, lh)
            self.usage_table(bh + 1 + (lh if lh >= 4 else 0), 0, w, h - bh - (lh if lh >= 4 else 0))

    def limits_box(self, y: int, x: int, w: int, h: int) -> None:
        """Current 5-hour block with projection, then each plan-limit window the providers last reported."""
        cv, u = self.cv, self.usage
        ix, iw, yy, end = x + 2, w - 4, y + 1, y + h - 1
        groups = self._limit_groups()
        # A local five-hour spend block is not a provider quota. Keep plan windows visible first.
        reserved = max(1, len(groups))
        if end - yy < reserved + 4:
            box(cv, y, x, w, h, "Plan limits", title_color=R.GREEN)
            self._draw_limits(yy, ix, iw, end, groups)
            return
        box(cv, y, x, w, h, "Pace & limits", title_color=R.GREEN)
        b = u.block
        if b is None:
            cv.put(yy, ix, "5h block  no usage in the last 5 hours", R.DIM)
            yy += 1
        else:
            span = f"{time.strftime('%H:%M', time.localtime(b.start))}–{time.strftime('%H:%M', time.localtime(b.end))}"
            left = fmt_dur(b.end - self.now)
            cv.put(yy, ix, "5h block", R.CYAN, True)
            cv.put(yy, ix + 9, span, R.MAIN)
            right = f"{left} left"
            cv.put(yy, ix + iw - cells(right), right, R.DIM)
            yy += 1
            done = min(1.0, max(0.0, (self.now - b.start) / (b.end - b.start)))
            if yy < end:
                meter(cv, yy, ix, iw, done, "tok")
                yy += 1
            proj = b.projected(self.now)
            if yy < end:
                now_txt = f"{fmt_tok(b.win.tokens)} tok  {self._usd(b.win)}"
                cv.put(yy, ix, now_txt, R.MAIN, True)
                if proj:
                    end_txt = f"end ≈ {fmt_tok(proj[0])}" + (f"  {fmt_usd(proj[1])}" if proj[1] is not None else "")
                    if cells(now_txt) + cells(end_txt) + 2 <= iw:
                        cv.put(yy, ix + iw - cells(end_txt), end_txt, R.AMBER)
                yy += 1
        yy = self._pace_rows(yy, ix, iw, end - reserved - 1)
        if yy < end:
            cv.put(yy, ix - 1, "─" * (iw + 2), R.FAINT)
            cv.put(yy, ix, " plan limits ", R.DIM)
            yy += 1
        self._draw_limits(yy, ix, iw, end, groups)

    def _limit_groups(self) -> list:
        """[(provider, head, head color, [(label, pct, resets_at, projected, detail)], notes)]: live readings for
        connected providers, else what the local logs and caches last recorded."""
        live, u = self.live, self.usage
        local: dict[str, list] = {}
        for r in u.limits:
            local.setdefault(r.provider, []).append((r.label, r.used_pct, r.resets_at, r.projected_pct, ""))
        local_notes = dict(u.limit_notes)
        names = [n for n, _, _ in self.s.providers] or list(live)
        names += [n for n in list(local) + list(local_notes) if n not in names]
        groups = []
        for name in names:
            rd = live.get(name)
            if rd and rd.status in ("live", "stale") and (rd.windows or rd.notes):
                age = fmt_age(self.now - rd.fetched_at) if rd.fetched_at else ""
                head = ("live " if rd.status == "live" else "stale ") + age + (f" · {rd.plan}" if rd.plan else "")
                if rd.status == "stale":
                    head += f" · {rd.error}"
                rows = [(w.label, w.used_pct, w.resets_at, w.projected(self.now), w.detail) for w in rd.windows]
                groups.append((name, head, R.GREEN if rd.status == "live" else R.AMBER, rows, rd.notes))
            elif rd and rd.status in ("error", "connecting"):
                head = "connecting…" if rd.status == "connecting" else rd.error
                if name in local and rd.status == "error":
                    head += " · showing local logs"
                groups.append((name, head, R.RED if rd.status == "error" else R.DIM, local.get(name, []), ()))
            elif name in local:
                groups.append((name, "local logs", R.DIM, local[name], ()))
            elif name in local_notes:
                groups.append((name, local_notes[name], R.DIM, [], ()))
        for name, _, _, rows, _ in groups:
            if name == "claude" and rows:
                if not any(row[0] == "5-hour" for row in rows):
                    rows.append(("5-hour", None, None, None, "not reported"))
                rows.sort(key=lambda row: 0 if row[0] == "5-hour" else 1 if row[0] == "7-day" else 2)
        # A provider without data should not displace one with a quota on a short screen.
        groups.sort(key=lambda group: not group[3])
        return groups

    def _draw_limits(self, yy: int, ix: int, iw: int, end: int, groups) -> int:
        need = sum(1 + len(rows) for _, _, _, rows, _ in groups)
        if not groups:
            if yy < end:
                cv = self.cv
                cv.put(yy, ix, clip("no limit data · o → accounts to connect providers", iw), R.DIM)
            return yy + 1
        if need > end - yy:  # one line per provider: windows inline
            return self._draw_limits_inline(groups, yy, ix, iw, end)
        cv = self.cv
        # Fixed columns: label │ bar │ used │ at reset │ resets in. The bar is capped so the numbers sit next
        # to it, and provider status lines up with the last column instead of the far panel edge.
        labels = [lab if cells(lab) <= 12 else _short_window(lab) for *_, rows, _ in groups for lab, *_ in rows]
        lab_w = min(12, max([cells(lab) for lab in labels] + [5]))
        num_w = 4 + 2 + 5 + 2 + 6  # "100%", "→106%", "5d10h"
        bar_w = min(30, iw - 2 - lab_w - 1 - 1 - num_w)
        if bar_w < 4:
            bar_w = 0
        width = min(iw, 2 + lab_w + 1 + (bar_w + 1 if bar_w else 0) + num_w)
        px = ix + 2 + lab_w + 1 + (bar_w + 1 if bar_w else 0)  # "used" column
        spare = end - yy - need
        if spare >= 1:  # column legend
            cv.put(yy, px, "used", R.DIM)
            cv.put(yy, px + 6, rjust("proj", 5), R.DIM)  # linear projection of % used at reset
            cv.put(yy, px + 13, rjust("resets", 6), R.DIM)
            yy, spare = yy + 1, spare - 1
        gap = spare >= len(groups) - 1
        for g, (name, head, color, rows, notes) in enumerate(groups):
            if yy >= end:
                break
            if g and gap:
                yy += 1
            label = self._provider_label(name)
            cv.put(yy, ix, label, R.PROVIDERS.get(name, R.TITLE), True)
            extra = " · ".join(notes)
            right = head + (f" · {extra}" if extra and cells(head) + cells(extra) + cells(label) + 3 <= width else "")
            right = clip(right, iw - cells(label) - 1)
            edge = ix + max(width, cells(label) + 1 + cells(right))
            cv.put(yy, min(ix + iw, edge) - cells(right), right, color)
            yy += 1
            for lab, pct, resets, proj, detail in rows:
                if yy >= end:
                    break
                if cells(lab) > lab_w:
                    lab = _short_window(lab)
                cv.put(yy, ix + 2, clip(lab, lab_w), R.MAIN)
                if pct is None:
                    cv.put(yy, ix + 3 + lab_w, clip(detail or "reset since last reading", iw - 3 - lab_w), R.DIM)
                    yy += 1
                    continue
                frac = min(1.0, pct / 100)
                if bar_w:
                    meter(cv, yy, ix + 3 + lab_w, bar_w, frac, "temp")
                cv.put(yy, px, f"{pct:3.0f}%", R.grad("temp", frac), True)
                if proj is not None:
                    cv.put(yy, px + 6, rjust(f"→{proj:.0f}%", 5), R.RED if proj >= 100 else R.DIM, proj >= 100)
                if resets:
                    cv.put(yy, px + 13, rjust(fmt_dur(resets - self.now), 6), R.DIM)
                elif detail and proj is None:
                    cv.put(yy, px + 6, clip(detail, ix + iw - px - 6), R.DIM)
                yy += 1
        return yy

    def _draw_limits_inline(self, groups, yy: int, ix: int, iw: int, end: int) -> int:
        cv = self.cv
        for name, head, color, rows, _ in groups:
            if yy >= end:
                break
            label = self._provider_label(name)[:8]
            cv.put(yy, ix, label, R.PROVIDERS.get(name, R.TITLE), True)
            xx = ix + min(9, iw - 16)
            if rows and head.startswith("stale"):
                cv.put(yy, ix + len(label), "!", R.AMBER, True)
            bars = iw >= 56
            pieces = [(_short_window(lab), pct) for lab, pct, *_ in rows]
            # Fit actual text, keeping the account-wide windows ahead of model-specific quotas.
            room, fit = ix + iw - xx, set()

            def priority(i):
                short, pct = pieces[i]
                if short in ("5h", "7d", "weekly"):
                    return 0, i
                return 1, -pct if pct is not None else 1

            for i in sorted(range(len(pieces)), key=priority):
                short, pct = pieces[i]
                need = cells(short) + 1 + len(fmt_pct(pct)) + (4 if bars and pct is not None else 0)
                if need <= room:
                    fit.add(i)
                    room -= need + 1
            for i, (short, pct) in enumerate(pieces):
                if i not in fit:
                    continue
                frac = min(1.0, (pct or 0) / 100)
                xx += cv.put(yy, xx, short + " ", R.DIM)
                if bars and pct is not None:
                    meter(cv, yy, xx, 4, frac, "temp")
                    xx += 4
                xx += cv.put(yy, xx, fmt_pct(pct), R.grad("temp", frac) if pct is not None else R.DIM, True) + 1
            if not fit or color == R.RED:  # no numbers, or a failed live read: say why
                cv.put(yy, xx, clip(head.split(" · ")[0], ix + iw - xx), color)
            elif head.startswith("local") and xx + 5 <= ix + iw:
                cv.put(yy, xx, "local", R.DIM)
            yy += 1
        return yy

    def _provider_label(self, name: str) -> str:
        return next((label for n, label, _ in self.s.providers if n == name), name).split(" ")[-1].lower() \
            if not name.startswith("custom:") else name[7:]

    def limits_panel(self, y: int, x: int, w: int, h: int) -> None:
        """Overview panel: every provider's plan windows, live when connected (Options › accounts)."""
        live = sum(1 for r in self.live.values() if r.status == "live")
        right = f"{live} live" if live else "local · o → accounts"
        box(self.cv, y, x, w, h, "Limits", right=right, title_color=R.GREEN)
        self._draw_limits(y + 1, x + 2, w - 4, y + h - 1, self._limit_groups())

    def _pace_rows(self, yy: int, ix: int, iw: int, end: int) -> int:
        """Daily pace from the 30-day history scan: averages, month-to-date with a linear projection, and a
        per-day spend spark ending today."""
        cv, u = self.cv, self.usage
        if u.total is None or yy >= end:
            return yy
        if not u.daily:
            cv.put(yy, ix, "pace     scanning 30-day history…", R.DIM)
            return yy + 1
        local = datetime.fromtimestamp(self.now).astimezone()
        today = local.date()
        days = dict(u.daily)
        priced = any(w.any_priced for w in days.values()) or u.total.today.any_priced
        value = (lambda w: w.known_usd) if priced else (lambda w: w.tokens)
        show = fmt_usd if priced else fmt_tok

        def avg(n):
            return sum(value(w) for d, w in days.items() if (today - d).days <= n) / n

        cv.put(yy, ix, "pace", R.CYAN, True)
        line = f"today {show(value(u.total.today))}  7d {show(avg(7))}/d  30d {show(avg(30))}/d"
        cv.put(yy, ix + 9, clip(line, iw - 9), R.MAIN)
        yy += 1
        if yy < end:
            month_start = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            nxt = (month_start + timedelta(days=32)).replace(day=1)
            mtd = value(u.total.today) + sum(value(w) for d, w in days.items() if d >= month_start.date())
            elapsed = (self.now - month_start.timestamp()) / 86400
            total_days = (nxt - month_start).days
            cv.put(yy, ix, "month", R.CYAN, True)
            txt = f"{show(mtd)} so far"
            if elapsed >= 1:
                txt += f"  →  {show(mtd / elapsed * total_days)} by {(nxt - timedelta(days=1)):%b %d}"
            cv.put(yy, ix + 9, clip(txt, iw - 9), R.MAIN)
            yy += 1
        if yy < end:
            series = [value(days[d]) if (d := today - timedelta(days=k)) in days else 0.0 for k in range(29, 0, -1)]
            series.append(value(u.total.today))
            sw = min(iw - 9, len(series))
            cv.put(yy, ix, "30 days", R.DIM)
            spark(cv, yy, ix + iw - sw, sw, series[-sw:], max(series) or 1, "tok")
            yy += 1
        return yy

    # ---------------------------------------------------------------- cpu
    def header_tags(self, y: int, x: int, w: int) -> None:
        cv = self.cv
        right = f"{self.m.brand} · {self.m.model}"
        rx = x + w - 4 - cells(right)
        tag(cv, y, rx, right, fg=R.CYAN)
        b = self.sys.battery if self.sys else None
        label = f"BAT{'▲' if b[1] else '▼'} {b[0]:.0f}% " if b else ""
        bw = cells(label) + 10
        bx = rx - bw - 3
        if b and bx > x + 15:
            pct = b[0]
            cv.put(y, bx, " ")
            cv.put(y, bx + 1, label, R.MAIN)
            meter(cv, y, bx + 1 + cells(label), 10, pct / 100, "mem")
            cv.put(y, bx + 1 + bw, " ")

    def cpu_box(self, y: int, x: int, w: int, h: int, compact: bool = False) -> None:
        cv, snap, sens = self.cv, self.sys, self.sens
        box(cv, y, x, w, h, "CPU", "1", title_color=R.CYAN)
        iw = min(max(34, int(w * 0.39)), 60) if not compact else min(44, w // 2)
        self.header_tags(y, x, w)
        if snap is None:
            return
        gx, gy, gw, gh = x + 1, y + 1, w - iw - 3, h - 2
        hist = snap.history
        up = round((gh - 1) * 0.62)
        down = gh - up - 1
        gutter = 5 if self.s.auto_scale or (gw >= 40 and up >= 3) else 0
        plot = gw - gutter
        start = max(self.start, len(hist["cpu"]) - plot * 2)
        window = len(hist["cpu"]) - start if snap.cpu_total is not None else 0
        axis = gy + up
        cv.put(axis, gx, "─" * gw, R.BORDER)
        labels = []
        for name, row, height, mirror in (("cpu", gy, up, False), ("gpu", axis + 1, down, True)):
            samples = hist[name][start:]
            valid = [v for v in samples if v is not None]
            peak = max(valid, default=0)
            scale = next(n for n in (10, 25, 50, 75, 100) if peak <= n) if self.s.auto_scale else 100
            graph(cv, row, gx + gutter, plot, height, samples, scale, name, mirror=mirror)
            if not mirror:
                # System (kernel) time as a deeper band under the total, like btop's stacked shading.
                R.recolor(cv, row, gx + gutter, plot, height, hist["cpu_sys"][start:], scale, R.grad("cpu", 0.0))
            if gutter:
                marks = (1, 0.75, 0.5, 0.25) if height >= 8 else (1, 0.5) if height >= 5 else (1,)
                for frac in marks:
                    r = round((1 - frac) * (height - 1))
                    cv.put(row + (height - 1 - r if mirror else r), gx, f"{scale * frac:3.0f}%", R.DIM)
            label = "▼ GPU" if mirror else "CPU ▲"
            if valid:
                label += f" {fmt_pct(samples[-1])}"
                if not mirror and snap.cpu_user is not None and gw >= 60:
                    label += f"  usr {snap.cpu_user:.0f}  sys {snap.cpu_sys:.0f}"
                if mirror and sens and sens.gpu_detail.get("renderer") is not None and gw >= 72:
                    label += f"  rend {sens.gpu_detail['renderer']:.0f}  tile {sens.gpu_detail.get('tiler', 0):.0f}"
                if gw >= (96 if compact else 84):
                    label += f"  avg {sum(valid) / len(valid):.0f}  max {peak:.0f}"
            else:
                label += " —"
            labels.append(label)
        for label, col, color in ((labels[0], gx, R.CYAN), (labels[1], gx + gw - len(labels[1]) - 2, R.grad("gpu", 0.7))):
            cv.put(axis, col, f" {label} ", color, True)
        if compact:
            if window > 1:
                span = fmt_age(hist["time"][-1] - hist["time"][start])
                tag(cv, axis, gx + (gw - len(span) - 2) // 2, span, fg=R.MAIN)
        elif window:
            R.time_axis(cv, y + h - 1, gx + gutter, plot, window, hist["time"])
        # inset
        ix = x + w - iw - 2
        cv.put(y + h - 1, ix, "┴", R.BORDER)
        for r in range(1, h - 1):
            cv.put(y + r, ix, "│", R.BORDER)
        cores = f"{len(snap.per_core)} cores" if snap.per_core else "sampling"
        tag(cv, y + h - 1, ix + 1, cores, fg=R.CYAN, bold=True)
        uptime = f"up {_uptime(self.now - snap.boot)}"
        if len(cores) + len(uptime) + 6 <= iw:
            tag(cv, y + h - 1, x + w - len(uptime) - 4, uptime, fg=R.DIM)
        self.cpu_inset(y + 1, ix + 2, iw - 2, h - 2)
        if compact and snap.mem_total:
            text = f"RAM {snap.mem_used / snap.mem_total:.0%}  ▼ {fmt_rate_short(snap.net_rx)}  ▲ {fmt_rate_short(snap.net_tx)}"
            tag(cv, y + h - 1, x + 2, clip(text, gw - 4), fg=R.MAIN)

    def cpu_inset(self, y: int, x: int, w: int, h: int) -> None:
        cv, snap, sens = self.cv, self.sys, self.sens
        temps = sens.temps if sens else None
        sp = 8 if w >= 44 else 6 if w >= 38 else 0

        def bar_line(label, frac, pct, gradient, hist, top, tail, tail_color):
            def draw(yy):
                cv.put(yy, x, label, R.CYAN, True)
                mw = max(3, w - 4 - 5 - (sp + 1 if sp else 0) - cells(tail) - 1)
                meter(cv, yy, x + 4, mw, frac, gradient)
                cv.put(yy, x + 4 + mw, rjust(fmt_pct(pct), 5), R.MAIN)
                xx = x + 4 + mw + 6
                if sp:
                    spark(cv, yy, xx, sp, hist, top, gradient)
                    xx += sp + 1
                cv.put(yy, xx, tail, tail_color)
            return draw

        def kv_line(items):
            """[(label, value, color)] laid out left to right, dropping what does not fit."""
            def draw(yy):
                xx = x
                for label, value, color in items:
                    need = len(label) + 1 + cells(value) + 2
                    if xx + need - 2 > x + w:
                        break
                    cv.put(yy, xx, label, R.DIM)
                    cv.put(yy, xx + len(label) + 1, value, color)
                    xx += need
            return draw

        cpu_t = temps.cpu_avg if temps else None
        cpu_line = bar_line("CPU", (snap.cpu_total or 0) / 100 if snap.cpu_total is not None else None,
                            snap.cpu_total, "cpu", snap.history["cpu"], 100, _fmt_temp(cpu_t), _temp_color(cpu_t))
        split = []
        if snap.cpu_user is not None:
            split = [("usr", f"{snap.cpu_user:.0f}%", R.CYAN), ("sys", f"{snap.cpu_sys:.0f}%", R.grad("up", 0.6))]
        clusters = " + ".join(f"{n}{name[0]}" for name, n in self.m.clusters)
        if clusters:
            split.append(("cores", clusters, R.MAIN))
        if temps and (temps.p_avg is not None or temps.e_avg is not None):
            names = [n for n, _ in self.m.clusters] or ["Performance", "Efficiency"]
            for label, value in ((names[0][0], temps.p_avg), (names[-1][0], temps.e_avg)):
                if value is not None:
                    split.append((label, _fmt_temp(value), _temp_color(value)))
        elif temps and temps.cpu_max is not None:
            split.append(("hot", _fmt_temp(temps.cpu_max), _temp_color(temps.cpu_max)))
        cores = snap.per_core
        la = snap.load

        def load_row(yy):
            load = f"Load avg {la[0]:.2f} {la[1]:.2f} {la[2]:.2f}" if la else "Load avg —"
            cv.put(yy, x + w - cells(load), load, R.MAIN)
            if la is None:
                return
            n = len(cores) or 1
            cv.put(yy, x, "load/core", R.DIM)
            cv.put(yy, x + 10, f"{la[0] / n:.2f}", R.grad("cpu", min(1, la[0] / n)))

        watts = sens.power if sens else None
        pvals = [v for v in self.m.power_hist.values() if v is not None]

        def power_row(yy):
            cv.put(yy, x, "PWR", R.CYAN, True)
            txt = f"{watts:5.1f} W" if watts is not None else "    —"
            cv.put(yy, x + 4, txt, R.MAIN)
            stats = f"min {min(pvals):.0f}  max {max(pvals):.0f}" if pvals else ""
            sw = w - 4 - cells(txt) - 2 - cells(stats) - 1
            if sw >= 4:
                spark(cv, yy, x + 5 + cells(txt), sw, self.m.power_hist.values(), max(pvals + [20.0]), "temp")
            cv.put(yy, x + w - cells(stats), stats, R.DIM)

        rails = sens.rails if sens else {}
        rail_items = []
        if "adapter" in rails:
            rail_items.append(("in", f"{rails['adapter']:.1f}W", R.GREEN))
        if "battery" in rails:
            rail_items.append(("batt", f"{rails['battery']:.1f}W", R.AMBER))
        if snap.battery:
            pct, plugged, left = snap.battery
            state = "AC" if plugged else (f"{left // 3600}:{left % 3600 // 60:02d} left" if left else "battery")
            rail_items.append(("BAT", f"{pct:.0f}% {state}", R.grad("mem", 1 - pct / 100)))

        gpu = sens.gpu if sens else None
        gpu_t = temps.gpu_avg if temps else None
        gpu_line = bar_line("GPU", gpu / 100 if gpu is not None else None, gpu, "gpu", snap.history["gpu"], 100,
                            _fmt_temp(gpu_t), _temp_color(gpu_t))
        detail = sens.gpu_detail if sens else {}
        gitems = []
        for key, label in (("renderer", "rend"), ("tiler", "tile")):
            if key in detail:
                gitems.append((label, f"{detail[key]:.0f}%", R.grad("gpu", detail[key] / 100)))
        if "used_mem" in detail:
            mem = fmt_mem(int(detail["used_mem"]))
            if "alloc_mem" in detail:
                mem += f"/{fmt_mem(int(detail['alloc_mem']))}"
            gitems.append(("vram", mem, R.MAIN))

        def fan_row(yy):
            fans = sens.fans if sens else None
            cv.put(yy, x, "FAN", R.CYAN, True)
            if fans is None or fans.status != "ok":
                cv.put(yy, x + 4, "reading…" if fans is None else fans.status, R.DIM)
                return
            txt = "  ".join("—" if r is None else f"{r:.0f}" for r in fans.rpms) + " rpm"
            cv.put(yy, x + 4, clip(txt, w - 4), R.MAIN)

        # Core rows: as many columns as needed to fit, wider cells get a meter as well as the history.
        avail = h - 4 - (1 if split else 0)
        cols = next((c for c in (1, 2, 3, 4) if w // c >= 13 and (len(cores) + c - 1) // c <= avail), 0)
        need = (len(cores) + cols - 1) // cols if cols else 0
        core_rows = []
        if cores and cols:
            cw = w // cols
            for r in range(need):
                def core_row(yy, r=r):
                    for c in range(cols):
                        i = r + c * need
                        if i >= len(cores):
                            continue
                        cx = x + c * cw
                        inner = cw - (1 if c < cols - 1 else 0)
                        cv.put(yy, cx, f"C{i}", R.DIM)
                        hist = snap.history["cores"][i] if i < len(snap.history["cores"]) else []
                        mw = (inner - 9) // 3 if inner >= 24 else 0
                        if mw:
                            meter(cv, yy, cx + 4, mw, cores[i] / 100, "cpu")
                        sx = cx + 4 + mw + (1 if mw else 0)
                        sw = max(3, inner - (sx - cx) - 5)
                        spark(cv, yy, sx, sw, hist, 100, "cpu")
                        cv.put(yy, sx + sw, rjust(fmt_pct(cores[i]), 5), R.grad("cpu", cores[i] / 100))
                core_rows.append(core_row)
        elif cores and h >= 5:
            def cores_compact(yy):
                cv.put(yy, x, "Cores", R.DIM)
                xx = x + 6
                for v in cores:
                    if xx >= x + w:
                        break
                    ch = " ▁▂▃▄▅▆▇█"[min(8, int(v / 100 * 8 + 0.5))] if cv.unicode else str(min(9, int(v / 10)))
                    cv.put(yy, xx, ch, R.grad("cpu", v / 100))
                    xx += 1
            core_rows.append(cores_compact)

        # Display order, each row tagged with its priority (lower survives longer on short panels).
        layout = [(0, cpu_line)]
        if split:
            layout.append((5, kv_line(split)))
        layout += [(1, r) for r in core_rows]
        layout += [(4, load_row), (3, power_row)]
        if rail_items:
            layout.append((7, kv_line(rail_items)))
        layout.append((0, gpu_line))
        if gitems:
            layout.append((2, kv_line(gitems)))
        layout.append((6, fan_row))
        keep = sorted(range(len(layout)), key=lambda i: (layout[i][0], i))[:h]
        for row, i in enumerate(sorted(keep)):
            layout[i][1](y + row)

    def fans_box(self, y: int, x: int, w: int, h: int) -> None:
        """Every fan the SMC reports: live RPM against target and rated range, with its own history."""
        cv = self.cv
        samples = tuple(self.m.sensors.history)
        latest = samples[-1] if samples else None
        fans = latest.fans if latest else None
        status = "reading…" if fans is None else f"{len(fans.rpms)} fan{'s' if len(fans.rpms) != 1 else ''} · read only" \
            if fans.status == "ok" else fans.status
        box(cv, y, x, w, h, "Fans", "5", right=status, title_color=R.GREEN,
            color=R.CYAN if self.s.focus == "fans" else R.BORDER)
        self.s.hits.append((y, x, x + 10, "f"))
        ix, iw = x + 1, w - 2
        if fans is None or fans.status != "ok":
            msg = "Waiting for Apple SMC…" if fans is None else clip(fans.reason or "No fans reported by this Mac", iw - 2)
            cv.put(y + 1, ix + 1, msg, R.AMBER)
            return
        temps = latest.temps
        footer = h >= 7
        n = len(fans.rpms)
        per = (h - 2 - footer) // n
        times = [s.t for s in samples]
        for i in range(n):
            fy = y + 1 + i * per
            if per < 1:
                break
            rpm = fans.rpms[i]
            lo_r = fans.minimum[i] if i < len(fans.minimum) else None
            hi_r = fans.maximum[i] if i < len(fans.maximum) else None
            tgt = fans.target[i] if i < len(fans.target) else None
            name = f"Fan {i + 1}" if n > 1 else "Fan"
            cv.put(fy, ix, name, R.GREEN, True)
            txt = "—" if rpm is None else "stopped" if rpm == 0 else f"{rpm:.0f} rpm"
            cv.put(fy, ix + 7, txt, R.TITLE, True)
            xx = ix + 7 + cells(txt) + 2
            frac = None
            if rpm is not None and hi_r:
                frac = rpm / hi_r
                mw = max(0, min(16, iw // 5))
                if mw >= 4 and xx + mw + 6 < ix + iw:
                    meter(cv, fy, xx, mw, frac, "temp")
                    cv.put(fy, xx + mw + 1, f"{frac:.0%}", R.DIM)
                    xx += mw + 6
            facts = []
            if tgt is not None:
                facts.append(f"target {tgt:.0f}")
            if lo_r is not None and hi_r is not None:
                facts.append(f"rated {lo_r:.0f}–{hi_r:.0f}")
            vals = [s.fans.rpms[i] if i < len(s.fans.rpms) else None for s in samples]
            valid = [v for v in vals if v is not None]
            if valid and len(valid) > 1:
                facts.append(f"min {min(valid):.0f} max {max(valid):.0f}")
            cv.put(fy, xx, clip("  ".join(facts), ix + iw - xx), R.DIM)
            gh = per - 1
            if gh < 1 or not valid:
                continue
            gutter = 6 if iw >= 40 and gh >= 2 else 0
            plot = iw - gutter
            vals = vals[-plot * 2:]
            # Local range around readings and target: small RPM changes stay visible, labels make the zoom explicit.
            ref = [v for v in valid[-plot * 2:]] + ([tgt] if tgt is not None else [])
            pad = max(25.0, (max(ref) - min(ref)) * 0.15)
            floor, ceil = max(0.0, min(ref) - pad), max(ref) + pad
            if gutter:
                cv.put(fy + 1, ix, f"{ceil:5.0f}", R.DIM)
                if gh >= 2:
                    cv.put(fy + gh, ix, f"{floor:5.0f}", R.DIM)
            if tgt is not None and gh >= 2:
                tr = round((tgt - floor) / (ceil - floor) * (gh - 1))
                cv.put(fy + gh - tr, ix + gutter, "╌" * plot if cv.unicode else "-" * plot, R.grad("tok", 0.2))
            graph(cv, fy + 1, ix + gutter, plot, gh, [None if v is None else v - floor for v in vals],
                  ceil - floor, "temp")
            if i == n - 1 and not footer and gh >= 2:
                R.time_axis(cv, y + h - 1, ix + gutter, plot, len(vals), times)
        if footer:
            fy = y + h - 2
            items = [("CPU", _fmt_temp(temps.cpu_avg), _temp_color(temps.cpu_avg)),
                     ("hot", _fmt_temp(temps.cpu_max), _temp_color(temps.cpu_max)),
                     ("GPU", _fmt_temp(temps.gpu_avg), _temp_color(temps.gpu_avg)),
                     ("power", f"{latest.power:.1f} W" if latest.power is not None else "—", R.MAIN)]
            xx = ix
            for label, value, color in items:
                if xx + len(label) + cells(value) + 3 > ix + iw:
                    break
                cv.put(fy, xx, label, R.DIM)
                cv.put(fy, xx + len(label) + 1, value, color)
                xx += len(label) + cells(value) + 4
            if samples:
                R.time_axis(cv, y + h - 1, ix + 6, iw - 6, min(len(times), (iw - 6) * 2), times)

    # ---------------------------------------------------------------- mem / net
    def mem_box(self, y: int, x: int, w: int, h: int) -> None:
        """RAM and swap usage on labeled local ranges; shares and byte counts remain absolute.

        Rows beyond the minimum go, in order, to the RAM composition, swap traffic, taller charts,
        compressor activity and the largest resident processes."""
        cv, s = self.cv, self.sys
        pressure = s.mem_pressure if s else None
        color = {"warning": R.AMBER, "critical": R.RED}.get(pressure, R.GREEN)
        right = f"pressure {pressure}" if pressure and w >= 32 else pressure or ""
        if s is not None and s.mem_free_level is not None and len(right) + 20 <= w:
            right += f" · {s.mem_free_level}% free"
        box(cv, y, x, w, h, "Memory", right=right, title_color=color)
        if s is None:
            return
        ix, iw = x + 1, w - 2
        gutter = 12
        start = max(self.start, len(s.history["mem"]) - (iw - gutter) * 2)

        def capacity(yy, name, used, total, gradient):
            frac = used / total if used is not None and total else None
            cv.put(yy, ix, name, R.TITLE, True)
            if frac is None:
                cv.put(yy, ix + iw - 4, " off" if name == "Swap" else "   —", R.DIM)
                return
            value = f"{fmt_bytes(used)} / {fmt_bytes(total)}"
            if len(value) > iw - 10:
                value = value.replace("iB", "").replace(" ", "")
            cv.put(yy, ix + iw - 5 - len(value), value, R.MAIN)
            cv.put(yy, ix + iw - 4, fmt_pct(frac * 100, 4), R.grad(gradient, frac), True)

        def plot(yy, height, key):
            values = s.history[key][start:]
            low = min((v for v in values if v is not None), default=None)
            if low is None:
                return
            high = max(v for v in values if v is not None)
            # Half-point boundaries and a margin keep tiny fluctuations from filling the plot.
            lo = max(0, math.floor((low - .1) * 2) / 2)
            hi = min(100, math.ceil((high + .1) * 2) / 2)
            cv.put(yy + (height - 1) // 2, ix, f"{lo:g}–{hi:g}%", R.DIM)
            graph(cv, yy, ix + gutter, iw - gutter, height,
                  [None if v is None else v - lo for v in values], hi - lo, key)

        def pair(yy, left, right):
            cv.put(yy, ix, left, R.DIM)
            cv.put(yy, ix + iw - len(right), right, R.DIM)

        # Activity Monitor's categories; whatever is left of the total is free or speculative.
        parts = [("app", s.mem_app, R.CYAN), ("wired", s.mem_wired, R.AMBER),
                 ("comp", s.mem_compressed, R.HOTKEY), ("cache", s.mem_cached, R.GREEN)]
        legend = "  ".join(f"{name} {fmt_mem(v)}" for name, v, _ in parts)
        wide = len(legend) <= iw and all(v is not None for _, v, _ in parts)  # a partial bar would mislead

        def mix(yy, row):
            if wide and row == 0:  # one legend line; the second row becomes the composition bar
                gap = min(6, (iw - len(legend)) // 3 + 2)
                xx = ix
                for name, v, c in parts:
                    cv.put(yy, xx, name, c)
                    cv.put(yy, xx + len(name) + 1, fmt_mem(v), R.MAIN)
                    xx += len(name) + 1 + len(fmt_mem(v)) + gap
            elif wide:
                done = 0.0
                for _, v, c in parts:
                    if v is None or not s.mem_total:
                        continue
                    a, done = round(done * iw), done + v / s.mem_total
                    cv.put(yy, ix + a, "█" * (min(iw, round(done * iw)) - a), c)
                end = min(iw, round(done * iw))
                cv.put(yy, ix + end, "·" * (iw - end), R.FAINT)
            else:
                (ln, lv, lc), (rn, rv, rc) = parts[row], parts[row + 2]  # app/comp first, then wired/cache
                cv.put(yy, ix, f"{ln} {fmt_mem(lv)}", lc)
                text = f"{rn} {fmt_mem(rv)}"
                cv.put(yy, ix + iw - len(text), text, rc)

        # Reserve one trace per active device before spending extra rows on breakdowns.
        extra = h - 7 + (not s.swap_total)
        order = ("mix", "mix", *(("paging",) if s.swap_total else ()), *("chart",) * 4, "activity", *("top",) * 5)
        take = order[:max(0, extra)]
        mixes, paging, activity, top = take.count("mix"), "paging" in take, "activity" in take, take.count("top")
        charts = h - 5 - mixes - paging - activity - top
        swap_h = charts // 2 if s.swap_total else 0
        ram_h = charts - swap_h
        yy = y + 1
        capacity(yy, "RAM", s.mem_used, s.mem_total, "mem")
        plot(yy + 1, ram_h, "mem")
        yy += 1 + ram_h
        for row in range(mixes):
            mix(yy, row)
            yy += 1
        if activity:
            pair(yy, f"compr {fmt_rate_short(s.compress)}", f"decompr {fmt_rate_short(s.decompress)}")
            if iw >= 44:
                text = f"file in {fmt_rate_short(s.page_in)}"
                cv.put(yy, ix + (iw - len(text)) // 2, text, R.DIM)
            yy += 1
        capacity(yy, "Swap", s.swap_used, s.swap_total, "swap")
        if swap_h:
            plot(yy + 1, swap_h, "swap")
        yy += 1 + swap_h
        if paging:
            pair(yy, f"in {fmt_rate_short(s.swap_in)}", f"out {fmt_rate_short(s.swap_out)}")
            yy += 1
        for p in heapq.nlargest(top, (p for p in s.procs if p.rss), key=lambda p: p.rss) if top else ():
            size = fmt_mem(p.rss)
            cv.put(yy, ix, clip(sanitize(p.name), iw - len(size) - 1), R.MAIN)
            cv.put(yy, ix + iw - len(size), size, R.CYAN)
            yy += 1
        capacity(y + h - 2, "Disk", s.disk_used, s.disk_total, "disk")
        if s.cpu_total is not None:
            R.time_axis(cv, y + h - 1, ix + gutter, iw - gutter, len(s.history["mem"]) - start, s.history["time"])

    def net_box(self, y: int, x: int, w: int, h: int) -> None:
        """Network and disk each share a scale between the two sides of their rate axis."""
        cv, s = self.cv, self.sys
        title = "Network & disk"
        scope = "+".join(s.net_ifaces) if s and s.net_ifaces else "no link"
        right = scope
        if s and s.net_ifaces:
            totals = f"▼{fmt_mem(s.net_rx_total)} ▲{fmt_mem(s.net_tx_total)}"
            if len(scope) + len(totals) + 3 <= w - len(title) - 9:
                right = f"{scope} · {totals}"
            else:
                right = totals
                if len(right) > w - len(title) - 9:
                    title = "Net/Disk" if len(right) <= w - 17 else "I/O"
        box(cv, y, x, w, h, title, right=right, title_color=R.grad("down", .8))
        if s is None:
            return
        ix, iw = x + 1, w - 2
        start = max(self.start, len(s.history["net_rx"]) - iw * 2)
        sy = y + 1
        net_h = (h - 1) // 2
        for sh, a, b, la, lb, ga, gb, ca, cb in (
            (net_h, "net_rx", "net_tx", "▼", "▲", "down", "up", s.net_rx, s.net_tx),
            (h - 2 - net_h, "disk_r", "disk_w", "R", "W", "disk", "up", s.disk_read, s.disk_write),
        ):
            ha, hb = s.history[a][start:], s.history[b][start:]
            pa = max((v for v in ha if v is not None), default=None)
            pb = max((v for v in hb if v is not None), default=None)
            peak = max(pa or 0, pb or 0)
            up = sh // 2
            axis = sy + up
            graph(cv, sy, ix, iw, up, _log_scale(ha, peak), 1, ga)
            graph(cv, axis + 1, ix, iw, sh - up - 1, _log_scale(hb, peak), 1, gb, mirror=True)
            cv.put(axis, ix, "─" * iw, R.FAINT)
            left, right = f"{la} {fmt_rate(ca)}", f"{lb} {fmt_rate(cb)}"
            ta, tb = f" peak {fmt_rate_short(pa)} ", f" peak {fmt_rate_short(pb)} "
            if len(left + right + ta + tb) >= iw:
                left, right = f"{la} {fmt_rate_short(ca)}", f"{lb} {fmt_rate_short(cb)}"
                ta, tb = f" ({fmt_mem(pa)})", f"({fmt_mem(pb)}) "
                if len(left + right + ta + tb) >= iw:
                    left, right = f"{la}{fmt_rate_short(ca)}", f"{lb}{fmt_rate_short(cb)}"
                    ta, tb = f"·{fmt_mem(pa)}", f"{fmt_mem(pb)}·"
            cv.put(axis, ix, left, R.grad(ga, .85), True)
            rx = ix + iw - len(right)
            cv.put(axis, rx, right, R.grad(gb, .85), True)
            if len(left + right + ta + tb) < iw and pa is not None and pb is not None:
                cv.put(axis, ix + len(left), ta, R.DIM)
                cv.put(axis, rx - len(tb), tb, R.DIM)
            sy += sh
        if s.cpu_total is not None:
            R.time_axis(cv, y + h - 1, ix, iw, len(s.history["net_rx"]) - start, s.history["time"])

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
        if u.last_event is None:
            return "no activity", R.DIM
        return "live", R.GREEN

    def token_graph(self, y: int, x: int, w: int, h: int, history, layers=(), start: float | None = None) -> None:
        """Per-minute tokens. `layers` [(color, per-minute values)] stack bottom-up to color the area by provider."""
        cv = self.cv
        if not history or w < 9 or h < 1:
            return
        count = len(history)
        top = max(history)
        gutter = max(7, len(fmt_tok(top)) + 1) if w >= 40 and h >= 4 else 0
        pw = w - gutter
        gh = max(1, h - 1)
        if not top:
            msg = "No tokens in the last hour" if pw >= 26 else "No tokens"
            cv.put(y + (gh - 1) // 2, x + gutter + (pw - len(msg)) // 2, msg, R.DIM)
        else:
            n = pw * 2
            # Select the peak minute once per dot. Independently maximizing each layer invents usage.
            if count > n:
                indices = [max(range(i * count // n, (i + 1) * count // n), key=history.__getitem__)
                           for i in range(n)]
            else:
                indices = [i * count // n for i in range(n)]
            graph(cv, y, x + gutter, pw, gh, [history[i] for i in indices], top, "tok")
            if len(layers) > 1:
                for col in range(pw):
                    a, b = indices[2 * col], indices[2 * col + 1]
                    total = history[a] + history[b]
                    if not total:
                        continue
                    # Fit the stack to the visible height of the taller half-cell.
                    height = max(history[a], history[b]) * gh / top
                    layer, cumulative = 0, 0
                    for row in range(gh):
                        yy, xx = y + gh - 1 - row, x + gutter + col
                        if cv.ch[yy][xx] in (" ", ""):
                            break
                        mid = (row + min(row + 1, height)) / 2 * total / height
                        while cumulative < mid and layer < len(layers):
                            series = layers[layer][1]
                            cumulative += series[a] + series[b]
                            layer += 1
                        cv.st[yy][xx] = (layers[layer - 1][0], False, cv.st[yy][xx][2])
            if gutter:
                cv.put(y, x, rjust(fmt_tok(top), gutter - 1), R.DIM)
                if gh >= 4:
                    cv.put(y + (gh - 1) // 2, x, rjust(fmt_tok(top / 2), gutter - 1), R.DIM)
                cv.put(y + gh - 1, x, rjust("0", gutter - 1), R.DIM)
        if h == 1:
            return
        # Clock-time axis on wall-clock minute buckets (last bucket is the current minute).
        ay = y + h - 1
        if start is None:
            R.time_axis(cv, ay, x + gutter, pw, count)
            return
        cv.put(ay, x + gutter, " " * pw, R.DIM)
        marks = 4 if pw >= 40 else 2 if pw >= 20 else 1
        for i in range(marks):
            minute = i * (count - 1) // marks
            label = time.strftime("%H:%M", time.localtime(start + minute * 60))
            col = minute * pw // count
            cv.put(ay, x + gutter + col, label, R.DIM)
        cv.put(ay, x + gutter + pw - 3, "now", R.MAIN)

    def burn_box(self, y: int, x: int, w: int, h: int, compact: bool = False) -> None:
        cv, u = self.cv, self.usage
        label, color = self._usage_tag()
        box(cv, y, x, w, h, "Token burn", "4", title_color=R.AMBER)
        if w >= 19 + cells(label):
            tag(cv, y, x + w - 4 - cells(label), label, fg=color, bold=True)
        ix, iw, ih = x + 1, w - 2, h - 2
        if u.status == "unavailable" or u.total is None:
            cv.put(y + 1, ix + 1, clip(u.reason or "Indexing local journals…", iw - 2), color)
            return
        if u.status == "ready" and u.last_event is None:
            cv.put(y + 1, ix + 1, clip("No recent supported usage found", iw - 2), R.DIM)
            return
        t = u.total
        active = [b for b in BUCKETS if any(u.bucket_history.get(b, ()))]
        layers = [(R.PROVIDERS[b], u.bucket_history[b]) for b in active] if len(active) > 1 else ()
        self._burn_headline(y + 1, ix, iw, t, active)
        if iw < 62 or compact:
            # Keep the whole hour visible even when the comparison table won't fit.
            windows = [("1 hour", t.h1), ("today", t.today)]
            if ih >= 7:
                windows.insert(0, ("5 min", t.m5))
            gh = ih - 1 - len(windows)
            self.token_graph(y + 2, ix, iw, gh, u.history, layers, u.history_start)
            for yy, (name, win) in enumerate(windows, y + 2 + gh):
                cv.put(yy, ix, name, R.DIM)
                cv.put(yy, ix + 7, rjust(fmt_tok(win.tokens), 7), R.TITLE, True)
                if iw >= 39:
                    cached = f"{1 - win.fresh / win.tokens:.0%} cached" if win.tokens else "—"
                    cv.put(yy, ix + 16, cached, R.DIM)
                spend = self._burn_cost(win)
                cv.put(yy, ix + iw - len(spend), spend, R.GREEN if win.any_priced else R.DIM)
            return
        sw = min(46, max(36, iw * 2 // 5))
        gw = iw - sw - 3
        self.token_graph(y + 2, ix, gw, ih - 1, u.history, layers, u.history_start)
        for yy in range(y + 2, y + h - 1):
            cv.put(yy, ix + gw + 1, "│", R.FAINT)
        self.burn_table(y + 2, ix + gw + 3, sw, ih - 1)

    @staticmethod
    def _burn_cost(win, factor=1) -> str:
        """Leave a cell for the partial-price marker, even for large totals."""
        if not win.any_priced:
            return "—" if win.tokens or factor != 1 else "$0"
        value = win.known_usd * factor
        text = fmt_usd(value) if value < 1e5 else "$" + fmt_tok(value)
        return text + ("*" if win.unpriced_share else "")

    def _burn_headline(self, yy: int, x: int, w: int, t, active: list) -> None:
        cv = self.cv
        pace, rate = fmt_tok(t.tpm), self._burn_cost(t.m5, 12)
        unit = " tok/min" if len(pace) + len(rate) + 17 <= w else "/min"
        xx = x + cv.put(yy, x, pace, R.grad("tok", .9), True)
        xx += cv.put(yy, xx, unit, R.MAIN)
        xx += 2
        xx += cv.put(yy, xx, rate, R.GREEN if t.m5.any_priced else R.DIM, True)
        xx += cv.put(yy, xx, "/h", R.DIM)
        if xx + 5 <= x + w:
            xx += cv.put(yy, xx, " · 5m", R.DIM)
        leg = sum(len(b) + 2 for b in active)
        end = x + w
        if leg and xx + 2 + leg <= end:
            end -= leg
            lx = end
            for b in active:
                cv.put(yy, lx + 1, "■", R.PROVIDERS[b], True)
                lx += 2 + cv.put(yy, lx + 2, b, R.MAIN)
        fresh = f"{fmt_tok(t.fresh_tpm)} fresh/min"
        if xx + 3 + len(fresh) <= end:
            cv.put(yy, xx + 3, fresh, R.DIM)

    def burn_table(self, y: int, x: int, w: int, h: int) -> None:
        """Aligned time windows and complete provider breakdowns, never a partial provider list."""
        cv, u = self.cv, self.usage
        t = u.total
        windows = (t.m5, t.h1, t.today)
        minutes = (5, 60, max(1.0, (self.now - u.day_start) / 60) if u.day_start else None)
        cw = (w - 9) // 3
        yy = y

        def line(label, vals, color):
            nonlocal yy
            cv.put(yy, x, label, R.DIM)
            for col, value in enumerate(vals):
                cv.put(yy, x + w - (2 - col) * cw - len(value), value, color, not label or col == 0)
            yy += 1

        line("", ("5 min", "1 hour", "today"), R.TITLE)
        line("tok/min", (fmt_tok(v.tokens / m if m else None) for v, m in zip(windows, minutes)), R.grad("tok", .85))
        line("$/hour", (self._burn_cost(v, 60 / m) if m else "—" for v, m in zip(windows, minutes)), R.GREEN)
        if h >= 4:
            line("spent", map(self._burn_cost, windows), R.MAIN)
        if h >= 5:
            line("tokens", (fmt_tok(v.tokens) for v in windows), R.MAIN)

        active = [b for b in BUCKETS if b in u.buckets and u.buckets[b].today.tokens]
        remaining = y + h - yy
        show_mix = active and remaining >= len(active) + 1
        spare = remaining - (len(active) + 1 if show_mix else 0)
        if spare:
            line("cached", (f"{1 - v.fresh / v.tokens:.0%}" if v.tokens else "—" for v in windows), R.DIM)
        if spare >= 2:
            line("fresh/min", (fmt_tok(v.fresh / m if m else None) for v, m in zip(windows, minutes)), R.MAIN)
        if show_mix:
            cv.put(yy, x, "─" * w, R.FAINT)
            cv.put(yy, x + 1, " today by provider ", R.DIM)
            yy += 1
            thick, thin = ("━", "─") if cv.unicode else ("=", "-")
            for b in active:
                bb = u.buckets[b]
                share = bb.today.tokens / t.today.tokens
                color = R.PROVIDERS[b]
                cv.put(yy, x, b, color, True)
                bw = w - 30
                fill = round(share * bw)
                cv.put(yy, x + 7, thick * fill, color, True)
                cv.put(yy, x + 7 + fill, thin * (bw - fill), R.FAINT)
                tail = f"{share:4.0%} {fmt_tok(bb.tpm) + '/m':>8} {self._burn_cost(bb.today):>8}"
                cv.put(yy, x + w - len(tail), tail, R.MAIN if bb.m5.tokens else R.DIM)
                yy += 1
        if yy < y + h and u.block:
            block = u.block
            text = f"5h block  {fmt_dur(block.end - self.now)} left · {self._burn_cost(block.win)}"
            cv.put(yy, x, clip(text, w), R.AMBER)
            yy += 1
        if yy < y + h:
            last = fmt_age(self.now - u.last_event) if u.last_event else "—"
            priced = f"{1 - t.today.unpriced_share:.0%} priced" if t.today.tokens else f"prices {u.prices}"
            cv.put(yy, x, f"last {last} · {priced}", R.DIM, maxw=w)

    @staticmethod
    def _rate(win) -> str:
        if not win.any_priced:
            return "—"
        return fmt_usd(win.known_usd * 12) + ("*" if win.unpriced_share else "")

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
        if name != "procs" or sel in ids:
            st.sel[name] = ids[idx]
        else:
            st.sel.pop(name, None)
        off = st.offset.get(name, 0)
        if idx < off:
            off = idx
        elif idx >= off + visible:
            off = idx - visible + 1
        off = max(0, min(off, max(0, len(ids) - visible)))
        st.offset[name] = off
        return idx, off

    def procs_box(self, y: int, x: int, w: int, h: int) -> None:
        cv, snap, st = self.cv, self.sys, self.s
        sort_label = "cpu ↓" if st.sort == "cpu" else "mem ↓"
        box(cv, y, x, w, h, "Processes", "2", color=R.CYAN if st.focus == "procs" else R.BORDER)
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

    def agents_box(self, y: int, x: int, w: int, h: int) -> None:
        cv, st = self.cv, self.s
        u = self.usage
        # Header: metered token burn over the last 5 minutes across every provider (not agent uptime, not
        # per-process). Idle shows today's totals instead of a row of zeros.
        if u.total and u.status == "ready":
            t = u.total
            if t.m5.tokens:
                pace = f"burn {fmt_tok(t.tpm)} tok/min" + (f" · {self._rate(t.m5)}/h" if t.m5.any_priced else "")
            else:
                pace = f"idle 5m · today {fmt_tok(t.today.tokens)} tok" + \
                    (f" · {self._usd(t.today)}" if t.today.any_priced else "")
        else:
            pace = self._usage_tag()[0]
        box(cv, y, x, w, h, "Agents", "3", right=pace, color=R.CYAN if st.focus == "agents" else R.BORDER)
        ix, iw = x + 1, w - 2
        lines: list = []  # (identity or None, draw(yy))
        agents = [a for a in self.m.agents if _matches(st, a.tool, a.pid)]
        clients = [a for a in agents if a.role == "client"]
        services = [a for a in agents if a.role == "service"]
        tree_cpu = sum(a.tree_cpu or 0 for a in clients)
        sessions = [s for s in u.sessions if _matches(st, s.bucket, s.source, s.model, s.key)]
        if st.session_order == "Pace":
            sessions.sort(key=lambda s: s.m5.tokens, reverse=True)
        elif st.session_order == "Spend":
            sessions.sort(key=lambda s: (s.today.any_priced, s.today.known_usd), reverse=True)
        quiet_cloud = [s for s in self.cloud if s.status not in ("live", "stale") and not s.jobs]
        full = (4 + len(agents) + 1 + len(self.cloud) + sum(len(s.jobs) for s in self.cloud) + 2 + len(sessions))
        # Short on rows: fold quiet agents/services and sessions idle for an hour into one selectable summary
        # line each, so local, cloud and metered all stay on screen. Enter on a summary line expands that group
        # in place (the panel then scrolls); Enter again collapses it.
        tight = full > h - 2
        fold_agents = tight and "agents" not in st.expanded
        fold_sessions = tight and "sessions" not in st.expanded
        idle = [s for s in sessions if not s.h1.tokens] if fold_sessions else []
        hidden_clients = []
        n_clients, n_today = len(clients), len(sessions)
        if fold_sessions:
            sessions = [s for s in sessions if s.h1.tokens]
        if tight:
            # Share the rows: headers (local, columns, cloud, metered, columns) + summary lines, then clients
            # (busiest first) and active sessions split what is left so neither group disappears.
            jobs = sum(len(s.jobs) for s in self.cloud)
            heads = 5 if h - 2 >= 9 else 3  # very short: drop both column-header rows
            if heads + jobs + 3 + 1 > h - 2:  # no room for the "+N earlier today" line
                idle = []
            fixed = heads + (1 if idle else 0) + jobs
            room = max(1, h - 2 - fixed)
            client_room = room - min(len(sessions) or 1, max(1, room // 2))
            if services or len(clients) > client_room:
                client_room -= 1  # the "+N more" summary line
            cap = max(0, client_room)
            if fold_agents and cap < len(clients):
                ranked = sorted(clients, key=lambda a: -(a.tree_cpu or 0))
                keep = {id(a) for a in ranked[:cap]}
                hidden_clients = [a for a in clients if id(a) not in keep]
                clients = [a for a in clients if id(a) in keep]

        def header(text, color, right=""):
            right = clip(right, max(0, iw - cells(text) - 2))

            def d(yy):
                cv.put(yy, ix, text, color, True)
                cv.put(yy, ix + cells(text) + 1, "─" * max(0, iw - cells(text) - cells(right) - 2), R.FAINT)
                if right:
                    cv.put(yy, ix + iw - cells(right), right, R.DIM)
            return d

        lines.append((None, header("local", R.CYAN, f"{n_clients} clients · {len(services)} services · {tree_cpu:.0f}% tree")))
        # What each agent is running right now: its busiest child processes by name (no argv, no cwd).
        kids_of: dict[int, list] = {}
        if self.sys is not None:
            root_of = self.m.detector.root_of
            for p in self.sys.procs:
                r = root_of.get(p.pid)
                if r is not None and r != p.pid:
                    kids_of.setdefault(r, []).append(p)

        def doing(a) -> tuple[str, int]:
            kids = sorted(kids_of.get(a.pid, ()), key=lambda p: (-(p.cpu or 0), p.pid))
            if kids:
                names: list[str] = []
                for p in kids:
                    n = sanitize(p.name)
                    if n not in names:
                        names.append(n)
                busy = (kids[0].cpu or 0) >= 1
                return f"{len(kids)}: " + ", ".join(names[:3]) + ("…" if len(names) > 3 else ""), \
                    R.MAIN if busy else R.DIM
            return ("" if a.state == "running" else a.state), R.DIM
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
                text, color = doing(a)
                cv.put(yy, xx, clip(text, ix + iw - xx), color)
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
            cv.put(yy, xx, "children", R.TITLE, True, ix + iw - xx)
        no_heads = tight and h - 2 < 9
        if not no_heads:
            lines.append((None, colhead))
        for a in clients + (services if not fold_agents else []):
            lines.append((("agent", a.pid, a.create), agent_row(a)))

        def fold_line(text):
            return lambda yy: (cv.put(yy, ix, "▸ " if cv.unicode else "> ", R.HOTKEY, True),
                               cv.put(yy, ix + 2, clip(text, iw - 2), R.DIM))

        if hidden_clients or (fold_agents and services):
            folded = hidden_clients + (services if fold_agents else [])
            cpu = sum(a.tree_cpu or 0 for a in folded)
            names = ", ".join(sorted({a.tool for a in folded}))
            more = f"{'+' if clients else ''}{len(folded)} {'more' if clients else 'agents'} · {cpu:.0f}% tree · {names}"
            lines.append((("fold", "agents"), fold_line(more)))
        elif tight and "agents" in st.expanded:
            lines.append((("fold", "agents"), fold_line("collapse agents")))
        if not agents:
            lines.append((None, lambda yy: cv.put(yy, ix + 1, "no local agent processes" + (" match" if st.filter else ""), R.DIM)))
        # cloud
        # Sources with nothing to show collapse into the header, grouped by status ("cursor, github not configured").
        live_jobs = sum(len(s.jobs) for s in self.cloud if s.status == "live")
        by_status: dict[str, list] = {}
        for s in quiet_cloud:
            by_status.setdefault(s.status, []).append(s.provider)
        quiet = " · ".join(f"{', '.join(p)} {status}" for status, p in by_status.items())
        right = (f"{live_jobs} remote jobs" if len(quiet_cloud) < len(self.cloud) else "") + \
            (" · " if quiet and len(quiet_cloud) < len(self.cloud) else "") + quiet
        lines.append((None, header("cloud", R.CYAN, right)))
        for src in self.cloud:
            if src in quiet_cloud:
                continue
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
                    cv.put(yy, ix + 32, f"upd {fmt_age(self.now - upd)}" if upd else "", R.DIM, maxw=iw - 32)
                lines.append(((j.provider, j.id), job_line))
        # Metering is journal evidence, never inferred from process names.
        local_end = len(lines)
        active = sum(1 for s in sessions if s.m5.tokens)
        lines.append((None, header("metered", R.AMBER, f"{active} active · {n_today} today · * partly unpriced")))
        if u.status == "unavailable":
            lines.append((None, lambda yy: cv.put(yy, ix + 1, clip(u.reason, iw - 2), R.RED)))
        elif not sessions and not idle:
            msg = "indexing journals…" if u.status == "indexing" else "no matching sessions today"
            lines.append((None, lambda yy: cv.put(yy, ix + 1, msg, R.DIM, maxw=iw - 2)))
        else:
            # 5-minute pace, then today's totals; the 1-hour window is in the detail view (3), not repeated here.
            cols = [("source", 7), ("key", 6), ("tok/min", 8), ("$/hr", 9)]
            for name, width, min_w in (("today $", 9, 45), ("age", 5, 51), ("today tok", 9, 61), ("cache", 5, 71),
                                       ("reqs", 5, 81)):
                if iw >= min_w:
                    cols.append((name, width))
            remain = iw - sum(width + 1 for _, width in cols)
            if remain >= 6:
                cols.append(("model", remain))

            def session_line(yy, s=None):
                xx = ix
                values = {} if s is None else {
                    "source": s.source, "key": s.key, "tok/min": fmt_tok(s.m5.tokens / 5),
                    "$/hr": self._rate(s.m5), "1h $": self._usd(s.h1), "age": fmt_age(self.now - s.last),
                    "1h tok": fmt_tok(s.h1.tokens), "fresh/min": fmt_tok(s.m5.fresh / 5), "model": sanitize(s.model),
                    "today $": self._usd(s.today), "today tok": fmt_tok(s.today.tokens),
                    "cache": f"{1 - s.today.fresh / s.today.tokens:.0%}" if s.today.tokens else "—",
                    "reqs": str(s.today.events),
                }
                quiet = s is not None and not s.h1.tokens
                for name, width in cols:
                    value = values.get(name, name)
                    align = ljust if name in ("source", "key", "model") else rjust
                    color = R.TITLE if s is None else R.DIM if quiet else R.MAIN
                    if s and name == "source":
                        color = R.PROVIDERS.get(s.bucket, R.MAIN)
                    elif s and name == "tok/min":
                        color = R.AMBER if s.m5.tokens else R.DIM
                    elif s and name in ("1h $", "$/hr", "today $"):
                        color = R.DIM if value == "—" or quiet else R.AMBER if "*" in value else R.GREEN
                    cv.put(yy, xx, align(value, width), color, s is None)
                    xx += width + 1

            if not no_heads:
                lines.append((None, session_line))
            for s in sessions:
                lines.append((("sess", s.bucket, s.source, s.key), lambda yy, s=s: session_line(yy, s)))
            if idle:
                spent = sum(s.today.known_usd for s in idle)
                txt = f"+{len(idle)} earlier today · {fmt_tok(sum(s.today.tokens for s in idle))} tok"
                txt += f" · {fmt_usd(spent)}" if spent else ""
                lines.append((("fold", "sessions"), fold_line(txt)))
            elif tight and "sessions" in st.expanded:
                lines.append((("fold", "sessions"), fold_line("collapse sessions")))
        if st.metered_first:
            lines = lines[local_end:] + lines[:local_end]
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
            if ident is not None and ident[0] == "fold":
                st.hits.append((yy, ix, ix + iw, ("fold", ident[1])))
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
        while iw - fixed < 9:
            fixed -= cols.pop()[1] + 1
        mw = iw - fixed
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
                          [R.PROVIDERS[b], R.TITLE, R.grad("tok", 0.8), R.MAIN, R.GREEN, R.DIM], True))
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
        w, h = cv.w, self.height
        box(cv, 1, 0, w, h, "aitop", "1")
        if snap is None:
            return
        fans = sens.fans if sens else None
        fan = ("reading…" if fans is None else fans.status if fans.status != "ok"
               else " ".join("—" if r is None else f"{r:.0f}" for r in fans.rpms) + " rpm")
        t = u.total
        label, color = self._usage_tag()
        items = [
            ("CPU", fmt_pct(snap.cpu_total), R.grad("cpu", (snap.cpu_total or 0) / 100)),
            ("Load", " ".join(f"{v:.2f}" for v in snap.load) if snap.load else "—", R.MAIN),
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
            cv.put(2 + i, 2, ljust(k, 8), R.DIM)
            cv.put(2 + i, 11, clip(v, w - 13), c)
            if self.s.sel.get("summary") == k:
                cv.fill_bg(2 + i, 1, w - 2, R.SELECT_BG)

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


LIST_FOR_VIEW = {"overview": "procs", "processes": "procs", "agents": "agents", "usage": "usage", "fans": "fans"}


def _cycle(items, current, step):
    return items[(items.index(current) + step) % len(items)]


def option_items(st: State) -> list:
    if st.opt_cat == "accounts":
        return OPTIONS["accounts"] + [(f"acct:{name}", label) for name, label, _ in st.providers]
    return OPTIONS[st.opt_cat]


def _interval_step(ms: int, step: int) -> int:
    """50 ms steps below 500 ms, 100 ms to 2 s, then 500 ms."""
    if step > 0:
        size = 50 if ms < 500 else 100 if ms < 2000 else 500
        return min(10000, (ms // size + 1) * size)
    size = 50 if ms <= 500 else 100 if ms <= 2000 else 500
    return max(INTERVAL_MIN, (ms - 1) // size * size)


def _change(st: State, key: str, step: int) -> None:
    """Apply one option change (from the Options dialog, a hotkey or a click)."""
    if key == "interval_ms":
        st.interval_ms = _interval_step(st.interval_ms, step)
    elif key == "limits_refresh":
        steps = REFRESH_STEPS
        i = min(range(len(steps)), key=lambda k: abs(steps[k] - st.limits_refresh))
        st.limits_refresh = steps[max(0, min(len(steps) - 1, i + step))]
    elif key.startswith("acct:"):
        name = key[5:]
        app = next((a for n, _, a in st.providers if n == name), False)
        modes = ["off", *(["app"] if app else []), "token"]
        mode = _cycle(modes, st.accounts.get(name, "off") if st.accounts.get(name) in modes else "off", step)
        st.accounts = {k: v for k, v in st.accounts.items() if k != name} | ({name: mode} if mode != "off" else {})
    elif key == "auto_scale":
        st.auto_scale = not st.auto_scale
    elif key == "theme":
        st.theme = _cycle(tuple(R.THEMES), st.theme, step)
    elif key == "theme_bg":
        st.theme_bg = not st.theme_bg
    elif key == "graph_symbol":
        st.graph_symbol = _cycle(SYMBOLS, st.graph_symbol, step)
    elif key == "ascii":
        st.ascii = not st.ascii
    elif key.startswith("show:"):
        st.hidden ^= {key[5:]}
    elif key in ("layout", "reset"):
        if key == "reset":
            st.layout, st.split, st.height_delta, st.hidden = "balanced", 50, 0, set()
        else:
            st.layout = _cycle(LAYOUTS, st.layout, step)
        if st.view == "overview":
            st.focus = "agents" if st.layout == "agents" else "procs"
    elif key == "split":
        st.split = max(30, min(70, st.split + 5 * step))
    elif key == "height_delta":
        st.height_delta = max(-12, min(12, st.height_delta + step))
    elif key in ("metered_first", "session_order"):
        if key == "metered_first":
            st.metered_first = not st.metered_first
        else:
            st.session_order = _cycle(("Recent", "Pace", "Spend"), st.session_order, step)
            st.metered_first = True
        st.sel.pop("agents", None)
        st.offset["agents_lines"] = 0
        if st.view in ("overview", "agents"):
            st.focus = "agents"
    elif key == "sort":
        st.sort = "rss" if st.sort == "cpu" else "cpu"


def _prompt_key(st: State, key) -> None:
    """Token entry: printable characters append, Enter stores in the Keychain, Esc cancels."""
    if key == 27:
        st.prompt, st.prompt_buf = "", ""
    elif key in (curses.KEY_BACKSPACE, 127, 8):
        st.prompt_buf = st.prompt_buf[:-1]
    elif key in (10, 13, curses.KEY_ENTER):
        secret = st.prompt_buf.strip()
        if secret and LM.keychain_set(st.prompt, secret):
            st.accounts = {**st.accounts, st.prompt: "token"}
            st.poll_request, st.notice = st.prompt, " token saved "
        elif secret:
            st.notice = " Keychain refused the token "
        st.prompt, st.prompt_buf = "", ""
    elif isinstance(key, str) and key.isprintable():
        st.prompt_buf = (st.prompt_buf + key)[:8192]


def _menu_key(st: State, key) -> None:
    st.notice = ""
    if st.prompt:
        _prompt_key(st, key)
        return
    items = option_items(st)
    st.menu_row = max(0, min(st.menu_row, len(items) - 1))
    name = items[st.menu_row][0]
    if name.startswith("acct:"):
        provider = name[5:]
        if key in (10, 13, curses.KEY_ENTER):
            st.prompt, st.prompt_buf = provider, ""
            return
        if key in ("d", curses.KEY_DC, curses.KEY_BACKSPACE, 127):
            LM.keychain_delete(provider)
            if st.accounts.get(provider) == "token":
                st.accounts = {k: v for k, v in st.accounts.items() if k != provider}
            st.notice = " token removed "
            return
        if key == "r":
            st.poll_request = provider
            return
    if name == "interval_ms":
        if isinstance(key, str) and key in "0123456789":
            st.interval_entry = (st.interval_entry + key)[:5]
            return
        if key in (curses.KEY_BACKSPACE, 127, 8):
            st.interval_entry = st.interval_entry[:-1]
            return
        if st.interval_entry and key in (10, 13, curses.KEY_ENTER):
            st.interval_ms = max(INTERVAL_MIN, min(10000, int(st.interval_entry)))
            st.interval_entry = ""
            return
    st.interval_entry = ""
    cats = tuple(OPTIONS)
    if key in (27, "o", "q"):
        st.menu = ""
    elif key == "m":
        st.menu, st.menu_row = "main", 0
    elif key in (9, curses.KEY_BTAB):
        st.opt_cat = _cycle(cats, st.opt_cat, 1 if key == 9 else -1)
        st.menu_row = st.opt_off = 0
    elif isinstance(key, str) and key.isdigit() and 1 <= int(key) <= len(cats):
        st.opt_cat, st.menu_row, st.opt_off = cats[int(key) - 1], 0, 0
    elif key in (curses.KEY_UP, "k", curses.KEY_DOWN, "j"):
        st.menu_row = (st.menu_row + (-1 if key in (curses.KEY_UP, "k") else 1)) % len(items)
    elif key in (curses.KEY_LEFT, "<", "h", curses.KEY_RIGHT, ">", "l", 10, 13, curses.KEY_ENTER, " "):
        _change(st, name, -1 if key in (curses.KEY_LEFT, "<", "h") else 1)


def _click(st: State, x: int, y: int) -> bool:
    if st.help:
        st.help = False
        return True
    for row, left, right, action in st.hits:
        if row != y or not left <= x < right:
            continue
        st.interval_entry = ""
        if action == "esc":
            st.menu = ""
            return True
        if isinstance(action, str):
            st.editing = False
            return handle_key(st, action)
        kind, value, *args = action
        if kind == "action":
            st.menu = ""
            return handle_key(st, value)
        if kind == "fold":  # click on an Agents summary line: expand/collapse that group
            st.expanded ^= {value}
            st.focus, st.sel["agents"] = "agents", ("fold", value)
        elif kind == "tab":
            st.opt_cat, st.menu_row, st.opt_off = value, 0, 0
        elif kind == "fan":
            st.fan_index = value
        else:
            st.menu_row = value
            if kind == "change":
                _change(st, option_items(st)[value][0], args[0])
        return True
    return True


def handle_key(state: State, key: int | str) -> bool:
    """Apply one keypress. Returns False to quit."""
    if state.menu == "main":
        if key in (curses.KEY_DOWN, "j", 9, curses.KEY_UP, "k"):
            step = -1 if key in (curses.KEY_UP, "k") else 1
            state.menu_row = (state.menu_row + step) % len(MENU_ACTIONS)
            return True
        if key in (10, 13, curses.KEY_ENTER):
            key = MENU_ACTIONS[state.menu_row][1]
        if key in (27, "m"):
            state.menu = ""
            return True
        if key not in ("o", "5", "f", "?", "q"):
            return True
        state.menu = ""
    if state.menu:
        _menu_key(state, key)
        return True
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
    if ch == "f":
        ch = "1" if state.view == "fans" else "5"
    if state.view == "fans" and key in (curses.KEY_UP, curses.KEY_DOWN, "j", "k"):
        state.fan_index += 1 if key in (curses.KEY_DOWN, "j") else -1
        return True
    if ch == "H" and state.view != "agents":  # from any view: open the session-health inspector
        state.view, state.focus, state.inspecting = "agents", "agents", True
        return True
    if state.view == "agents":
        if ch == "H" or (state.inspecting and key == 27):
            state.inspecting = not state.inspecting
            return True
        if state.inspecting:
            if key in (curses.KEY_LEFT, curses.KEY_RIGHT):
                state.health_step += 1 if key == curses.KEY_RIGHT else -1
                state.health_offset = 0
                return True
            moves = {curses.KEY_UP: -1, curses.KEY_DOWN: 1, "j": 1, "k": -1,
                     curses.KEY_NPAGE: 10, curses.KEY_PPAGE: -10}
            if key in moves:
                state.health_offset += moves[key]
                return True
    if ch in VIEWS:
        state.inspecting = False
        state.view = VIEWS[ch]
        state.focus = LIST_FOR_VIEW[state.view]
        return True
    if ch == "?":
        state.help = True
    elif ch in ("m", "o"):
        state.menu, state.menu_row = ("main" if ch == "m" else "options"), 0
        if ch == "o" and state.interval_entry == "":
            state.opt_off = 0
    elif ch in ("<", ">", "-", "+", "="):
        _change(state, "interval_ms", -1 if ch in ("<", "-") else 1)
    elif ch == "p" and state.view in ("overview", "agents"):
        _change(state, "metered_first", 1)
    elif ch == "a":
        _change(state, "ascii", 1)
    elif state.view == "overview" and ch == "l":
        _change(state, "layout", 1)
    elif state.view == "overview" and ch in ("[", "]"):
        _change(state, "split", 1 if ch == "]" else -1)
    elif state.view == "overview" and ch in ("{", "}"):
        _change(state, "height_delta", -1 if ch == "{" else 1)
    elif state.view == "overview" and ch == "0":
        _change(state, "reset", 1)
    elif ch == "s":
        _change(state, "sort", 1)
    elif ch == "r":  # resample now, re-read journals/caches, re-ask connected limit providers
        state.refresh_now, state.poll_request = True, "*"
    elif ch == "/" and state.view != "fans":
        state.editing = True
    elif key == 27:
        state.filter = ""
    elif ch == "\t" and state.view == "overview":
        state.focus = "agents" if state.focus == "procs" else "procs"
    elif key in (10, 13, curses.KEY_ENTER, " ") and isinstance(state.sel.get("agents"), tuple) \
            and state.sel["agents"][0] == "fold" and (state.focus == "agents" or state.view == "agents"):
        state.expanded ^= {state.sel["agents"][1]}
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
        self.theme_bg = False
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
        if self.full:
            if bg == -1 and self.theme_bg:
                bg = R.BG
        else:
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
    curses.mouseinterval(0)
    curses.mousemask(curses.BUTTON1_PRESSED)
    scr = Screen(stdscr)
    uni = unicode_ok()
    state = State()
    config.load(state)
    if state.theme not in R.THEMES:
        state.theme = "Default"
    if state.layout not in LAYOUTS:
        state.layout = "balanced"
    if state.graph_symbol not in SYMBOLS:
        state.graph_symbol = "braille"
    state.interval_ms = max(INTERVAL_MIN, min(10000, state.interval_ms))
    state.limits_refresh = max(5, min(300, state.limits_refresh))
    state.providers = [(p.name, p.label, bool(p.app_hint)) for p in mon.limits.providers]
    known = {p.name for p in mon.limits.providers}
    state.accounts = {k: v for k, v in state.accounts.items() if k in known and v in ("app", "token")}
    saved = config.snapshot(state)
    active_theme = None
    next_tick = time.monotonic()
    while True:
        now = time.monotonic()
        refresh_now = state.refresh_now
        if refresh_now:
            state.refresh_now = False
            mon.usage.last_poll = 0.0  # next usage tick re-stats caches and price files
            next_tick = now
        if now >= next_tick:
            mon.tick(force_processes=refresh_now)
            interval = state.interval_ms / 1000
            next_tick += interval
            if next_tick <= now:  # skip missed ticks instead of bursting
                next_tick = now + interval
        h, w = stdscr.getmaxyx()
        mon.apply_accounts(state)
        if active_theme != (state.theme, state.theme_bg):
            active_theme = (state.theme, state.theme_bg)
            R.apply_theme(state.theme)
            scr.theme_bg = (state.theme_bg or R.FORCE_BG) and R.BG != -1
            # Reclaim the finite curses pair table when previewing multiple palettes.
            scr.pairs.clear()
            stdscr.clearok(True)
        R.GRAPH_SYMBOL = state.graph_symbol
        cv = Canvas(w, h, uni and not state.ascii)
        Painter(mon, state, cv).draw()
        scr.blit(cv)
        current = config.snapshot(state)
        if current != saved:  # persist settings as soon as they change
            config.save(state)
            saved = current
        wait = next_tick - time.monotonic()
        if state.view == "fans":
            wait = min(wait, SENSOR_SEC)
        stdscr.timeout(max(1, int(wait * 1000)))
        try:
            key = stdscr.get_wch()
        except curses.error:
            continue
        if key == curses.KEY_RESIZE:
            continue
        previous = state.interval_ms
        if key == curses.KEY_MOUSE:
            try:
                _, x, y, _, buttons = curses.getmouse()
            except curses.error:
                continue
            if buttons & curses.BUTTON1_PRESSED and not _click(state, x, y):
                return
        else:
            if isinstance(key, str) and ord(key) < 32:
                key = ord(key)
            if not handle_key(state, key):
                return
        if previous != state.interval_ms:
            next_tick = time.monotonic() + state.interval_ms / 1000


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
