"""Demand and trend signals from the price history archive, for arbitrage.

Two questions a below-market listing has to pass before it's worth flipping:

* Does this exact printing and finish actually trade?  ``printing_sales()`` counts
  copies sold on ManaPool over the last N days, from ``manapool_sales`` (complete
  from the archive's first day onward, 2026-10-26).
* Is the market price itself trustworthy right now?  ``card_market_trends()``
  follows the card-level market price (the lowest ManaPool market price across
  every printing and finish, the same reference ``arbitrage.find_candidates()``
  discounts against) day by day, so callers can skip cards that just spiked
  (buying "below market" at a peak) or are sliding (the market price lags the
  asks, so the discount is illusory).

Both read only archived printings: anything under ``history_min_price_usd`` in
every finish has no daily rows or sales.
"""
from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional


@dataclass
class MarketTrend:
    days: int                  # archive days with a market price in the window
    latest_usd: float          # card-level market on the most recent archived day
    median_usd: float          # median card-level market over the window
    change_pct: Optional[float]  # latest vs. ``change_days`` ago (None if no data then)

    @property
    def spike_pct(self) -> float:
        """How far the latest market sits above the window median, in percent."""
        return (self.latest_usd / self.median_usd - 1.0) * 100.0 if self.median_usd else 0.0


def archive_status(conn: sqlite3.Connection) -> tuple[int, Optional[str]]:
    """(number of ManaPool catalog days archived, latest as_of) — callers decide
    whether the archive is fresh enough to trust."""
    row = conn.execute(
        "SELECT COUNT(*), MAX(as_of) FROM ingest_runs WHERE source = 'manapool'"
    ).fetchone()
    return (row[0] or 0), row[1]


def printing_sales(
    conn: sqlite3.Connection,
    keys: Iterable[tuple[str, str]],
    days: int = 30,
    today: Optional[date] = None,
) -> dict[tuple[str, str], int]:
    """Copies sold per (scryfall_id, finish_id) over the last ``days`` days.

    finish_id is ManaPool's: "NF", "FO" or "ET". Keys with no archived sales are
    absent from the result (treat as 0).
    """
    keys = set(keys)
    if not keys:
        return {}
    cutoff = ((today or datetime.now(timezone.utc).date()) - timedelta(days=days)).isoformat()
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _arb_ids (scryfall_id TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _arb_ids")
    conn.executemany("INSERT OR IGNORE INTO _arb_ids VALUES (?)", [(sid,) for sid, _ in keys])
    rows = conn.execute(
        """
        SELECT p.scryfall_id, s.finish_id, SUM(s.quantity)
        FROM _arb_ids i
        JOIN printings p ON p.scryfall_id = i.scryfall_id
        JOIN manapool_sales s ON s.printing_id = p.id
        WHERE s.sold_at >= ?
        GROUP BY p.scryfall_id, s.finish_id
        """,
        (cutoff,),
    ).fetchall()
    conn.execute("DELETE FROM _arb_ids")
    return {(sid, fin): int(qty) for sid, fin, qty in rows if (sid, fin) in keys}


def card_market_trends(
    conn: sqlite3.Connection,
    names: Iterable[str],
    window_days: int = 60,
    change_days: int = 14,
    today: Optional[date] = None,
) -> dict[str, MarketTrend]:
    """Card-level market trend per card name (keys lowercased).

    Each day's card-level market is the lowest ManaPool market price across every
    archived printing and finish of that name.
    """
    names = {n.lower() for n in names if n}
    if not names:
        return {}
    today = today or datetime.now(timezone.utc).date()
    cutoff = (today - timedelta(days=window_days)).isoformat()
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _arb_names (name TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM _arb_names")
    conn.executemany("INSERT OR IGNORE INTO _arb_names VALUES (?)", [(n,) for n in names])
    rows = conn.execute(
        """
        SELECT LOWER(p.name), d.as_of,
               MIN(CASE WHEN d.market_cents IS NULL THEN d.market_foil_cents
                        WHEN d.market_foil_cents IS NULL THEN d.market_cents
                        WHEN d.market_cents < d.market_foil_cents THEN d.market_cents
                        ELSE d.market_foil_cents END)
        FROM _arb_names n
        JOIN printings p ON p.name = n.name COLLATE NOCASE
        JOIN manapool_daily d ON d.printing_id = p.id
        WHERE d.as_of >= ?
        GROUP BY LOWER(p.name), d.as_of
        ORDER BY d.as_of
        """,
        (cutoff,),
    ).fetchall()
    conn.execute("DELETE FROM _arb_names")

    series: dict[str, list[tuple[str, int]]] = {}
    for name, as_of, cents in rows:
        if cents:
            series.setdefault(name, []).append((as_of, cents))

    trends: dict[str, MarketTrend] = {}
    for name, points in series.items():
        latest_day, latest = points[-1]
        then = (date.fromisoformat(latest_day) - timedelta(days=change_days)).isoformat()
        earlier = [c for d, c in points if d <= then]
        trends[name] = MarketTrend(
            days=len(points),
            latest_usd=latest / 100.0,
            median_usd=statistics.median(c for _, c in points) / 100.0,
            change_pct=(latest / earlier[-1] - 1.0) * 100.0 if earlier else None,
        )
    return trends
