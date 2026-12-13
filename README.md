# agenttop

A btop-style terminal monitor for macOS that puts system load, local and cloud AI agents, and live token
burn/spend on one screen.

```
uv sync --locked
uv run agenttop              # interactive dashboard
uv run agenttop --once       # one plain-text screen (default when not attached to a TTY)
uv run agenttop --offline    # never contact cloud providers
uv run agenttop --tokenwatch /abs/path/tokenwatch.py
```

Keep the agenthealth checkout at `../agenthealth` for the local uv dependency. The Agents view (3) shows session health for Claude and Codex requests in the last five minutes.

Requires macOS, Python 3.14 (via `uv`) and, for token burn, a local
Tokenwatch checkout at `~/Projects/tokenwatch/tokenwatch.py`.

## Panels

| Panel | Contents |
|---|---|
| ¹ cpu | Total CPU braille graph mirrored with GPU utilization, per-core sparklines, CPU/GPU die temperature, system power, load average, fan RPM, battery, uptime |
| mem | Used / available / wired memory, swap, data volume |
| net | `en*` links with a routable address: down/up graph, current and peak rates, totals, disk read/write |
| ⁴ token burn | Per-minute tokens over the last hour, 5-minute tokens/min, fresh tokens/min (no cache reads), equivalent $/hr, last hour and today, per Tokenwatch bucket |
| ² proc | All readable processes with CPU sparkline, threads, user, RSS and the agent tree each belongs to |
| ³ agents | Local agent clients and services (self vs tree CPU), cloud jobs, recently metered sessions |

Views: `1` overview, `2` processes, `3` agents with a per-agent process tree, `4` usage by provider and model, `5` or `f` fans and thermals.
Keys: `↑↓`/`j k` select, `Tab` switches the overview list, `s` CPU/RSS sort, `/` filter, `Esc` clear, `?` help, `q` quit.

Click the top-right `-` / `+` or press those keys to change the system sampling interval in 100 ms steps. Click the number or press `o` to type a value and press Enter. Faster refresh uses more CPU.

Click Menu or press `m` for Options, Fans & thermals, Help and Quit. In Options, click tabs and arrows, or use `Tab` to change pages, `↑↓` to select a row, `←→` to change it, and `Esc` to close. Changes last for the session.

- **Display:** Refresh ranges from 100–10000 ms. `<` / `>` also adjust it. This changes the system sample rate, not sensor, journal or cloud polling. Choose Default, Glacier, Ember or Orchid on 256-color terminals. Auto-scale CPU/GPU independently, or press `a` for ASCII.
- **Layout:** `l` cycles balanced, tall processes, tall agents, stacked full-width lists, lists without burn, telemetry without lists, and Studio with charts on the left and tables on the right. `[` / `]` resize columns, `{` / `}` resize CPU, and `0` resets the layout. Below 80×24 the overview becomes a scrollable summary.
- **Fans:** Click Fans or press `5` to see Apple SMC access status, fan RPM, die temperatures and system power. Use `↑↓` to select a fan. Sensors sample every two seconds. Monitoring is read-only; macOS controls fan speeds.
- **Agents:** `p` moves metered sessions above local processes. Sort the 20 most recent sessions by recency, five-minute token pace or known hourly spend. View `3` at 100 columns or wider shows the selected session's minute history, cache-read share, fresh tokens, event count and price coverage. The header is the overall rate, not a sum of visible rows. `$/hr` extrapolates the last five minutes; `1h $` covers the actual trailing hour.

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
(`~/.omp/agent/sessions`) and Antler (`~/.antler/harness/agent/sessions`, override `AGENTTOP_ANTLER_SESSIONS`).
Cursor usage is read from Tokenwatch's local cache and live file; agenttop never triggers a Cursor sync.

## Cloud agents (opt-in)

Remote jobs without a local PID are listed when a dedicated read-only token is exported:

| Variable | Source |
|---|---|
| `AGENTTOP_CURSOR_API_KEY` | Cursor Cloud Agents (`GET /v1/agents`) |
| `AGENTTOP_GITHUB_TOKEN` | GitHub Copilot agent tasks; token needs *Agent tasks: read* |

Only provider, ID, state and timestamps are kept. Polls every 30 s, backs off on errors, pauses on 401/403.
Existing CLI logins, keychains and browser cookies are never read.

## Development

```
uv run --locked python -m unittest discover -s tests -v
```
