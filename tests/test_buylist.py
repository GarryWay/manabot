import textwrap
from pathlib import Path

import pytest

from manabot.buylist import (
    BuyListError,
    load_buylist,
    append_to_buylist,
    remove_from_buylist,
    remove_purchases_fifo,
    parse_purchase_list,
    edit_buylist_entry,
    coalesce_buylist,
    validate_and_fix_names,
)
from manabot.models import BuyListItem, Condition, Finish


FIXTURE = Path(__file__).parent / "fixtures" / "sample_buylist.csv"


def test_load_valid_fixture():
    items = load_buylist(FIXTURE)
    assert len(items) == 4


def test_scryfall_id_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].scryfall_id == "e3285e6b-3e79-4d7c-bf96-d920f973b122"
    assert items[1].scryfall_id == "2fab0ea3-7664-4ee8-b520-7f3a4e966aae"
    assert items[2].scryfall_id is None  # Black Lotus has no scryfall_id in fixture


def test_condition_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].min_condition == Condition.LP
    assert items[1].min_condition == Condition.MP
    assert items[2].min_condition == Condition.NM


def test_foil_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].foil == Finish.NONFOIL
    assert items[1].foil == Finish.ANY
    assert items[3].foil == Finish.FOIL


def test_allowed_sets_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].allowed_sets == []
    assert items[2].allowed_sets == ["LEA"]


def test_in_universe_only_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].in_universe_only is False
    assert items[2].in_universe_only is True  # Black Lotus


def test_tags_parsed():
    items = load_buylist(FIXTURE)
    assert items[0].tags == ["burn-deck"]
    assert items[1].tags == ["legacy", "customer:John"]


def test_extra_columns_ignored():
    # The fixture has a 'notes' column — should not raise
    items = load_buylist(FIXTURE)
    assert len(items) == 4


def test_missing_required_column(tmp_path):
    csv = tmp_path / "bad.csv"
    csv.write_text("card_name,target_quantity,max_price_usd\nLightning Bolt,4,1.50\n", encoding="utf-8")
    with pytest.raises(BuyListError, match="min_condition"):
        load_buylist(csv)


def test_non_numeric_price(tmp_path):
    csv = tmp_path / "bad.csv"
    csv.write_text(
        "card_name,target_quantity,max_price_usd,min_condition\nLightning Bolt,4,expensive,NM\n",
        encoding="utf-8",
    )
    with pytest.raises(BuyListError, match="max_price_usd"):
        load_buylist(csv)


def test_invalid_condition(tmp_path):
    csv = tmp_path / "bad.csv"
    csv.write_text(
        "card_name,target_quantity,max_price_usd,min_condition\nLightning Bolt,4,1.50,MINT\n",
        encoding="utf-8",
    )
    with pytest.raises(BuyListError, match="min_condition"):
        load_buylist(csv)


def test_negative_quantity(tmp_path):
    csv = tmp_path / "bad.csv"
    csv.write_text(
        "card_name,target_quantity,max_price_usd,min_condition\nLightning Bolt,-1,1.50,NM\n",
        encoding="utf-8",
    )
    with pytest.raises(BuyListError, match="target_quantity"):
        load_buylist(csv)


def test_excel_bom_encoding(tmp_path):
    csv = tmp_path / "bom.csv"
    csv.write_bytes(
        b"\xef\xbb\xbfcard_name,target_quantity,max_price_usd,min_condition\r\nLightning Bolt,4,1.50,NM\r\n"
    )
    items = load_buylist(csv)
    assert items[0].card_name == "Lightning Bolt"


def test_file_not_found():
    with pytest.raises(FileNotFoundError):
        load_buylist(Path("nonexistent.csv"))


# ── append_to_buylist ─────────────────────────────────────────────────────────

def _make_item(**kwargs) -> BuyListItem:
    defaults = dict(
        card_name="Lightning Bolt",
        target_quantity=4,
        max_price_usd=1.50,
        min_condition=Condition.NM,
        foil=Finish.ANY,
        allowed_sets=[],
        tags=[],
    )
    defaults.update(kwargs)
    return BuyListItem(**defaults)


def test_append_creates_file(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item())
    assert path.exists()
    items = load_buylist(path)
    assert len(items) == 1
    assert items[0].card_name == "Lightning Bolt"


