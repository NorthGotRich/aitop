"""Live plan limits per provider, opt-in from Options › accounts.

Each provider reads one credential, either reused from the provider's own app login ("app") or a token
the user pasted ("token", kept in the macOS Keychain under service "aitop"). Nothing is refreshed,
rewritten or cached on disk: an expired app login is reported, and the user re-opens that app.

The Claude, Codex, Cursor and Copilot endpoints are the internal ones their own apps call; they are not
public APIs and may change. OpenRouter's key endpoint is documented. Custom providers come from
`custom_limits` in config.json (see README).
"""
from __future__ import annotations

import base64
import json
import os
import subprocess
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

from .cloud import HTTPFailure, _check, https_get

KEYCHAIN_SERVICE = "aitop"
MIN_GAP = 5.0  # never ask one provider more often than this, even when nudged by local activity
BACKOFF_MAX = 300.0
PACE_MIN_ELAPSED = 0.1  # no projection until a tenth of the window has passed


# ------------------------------------------------------------------ keychain

def _security(*args: str, stdin: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(["/usr/bin/security", *args], input=stdin, capture_output=True, text=True, timeout=10)


def keychain_get(account: str, service: str = KEYCHAIN_SERVICE) -> str | None:
    try:
        r = _security("find-generic-password", "-s", service, "-a", account, "-w")
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.rstrip("\n") or None if r.returncode == 0 else None


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def keychain_set(account: str, secret: str, service: str = KEYCHAIN_SERVICE) -> bool:
    """Store via `security -i` on stdin so the secret never appears in a process argument list."""
    if not secret or "\n" in secret:
        return False
    cmd = f"add-generic-password -U -s {_quote(service)} -a {_quote(account)} -w {_quote(secret)}\n"
    try:
        r = _security("-i", stdin=cmd)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0 and keychain_get(account, service) == secret


def keychain_delete(account: str, service: str = KEYCHAIN_SERVICE) -> None:
    try:
        _security("delete-generic-password", "-s", service, "-a", account)
    except (OSError, subprocess.SubprocessError):
        pass


# ------------------------------------------------------------------ data

@dataclass(frozen=True)
class Window:
    label: str
    used_pct: float | None
    resets_at: float | None = None  # epoch seconds
    length_s: float | None = None
    detail: str = ""

    def projected(self, now: float) -> float | None:
        """Linear projection of % used at reset; None while the window is too young to say."""
        if self.used_pct is None or not self.length_s or not self.resets_at or self.used_pct <= 0:
            return None
        elapsed = self.length_s - (self.resets_at - now)
        if not 0 < elapsed <= self.length_s or elapsed / self.length_s < PACE_MIN_ELAPSED:
            return None
        return self.used_pct * self.length_s / elapsed


@dataclass(frozen=True)
class Reading:
    provider: str
    status: str  # "off" | "connecting" | "live" | "stale" | "error"
    windows: tuple = ()
    plan: str = ""
    notes: tuple = ()
    fetched_at: float | None = None
    error: str = ""
    mode: str = "off"


class LoginError(Exception):
    """Credential missing or rejected; the message is shown to the user and never contains the secret."""


def _when(v) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) / (1000 if v > 1e12 else 1) if v > 0 else None
    if isinstance(v, str) and v:
        if v.strip().isdigit():
            return _when(int(v.strip()))
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return None
        return (dt if dt.tzinfo else dt.astimezone()).timestamp()
    return None


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v)
        except ValueError:
            return None
    return None


def _get(url: str, headers: dict, get=https_get) -> dict:
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise LoginError("only https:// endpoints are allowed")
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    status, hdrs, body = get(parts.hostname, path, {"User-Agent": "aitop", "Accept": "application/json", **headers})
    return _check(status, hdrs, body, time.time())


# ------------------------------------------------------------------ providers

class Provider:
    name = ""
    label = ""
    app_hint = ""  # where an existing login is read from; "" when there is none to reuse
    min_gap = MIN_GAP  # seconds between requests, however often the poller is nudged
    token_hint = ""  # what to paste
    endpoint = ""

    def app_credential(self) -> str | None:
        return None

    def fetch(self, cred: str, get=https_get) -> tuple[tuple, str, tuple]:
        """(windows, plan, notes)."""
        raise NotImplementedError


