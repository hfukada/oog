"""Usage ledger: one row per model API call in state/oog.db, so spend can be checked over time.

Each Discord message is a turn; every call made to answer it (router, food, agent, subagents)
carries the same turn_id, so a turn's total and the tools it used can be added up.
See README "Usage" for queries.
"""

import contextvars
import logging
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .config import config

log = logging.getLogger(__name__)

# $ per 1M tokens: input, output, cache read. Cache writes are 1.25x input (5-minute) or 2x (1-hour).
# Haiku's cache-read rate is assumed at the usual 0.1x of input.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-opus-5-5": (4.00, 20.00, 0.20),
}
WEB_SEARCH_USD = 0.01  # $10 per 1,000 searches

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_calls (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,              -- UTC, ISO 8601
    turn_id TEXT,                  -- one Discord message; groups every call made to answer it
    conversation_id INTEGER,       -- thread or DM channel
    user_id INTEGER,
    path TEXT NOT NULL,            -- router | food | food-photo | agent | subagent | agent-background | schedule-parse
    model TEXT,
    input_tokens INTEGER,
    cache_write_tokens INTEGER,
    cache_read_tokens INTEGER,
    output_tokens INTEGER,
    web_searches INTEGER,
    cost_usd REAL,                 -- estimate from PRICES; NULL when unknown (e.g. fooood's own model calls)
    tools TEXT,                    -- tools this response called, comma-separated
    stop_reason TEXT,
    message_id TEXT,
    session_id TEXT,
    category TEXT                  -- what the turn was for: running | house | food | chat | other
);
CREATE INDEX IF NOT EXISTS api_calls_ts ON api_calls (ts);
CREATE INDEX IF NOT EXISTS api_calls_turn ON api_calls (turn_id);

-- The agent SDK reports a session's cost cumulatively across resumes; the last total, to diff.
CREATE TABLE IF NOT EXISTS session_cost (session_id TEXT PRIMARY KEY, usd REAL NOT NULL);

DROP VIEW IF EXISTS turns;
CREATE VIEW turns AS
SELECT turn_id, MIN(ts) AS ts, conversation_id, user_id,
       GROUP_CONCAT(DISTINCT path) AS paths,
       GROUP_CONCAT(DISTINCT model) AS models,
       GROUP_CONCAT(NULLIF(tools, ''), ',') AS tools,
       COUNT(*) AS calls,
       SUM(input_tokens) AS input_tokens, SUM(cache_write_tokens) AS cache_write_tokens,
       SUM(cache_read_tokens) AS cache_read_tokens, SUM(output_tokens) AS output_tokens,
       ROUND(SUM(cost_usd), 4) AS cost_usd
FROM api_calls GROUP BY turn_id;

DROP VIEW IF EXISTS daily;
CREATE VIEW daily AS
SELECT date(ts, 'localtime') AS day, path, model, COUNT(*) AS calls,
       SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
       ROUND(SUM(cost_usd), 4) AS cost_usd
FROM api_calls GROUP BY day, path, model;
"""


@dataclass
class Turn:
    conversation_id: int | None = None
    user_id: int | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    category: str | None = None


current: contextvars.ContextVar[Turn | None] = contextvars.ContextVar("turn", default=None)

_db: sqlite3.Connection | None = None


def _conn() -> sqlite3.Connection:
    global _db
    if _db is None:
        config.state_dir.mkdir(parents=True, exist_ok=True)
        _db = sqlite3.connect(config.state_dir / "oog.db")
        if _db.execute("SELECT 1 FROM sqlite_master WHERE name = 'api_calls'").fetchone() and not any(
                c[1] == "category" for c in _db.execute("PRAGMA table_info(api_calls)")):
            _db.execute("ALTER TABLE api_calls ADD COLUMN category TEXT")  # ledgers from before categories
        _db.executescript(SCHEMA)
        _db.execute("DROP TABLE IF EXISTS spend_by_day")  # replaced by api_calls
        _db.commit()
    return _db


def start_turn(conversation_id: int, user_id: int) -> Turn:
    t = Turn(conversation_id, user_id)
    current.set(t)
    return t


CATEGORIES = ["running", "house", "food", "chat", "other"]  # chart order; the costliest first


def category_for(domains: set[str] | list[str]) -> str:
    """One category per turn: the domain that drives its cost (running uses the stronger model)."""
    for c in ("running", "house", "food"):
        if c in domains:
            return c
    return "chat"


def set_category(category: str) -> None:
    """Tag the current turn, including calls already recorded for it (the router runs before the decision)."""
    t = current.get()
    if t is None:
        return
    t.category = category
    try:
        db = _conn()
        db.execute("UPDATE api_calls SET category = ? WHERE turn_id = ?", (category, t.id))
        db.commit()
    except Exception:
        log.exception("usage ledger update failed")


def _get(u: Any, key: str) -> int:
    v = u.get(key) if isinstance(u, dict) else getattr(u, key, None)
    return v or 0


def usd(model: str | None, usage: Any) -> float | None:
    """Cost of one API response's usage (an SDK Usage object or a dict). None for an unpriced model."""
    p = PRICES.get(model or "")
    if p is None or usage is None:
        return None
    inp, out, read = p
    cc = (usage.get("cache_creation") if isinstance(usage, dict) else getattr(usage, "cache_creation", None)) or {}
    w1h = _get(cc, "ephemeral_1h_input_tokens")
    w5m = _get(usage, "cache_creation_input_tokens") - w1h
    return (
        _get(usage, "input_tokens") * inp
        + w5m * inp * 1.25
        + w1h * inp * 2
        + _get(usage, "cache_read_input_tokens") * read
        + _get(usage, "output_tokens") * out
    ) / 1e6 + _searches(usage) * WEB_SEARCH_USD


def _searches(usage: Any) -> int:
    stu = usage.get("server_tool_use") if isinstance(usage, dict) else getattr(usage, "server_tool_use", None)
    return _get(stu, "web_search_requests") if stu else 0


def record(
    path: str,
    model: str | None,
    usage: Any = None,
    *,
    tools: list[str] | None = None,
    stop_reason: str | None = None,
    message_id: str | None = None,
    session_id: str | None = None,
    cost_usd: float | None = None,
) -> float | None:
    """Write one call to the ledger; returns its cost. Never raises: the ledger must not break a reply."""
    if cost_usd is None and usage is not None:
        cost_usd = usd(model, usage)
    t = current.get()
    try:
        db = _conn()
        db.execute(
            "INSERT INTO api_calls (ts, turn_id, conversation_id, user_id, path, model, input_tokens,"
            " cache_write_tokens, cache_read_tokens, output_tokens, web_searches, cost_usd, tools,"
            " stop_reason, message_id, session_id, category) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                t.id if t else None, t.conversation_id if t else None, t.user_id if t else None,
                path, model,
                *((_get(usage, "input_tokens"), _get(usage, "cache_creation_input_tokens"),
                   _get(usage, "cache_read_input_tokens"), _get(usage, "output_tokens"), _searches(usage))
                  if usage is not None else (None,) * 5),
                cost_usd, ",".join(tools or []) or None, stop_reason, message_id, session_id,
                t.category if t else None,
            ),
        )
        db.commit()
    except Exception:
        log.exception("usage ledger write failed")
    return cost_usd


def session_delta(prev_session: str | None, session_id: str | None, total: float | None) -> float | None:
    """This turn's cost from the agent SDK's cumulative session total.
    None when the session predates the ledger (no earlier total to subtract)."""
    if total is None:
        return None
    db = _conn()
    prev: float | None = 0.0
    if prev_session:
        row = db.execute("SELECT usd FROM session_cost WHERE session_id = ?", (prev_session,)).fetchone()
        prev = row[0] if row else None
    if session_id:
        db.execute("INSERT OR REPLACE INTO session_cost (session_id, usd) VALUES (?, ?)", (session_id, total))
        db.commit()
    return None if prev is None else max(total - prev, 0.0)


def today() -> float:
    row = _conn().execute(
        "SELECT SUM(cost_usd) FROM api_calls WHERE date(ts, 'localtime') = date('now', 'localtime')"
    ).fetchone()
    return row[0] or 0.0


def fmt(amount: float | None) -> str:
    """'$0.0123 (today $0.41)'. Call after the amount is recorded."""
    if amount is None:
        return "$? (unpriced model)"
    return f"${amount:.4f} (today ${today():.2f})"