def test_append_preserves_existing_rows(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    append_to_buylist(path, _make_item(card_name="Dark Ritual", max_price_usd=0.75))
    items = load_buylist(path)
    assert len(items) == 2
    assert items[1].card_name == "Dark Ritual"


def test_append_tags_stored(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(tags=["user:Alice", "burn-deck"]))
    items = load_buylist(path)
    assert "user:Alice" in items[0].tags
    assert "burn-deck" in items[0].tags


def test_append_optional_fields(tmp_path):
    path = tmp_path / "bl.csv"
    item = _make_item(
        foil=Finish.FOIL,
        allowed_sets=["LEA", "LEB"],
        min_condition=Condition.LP,
        scryfall_id="abc123",
    )
    append_to_buylist(path, item)
    items = load_buylist(path)
    assert items[0].foil == Finish.FOIL
    assert items[0].allowed_sets == ["LEA", "LEB"]
    assert items[0].min_condition == Condition.LP
    assert items[0].scryfall_id == "abc123"


def test_append_to_existing_fixture(tmp_path):
    import shutil
    dest = tmp_path / "bl.csv"
    shutil.copy(FIXTURE, dest)
    original_count = len(load_buylist(dest))
    append_to_buylist(dest, _make_item(card_name="Force of Will"))
    items = load_buylist(dest)
    assert len(items) == original_count + 1
    assert items[-1].card_name == "Force of Will"


# ── remove_from_buylist ───────────────────────────────────────────────────────

def test_remove_single_card(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    append_to_buylist(path, _make_item(card_name="Dark Ritual"))
    removed = remove_from_buylist(path, ["Lightning Bolt"])
    assert removed == 1
    items = load_buylist(path)
    assert len(items) == 1
    assert items[0].card_name == "Dark Ritual"


def test_remove_case_insensitive(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    removed = remove_from_buylist(path, ["lightning bolt"])
    assert removed == 1
    assert load_buylist(path) == []


def test_remove_multiple_cards(tmp_path):
    path = tmp_path / "bl.csv"
    for name in ["Lightning Bolt", "Dark Ritual", "Counterspell"]:
        append_to_buylist(path, _make_item(card_name=name))
    removed = remove_from_buylist(path, ["Lightning Bolt", "Counterspell"])
    assert removed == 2
    items = load_buylist(path)
    assert len(items) == 1
    assert items[0].card_name == "Dark Ritual"


def test_remove_nonexistent_returns_zero(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    removed = remove_from_buylist(path, ["Force of Will"])
    assert removed == 0
    assert len(load_buylist(path)) == 1


def test_remove_on_missing_file_returns_zero(tmp_path):
    assert remove_from_buylist(tmp_path / "none.csv", ["Lightning Bolt"]) == 0


# ── parse_purchase_list ───────────────────────────────────────────────────────

def test_parse_purchase_list_quantities_and_quoted_commas():
    text = ('1 Grand Arbiter Augustin IV, 1 "Chiss-Goria, Forge Tyrant", 2 Gleaming Bastion, '
            '1 Hengegate Pathway // Mistgate Pathway, 3x Liquimetal Torque, 1 Olórin\'s Searing Light')
    assert parse_purchase_list(text) == [
        ("Grand Arbiter Augustin IV", 1),
        ("Chiss-Goria, Forge Tyrant", 1),
        ("Gleaming Bastion", 2),
        ("Hengegate Pathway // Mistgate Pathway", 1),
        ("Liquimetal Torque", 3),
        ("Olórin's Searing Light", 1),
    ]


def test_parse_purchase_list_unquoted_comma_joins_previous_name():
    assert parse_purchase_list("1 Gregor, Shrewd Magistrate, 2 Snap") == [
        ("Gregor, Shrewd Magistrate", 1),
        ("Snap", 2),
    ]


def test_parse_purchase_list_without_quantities_removes_all():
    assert parse_purchase_list("Sol Ring, Snap\nBrainstorm,") == [
        ("Sol Ring", -1), ("Snap", -1), ("Brainstorm", -1),
    ]


# ── remove_purchases_fifo ─────────────────────────────────────────────────────

def test_fifo_removes_all_when_qty_minus_one(tmp_path):
    path = tmp_path / "bl.csv"
    for _ in range(3):
        append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", -1)])
    assert len(affected) == 3
    assert load_buylist(path) == []


def test_fifo_exact_quantity_removes_one_row(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=2))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", 4)])
    # First row (qty 4) fully consumed; second row untouched
    assert len(affected) == 1
    assert affected[0]["qty_purchased"] == "4"
    remaining = load_buylist(path)
    assert len(remaining) == 1
    assert remaining[0].target_quantity == 2


def test_fifo_partial_quantity_decrements_row(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", 2)])
    assert len(affected) == 1
    assert affected[0]["qty_purchased"] == "2"
    remaining = load_buylist(path)
    assert len(remaining) == 1
    assert remaining[0].target_quantity == 2


def test_fifo_spans_multiple_rows(tmp_path):
    path = tmp_path / "bl.csv"
    # Three rows with qty 2 each, purchase 5 → remove first two rows, decrement third to 1
    for _ in range(3):
        append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=2))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", 5)])
    assert len(affected) == 3
    assert affected[0]["qty_purchased"] == "2"
    assert affected[1]["qty_purchased"] == "2"
    assert affected[2]["qty_purchased"] == "1"
    remaining = load_buylist(path)
    assert len(remaining) == 1
    assert remaining[0].target_quantity == 1


def test_fifo_does_not_touch_other_cards(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4))
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=2))
    remove_purchases_fifo(path, [("Lightning Bolt", 4)])
    remaining = load_buylist(path)
    assert len(remaining) == 1
    assert remaining[0].card_name == "Dark Ritual"


