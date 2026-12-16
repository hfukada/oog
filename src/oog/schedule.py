"""Scheduled prompts: run a prompt on a recurrence and post the reply in a new thread.

Commands (owners only, any channel or DM oog answers in):
- !schedule <name> "<when>" "<prompt>"     create (or replace) one, posting where the command was typed
- !schedule list
- !schedule run <name>                     run it now
- !schedule remove <name>
- !schedule rename <name> <new name>
- !schedule edit <name> when|prompt|name "<value>"
- !schedule edit <name> here              post in this channel from now on

<when> is plain English ("every day at 9a", "Tuesdays", "every other day"). Haiku turns it into an
RFC 5545 RRULE; times are the Pi's local wall clock. With no time given, the current hour is used.
"""

import asyncio
import logging
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

import discord
from anthropic import AsyncAnthropic
from dateutil.rrule import rrulestr
from pydantic import BaseModel, Field

from . import cost
from .agent import run_turn
from .config import config
from .router import route
from .store import Store

log = logging.getLogger(__name__)
client = AsyncAnthropic()

TICK = 30  # seconds between checks for due schedules
MISSED_GRACE = timedelta(hours=1)  # a run missed while oog was down still happens if this recent
SUBCOMMANDS = {"list", "run", "remove", "rename", "edit"}
QUOTES = str.maketrans({"“": '"', "”": '"', "„": '"', "«": '"', "»": '"'})  # phones type curly quotes

USAGE = """\
- `!schedule <name> "<when>" "<prompt>"` e.g. `!schedule coach "every day at 7a" "today's workout and this week's goals"`
- `!schedule list` · `!schedule run <name>` · `!schedule remove <name>` · `!schedule rename <name> <new>`
- `!schedule edit <name> when|prompt|name "<value>"` · `!schedule edit <name> here` (post in this channel)"""

PARSE_SYSTEM = """\
Turn a plain-English schedule into an RFC 5545 RRULE (no DTSTART line, no "RRULE:" prefix).
- Times are local wall-clock. "9a" = BYHOUR=9;BYMINUTE=0. "9:30pm" = BYHOUR=21;BYMINUTE=30.
- Give BYHOUR (and BYMINUTE) only when the text names a time; otherwise leave them out.
- "Tuesdays" = FREQ=WEEKLY;BYDAY=TU. "weekdays" = FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR.
  "every other day" = FREQ=DAILY;INTERVAL=2. "once tomorrow at 8" = FREQ=DAILY;COUNT=1;BYHOUR=8;BYMINUTE=0 with start tomorrow.
- start: the first day, YYYY-MM-DD, only when the text names one ("starting Monday", "tomorrow"); else null.
- ok=false when the text is not a schedule.
"""


class When(BaseModel):
    ok: bool
    rrule: str = Field(description="e.g. FREQ=DAILY;BYHOUR=9;BYMINUTE=0")
    start: str | None = Field(default=None, description="YYYY-MM-DD, or null")


@dataclass
class Schedule:
    owner_id: int
    name: str
    when_text: str
    rule: str
    dtstart: datetime  # naive local
    prompt: str
    channel_id: int
    next_run: datetime | None  # None when the rule has no more occurrences
    last_run: datetime | None

    def upcoming(self, n: int = 3, after: datetime | None = None) -> list[datetime]:
        out, t = [], after or datetime.now()
        r = rrulestr(self.rule, dtstart=self.dtstart)
        for _ in range(n):
            t = r.after(t)
            if t is None:
                break
            out.append(t)
        return out


def _fmt(t: datetime | None) -> str:
    return t.strftime("%a %b %d %H:%M") if t else "never"


async def parse_when(text: str, now: datetime) -> tuple[str, datetime]:
    """(rule, dtstart). dtstart sets what the rule doesn't: the day it starts and, without BYHOUR, the hour."""
    resp = await client.messages.parse(
        model=config.cheap_model,
        max_tokens=1024,
        system=PARSE_SYSTEM,
        output_config={"effort": "low"},
        messages=[{"role": "user", "content": f"Now: {now:%A %Y-%m-%d %H:%M}\nSchedule: {text}"}],
        output_format=When,
    )
    cost.record("schedule-parse", config.cheap_model, resp.usage, stop_reason=resp.stop_reason, message_id=resp.id)
    w = resp.parsed_output
    if w is None or not w.ok:
        raise ValueError(f"couldn't read {text!r} as a schedule")
    rule = w.rrule.removeprefix("RRULE:").strip()
    day = datetime.strptime(w.start, "%Y-%m-%d") if w.start else now.replace(hour=0, minute=0, second=0, microsecond=0)
    # No time given: the current hour is the baseline. A time given: start at midnight so today's slot counts.
    dtstart = day if "BYHOUR" in rule else day.replace(hour=now.hour)
    try:
        r = rrulestr(rule, dtstart=dtstart)
    except (ValueError, TypeError) as e:
        raise ValueError(f"couldn't read {text!r} as a schedule ({rule}: {e})") from e
    if r.after(now) is None:
        raise ValueError(f"{text!r} has no runs left ({rule})")
    return rule, dtstart


