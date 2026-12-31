"""Arbitrage scanner — find ManaPool listings trading below market value.

Workflow
--------
1. Fetch all singles prices from ManaPool.
2. Pass 1 — card-level market floor: for each card name, find the minimum
   market_price_usd across ALL listings (all printings, all finishes, all
   conditions). ManaPool's market_price_usd is derived from transaction history
   and is more reliable than any single listing's asking price.
   - Cards where ANY version's market price < min_market_price_usd are fully
     ineligible — a $0.15 foil reprint marks the card as bulk even if older
     printings haven't repriced yet.
   - Listings with market_price_usd=None are excluded from the floor: no
     transaction history means no reliable signal even with many listings.
3. Pass 2 — scan LP+ (LP or NM) listings in any finish. An eligible card's
   listing priced below the card-level market floor is an arbitrage candidate.
   Using the card-level floor prevents inflated old-printing prices from
   generating false discount signals when a cheap reprint exists.
   The per-listing market_price_usd must be non-None to confirm the specific
   version has enough sales volume to be worth buying.
4. A listing is a candidate when:
     listing_price < card_min_market × (1 − min_discount_pct / 100)
   and card_min_market >= min_market_price_usd (excludes bulk)
   and available_quantity >= min_quantity (liquidity proxy).
5. Build a BuyListItem per candidate with max_price = card_min_market and
   foil = listing.finish (match the candidate's finish type). No set_code
   constraint — the optimizer finds the cheapest qualifying copy.
6. Demand rules (``DemandRules``, optional): the point of buying below market is
   to flip the card, so a deep discount on a card nobody trades is worthless —
   and those dominated the pool (on 2026-12-30, ~75% of candidate cards ranked
   past EDHREC #2000, and the deepest discounts were on hard-to-resell
   obscurities, which the optimizer's margin-per-dollar ranking tries first). Candidates must be popular (EDHREC rank), their exact
   printing/finish must have sold recently, and the card's market price must not
   be mid-spike or sliding. The last two read the price history archive and are
   skipped (with a warning) when it is missing or stale.
"""
from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from manabot.models import (
    BuyListItem,
    Condition,
    Finish,
    PriceListing,
)

try:
    from manabot.api.scryfall_bulk import ScryfallBulk
except ImportError:
    ScryfallBulk = None  # type: ignore[assignment,misc]

log = logging.getLogger(__name__)

# LP or better (LP, NM) in any finish are valid purchase targets.
# The card-level minimum market floor (not listing price) is the discount reference,
# so NM listings can be candidates when priced below that floor by other sellers.
_PURCHASE_CONDITIONS = {Condition.NM, Condition.LP}


@dataclass
class ArbitrageCandidate:
    listing: PriceListing        # discounted listing found
    market_price_usd: float      # card-level minimum market price (the discount baseline)
    discount_pct: float          # how far listing_price is below card_min_market (positive = below)
    buy_list_item: BuyListItem   # ready to pass to the optimizer
    liquidity_score: float = 0.0  # avg qty sold per 30 days (0 = unknown / not scored)
    edhrec_rank: int | None = None        # card popularity (None = unranked / not checked)
    printing_sales: int | None = None     # copies of this printing+finish sold recently (None = not checked)
    market_change_pct: float | None = None  # card market change over DemandRules.trend_change_days


@dataclass
class DemandRules:
    """Which below-market cards are worth flipping. ``None`` turns a rule off."""
    max_edhrec_rank: int | None = 2000   # card must be in EDHREC's top N
    min_printing_sales: int | None = 3   # copies of this printing+finish sold in sales_lookback_days
    sales_lookback_days: int = 30
    max_spike_pct: float | None = 50.0   # skip if card market is this far above its trailing median
    max_drop_pct: float | None = 20.0    # skip if card market fell this much over trend_change_days
    trend_window_days: int = 60
    trend_change_days: int = 14
    min_trend_days: int = 14             # archived days of a card's market needed to judge its trend
    max_archive_age_days: int = 3        # archive older than this (nightly ingest broken) → skip archive rules


def demand_rules(config: Any) -> DemandRules:
    """DemandRules from Config's arbitrage_* settings (0 turns a rule off)."""
    def _off(v):
        return v if v else None
    return DemandRules(
        max_edhrec_rank=_off(config.arbitrage_max_edhrec_rank),
        min_printing_sales=_off(config.arbitrage_min_printing_sales),
        sales_lookback_days=config.arbitrage_sales_lookback_days,
        max_spike_pct=_off(config.arbitrage_max_spike_pct),
        max_drop_pct=_off(config.arbitrage_max_drop_pct),
    )


