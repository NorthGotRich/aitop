"""Live token burn and spend: the single boundary to the trusted Tokenwatch installation."""
from __future__ import annotations

import bisect
import hashlib
import importlib.util
import os
import stat
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .journals import JournalIndexer, window_floor
from . import local_usage

DEFAULT_TOKENWATCH = Path.home() / "Projects" / "tokenwatch" / "tokenwatch.py"
MODULE_NAME = "_aitop_tokenwatch"
REQUIRED = ("Tok", "Event", "parse_ts", "_int", "claude_root", "codex_root", "omp_home", "codex_rollout_id",
            "_parse_codex_file", "_omp_usage_event", "cursor_cache_path", "cursor_live_path", "cursor_load_events",
            "load_cursor_live_records", "merge_cursor_with_live", "load_prices_optional", "event_cost")
BUCKETS = ("claude", "codex", "cursor")
FILE_POLL = 2.0
CURSOR_REMERGE = 60.0
CURSOR_LOOKBACK = timedelta(hours=6, minutes=3)
HISTORY_EVERY = 600.0  # seconds between 30-day rescans (Tokenwatch's log cache makes unchanged files free)
HISTORY_DAYS = 31
SESSIONS_MAX = 40
HIST_MIN = 60


def load_tokenwatch(path: Path | None = None):
    """(module, None) or (None, reason). Only an explicit absolute path or the default checkout is used."""
    if not hasattr(os, "getuid"):
        return None, "Tokenwatch requires POSIX file ownership checks"
    path = path or DEFAULT_TOKENWATCH
    if not path.is_absolute():
        return None, "path must be absolute"
    try:
        st = os.stat(path)
    except OSError:
        return None, "not found"
    if not stat.S_ISREG(st.st_mode):
        return None, "not a regular file"
    if st.st_uid != os.getuid():
        return None, "not owned by current user"
    if st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return None, "writable by others"
    try:
        src = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, "unreadable"
    missing = [n for n in REQUIRED if f"def {n}(" not in src and f"class {n}" not in src]
    if missing:
        return None, f"incompatible (missing {missing[0]})"
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME], None
    spec = importlib.util.spec_from_file_location(MODULE_NAME, path)
    if spec is None or spec.loader is None:
        return None, "cannot load"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = mod  # dataclasses resolve their module through sys.modules
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(mod)
    except Exception as e:  # noqa: BLE001 - foreign module: any failure means unavailable
        sys.modules.pop(MODULE_NAME, None)
        return None, f"import failed ({type(e).__name__})"
    finally:
        sys.dont_write_bytecode = prev
    if any(not hasattr(mod, n) for n in REQUIRED):
        sys.modules.pop(MODULE_NAME, None)
        return None, "incompatible"
    return mod, None


def journal_roots(tw) -> list[tuple[str, Path]]:
    antler = os.environ.get("AITOP_ANTLER_SESSIONS")
    return [
        ("claude", tw.claude_root()),
        ("codex", tw.codex_root()),
        ("omp", tw.omp_home() / "agent" / "sessions"),
        ("antler", Path(antler).expanduser() if antler else Path.home() / ".antler" / "harness" / "agent" / "sessions"),
    ]


def short_key(session: str | None) -> str:
    return hashlib.blake2b((session or "").encode(), digest_size=4).hexdigest()[:6] if session else "—"


@dataclass(frozen=True)
class Row:
    """Normalized usage event; no paths, cwd or text."""

    ts: float
    bucket: str
    source: str
    model: str
    total: int
    fresh: int
    reported: float | None  # USD supplied by the source
    estimated: float | None  # USD from the price table
    session: str


@dataclass(frozen=True)
class Window:
    tokens: int = 0
    fresh: int = 0
    known_usd: float = 0.0
    reported_usd: float = 0.0
    priced_tokens: int = 0
    events: int = 0

    @property
    def unpriced_share(self) -> float:
        return 0.0 if self.tokens == 0 else 1.0 - self.priced_tokens / self.tokens

    @property
    def any_priced(self) -> bool:
        return self.priced_tokens > 0 or self.known_usd > 0


