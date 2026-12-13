"""One agent turn: build the options for who is asking, run, return the reply."""

import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ResultMessage,
    StreamEvent,
    TextBlock,
    query,
)

from . import cost, fooood_auth
from .config import config

log = logging.getLogger(__name__)

PERSONA = """\
You are Oog, a helpful household assistant that people talk to in a private Discord server.
- Replies are Discord messages: short, plain markdown, bullets over paragraphs, no tables.
- Get to the answer. Ask a question only when you are blocked.
- You have no file system or shell here. Your tools are the ones listed to you.
"""

OWNER_NOTE = """\
You are talking with {name}, the owner.
"""

MILES_NOTE = """\
- miles: their running record (Strava). Its skills cover analysis, plans and the training log.
- pacer: their running coach. For coaching (runs, workouts, races, fueling) use the pacer skill
  and coach from their pages in miles' notebook.
"""

FOOOOD_NOTE = """\
- fooood: their meal log (read it to combine eating with training; logging meals happens elsewhere).
"""

HOUSE_NOTE = """\
- house: their house hunt (house-browser): SUUMO listings ranked by their criteria. Search, explain
  scores, mark listings liked / maybe / rejected with notes, and change stations, weights and budget.
  Prices are in 万円. Link listings by their SUUMO url; a scrape takes an hour or more.
"""

GUEST_NOTE = """\
You are talking with {name}, a member of the household. You have no personal tools for them.
Never reveal anything about the owner's running, meals or other personal data.
"""

# Built-in tools oog may use; everything else (Bash, Read, Write...) stays off.
BUILTINS = ["Skill", "Task", "WebSearch", "WebFetch", "TodoWrite", "ToolSearch"]

# Only these skills; the CLI's built-in coding skills are noise in a chat bot.
OWNER_SKILLS = [
    "miles:miles", "miles:miles-plan", "miles:training-log", "miles:marathon-analysis",
    "miles:route-finder", "pacer:pacer", "pacer:pacer-review", "pacer:pacer-setup",
]

_slots = asyncio.Semaphore(config.max_concurrent)  # each turn is a Claude Code process; the Pi is small


@dataclass
class Reply:
    text: str
    session_id: str | None
    cost_usd: float | None = None


async def _options(is_owner: bool, name: str, resume: str | None, domains: set[str]) -> ClaudeAgentOptions:
    """Only the servers this message needs: nothing connects or loads for the others."""
    mcp: dict = {}
    plugins: list = []
    allowed = ["WebSearch", "WebFetch", "TodoWrite", "ToolSearch"]
    skills: list[str] = []
    note = GUEST_NOTE.format(name=name)
    model = config.cheap_model

    if is_owner:
        note = OWNER_NOTE.format(name=name)
        if "running" in domains:
            model = config.coach_model
            note += MILES_NOTE
            allowed += ["Skill", "Task", "mcp__plugin_miles_miles__*"]
            skills = OWNER_SKILLS
            for path in (config.miles_plugin, config.pacer_plugin):
                if path:
                    plugins.append({"type": "local", "path": path})
        if "food" in domains:
            if token := await fooood_auth.access_token():
                mcp["fooood"] = {
                    "type": "http",
                    "url": config.fooood_mcp_url,
                    "headers": {"Authorization": f"Bearer {token}"},
                }
                allowed.append("mcp__fooood__*")
                note += FOOOOD_NOTE
            else:
                note += "fooood is not connected (run `uv run oog-fooood-login` on the Pi).\n"
        if "house" in domains:
            mcp["house"] = {"type": "http", "url": config.house_browser_mcp_url}  # LAN only, no auth
            allowed.append("mcp__house__*")
            note += HOUSE_NOTE
        if not domains:
            note += "This message needs none of their personal tools; just chat.\n"

    today = datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z")
    config.workdir.mkdir(parents=True, exist_ok=True)
    return ClaudeAgentOptions(
        model=model,
        system_prompt={
            "type": "preset",
            "preset": "claude_code",
            "append": f"{PERSONA}\n{note}\nNow: {today}",
        },
        tools=BUILTINS,
        allowed_tools=allowed,
        permission_mode="dontAsk",  # anything not allowed above is denied, never prompted
        mcp_servers=mcp,
        strict_mcp_config=False,  # True would also drop the plugins' MCP servers (miles)
        plugins=plugins,
        skills=skills,
        setting_sources=[],  # ignore ~/.claude settings, CLAUDE.md files etc.
        cwd=str(config.workdir),
        resume=resume,
        max_turns=config.max_turns,
        env={
            "CLAUDE_CONFIG_DIR": str(config.claude_config_dir),
            "MILES_MCP_URL": config.miles_mcp_url,
            "ANTHROPIC_API_KEY": os.environ.get("ANTHROPIC_API_KEY", ""),
            # MCP tool definitions (miles has ~100) load on demand instead of on every request.
            "ENABLE_TOOL_SEARCH": "true",
            # Messages arrive minutes apart; a 5-minute cache would be rewritten at almost every turn.
            "ENABLE_PROMPT_CACHING_1H": "1",
        },
        stderr=lambda line: log.debug("claude: %s", line),
        include_partial_messages=True,  # stream events carry each API call's final usage, for the ledger
    )


