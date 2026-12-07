# oog

A household agent you talk to on Discord. Runs on the Pi (vark) so it can reach locally hosted services.
It is the Claude Code harness ([Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk)) wired to MCP servers and plugins.

## How it works

```
Discord (house server: @oog → thread; DMs)
   │ gateway websocket, outbound only
   ▼
oog (systemd on vark)
   ├─ thread/DM ⇄ agent session (sqlite: state/oog.db), resumed every turn
   ├─ one Claude Code process per turn, at most OOG_MAX_CONCURRENT at once
   └─ per-person tools
        owners:    miles plugin (MCP http://vark:8000/mcp) + pacer plugin + fooood MCP (OAuth)
        household: chat + web search/fetch only
```

- **Threads.** `@oog …` in a channel opens a thread. Each thread is one session, and only the person who started it gets answers there. That keeps guests out of an owner's session.
- **DMs.** A DM is one continuing session. `!new` resets it.
- **Isolation.**
  - Claude Code runs with its own home (`state/claude`), so it never sees your `~/.claude` plugins, connectors or login.
  - Built-in tools are limited to Skill, Task, WebSearch, WebFetch and TodoWrite. There's no Bash and no file access.
  - `permission_mode="dontAsk"`: any tool that isn't allowlisted is denied.
- **Attachments.** Image and file attachments reach the agent as URLs, ready for meal logging later.

## Setup

1. **Discord app.** In the Developer Portal: New Application, then Bot.
   - Copy the token and enable the **Message Content** intent.
   - Invite it with scopes `bot` and permissions: Send Messages, Create Public Threads, Send Messages in Threads, Read Message History, Add Reactions.
2. `cp .env.example .env`. Fill in `DISCORD_TOKEN`, `ANTHROPIC_API_KEY` and the user IDs.
3. `uv sync`
4. Connect fooood (one time): `uv run oog-fooood-login`.
   - Open the printed URL on any device and Allow.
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

## Adding an MCP server

- Add an entry to `mcp` in `agent.py:_options`, in the owner or household branch.
- Allow its tools with `mcp__<name>__*`.
- If it ships as a Claude Code plugin, add a `PLUGIN_PATH` and append it to `plugins` instead.

## Roadmap

- [ ] fooood writes over MCP, then retire fooood's own Discord bot
  - fooood: add a `write` scope and tools `log_meal(note, image_url?, eaten_at?)`, `revise_meal`, `delete_meal`, `my_foods` CRUD. The Worker fetches the Discord CDN URL itself.
  - oog: request scope `read write` in `oog-fooood-login`.
  - Remove `src/discord/` and `/discord/interactions` from fooood, then unregister its slash commands.
- [ ] Todoist MCP
- [ ] Home Assistant MCP (HA on vark:8123), probably shared with the household
- [ ] Vacation planning
- [ ] Scheduled check-ins (e.g. a morning pacer note) posted to a channel
