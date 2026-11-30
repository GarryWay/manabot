from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from manabot.analyzer import analyze, summarize
from manabot.forecast.history import find_archived_scryfall_id, get_daily_low_history, init_history_db
from manabot.models import (
    BuyListItem,
    Condition,
    Finish,
    MatchResult,
    MatchStatus,
    PriceListing,
    TrendDirection,
)

NOW = datetime.now(timezone.utc)
BOLT_ID = "e3285e6b-3e79-4d7c-bf96-d920f973b122"


def make_listing(price: float, days_ago: int = 0) -> PriceListing:
    return PriceListing(
        scryfall_id=BOLT_ID,
        card_name="Lightning Bolt",
        set_code="LEB",
        condition=Condition.NM,
        finish=Finish.NONFOIL,
        price_usd=price,
        quantity_available=4,
        seller_id="seller1",
        fetched_at=NOW - timedelta(days=days_ago),
    )


def make_result(best_price: float, scryfall_id: str = BOLT_ID) -> MatchResult:
    item = BuyListItem(
        card_name="Lightning Bolt",
        scryfall_id=scryfall_id,
        target_quantity=4,
        max_price_usd=2.00,
        min_condition=Condition.LP,
    )
    listing = make_listing(best_price)
    return MatchResult(
        buy_list_item=item,
        listings=[listing],
        best_price=best_price,
        is_good_buy=best_price <= 2.00,
        status=MatchStatus.MATCHED,
    )


@pytest.fixture
def conn():
    """The nightly price history archive -- the analyzer's trend source."""
    c = init_history_db(Path(":memory:"))
    yield c
    c.close()


def archive_low(conn, low_usd: float, days_ago: int, scryfall_id: str = BOLT_ID,
                foil_usd: float | None = None, name: str = "Lightning Bolt",
                released_at: str = "1993-08-05") -> None:
    """Seed one manapool_daily row (lowest ask) as the nightly ingest would."""
    conn.execute(
        "INSERT OR IGNORE INTO printings (scryfall_id, name, released_at) VALUES (?, ?, ?)",
        (scryfall_id, name, released_at),
    )
    pid = conn.execute("SELECT id FROM printings WHERE scryfall_id = ?", (scryfall_id,)).fetchone()[0]
    as_of = (NOW - timedelta(days=days_ago)).date().isoformat()
    conn.execute(
        "INSERT INTO manapool_daily (printing_id, as_of, low_cents, low_foil_cents) VALUES (?, ?, ?, ?)",
        (pid, as_of, round(low_usd * 100), round(foil_usd * 100) if foil_usd is not None else None),
    )
    conn.commit()


def test_trend_new_when_no_history(conn):
    results = analyze([make_result(1.50)], conn)
    assert results[0].trend is not None
    assert results[0].trend.direction == TrendDirection.NEW


def test_trend_down_when_price_dropped(conn):
    archive_low(conn, 2.00, days_ago=6)
    results = analyze([make_result(1.50)], conn)
    assert results[0].trend.direction == TrendDirection.DOWN


def test_trend_up_when_price_rose(conn):
    archive_low(conn, 1.00, days_ago=6)
    results = analyze([make_result(1.50)], conn)
    assert results[0].trend.direction == TrendDirection.UP


def test_trend_flat_within_threshold(conn):
    archive_low(conn, 1.50, days_ago=6)
    results = analyze([make_result(1.52)], conn, trend_threshold_pct=5.0)
    assert results[0].trend.direction == TrendDirection.FLAT


def test_trend_boundary_exactly_at_threshold(conn):
    # 4.9% change — should be FLAT (below threshold)
    archive_low(conn, 1.00, days_ago=6)
    results = analyze([make_result(1.049)], conn, trend_threshold_pct=5.0)
    assert results[0].trend.direction == TrendDirection.FLAT


def test_trend_just_over_threshold(conn):
    archive_low(conn, 1.00, days_ago=6)
    results = analyze([make_result(1.051)], conn, trend_threshold_pct=5.0)
    assert results[0].trend.direction == TrendDirection.UP


def test_unresolved_items_skipped(conn):
    item = BuyListItem(
        card_name="Nonexistent Card",
        scryfall_id=None,
        target_quantity=1,
        max_price_usd=1.00,
        min_condition=Condition.NM,
    )
    result = MatchResult(buy_list_item=item, status=MatchStatus.UNRESOLVED)
    results = analyze([result], conn)
    assert results[0].trend is None


def test_summarize():
    r1 = make_result(1.00)
    r1.is_good_buy = True
    r2 = make_result(5.00)
    r2.is_good_buy = False
    r3 = MatchResult(
        buy_list_item=r1.buy_list_item,
        status=MatchStatus.UNRESOLVED,
    )
    summary = summarize([r1, r2, r3])
    assert summary["total_checked"] == 3
    assert summary["good_buy_count"] == 1
    assert summary["unresolved_count"] == 1


def test_daily_low_history_takes_lowest_finish_and_respects_window(conn):
    archive_low(conn, 2.00, days_ago=3, foil_usd=1.50)   # foil cheaper that day
    archive_low(conn, 1.80, days_ago=1)
    archive_low(conn, 9.99, days_ago=40)                   # outside a 7-day window
    history = get_daily_low_history(conn, BOLT_ID, days=7)
    assert [price for _, price in history] == [1.50, 1.80]


def test_find_archived_scryfall_id_prefers_newest_printing_with_prices(conn):
    archive_low(conn, 1.00, days_ago=1, scryfall_id="old-bolt", released_at="1993-08-05")
    archive_low(conn, 1.00, days_ago=1, scryfall_id="new-bolt", released_at="2024-01-01")
    conn.execute("INSERT INTO printings (scryfall_id, name, released_at) VALUES ('unarchived', 'Lightning Bolt', '2026-01-01')")
    assert find_archived_scryfall_id(conn, "lightning bolt") == "new-bolt"
    assert find_archived_scryfall_id(conn, "Nonexistent") is None