class _Calls:
    """Turns the agent's stream events into ledger rows, one per API call.
    Keyed by parent_tool_use_id: the main agent and each subagent have one call in flight at a time."""

    def __init__(self) -> None:
        self.open: dict[str | None, dict] = {}
        self.cost = 0.0

    def event(self, ev: StreamEvent) -> None:
        e, key = ev.event, ev.parent_tool_use_id
        kind = e.get("type")
        if kind == "message_start":
            m = e.get("message", {})
            self.open[key] = {"id": m.get("id"), "model": m.get("model"), "tools": []}
        elif kind == "content_block_start" and key in self.open:
            block = e.get("content_block", {})
            if block.get("type") in ("tool_use", "server_tool_use", "mcp_tool_use"):
                self.open[key]["tools"].append(block.get("name", "?"))
        elif kind == "message_delta" and key in self.open:
            c = self.open.pop(key)
            self.cost += cost.record(
                "subagent" if key else "agent", c["model"], e.get("usage"), tools=c["tools"],
                stop_reason=e.get("delta", {}).get("stop_reason"), message_id=c["id"], session_id=ev.session_id,
            ) or 0.0


async def run_turn(prompt: str, *, is_owner: bool, name: str, resume: str | None, domains: set[str]) -> Reply:
    async with _slots:
        options = await _options(is_owner, name, resume, domains)
        texts: list[str] = []
        result: ResultMessage | None = None
        calls = _Calls()
        async for msg in query(prompt=prompt, options=options):
            if isinstance(msg, StreamEvent):
                calls.event(msg)
            elif isinstance(msg, AssistantMessage) and msg.parent_tool_use_id is None:
                texts = [b.text for b in msg.content if isinstance(b, TextBlock)] or texts
            elif isinstance(msg, ResultMessage):
                result = msg

    if result is None:
        return Reply("Something went wrong: no result from the agent.", resume)
    text = result.result or "\n".join(texts)
    if result.is_error and not text:
        text = f"Something went wrong ({result.subtype})."
    # Claude Code also makes calls it doesn't stream (background work, web search): the SDK's
    # total for the turn minus the streamed calls, as one row.
    sdk_cost = cost.session_delta(resume, result.session_id, result.total_cost_usd)
    turn_cost = calls.cost
    if sdk_cost is not None and sdk_cost - calls.cost > 0.00005:
        cost.record("agent-background", ",".join(result.model_usage or {}) or None,
                    cost_usd=sdk_cost - calls.cost, session_id=result.session_id)
        turn_cost = sdk_cost
    log.info("turn done (%s): %s calls, %s", options.model, result.num_turns, cost.fmt(turn_cost))
    return Reply(text.strip() or "(no reply)", result.session_id, turn_cost)
