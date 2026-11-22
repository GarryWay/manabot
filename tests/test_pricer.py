"""Unit tests for the seller inventory pricing engine."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from manabot.api.manapool_catalog import CatalogVariant
from manabot.models import Condition, Finish
from manabot.pricer import (
    HARD_FLOOR_USD,
    PricingConfig,
    PriceRecommendation,
    _project_price,
    compute_price,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _variant(
    scryfall_id: str = "abc-123",
    condition_id: str = "NM",
    finish_id: str = "NF",
    language_id: str = "EN",
    low_price_usd: float = 0.0,
    recent_sales: list[dict] | None = None,
    market_price_usd: float | None = None,
) -> CatalogVariant:
    return CatalogVariant(
        scryfall_id=scryfall_id,
        card_name="Test Card",
        set_code="TST",
        condition_id=condition_id,
        finish_id=finish_id,
        language_id=language_id,
        low_price_usd=low_price_usd,
        available_quantity=5,
        recent_sales=recent_sales or [],
        market_price_usd=market_price_usd,
    )


def _sale(price_cents: int, days_ago: float) -> dict:
    dt = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {"created_at": dt.isoformat(), "price": price_cents, "quantity": 1}


def _compute(
    variant: CatalogVariant | None,
    current_price: float = 5.00,
    config: PricingConfig | None = None,
) -> PriceRecommendation:
    return compute_price(
        listing_scryfall_id="abc-123",
        listing_card_name="Test Card",
        listing_set_code="TST",
        listing_condition=Condition.NM,
        listing_finish=Finish.NONFOIL,
        listing_language="EN",
        listing_current_price_usd=current_price,
        catalog_variant=variant,
        config=config or PricingConfig(),
    )


DEFAULT_CONFIG = PricingConfig(race_to_bottom_threshold=0.20)


# ---------------------------------------------------------------------------
# Tests: no data
# ---------------------------------------------------------------------------

def test_none_catalog_variant_returns_no_change():
    rec = _compute(None, current_price=3.00)
    assert rec.reason == "no_data"
    assert rec.should_update is False
    assert rec.new_price_usd == 3.00
    assert rec.trend_target_usd is None


def test_no_sales_no_listings_returns_no_change():
    v = _variant(low_price_usd=0.0, recent_sales=[])
    rec = _compute(v, current_price=3.00)
    assert rec.reason == "no_data"
    assert rec.should_update is False
    assert rec.trend_target_usd is None


# ---------------------------------------------------------------------------
# Tests: regression-based pricing with low_price
# ---------------------------------------------------------------------------

def test_beat_low_price_by_one_cent():
    """5 flat sales at $5, low=$4.99 — regression projects ~$5, beats low by 1 cent."""
    sales = [_sale(500, days_ago=i * 2) for i in range(5)]
    v = _variant(low_price_usd=4.99, recent_sales=sales)
    rec = _compute(v, current_price=6.00, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_beat_low"
    assert rec.new_price_usd == pytest.approx(4.98, abs=0.02)
    assert rec.trend_target_usd == pytest.approx(4.98, abs=0.02)


def test_race_to_bottom_holds_at_projection():
    """Sales trend ~$5, low=$2.00 (60% below projection threshold) — price at projection."""
    sales = [_sale(500, days_ago=i * 3) for i in range(10)]
    v = _variant(low_price_usd=2.00, recent_sales=sales)
    rec = _compute(v, current_price=6.00, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_race_to_bottom"
    # Should be near $5.00, not $1.99
    assert rec.new_price_usd > 3.00
    assert rec.new_price_usd == pytest.approx(rec.trend_target_usd, abs=0.01)


def test_flat_trend_no_listings():
    """5 sales all at $5, no low_price — project to ~$5."""
    sales = [_sale(500, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=6.00, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_no_listings"
    assert rec.trend_target_usd == pytest.approx(5.00, abs=0.10)
    assert rec.new_price_usd == pytest.approx(5.00, abs=0.10)


def test_upward_trend_projected_to_today():
    """10 sales increasing from $3→$6 over 30 days — today's projection > $5."""
    n = 10
    sales = [_sale(int((300 + i * 33)), days_ago=(n - i - 1) * 3) for i in range(n)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=3.00, config=DEFAULT_CONFIG)
    assert rec.trend_target_usd is not None
    assert rec.trend_target_usd > 5.00