def _finish_ids(finish: Finish) -> tuple[str, ...]:
    """ManaPool finish_ids a listing's finish covers (etched listings parse as foil)."""
    return ("FO", "ET") if finish == Finish.FOIL else ("NF",)


def find_candidates(
    listings: list[PriceListing],
    scryfall: "ScryfallBulk | None" = None,
    min_discount_pct: float = 10.0,
    min_quantity: int = 20,
    min_market_price_usd: float = 2.00,
    target_quantity: int = 1,
    min_set_age_days: int = 30,
    catalog_records: list[dict] | None = None,
    min_liquidity_sales: float = 0.0,
    liquidity_lookback_days: int = 60,
    demand: DemandRules | None = None,
    history_db_path: Path | None = None,
    today: date | None = None,
) -> list[ArbitrageCandidate]:
    """Scan all listings and return arbitrage candidates sorted by discount depth.

    Args:
        listings:              All fetched PriceListing objects.
        scryfall:              ScryfallBulk instance for sanctioned-card filtering.
        min_discount_pct:      Minimum % below market floor to qualify (e.g. 10.0).
        min_quantity:          Minimum available_quantity as a liquidity proxy (default 20).
        min_market_price_usd:  Minimum market price; excludes bulk cards (default $2.00).
        target_quantity:       Quantity to put in each generated BuyListItem (default 1).
        catalog_records:       Optional ManaPool catalog records for liquidity scoring.
        min_liquidity_sales:   Minimum sales/30d to include a card (0 = no filter).
        liquidity_lookback_days: Days to count sales for liquidity score.
        demand:                Popularity / liquidity / trend rules (None = off). The
                               EDHREC rule needs ``scryfall``; the others need
                               ``history_db_path`` (the price history archive).
        history_db_path:       Price history archive for the sales and trend rules.

    Returns:
        List of ArbitrageCandidate sorted by discount_pct descending (best deal first).
    """
    # Pass 1: card-level minimum market_price_usd, across ALL printings and ALL finishes.
    # ManaPool's market_price_usd reflects actual transaction history for each version.
    # Taking the card-level minimum ensures a cheap reprint correctly deflates the
    # reference price for older printings that haven't repriced yet.
    # Listings with market_price_usd=None are excluded — no transaction history.
    card_min_market: dict[str, float] = {}
    for listing in listings:
        mp = listing.market_price_usd
        if mp is None:
            continue
        current = card_min_market.get(listing.card_name)
        if current is None or mp < current:
            card_min_market[listing.card_name] = mp

    # Cards where ANY version's market price falls below the threshold are fully
    # ineligible — a cheap foil reprint signals the card has no arbitrage value
    # even if older printings have inflated market prices.
    ineligible_cards: set[str] = {
        name for name, price in card_min_market.items()
        if price < min_market_price_usd
    }

    # Pass 2: LP+ listings (any finish) priced below the card-level market floor.
    candidates: list[ArbitrageCandidate] = []
    skipped_unsanctioned = 0
    skipped_tokens = 0
    skipped_new_sets = 0
    skipped_unplayable = 0

    for listing in listings:
        if listing.condition not in _PURCHASE_CONDITIONS:
            continue
        if not listing.scryfall_id:
            # Double-sided tokens ("Tribble // Clue") come with no scryfall_id. The
            # name-based is_token() check misses them, and the optimizer can't
            # identify them anyway (no card_id lookup), so they'd only be dropped later.
            skipped_tokens += 1
            continue
        if listing.card_name in ineligible_cards:
            continue

        card_market = card_min_market.get(listing.card_name)
        if card_market is None:
            continue  # card has no market data at all — skip

        if listing.market_price_usd is None:
            continue  # this specific version has insufficient sales volume — skip

        if listing.quantity_available < min_quantity:
            continue
        if scryfall is not None and scryfall.is_token(listing.card_name):
            skipped_tokens += 1
            continue
        if scryfall is not None and not scryfall.is_sanctioned(listing.card_name):
            skipped_unsanctioned += 1
            continue
        if scryfall is not None and scryfall.is_recently_released(listing.set_code, days=min_set_age_days):
            skipped_new_sets += 1
            continue
        if scryfall is not None and not scryfall.is_playable_set(listing.set_code):
            # WC gold borders, Un-sets: below market because nobody wants them.
            skipped_unplayable += 1
            continue
        if listing.price_usd >= card_market:
            continue

        discount_pct = (1.0 - listing.price_usd / card_market) * 100.0
        if discount_pct < min_discount_pct - 1e-9:
            continue

        item = BuyListItem(
            card_name=listing.card_name,
            scryfall_id=listing.scryfall_id,
            target_quantity=target_quantity,
            max_price_usd=round(card_market, 2),
            min_condition=Condition.LP,
            foil=listing.finish,
        )
        candidates.append(ArbitrageCandidate(
            listing=listing,
            market_price_usd=card_market,
            discount_pct=discount_pct,
            buy_list_item=item,
        ))

    # Liquidity scoring via catalog recent_sales
    if catalog_records is not None:
        from manabot.api.manapool_catalog import build_variant_index, get_liquidity_score
        variant_index = build_variant_index(catalog_records)
        skipped_illiquid = 0
        scored: list[ArbitrageCandidate] = []
        for c in candidates:
            # Use NM/NF/EN as the representative variant for liquidity — most traded
            finish_id = "FO" if c.listing.finish == Finish.FOIL else "NF"
            key = (c.listing.scryfall_id, "NM", finish_id, "EN")
            variant = variant_index.get(key)
            score = get_liquidity_score(
                variant.recent_sales if variant else [],
                lookback_days=liquidity_lookback_days,
            )
            c.liquidity_score = score
            if min_liquidity_sales > 0.0 and score < min_liquidity_sales:
                skipped_illiquid += 1
                continue
            scored.append(c)
        if skipped_illiquid:
            log.info("Filtered out %d illiquid candidate(s) (< %.1f sales/30d)", skipped_illiquid, min_liquidity_sales)
        candidates = scored

    # ManaPool's price feed has one row per condition, and the LP row's price is
    # the lowest LP-or-better ask, so one cheap NM copy shows up as both an NM and
    # an LP candidate. Keep one per printing+finish (cheapest; NM on a tie), or the
    # cart asks for a second copy and the budget counts the same copy twice.
    best: dict[tuple[str, Finish], ArbitrageCandidate] = {}
    for c in candidates:
        key = (c.listing.scryfall_id, c.listing.finish)
        cur = best.get(key)
        if cur is None or (c.listing.price_usd, c.listing.condition != Condition.NM) < (
                cur.listing.price_usd, cur.listing.condition != Condition.NM):
            best[key] = c
    if len(best) < len(candidates):
        log.info("Merged %d duplicate condition row(s) of the same printing", len(candidates) - len(best))
    candidates = list(best.values())

    if demand is not None:
        candidates = _apply_demand_rules(candidates, demand, scryfall, history_db_path, today)

    candidates.sort(key=lambda c: c.discount_pct, reverse=True)
    if skipped_unplayable:
        log.info("Filtered out %d listing(s) from non-playable sets", skipped_unplayable)
    if skipped_tokens:
        log.info("Filtered out %d token card listing(s)", skipped_tokens)
    if skipped_unsanctioned:
        log.info("Filtered out %d non-sanctioned card listing(s)", skipped_unsanctioned)
    if skipped_new_sets:
        log.info("Filtered out %d listing(s) from sets released in the last %d days", skipped_new_sets, min_set_age_days)
    log.info(
        "Arbitrage scan: %d candidates (min discount %.0f%%, min qty %d)",
        len(candidates), min_discount_pct, min_quantity,
    )
    return candidates