class Claude(Provider):
    name, label = "claude", "Claude"
    min_gap = 60.0  # api.anthropic.com/api/oauth/usage answers 429 when polled every few seconds
    app_hint = "Claude Code login (Keychain item \"Claude Code-credentials\")"
    token_hint = "Claude OAuth access token (sk-ant-oat…)"
    endpoint = "https://api.anthropic.com/api/oauth/usage"
    LABELS = {"five_hour": ("5-hour", 18000), "seven_day": ("7-day", 604800), "seven_day_opus": ("7-day Opus", 604800),
              "seven_day_sonnet": ("7-day Sonnet", 604800), "seven_day_oauth_apps": ("7-day apps", 604800)}

    def app_credential(self) -> str | None:
        raw = keychain_get(os.environ.get("USER", ""), "Claude Code-credentials")
        if raw is None:  # the item's account is the login name; fall back to any account
            try:
                r = _security("find-generic-password", "-s", "Claude Code-credentials", "-w")
                raw = r.stdout.strip() if r.returncode == 0 else None
            except (OSError, subprocess.SubprocessError):
                raw = None
        if raw is None:
            path = Path(os.environ.get("CLAUDE_CONFIG_DIR", Path.home() / ".claude")) / ".credentials.json"
            try:
                raw = path.read_text()
            except OSError:
                return None
        try:
            oauth = json.loads(raw)["claudeAiOauth"]
        except (ValueError, KeyError, TypeError):
            return None
        exp = _when(oauth.get("expiresAt"))
        if exp is not None and exp < time.time():
            raise LoginError("Claude Code login expired; open Claude Code once to refresh it")
        return oauth.get("accessToken") or None

    def fetch(self, cred, get=https_get):
        d = _get(self.endpoint, {"Authorization": f"Bearer {cred}", "anthropic-beta": "oauth-2025-04-20"}, get)
        windows = []
        for key, v in d.items():
            if not isinstance(v, dict):
                continue
            pct = _num(v.get("utilization"))
            used, limit = _num(v.get("used_dollars")), _num(v.get("limit_dollars"))
            detail = f"${used:,.2f} of ${limit:,.2f}" if used is not None and limit else ""
            if pct is None and used is not None and limit:
                pct = 100 * used / limit
            if pct is None:
                continue
            label, length = self.LABELS.get(key, (key.replace("_", " "), None))
            if v.get("locked_reason"):
                detail = f"locked: {v['locked_reason']}"
            windows.append(Window(label, pct, _when(v.get("resets_at")), length, detail))
        return tuple(windows), "", ()


class Codex(Provider):
    name, label = "codex", "Codex"
    app_hint = "Codex CLI login (~/.codex/auth.json)"
    token_hint = "ChatGPT access token, optionally followed by a space and the account id"
    endpoint = "https://chatgpt.com/backend-api/wham/usage"

    def app_credential(self) -> str | None:
        home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        try:
            tokens = json.loads((home / "auth.json").read_text()).get("tokens") or {}
        except (OSError, ValueError, AttributeError):
            return None
        tok = tokens.get("access_token")
        return f"{tok} {tokens.get('account_id') or ''}".strip() if tok else None

    def fetch(self, cred, get=https_get):
        tok, _, account = cred.partition(" ")
        headers = {"Authorization": f"Bearer {tok}"}
        if account:
            headers["ChatGPT-Account-Id"] = account
        d = _get(self.endpoint, headers, get)
        windows = []
        for group, suffix in (("rate_limit", ""), ("code_review_rate_limit", " review")):
            rl = d.get(group)
            if not isinstance(rl, dict):
                continue
            for key in ("primary_window", "secondary_window"):
                w = rl.get(key)
                if not isinstance(w, dict) or _num(w.get("used_percent")) is None:
                    continue
                length = _num(w.get("limit_window_seconds"))
                label = _span(length) + suffix
                windows.append(Window(label, _num(w["used_percent"]), _when(w.get("reset_at")), length))
        notes = []
        cr = d.get("credits")
        if isinstance(cr, dict):
            if cr.get("unlimited"):
                notes.append("credits unlimited")
            elif cr.get("has_credits"):
                notes.append(f"credits {cr.get('balance')}")
        if isinstance(d.get("rate_limit"), dict) and d["rate_limit"].get("limit_reached"):
            notes.append("limit reached")
        return tuple(windows), str(d.get("plan_type") or ""), tuple(notes)