class ScheduleStore:
    def __init__(self) -> None:
        self.db = sqlite3.connect(config.state_dir / "oog.db")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS schedules ("
            " owner_id INTEGER NOT NULL,"
            " name TEXT NOT NULL COLLATE NOCASE,"
            " when_text TEXT NOT NULL,"   # as typed
            " rule TEXT NOT NULL,"        # RRULE, local wall-clock
            " dtstart TEXT NOT NULL,"     # naive local ISO
            " prompt TEXT NOT NULL,"
            " channel_id INTEGER NOT NULL,"  # where threads are started (a DM gets plain messages)
            " next_run TEXT,"             # naive local ISO; NULL when finished
            " last_run TEXT,"
            " PRIMARY KEY (owner_id, name))"
        )
        self.db.commit()

    COLS = "owner_id, name, when_text, rule, dtstart, prompt, channel_id, next_run, last_run"

    @staticmethod
    def _row(r) -> Schedule:
        t = lambda s: datetime.fromisoformat(s) if s else None  # noqa: E731
        return Schedule(r[0], r[1], r[2], r[3], t(r[4]), r[5], r[6], t(r[7]), t(r[8]))

    def get(self, owner_id: int, name: str) -> Schedule | None:
        r = self.db.execute(f"SELECT {self.COLS} FROM schedules WHERE owner_id = ? AND name = ?",
                            (owner_id, name)).fetchone()
        return self._row(r) if r else None

    def for_owner(self, owner_id: int) -> list[Schedule]:
        rows = self.db.execute(f"SELECT {self.COLS} FROM schedules WHERE owner_id = ? ORDER BY next_run", (owner_id,))
        return [self._row(r) for r in rows]

    def due(self, now: datetime) -> list[Schedule]:
        rows = self.db.execute(f"SELECT {self.COLS} FROM schedules WHERE next_run <= ?", (now.isoformat(),))
        return [self._row(r) for r in rows]

    def save(self, s: Schedule, old_name: str | None = None) -> None:
        iso = lambda t: t.isoformat() if t else None  # noqa: E731
        with self.db:
            self.db.execute("DELETE FROM schedules WHERE owner_id = ? AND name = ?", (s.owner_id, old_name or s.name))
            self.db.execute(
                f"INSERT OR REPLACE INTO schedules ({self.COLS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (s.owner_id, s.name, s.when_text, s.rule, iso(s.dtstart), s.prompt, s.channel_id,
                 iso(s.next_run), iso(s.last_run)),
            )

    def remove(self, owner_id: int, name: str) -> bool:
        with self.db:
            return self.db.execute("DELETE FROM schedules WHERE owner_id = ? AND name = ?",
                                   (owner_id, name)).rowcount > 0


def _args(text: str) -> list[str]:
    """Bare words and "quoted strings"."""
    return [m[1] if m[1] is not None else m[2] for m in re.finditer(r'"([^"]*)"|(\S+)', text.translate(QUOTES))]


def _home(channel: discord.abc.Messageable) -> int:
    """Threads are started in the channel itself, so a command typed in a thread posts to its parent."""
    if isinstance(channel, discord.Thread) and channel.parent_id:
        return channel.parent_id
    return channel.id