def _apply_demand_rules(
    candidates: list[ArbitrageCandidate],
    rules: DemandRules,
    scryfall: "ScryfallBulk | None",
    history_db_path: Path | None,
    today: date | None,
) -> list[ArbitrageCandidate]:
    """Drop candidates that wouldn't flip easily — see DemandRules."""
    if not candidates:
        return candidates
    before = len(candidates)

    if rules.max_edhrec_rank is not None:
        if scryfall is None:
            log.warning("No Scryfall data — EDHREC popularity rule skipped")
        else:
            kept = []
            for c in candidates:
                c.edhrec_rank = scryfall.edhrec_rank(c.listing.card_name)
                if c.edhrec_rank is not None and c.edhrec_rank <= rules.max_edhrec_rank:
                    kept.append(c)
            log.info("EDHREC top %d: kept %d of %d candidate(s)",
                     rules.max_edhrec_rank, len(kept), len(candidates))
            candidates = kept

    wants_archive = (rules.min_printing_sales is not None
                     or rules.max_spike_pct is not None or rules.max_drop_pct is not None)
    if candidates and wants_archive:
        try:
            conn = _open_archive(history_db_path, rules, today)
        except sqlite3.Error as e:
            log.warning("Price history archive unreadable (%s) — arbitrage sales/trend rules skipped", e)
            conn = None
        if conn is not None:
            try:
                candidates = _apply_archive_rules(conn, candidates, rules, today)
            except sqlite3.Error as e:
                # e.g. locked while the nightly ingest writes (~02:00-02:45)
                log.warning("Price history archive query failed (%s) — arbitrage sales/trend rules skipped", e)
            finally:
                conn.close()

    log.info("Demand rules: %d of %d candidate(s) kept", len(candidates), before)
    return candidates