class Cursor(Provider):
    name, label = "cursor", "Cursor"
    app_hint = "Tokenwatch's Cursor cookie (CURSOR_SESSION_TOKEN or ~/.config/tokenwatch/cursor_token)"
    token_hint = "WorkosCursorSessionToken cookie value from cursor.com (DevTools › Application › Cookies)"
    endpoint = "https://cursor.com/api/usage-summary"

    def app_credential(self) -> str | None:
        raw = os.environ.get("CURSOR_SESSION_TOKEN", "")
        if not raw.strip():
            base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
            try:
                raw = (base / "tokenwatch" / "cursor_token").read_text()
            except OSError:
                return None
        raw = raw.strip()
        if raw.startswith("WorkosCursorSessionToken="):
            raw = raw.split("=", 1)[1].split(";", 1)[0]
        return raw or None

    def fetch(self, cred, get=https_get):
        d = _get(self.endpoint, {"Cookie": f"WorkosCursorSessionToken={cred}", "Origin": "https://cursor.com",
                                 "Referer": "https://cursor.com/dashboard"}, get)
        start, end = _when(d.get("billingCycleStart")), _when(d.get("billingCycleEnd"))
        length = end - start if start and end else None
        ind = d.get("individualUsage") if isinstance(d.get("individualUsage"), dict) else {}
        plan = ind.get("plan") if isinstance(ind.get("plan"), dict) else {}
        windows = []
        for key, label in (("totalPercentUsed", "cycle total"), ("autoPercentUsed", "cycle Auto"),
                           ("apiPercentUsed", "cycle API")):
            if _num(plan.get(key)) is not None:
                windows.append(Window(label, _num(plan[key]), end, length))
        notes = []
        if plan.get("used") is not None and plan.get("limit") is not None:
            notes.append(f"pool ${_num(plan['used']) / 100:,.2f} of ${_num(plan['limit']) / 100:,.2f}")
        od = ind.get("onDemand") if isinstance(ind.get("onDemand"), dict) else {}
        if od.get("enabled"):
            cap = f" of ${_num(od['limit']) / 100:,.2f}" if _num(od.get("limit")) is not None else ""
            notes.append(f"on-demand ${(_num(od.get('used')) or 0) / 100:,.2f}{cap}")
        if d.get("isUnlimited"):
            notes.append("unlimited")
        return tuple(windows), str(d.get("membershipType") or ""), tuple(notes)


class Copilot(Provider):
    name, label = "copilot", "GitHub Copilot"
    app_hint = "GitHub CLI login (gh auth token)"
    token_hint = "GitHub token with Copilot access"
    endpoint = "https://api.github.com/copilot_internal/user"

    def app_credential(self) -> str | None:
        for gh in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh"):
            if os.path.exists(gh):
                try:
                    r = subprocess.run([gh, "auth", "token"], capture_output=True, text=True, timeout=10)
                except (OSError, subprocess.SubprocessError):
                    return None
                return r.stdout.strip() or None if r.returncode == 0 else None
        return None

    def fetch(self, cred, get=https_get):
        d = _get(self.endpoint, {"Authorization": f"token {cred}"}, get)
        reset = _when(d.get("quota_reset_date_utc") or d.get("quota_reset_date"))
        windows = []
        snaps = d.get("quota_snapshots") if isinstance(d.get("quota_snapshots"), dict) else {}
        for key, v in snaps.items():
            if not isinstance(v, dict) or v.get("unlimited") or _num(v.get("percent_remaining")) is None:
                continue
            left, total = _num(v.get("remaining")), _num(v.get("entitlement"))
            detail = f"{total - left:.0f} of {total:.0f}" if left is not None and total else ""
            windows.append(Window(f"month {key.replace('_', ' ')}", 100 - _num(v["percent_remaining"]), reset,
                                  30 * 86400, detail))
        return tuple(windows), str(d.get("copilot_plan") or d.get("access_type_sku") or ""), ()


