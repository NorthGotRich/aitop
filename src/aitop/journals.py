"""Incremental, append-only indexing of local agent usage journals.

Parsing rules mirror Tokenwatch (`_parse_claude_file`, `_parse_codex_file`, `load_omp`), but files are
consumed from a remembered byte offset so steady ticks never re-read unchanged data.
"""
from __future__ import annotations

import json
import os
import stat
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path

CHUNK = 1 << 20
MAX_PARTIAL = 8 << 20
FP_LEN = 64
DEBOUNCE_MS = 500
RECONCILE_SEC = 60.0
ABSENT_RETRY_SEC = 30.0
NEEDLES = {
    "claude": (b'"usage"',),
    "codex": (b'"session_meta"', b'"turn_context"', b'"token_count"'),
    "omp": (b'"usage"',),
    "antler": (b'"usage"',),
}


BLOCK_LOOKBACK = timedelta(hours=10)  # enough history to place the current 5-hour block's start


def window_floor(now: datetime) -> datetime:
    """Oldest timestamp any window needs: min(local midnight, start of the 5-hour block lookback)."""
    local = now.astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return min(midnight, local - BLOCK_LOOKBACK)


@dataclass
class FileState:
    source: str
    path: str
    dev: int = 0
    ino: int = 0
    offset: int = 0
    size: int = 0
    mtime_ns: int = 0
    fp: bytes = b""  # last FP_LEN bytes before `offset`
    head: bytes = b""  # first FP_LEN bytes of the file
    partial: bytearray = field(default_factory=bytearray)
    skipping: bool = False
    compressed: bool = False
    # contributions
    claude: dict = field(default_factory=dict)  # message id -> Event (insertion order = first seen)
    events: list = field(default_factory=list)
    # codex context
    session: str | None = None
    model: str = "unknown"
    prev: dict | None = None
    seen_meta: bool = False
    malformed: int = 0
    limits: dict = field(default_factory=dict)  # Codex: newest rate_limits snapshot per limit id


