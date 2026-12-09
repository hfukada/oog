"""`oog-usage [days]`: where oog's API spend went, from the ledger in state/oog.db."""

import sqlite3
import sys

from .config import config

QUERIES = [
    ("By day", """
        SELECT date(ts, 'localtime') AS day, COUNT(DISTINCT turn_id) AS turns, COUNT(*) AS calls,
               ROUND(SUM(cost_usd), 4) AS usd
        FROM api_calls WHERE ts >= datetime('now', ?) GROUP BY day ORDER BY day"""),
    ("By path and model", """
        SELECT path, COALESCE(model, '-') AS model, COUNT(*) AS calls,
               SUM(input_tokens) AS input, SUM(cache_write_tokens) AS cache_w, SUM(cache_read_tokens) AS cache_r,
               SUM(output_tokens) AS output, ROUND(SUM(cost_usd), 4) AS usd
        FROM api_calls WHERE ts >= datetime('now', ?) GROUP BY path, model ORDER BY usd DESC"""),
    ("By tool called (cost of the calls that requested it)", """
        WITH RECURSIVE split(tool, rest, cost) AS (
            SELECT '', tools || ',', cost_usd FROM api_calls WHERE tools IS NOT NULL AND ts >= datetime('now', ?)
            UNION ALL
            SELECT substr(rest, 1, instr(rest, ',') - 1), substr(rest, instr(rest, ',') + 1), cost
            FROM split WHERE rest <> '')
        SELECT tool, COUNT(*) AS uses, ROUND(SUM(cost), 4) AS usd FROM split WHERE tool <> ''
        GROUP BY tool ORDER BY usd DESC LIMIT 15"""),
    ("Most expensive turns", """
        SELECT datetime(ts, 'localtime') AS at, paths, models, calls, cost_usd AS usd, substr(tools, 1, 60) AS tools
        FROM turns WHERE ts >= datetime('now', ?) ORDER BY cost_usd DESC LIMIT 10"""),
]


def _table(cur: sqlite3.Cursor) -> None:
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    cells = [cols] + [["" if v is None else str(v) for v in r] for r in rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(cols))]
    for i, r in enumerate(cells):
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))
        if i == 0:
            print("  ".join("-" * w for w in widths))
    if not rows:
        print("(nothing yet)")


def main() -> None:
    days = int(sys.argv[1]) if len(sys.argv) > 1 else 7
    db = sqlite3.connect(config.state_dir / "oog.db")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'api_calls'").fetchone():
        sys.exit("No usage recorded yet: start oog and send it a message.")
    print(f"oog usage, last {days} days. Costs are estimates; fooood's own model calls aren't included.\n")
    for title, sql in QUERIES:
        print(f"== {title}")
        _table(db.execute(sql, (f"-{days} days",)))
        print()
