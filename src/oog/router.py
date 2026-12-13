"""Cheapest model first: decide which tools a message needs before anything else runs."""

import logging
from typing import Literal

from anthropic import AsyncAnthropic
from pydantic import BaseModel, Field

from . import cost
from .config import config

log = logging.getLogger(__name__)
client = AsyncAnthropic()

SYSTEM = """\
You route messages for Oog, a household assistant on Discord. Decide which data the reply needs.
- "food": meals, eating, nutrition, calories, macros, the meal log, a photo of food.
- "running": runs, workouts, races, training plans, coaching, Strava, fueling for training.
- "house": house hunting: apartments or houses for sale, SUUMO listings, the shortlist, liked/rejected
  listings, target stations, scoring weights, budget, scraping new listings.
A message can need several (e.g. "am I eating enough for this week's mileage?") or none (general chat).
Use the recent conversation to resolve follow-ups like "and yesterday?".
"""


class Route(BaseModel):
    domains: list[Literal["food", "running", "house"]] = Field(description="Data the reply needs; empty for general chat")
    log_photo: bool = Field(description="True if a photo is attached and the person wants it logged as a meal "
                                        "(the default for a food photo), False if they ask something else about it")


async def route(text: str, has_photo: bool, recent: str) -> Route:
    prompt = f"Recent conversation:\n{recent or '(none)'}\n\nNew message{' (with a photo)' if has_photo else ''}:\n{text}"
    resp = await client.messages.parse(
        model=config.router_model,
        max_tokens=2048,
        system=SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": prompt}],
        output_format=Route,
    )
    r = resp.parsed_output
    spent = cost.record("router", config.router_model, resp.usage, stop_reason=resp.stop_reason, message_id=resp.id)
    if resp.stop_reason == "refusal" or r is None:
        log.warning("router got no route (%s); treating as general", resp.stop_reason)
        return Route(domains=[], log_photo=False)
    log.info("route: %s log_photo=%s (in=%s out=%s, %s)", r.domains, r.log_photo,
             resp.usage.input_tokens, resp.usage.output_tokens, cost.fmt(spent))
    return r