def _open_archive(path: Path | None, rules: DemandRules, today: date | None) -> sqlite3.Connection | None:
    """The price history archive, or None (with a warning) if missing or stale."""
    from manabot.forecast.signals import archive_status

    if path is None or not Path(path).exists():
        log.warning("No price history archive (%s) — arbitrage sales/trend rules skipped", path)
        return None
    # Read-only: never create or modify the archive. The temp tables used by the
    # signal queries live in the connection's temp schema, which ro allows.
    conn = sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    days, latest = archive_status(conn)
    today = today or datetime.now(timezone.utc).date()
    if not latest or (today - date.fromisoformat(latest)).days > rules.max_archive_age_days:
        log.warning("Price history archive is stale (latest ManaPool day %s) — "
                    "arbitrage sales/trend rules skipped", latest)
        conn.close()
        return None
    if days < rules.sales_lookback_days:
        log.info("Price history archive covers %d day(s), less than the %d-day sales lookback",
                 days, rules.sales_lookback_days)
    return conn


def _apply_archive_rules(
    conn: sqlite3.Connection,
    candidates: list[ArbitrageCandidate],
    rules: DemandRules,
    today: date | None,
) -> list[ArbitrageCandidate]:
    from manabot.forecast.signals import card_market_trends, printing_sales

    sales: dict[tuple[str, str], int] = {}
    if rules.min_printing_sales is not None:
        sales = printing_sales(
            conn,
            {(c.listing.scryfall_id, fin) for c in candidates for fin in _finish_ids(c.listing.finish)},
            days=rules.sales_lookback_days, today=today,
        )
    trends = {}
    if rules.max_spike_pct is not None or rules.max_drop_pct is not None:
        trends = card_market_trends(
            conn, {c.listing.card_name for c in candidates},
            window_days=rules.trend_window_days, change_days=rules.trend_change_days, today=today,
        )

    kept: list[ArbitrageCandidate] = []
    illiquid = spiking = falling = 0
    for c in candidates:
        if rules.min_printing_sales is not None:
            c.printing_sales = sum(
                sales.get((c.listing.scryfall_id, fin), 0) for fin in _finish_ids(c.listing.finish)
            )
            if c.printing_sales < rules.min_printing_sales:
                illiquid += 1
                continue
        trend = trends.get(c.listing.card_name.lower())
        if trend is not None and trend.days >= rules.min_trend_days:
            c.market_change_pct = trend.change_pct
            if rules.max_spike_pct is not None and trend.spike_pct > rules.max_spike_pct:
                spiking += 1
                continue
            if (rules.max_drop_pct is not None and trend.change_pct is not None
                    and trend.change_pct < -rules.max_drop_pct):
                falling += 1
                continue
        kept.append(c)

    if illiquid:
        log.info("Filtered out %d candidate(s) whose printing sold < %d in %d days",
                 illiquid, rules.min_printing_sales, rules.sales_lookback_days)
    if spiking:
        log.info("Filtered out %d candidate(s) whose market is > %.0f%% above its %d-day median",
                 spiking, rules.max_spike_pct, rules.trend_window_days)
    if falling:
        log.info("Filtered out %d candidate(s) whose market fell > %.0f%% in %d days",
                 falling, rules.max_drop_pct, rules.trend_change_days)
    return kept


def candidates_to_match_results(
    candidates: list[ArbitrageCandidate],
) -> list:
    """Wrap candidates as MatchResult objects so they work with the optimizer."""
    from manabot.models import MatchResult, MatchStatus

    results = []
    for c in candidates:
        results.append(MatchResult(
            buy_list_item=c.buy_list_item,
            listings=[c.listing],
            best_price=c.listing.price_usd,
            is_good_buy=True,
            status=MatchStatus.MATCHED,
        ))
    return results
