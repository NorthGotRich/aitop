"""Remote-only agent jobs (no local PID): Cursor Cloud Agents and GitHub Copilot agent tasks.

Read-only HTTPS with dedicated opt-in tokens. Only provider, id, state and timestamps are retained;
names, prompts, links and artifacts in responses are discarded.
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone

TIMEOUT = 5.0
MAX_BODY = 4 * 1024 * 1024
MAX_PAGES = 5
POLL = 30.0
BACKOFF_MAX = 300.0

CURSOR_STATES = {"ACTIVE": "running", "IDLE": "idle"}
GITHUB_STATES = {"queued": "running", "in_progress": "running", "waiting_for_user": "needs input", "idle": "idle",
                 "completed": "completed", "cancelled": "cancelled", "failed": "failed", "timed_out": "failed"}


class HTTPFailure(Exception):
    def __init__(self, kind: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(kind)
        self.kind = kind  # "transport" | "decode" | "schema" | "auth" | "rate" | "http"
        self.status = status
        self.retry_after = retry_after


@dataclass(frozen=True)
class Job:
    provider: str
    id: str
    state: str
    created: datetime | None
    updated: datetime | None


@dataclass(frozen=True)
class SourceStatus:
    provider: str
    status: str  # "not configured" | "offline" | "connecting" | "live" | "stale" | "paused"
    jobs: tuple[Job, ...] = ()
    fetched_at: float | None = None  # wall clock of last good fetch
    truncated: bool = False
    detail: str = ""


def https_get(host: str, path: str, headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
    """One verified-TLS GET; no redirects followed; body capped."""
    conn = http.client.HTTPSConnection(host, timeout=TIMEOUT, context=ssl.create_default_context())
    try:
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        body = resp.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            raise HTTPFailure("decode")
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, body
    except (OSError, http.client.HTTPException) as e:
        raise HTTPFailure("transport") from e
    finally:
        conn.close()


def _ts(v) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _retry_after(headers: dict[str, str], now: float) -> float | None:
    ra = headers.get("retry-after")
    if ra and ra.strip().isdigit():
        return float(ra.strip())
    reset = headers.get("x-ratelimit-reset")
    if reset and reset.strip().isdigit():
        return max(0.0, float(reset.strip()) - now)
    return None


def _check(status: int, headers: dict[str, str], body: bytes, now: float) -> dict:
    if status == 429 or (status == 403 and headers.get("x-ratelimit-remaining") == "0"):
        raise HTTPFailure("rate", status, _retry_after(headers, now))
    if status in (401, 403):
        raise HTTPFailure("auth", status)
    if status != 200:
        raise HTTPFailure("http", status, _retry_after(headers, now))
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError) as e:
        raise HTTPFailure("decode") from e
    if not isinstance(data, dict):
        raise HTTPFailure("schema")
    return data


class Provider:
    name = ""
    env = ""

    def __init__(self, token: str, get=https_get, wall=time.time):
        self.token = token
        self.get = get
        self.wall = wall

    def fetch(self) -> tuple[list[Job], bool]:
        raise NotImplementedError

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "User-Agent": "agenttop"}


class CursorProvider(Provider):
    name = "cursor"
    env = "AGENTTOP_CURSOR_API_KEY"

    def fetch(self) -> tuple[list[Job], bool]:
        jobs: list[Job] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(MAX_PAGES):
            path = "/v1/agents?limit=100&includeArchived=false"
            if cursor:
                path += "&cursor=" + urllib.parse.quote(cursor, safe="")
            data = _check(*self.get("api.cursor.com", path, self._headers()), self.wall())
            items = data.get("items")
            if not isinstance(items, list):
                raise HTTPFailure("schema")
            for it in items:
                if not isinstance(it, dict) or not isinstance(it.get("id"), str) or not it["id"]:
                    raise HTTPFailure("schema")
                status = it.get("status")
                if status == "ARCHIVED":
                    continue
                jobs.append(Job("cursor", it["id"], CURSOR_STATES.get(status, "unknown"),
                                _ts(it.get("createdAt")), _ts(it.get("updatedAt"))))
            nxt = data.get("nextCursor")
            if not nxt:
                return jobs, False
            if not isinstance(nxt, str) or nxt in seen:
                return jobs, True
            seen.add(nxt)
            cursor = nxt
        return jobs, True


class GitHubProvider(Provider):
    name = "github"
    env = "AGENTTOP_GITHUB_TOKEN"

    def _headers(self) -> dict[str, str]:
        h = super()._headers()
        h["Accept"] = "application/vnd.github+json"
        h["X-GitHub-Api-Version"] = "2026-03-10"
        return h

    def fetch(self) -> tuple[list[Job], bool]:
        jobs: list[Job] = []
        for page in range(1, MAX_PAGES + 1):
            path = f"/agents/tasks?per_page=100&is_archived=false&page={page}"
            data = _check(*self.get("api.github.com", path, self._headers()), self.wall())
            tasks = data.get("tasks")
            if not isinstance(tasks, list):
                raise HTTPFailure("schema")
            for t in tasks:
                tid = t.get("id") if isinstance(t, dict) else None
                if isinstance(tid, int) and not isinstance(tid, bool):
                    tid = str(tid)
                if not isinstance(tid, str) or not tid:
                    raise HTTPFailure("schema")
                jobs.append(Job("github", tid, GITHUB_STATES.get(t.get("state"), "unknown"),
                                _ts(t.get("created_at")), _ts(t.get("updated_at"))))
            total = data.get("total_active_count")
            if len(tasks) < 100 or (isinstance(total, int) and len(jobs) >= total):
                return jobs, False
        return jobs, True


PROVIDERS = (CursorProvider, GitHubProvider)


class CloudSource:
    """One provider's poll loop state machine; `step()` performs one poll and returns the delay to the next."""

    def __init__(self, provider: Provider, wall=time.time):
        self.p = provider
        self.wall = wall
        self.status = SourceStatus(provider.name, "connecting")
        self.failures = 0

    def step(self) -> float | None:
        """None means: stop polling (credentials rejected)."""
        try:
            jobs, truncated = self.p.fetch()
        except HTTPFailure as e:
            prev = self.status
            if e.kind == "auth":
                self.status = SourceStatus(self.p.name, "paused", prev.jobs, prev.fetched_at, prev.truncated,
                                           f"unauthorized {e.status}")
                return None
            self.failures += 1
            delay = min(BACKOFF_MAX, POLL * 2 ** (self.failures - 1))
            if e.retry_after is not None:
                delay = max(delay, e.retry_after)
            detail = {"rate": "rate limited", "http": f"HTTP {e.status}"}.get(e.kind, e.kind + " error")
            self.status = SourceStatus(self.p.name, "stale", prev.jobs, prev.fetched_at, prev.truncated, detail)
            return delay
        self.failures = 0
        self.status = SourceStatus(self.p.name, "live", tuple(jobs), self.wall(), truncated)
        return POLL