class JournalIndexer:
    """Owns per-file state. Thread-safe readers call `events()`; the worker thread calls the rest."""

    def __init__(self, tw, roots: list[tuple[str, Path]], now=lambda: datetime.now().astimezone()):
        self.tw = tw
        self.now = now
        seen: set[str] = set()
        self.roots: list[tuple[str, str]] = []
        for source, root in roots:
            key = os.path.realpath(root)
            if key in seen:
                continue
            seen.add(key)
            self.roots.append((source, key))  # canonical: FSEvents reports resolved paths (/private/tmp, …)
        self.files: dict[str, FileState] = {}
        self.codex_owner: dict[str, str] = {}  # rollout id -> chosen path
        self.lock = threading.Lock()
        self.version = 0
        self._flat: tuple[int, list] = (-1, [])
        self.bytes_read = 0
        self.indexing = True
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None
        self.watched: list[str] = []

    # ------------------------------------------------------------ discovery
    def source_of(self, path: str) -> str | None:
        for source, root in self.roots:
            if path.startswith(root.rstrip("/") + "/"):
                return source
        return None

    def wanted(self, path: str, source: str) -> bool:
        name = path.rsplit("/", 1)[-1]
        if name == "changes.jsonl":
            return False
        return name.endswith(".jsonl") or (
            source == "codex" and name.endswith(".jsonl.zst") and hasattr(self.tw, "_parse_codex_file")
        )

    def walk(self) -> list[str]:
        """Candidate journal paths modified inside the window (or already tracked)."""
        floor_ts = window_floor(self.now()).timestamp()
        out = []
        for source, root in self.roots:
            if not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                if self.stop.is_set():
                    return out
                for fn in filenames:
                    p = os.path.join(dirpath, fn)
                    if not self.wanted(p, source):
                        continue
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if stat.S_ISREG(st.st_mode) and (st.st_mtime >= floor_ts or p in self.files):
                        out.append(p)
        return sorted(out)

    def _codex_choice(self, path: str) -> str | None:
        """Plain rollout wins over compressed copy of the same rollout (Tokenwatch's rule)."""
        rid = self.tw.codex_rollout_id(Path(path))
        base = path[: -len(".zst")] if path.endswith(".zst") else path
        plain, zst = base, base + ".zst"
        for cand in (plain, zst):
            try:
                if stat.S_ISREG(os.lstat(cand).st_mode):
                    owner = self.codex_owner.get(rid)
                    if owner and owner != cand and owner in self.files:
                        self._drop(owner)  # rollover between plain and compressed: replace, never add
                    self.codex_owner[rid] = cand
                    return cand
            except OSError:
                continue
        self.codex_owner.pop(rid, None)
        return None

    # ------------------------------------------------------------ indexing
    def reconcile(self) -> None:
        paths = self.walk()
        live = set(paths)
        for p in list(self.files):
            if p not in live and not os.path.exists(p):
                self._drop(p)
        for p in paths:
            if self.stop.is_set():
                return
            self.update_path(p)
        self.expire()

    def expire(self) -> None:
        """Forget files that are entirely older than every window."""
        floor = window_floor(self.now())
        floor_ts = floor.timestamp()
        for p, fs in list(self.files.items()):
            if fs.mtime_ns / 1e9 < floor_ts:
                self._drop(p)

    def _drop(self, path: str) -> None:
        with self.lock:
            if self.files.pop(path, None) is not None:
                self.version += 1

    def update_path(self, path: str) -> None:
        # canonical directory, but never follow a symlink at the file itself
        path = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
        source = self.source_of(path)
        if source is None or not self.wanted(path, source):
            return
        if source == "codex":
            chosen = self._codex_choice(path)
            if chosen is None:
                self._drop(path)
                return
            if chosen != path:
                if path in self.files:
                    self._drop(path)
                path = chosen
        try:
            st = os.lstat(path)
        except OSError:
            self._drop(path)
            return
        if not stat.S_ISREG(st.st_mode):
            self._drop(path)
            return
        fs = self.files.get(path)
        if fs is None and st.st_mtime < window_floor(self.now()).timestamp():
            return
        if path.endswith(".zst"):
            if fs is not None and fs.size == st.st_size and fs.mtime_ns == st.st_mtime_ns and fs.ino == st.st_ino:
                return
            self._index_compressed(path, st)
            return
        if fs is not None and self._unchanged_append(fs, st):
            if st.st_size == fs.offset:
                fs.mtime_ns = st.st_mtime_ns
                return
            self._consume(fs, st)
            return
        fresh = FileState(source, path, dev=st.st_dev, ino=st.st_ino)
        self._consume(fresh, st, replacing=fs is not None)

    def _unchanged_append(self, fs: FileState, st) -> bool:
        """True when the bytes already consumed are still the file's prefix.

        Appends only grow a file, so a changed mtime at the same size is an in-place rewrite; a grown file
        must still carry the remembered head and the bytes just before the old end."""
        if (st.st_dev, st.st_ino) != (fs.dev, fs.ino) or st.st_size < fs.offset:
            return False
        if st.st_size == fs.offset:
            return st.st_mtime_ns == fs.mtime_ns
        if not fs.fp:
            return fs.offset == 0
        try:
            with open(fs.path, "rb") as fh:
                head = fh.read(len(fs.head))
                fh.seek(fs.offset - len(fs.fp))
                probe = fh.read(len(fs.fp))
        except OSError:
            return False
        self.bytes_read += len(probe) + len(head)
        return probe == fs.fp and head == fs.head

    def _index_compressed(self, path: str, st) -> None:
        parsed = self.tw._parse_codex_file(Path(path))
        fs = FileState("codex", path, dev=st.st_dev, ino=st.st_ino, size=st.st_size, mtime_ns=st.st_mtime_ns,
                       compressed=True)
        self.bytes_read += st.st_size
        floor = window_floor(self.now())
        if parsed is not None:
            fs.events = [replace(e, cwd=None) for e in parsed[0] if e.ts >= floor]
            fs.limits = dict(parsed[1].get("limits") or {})
        with self.lock:
            self.files[path] = fs
            self.version += 1

    def _consume(self, fs: FileState, st, replacing: bool = False) -> None:
        """Read appended bytes [offset, EOF) and fold complete lines into `fs`."""
        changed = replacing
        try:
            fh = open(fs.path, "rb")
        except OSError:
            if replacing:
                self._drop(fs.path)
            return
        floor = window_floor(self.now())
        with fh:
            fh.seek(fs.offset)
            while not self.stop.is_set():
                chunk = fh.read(CHUNK)
                if not chunk:
                    break
                self.bytes_read += len(chunk)
                fs.offset += len(chunk)
                fs.fp = (fs.fp + chunk)[-FP_LEN:]
                if len(fs.head) < FP_LEN:
                    fs.head = (fs.head + chunk)[:FP_LEN]
                start = 0
                if fs.skipping:
                    nl = chunk.find(b"\n")
                    if nl < 0:
                        continue
                    fs.skipping = False
                    start = nl + 1
                last = chunk.rfind(b"\n", start)
                if last < 0:
                    fs.partial += chunk[start:]
                else:
                    lines = bytes(fs.partial) + chunk[start:last]
                    fs.partial = bytearray(chunk[last + 1:])
                    if self._lines(fs, lines.split(b"\n"), floor):
                        changed = True
                if len(fs.partial) > MAX_PARTIAL:
                    fs.partial = bytearray()
                    fs.skipping = True
                    fs.malformed += 1
            try:
                st = os.fstat(fh.fileno())  # the file may have grown while it was read
            except OSError:
                pass
        fs.size, fs.mtime_ns = st.st_size, st.st_mtime_ns
        with self.lock:
            self.files[fs.path] = fs
            if changed:
                self.version += 1

    def _lines(self, fs: FileState, lines: list[bytes], floor: datetime) -> bool:
        needles = NEEDLES[fs.source]
        changed = False
        for raw in lines:
            if not raw or not any(n in raw for n in needles):
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                fs.malformed += 1
                continue
            if not isinstance(d, dict):
                continue
            if fs.source == "claude":
                changed |= self._claude(fs, d, floor)
            elif fs.source == "codex":
                changed |= self._codex(fs, d, floor)
            else:
                changed |= self._omp(fs, d, floor)
        return changed

    def _claude(self, fs: FileState, d: dict, floor: datetime) -> bool:
        tw = self.tw
        msg = d.get("message")
        if not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
            return False
        model = msg.get("model") or ""
        if not model or model.startswith("<"):
            return False
        ts = tw.parse_ts(d.get("timestamp"))
        if ts is None:
            return False
        u = msg["usage"]
        tok = tw.Tok(input=tw._int(u.get("input_tokens")), cache_read=tw._int(u.get("cache_read_input_tokens")),
                     cache_write=tw._int(u.get("cache_creation_input_tokens")), output=tw._int(u.get("output_tokens")))
        if tok.total <= 0:
            return False
        mid = msg.get("id") or d.get("requestId") or d.get("uuid")
        if not isinstance(mid, str) or not mid:
            mid = f"{fs.path}:{ts.isoformat()}"
        prev = fs.claude.get(mid)
        session = d.get("sessionId") or d.get("session_id") or Path(fs.path).stem
        if prev is None:
            fs.claude[mid] = tw.Event("claude", ts, model, tok, session, None)
        else:
            fs.claude[mid] = tw.Event("claude", prev.ts, model, tok, prev.session, None)
        return True

    def _codex(self, fs: FileState, d: dict, floor: datetime) -> bool:
        tw = self.tw
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        kind = d.get("type")
        if fs.session is None:
            fs.session = Path(fs.path).name.split(".jsonl")[0]
        if kind == "session_meta":
            if not fs.seen_meta:
                fs.session = p.get("id") or p.get("session_id") or fs.session
                fs.seen_meta = True
            return False
        if kind == "turn_context":
            fs.model = p.get("model") or fs.model
            return False
        if kind != "event_msg" or p.get("type") != "token_count":
            return False
        rl, rts = p.get("rate_limits"), tw.parse_ts(d.get("timestamp"))
        if isinstance(rl, dict) and rts is not None:  # Codex logs its own plan-limit usage on every response
            lid = str(rl.get("limit_id") or "codex")
            if lid not in fs.limits or rts >= fs.limits[lid]["ts"]:
                fs.limits[lid] = {"ts": rts, "rl": rl}
        info = p.get("info")
        if not isinstance(info, dict) or not isinstance(info.get("total_token_usage"), dict):
            return False
        cur = {k: tw._int(info["total_token_usage"].get(k))
               for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens", "output_tokens")}
        prev = fs.prev
        delta = cur if prev is None or any(cur[k] < prev[k] for k in cur) else {k: cur[k] - prev[k] for k in cur}
        fs.prev = cur  # consumed even when the event is outside every window
        cached = min(delta["cached_input_tokens"], delta["input_tokens"])
        tok = tw.Tok(input=delta["input_tokens"] - cached, cache_read=cached,
                     cache_write=delta["cache_write_input_tokens"], output=delta["output_tokens"])
        ts = tw.parse_ts(d.get("timestamp"))
        if ts is None or tok.total <= 0 or ts < floor:
            return False
        fs.events.append(tw.Event("codex", ts, fs.model, tok, fs.session, None))
        return True

    def _omp(self, fs: FileState, d: dict, floor: datetime) -> bool:
        tw = self.tw
        kind = d.get("type")
        session = Path(fs.path).stem
        if kind == "message":
            m = d.get("message")
            if not isinstance(m, dict) or m.get("role") != "assistant":
                return False
            ev = tw._omp_usage_event(m.get("usage") or {}, m.get("provider") or m.get("api"), m.get("model"),
                                     m.get("timestamp") or d.get("timestamp"), session, None)
        elif kind == "model_usage":
            ev = tw._omp_usage_event(d.get("usage") or {}, d.get("provider") or d.get("api"), d.get("model"),
                                     d.get("timestamp"), session, None)
        else:
            return False
        if ev is None or ev.ts < floor:
            return False
        fs.events.append(ev)
        return True

    # ------------------------------------------------------------ readers
    def events(self) -> tuple[int, list]:
        """(version, [(source, Event)]) with Claude message ids deduped: sorted first file wins."""
        with self.lock:
            if self._flat[0] == self.version:
                return self._flat
            files = sorted(self.files.items())
            version = self.version
        out = []
        seen: set[str] = set()
        for path, fs in files:
            if fs.source == "claude":
                for mid, ev in list(fs.claude.items()):
                    if mid in seen:
                        continue
                    seen.add(mid)
                    out.append(("claude", ev))
            else:
                out.extend((fs.source, ev) for ev in list(fs.events))
        out.sort(key=lambda r: r[1].ts)
        self._flat = (version, out)
        return self._flat

    def codex_limits(self) -> dict:
        """Newest Codex rate-limit snapshot per limit id across indexed rollouts."""
        out: dict = {}
        with self.lock:
            files = list(self.files.values())
        for fs in files:
            for lid, snap in fs.limits.items():
                if lid not in out or snap["ts"] > out[lid]["ts"]:
                    out[lid] = snap
        return out

    def malformed(self) -> int:
        with self.lock:
            return sum(fs.malformed for fs in self.files.values())

    # ------------------------------------------------------------ worker
    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="journals", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=3)

    def _run(self) -> None:
        from watchfiles._rust_notify import RustNotify

        while not self.stop.is_set():
            roots = [r for _, r in self.roots if os.path.isdir(r)]
            if not roots:
                self.indexing = False
                self.stop.wait(ABSENT_RETRY_SEC)
                continue
            try:
                watcher = RustNotify(roots, False, False, 300, True, True)
            except (OSError, RuntimeError):
                self.reconcile()
                self.indexing = False
                self.stop.wait(RECONCILE_SEC)
                continue
            self.watched = roots
            with watcher:
                self.reconcile()  # preexisting files, after the watch is registered
                self.indexing = False
                last = time.monotonic()
                while not self.stop.is_set():
                    wait_ms = max(100, int((RECONCILE_SEC - (time.monotonic() - last)) * 1000))
                    res = watcher.watch(DEBOUNCE_MS, 50, wait_ms, self.stop)
                    if res == "stop":
                        return
                    if isinstance(res, set):
                        for path in sorted({p for _, p in res}):
                            if self.stop.is_set():
                                return
                            self.update_path(path)
                    if time.monotonic() - last >= RECONCILE_SEC:
                        last = time.monotonic()
                        if [r for _, r in self.roots if os.path.isdir(r)] != roots:
                            break  # a root appeared or vanished: re-register
                        self.reconcile()