def test_fifo_returns_tags_in_snapshot(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["user:Alice", "uid:111"]))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", -1)])
    assert any("uid:111" in (r.get("tags") or "") for r in affected)


def test_fifo_no_match_returns_empty(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    affected = remove_purchases_fifo(path, [("Dark Ritual", 1)])
    assert affected == []
    assert len(load_buylist(path)) == 1


def test_fifo_missing_file_returns_empty(tmp_path):
    assert remove_purchases_fifo(tmp_path / "none.csv", [("Lightning Bolt", 1)]) == []


def test_fifo_uid_filter_only_removes_matching_user(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["user:Alice", "uid:111"]))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["user:Bob", "uid:222"]))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", -1)], uid="111")
    assert len(affected) == 1
    assert "uid:111" in affected[0].get("tags", "")
    remaining = load_buylist(path)
    assert len(remaining) == 1
    assert "Bob" in remaining[0].tags[0]


def test_fifo_uid_filter_no_match_leaves_file_unchanged(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["user:Bob", "uid:222"]))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", -1)], uid="999")
    assert affected == []
    assert len(load_buylist(path)) == 1


def test_fifo_uid_filter_none_removes_all(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:111"]))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:222"]))
    affected = remove_purchases_fifo(path, [("Lightning Bolt", -1)], uid=None)
    assert len(affected) == 2


# ── edit_buylist_entry ────────────────────────────────────────────────────────

def test_edit_updates_quantity(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4))
    original = edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "2"})
    assert original is not None
    assert original["target_quantity"] == "4"
    items = load_buylist(path)
    assert items[0].target_quantity == 2


def test_edit_updates_price(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", max_price_usd=1.50))
    edit_buylist_entry(path, "Lightning Bolt", {"max_price_usd": "2.00"})
    assert load_buylist(path)[0].max_price_usd == 2.00


def test_edit_updates_condition(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", min_condition=Condition.NM))
    edit_buylist_entry(path, "Lightning Bolt", {"min_condition": "LP"})
    assert load_buylist(path)[0].min_condition == Condition.LP


def test_edit_clears_allowed_sets(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", allowed_sets=["LEA"]))
    edit_buylist_entry(path, "Lightning Bolt", {"allowed_sets": ""})
    assert load_buylist(path)[0].allowed_sets == []


def test_edit_none_values_not_applied(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4, max_price_usd=1.50))
    edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "2", "max_price_usd": None})
    item = load_buylist(path)[0]
    assert item.target_quantity == 2
    assert item.max_price_usd == 1.50  # unchanged


def test_edit_returns_original_before_change(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4))
    original = edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "1"})
    assert original is not None
    assert original["target_quantity"] == "4"


