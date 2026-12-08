"""Discord front end.

- @oog in a channel opens a thread. The thread is one agent session and belongs to
  whoever started it; oog answers only them there (so nobody reads another's session).
- A DM is one continuing session. `!new` starts it fresh.
- Only owners and household members are answered; only owners get personal tools.
"""

import logging
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import discord

from . import food
from .agent import run_turn
from .router import route
from .config import config
from .store import Store

log = logging.getLogger(__name__)
LIMIT = 2000
PHOTO_EDGE = 1568


def _chunks(text: str) -> list[str]:
    out: list[str] = []
    while len(text) > LIMIT:
        cut = text.rfind("\n", 0, LIMIT)
        cut = cut if cut > LIMIT // 2 else LIMIT
        out.append(text[:cut])
        text = text[cut:].lstrip("\n")
    return out + [text] if text else out


def _photo_url(a: discord.Attachment) -> str:
    """Discord's media proxy, resized to a 1568 px long edge as JPEG.

    Claude gains nothing past that, and phone photos are often over fooood's 5 MB limit.
    """
    scale = min(1.0, PHOTO_EDGE / max(a.width or 1, a.height or 1))
    parts = urlsplit(a.proxy_url)
    query = dict(parse_qsl(parts.query))
    query.update(width=str(round(a.width * scale)), height=str(round(a.height * scale)), format="jpeg")
    return urlunsplit(parts._replace(query=urlencode(query)))


class Oog(discord.Client):
    def __init__(self) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none())
        self.store = Store()

    async def on_ready(self) -> None:
        log.info("logged in as %s", self.user)

    def _prompt(self, message: discord.Message) -> str:
        lines = [self._text(message)]
        for a in message.attachments:
            if a.width and a.height:  # an image
                lines.append(f"[photo: {a.filename} {_photo_url(a)}]")
            else:
                lines.append(f"[attachment: {a.filename} ({a.content_type}) {a.url}]")
        return "\n".join(l for l in lines if l)

    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not self.user:
            return
        uid = message.author.id
        if uid not in config.owner_ids | config.household_ids:
            return

        ch = message.channel
        if isinstance(ch, discord.DMChannel):
            if message.content.strip() == "!new":
                self.store.reset(ch.id)
                await message.add_reaction("🆕")
                return
            self.store.claim(ch.id, uid)
            target: discord.abc.Messageable = ch
            conv_id = ch.id
        elif isinstance(ch, discord.Thread):
            known = self.store.get(ch.id)
            if not known:
                # A thread or forum post oog didn't open: @oog claims it for this user.
                if self.user not in message.mentions:
                    return
                self.store.claim(ch.id, uid)
            elif known[0] != uid:
                return
            target, conv_id = ch, ch.id
        elif isinstance(ch, discord.TextChannel):
            if self.user not in message.mentions:
                return
            if config.channel_ids and ch.id not in config.channel_ids:
                return
            title = (self._prompt(message) or "oog")[:90]
            thread = await message.create_thread(name=title, auto_archive_duration=1440)
            self.store.claim(thread.id, uid)
            target, conv_id = thread, thread.id
        else:
            return

        prompt = self._prompt(message)
        if not prompt:
            return
        is_owner = uid in config.owner_ids
        name = message.author.display_name
        async with target.typing():
            try:
                text = await self._answer(message, target, conv_id, prompt, is_owner, name)
            except Exception:
                log.exception("turn failed")
                text = "Oog tripped over something. Check the logs on the Pi."
        for part in _chunks(text):
            await target.send(part)

    async def _answer(self, message, target, conv_id: int, prompt: str, is_owner: bool, name: str) -> str:
        """Cheapest path first: a bare photo goes straight to fooood; otherwise route, then answer."""
        photos = [_photo_url(a) for a in message.attachments if a.width and a.height]
        note = self._text(message)
        if not is_owner:
            domains: set[str] = set()  # guests never get personal tools
        elif photos and not note:
            return await food.log_photos(photos, "")
        else:
            recent = await self._recent(target, message)
            r = await route(note or "(photo only)", bool(photos), recent)
            domains = set(r.domains)
            if domains == {"food"}:
                if photos and r.log_photo:
                    return await food.log_photos(photos, note)
                return await food.ask(prompt, name, recent)

        _, session = self.store.get(conv_id) or (message.author.id, None)
        reply = await run_turn(prompt, is_owner=is_owner, name=name, resume=session, domains=domains)
        if reply.session_id:
            self.store.set_session(conv_id, reply.session_id)
        return reply.text

    def _text(self, message: discord.Message) -> str:
        text = message.content
        if self.user:
            text = text.replace(f"<@{self.user.id}>", "").replace(f"<@!{self.user.id}>", "")
        return text.strip()

    async def _recent(self, channel, message: discord.Message, limit: int = 8) -> str:
        """The last few messages, oldest first: enough for the router and food path to follow up."""
        lines = []
        async for m in channel.history(limit=limit, before=message):
            body = m.content.strip() or ("[photo]" if m.attachments else "")
            if body:
                who = "Oog" if m.author == self.user else m.author.display_name
                lines.append(f"{who}: {body[:500]}")
        return "\n".join(reversed(lines))

def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not config.discord_token:
        raise SystemExit("DISCORD_TOKEN is not set (see .env.example)")
    Oog().run(config.discord_token, log_handler=None)
