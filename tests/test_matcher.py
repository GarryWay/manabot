from datetime import datetime, timezone

import pytest

from manabot.matcher import match
from manabot.models import (
    BuyListItem,
    Condition,
    Finish,
    MatchStatus,
    PriceListing,
)

NOW = datetime.now(timezone.utc)
BOLT_ID = "e3285e6b-3e79-4d7c-bf96-d920f973b122"


def make_listing(
    scryfall_id=BOLT_ID,
    name="Lightning Bolt",
    set_code="LEB",
    condition=Condition.NM,
    finish=Finish.NONFOIL,
    price=1.25,
    qty=4,
) -> PriceListing:
    return PriceListing(
        scryfall_id=scryfall_id,
        card_name=name,
        set_code=set_code,
        condition=condition,
        finish=finish,
        price_usd=price,
        quantity_available=qty,
        seller_id="seller1",
        fetched_at=NOW,
    )


def make_item(
    card_name="Lightning Bolt",
    scryfall_id=BOLT_ID,
    target_quantity=4,
    max_price=2.00,
    min_condition=Condition.LP,
    foil=Finish.ANY,
    allowed_sets=None,
    in_universe_only=False,
    tags=None,
) -> BuyListItem:
    return BuyListItem(
        card_name=card_name,
        scryfall_id=scryfall_id,
        target_quantity=target_quantity,
        max_price_usd=max_price,
        min_condition=min_condition,
        foil=foil,
        allowed_sets=allowed_sets or [],
        in_universe_only=in_universe_only,
        tags=tags or [],
    )


# --- ID matching ---

def test_match_by_scryfall_id():
    listings = [make_listing()]
    results = match([make_item()], listings)
    assert results[0].status == MatchStatus.MATCHED
    assert results[0].best_price == pytest.approx(1.25)


def test_match_by_name_when_no_id():
    item = make_item(scryfall_id=None)
    listings = [make_listing()]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED


def test_unresolved_when_no_listing():
    results = match([make_item()], [])
    assert results[0].status == MatchStatus.UNRESOLVED
    assert results[0].best_price is None


def test_unresolved_when_name_mismatch():
    item = make_item(card_name="Dark Ritual", scryfall_id=None)
    listings = [make_listing()]  # Lightning Bolt
    results = match([item], listings)
    assert results[0].status == MatchStatus.UNRESOLVED


def test_dfc_front_face_matches_full_name():
    """Buylist entry with front-face only matches DFC listing with full double-slash name."""
    listing = make_listing(name="The Mightstone and Weakstone // The Weakstone", scryfall_id="mightstone-id")
    item = make_item(card_name="The Mightstone and Weakstone", scryfall_id=None)
    results = match([item], [listing])
    assert results[0].status == MatchStatus.MATCHED


def test_dfc_full_name_also_matches():
    """Buylist entry with full DFC name still matches."""
    listing = make_listing(name="Bala Ged Recovery // Bala Ged Sanctuary", scryfall_id="bala-ged-id")
    item = make_item(card_name="Bala Ged Recovery // Bala Ged Sanctuary", scryfall_id=None)
    results = match([item], [listing])
    assert results[0].status == MatchStatus.MATCHED



def test_name_match_ignores_accents():
    """Buy lists type "Dain Ironfoot"; ManaPool spells it "Dáin Ironfoot" (live, 2026-11-30)."""
    listing = make_listing(name="Dáin Ironfoot", scryfall_id="dain-id")
    item = make_item(card_name="Dain Ironfoot", scryfall_id=None)
    assert match([item], [listing])[0].status == MatchStatus.MATCHED


def test_name_match_ignores_accents_and_case_against_dfc_front_face():
    listing = make_listing(name="Glóin the Mighty // Easy Pickings", scryfall_id="gloin-id")
    item = make_item(card_name="Gloin the MIghty", scryfall_id=None)
    assert match([item], [listing])[0].status == MatchStatus.MATCHED


def test_buylist_full_dfc_name_falls_back_to_front_face():
    """A row naming both faces matches by its front face when the listing's back-face
    text differs (or the listing carries the front face only)."""
    listing = make_listing(name="Delver of Secrets", scryfall_id="delver-id")
    item = make_item(card_name="Delver of Secrets // Insectile Aberration", scryfall_id=None)
    assert match([item], [listing])[0].status == MatchStatus.MATCHED


def test_double_sided_token_without_scryfall_id_does_not_match_real_card():
    """Regression (2026-11-30): ManaPool lists double-sided tokens with no scryfall_id.
    Via the front-face alias, 'Fanatic of Rhonas // Elemental' [TMH3] matched a buy
    list row for the creature, sending an empty id to the optimizer lookup."""
    token = make_listing(name="Fanatic of Rhonas // Elemental", scryfall_id="")
    item = make_item(card_name="Fanatic of Rhonas", scryfall_id=None)
    assert match([item], [token])[0].status == MatchStatus.UNRESOLVED

    real = make_listing(name="Fanatic of Rhonas", scryfall_id="fanatic-id")
    result = match([item], [token, real])[0]
    assert result.status == MatchStatus.MATCHED
    assert [l.scryfall_id for l in result.listings] == ["fanatic-id"]

# --- Condition filter ---