def test_edit_case_insensitive_name(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    result = edit_buylist_entry(path, "lightning bolt", {"target_quantity": "1"})
    assert result is not None


def test_edit_uid_filter_matches_owner(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:111"]))
    result = edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "1"}, uid="111")
    assert result is not None


def test_edit_uid_filter_skips_other_user(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:111"]))
    result = edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "1"}, uid="999")
    assert result is None
    assert load_buylist(path)[0].target_quantity == 4  # unchanged


def test_edit_edits_first_row_fifo(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=4, max_price_usd=1.00))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=2, max_price_usd=2.00))
    edit_buylist_entry(path, "Lightning Bolt", {"target_quantity": "1"})
    items = load_buylist(path)
    assert items[0].target_quantity == 1   # first row edited
    assert items[1].target_quantity == 2   # second row untouched


def test_edit_no_match_returns_none(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    assert edit_buylist_entry(path, "Dark Ritual", {"target_quantity": "1"}) is None


def test_edit_missing_file_returns_none(tmp_path):
    assert edit_buylist_entry(tmp_path / "none.csv", "Lightning Bolt", {"target_quantity": "1"}) is None


# ── coalesce_buylist ─────────────────────────────────────────────────────────

def test_coalesce_merges_identical_rows_summing_quantity(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=2))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=3))
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0] == {"card_name": "Lightning Bolt", "target_quantity": "5", "rows_merged": "2"}
    items = load_buylist(path)
    assert len(items) == 1
    assert items[0].target_quantity == 5


def test_coalesce_matches_name_case_insensitively(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="lightning bolt", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt!", target_quantity=1))
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["target_quantity"] == "2"


def test_coalesce_spans_more_than_two_rows(tmp_path):
    path = tmp_path / "bl.csv"
    for _ in range(3):
        append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    merges = coalesce_buylist(path)
    assert merges[0]["rows_merged"] == "3"
    assert merges[0]["target_quantity"] == "3"
    assert len(load_buylist(path)) == 1


def test_coalesce_does_not_merge_different_max_price(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", max_price_usd=1.00))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", max_price_usd=1.50))
    assert coalesce_buylist(path) == []
    assert len(load_buylist(path)) == 2


def test_coalesce_merges_max_price_written_with_different_decimal_formatting(tmp_path):
    """Regression: production rows for the same card/price ("8" vs "8.0") failed to
    merge because max_price_usd was compared as raw text, not numerically. Different
    code paths (or manual edits) don't always format the same float identically."""
    path = tmp_path / "bl.csv"
    path.write_text(
        "card_name,target_quantity,max_price_usd,min_condition,foil,tags\n"
        "Birds of Paradise,1,8,MP,any,\"user:MachZero,uid:1\"\n"
        "Birds of Paradise,2,8.0,MP,any,\"user:MachZero,uid:1\"\n",
        encoding="utf-8",
    )
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["target_quantity"] == "3"
    items = load_buylist(path)
    assert len(items) == 1
    assert items[0].target_quantity == 3


def test_coalesce_merges_max_price_with_trailing_zero_padding(tmp_path):
    path = tmp_path / "bl.csv"
    path.write_text(
        "card_name,target_quantity,max_price_usd,min_condition\n"
        "Sol Ring,1,5.00,NM\n"
        "Sol Ring,1,5,NM\n"
        "Sol Ring,1,5.0,NM\n",
        encoding="utf-8",
    )
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["target_quantity"] == "3"


def test_coalesce_merges_in_universe_only_written_as_different_truthy_strings(tmp_path):
    path = tmp_path / "bl.csv"
    path.write_text(
        "card_name,target_quantity,max_price_usd,min_condition,in_universe_only\n"
        "Black Lotus,1,500,NM,true\n"
        "Black Lotus,1,500,NM,1\n"
        "Black Lotus,1,500,NM,yes\n",
        encoding="utf-8",
    )
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["target_quantity"] == "3"


def test_coalesce_does_not_merge_in_universe_only_true_vs_false(tmp_path):
    path = tmp_path / "bl.csv"
    path.write_text(
        "card_name,target_quantity,max_price_usd,min_condition,in_universe_only\n"
        "Black Lotus,1,500,NM,true\n"
        "Black Lotus,1,500,NM,\n",
        encoding="utf-8",
    )
    assert coalesce_buylist(path) == []