def summarize(rows) -> Window:
    tokens = fresh = priced = 0
    known = reported = 0.0
    n = 0
    for r in rows:
        n += 1
        tokens += r.total
        fresh += r.fresh
        cost = r.reported if r.reported is not None else r.estimated
        if cost is not None:
            known += cost
            priced += r.total
        if r.reported is not None:
            reported += r.reported
    return Window(tokens, fresh, known, reported, priced, n)


@dataclass(frozen=True)
class Burn:
    m5: Window
    h1: Window
    today: Window

    @property
    def tpm(self) -> float:
        return self.m5.tokens / 5

    @property
    def fresh_tpm(self) -> float:
        return self.m5.fresh / 5

    @property
    def usd_hr(self) -> float | None:
        return self.m5.known_usd * 12 if self.m5.any_priced else None


@dataclass(frozen=True)
class Session:
    bucket: str
    source: str
    model: str
    key: str
    last: float
    m5: Window
    h1: Window
    history: tuple[int, ...]
    today: Window = Window()


@dataclass(frozen=True)
class ModelRow:
    bucket: str
    model: str
    today: Window
    tpm: float


@dataclass(frozen=True)
class Block:
    """Current 5-hour usage block (ccusage/Tokenwatch convention: opens at the clock hour of its first event)."""

    start: float
    end: float
    first: float
    win: Window

    def elapsed_h(self, now: float) -> float:
        return max(0.0, (now - self.first) / 3600)

    def projected(self, now: float) -> tuple[float, float | None] | None:
        """(tokens, known USD) at block end at the current average rate; None until 5 minutes of data."""
        el = self.elapsed_h(now)
        if el < 5 / 60:
            return None
        left = max(0.0, (self.end - now) / 3600)
        tok = self.win.tokens + self.win.tokens / el * left
        usd = self.win.known_usd + self.win.known_usd / el * left if self.win.any_priced else None
        return tok, usd


@dataclass(frozen=True)
class LimitRow:
    """One plan-limit window as the provider last reported it."""

    provider: str
    label: str
    used_pct: float | None
    resets_at: float | None
    projected_pct: float | None  # linear projection to the reset (Tokenwatch limit_pace)
    source: str  # where the reading came from and how old it is


def current_block(rows, now: float) -> Block | None:
    end = None
    start = first = None
    members: list = []
    for r in rows:
        if end is None or r.ts >= end:
            local = datetime.fromtimestamp(r.ts).astimezone().replace(minute=0, second=0, microsecond=0)
            start, first = local.timestamp(), r.ts
            end = start + 5 * 3600
            members = []
        members.append(r)
    if end is None or now >= end:
        return None
    return Block(start, end, first, summarize(members))


@dataclass(frozen=True)
class UsageSnapshot:
    status: str  # "unavailable" | "indexing" | "ready"
    reason: str = ""
    total: Burn | None = None
    buckets: dict = field(default_factory=dict)  # bucket -> Burn
    history: tuple = ()  # per-minute total tokens, oldest first (HIST_MIN points)
    fresh_history: tuple = ()  # same minutes, excluding cache reads
    history_start: float = 0.0  # epoch of the first minute bucket
    day_start: float = 0.0  # local midnight
    bucket_history: dict = field(default_factory=dict)
    sessions: tuple = ()
    models: tuple = ()
    last_event: float | None = None
    cursor_age: float | None = None  # seconds since Cursor cache was written
    prices: str = "none"  # "loaded" | "none" | "invalid"
    malformed: int = 0
    sources: tuple = ()  # journal sources being watched
    block: Block | None = None
    daily: tuple = ()  # (local date, Window) for days before today, oldest first; empty until the first scan
    limits: tuple = ()  # LimitRow
    limit_notes: tuple = ()  # (provider, status line) when a provider has no windows