def test_downward_trend_projected_to_today():
    """10 sales decreasing from $6→$3 over 30 days — today's projection < $4."""
    n = 10
    sales = [_sale(int((600 - i * 33)), days_ago=(n - i - 1) * 3) for i in range(n)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=7.00, config=DEFAULT_CONFIG)
    assert rec.trend_target_usd is not None
    assert rec.trend_target_usd < 4.00


# ---------------------------------------------------------------------------
# Tests: hard floor
# ---------------------------------------------------------------------------

def test_hard_floor_applied():
    """Trend projects to ~$0.05 — hard floor of $0.15 enforced."""
    sales = [_sale(5, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=1.00, config=DEFAULT_CONFIG)
    assert rec.reason == "hard_floor"
    assert rec.new_price_usd == HARD_FLOOR_USD


def test_trend_target_unaffected_by_hard_floor():
    """Hard floor affects new_price_usd but trend_target_usd stays at the projected value."""
    sales = [_sale(5, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=1.00, config=DEFAULT_CONFIG)
    assert rec.new_price_usd == HARD_FLOOR_USD
    assert rec.trend_target_usd is not None
    assert rec.trend_target_usd < HARD_FLOOR_USD  # trend was below the floor


# ---------------------------------------------------------------------------
# Tests: single-sale fallback
# ---------------------------------------------------------------------------

def test_single_sale_no_low_price():
    """One sale at $4.00, no listings — single-sale fallback returns $4.00."""
    v = _variant(low_price_usd=0.0, recent_sales=[_sale(400, days_ago=5)])
    rec = _compute(v, current_price=5.00, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_no_listings"
    assert rec.trend_target_usd == pytest.approx(4.00, abs=0.01)


def test_single_sale_with_competitive_low():
    """One sale at $4.00, low=$3.50 — beat low by 1 cent → $3.49."""
    v = _variant(low_price_usd=3.50, recent_sales=[_sale(400, days_ago=5)])
    rec = _compute(v, current_price=5.00, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_beat_low"
    assert rec.new_price_usd == pytest.approx(3.49, abs=0.01)


def test_single_outlier_sale_does_not_override_market_low():
    """Single high-priced outlier sale must not trigger race-to-bottom guard.

    Regression has < 3 sales so it falls to the single-sale path.  The lone
    sale ($1.19) should not cause us to hold at $1.19 when the market low is
    $0.25 — we should follow the low instead.
    """
    v = _variant(low_price_usd=0.25, recent_sales=[_sale(119, days_ago=20)])
    rec = _compute(v, current_price=1.19, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_beat_low"
    assert rec.new_price_usd == pytest.approx(0.24, abs=0.01)
    assert rec.new_price_usd < 1.00  # must not hold at the outlier sale price


# ---------------------------------------------------------------------------
# Tests: should_update flag
# ---------------------------------------------------------------------------

def test_should_update_true_when_price_differs():
    """New price differs from current by >= $0.01 → should_update True."""
    sales = [_sale(500, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=10.00, config=DEFAULT_CONFIG)
    assert abs(rec.new_price_usd - 10.00) >= 0.01
    assert rec.should_update is True


def test_should_update_false_when_price_same():
    """If computed target matches current price within $0.005 → should_update False."""
    # 5 sales all at exactly our current price of $5.00, no low_price
    sales = [_sale(500, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute(v, current_price=5.00, config=DEFAULT_CONFIG)
    # projection of flat $5 sales = ~$5.00 → should_update False
    assert rec.should_update is False


# ---------------------------------------------------------------------------
# TCGPlayer market integration
# ---------------------------------------------------------------------------

def _compute_tcg(
    variant: CatalogVariant | None,
    tcg_market: float | None,
    current_price: float = 5.00,
    config: PricingConfig | None = None,
) -> PriceRecommendation:
    return compute_price(
        listing_scryfall_id="abc-123",
        listing_card_name="Test Card",
        listing_set_code="TST",
        listing_condition=Condition.NM,
        listing_finish=Finish.NONFOIL,
        listing_language="EN",
        listing_current_price_usd=current_price,
        catalog_variant=variant,
        config=config or DEFAULT_CONFIG,
        tcg_market_usd=tcg_market,
    )


def test_tcg_market_used_for_no_listings_regardless_of_projection():
    """When no ManaPool listings exist, TCGPlayer market is used directly.

    TCGPlayer has deeper transaction volume than a sparse ManaPool projection,
    so we trust it whether the projection is above OR below TCGPlayer market.
    """
    # Projection trends up to ~$9 but TCGPlayer says $5 — use $5
    sales = [_sale(int(500 + i * 100), days_ago=(4 - i) * 10) for i in range(5)]
    v = _variant(low_price_usd=0.0, recent_sales=sales)
    rec = _compute_tcg(v, tcg_market=5.00)
    assert rec.reason == "tcg_market"
    assert rec.new_price_usd == pytest.approx(5.00, abs=0.01)
    assert rec.tcg_market_usd == 5.00

    # Projection is only $0.34 but TCGPlayer says $1.00 — use $1.00, not $0.34
    sparse_sales = [_sale(34, days_ago=20)]  # single recent sale at $0.34
    v2 = _variant(low_price_usd=0.0, recent_sales=sparse_sales)
    rec2 = _compute_tcg(v2, tcg_market=1.00)
    assert rec2.reason == "tcg_market"
    assert rec2.new_price_usd == pytest.approx(1.00, abs=0.01)


def test_tcg_market_not_used_when_manapool_listings_exist():
    """When ManaPool has competing listings, existing race-to-bottom logic applies."""
    sales = [_sale(500, days_ago=i * 10) for i in range(5)]
    v = _variant(low_price_usd=4.50, recent_sales=sales)
    rec = _compute_tcg(v, tcg_market=3.00)  # TCG lower but ManaPool listing exists
    assert rec.reason in ("trend_beat_low", "trend_race_to_bottom")


def test_tcg_market_used_when_no_catalog_variant():
    """When catalog has no entry at all, TCGPlayer market is the pricing source."""
    rec = _compute_tcg(None, tcg_market=4.25, current_price=5.00)
    assert rec.reason == "tcg_market"
    assert rec.new_price_usd == 4.25
    assert rec.should_update is True


def test_no_data_without_tcg_or_catalog():
    """No catalog variant and no TCGPlayer data → no_data, price unchanged."""
    rec = _compute_tcg(None, tcg_market=None, current_price=5.00)
    assert rec.reason == "no_data"
    assert rec.should_update is False


# ---------------------------------------------------------------------------
# Double-sided token upgrade detection
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock, patch
from manabot.models import SellerListing
from manabot.pricer import apply_double_sided_upgrades, parse_dft_number, DoubleSidedUpgrade, PricingConfig


def _seller_listing(
    card_name: str,
    set_code: str,
    scryfall_id: str = "dft-123",
    inventory_id: str = "inv-001",
    product_id: str = "prod-001",
    condition: Condition = Condition.NM,
    finish: Finish = Finish.NONFOIL,
    price_usd: float = 0.25,
    quantity: int = 4,
    number: str = "",
) -> SellerListing:
    return SellerListing(
        inventory_id=inventory_id,
        product_id=product_id,
        scryfall_id=scryfall_id,
        card_name=card_name,
        set_code=set_code,
        condition=condition,
        finish=finish,
        language="EN",
        quantity=quantity,
        price_usd=price_usd,
        number=number,
    )


_TOKEN_VARIANT = [{"product_type": "mtg_token", "condition_id": "NM", "finish_id": "NF", "language_id": "EN"}]
_SINGLE_VARIANT = [{"product_type": "mtg_single", "condition_id": "NM", "finish_id": "NF", "language_id": "EN"}]


def _face(name: str, scryfall_id: str, cents: int, variants=None) -> dict:
    return {"name": name, "scryfall_id": scryfall_id, "price_market": cents,
            "price_market_foil": None, "variants": variants or _TOKEN_VARIANT}


def _tbfz_rogue_index():
    """TBFZ 'Faerie Rogue // Thopter' is #3-11: Faerie Rogue #3 ($1.20), Thopter #11 ($0.15)."""
    return {
        ("TBFZ", "3"): _face("Faerie Rogue", "single-456", 120),
        ("TBFZ", "11"): _face("Thopter", "single-789", 15),
    }


def _rogue_dft(**kw) -> SellerListing:
    kw.setdefault("scryfall_id", "")
    kw.setdefault("number", "3-11")
    return _seller_listing("Faerie Rogue // Thopter", "TBFZ", **kw)


def test_double_sided_upgrade_detected_when_face_worth_more():
    """Single-sided face with higher market price triggers an upgrade."""
    client = MagicMock()
    upgrades = apply_double_sided_upgrades([_rogue_dft()], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=True)

    assert len(upgrades) == 1
    assert upgrades[0].upgrade_name == "Faerie Rogue"
    assert upgrades[0].upgrade_scryfall_id == "single-456"
    assert upgrades[0].single_suggested_usd == pytest.approx(1.20)
    assert upgrades[0].dft_suggested_usd == pytest.approx(0.25)  # listing.price_usd default
    client.delete_seller_listing.assert_not_called()
    client.create_seller_listing.assert_not_called()


def test_double_sided_upgrade_picks_best_face():
    """When both faces are worth more than the DFT, the higher-priced face wins."""
    inventory = [_seller_listing("Spirit // Soldier", "TMOC", scryfall_id="", number="4-9")]
    number_index = {
        ("TMOC", "4"): _face("Spirit", "spirit-id", 50),
        ("TMOC", "9"): _face("Soldier", "soldier-id", 80),
    }
    upgrades = apply_double_sided_upgrades(inventory, number_index, {}, PricingConfig(), MagicMock(), dry_run=True)

    assert len(upgrades) == 1
    assert upgrades[0].upgrade_name == "Soldier"
    assert upgrades[0].upgrade_scryfall_id == "soldier-id"


def test_double_sided_no_upgrade_when_face_cheaper():
    """If neither face's suggested price exceeds the DFT's listing price, no upgrade."""
    # DFT listed at $2.00 (the price we'd lose by delisting it); face market=$1.20
    upgrades = apply_double_sided_upgrades(
        [_rogue_dft(price_usd=2.00)], _tbfz_rogue_index(), {}, PricingConfig(), MagicMock(), dry_run=True,
    )
    assert len(upgrades) == 0


def test_double_sided_upgrade_live_calls_delete_then_create():
    """In live mode, delete the DFT listing then create the single-sided listing."""
    listing = _rogue_dft(inventory_id="inv-abc", quantity=3, price_usd=0.20)
    client = MagicMock()
    upgrades = apply_double_sided_upgrades([listing], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=False)

    assert len(upgrades) == 1
    client.delete_seller_listing.assert_called_once_with(listing)
    client.create_seller_listing.assert_called_once_with(
        scryfall_id="single-456",
        condition=Condition.NM,
        finish=Finish.NONFOIL,
        price_usd=pytest.approx(1.20),
        quantity=3,
        language="EN",
    )


def test_double_sided_no_face_printing_in_catalog():
    """If the faces' own printings aren't in the catalog, no upgrade -- even when the
    same name exists elsewhere (a different set, or a different number)."""
    number_index = {
        ("TZNC", "3"): _face("Faerie Rogue", "other-set-rogue", 120),
        ("TBFZ", "5"): _face("Faerie Rogue", "other-number-rogue", 120),
    }
    upgrades = apply_double_sided_upgrades([_rogue_dft()], number_index, {}, PricingConfig(), MagicMock(), dry_run=True)
    assert len(upgrades) == 0


def test_double_sided_number_resolving_to_a_different_card_is_ignored():
    """A (set, number) hit whose name isn't one of the listing's faces is not that
    face's printing (stale or mismatched data) -- never relist onto it."""
    number_index = {("TBFZ", "3"): _face("Zombie", "zombie-3", 500)}
    upgrades = apply_double_sided_upgrades([_rogue_dft()], number_index, {}, PricingConfig(), MagicMock(), dry_run=True)
    assert len(upgrades) == 0


def test_double_sided_blank_or_unparseable_number_is_skipped():
    """Without a usable compound number the exact printing is unknown, so the
    listing is left alone -- no name-based guess, no API calls."""
    client = MagicMock()
    for number in ("", "3", "3-", "3-11-12"):
        upgrades = apply_double_sided_upgrades(
            [_rogue_dft(number=number)], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=False,
        )
        assert upgrades == [], number
    client.delete_seller_listing.assert_not_called()
    client.create_seller_listing.assert_not_called()


def test_double_sided_cross_set_face_resolves_in_its_own_set():
    """TFRC 'Gingerbrute Token // Jace' is #12-TFRA-5: Jace is TFRA #5, not a TFRC
    card. Relist onto exactly that printing, never a same-name card in TFRC."""
    listing = _seller_listing("Gingerbrute Token // Jace", "TFRC", scryfall_id="", number="12-TFRA-5")
    number_index = {
        ("TFRC", "12"): _face("Gingerbrute Token", "ginger-12", 10),
        ("TFRA", "5"): _face("Jace", "jace-tfra-5", 300),
        ("TFRC", "5"): _face("Jace", "wrong-jace-tfrc-5", 900),
    }
    upgrades = apply_double_sided_upgrades([listing], number_index, {}, PricingConfig(), MagicMock(), dry_run=True)
    assert len(upgrades) == 1
    assert upgrades[0].upgrade_scryfall_id == "jace-tfra-5"


def test_parse_dft_number():
    assert parse_dft_number("3-11", "tznc") == [("TZNC", "3"), ("TZNC", "11")]
    assert parse_dft_number("12-TFRA-5", "TFRC") == [("TFRC", "12"), ("TFRA", "5")]
    assert parse_dft_number("", "TFRC") == []
    assert parse_dft_number("7", "TFRC") == []
    assert parse_dft_number("3-11-12", "TFRC") == []
    assert parse_dft_number("3--5", "TFRC") == []


def test_single_sided_cards_skipped():
    """Non-DFT listings are ignored by the upgrade check."""
    inventory = [_seller_listing("Lightning Bolt", "TST", scryfall_id="bolt-123", number="1")]
    number_index = {("TST", "1"): _face("Lightning Bolt", "bolt-123", 500, _SINGLE_VARIANT)}
    upgrades = apply_double_sided_upgrades(inventory, number_index, {}, PricingConfig(), MagicMock(), dry_run=True)
    assert len(upgrades) == 0


def test_mdfc_spell_skipped_not_a_token():
    """MDFC spells (Sea Gate Restoration // Sea Gate, Reborn) must not be relisted."""
    inventory = [_seller_listing("Sea Gate Restoration // Sea Gate, Reborn", "ZNR", scryfall_id="mdfc-999", number="1-2")]
    number_index = {("ZNR", "1"): _face("Sea Gate Restoration", "face-111", 5000, _SINGLE_VARIANT)}
    client = MagicMock()
    upgrades = apply_double_sided_upgrades(inventory, number_index, {}, PricingConfig(), client, dry_run=True)
    assert len(upgrades) == 0
    client.delete_seller_listing.assert_not_called()


def test_double_sided_upgrade_restores_listing_when_create_fails():
    """Regression: production hit an HTTP 405 creating the single-sided listing after
    the DFT was already deleted, silently losing the stock ('LISTING LOST'). Since
    delete_seller_listing() is just a PUT that zeroes price/quantity (ManaPool has no
    real DELETE endpoint), a failed create must restore the original DFT listing via
    that same PUT mechanism rather than leaving the stock gone."""
    listing = _rogue_dft(inventory_id="inv-abc", quantity=3, price_usd=0.20)
    client = MagicMock()
    client.create_seller_listing.side_effect = Exception("HTTP 405 Method Not Allowed")

    upgrades = apply_double_sided_upgrades([listing], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=False)

    assert len(upgrades) == 1
    client.delete_seller_listing.assert_called_once_with(listing)
    client.create_seller_listing.assert_called_once()
    # Restore call puts the DFT listing back at its original price/quantity, not lost.
    client.update_seller_listing_price.assert_called_once_with(listing, listing.price_usd, listing.quantity)


def test_double_sided_upgrade_logs_manual_recovery_when_restore_also_fails():
    """If even the restore PUT fails, the listing really is unrecoverable automatically
    -- must not raise (would crash the whole pricing run over one card) and must not
    claim success; the 'manual recovery' log path is the last resort, not the default."""
    listing = _rogue_dft(inventory_id="inv-abc", quantity=3, price_usd=0.20)
    client = MagicMock()
    client.create_seller_listing.side_effect = Exception("HTTP 405 Method Not Allowed")
    client.update_seller_listing_price.side_effect = Exception("restore also failed")

    # Must not raise -- one card's total failure shouldn't kill the whole pricing run.
    upgrades = apply_double_sided_upgrades([listing], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=False)
    assert len(upgrades) == 1
    client.update_seller_listing_price.assert_called_once_with(listing, listing.price_usd, listing.quantity)


def test_double_sided_upgrade_restores_all_merged_dfts_on_update_failure():
    """When multiple DFT listings consolidate into one target and the final
    update_seller_listing_price (merging into an existing target listing) fails, every
    deleted DFT in the group must be restored, not just one."""
    listing_a = _rogue_dft(inventory_id="inv-a", product_id="prod-a", quantity=2, price_usd=0.20)
    listing_b = _rogue_dft(inventory_id="inv-b", product_id="prod-b", quantity=5, price_usd=0.18)
    existing_target = _seller_listing(
        "Faerie Rogue", "TBFZ", scryfall_id="single-456", number="3",
        inventory_id="inv-existing", product_id="prod-existing", quantity=10, price_usd=1.00,
    )
    client = MagicMock()

    def _update_side_effect(target_listing, price, qty):
        if target_listing is existing_target:
            raise Exception("HTTP 500")
        return None  # deletes (also update_seller_listing_price under the hood) succeed

    client.update_seller_listing_price.side_effect = _update_side_effect

    upgrades = apply_double_sided_upgrades(
        [listing_a, listing_b, existing_target], _tbfz_rogue_index(), {}, PricingConfig(), client, dry_run=False,
    )

    assert len(upgrades) == 2
    # Both DFTs restored to their own original price/quantity.
    restore_calls = [
        c for c in client.update_seller_listing_price.call_args_list
        if c.args[0] is listing_a or c.args[0] is listing_b
    ]
    restored_ids = {id(c.args[0]) for c in restore_calls}
    assert restored_ids == {id(listing_a), id(listing_b)}
    for c in restore_calls:
        listing_arg = c.args[0]
        assert c.args[1] == listing_arg.price_usd
        assert c.args[2] == listing_arg.quantity


# ---------------------------------------------------------------------------
# Double-sided upgrade: reused token-sheet names (compound collector numbers)
#
# Regression for a real production incident: a token sheet ("Edge of Eternities
# Tokens") reuses the generic name "Lander" across five distinct printings (numbers
# 4/5/6/7/8), each pairing with different front faces. Resolving faces by name
# collapsed every "* // Lander" DFT onto one arbitrary Lander. Faces are resolved
# only via the listing's compound `number` (e.g. "2-7"), since collector numbers
# are unique per printing; the name-based fallback was removed (2026-11-22) so a
# relist can never land on a different printing.
# ---------------------------------------------------------------------------

def _lander_number_index():
    """Five distinct 'Lander' printings sharing one name, real TEOE numbers/scryfall_ids."""
    return {
        ("TEOE", "4"): _face("Lander", "lander-4", 40),
        ("TEOE", "5"): _face("Lander", "lander-5", 50),
        ("TEOE", "6"): _face("Lander", "lander-6", 60),
        ("TEOE", "7"): _face("Lander", "lander-7", 70),
        ("TEOE", "8"): _face("Lander", "lander-8", 80),
        ("TEOE", "2"): _face("Human Soldier", "human-soldier-2", 5),
        ("TEOE", "10"): _face("Robot", "robot-10", 5),
    }


def test_double_sided_upgrade_resolves_correct_printing_via_compound_number():
    """Three distinct 'Human Soldier // Lander' printings (numbers 2-4, 2-7, 2-8) must
    each resolve to their own Lander, not collapse onto one."""
    listings = [
        _seller_listing(
            "Human Soldier // Lander", "TEOE", scryfall_id="",
            inventory_id=f"inv-{n}", product_id=f"prod-{n}", number=n, quantity=1, price_usd=0.15,
        )
        for n in ("2-4", "2-7", "2-8")
    ]
    upgrades = apply_double_sided_upgrades(
        listings, _lander_number_index(), {}, PricingConfig(), MagicMock(), dry_run=True,
    )

    assert len(upgrades) == 3
    by_inventory_id = {u.listing.inventory_id: u.upgrade_scryfall_id for u in upgrades}
    assert by_inventory_id == {"inv-2-4": "lander-4", "inv-2-7": "lander-7", "inv-2-8": "lander-8"}


def test_double_sided_upgrade_groups_by_resolved_printing_not_front_face():
    """'Human Soldier // Lander' (2-7) and 'Robot // Lander' (7-10) both genuinely
    resolve to the same physical Lander #7 -- they SHOULD consolidate into one target
    group (that's correct, not a bug), while a third listing targeting Lander #8 must
    stay in its own separate group."""
    human_soldier_2_7 = _seller_listing(
        "Human Soldier // Lander", "TEOE", scryfall_id="",
        inventory_id="inv-hs-2-7", product_id="prod-hs-2-7", number="2-7", quantity=2, price_usd=0.15,
    )
    robot_7_10 = _seller_listing(
        "Robot // Lander", "TEOE", scryfall_id="",
        inventory_id="inv-robot-7-10", product_id="prod-robot-7-10", number="7-10", quantity=1, price_usd=0.15,
    )
    human_soldier_2_8 = _seller_listing(
        "Human Soldier // Lander", "TEOE", scryfall_id="",
        inventory_id="inv-hs-2-8", product_id="prod-hs-2-8", number="2-8", quantity=3, price_usd=0.15,
    )
    client = MagicMock()
    upgrades = apply_double_sided_upgrades(
        [human_soldier_2_7, robot_7_10, human_soldier_2_8],
        _lander_number_index(), {}, PricingConfig(), client, dry_run=False,
    )
    assert len(upgrades) == 3

    create_calls = client.create_seller_listing.call_args_list
    by_scryfall = {c.kwargs["scryfall_id"]: c.kwargs["quantity"] for c in create_calls}
    # Lander #7's two contributing DFTs (qty 2 + 1) consolidated into one create call.
    assert by_scryfall["lander-7"] == 3
    # Lander #8 stayed separate, with only its own quantity.
    assert by_scryfall["lander-8"] == 3
    assert len(create_calls) == 2


# ---------------------------------------------------------------------------
# Tests: race-to-bottom guard on near-bulk cards
# ---------------------------------------------------------------------------

def test_race_guard_off_when_low_at_hard_floor():
    """Low already at $0.15 can't race lower — follow it rather than hold at a
    projection inflated by scattered above-floor sales."""
    sales = [_sale(30, days_ago=i * 3) for i in range(10)]
    v = _variant(low_price_usd=0.15, recent_sales=sales)
    rec = _compute(v, current_price=0.30, config=DEFAULT_CONFIG)
    assert rec.new_price_usd == HARD_FLOOR_USD
    assert rec.reason == "hard_floor"


def test_race_guard_off_when_absolute_gap_small():
    """$0.18 low vs ~$0.25 projection is >20% but only 7¢ — beat the low."""
    sales = [_sale(25, days_ago=i * 3) for i in range(10)]
    v = _variant(low_price_usd=0.18, recent_sales=sales)
    rec = _compute(v, current_price=0.25, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_beat_low"
    assert rec.new_price_usd == pytest.approx(0.17, abs=0.001)


def test_race_guard_holds_when_absolute_gap_large():
    """$0.20 low vs ~$0.50 projection clears both thresholds — hold at projection."""
    sales = [_sale(50, days_ago=i * 3) for i in range(10)]
    v = _variant(low_price_usd=0.20, recent_sales=sales)
    rec = _compute(v, current_price=0.50, config=DEFAULT_CONFIG)
    assert rec.reason == "trend_race_to_bottom"
    assert rec.new_price_usd == pytest.approx(0.50, abs=0.01)



# ---------------------------------------------------------------------------
# Cross-market (TCGPlayer low) check
# ---------------------------------------------------------------------------

def _compute_x(
    variant: CatalogVariant | None,
    tcg_low: float | None = None,
    tcg_market: float | None = None,
    competing_qty: int | None = 10,
    current_price: float = 300.00,
    rule=None,
) -> PriceRecommendation:
    return compute_price(
        listing_scryfall_id="abc-123",
        listing_card_name="Test Card",
        listing_set_code="TST",
        listing_condition=Condition.NM,
        listing_finish=Finish.NONFOIL,
        listing_language="EN",
        listing_current_price_usd=current_price,
        catalog_variant=variant,
        config=DEFAULT_CONFIG,
        tcg_market_usd=tcg_market,
        tcg_low_usd=tcg_low,
        mp_competing_qty=competing_qty,
        rule=rule,
    )


def test_cross_market_caps_high_value_card_at_tcg_low():
    """Simulacrum Shaper case: beating the ManaPool low still leaves us above TCG low
    (which sits above TCG market, so it isn't a race to bottom) — undercut TCG low."""
    v = _variant(low_price_usd=320.00)
    rec = _compute_x(v, tcg_low=289.00, tcg_market=266.00)
    assert rec.reason == "tcg_beat_low"
    assert rec.new_price_usd == pytest.approx(288.99)
    assert rec.tcg_low_usd == 289.00


def test_cross_market_holds_at_tcg_market_when_tcg_low_races_to_bottom():
    v = _variant(low_price_usd=320.00)
    rec = _compute_x(v, tcg_low=200.00, tcg_market=280.00)
    assert rec.reason == "tcg_race_to_bottom"
    assert rec.new_price_usd == pytest.approx(280.00)


def test_cross_market_never_raises_price():
    v = _variant(low_price_usd=250.00)
    rec = _compute_x(v, tcg_low=289.00, tcg_market=266.00)
    assert rec.reason == "no_sales_beat_low"
    assert rec.new_price_usd == pytest.approx(249.99)


def test_cross_market_skipped_for_cheap_card_with_deep_manapool_supply():
    v = _variant(low_price_usd=5.00)
    rec = _compute_x(v, tcg_low=4.00, tcg_market=4.20, competing_qty=50, current_price=5.00)
    assert rec.reason == "no_sales_beat_low"
    assert rec.new_price_usd == pytest.approx(4.99)


def test_cross_market_applies_to_cheap_card_with_thin_manapool_supply():
    v = _variant(low_price_usd=5.00)
    rec = _compute_x(v, tcg_low=4.00, tcg_market=4.20, competing_qty=3, current_price=5.00)
    assert rec.reason == "tcg_beat_low"
    assert rec.new_price_usd == pytest.approx(3.99)


# ---------------------------------------------------------------------------
# Sell rules: strategy + bounds
# ---------------------------------------------------------------------------

def _rule(**kw):
    from manabot.sell_rules import SellRule
    return SellRule(scryfall_id="abc-123", **kw)


def test_aggressive_strategy_chases_manapool_race_to_bottom():
    sales = [_sale(1000, days_ago=i * 5) for i in range(5)]
    v = _variant(low_price_usd=6.00, recent_sales=sales)
    assert _compute_x(v, current_price=10.0, competing_qty=50).reason == "trend_race_to_bottom"
    rec = _compute_x(v, current_price=10.0, competing_qty=50, rule=_rule(strategy="aggressive"))
    assert rec.reason == "trend_beat_low"
    assert rec.new_price_usd == pytest.approx(5.99)
    assert rec.strategy == "aggressive"


def test_aggressive_strategy_always_checks_tcg():
    v = _variant(low_price_usd=5.00)
    rec = _compute_x(v, tcg_low=4.00, tcg_market=4.20, competing_qty=50, current_price=5.00,
                     rule=_rule(strategy="aggressive"))
    assert rec.reason == "tcg_beat_low"
    assert rec.new_price_usd == pytest.approx(3.99)


def test_hold_strategy_keeps_current_price_but_records_market_view():
    v = _variant(low_price_usd=250.00)
    rec = _compute_x(v, current_price=300.00, rule=_rule(strategy="hold"))
    assert rec.reason == "rule_hold"
    assert rec.new_price_usd == 300.00
    assert rec.should_update is False
    assert rec.unclamped_price_usd == pytest.approx(249.99)


def test_hold_strategy_still_clamped_by_bounds():
    v = _variant(low_price_usd=250.00)
    rec = _compute_x(v, current_price=300.00, rule=_rule(strategy="hold", max_price_usd=280.00))
    assert rec.reason == "rule_max"
    assert rec.new_price_usd == 280.00


def test_min_bound_overrides_market():
    v = _variant(low_price_usd=250.00)
    rec = _compute_x(v, current_price=300.00, rule=_rule(min_price_usd=275.00))
    assert rec.reason == "rule_min"
    assert rec.new_price_usd == 275.00


def test_max_bound_overrides_market():
    v = _variant(low_price_usd=20.00)
    rec = _compute_x(v, current_price=10.0, competing_qty=50, rule=_rule(max_price_usd=12.00))
    assert rec.unclamped_price_usd == pytest.approx(19.99)  # beat the ManaPool low
    assert rec.reason == "rule_max"
    assert rec.new_price_usd == 12.00


def test_bounds_applied_with_no_market_data():
    rec = _compute_x(None, current_price=5.00, rule=_rule(min_price_usd=8.00))
    assert rec.reason == "rule_min"
    assert rec.new_price_usd == 8.00
    assert rec.unclamped_price_usd is None


def test_bounds_miss_and_report():
    from manabot.pricer import bounds_report
    v = _variant(low_price_usd=200.00)
    far = _compute_x(v, rule=_rule(min_price_usd=260.00))     # 199.99 vs 260 -> -23%
    near = _compute_x(v, rule=_rule(min_price_usd=220.00))    # 199.99 vs 220 -> -9%
    above = _compute_x(v, rule=_rule(max_price_usd=150.00))   # 199.99 vs 150 -> +33%
    no_rule = _compute_x(v)
    assert far.bounds_miss_pct(0.15) == pytest.approx(199.99 / 260 - 1)
    assert near.bounds_miss_pct(0.15) is None
    assert bounds_report([far, near, above, no_rule], 0.15) == [above, far]


def test_write_bounds_report(tmp_path):
    from manabot.pricer import bounds_report, write_bounds_report
    v = _variant(low_price_usd=200.00)
    flagged = bounds_report([_compute_x(v, rule=_rule(min_price_usd=260.00))], 0.15)
    path = write_bounds_report(flagged, tmp_path, 0.15)
    text = path.read_text(encoding="utf-8")
    assert "Test Card" in text and "260.00" in text and "-23%" in text
