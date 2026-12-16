# oog

A household agent you talk to on Discord. Runs on the Pi (vark) so it can reach locally hosted services.
It is the Claude Code harness ([Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk)) wired to MCP servers and plugins, behind a cheap router.

## How it works

Every message takes the cheapest path that can answer it:

```
Discord message
 ├─ guest ─────────────────────────────► agent, Haiku, no personal tools
 ├─ owner, photo only ─────────────────► fooood log_meal, called directly (no model on oog's side)
 └─ owner, anything else ─► router (Haiku, 1 call) picks domains
      ├─ food only ──► photo to log?  ─► fooood log_meal, directly
      │                otherwise ────► Haiku + fooood's tools only (food.py)
      ├─ running (± food) ─────────────► agent, Sonnet, miles + pacer (+ fooood)
      ├─ house ────────────────────────► agent, Haiku, house-browser (vark:8010)
      └─ none ─────────────────────────► agent, Haiku, no MCP servers
```

- **Lazy MCP.** A server connects only when the route needs it. fooood connects per food message; miles and pacer only for running; house-browser only for house hunting. Inside the agent, tool definitions load on demand (`ENABLE_TOOL_SEARCH`).
- **Models.** `OOG_CHEAP_MODEL` (Haiku) does routing, food and chat. `OOG_COACH_MODEL` (Sonnet) does coaching.
- **Context.** Food answers see the last 8 Discord messages, not the agent session. Agent turns resume the thread's Claude Code session (sqlite: `state/oog.db`).
- At most `OOG_MAX_CONCURRENT` agent processes run at once.
- **Threads.** `@oog …` in any channel opens a thread. Each thread is one session, and only the person who started it gets answers there. `@oog` in an existing thread or forum post claims it.
- **DMs.** A DM is one continuing session. `!new` resets it.
- **Isolation.**
  - Claude Code runs with its own home (`state/claude`), so it never sees your `~/.claude` plugins, connectors or login.
  - Built-in tools are limited to Skill, Task, ToolSearch, WebSearch, WebFetch and TodoWrite. There's no Bash and no file access.
  - `permission_mode="dontAsk"`: any tool that isn't allowlisted is denied.
- **Schedules.** `!schedule` (owners) runs a prompt on a recurrence and posts each run in a new thread; replies there continue that run's session. See below.
- **Photos.** oog passes a Discord media-proxy link resized to 1568 px; fooood downloads it (Discord hosts only).

## Setup

1. **Discord app.** In the Developer Portal: New Application, then Bot.
   - Copy the token, enable the **Message Content** intent, and turn Public Bot off.
   - Invite with scopes `bot applications.commands` and `permissions=309237763136`. That covers View Channels, Send Messages, Create Public Threads, Send Messages in Threads, Read Message History, Add Reactions, Attach Files and Embed Links.
2. `cp .env.example .env`. Fill in `DISCORD_TOKEN`, `ANTHROPIC_API_KEY` and the user IDs.
3. `uv sync`
4. Connect fooood (one time): `uv run oog-fooood-login`.
   - Open the printed URL on any device, leave "write" ticked, and Allow.
   - Paste back the address of the localhost page that fails to load.
   - oog refreshes the token from then on.
5. Run it: `uv run oog`.
6. Install the service:
   ```bash
   mkdir -p ~/.config/systemd/user && cp deploy/oog.service ~/.config/systemd/user/
   systemctl --user daemon-reload && systemctl --user enable --now oog
   loginctl enable-linger $USER   # keep it running after logout
   journalctl --user -u oog -f
   ```

## Schedules

Type these in any channel oog answers in (or a DM). Quotes can be straight or curly.

- `!schedule <name> "<when>" "<prompt>"`: create one, or replace a schedule with the same name. It posts in this channel (a thread's parent if typed in a thread).
  - `!schedule coach "every day at 7a" "today's workout and my objectives for the week"`
  - `!schedule house "every day at 8p" "new listings I haven't looked at yet: the best unmarked ones, newest first"`
- `!schedule list`, `!schedule run <name>` (run it now), `!schedule remove <name>`, `!schedule rename <name> <new>`
- `!schedule edit <name> when|prompt|name "<value>"`; `!schedule edit <name> here` moves its posts to this channel.

How it works:
- `<when>` is plain English. Haiku turns it into an RFC 5545 RRULE, and the reply shows the next three runs so you can check it.
- Times use the Pi's local clock. With no time given ("Tuesdays", "every other day"), the current hour is used.
- Each run is routed like a normal message (coaching gets Sonnet + pacer), told that nobody is waiting, and given the time of the previous run.
- In a channel, each run posts `⏰ name` and starts a thread under it. In a DM, it sends plain messages and leaves the DM's session alone.
- Stored in `state/oog.db`, table `schedules`. A run missed while oog was down still happens if it's under an hour late; otherwise it's skipped.

## Adding an MCP server

- Add a domain to the router (`router.py`).
- Attach the server in `agent.py:_options` only when that domain is routed, and allow its tools with `mcp__<name>__*`.
- If it ships as a Claude Code plugin, add a `PLUGIN_PATH` and append it to `plugins` instead.
- For a simple domain like food, a direct path (`food.py`) is cheaper than the agent.

## Usage and cost

Every model API call oog makes is a row in `state/oog.db`, table `api_calls`:
- When, which turn (one Discord message), conversation and user.
- Path: `router`, `food`, `food-photo`, `agent`, `subagent`, `agent-background`, or `schedule-parse`.
  - `agent-background` covers calls Claude Code makes without streaming them: the SDK's total for the turn minus the streamed calls.
- Model, token counts (input, cache write, cache read, output), web searches, estimated cost, the tools the call requested, and the stop reason.

Costs are estimates from the price table in `src/oog/cost.py`. fooood's own model calls (the photo estimate) are billed to fooood and aren't included.

- `!cost [days]` in Discord (owners; default 14, max 90) posts a stacked bar chart of spend per day by usage category, with totals per category.
  - Category is tagged per turn at routing: `running`, `house`, `food`, `chat`, or `other` (`!schedule` parsing). Rows from before the `category` column are classified from their tools and models.
- `uv run oog-usage [days]` shows spend by day, by path and model, by tool, and the most expensive turns.
- The views `turns` and `daily` are there for ad-hoc queries:
  `sqlite3 state/oog.db "SELECT * FROM turns ORDER BY cost_usd DESC LIMIT 5"`

## Roadmap

- [x] fooood writes over MCP (`log_meal` with `image_url`)
- [ ] Retire fooood's own Discord bot: remove `src/discord/` and `/discord/interactions`, then unregister its slash commands and drop the `DISCORD_*` secrets
- [ ] Todoist MCP
- [ ] Home Assistant MCP (HA on vark:8123), probably shared with the household
- [ ] Vacation planning
- [x] Scheduled check-ins (`!schedule`)
