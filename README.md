<p align="center">
  <img src="assets/aitop-mark.svg" width="216" height="64" alt="AITOP terminal wordmark">
</p>

<h1 align="center">aitop</h1>

<p align="center">
  <strong>One terminal for system load, coding agents, and token burn.</strong><br>
  See which processes are using your machine, which agents own them, and how quickly configured providers are burning tokens. Built for macOS, with a Windows system-monitoring preview.
</p>

<p align="center">
  <a href="#quick-start"><img src="https://img.shields.io/badge/macOS-native-2384b6" alt="Native macOS support"></a>
  <a href="#platform-support"><img src="https://img.shields.io/badge/Windows-x64_preview-536f91" alt="Windows x64 preview"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/Python-3.14%2B-3776ab?logo=python&amp;logoColor=white" alt="Python 3.14 or later"></a>
  <a href="https://github.com/NorthGotRich/aitop/releases/tag/v0.1.1"><img src="https://img.shields.io/badge/preview-v0.1.1-208574" alt="Preview version 0.1.1"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-59636e" alt="MIT license"></a>
  <a href="#live-plan-limits-opt-in"><img src="https://img.shields.io/badge/provider_access-opt--in-576777" alt="Provider access is opt-in"></a>
  <a href="https://github.com/NorthGotRich/aitop/stargazers"><img src="https://img.shields.io/badge/GitHub-Stars-24292f?logo=github" alt="GitHub stars for aitop"></a>
</p>

<p align="center">
  <a href="assets/aitop-overview.png"><img src="assets/aitop-overview.png" width="960" alt="aitop Overview showing CPU, GPU, memory, network, disk, processes, agents, token burn, and provider limits"></a><br>
  <sub>Overview, rendered by aitop from a sanitized macOS sample. Click any capture to enlarge it.</sub>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#pane-gallery">Pane gallery</a> ·
  <a href="#platform-support">Platform support</a> ·
  <a href="#session-health">Session health</a> ·
  <a href="#live-plan-limits-opt-in">Provider limits</a> ·
  <a href="#development">Development</a> ·
  <a href="SECURITY.md">Security</a>
</p>

## Quick start