class OpenRouter(Provider):
    name, label = "openrouter", "OpenRouter"
    token_hint = "OpenRouter API key (sk-or-…)"
    endpoint = "https://openrouter.ai/api/v1/key"

    def fetch(self, cred, get=https_get):
        d = _get(self.endpoint, {"Authorization": f"Bearer {cred}"}, get).get("data") or {}
        usage, limit = _num(d.get("usage")), _num(d.get("limit"))
        windows = []
        if usage is not None and limit:
            windows.append(Window("key credit", 100 * usage / limit, None, None, f"${usage:,.2f} of ${limit:,.2f}"))
        notes = [f"used ${usage:,.2f}"] if usage is not None and not limit else []
        for k, label in (("usage_daily", "today"), ("usage_monthly", "month")):
            if _num(d.get(k)) is not None:
                notes.append(f"{label} ${_num(d[k]):,.2f}")
        return tuple(windows), "free tier" if d.get("is_free_tier") else "", tuple(notes)


def _path(d, dotted: str):
    for part in dotted.split("."):
        if isinstance(d, list) and part.isdigit():
            d = d[int(part)] if int(part) < len(d) else None
        elif isinstance(d, dict):
            d = d.get(part)
        else:
            return None
    return d


class Custom(Provider):
    """Any JSON endpoint: {"name", "url", "header"?, "prefix"?, "windows": [{"label", "used_pct" | "used"+"limit",
    "resets_at"?, "window_s"?}]}; values are dotted paths into the response."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.name = f"custom:{spec['name']}"
        self.label = str(spec["name"])
        self.endpoint = str(spec["url"])
        self.token_hint = f"token sent as {spec.get('header', 'Authorization')}: {spec.get('prefix', 'Bearer ')}<token>"

    def fetch(self, cred, get=https_get):
        header = str(self.spec.get("header", "Authorization"))
        d = _get(self.endpoint, {header: f"{self.spec.get('prefix', 'Bearer ')}{cred}"}, get)
        windows = []
        for w in self.spec.get("windows") or []:
            if not isinstance(w, dict):
                continue
            pct = _num(_path(d, w["used_pct"])) if w.get("used_pct") else None
            if pct is None and w.get("used") and w.get("limit"):
                used, limit = _num(_path(d, w["used"])), _num(_path(d, w["limit"]))
                pct = 100 * used / limit if used is not None and limit else None
            if pct is not None:
                reset = _when(_path(d, w["resets_at"])) if w.get("resets_at") else None
                windows.append(Window(str(w.get("label", "limit")), pct, reset, _num(w.get("window_s"))))
        return tuple(windows), "", ()


BUILTIN = (Claude, Codex, Cursor, Copilot, OpenRouter)


def _span(seconds) -> str:
    if not seconds:
        return "window"
    h = seconds / 3600
    return f"{h:.0f}-hour" if h < 24 else f"{h / 24:.0f}-day" if h < 24 * 28 else "month"


def custom_providers(config_file: Path) -> list[Provider]:
    try:
        specs = json.loads(config_file.read_text()).get("custom_limits") or []
    except (OSError, ValueError, AttributeError):
        return []
    out = []
    for spec in specs if isinstance(specs, list) else []:
        if isinstance(spec, dict) and isinstance(spec.get("name"), str) and isinstance(spec.get("url"), str):
            out.append(Custom(spec))
    return out


def jwt_expiry(token: str) -> float | None:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        claims = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    except (ValueError, TypeError):
        return None
    return _num(claims.get("exp")) if isinstance(claims, dict) else None


# ------------------------------------------------------------------ service

@dataclass
class _Slot:
    provider: Provider
    mode: str = "off"
    reading: Reading | None = None
    next_at: float = 0.0
    last_try: float = 0.0
    fails: int = 0
    last_good: Reading | None = None
    nudged: bool = False


@dataclass
class LimitsService:
    """One daemon thread polls every connected provider on `refresh` seconds, sooner when nudged."""

    providers: list = field(default_factory=lambda: [cls() for cls in BUILTIN])
    get: object = https_get
    clock: object = time.time
    keychain: object = keychain_get

    def __post_init__(self):
        self.slots = {p.name: _Slot(p) for p in self.providers}
        self.refresh = 15.0
        self.cv = threading.Condition()
        self.stop = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self._run, name="limits", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.stop.set()
        with self.cv:
            self.cv.notify_all()

    def configure(self, modes: dict, refresh: float) -> None:
        """Apply Options › accounts; a changed mode polls that provider immediately."""
        with self.cv:
            self.refresh = max(MIN_GAP, float(refresh))
            changed = False
            for name, slot in self.slots.items():
                mode = modes.get(name, "off")
                if mode != slot.mode:
                    slot.mode, slot.next_at, slot.fails, slot.last_good = mode, 0.0, 0, None
                    slot.reading = Reading(name, "connecting" if mode != "off" else "off", mode=mode)
                    changed = True
            if changed:
                self.cv.notify_all()

    def nudge(self, name: str) -> None:
        """Local logs show new usage for this provider: re-read its limits soon (rate-limited by MIN_GAP)."""
        with self.cv:
            slot = self.slots.get(name)
            if slot and slot.mode != "off" and not slot.fails:
                slot.next_at = min(slot.next_at, slot.last_try + slot.provider.min_gap)
                self.cv.notify_all()

    def poll_now(self, name: str) -> None:
        with self.cv:
            slot = self.slots.get(name)
            if slot and slot.mode != "off":
                slot.next_at, slot.fails = 0.0, 0
                self.cv.notify_all()

    def snapshot(self) -> dict:
        with self.cv:
            return {n: s.reading or Reading(n, "off") for n, s in self.slots.items()}

    def credential(self, slot: _Slot) -> str:
        p = slot.provider
        if slot.mode == "app":
            cred = p.app_credential()
            if not cred:
                raise LoginError(f"no {p.app_hint or 'app login'} found")
            return cred
        cred = self.keychain(p.name)
        if not cred:
            raise LoginError("no token stored; select the row and press Enter to paste one")
        return cred

    def step(self, slot: _Slot) -> None:
        now = self.clock()
        slot.last_try = now
        p = slot.provider
        try:
            cred = self.credential(slot)
            exp = jwt_expiry(cred.split(" ")[0])
            if exp is not None and exp < now:
                raise LoginError("login token expired; sign in to the app again" if slot.mode == "app"
                                 else "pasted token expired; paste a new one")
            windows, plan, notes = p.fetch(cred, self.get)
        except LoginError as e:
            self._fail(slot, now, str(e), auth=True)
            return
        except HTTPFailure as e:
            msg = {"auth": f"login rejected (HTTP {e.status})", "rate": "rate limited by provider",
                   "transport": "network unreachable", "decode": "unexpected response",
                   "schema": "unexpected response"}.get(e.kind, f"HTTP {e.status}")
            self._fail(slot, now, msg, auth=e.kind == "auth", retry=e.retry_after)
            return
        except (KeyError, TypeError, ValueError, AttributeError):
            self._fail(slot, now, "unexpected response shape (endpoint changed?)")
            return
        reading = Reading(p.name, "live", windows, plan, notes, now, mode=slot.mode)
        slot.reading = slot.last_good = reading
        slot.fails = 0
        slot.next_at = now + max(self.refresh, p.min_gap)

    def _fail(self, slot: _Slot, now: float, msg: str, auth: bool = False, retry: float | None = None) -> None:
        slot.fails += 1
        good = slot.last_good
        if good is not None and not auth:  # keep the last numbers on screen, clearly marked stale
            slot.reading = Reading(good.provider, "stale", good.windows, good.plan, good.notes, good.fetched_at, msg,
                                   slot.mode)
        else:
            slot.reading = Reading(slot.provider.name, "error", error=msg, mode=slot.mode)
        delay = min(BACKOFF_MAX, self.refresh * 2 ** min(slot.fails, 5))
        if auth:
            delay = max(delay, 60.0)
        slot.next_at = now + max(delay, retry or 0.0)

    def _run(self) -> None:
        while not self.stop.is_set():
            with self.cv:
                now = self.clock()
                due = [s for s in self.slots.values() if s.mode != "off" and s.next_at <= now]
                if not due:
                    upcoming = [s.next_at for s in self.slots.values() if s.mode != "off"]
                    self.cv.wait(timeout=max(0.2, min(upcoming) - now) if upcoming else None)
                    continue
            for slot in due:  # network outside the lock; one provider at a time
                if self.stop.is_set():
                    return
                self.step(slot)