def test_coalesce_does_not_merge_different_condition(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", min_condition=Condition.NM))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", min_condition=Condition.LP))
    assert coalesce_buylist(path) == []


def test_coalesce_does_not_merge_different_foil(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", foil=Finish.FOIL))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", foil=Finish.NONFOIL))
    assert coalesce_buylist(path) == []


def test_coalesce_does_not_merge_different_scryfall_id(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", scryfall_id="aaa"))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", scryfall_id="bbb"))
    assert coalesce_buylist(path) == []


def test_coalesce_does_not_merge_different_uid_tags(tmp_path):
    """Per-user tags (uid:...) must never be merged across different users."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:111"]))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", tags=["uid:222"]))
    assert coalesce_buylist(path) == []
    assert len(load_buylist(path)) == 2


def test_coalesce_treats_tag_order_as_equivalent(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1, tags=["burn-deck", "uid:111"]))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1, tags=["uid:111", "burn-deck"]))
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["target_quantity"] == "2"


def test_coalesce_treats_allowed_sets_order_as_equivalent(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", allowed_sets=["LEA", "LEB"]))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", allowed_sets=["LEB", "LEA"]))
    merges = coalesce_buylist(path)
    assert len(merges) == 1


def test_coalesce_keeps_first_row_casing_and_position(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    coalesce_buylist(path)
    items = load_buylist(path)
    assert len(items) == 2
    assert items[0].card_name == "Dark Ritual"
    assert items[1].card_name == "Lightning Bolt"
    assert items[1].target_quantity == 2


def test_coalesce_does_not_touch_unrelated_cards(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=2))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=3))
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=4))
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    items = load_buylist(path)
    assert len(items) == 2
    names = {i.card_name: i.target_quantity for i in items}
    assert names["Dark Ritual"] == 4
    assert names["Lightning Bolt"] == 5


def test_coalesce_no_duplicates_returns_empty(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    append_to_buylist(path, _make_item(card_name="Dark Ritual"))
    assert coalesce_buylist(path) == []
    assert len(load_buylist(path)) == 2


def test_coalesce_missing_file_returns_empty(tmp_path):
    assert coalesce_buylist(tmp_path / "none.csv") == []


def test_coalesce_empty_file_returns_empty(tmp_path):
    path = tmp_path / "bl.csv"
    path.write_text("card_name,target_quantity,max_price_usd,min_condition\n", encoding="utf-8")
    assert coalesce_buylist(path) == []


def test_coalesce_alphabetizes_even_with_no_duplicates(tmp_path):
    """Regression: an already-deduplicated file that's simply out of order must still
    get sorted -- alphabetizing can't depend on a merge having happened."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Sol Ring", target_quantity=1))
    merges = coalesce_buylist(path)
    assert merges == []  # nothing merged...
    items = load_buylist(path)
    assert [i.card_name for i in items] == ["Dark Ritual", "Lightning Bolt", "Sol Ring"]  # ...but it's sorted


def test_coalesce_alphabetizes_and_merges_together(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Sol Ring", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=1))
    merges = coalesce_buylist(path)
    assert len(merges) == 1
    assert merges[0]["card_name"] == "Lightning Bolt"
    items = load_buylist(path)
    assert [i.card_name for i in items] == ["Dark Ritual", "Lightning Bolt", "Sol Ring"]


def test_coalesce_already_sorted_with_no_duplicates_does_not_rewrite(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Dark Ritual", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", target_quantity=1))
    before = path.read_bytes()
    assert coalesce_buylist(path) == []
    assert path.read_bytes() == before


# ── validate_and_fix_names ──────────────────────────────────────────────────

class _StubScryfallClient:
    """Stand-in for ScryfallClient, no network involved."""
    def __init__(self, by_id: dict[str, str] | None = None, by_name: dict[str, str | None] | None = None):
        self._by_id = by_id or {}      # scryfall_id -> canonical name
        self._by_name = by_name or {}  # queried name -> canonical name, or None if unresolved

    def get_card_metadata(self, scryfall_id: str) -> dict:
        if scryfall_id not in self._by_id:
            from manabot.api.scryfall import ScryfallAPIError
            raise ScryfallAPIError(f"not found: {scryfall_id}")
        return {"name": self._by_id[scryfall_id]}

    def resolve_canonical_name(self, name: str, raise_errors: bool = False) -> str | None:
        return self._by_name.get(name)