Install [uv](https://docs.astral.sh/uv/) and use Python 3.14. The base install needs neither provider credentials nor a separate checkout. On Windows x64, run these commands in PowerShell or Windows Terminal.

```sh
git clone https://github.com/NorthGotRich/aitop.git
cd aitop
uv sync --locked
uv run --locked aitop --offline
```

| To do this | Run |
| --- | --- |
| Open the dashboard with your saved settings | `uv run aitop` |
| Print one plain-text snapshot | `uv run aitop --once` |
| Keep provider requests off | `uv run aitop --offline` |
| Use a different local Tokenwatch script | `uv run aitop --tokenwatch /absolute/path/to/tokenwatch.py` |

### Optional integrations

- **Session Health:** If you already have access to [agenthealth](https://github.com/NorthGotRich/agenthealth), run `uv run --with ../agenthealth aitop --offline` with the two checkouts side by side. The base monitor works without it.
- **Local token burn:** aitop reads plain Claude Code, Codex, omp and Antler transcripts without another checkout. It shows spend only when the transcript reports it. Optional Tokenwatch adds local Cursor cache usage, compressed Codex rollouts, pricing tables and longer history. aitop uses a trusted checkout at `~/Projects/tokenwatch/tokenwatch.py` if available; `--tokenwatch /absolute/path/to/tokenwatch.py` selects a different copy.
- **Provider limits (macOS):** Connect accounts only if you want live provider windows. `--offline` leaves provider polling off.

## Platform support

| Capability | macOS | Windows x64 preview |
| --- | --- | --- |
| CPU, memory, disk, network, processes | Yes | Yes |
| Local agent process detection | Yes | Recognized executables and launchers only |
| Fan RPM, temperatures, Apple GPU / power | Apple hardware when available | Unavailable |
| Local token burn | Built in | Built in for supported plain transcripts |
| Tokenwatch and live plan limits | Optional integrations | Unavailable |

Try `uv run --locked aitop --once --offline` if you only need a snapshot or your terminal cannot open the interactive dashboard. Windows does not report a Unix load average here.

At fast refresh settings, system charts update at the selected rate while the process inventory and local agent process trees are sampled at most twice per second. Press `r` to sample them immediately.

## Pane gallery

| Key | View | Use it to |
| --- | --- | --- |
| `1` | Overview | Compare CPU, GPU, memory, network, disk, and AI activity at a glance. |
| `2` | Processes | Find expensive processes and see which agent tree they belong to. |
| `3` | Agents | Inspect local agent trees, metered sessions, optional cloud jobs, and health flags. |
| `4` | Usage | Compare five-minute burn, per-model cost, and provider reset windows. |
| `5` / `f` | Fans | Check fan speeds, temperatures, and power where macOS exposes them. |

### Processes · `2`

[![Processes sorted by CPU, with memory, threads, and agent attribution](assets/aitop-processes.png)](assets/aitop-processes.png)

### Agents and Session Health · `3`

[![Local clients, metered sessions, and the Session Health status list](assets/aitop-agents.png)](assets/aitop-agents.png)

### Usage · `4`

[![Five-minute burn and cost estimates, provider limits, and token use by model](assets/aitop-usage.png)](assets/aitop-usage.png)

### Fans and thermals · `5`

[![Two example Mac fans with RPM history, targets, thermal readings, and power](assets/aitop-fans.png)](assets/aitop-fans.png)

All five captures use the application’s real pane renderer with sample readings. They contain no live account, transcript, or process data.

## Session health

Press **`3`** for Agents, then **`H`** to inspect Session Health. Use **←/→** to change sessions, **↑/↓** to scroll, and **`H`** or **Esc** to return.

[agenthealth](https://github.com/NorthGotRich/agenthealth) reads the transcripts and supplies the status and evidence. With an edit-aware classifier, the inspector shows whether repeated checks followed distinct fixes, unchanged retries, or repeated fixes. Incomplete transcript evidence is labeled uncertain. Cursor transcripts without timestamps cannot appear in the five-minute health window.

## Controls and configuration

Use **↑/↓** or **`j` / `k`** to select, **Tab** to switch the active list, **`s`** to sort processes, **`/`** to filter, **Esc** to clear, **`?`** for help, and **`q`** to quit.

<details>
<summary>Panel readings, layout, themes, and refresh rate</summary>

| Panel | Contents |
|---|---|
| ¹ cpu | Total CPU braille graph mirrored with GPU utilization, user/system split, per-core meters and sparklines, performance/efficiency cluster temperatures, system power with adapter and battery rails, battery state, load average, GPU renderer/tiler/VRAM, uptime |
| Memory | RAM and swap histories with local percentage ranges, pressure status and free level, Activity Monitor's app, wired, compressed and cached memory (with a composition bar on wide panes), compressor and file paging rates, swap traffic, the largest resident processes as rows allow, and disk capacity |
| Network & disk | Mirrored download/upload and disk read/write histories on paired log scales. Current rates, recent peaks (in parentheses or next to `·` in narrow panels), and totals for active `en*` links |
| ⁴ Token burn | Five-minute token pace and hourly cost rate, last hour by minute, and totals for the hour and today. Wider panels compare windows, cache and provider shares |
| limits | Plan windows per provider (5-hour, weekly, billing cycle, monthly quotas): % used, projection to reset, time to reset. Live for connected accounts, otherwise from local logs |
| ² proc | All readable processes with CPU sparkline, threads, user, RSS and the agent tree each belongs to |
| ³ agents | Local agent clients and services (self vs tree CPU), cloud jobs, metered sessions active today with 5-minute pace, $/hr, today and last-hour totals |
| Session health | Recent local sessions, their status, and the reason they were flagged. Hide the panel under Options › layout |
| ⁵ fans | Every SMC fan: RPM against target and rated range, history, temperatures and power |

Click the top-right `-` / `+` or press those keys to change the sampling interval: 50 ms steps below 0.5 s, down to 50 ms. Click the number or press `o` to type a value and press Enter. Faster refresh uses more CPU. Sensors sample every second.

Press `m` for the menu, `o` for Options. Options has tabs (general, cpu, layout, agents, accounts); `Tab` or `1`–`5` change tab, `↑↓` select, `←→` change, `Esc` closes. Every change is saved to `~/.config/aitop/config.json` (`$XDG_CONFIG_HOME` honored).

- **Themes:** Preview with `←` / `→` under Options › general. Dark: Default, Adwaita Dark, Nord, Gruvbox, Dracula, Tokyo Night, Catppuccin Mocha, One Dark, Solarized Dark, Everforest, Rosé Pine, Kanagawa, Matrix, GitHub Dark, Graphite, Slate and Monochrome. Light: Paper, Solarized Light, Catppuccin Latte and GitHub Light (always paint their background). Graph symbols: braille, block or tty.
- **Layout:** `l` cycles balanced, processes, agents, stacked, lists, telemetry and studio. Every panel can be hidden in Options › layout; the rest reflow. `[` / `]` resize columns, `{` / `}` resize CPU, `0` resets.
- **Agents:** `p` moves metered sessions above local processes. When the panel is short and unfocused, services, idle sessions and unconfigured cloud sources fold into summary lines; `Tab` focuses it and shows everything.
- **Usage view:** 5-hour block with end-of-block projection; today / 7-day / 30-day pace, month-to-date and projection with a 30-day spark (Tokenwatch's log cache, read in memory only); plan limits.

</details>

## Live plan limits (opt-in)

Live account connections use the macOS Keychain. This section applies to macOS.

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
uv build --no-sources
```

The [CI workflow](https://github.com/NorthGotRich/aitop/actions/workflows/ci.yml) checks a clean install, runs the base test suite, renders an offline snapshot, and builds the package on macOS and Windows. See [SECURITY.md](SECURITY.md) for reporting vulnerabilities.
