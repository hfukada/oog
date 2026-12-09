"""Food messages go straight to fooood's MCP server, without the Claude Code agent.

- A meal photo: one direct `log_meal` call. No model on oog's side; fooood does the estimate.
- Anything else about food: the cheap model with only fooood's tools.
The connection opens per message, only when a message is about food.
"""

import json
import logging
from contextlib import asynccontextmanager
from datetime import datetime

import httpx2
from anthropic import AsyncAnthropic
from anthropic.lib.tools.mcp import async_mcp_tool
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from . import cost, fooood_auth
from .config import config

log = logging.getLogger(__name__)
client = AsyncAnthropic()
NOT_CONNECTED = "fooood isn't connected. Run `uv run oog-fooood-login` on the Pi."

SYSTEM = """\
You are Oog, answering about {name}'s meal log through the fooood tools, in a Discord message.
- Short plain markdown, bullets over paragraphs, no tables. Get to the answer.
- Log, revise and delete meals when asked, and confirm what changed.
- A [photo: ...] is a meal photo: pass its link to log_meal's image_url exactly as given.
Now: {now}
"""


class NotConnected(Exception):
    pass


@asynccontextmanager
async def fooood():
    token = await fooood_auth.access_token()
    if not token:
        raise NotConnected
    # log_meal runs fooood's own estimate, which can take a while.
    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, timeout=httpx2.Timeout(180)) as http:
        async with streamable_http_client(config.fooood_mcp_url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


def _num(v) -> str:
    return f"{v:.0f}" if isinstance(v, (int, float)) else "?"


def _logged(meal: dict) -> str:
    lines = [
        f"Logged **{meal.get('title') or 'meal'}** ({meal.get('local_time', '')}): "
        f"{_num(meal.get('calories'))} kcal · P {_num(meal.get('protein_g'))} g · "
        f"C {_num(meal.get('carbs_g'))} g · F {_num(meal.get('fat_g'))} g"
    ]
    for item in meal.get("items", [])[:12]:
        portion = f" ({item['portion']})" if item.get("portion") else ""
        lines.append(f"- {item.get('name', '?')}{portion}: {_num(item.get('calories'))} kcal")
    if meal.get("confidence"):
        lines.append(f"_Confidence: {meal['confidence']}. Reply with a correction to fix it._")
    return "\n".join(lines)


async def log_photos(photo_urls: list[str], note: str) -> str:
    """One direct log_meal per photo; the note goes with the first."""
    try:
        async with fooood() as session:
            out = []
            for i, url in enumerate(photo_urls):
                args = {"image_url": url}
                if note and i == 0:
                    args["note"] = note
                res = await session.call_tool("log_meal", args)
                # No model call on oog's side; fooood's own estimate isn't visible here (cost NULL).
                cost.record("food-photo", None, tools=["log_meal"])
                body = json.loads(res.content[0].text) if res.content else {}
                if res.isError:
                    out.append(f"Couldn't log that photo: {body.get('error', 'unknown error')}")
                else:
                    out.append(_logged(body["meal"]))
            return "\n\n".join(out)
    except NotConnected:
        return NOT_CONNECTED


async def ask(prompt: str, name: str, recent: str) -> str:
    try:
        async with fooood() as session:
            tools = [async_mcp_tool(t, session) for t in (await session.list_tools()).tools]
            now = datetime.now().astimezone().strftime("%A %Y-%m-%d %H:%M %Z")
            content = f"Recent conversation:\n{recent}\n\nNew message:\n{prompt}" if recent else prompt
            runner = client.beta.messages.tool_runner(
                model=config.food_model,
                max_tokens=16000,
                max_iterations=10,
                system=SYSTEM.format(name=name, now=now),
                output_config={"effort": "low"},
                tools=tools,
                messages=[{"role": "user", "content": content}],
            )
            final, calls, spent, tin, tout = None, 0, 0.0, 0, 0
            async for final in runner:  # one item per API call; tools run between them
                calls += 1
                tools = [b.name for b in final.content if b.type == "tool_use"]
                spent += cost.record("food", config.food_model, final.usage, tools=tools,
                                     stop_reason=final.stop_reason, message_id=final.id) or 0.0
                tin += final.usage.input_tokens
                tout += final.usage.output_tokens
    except NotConnected:
        return NOT_CONNECTED
    if final is None:
        return "(no reply)"
    log.info("food answer: stop=%s, %s calls, in=%s out=%s, %s", final.stop_reason, calls, tin, tout, cost.fmt(spent))
    if final.stop_reason == "refusal":
        return "I can't help with that one."
    text = "\n".join(b.text for b in final.content if b.type == "text").strip()
    return text or "(no reply)"