class UsageModel:
    """Window arithmetic over normalized rows (pure; tested directly)."""

    def __init__(self):
        self.rows: list[Row] = []
        self.ts: list[float] = []

    def set_rows(self, rows: list[Row]) -> None:
        self.rows = sorted(rows, key=lambda r: r.ts)
        self.ts = [r.ts for r in self.rows]

    def _since(self, t: float) -> list[Row]:
        return self.rows[bisect.bisect_left(self.ts, t):]

    def snapshot(self, now: float, **extra) -> UsageSnapshot:
        local = datetime.fromtimestamp(now).astimezone()
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        today = self._since(midnight)
        h1 = self._since(now - 3600)
        m5 = self._since(now - 300)

        def burn(pred) -> Burn:
            return Burn(summarize(r for r in m5 if pred(r)), summarize(r for r in h1 if pred(r)),
                        summarize(r for r in today if pred(r)))

        total = burn(lambda r: True)
        buckets = {b: burn(lambda r, b=b: r.bucket == b) for b in BUCKETS}
        # Wall-clock minutes: buckets stay put between ticks; the last one is the current, partial minute.
        hist = [0] * HIST_MIN
        fresh_hist = [0] * HIST_MIN
        bhist = {b: [0] * HIST_MIN for b in BUCKETS}
        start = (now // 60) * 60 - (HIST_MIN - 1) * 60
        for r in h1:
            i = int((r.ts - start) // 60)
            if 0 <= i < HIST_MIN:
                hist[i] += r.total
                fresh_hist[i] += r.fresh
                if r.bucket in bhist:
                    bhist[r.bucket][i] += r.total
        # Unidentified events count toward provider totals, not a fake session.
        grouped: dict[tuple[str, str, str], list[Row]] = {}
        for r in self._since(min(midnight, now - 3600)):  # every session active today or in the last hour
            if r.session:
                grouped.setdefault((r.bucket, r.source, r.session), []).append(r)
        sessions = []
        for key, events in sorted(grouped.items(), key=lambda item: item[1][-1].ts, reverse=True)[:SESSIONS_MAX]:
            bucket, source, session = key
            last = events[-1]
            minutes = [0] * HIST_MIN
            for event in events:
                i = int((event.ts - start) // 60)
                if 0 <= i < HIST_MIN:
                    minutes[i] += event.total
            sessions.append(Session(bucket, source, last.model, short_key(session), last.ts,
                                    summarize(r for r in events if r.ts >= now - 300),
                                    summarize(r for r in events if r.ts >= now - 3600), tuple(minutes),
                                    summarize(r for r in events if r.ts >= midnight)))
        groups: dict[tuple, list[Row]] = {}
        for r in today:
            groups.setdefault((r.bucket, r.model), []).append(r)
        models = sorted((ModelRow(b, m, summarize(rs), sum(r.total for r in rs if r.ts >= now - 300) / 5)
                         for (b, m), rs in groups.items()), key=lambda x: -x.today.tokens)
        return UsageSnapshot(
            status=extra.pop("status", "ready"), total=total, buckets=buckets, history=tuple(hist),
            fresh_history=tuple(fresh_hist), history_start=start, day_start=midnight,
            bucket_history={b: tuple(v) for b, v in bhist.items()},
            sessions=tuple(sessions), models=tuple(models), block=current_block(self.rows, now),
            last_event=self.ts[-1] if self.ts else None, **extra)


def to_row(tw, source: str, ev, prices) -> Row:
    est = None
    if ev.cost is None and prices:
        est = tw.event_cost(ev, prices)
    fresh = ev.tok.total - ev.tok.cache_read
    return Row(ev.ts.timestamp(), ev.provider, source, ev.model or "unknown", ev.tok.total, fresh, ev.cost, est,
               ev.session or ev.conv or "")


class UsageService:
    """Background producer of UsageSnapshot. The UI only ever reads `self.snapshot`."""

    def __init__(self, tokenwatch: Path | None = None, clock=time.time):
        self.path = tokenwatch
        self.clock = clock
        self.tw = None
        self.indexer: JournalIndexer | None = None
        self.snapshot = UsageSnapshot("indexing", "reading local journals")
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.model = UsageModel()
        self.prices = None
        self.price_state = "none"
        self.stats: dict[str, tuple | None] = {}
        self.cursor_synced: list = []
        self.cursor_live: list = []
        self.cursor_events: list = []
        self.cursor_merged_at = 0.0
        self.journal_version = -1
        self.dirty = True
        self.last_poll = 0.0
        self.limits: tuple = ()
        self.limit_notes: tuple = ()
        self.daily: tuple = ()
        self.history_limits: dict = {}  # Codex snapshots from older rollouts than the live index covers

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="usage", daemon=True)
        self.thread.start()
        threading.Thread(target=self._history_loop, name="usage-history", daemon=True).start()

    def _history_loop(self) -> None:
        while not self.stats and not self.stop.is_set():  # wait for setup() and the first file poll (prices, cursor)
            if self.snapshot.status == "unavailable":
                return
            self.stop.wait(0.5)
        if self.tw is local_usage:
            return
        while not self.stop.is_set():
            try:
                self.daily, self.history_limits = self.scan_history(self.clock())
            except Exception:  # noqa: BLE001 - foreign parsers; pace is optional, the live view must keep running
                pass
            self.stop.wait(HISTORY_EVERY)

    def scan_history(self, now: float) -> tuple[tuple, dict]:
        """Per-day totals for the last 30 days before today, read through Tokenwatch's own log cache in memory
        only: changed files are parsed but the cache file is never written (no LogCache.save)."""
        tw = self.tw
        cache = tw.LogCache(tw.log_cache_path())
        local = datetime.fromtimestamp(now).astimezone()
        midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
        floor = midnight - timedelta(days=HISTORY_DAYS - 1)
        limits: dict = {}
        roots = dict(journal_roots(tw))
        events = [("claude", e) for e in tw.load_claude(root=roots["claude"], cache=cache)]
        events += [("codex", e) for e in tw.load_codex(root=roots["codex"], cache=cache, limits_out=limits)]
        for src in ("omp", "antler"):
            if roots[src].is_dir():
                events += [(src, e) for e in tw.load_omp(root=roots[src])]
        events += [("cursor", e) for e in self.cursor_synced]
        days: dict = {}
        for src, ev in events:
            if floor <= ev.ts < midnight:
                days.setdefault(ev.ts.astimezone().date(), []).append(to_row(tw, src, ev, self.prices))
        return tuple((d, summarize(rows)) for d, rows in sorted(days.items())), limits

    def close(self) -> None:
        self.stop.set()
        if self.indexer is not None:
            self.indexer.close()
        if self.thread is not None:
            self.thread.join(timeout=3)

    def setup(self) -> bool:
        tw, reason = load_tokenwatch(self.path)
        if tw is None and self.path is not None:
            self.snapshot = UsageSnapshot("unavailable", f"Tokenwatch {reason} · --tokenwatch PATH")
            return False
        self.tw = tw if tw is not None else local_usage
        self.indexer = JournalIndexer(self.tw, journal_roots(self.tw))
        return True

    def _run(self) -> None:
        if not self.setup():
            return
        assert self.indexer is not None
        self.indexer.start()
        while not self.stop.is_set():
            self.tick()
            self.stop.wait(1.0 - (time.time() % 1.0))

    def _stat(self, path: Path) -> tuple | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return (st.st_ino, st.st_size, st.st_mtime_ns)

    def price_path(self) -> Path:
        return Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "tokenwatch" / "prices.json"

    def poll_files(self, now: float) -> None:
        tw = self.tw
        if tw is local_usage:
            self.stats = {"cache": None}
            return
        paths = {"cache": tw.cursor_cache_path(), "live": tw.cursor_live_path(), "prices": self.price_path()}
        cur = {k: self._stat(p) for k, p in paths.items()}
        first = not self.stats
        if first or cur["prices"] != self.stats.get("prices"):
            try:
                self.prices = tw.load_prices_optional(None)
                self.price_state = "loaded" if self.prices else "none"
            except SystemExit:
                self.prices, self.price_state = None, "invalid"
            self.dirty = True
        remerge = False
        if first or cur["cache"] != self.stats.get("cache"):
            self.cursor_synced = tw.cursor_load_events(cookie=None, sync=False, warn=False, live=False) if cur["cache"] else []
            remerge = True
        if first or cur["live"] != self.stats.get("live"):
            self.cursor_live = tw.load_cursor_live_records(datetime.fromtimestamp(now, timezone.utc)) if cur["live"] else []
            remerge = True
        if remerge or now - self.cursor_merged_at >= CURSOR_REMERGE:
            nowdt = datetime.fromtimestamp(now, timezone.utc)
            floor = min(window_floor(nowdt), nowdt - CURSOR_LOOKBACK)
            synced = [e for e in self.cursor_synced if e.ts >= floor]
            self.cursor_events = [e for e in tw.merge_cursor_with_live(synced, self.cursor_live, nowdt)
                                  if e.ts >= window_floor(nowdt)]
            self.cursor_merged_at = now
            self.dirty = True
        self.stats = cur
        self.limits, self.limit_notes = self.read_limits(now)

    def read_limits(self, now: float) -> tuple[tuple, tuple]:
        """Plan-limit windows from local files only: Claude statusline cache, Codex rollout logs, Cursor summary
        cache. Nothing here contacts a provider (`cookie=None`, `sync=False`)."""
        tw = self.tw
        nowdt = datetime.fromtimestamp(now, timezone.utc)
        readers = []
        if hasattr(tw, "_claude_limits") and hasattr(tw, "load_claude_limits"):
            readers.append(lambda: tw._claude_limits(tw.load_claude_limits(), nowdt))
        if hasattr(tw, "_codex_limits") and self.indexer is not None:
            def codex():
                snaps = dict(self.history_limits)
                for lid, snap in self.indexer.codex_limits().items():
                    if lid not in snaps or snap["ts"] > snaps[lid]["ts"]:
                        snaps[lid] = snap
                return tw._codex_limits(snaps, nowdt)
            readers.append(codex)
        if hasattr(tw, "_cursor_limits") and hasattr(tw, "cursor_summary_load"):
            readers.append(lambda: tw._cursor_limits(tw.cursor_summary_load(cookie=None, sync=False, warn=False), nowdt))
        rows, notes = [], []
        for read in readers:
            try:
                pl = read()
            except Exception:  # noqa: BLE001 - foreign module; a bad cache must not break the monitor
                continue
            if not pl.windows:
                notes.append((pl.provider, pl.status))
            for w in pl.windows:
                pace = None
                if hasattr(tw, "limit_pace"):
                    try:
                        pace = tw.limit_pace(w, nowdt)
                    except Exception:  # noqa: BLE001
                        pace = None
                rows.append(LimitRow(pl.provider, w.label, w.used_pct,
                                     w.resets_at.timestamp() if w.resets_at else None,
                                     pace[0] if pace else None, pl.status))
        return tuple(rows), tuple(notes)

    def tick(self) -> None:
        now = self.clock()
        if now - self.last_poll >= FILE_POLL or not self.stats:
            self.poll_files(now)
            self.last_poll = now
        assert self.indexer is not None
        version, events = self.indexer.events()
        if version != self.journal_version or self.dirty:
            floor = window_floor(datetime.fromtimestamp(now).astimezone())
            rows = [to_row(self.tw, src, ev, self.prices) for src, ev in events if ev.ts >= floor]
            rows += [to_row(self.tw, "cursor", ev, self.prices) for ev in self.cursor_events]
            self.model.set_rows(rows)
            self.journal_version, self.dirty = version, False
        cache = self.stats.get("cache")
        self.snapshot = self.model.snapshot(
            now, status="indexing" if self.indexer.indexing else "ready",
            limits=self.limits, limit_notes=self.limit_notes, daily=self.daily,
            cursor_age=(now - cache[2] / 1e9) if cache else None, prices=self.price_state,
            malformed=self.indexer.malformed(), sources=tuple(s for s, r in self.indexer.roots if os.path.isdir(r)))