def test_condition_nm_passes_nm_requirement():
    item = make_item(min_condition=Condition.NM)
    listings = [make_listing(condition=Condition.NM)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED


def test_condition_lp_fails_nm_requirement():
    item = make_item(min_condition=Condition.NM)
    listings = [make_listing(condition=Condition.LP)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.UNRESOLVED


def test_condition_lp_passes_lp_requirement():
    item = make_item(min_condition=Condition.LP)
    listings = [make_listing(condition=Condition.LP)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED


def test_condition_hp_fails_mp_requirement():
    item = make_item(min_condition=Condition.MP)
    listings = [make_listing(condition=Condition.HP)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.UNRESOLVED


# --- Foil filter ---

def test_foil_filter_nonfoil():
    item = make_item(foil=Finish.NONFOIL)
    listings = [make_listing(finish=Finish.FOIL), make_listing(finish=Finish.NONFOIL, price=1.00)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED
    assert results[0].best_price == pytest.approx(1.00)


def test_foil_filter_foil_only():
    item = make_item(foil=Finish.FOIL)
    listings = [make_listing(finish=Finish.NONFOIL)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.UNRESOLVED


def test_foil_any_accepts_both():
    item = make_item(foil=Finish.ANY)
    listings = [make_listing(finish=Finish.FOIL, price=2.00), make_listing(finish=Finish.NONFOIL, price=1.00)]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED
    assert results[0].best_price == pytest.approx(1.00)


# --- Set filter ---

def test_allowed_sets_filters_correctly():
    item = make_item(allowed_sets=["LEA"], scryfall_id=None)
    listings = [
        make_listing(set_code="LEA", price=5.00),
        make_listing(set_code="LEB", price=1.00),
    ]
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED
    assert results[0].best_price == pytest.approx(5.00)


def test_allowed_sets_unresolved_when_no_match():
    item = make_item(allowed_sets=["LEA"], scryfall_id=None)
    listings = [make_listing(set_code="LEB")]
    results = match([item], listings)
    assert results[0].status == MatchStatus.UNRESOLVED


# --- Multiple listings ---

def test_multiple_listings_attached_and_best_picked():
    item = make_item()
    listings = [
        make_listing(price=2.00, qty=2),
        make_listing(price=0.75, qty=6),
        make_listing(price=1.25, qty=4),
    ]
    results = match([item], listings)
    assert len(results[0].listings) == 3
    assert results[0].best_price == pytest.approx(0.75)


# --- is_good_buy ---

def test_is_good_buy_true():
    item = make_item(max_price=2.00, target_quantity=4)
    listings = [make_listing(price=1.50, qty=4)]
    results = match([item], listings)
    assert results[0].is_good_buy is True


def test_is_good_buy_false_price_over():
    item = make_item(max_price=1.00)
    listings = [make_listing(price=1.50, qty=4)]
    results = match([item], listings)
    assert results[0].is_good_buy is False


def test_is_good_buy_false_quantity_short():
    item = make_item(target_quantity=8)
    listings = [make_listing(price=1.00, qty=2)]
    results = match([item], listings)
    assert results[0].is_good_buy is False


# --- In-universe filter ---

def test_in_universe_warns_when_no_scryfall_client():
    item = make_item(in_universe_only=True)
    listings = [make_listing()]
    results = match([item], listings, scryfall_client=None)
    assert results[0].status == MatchStatus.WARN_SCRYFALL_NEEDED


def test_name_normalization():
    item = make_item(card_name="Lightning Bolt", scryfall_id=None)
    listings = [make_listing(name="Lightning  Bolt")]  # extra space
    results = match([item], listings)
    assert results[0].status == MatchStatus.MATCHED


# --- Tokens: never matched by name, only by a pinned scryfall_id ---

TOKEN_ID = "6bd5937e-115c-411f-b3f0-ab3410726b98"  # PLST Inkling (TSTX-4), a token


def test_token_listing_not_matched_by_name():
    token = make_listing(scryfall_id=TOKEN_ID, name="Inkling", set_code="PLST")
    item = make_item(card_name="Inkling", scryfall_id=None)
    result = match([item], [token], token_ids={TOKEN_ID})[0]
    assert result.status == MatchStatus.UNRESOLVED


def test_real_card_still_matched_by_name_alongside_tokens():
    token = make_listing(scryfall_id=TOKEN_ID, name="Lightning Bolt", set_code="TXXX")
    real = make_listing()  # Lightning Bolt, BOLT_ID
    item = make_item(scryfall_id=None)
    result = match([item], [token, real], token_ids={TOKEN_ID})[0]
    assert [l.scryfall_id for l in result.listings] == [BOLT_ID]
    assert not result.listings[0].is_token


def test_token_matched_when_row_pins_its_scryfall_id():
    token = make_listing(scryfall_id=TOKEN_ID, name="Inkling", set_code="PLST")
    item = make_item(card_name="Inkling", scryfall_id=TOKEN_ID)
    result = match([item], [token], token_ids={TOKEN_ID})[0]
    assert result.status == MatchStatus.MATCHED
    assert result.listings[0].is_token


def test_without_token_ids_name_matching_is_unchanged():
    """No default_cards file (token_ids=None) falls back to the old behavior."""
    token = make_listing(scryfall_id=TOKEN_ID, name="Inkling", set_code="PLST")
    item = make_item(card_name="Inkling", scryfall_id=None)
    assert match([item], [token])[0].status == MatchStatus.MATCHED
