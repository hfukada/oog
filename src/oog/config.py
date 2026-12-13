"""Settings from the environment (.env in the repo root is loaded first)."""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def _ids(name: str) -> set[int]:
    return {int(x) for x in os.environ.get(name, "").replace(" ", "").split(",") if x}


@dataclass(frozen=True)
class Config:
    discord_token: str = os.environ.get("DISCORD_TOKEN", "")
    owner_ids: set[int] = field(default_factory=lambda: _ids("OOG_OWNER_IDS"))
    household_ids: set[int] = field(default_factory=lambda: _ids("OOG_HOUSEHOLD_IDS"))
    channel_ids: set[int] = field(default_factory=lambda: _ids("OOG_CHANNEL_IDS"))

    # Cheapest model first: routing, food and general chat. Coaching (miles + pacer) gets the stronger one.
    cheap_model: str = os.environ.get("OOG_CHEAP_MODEL", "claude-haiku-5-5")
    coach_model: str = os.environ.get("OOG_COACH_MODEL", os.environ.get("OOG_MODEL", "claude-sonnet-5-5"))

    @property
    def router_model(self) -> str:
        return self.cheap_model

    @property
    def food_model(self) -> str:
        return self.cheap_model
    max_concurrent: int = int(os.environ.get("OOG_MAX_CONCURRENT", "2"))
    max_turns: int = int(os.environ.get("OOG_MAX_TURNS", "40"))

    state_dir: Path = Path(os.environ.get("OOG_STATE_DIR", ROOT / "state"))

    miles_mcp_url: str = os.environ.get("MILES_MCP_URL", "http://vark:8000/mcp")
    miles_plugin: str = os.environ.get("MILES_PLUGIN_PATH", "")
    pacer_plugin: str = os.environ.get("PACER_PLUGIN_PATH", "")
    house_browser_mcp_url: str = os.environ.get("HOUSE_BROWSER_MCP_URL", "http://vark:8010/mcp")
    fooood_mcp_url: str = os.environ.get("FOOOOD_MCP_URL", "https://fooood.oog.fukada.us/mcp")

    @property
    def claude_config_dir(self) -> Path:
        # Oog's own Claude Code home: its sessions, and none of your personal
        # plugins, connectors or login.
        return self.state_dir / "claude"

    @property
    def workdir(self) -> Path:
        return self.state_dir / "work"


config = Config()
