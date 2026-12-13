"""Oog: a household agent on Discord, backed by the Claude Agent SDK and MCP servers."""

import os
import sys


def main() -> None:
    # The Claude Code CLI gets the system prompt as an argument, encoded with the locale's charset.
    # Under a non-UTF-8 locale (vark's LANG=en_US is Latin-1), Japanese (万円, listing names) or emoji
    # in a display name fail to encode and the turn dies, so always run in UTF-8 mode.
    if not sys.flags.utf8_mode:
        os.execve(sys.executable, [sys.executable, "-X", "utf8", *sys.argv], os.environ)

    from .bot import main as run

    run()