class CloudMonitor:
    """One daemon thread per configured provider; never overlapping calls for a provider."""

    def __init__(self, offline: bool = False, environ=os.environ, get=https_get):
        self.stop = threading.Event()
        self.sources: list[CloudSource] = []
        self.idle: list[SourceStatus] = []
        self.threads: list[threading.Thread] = []
        for cls in PROVIDERS:
            token = environ.get(cls.env, "").strip()
            if offline:
                self.idle.append(SourceStatus(cls.name, "offline"))
            elif not token:
                self.idle.append(SourceStatus(cls.name, "not configured", detail=cls.env))
            else:
                self.sources.append(CloudSource(cls(token, get)))

    def start(self) -> None:
        for src in self.sources:
            t = threading.Thread(target=self._run, args=(src,), name=f"cloud-{src.p.name}", daemon=True)
            t.start()
            self.threads.append(t)

    def _run(self, src: CloudSource) -> None:
        while not self.stop.is_set():
            delay = src.step()
            if delay is None:
                return
            self.stop.wait(delay)

    def snapshot(self) -> tuple[SourceStatus, ...]:
        return tuple(s.status for s in self.sources) + tuple(self.idle)

    def close(self) -> None:
        self.stop.set()
        for t in self.threads:
            t.join(timeout=TIMEOUT + 1)
