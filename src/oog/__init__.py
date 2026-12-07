"""Oog: a household agent on Discord, backed by the Claude Agent SDK and MCP servers."""


def main() -> None:
    from .bot import main as run

    run()