class Scheduler:
    def __init__(self, bot: discord.Client, store: Store) -> None:
        self.bot = bot
        self.store = store  # conversations: a schedule's thread becomes a normal oog thread
        self.schedules = ScheduleStore()

    # Commands

    async def command(self, message: discord.Message, text: str) -> str:
        """`text` is everything after "!schedule"."""
        uid = message.author.id
        now = datetime.now().replace(second=0, microsecond=0)
        if not text.strip():
            return USAGE
        sub, _, rest = text.strip().partition(" ")
        sub = sub.lower()
        args = _args(rest)

        if sub == "list":
            items = self.schedules.for_owner(uid)
            if not items:
                return "No schedules.\n" + USAGE
            return "\n".join(f"- **{s.name}** ({s.when_text}) next {_fmt(s.next_run)} in <#{s.channel_id}>: {s.prompt[:80]}"
                             for s in items)

        if sub not in SUBCOMMANDS:  # create: !schedule <name> "<when>" "<prompt>"
            m = re.match(r'\s*(\S+)\s+"([^"]+)"\s+(.+)', text.translate(QUOTES), re.S)
            if not m:
                return "Usage:\n" + USAGE
            name, when, prompt = m[1], m[2], m[3].strip()
            if prompt.startswith('"') and prompt.endswith('"'):
                prompt = prompt[1:-1]
            if name.lower() in SUBCOMMANDS:
                return f"`{name}` is a command word; pick another name."
            rule, dtstart = await parse_when(when, now)
            replaced = self.schedules.get(uid, name) is not None
            s = Schedule(uid, name, when, rule, dtstart, prompt, _home(message.channel), None, None)
            s.next_run = next(iter(s.upcoming(1, now)), None)
            self.schedules.save(s)
            return f"{'Replaced' if replaced else 'Scheduled'} **{name}**.\n{self._describe(s, now)}"

        if not args:
            return "Usage:\n" + USAGE
        s = self.schedules.get(uid, args[0])
        if s is None:
            return f"No schedule named **{args[0]}**. `!schedule list` shows yours."

        if sub == "remove":
            self.schedules.remove(uid, s.name)
            return f"Removed **{s.name}**."
        if sub == "run":
            asyncio.create_task(self._run(s, previous=s.last_run))
            return f"Running **{s.name}** now."
        if sub == "rename":
            if len(args) < 2:
                return "Usage: `!schedule rename <name> <new name>`"
            return await self._edit(s, "name", args[1], message, now)
        # edit
        if len(args) < 2:
            return "Usage: `!schedule edit <name> when|prompt|name \"<value>\"` or `!schedule edit <name> here`"
        return await self._edit(s, args[1].lower(), " ".join(args[2:]), message, now)

    async def _edit(self, s: Schedule, field: str, value: str, message: discord.Message, now: datetime) -> str:
        old_name = s.name
        if field == "here":
            s.channel_id = _home(message.channel)
        elif not value:
            return f"Give a value: `!schedule edit {s.name} {field} \"...\"`"
        elif field == "name":
            if value.lower() in SUBCOMMANDS:
                return f"`{value}` is a command word; pick another name."
            if value.lower() != s.name.lower() and self.schedules.get(s.owner_id, value):
                return f"**{value}** already exists."
            s.name = value
        elif field == "prompt":
            s.prompt = value
        elif field in ("when", "schedule"):
            s.rule, s.dtstart = await parse_when(value, now)
            s.when_text = value
            s.next_run = next(iter(s.upcoming(1, now)), None)
        else:
            return f"Can't edit `{field}`: use when, prompt, name or here."
        self.schedules.save(s, old_name=old_name)
        return f"Updated **{s.name}**.\n{self._describe(s, now)}"

    @staticmethod
    def _describe(s: Schedule, now: datetime) -> str:
        nxt = ", ".join(_fmt(t) for t in s.upcoming(3, now)) or "no more runs"
        return f"- When: {s.when_text} (`{s.rule}`)\n- Next: {nxt}\n- Posts in: <#{s.channel_id}>\n- Prompt: {s.prompt}"

    # Running

    async def loop(self) -> None:
        await self.bot.wait_until_ready()
        while not self.bot.is_closed():
            try:
                now = datetime.now()
                for s in self.schedules.due(now):
                    missed = now - s.next_run > MISSED_GRACE
                    previous = s.last_run
                    # Advance first, so a crash mid-run never repeats it.
                    if not missed:
                        s.last_run = s.next_run
                    s.next_run = next(iter(s.upcoming(1, now)), None)
                    self.schedules.save(s)
                    if missed:
                        log.info("schedule %s: skipped a run missed by more than %s", s.name, MISSED_GRACE)
                    else:
                        asyncio.create_task(self._run(s, previous))
            except Exception:
                log.exception("schedule loop")
            await asyncio.sleep(TICK)

    async def _run(self, s: Schedule, previous: datetime | None) -> None:
        try:
            channel = self.bot.get_channel(s.channel_id) or await self.bot.fetch_channel(s.channel_id)
        except discord.DiscordException:
            log.exception("schedule %s: channel %s is gone", s.name, s.channel_id)
            return
        now = datetime.now()
        if isinstance(channel, discord.TextChannel):
            head = await channel.send(f"⏰ **{s.name}** · {now:%a %b %d %H:%M}")
            target = await head.create_thread(name=f"{s.name} · {now:%a %b %d}"[:90], auto_archive_duration=1440)
            self.store.claim(target.id, s.owner_id)  # replies in the thread continue the session
        else:
            target = channel  # a DM: no threads, and its own session is left alone
        cost.start_turn(target.id, s.owner_id)
        log.info("schedule %s: running", s.name)
        try:
            async with target.typing():
                text = await self._answer(s, target, previous)
        except Exception:
            log.exception("schedule %s failed", s.name)
            text = f"Schedule **{s.name}** tripped over something. Check the logs on the Pi."
        from .bot import _chunks  # noqa: PLC0415 (bot imports this module)
        for part in _chunks(text):
            await target.send(part)

    async def _answer(self, s: Schedule, target, previous: datetime | None) -> str:
        r = await route(s.prompt, False, "")
        cost.set_category(cost.category_for(r.domains))
        last = _fmt(previous)
        prompt = (
            f"[Scheduled check-in \"{s.name}\" ({s.when_text}). Nobody is waiting on a reply: deliver the "
            f"result directly, no questions. Previous run: {last}.]\n\n{s.prompt}"
        )
        user = self.bot.get_user(s.owner_id)
        name = user.display_name if user else "the owner"
        reply = await run_turn(prompt, is_owner=True, name=name, resume=None, domains=set(r.domains))
        if reply.session_id and isinstance(target, discord.Thread):
            self.store.set_session(target.id, reply.session_id)
        return reply.text
