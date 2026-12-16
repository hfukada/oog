"""`!cost [days]`: daily API spend by usage category, as a stacked bar chart PNG plus a text summary."""

import io
import sqlite3
from collections import defaultdict
from datetime import date, timedelta

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402

from .config import config  # noqa: E402
from .cost import CATEGORIES, _conn  # noqa: E402

# Discord is usually dark: the dark-mode steps of the validated categorical palette, in fixed order.
SURFACE, TEXT, MUTED, GRID = "#191919", "#efefef", "#9c9c9c", "#2e2e2e"
COLORS = dict(zip(CATEGORIES, ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b"]))


def _guess(paths: set[str], models: str, tools: str) -> str:
    """Category for turns recorded before the ledger had one."""
    if "miles" in tools or "Skill" in tools or "sonnet" in models:
        return "running"
    if "mcp__house" in tools:
        return "house"
    if paths & {"food", "food-photo"} or "fooood" in tools or "daily_totals" in tools:
        return "food"
    if "schedule-parse" in paths:
        return "other"
    return "chat"


def daily(days: int) -> tuple[list[date], dict[str, dict[date, float]]]:
    """Every local day in the window (empty days included) and usd per category per day."""
    _conn()  # creates and migrates the ledger
    db = sqlite3.connect(config.state_dir / "oog.db")
    rows = db.execute(
        """SELECT COALESCE(turn_id, 'call-' || id), date(MIN(ts), 'localtime'), MAX(category),
                  GROUP_CONCAT(DISTINCT path), COALESCE(GROUP_CONCAT(DISTINCT model), ''),
                  COALESCE(GROUP_CONCAT(tools), ''), SUM(cost_usd)
           FROM api_calls WHERE ts >= datetime('now', ?) GROUP BY 1""",
        (f"-{days + 1} days",),
    ).fetchall()
    today = date.today()
    window = [today - timedelta(days=i) for i in range(days - 1, -1, -1)]
    out: dict[str, dict[date, float]] = defaultdict(lambda: defaultdict(float))
    for _, day, cat, paths, models, tools, usd in rows:
        d = date.fromisoformat(day)
        if d < window[0] or not usd:
            continue
        cat = cat if cat in COLORS else _guess(set(paths.split(",")), models, tools)
        out[cat][d] += usd
    return window, out


def _usd(v: float) -> str:
    return f"${v:.2f}" if v >= 0.01 or v == 0 else f"${v:.4f}"


def summary(window: list[date], data: dict[str, dict[date, float]]) -> str:
    total = sum(sum(v.values()) for v in data.values())
    today = sum(v.get(window[-1], 0.0) for v in data.values())
    lines = [f"**API cost, last {len(window)} days: {_usd(total)}** (today {_usd(today)}, "
             f"avg {_usd(total / len(window))}/day)"]
    for cat in sorted(data, key=lambda c: -sum(data[c].values())):
        usd = sum(data[cat].values())
        if usd:
            lines.append(f"- {cat}: {_usd(usd)} ({usd / total:.0%})")
    lines.append("-# Estimates from the ledger; fooood's own model calls aren't included.")
    return "\n".join(lines)


def render(window: list[date], data: dict[str, dict[date, float]]) -> bytes:
    cats = [c for c in CATEGORIES if sum(data.get(c, {}).values()) > 0]
    fig, ax = plt.subplots(figsize=(9, 4.2), dpi=150)
    fig.patch.set_facecolor(SURFACE)
    ax.set_facecolor(SURFACE)
    x = list(range(len(window)))
    bottoms = [0.0] * len(window)
    totals = [sum(data.get(c, {}).get(d, 0.0) for c in cats) for d in window]
    top = max(totals or [0]) or 0.01
    for c in cats:
        vals = [data[c].get(d, 0.0) for d in window]
        # The surface-colored edge is the gap between stacked segments.
        ax.bar(x, vals, 0.62, bottom=bottoms, color=COLORS[c], edgecolor=SURFACE, linewidth=1.2)
        bottoms = [b + v for b, v in zip(bottoms, vals)]
    for i, t in enumerate(totals):
        if t > 0:
            ax.text(i, t + top * 0.02, f"${t:.2f}" if t >= 0.01 else "<$0.01",
                    ha="center", va="bottom", fontsize=7.5, color=MUTED)
    ax.set_xlim(-0.6, len(window) - 0.4)
    ax.set_ylim(0, top * 1.15)
    step = max(1, len(window) // 14)
    ax.set_xticks(x[::step], [d.strftime("%a\n%b %d") if len(window) <= 14 else d.strftime("%b %d")
                                    for d in window][::step])
    ax.yaxis.set_major_formatter(lambda v, _: f"${v:.2f}")
    ax.tick_params(colors=MUTED, labelsize=8, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.set_title(f"oog API cost per day, by usage (last {len(window)} days)", color=TEXT, fontsize=11,
                 loc="left", pad=26)
    if cats:
        ax.legend(handles=[Patch(color=COLORS[c], label=c) for c in cats], loc="lower left", bbox_to_anchor=(0, 1.0), ncol=len(cats), frameon=False, fontsize=8.5,
                  labelcolor=TEXT, handlelength=1, handleheight=1, borderaxespad=0.2)
    fig.tight_layout()
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=SURFACE)
    plt.close(fig)
    return buf.getvalue()


def report(days: int) -> tuple[str, bytes]:
    window, data = daily(days)
    return summary(window, data), render(window, data)
