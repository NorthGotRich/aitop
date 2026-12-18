"""Metadata-only primitives for the bundled journal reader. No network or pricing."""
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path


@dataclass(frozen=True)
class Tok:
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0

    @property
    def total(self):
        return self.input + self.cache_read + self.cache_write + self.output


@dataclass(frozen=True)
class Event:
    provider: str
    ts: datetime
    model: str
    tok: Tok
    session: str | None
    cwd: str | None = None
    cost: float | None = None
    conv: str | None = None


def parse_ts(value):
    try:
        if isinstance(value, str):
            return datetime.fromisoformat(value).astimezone()
        if type(value) in (int, float):
            return datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
    except (ValueError, OSError, OverflowError):
        pass
    return None


def _int(value):
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _home(variable, folder):
    return Path(os.environ.get(variable) or Path.home() / folder).expanduser()


def claude_root():
    return _home('CLAUDE_CONFIG_DIR', '.claude') / 'projects'


def codex_root():
    return _home('CODEX_HOME', '.codex') / 'sessions'


def omp_home():
    override = os.environ.get('TOKENWATCH_OMP_HOME')
    return Path(override).expanduser() if override else _home('OMP_HOME', '.omp')


def codex_rollout_id(path):
    return path.name.removesuffix('.zst').removesuffix('.jsonl')


def _omp_usage_event(usage, api, model, timestamp, session, cwd):
    if not isinstance(usage, dict) or (ts := parse_ts(timestamp)) is None:
        return None
    key = api.lower().replace('_', '-') if isinstance(api, str) else ''
    model = model if isinstance(model, str) and model else 'unknown'
    name = model.lower()
    if key in ('anthropic', 'claude') or name.startswith('claude'):
        bucket = 'claude'
    elif key in ('openai', 'openai-codex', 'codex') or name.startswith(('gpt', 'o1', 'o3', 'o4', 'codex')):
        bucket = 'codex'
    elif key == 'cursor' or 'composer' in name:
        bucket = 'cursor'
    else:
        return None  # don't attribute unsupported providers to an unrelated account
    tok = Tok(*(_int(usage.get(k)) for k in ('input', 'cacheRead', 'cacheWrite', 'output')))
    costs = usage.get('cost')
    total = costs.get('total') if isinstance(costs, dict) else None
    cost = float(total) if type(total) in (int, float) and 0 <= total < float('inf') else None
    if tok.total or cost is not None:
        return Event(bucket, ts, model, tok, session, cwd, cost)
    return None