def test_validate_and_fix_names_corrects_pinned_row_from_scryfall_id(tmp_path):
    """A misspelled card_name on a pinned row is cosmetic-only — matching already uses
    the id — so it's silently correctable to that id's own Scryfall name."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Hinnata the Dawn Crowned", scryfall_id="abc-123"))
    client = _StubScryfallClient(by_id={"abc-123": "Hinata, Dawn-Crowned"})

    changes = validate_and_fix_names(path, client)

    assert changes == [{
        "card_name": "Hinnata the Dawn Crowned", "new_name": "Hinata, Dawn-Crowned",
        "scryfall_id": "abc-123", "action": "corrected",
    }]
    items = load_buylist(path)
    assert items[0].card_name == "Hinata, Dawn-Crowned"
    assert items[0].scryfall_id == "abc-123"  # pin itself is untouched


def test_validate_and_fix_names_leaves_pinned_row_unchanged_when_name_already_correct(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", scryfall_id="abc-123"))
    client = _StubScryfallClient(by_id={"abc-123": "Lightning Bolt"})
    before = path.read_bytes()

    assert validate_and_fix_names(path, client) == []
    assert path.read_bytes() == before


def test_validate_and_fix_names_corrects_unpinned_row_without_pinning_it(tmp_path):
    """An unpinned row's name gets corrected via name lookup, but scryfall_id stays
    blank — matching still falls through to name-based matching, not an id pin."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Hinnata the Dawn Crowned"))
    client = _StubScryfallClient(by_name={"Hinnata the Dawn Crowned": "Hinata, Dawn-Crowned"})

    changes = validate_and_fix_names(path, client)

    assert changes == [{
        "card_name": "Hinnata the Dawn Crowned", "new_name": "Hinata, Dawn-Crowned",
        "scryfall_id": "", "action": "corrected",
    }]
    items = load_buylist(path)
    assert items[0].card_name == "Hinata, Dawn-Crowned"
    assert items[0].scryfall_id is None


def test_validate_and_fix_names_flags_unresolved_name_without_changing_it(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="zzz not a card zzz"))
    client = _StubScryfallClient(by_name={"zzz not a card zzz": None})
    before = path.read_bytes()

    changes = validate_and_fix_names(path, client)

    assert changes == [{
        "card_name": "zzz not a card zzz", "new_name": "",
        "scryfall_id": "", "action": "unresolved",
    }]
    assert path.read_bytes() == before  # nothing to safely correct it to


