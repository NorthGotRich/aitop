# aitop

A btop-style terminal monitor for macOS that puts system load, local and cloud AI agents, and live token
burn/spend on one screen.

```
uv sync --locked
uv run aitop              # interactive dashboard
uv run aitop --once       # one plain-text screen (default when not attached to a TTY)
uv run aitop --offline    # never contact cloud providers or limit endpoints
uv run aitop --tokenwatch /abs/path/tokenwatch.py
```

Keep the agenthealth checkout at `../agenthealth` for the local uv dependency. The Agents view (3) shows session health for Claude, Codex, OMP, and Cursor transcripts touched in the last five minutes. Cursor transcripts have no timestamps, so they do not appear in that window. Press **H** to inspect metrics, use ← and → to change sessions, ↑ and ↓ to scroll, and H or Escape to return.

Requires macOS, Python 3.14 (via `uv`) and, for token burn, a local
Tokenwatch checkout at `~/Projects/tokenwatch/tokenwatch.py`.

## Panels

| Panel | Contents |
|---|---|
| ¹ cpu | Total CPU braille graph mirrored with GPU utilization, user/system split, per-core meters and sparklines, performance/efficiency cluster temperatures, system power with adapter and battery rails, battery state, load average, GPU renderer/tiler/VRAM, uptime |
| Memory | RAM and swap histories with local percentage ranges, pressure status, wired, compressed and available memory, estimated app memory, paging rates and disk capacity |
| Network & disk | Mirrored download/upload and disk read/write histories on paired log scales. Current rates, recent peaks (in parentheses or next to `·` in narrow panels), and totals for active `en*` links |
| ⁴ Token burn | Five-minute token pace and hourly cost rate, last hour by minute, and totals for the hour and today. Wider panels compare windows, cache and provider shares |
| limits | Plan windows per provider (5-hour, weekly, billing cycle, monthly quotas): % used, projection to reset, time to reset. Live for connected accounts, otherwise from local logs |
| ² proc | All readable processes with CPU sparkline, threads, user, RSS and the agent tree each belongs to |
| ³ agents | Local agent clients and services (self vs tree CPU), cloud jobs, metered sessions active today with 5-minute pace, $/hr, today and last-hour totals |
| Session health | Recent Claude and Codex sessions, status and cause. Press `H` to inspect or hide the panel under Options › layout |
| ⁵ fans | Every SMC fan: RPM against target and rated range, history, temperatures and power |

Views: `1` overview, `2` processes, `3` agents with a per-agent process tree or session detail, `4` usage (burn, pace & limits, provider/model table), `5` or `f` fans and thermals.
Keys: `↑↓`/`j k` select, `Tab` switches the overview list, `s` CPU/RSS sort, `/` filter, `Esc` clear, `?` help, `q` quit.

Click the top-right `-` / `+` or press those keys to change the sampling interval: 50 ms steps below 0.5 s, down to 50 ms. Click the number or press `o` to type a value and press Enter. Faster refresh uses more CPU. Sensors sample every second.

Press `m` for the menu, `o` for Options. Options has tabs (general, cpu, layout, agents, accounts); `Tab` or `1`–`5` change tab, `↑↓` select, `←→` change, `Esc` closes. Every change is saved to `~/.config/aitop/config.json` (`$XDG_CONFIG_HOME` honored).

- **Themes:** Preview with `←` / `→` under Options › general. Dark: Default, Nord, Gruvbox, Dracula, Tokyo Night, Catppuccin Mocha, One Dark, Solarized Dark, Everforest, Rosé Pine, Kanagawa, Matrix, GitHub Dark, Graphite, Slate and Monochrome. Light: Paper, Solarized Light, Catppuccin Latte and GitHub Light (always paint their background). Graph symbols: braille, block or tty.
- **Layout:** `l` cycles balanced, processes, agents, stacked, lists, telemetry and studio. Every panel can be hidden in Options › layout; the rest reflow. `[` / `]` resize columns, `{` / `}` resize CPU, `0` resets.
- **Agents:** `p` moves metered sessions above local processes. When the panel is short and unfocused, services, idle sessions and unconfigured cloud sources fold into summary lines; `Tab` focuses it and shows everything.
- **Usage view:** 5-hour block with end-of-block projection; today / 7-day / 30-day pace, month-to-date and projection with a 30-day spark (Tokenwatch's log cache, read in memory only); plan limits.

## Live plan limits (opt-in)

Claude's `5h` session and `7d` weekly windows appear together under **Limits** or on `4` for usage. These are provider percentages, not the local five-hour spend block. `—` means no current reading, not 0%. If the overview is cramped, use `4` to see plan limits.

Options › accounts connects providers so their plan limits refresh live (every 5–300 s, default 15 s, plus a re-read whenever local logs show new usage for that provider, at most every 5 s; Claude at most once a minute because its endpoint rate-limits faster polling):

| Provider | App login (reused, read-only) | Or paste |
|---|---|---|
| Claude | Claude Code's Keychain item | OAuth access token |
| Codex | `~/.codex/auth.json` | ChatGPT access token [+ account id] |
| Cursor | Tokenwatch's cookie (`CURSOR_SESSION_TOKEN` / `~/.config/tokenwatch/cursor_token`) | `WorkosCursorSessionToken` cookie |
| GitHub Copilot | `gh auth token` | GitHub token |
| OpenRouter | — | API key |

`←→` picks the source, `Enter` pastes a token (stored in the macOS Keychain, service `aitop`), `d` forgets it, `r` refreshes now. Logins are never refreshed or rewritten; an expired one is reported. Claude, Codex, Cursor and Copilot use the internal endpoints their own apps call, which may change without notice. Failed reads keep the last numbers marked stale; rejected logins show an error.

Any other provider with a JSON usage endpoint can be added by hand to `config.json`:

```json
"custom_limits": [{"name": "acme", "url": "https://api.acme.dev/v1/usage", "header": "Authorization", "prefix": "Bearer ",
  "windows": [{"label": "daily", "used": "data.used", "limit": "data.limit", "resets_at": "data.reset", "window_s": 86400}]}]
```

Window values are dotted paths into the response (`used_pct`, or `used` + `limit`). It then appears in Options › accounts for a pasted token.

## Readings

- Process CPU is a share of one core (it can exceed 100%); host CPU is busy % across all cores.
- Fan RPM, temperatures and system power come from the Apple SMC, GPU utilization from IOAccelerator, both read-only through IOKit.
  An unavailable reading shows `—` or `unavailable` with a reason; it is never shown as zero.
- Agent rows show local process facts (PID, uptime, CPU, RSS, OS state), not whether a model is generating.
  Metered sessions come from usage journals and are never joined to PIDs.
- Dollar figures price tokens with your Tokenwatch price table (`~/.config/tokenwatch/prices.json`) or use
  provider-reported cost. They are token value, not invoices. Unpriced tokens mark totals `partial`/`*` and never count as $0.

## Token usage sources

Watched with native file events, consumed incrementally from the last byte offset:
Claude Code (`$CLAUDE_CONFIG_DIR/projects` or `~/.claude/projects`), Codex (`$CODEX_HOME/sessions`), omp
(`~/.omp/agent/sessions`) and Antler (`~/.antler/harness/agent/sessions`, override `AITOP_ANTLER_SESSIONS`).
Cursor usage is read from Tokenwatch's local cache and live file; aitop never triggers a Cursor sync.

## Cloud agents (opt-in)

Remote jobs without a local PID are listed when a dedicated read-only token is exported:

| Variable | Source |
|---|---|
| `AITOP_CURSOR_API_KEY` | Cursor Cloud Agents (`GET /v1/agents`) |
| `AITOP_GITHUB_TOKEN` | GitHub Copilot agent tasks; token needs *Agent tasks: read* |

Only provider, ID, state and timestamps are kept. Polls every 30 s, backs off on errors, pauses on 401/403.
Cloud agents never read existing CLI logins, keychains or browser cookies (only live plan limits do, when you opt in).

## Development

```
uv run --locked python -m unittest discover -s tests -v
```