def test_validate_and_fix_names_accepts_front_face_of_two_faced_card(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Glóin the Mighty"))
    append_to_buylist(path, _make_item(card_name="Bala Ged Recovery // Bala Ged Sanctuary"))
    client = _StubScryfallClient(by_name={
        "Glóin the Mighty": "Glóin the Mighty // Easy Pickings",
        "Bala Ged Recovery // Bala Ged Sanctuary": "Bala Ged Recovery // Bala Ged Sanctuary",
    })
    before = path.read_bytes()

    assert validate_and_fix_names(path, client) == []
    assert path.read_bytes() == before


def test_validate_and_fix_names_corrects_typo_to_front_face_with_accents(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Gloin the MIghty"))
    append_to_buylist(path, _make_item(card_name="Dain Ironfoot"))
    client = _StubScryfallClient(by_name={
        "Gloin the MIghty": "Glóin the Mighty // Easy Pickings",
        "Dain Ironfoot": "Dáin Ironfoot",
    })

    changes = validate_and_fix_names(path, client)

    assert [(c["card_name"], c["new_name"]) for c in changes] == [
        ("Gloin the MIghty", "Glóin the Mighty"),
        ("Dain Ironfoot", "Dáin Ironfoot"),
    ]
    assert [i.card_name for i in load_buylist(path)] == ["Glóin the Mighty", "Dáin Ironfoot"]


def test_validate_and_fix_names_keeps_both_faces_when_row_names_both(tmp_path):
    """A split card's front half can be another card ("Bind" vs "Bind // Liberate"), so a
    row that spells out both faces is corrected to the full name."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Bind // Liberat"))
    client = _StubScryfallClient(by_name={"Bind // Liberat": "Bind // Liberate"})

    changes = validate_and_fix_names(path, client)

    assert changes[0]["new_name"] == "Bind // Liberate"


class _FailingScryfallClient(_StubScryfallClient):
    def __init__(self):
        super().__init__()
        self.calls = 0

    def resolve_canonical_name(self, name, raise_errors=False):
        from manabot.api.scryfall import ScryfallAPIError
        self.calls += 1
        raise ScryfallAPIError("HTTP 429")


class _StubBulk:
    def __init__(self, names):
        self._names = names

    def canonical_name(self, name):
        return self._names.get(name)


def test_validate_and_fix_names_lookup_errors_are_not_reported_as_unresolved(tmp_path):
    """Nightly 2026-11-30: Scryfall rate-limited the check and 379 real cards (Lightning
    Bolt among them) were reported as unresolvable. Failures are skipped, and after a
    few in a row the rest of the file is left alone."""
    path = tmp_path / "bl.csv"
    for i in range(10):
        append_to_buylist(path, _make_item(card_name=f"Card {i}"))
    client = _FailingScryfallClient()
    before = path.read_bytes()

    assert validate_and_fix_names(path, client) == []
    assert client.calls == 5
    assert path.read_bytes() == before


def test_validate_and_fix_names_uses_local_bulk_before_api(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt"))
    append_to_buylist(path, _make_item(card_name="Dain Ironfoot"))
    append_to_buylist(path, _make_item(card_name="Glenn, the Voice of Calm"))
    bulk = _StubBulk({"Lightning Bolt": "Lightning Bolt", "Dain Ironfoot": "Dáin Ironfoot"})
    client = _StubScryfallClient(by_name={"Glenn, the Voice of Calm": "Gregor, Shrewd Magistrate"})

    changes = validate_and_fix_names(path, client, bulk=bulk)

    assert [(c["card_name"], c["new_name"]) for c in changes] == [
        ("Dain Ironfoot", "Dáin Ironfoot"),
        ("Glenn, the Voice of Calm", "Gregor, Shrewd Magistrate"),  # not local: API fuzzy
    ]


def test_validate_and_fix_names_pinned_lookup_failure_leaves_row_unchanged(tmp_path):
    """A stale/deleted scryfall_id shouldn't blow up the whole run — just skip that row."""
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", scryfall_id="deleted-id"))
    client = _StubScryfallClient()  # no entry for "deleted-id"
    before = path.read_bytes()

    assert validate_and_fix_names(path, client) == []
    assert path.read_bytes() == before


def test_validate_and_fix_names_missing_file_returns_empty():
    assert validate_and_fix_names(Path("nonexistent.csv"), _StubScryfallClient()) == []


def test_validate_and_fix_names_only_rewrites_when_something_changed(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Lightning Bolt", scryfall_id="aaa"))
    append_to_buylist(path, _make_item(card_name="Sol Ring", scryfall_id="bbb"))
    client = _StubScryfallClient(by_id={"aaa": "Lightning Bolt", "bbb": "Sol Ring"})
    before = path.read_bytes()

    assert validate_and_fix_names(path, client) == []
    assert path.read_bytes() == before



def test_fifo_matches_accents_punctuation_and_faces(tmp_path):
    path = tmp_path / "bl.csv"
    append_to_buylist(path, _make_item(card_name="Hengegate Pathway", target_quantity=3))
    append_to_buylist(path, _make_item(card_name="Charred Foyer // Warped Space", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Olorin's Searing Light", target_quantity=1))
    append_to_buylist(path, _make_item(card_name="Gregor, Shrewd Magistrate", target_quantity=1))
    unmatched: list[str] = []
    affected = remove_purchases_fifo(path, [
        ("Hengegate Pathway // Mistgate Pathway", 1),
        ("Charred Foyer", 1),
        ("Olórin's Searing Light", 1),
        ("gregor shrewd magistrate", 1),
        ("Snap", 1),
    ], unmatched=unmatched)
    assert len(affected) == 4
    assert unmatched == ["Snap"]
    remaining = load_buylist(path)
    assert [(i.card_name, i.target_quantity) for i in remaining] == [("Hengegate Pathway", 2)]


def test_fifo_unmatched_when_file_missing(tmp_path):
    unmatched: list[str] = []
    assert remove_purchases_fifo(tmp_path / "none.csv", [("Snap", 1)], unmatched=unmatched) == []
    assert unmatched == ["Snap"]
