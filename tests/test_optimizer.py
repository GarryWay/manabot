"""Tests for the cart optimizer module and ManaPoolClient.run_optimizer."""
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import responses as resp_mock

from manabot.api.manapool import ManaPool409Error, ManaPoolAPIError, ManaPoolClient
from manabot.models import BuyListItem, CartRequestItem, CartResult, Condition, Finish, MatchResult, MatchStatus, PriceListing
from manabot.optimizer import (
    _MAX_STALE_CALLS,
    _attach_actual_costs,
    _build_optimizer_payload,
    _acceptable_conditions,
    _is_better,
    _resolve_card_ids,
    _select_within_budget,
    build_request_items,
    OFF_LIST_TAG,
    find_best_cart,
    parse_forced_cards,
    resolve_forced_cards,
    split_forced_value,
)

MANAPOOL_BASE = "https://manapool.com/api/v1"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _item(
    name: str = "Lightning Bolt",
    max_price: float = 2.00,
    min_cond: Condition = Condition.LP,
    foil: Finish = Finish.NONFOIL,
    qty: int = 4,
    allowed_sets: list[str] | None = None,
) -> BuyListItem:
    return BuyListItem(
        card_name=name,
        target_quantity=qty,
        max_price_usd=max_price,
        min_condition=min_cond,
        foil=foil,
        allowed_sets=allowed_sets or [],
    )


def _listing(
    scryfall_id: str = "abc-123",
    name: str = "Lightning Bolt",
    set_code: str = "M10",
    condition: Condition = Condition.NM,
    finish: Finish = Finish.NONFOIL,
    price: float = 1.50,
    qty: int = 4,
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
        fetched_at=datetime.now(timezone.utc),
    )


def _matched(buy_item: BuyListItem, listing: PriceListing) -> MatchResult:
    return MatchResult(
        buy_list_item=buy_item,
        listings=[listing],
        best_price=listing.price_usd,
        is_good_buy=True,
        status=MatchStatus.MATCHED,
    )


def _optimizer_ndjson(
    subtotal_cents: int = 600,
    shipping_cents: int = 200,
    fee_cents: int = 50,
    inventory_id: str = "inv-1",
) -> str:
    """NDJSON body: one stats line, one cart line (simulates streamed response)."""
    stats = json.dumps({"stats": {"response_time": 42}})
    total = subtotal_cents + shipping_cents + fee_cents
    cart = json.dumps({
        "cart": [{"inventory_id": inventory_id, "quantity_selected": 4}],
        "totals": {
            "subtotal_cents": subtotal_cents,
            "shipping_cents": shipping_cents,
            "buyer_fee_cents": fee_cents,
            "total_cents": total,
            "seller_count": 1,
        },
    })
    return f"{stats}\n{cart}\n"


def _mock_card_ids() -> None:
    """Register a GET /products/singles mock that resolves any scryfall_ids to a
    deterministic card_id, for tests that exercise find_best_cart() end-to-end
    (it always resolves card_id via this endpoint before calling the optimizer)."""
    def _callback(request):
        from urllib.parse import parse_qs, urlparse
        qs = parse_qs(urlparse(request.url).query)
        scryfall_ids = qs.get("scryfall_ids", [])
        data = [{"scryfall_id": sid, "card_id": f"card-{sid}"} for sid in scryfall_ids]
        body = json.dumps({"meta": {"as_of": "2026-01-01T00:00:00Z"}, "data": data})
        return (200, {"Content-Type": "application/json"}, body)

    resp_mock.add_callback(
        resp_mock.GET, f"{MANAPOOL_BASE}/products/singles", callback=_callback,
    )


def _mock_optimizer_by_names(scorer) -> None:
    """Register a POST /buyer/optimizer callback mock that computes its response from
    which card names are present in the request payload, via
    scorer(names: list[str]) -> (subtotal_cents, shipping_cents, fee_cents).

    Deterministic regardless of call order or concurrency, unlike a FIFO-queued
    resp_mock.add() sequence — needed for find_best_cart() tests now that Phase 2 fires
    some trials concurrently (_bisect_batch_removal's parallel probe) rather than
    strictly one at a time.
    """
    def _callback(request):
        payload = json.loads(request.body)
        names = [entry["name"] for entry in payload["cart"]]
        subtotal_cents, shipping_cents, fee_cents = scorer(names)
        body = _optimizer_ndjson(subtotal_cents=subtotal_cents, shipping_cents=shipping_cents, fee_cents=fee_cents)
        return (200, {"Content-Type": "application/x-ndjson"}, body)

    resp_mock.add_callback(resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer", callback=_callback)


@pytest.fixture
def mp_client() -> ManaPoolClient:
    return ManaPoolClient(email="test@example.com", token="test-token")


# ---------------------------------------------------------------------------
# _acceptable_conditions
# ---------------------------------------------------------------------------

def test_acceptable_conditions_nm_only():
    assert _acceptable_conditions(Condition.NM) == ["NM"]


def test_acceptable_conditions_lp_includes_nm():
    assert _acceptable_conditions(Condition.LP) == ["NM", "LP"]


def test_acceptable_conditions_mp():
    assert _acceptable_conditions(Condition.MP) == ["NM", "LP", "MP"]


def test_acceptable_conditions_dmg_includes_all():
    result = _acceptable_conditions(Condition.DMG)
    assert result == ["NM", "LP", "MP", "HP", "DMG"]


# ---------------------------------------------------------------------------
# build_request_items
# ---------------------------------------------------------------------------

def test_build_request_items_matched():
    item = _item()
    listing = _listing()
    result = _matched(item, listing)

    cart_items = build_request_items([result])
    assert len(cart_items) == 1
    ci = cart_items[0]
    assert ci.buy_list_item is item
    assert ci.set_code == "M10"
    assert ci.estimated_price == pytest.approx(1.50)
    assert ci.estimated_margin == pytest.approx(0.50)


def test_build_request_items_skips_unresolved():
    result = MatchResult(buy_list_item=_item(), status=MatchStatus.UNRESOLVED)
    assert build_request_items([result]) == []


def test_build_request_items_skips_no_listings():
    result = MatchResult(
        buy_list_item=_item(),
        listings=[],
        best_price=None,
        status=MatchStatus.MATCHED,
    )
    assert build_request_items([result]) == []


def test_build_request_items_excludes_over_threshold_default():
    item = _item(max_price=1.00)
    listing = _listing(price=1.20)
    result = _matched(item, listing)
    result.best_price = 1.20
    # Default threshold 0% — $1.20 > $1.00
    assert build_request_items([result], over_budget_pct=0.0) == []


def test_build_request_items_includes_within_threshold():
    item = _item(max_price=1.00)
    listing = _listing(price=1.15)
    result = _matched(item, listing)
    result.best_price = 1.15
    # 20% threshold — $1.15 ≤ $1.20
    items = build_request_items([result], over_budget_pct=20.0)
    assert len(items) == 1
    assert items[0].estimated_margin == pytest.approx(-0.15)


def test_build_request_items_condition_ids_from_min_condition():
    item = _item(min_cond=Condition.MP)
    result = _matched(item, _listing())
    ci = build_request_items([result])[0]
    assert ci.condition_ids == ["NM", "LP", "MP"]


def test_build_request_items_finish_nonfoil():
    result = _matched(_item(foil=Finish.NONFOIL), _listing())
    assert build_request_items([result])[0].finish_ids == ["NF"]


def test_build_request_items_finish_foil():
    result = _matched(_item(foil=Finish.FOIL), _listing(finish=Finish.FOIL))
    assert build_request_items([result])[0].finish_ids == ["FO"]


def test_build_request_items_finish_any():
    result = _matched(_item(foil=Finish.ANY), _listing())
    assert build_request_items([result])[0].finish_ids == ["NF", "FO"]


def test_build_request_items_picks_cheapest_set_code():
    item = _item()
    cheap = _listing(set_code="ICE", price=1.00)
    expensive = _listing(set_code="M10", price=2.00)
    result = MatchResult(
        buy_list_item=item,
        listings=[expensive, cheap],
        best_price=1.00,
        status=MatchStatus.MATCHED,
    )
    ci = build_request_items([result])[0]
    assert ci.set_code == "ICE"


def test_build_request_items_skips_non_playable_set():
    """When scryfall is provided, listings from non-playable sets are excluded."""
    from unittest.mock import MagicMock
    scryfall = MagicMock()
    # WC04 → not playable; M10 → playable
    scryfall.is_playable_set.side_effect = lambda code: code != "WC04"

    item = _item(max_price=5.00)
    wc04_listing = _listing(set_code="WC04", price=0.50)  # cheapest overall but non-playable
    m10_listing = _listing(set_code="M10", price=2.00)
    result = MatchResult(
        buy_list_item=item,
        listings=[wc04_listing, m10_listing],
        best_price=0.50,
        status=MatchStatus.MATCHED,
    )
    items = build_request_items([result], scryfall=scryfall)
    assert len(items) == 1
    assert items[0].set_code == "M10"
    assert items[0].estimated_price == pytest.approx(2.00)


def test_build_request_items_skips_entirely_when_all_non_playable():
    """When all listings are non-playable, the item is dropped."""
    from unittest.mock import MagicMock
    scryfall = MagicMock()
    scryfall.is_playable_set.return_value = False

    result = MatchResult(
        buy_list_item=_item(max_price=5.00),
        listings=[_listing(set_code="WC04", price=1.00)],
        best_price=1.00,
        status=MatchStatus.MATCHED,
    )
    assert build_request_items([result], scryfall=scryfall) == []


# ---------------------------------------------------------------------------
# _build_optimizer_payload
# ---------------------------------------------------------------------------

def test_build_optimizer_payload_structure():
    item = _item(name="Counterspell", max_price=2.00, qty=4, min_cond=Condition.LP)
    result = _matched(item, _listing(name="Counterspell", set_code="ICE"))
    cart_items = build_request_items([result])

    payload = _build_optimizer_payload(cart_items)
    assert len(payload) == 1
    p = payload[0]
    assert p["type"] == "mtg_single"
    assert p["name"] == "Counterspell"
    assert p["is_token"] is False
    assert p["include_non_sanctioned_legal"] is False
    assert p["language_ids"] == ["EN"]
    # No allowed_sets on item → set_code omitted so optimizer can search all sanctioned printings
    assert "set_code" not in p
    assert p["quantity_requested"] == 4
    assert p["condition_ids"] == ["NM", "LP"]
    assert p["finish_ids"] == ["NF"]


def test_build_optimizer_payload_includes_set_code_when_allowed_sets_specified():
    item = _item(name="Counterspell", max_price=2.00, qty=1, min_cond=Condition.NM,
                 allowed_sets=["ICE"])
    result = _matched(item, _listing(name="Counterspell", set_code="ICE"))
    cart_items = build_request_items([result])

    payload = _build_optimizer_payload(cart_items)
    assert payload[0]["set_code"] == "ICE"


def test_build_optimizer_payload_omits_card_id_when_unresolved():
    """build_request_items() doesn't resolve card_id itself (that's _resolve_card_ids,
    which needs a client) — so a freshly built item has no card_id yet."""
    item = _item(name="Counterspell")
    result = _matched(item, _listing(name="Counterspell"))
    cart_items = build_request_items([result])
    assert cart_items[0].card_id == ""
    payload = _build_optimizer_payload(cart_items)
    assert "card_id" not in payload[0]


def test_build_optimizer_payload_includes_card_id_when_resolved():
    item = _item(name="Counterspell")
    ci = CartRequestItem(
        buy_list_item=item, set_code="ICE", estimated_price=1.50, estimated_margin=0.50,
        condition_ids=["NM"], finish_ids=["NF"], scryfall_id="sf-1", card_id="card-1",
    )
    payload = _build_optimizer_payload([ci])
    assert payload[0]["card_id"] == "card-1"


def test_build_request_items_sets_scryfall_id_from_chosen_listing():
    item = _item(name="Lightning Bolt")
    result = _matched(item, _listing(scryfall_id="bolt-sf-id"))
    cart_items = build_request_items([result])
    assert cart_items[0].scryfall_id == "bolt-sf-id"
    assert cart_items[0].card_id == ""  # not resolved yet — needs _resolve_card_ids


# ---------------------------------------------------------------------------
# _resolve_card_ids
# ---------------------------------------------------------------------------

class _FakeCardIdClient:
    """Records requested scryfall_ids and returns a deterministic card_id for each,
    minus any explicitly listed as unresolvable."""
    def __init__(self, unresolvable: set[str] | None = None):
        self.requested: list[str] | None = None
        self._unresolvable = unresolvable or set()

    def get_singles_by_scryfall_id(self, scryfall_ids: list[str]) -> dict[str, dict]:
        self.requested = list(scryfall_ids)
        return {
            sid: {"scryfall_id": sid, "card_id": f"card-{sid}", "set_code": "m10", "number": f"n-{sid}"}
            for sid in scryfall_ids
            if sid not in self._unresolvable
        }


def test_resolve_card_ids_empty_list_returns_empty():
    assert _resolve_card_ids([], _FakeCardIdClient()) == []


def test_resolve_card_ids_sets_card_id_from_client():
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    ci.card_id = ""
    ci.scryfall_id = "bolt-sf"
    client = _FakeCardIdClient()
    resolved = _resolve_card_ids([ci], client)
    assert len(resolved) == 1
    assert resolved[0].card_id == "card-bolt-sf"


def test_resolve_card_ids_skips_lookup_for_already_resolved_items():
    """An item with a pre-supplied card_id shouldn't trigger a lookup at all."""
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    ci.card_id = "already-set"
    ci.scryfall_id = "bolt-sf"
    client = _FakeCardIdClient()
    resolved = _resolve_card_ids([ci], client)
    assert resolved[0].card_id == "already-set"
    assert client.requested is None  # never called


def test_resolve_card_ids_drops_unresolvable_items():
    ci = _cart_item("Mystery Card", est_price=1.00, margin=1.00)
    ci.card_id = ""
    ci.scryfall_id = "unknown-sf"
    client = _FakeCardIdClient(unresolvable={"unknown-sf"})
    assert _resolve_card_ids([ci], client) == []


def test_resolve_card_ids_drops_items_with_no_scryfall_id():
    ci = _cart_item("No Scryfall ID", est_price=1.00, margin=1.00)
    ci.card_id = ""
    ci.scryfall_id = ""
    client = _FakeCardIdClient()
    assert _resolve_card_ids([ci], client) == []


def test_resolve_card_ids_mixed_resolved_and_unresolved():
    resolved_ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    resolved_ci.card_id = ""
    resolved_ci.scryfall_id = "bolt-sf"
    unresolved_ci = _cart_item("Mystery Card", est_price=1.00, margin=1.00)
    unresolved_ci.card_id = ""
    unresolved_ci.scryfall_id = "unknown-sf"

    client = _FakeCardIdClient(unresolvable={"unknown-sf"})
    result = _resolve_card_ids([resolved_ci, unresolved_ci], client)
    assert len(result) == 1
    assert result[0].buy_list_item.card_name == "Lightning Bolt"


def test_resolve_card_ids_pinned_row_gets_set_and_collector_number():
    """A buy list row pinned by scryfall_id resolves to set_code + collector_number,
    the identifier that holds the optimizer to that exact printing."""
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00, set_code="2XM")
    ci.buy_list_item.scryfall_id = "bolt-sf"
    ci.scryfall_id = "bolt-sf"
    resolved = _resolve_card_ids([ci], _FakeCardIdClient())
    assert resolved[0].set_code == "M10"
    assert resolved[0].collector_number == "n-bolt-sf"


def test_resolve_card_ids_unpinned_row_gets_no_collector_number():
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    ci.card_id = ""
    ci.scryfall_id = "bolt-sf"
    resolved = _resolve_card_ids([ci], _FakeCardIdClient())
    assert resolved[0].card_id == "card-bolt-sf"
    assert resolved[0].collector_number == ""


def test_resolve_card_ids_pinned_row_with_presupplied_card_id_still_looks_up_number():
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    ci.buy_list_item.scryfall_id = "bolt-sf"
    ci.scryfall_id = "bolt-sf"
    ci.card_id = "already-set"
    client = _FakeCardIdClient()
    resolved = _resolve_card_ids([ci], client)
    assert client.requested == ["bolt-sf"]
    assert resolved[0].card_id == "already-set"
    assert resolved[0].collector_number == "n-bolt-sf"


def test_build_optimizer_payload_pinned_item_sends_set_and_number_not_card_id():
    ci = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    ci.card_id = "card-1"
    ci.collector_number = "146"
    payload = _build_optimizer_payload([ci])
    assert payload[0]["set_code"] == "M10"
    assert payload[0]["collector_number"] == "146"
    assert "card_id" not in payload[0]


# ---------------------------------------------------------------------------
# ManaPoolClient.run_optimizer
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_run_optimizer_returns_last_cart(mp_client):
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=600, shipping_cents=200, fee_cents=50),
        content_type="application/x-ndjson",
    )
    result = mp_client.run_optimizer([{
        "type": "mtg_single", "name": "Lightning Bolt",
        "quantity_requested": 4, "condition_ids": ["NM"], "finish_ids": ["NF"],
    }])
    assert result["totals"]["total_cents"] == 850
    assert result["totals"]["subtotal_cents"] == 600
    assert len(result["cart"]) == 1
    assert result["cart"][0]["inventory_id"] == "inv-1"


@resp_mock.activate
def test_run_optimizer_skips_stats_lines(mp_client):
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(),
        content_type="application/x-ndjson",
    )
    result = mp_client.run_optimizer([])
    assert "stats" not in result
    assert "cart" in result


@resp_mock.activate
def test_run_optimizer_http_error_raises(mp_client):
    resp_mock.add(resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer", status=401)
    with pytest.raises(ManaPoolAPIError, match="401"):
        mp_client.run_optimizer([])


@resp_mock.activate
def test_run_optimizer_empty_stream_raises(mp_client):
    # Only stats line, no cart line
    body = json.dumps({"stats": {"response_time": 1}}) + "\n"
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=body,
        content_type="application/x-ndjson",
    )
    with pytest.raises(ManaPoolAPIError, match="no valid cart"):
        mp_client.run_optimizer([])


@resp_mock.activate
def test_run_optimizer_sends_correct_payload(mp_client):
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(),
        content_type="application/x-ndjson",
    )
    mp_client.run_optimizer(
        [{"type": "mtg_single", "name": "Bolt", "quantity_requested": 1}],
        model="balanced",
        destination_country="CA",
    )
    sent = json.loads(resp_mock.calls[0].request.body)
    assert sent["model"] == "balanced"
    assert sent["destination_country"] == "CA"
    assert sent["include_replacement_warehouses"] is False
    assert sent["ship_from_countries"] == ["US", "CA"]
    assert sent["cart"][0]["name"] == "Bolt"
    assert "filters" not in sent  # no UB/preorder filters requested


@resp_mock.activate
def test_run_optimizer_sends_filter_flags(mp_client):
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(),
        content_type="application/x-ndjson",
    )
    mp_client.run_optimizer(
        [],
        exclude_universes_beyond=True,
        exclude_preorder=True,
    )
    sent = json.loads(resp_mock.calls[0].request.body)
    sf = sent["filters"]["productFilters"]["singleFilters"]
    assert sf["excludeUniversesBeyond"] is True
    assert sf["excludePreRelease"] is True


# ---------------------------------------------------------------------------
# find_best_cart — exclude_ub derived from match_results
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_find_best_cart_exclude_ub_when_any_item_flagged(mp_client):
    _mock_card_ids()
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=200, shipping_cents=100, fee_cents=0),
        content_type="application/x-ndjson",
    )
    item_ub = _item(name="Sol Ring", max_price=2.00, qty=1, min_cond=Condition.NM)
    item_ub.exclude_ub = True
    item_ok = _item(name="Lightning Bolt", max_price=1.50, qty=1, min_cond=Condition.NM)

    find_best_cart([_matched(item_ub, _listing()), _matched(item_ok, _listing())], mp_client)

    post_calls = [c for c in resp_mock.calls if c.request.method == "POST"]
    sent = json.loads(post_calls[0].request.body)
    sf = sent["filters"]["productFilters"]["singleFilters"]
    assert sf["excludeUniversesBeyond"] is True


@resp_mock.activate
def test_find_best_cart_no_ub_filter_when_no_items_flagged(mp_client):
    _mock_card_ids()
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=200, shipping_cents=100, fee_cents=0),
        content_type="application/x-ndjson",
    )
    item = _item(name="Lightning Bolt", max_price=2.00, qty=1, min_cond=Condition.NM)

    find_best_cart([_matched(item, _listing())], mp_client)

    post_calls = [c for c in resp_mock.calls if c.request.method == "POST"]
    sent = json.loads(post_calls[0].request.body)
    assert "filters" not in sent


# ---------------------------------------------------------------------------
# find_best_cart
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_find_best_cart_happy_path(mp_client):
    # 4× Lightning Bolt at $1.50 each; max_price $2.00; total budget $8.00
    # Optimizer: subtotal $6, ship $2, fees $0.50 → total $8.50
    # net = $8.00 − $8.50 = −$0.50  (slightly over; still usable)
    _mock_card_ids()
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=600, shipping_cents=200, fee_cents=50),
        content_type="application/x-ndjson",
    )
    result = _matched(_item(max_price=3.00, qty=4), _listing(price=1.50))

    cart = find_best_cart([result], mp_client)
    assert cart is not None
    assert cart.total_usd == pytest.approx(8.50)
    assert cart.value_budget_usd == pytest.approx(12.00)  # 3.00 × 4
    assert cart.net_value_usd == pytest.approx(3.50)
    assert cart.is_profitable is True


def test_find_best_cart_no_eligible_items_returns_none(mp_client):
    item = _item(max_price=1.00)
    listing = _listing(price=2.00)
    result = _matched(item, listing)
    result.best_price = 2.00
    assert find_best_cart([result], mp_client) is None


def test_find_best_cart_no_matched_results_returns_none(mp_client):
    result = MatchResult(buy_list_item=_item(), status=MatchStatus.UNRESOLVED)
    assert find_best_cart([result], mp_client) is None


# ---------------------------------------------------------------------------
# optimize CLI command (integration-level)
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_cli_optimize_dry_run(tmp_path):
    from click.testing import CliRunner
    from manabot.cli import cli
    import json as _json

    FIXTURE_PRICES = Path(__file__).parent / "fixtures" / "sample_prices.json"
    FIXTURE_BUYLIST = Path(__file__).parent / "fixtures" / "sample_buylist.csv"
    SCRYFALL_BASE = "https://api.scryfall.com"
    LOTUS_ID = "b0faa7f2-b547-42c4-a810-839da50dadfe"

    resp_mock.add(
        resp_mock.GET, "https://manapool.com/api/v1/prices/singles",
        json=_json.loads(FIXTURE_PRICES.read_text()),
    )
    resp_mock.add(
        resp_mock.GET, f"{SCRYFALL_BASE}/cards/{LOTUS_ID}",
        json={"id": LOTUS_ID, "name": "Black Lotus", "flavor_name": None, "promo_types": []},
    )

    runner = CliRunner(env={
        "MANAPOOL_EMAIL": "test@example.com",
        "MANAPOOL_TOKEN": "test-token",
        "DB_PATH": str(tmp_path / "test.db"),
        "REPORTS_DIR": str(tmp_path / "reports"),
        "DISCORD_WEBHOOK_URL": "",
    })
    result = runner.invoke(cli, [
        "optimize",
        "--buylist", str(FIXTURE_BUYLIST),
        "--dry-run",
    ])
    assert result.exit_code == 0, result.output
    assert "dry-run" in result.output.lower()


# ---------------------------------------------------------------------------
# _select_within_budget
# ---------------------------------------------------------------------------

def test_select_within_budget_fits_all():
    items = [
        _cart_item("Bolt", est_price=1.50, margin=0.50, qty=4),   # cost $6.00
        _cart_item("Ritual", est_price=0.50, margin=0.25, qty=2), # cost $1.00
    ]
    selected = _select_within_budget(items, budget_usd=8.00)
    assert len(selected) == 2


def test_select_within_budget_skips_one_but_fits_smaller():
    # Budget $7.20 (equivalent to old $9.00 × 0.80 — caller now controls headroom).
    # Can't fit Bolt ($6) + Dual ($4): $10 > $7.20, skip Dual.
    # Can fit Bolt ($6) + Ritual ($1): $7 ≤ $7.20, include Ritual.
    items = [
        _cart_item("Bolt", est_price=1.50, margin=0.50, qty=4),    # cost $6.00, margin ×4 = $2.00
        _cart_item("Dual Land", est_price=4.00, margin=1.00, qty=1), # cost $4.00, margin ×1 = $1.00
        _cart_item("Ritual", est_price=0.50, margin=0.25, qty=2),   # cost $1.00, margin ×2 = $0.50
    ]
    # Sorted by total margin: Bolt ($2.00), Dual ($1.00), Ritual ($0.50)
    # Bolt ($6.00 ≤ $7.20): included. Dual ($4.00 → $10.00 > $7.20): skipped.
    # Ritual ($1.00 → $7.00 ≤ $7.20): included.
    selected = _select_within_budget(items, budget_usd=7.20)
    names = {x.buy_list_item.card_name for x in selected}
    assert "Bolt" in names
    assert "Ritual" in names
    assert "Dual Land" not in names


def test_select_within_budget_empty_when_nothing_fits():
    items = [_cart_item("Dual Land", est_price=100.00, margin=10.00, qty=1)]
    assert _select_within_budget(items, budget_usd=40.00) == []


def test_select_within_budget_sorts_by_total_savings():
    # Item A: margin $1 × qty 1 = $1.00 total savings, cost $5
    # Item B: margin $0.50 × qty 4 = $2.00 total savings, cost $4
    # Budget $4: only one can fit. B has higher total savings → B should be selected.
    items = [
        _cart_item("A", est_price=5.00, margin=1.00, qty=1),
        _cart_item("B", est_price=1.00, margin=0.50, qty=4),
    ]
    selected = _select_within_budget(items, budget_usd=4.00)
    assert len(selected) == 1
    assert selected[0].buy_list_item.card_name == "B"


# ---------------------------------------------------------------------------
# _is_better
# ---------------------------------------------------------------------------

def _make_cart(total_usd: float, net_value_usd: float) -> CartResult:
    return CartResult(
        items=[], raw_cart=[], subtotal_usd=total_usd,
        shipping_usd=0.0, fees_usd=0.0, total_usd=total_usd,
        value_budget_usd=total_usd + net_value_usd, net_value_usd=net_value_usd,
    )


def test_is_better_no_budget_constraint():
    assert _is_better(_make_cart(10, 5), None, None) is True
    a = _make_cart(10, 5)
    b = _make_cart(10, 3)
    assert _is_better(a, b, None) is True
    assert _is_better(b, a, None) is False


def test_is_better_within_budget_prefers_higher_net():
    cap = 20.0
    high_net = _make_cart(15, 10)
    low_net = _make_cart(15, 3)
    assert _is_better(high_net, low_net, cap) is True
    assert _is_better(low_net, high_net, cap) is False


def test_is_better_within_budget_beats_over_budget():
    cap = 20.0
    within = _make_cart(18, 2)
    over = _make_cart(25, 100)  # huge net but over cap
    assert _is_better(within, over, cap) is True
    assert _is_better(over, within, cap) is False


def test_is_better_both_over_budget_prefers_cheaper_total():
    cap = 10.0
    closer = _make_cart(12, 5)
    further = _make_cart(20, 8)
    assert _is_better(closer, further, cap) is True
    assert _is_better(further, closer, cap) is False


# ---------------------------------------------------------------------------
# find_best_cart with max_cart_usd
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_find_best_cart_respects_spending_cap(mp_client):
    """Items that would bust the cap are dropped during pre-selection."""
    _mock_card_ids()
    # Two items: Bolt ($6 estimated) + Dual ($10 estimated) = $16 total
    # Budget $8 → only Bolt fits in pre-selection
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=600, shipping_cents=150, fee_cents=25),
        content_type="application/x-ndjson",
    )

    bolt = _matched(_item(name="Lightning Bolt", max_price=2.00, qty=4), _listing(name="Lightning Bolt", price=1.50))
    dual = _matched(
        _item(name="Dual Land", max_price=15.00, qty=1),
        _listing(name="Dual Land", set_code="LEA", price=10.00, qty=1),
    )
    dual.best_price = 10.00

    cart = find_best_cart([bolt, dual], mp_client, max_cart_usd=8.00)
    assert cart is not None
    assert len(cart.items) == 1
    assert cart.items[0].buy_list_item.card_name == "Lightning Bolt"
    post_calls = [c for c in resp_mock.calls if c.request.method == "POST"]
    assert len(post_calls) == 1  # only baseline, no iteration needed


def test_find_best_cart_returns_none_when_nothing_fits_budget(mp_client):
    dual = _matched(
        _item(name="Dual Land", max_price=15.00, qty=1),
        _listing(name="Dual Land", price=10.00, qty=1),
    )
    dual.best_price = 10.00
    # Budget $5 — $10 item can't fit even at estimated price
    assert find_best_cart([dual], mp_client, max_cart_usd=5.00) is None




# ---------------------------------------------------------------------------
# find_best_cart: 409 retry
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_find_best_cart_retries_after_409(mp_client):
    """When the baseline 409s, the offending item is removed and the call is retried."""
    _mock_card_ids()
    body_409 = json.dumps({
        "status": 409,
        "message": "Could not find inventory to satisfy request",
        "details": [{"item": {"name": "Stoneforged Blade // Germ", "type": "mtg_single"}}],
    })
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=body_409, status=409, content_type="application/json",
    )
    # Second call (without the unresolvable item) succeeds
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=150, shipping_cents=100, fee_cents=10),
        content_type="application/x-ndjson",
    )

    bad = _matched(
        _item(name="Stoneforged Blade // Germ", max_price=5.00, qty=1),
        _listing(name="Stoneforged Blade // Germ", price=1.00),
    )
    good = _matched(_item(name="Lightning Bolt", max_price=2.00, qty=1), _listing(price=1.00))

    cart = find_best_cart([bad, good], mp_client, preselected=[
        _cart_item("Stoneforged Blade // Germ", est_price=1.00, margin=4.00),
        _cart_item("Lightning Bolt", est_price=1.00, margin=1.00),
    ])
    assert cart is not None
    assert len(cart.items) == 1
    assert cart.items[0].buy_list_item.card_name == "Lightning Bolt"
    optimizer_calls = [c for c in resp_mock.calls if c.request.url.endswith("/buyer/optimizer")]
    assert len(optimizer_calls) == 2  # retried once


@resp_mock.activate
def test_find_best_cart_returns_none_when_all_items_409(mp_client):
    """If all items are unresolvable, find_best_cart returns None."""
    body_409 = json.dumps({
        "status": 409,
        "message": "Could not find inventory to satisfy request",
        "details": [{"item": {"name": "Lightning Bolt", "type": "mtg_single"}}],
    })
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=body_409, status=409, content_type="application/json",
    )

    result = _matched(_item(name="Lightning Bolt", max_price=2.00, qty=1), _listing(price=1.00))
    cart = find_best_cart([result], mp_client, preselected=[
        _cart_item("Lightning Bolt", est_price=1.00, margin=1.00),
    ])
    assert cart is None


# ---------------------------------------------------------------------------
# Helper: CartRequestItem factory for unit tests
# ---------------------------------------------------------------------------

def _cart_item(
    name: str,
    est_price: float,
    margin: float,
    qty: int = 1,
    set_code: str = "M10",
) -> CartRequestItem:
    return CartRequestItem(
        buy_list_item=BuyListItem(
            card_name=name,
            target_quantity=qty,
            max_price_usd=est_price + margin,
            min_condition=Condition.NM,
        ),
        set_code=set_code,
        estimated_price=est_price,
        estimated_margin=margin,
        condition_ids=["NM"],
        finish_ids=["NF"],
        # Pre-supplied so find_best_cart's card_id resolution treats this item as
        # already resolved and skips the GET /products/singles lookup for it.
        card_id=f"card-{name.lower()}",
    )


def _cart_result(
    items: list[CartRequestItem],
    total_usd: float,
    net_value_usd: float,
) -> CartResult:
    """Build a minimal CartResult for use as the 'current' arg to try_add_items."""
    return CartResult(
        items=items,
        raw_cart=[],
        subtotal_usd=total_usd,
        shipping_usd=0.0,
        fees_usd=0.0,
        total_usd=total_usd,
        value_budget_usd=total_usd + net_value_usd,
        net_value_usd=net_value_usd,
    )


# ---------------------------------------------------------------------------
# try_add_items
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _group_by_seller
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# find_best_cart: forced_card_names
# ---------------------------------------------------------------------------

@resp_mock.activate
def test_forced_card_included_despite_over_budget_pct_filter(mp_client):
    """A forced card bypasses the over_budget_pct price filter and is always eligible."""
    _mock_card_ids()
    # Counterspell: max_price=$1.00, listing=$1.50 — 50% over max → normally filtered out.
    # With forced, it must appear in the initial eligible set and in the final cart.
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=150, shipping_cents=100, fee_cents=0),
        content_type="application/x-ndjson",
    )

    counter = _matched(
        _item(name="Counterspell", max_price=1.00, qty=1),
        _listing(name="Counterspell", set_code="7ED", price=1.50, qty=1),
    )
    counter.best_price = 1.50

    # over_budget_pct=0 would normally exclude Counterspell (1.50 > 1.00).
    cart = find_best_cart(
        [counter], mp_client,
        max_cart_usd=10.00,
        over_budget_pct=0.0,
        forced_card_names=frozenset({"Counterspell"}),
    )
    assert cart is not None
    assert cart.items[0].buy_list_item.card_name == "Counterspell"


@resp_mock.activate
def test_forced_card_not_removed_when_only_item(mp_client):
    """When the only item is forced, there is nothing to prune: the baseline is the answer."""
    _mock_card_ids()
    # Counterspell is forced and is the only item.
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=150, shipping_cents=100, fee_cents=0),
        content_type="application/x-ndjson",
    )

    counter = _matched(
        _item(name="Counterspell", max_price=1.00, qty=1),
        _listing(name="Counterspell", set_code="7ED", price=1.50, qty=1),
    )
    counter.best_price = 1.50

    cart = find_best_cart(
        [counter], mp_client,
        max_cart_usd=10.00,
        forced_card_names=frozenset({"Counterspell"}),
    )
    post_calls = [c for c in resp_mock.calls if c.request.method == "POST"]
    assert len(post_calls) == 1  # baseline only — no removal trials
    assert cart is not None
    assert cart.items[0].buy_list_item.card_name == "Counterspell"


@resp_mock.activate
def test_forced_card_cost_deducted_from_optional_budget(mp_client):
    """Forced card's estimated cost is deducted from the optional build budget."""
    _mock_card_ids()
    # max_cart_usd=$10 → build_budget=$8 (×0.80). Forced Dual=$5 → optional_budget=$3.
    # Bolt costs $4/ea × 1 = $4 > $3 → Bolt excluded from initial selection.
    # The optimizer baseline runs with only the forced Dual Land.
    # Use separate seller IDs so Bolt doesn't get added as a Phase-3 free rider.
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=500, shipping_cents=200, fee_cents=0),
        content_type="application/x-ndjson",
    )

    bolt_listing = PriceListing(
        scryfall_id="bolt-id", card_name="Lightning Bolt", set_code="M10",
        condition=Condition.NM, finish=Finish.NONFOIL, price_usd=4.00,
        quantity_available=1, seller_id="seller_bolt",
        fetched_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    dual_listing = PriceListing(
        scryfall_id="dual-id", card_name="Dual Land", set_code="LEA",
        condition=Condition.NM, finish=Finish.NONFOIL, price_usd=5.00,
        quantity_available=1, seller_id="seller_dual",
        fetched_at=__import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )
    bolt = _matched(_item(name="Lightning Bolt", max_price=6.00, qty=1), bolt_listing)
    dual = _matched(_item(name="Dual Land", max_price=8.00, qty=1), dual_listing)
    bolt.best_price = 4.00
    dual.best_price = 5.00

    cart = find_best_cart(
        [bolt, dual], mp_client,
        max_cart_usd=10.00,
        forced_card_names=frozenset({"Dual Land"}),
    )
    assert cart is not None
    # Bolt squeezed out of initial selection; Dual forced into cart.
    # Bolt would be in _overflow (free rider pool) but has a different seller → Phase 3 skips it.
    # Bolt also a new-seller candidate for Phase 4, but no mock registered for that call.
    # The cart contains at minimum the forced Dual Land.
    names = {x.buy_list_item.card_name for x in cart.items}
    assert "Dual Land" in names


def test_parse_forced_cards_quantity_prefix():
    names, qty = parse_forced_cards(["2 Mystic Gate", "3x Sol Ring", "Lightning Bolt", "  ", "Lord Skitter, Sewer King"])
    assert names == {"Mystic Gate", "Sol Ring", "Lightning Bolt", "Lord Skitter, Sewer King"}
    assert qty == {"Mystic Gate": 2, "Sol Ring": 3}


def test_parse_forced_cards_zero_quantity_is_not_an_override():
    names, qty = parse_forced_cards(["0 Sol Ring"])
    assert names == {"0 Sol Ring"}
    assert qty == {}


@resp_mock.activate
def test_forced_quantity_overrides_buylist_target(mp_client):
    """A forced quantity replaces target_quantity in the optimizer request, without
    mutating the caller's buy list item."""
    _mock_card_ids()
    resp_mock.add(
        resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer",
        body=_optimizer_ndjson(subtotal_cents=150, shipping_cents=100, fee_cents=0),
        content_type="application/x-ndjson",
    )

    gate = _matched(
        _item(name="Mystic Gate", max_price=5.00, qty=3),
        _listing(name="Mystic Gate", set_code="M3C", price=1.00, qty=4),
    )
    gate.best_price = 1.00

    cart = find_best_cart(
        [gate], mp_client,
        max_cart_usd=20.00,
        forced_card_names=frozenset({"Mystic Gate"}),
        forced_quantities={"Mystic Gate": 1},
    )
    assert cart is not None
    post = next(c for c in resp_mock.calls if c.request.method == "POST")
    payload = json.loads(post.request.body)
    assert [i["quantity_requested"] for i in payload["cart"]] == [1]
    assert cart.items[0].buy_list_item.target_quantity == 1
    assert gate.buy_list_item.target_quantity == 3


# ---------------------------------------------------------------------------
# _chunk
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _try_batch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _bisect_batch_removal
# ---------------------------------------------------------------------------

class _FakeOptimizerClient:
    """Deterministic stand-in for ManaPoolClient.run_optimizer(), for testing
    _bisect_batch_removal's control flow without any HTTP mocking. penalty_if_absent
    simulates a card that quietly earns shipping-consolidation credit -- removing it
    makes every other trial that also lacks it worse, even though its own margin looks bad.
    """
    def __init__(self, base_prices, penalty_if_absent=None, fail_names=None):
        self.base_prices = base_prices
        self.penalty_if_absent = penalty_if_absent or {}
        self.fail_names = fail_names or set()
        self.call_count = 0
        self.thread_ids: set = set()

    def run_optimizer(self, cart, **kwargs):
        self.call_count += 1
        self.thread_ids.add(threading.get_ident())
        names = [entry["name"] for entry in cart]
        if any(n in self.fail_names for n in names):
            raise ManaPoolAPIError("simulated failure")
        subtotal = sum(self.base_prices.get(n, 1.0) for n in names)
        penalty = sum(v for k, v in self.penalty_if_absent.items() if k not in names)
        return {
            "cart": [{"inventory_id": f"inv-{n}", "quantity_selected": 1} for n in names],
            "totals": {
                "subtotal_cents": round(subtotal * 100),
                "shipping_cents": round(penalty * 100),
                "buyer_fee_cents": 0,
                "total_cents": round((subtotal + penalty) * 100),
            },
        }


def _net_value_accept(trial: CartResult, baseline: CartResult) -> bool:
    return trial.net_value_usd >= baseline.net_value_usd


def _run_kwargs_for_fake():
    return {"model": "lowest_price", "destination": "US"}


# ---------------------------------------------------------------------------
# resolve_forced_cards
# ---------------------------------------------------------------------------

class _StubNameResolver:
    def __init__(self, names: dict[str, str]):
        self._names = names

    def resolve_canonical_name(self, name: str) -> str | None:
        return self._names.get(name)


def test_resolve_forced_cards_reports_off_list_names_without_override():
    buy_list = [_item(name="Mystic Gate", qty=2)]
    forced = resolve_forced_cards(buy_list, frozenset({"Mystic Gate", "Sol Ring"}), {})
    assert forced.not_on_buylist == ["Sol Ring"]
    assert forced.buy_list == buy_list


def test_resolve_forced_cards_adds_off_list_rows_with_override():
    buy_list = [_item(name="Mystic Gate", qty=2)]
    scryfall = _StubNameResolver({
        "sol ring": "Sol Ring",
        "Hengegate": "Hengegate Pathway // Mistgate Pathway",
        "mystic gate": "Mystic Gate",
    })
    forced = resolve_forced_cards(
        buy_list, frozenset({"sol ring", "Hengegate", "mystic gate", "Nonsense"}),
        {"sol ring": 3},
        allow_off_list=True, scryfall_client=scryfall,
    )
    assert forced.not_on_buylist == []
    assert forced.unresolved == ["Nonsense"]
    assert forced.names == {"Sol Ring", "Hengegate Pathway", "Mystic Gate"}
    assert forced.quantities == {"Sol Ring": 3}
    added = {i.card_name: i for i in forced.buy_list[1:]}
    # "mystic gate" corrected onto the existing row rather than duplicated.
    assert set(added) == {"Sol Ring", "Hengegate Pathway"}
    assert added["Sol Ring"].target_quantity == 3
    assert added["Hengegate Pathway"].target_quantity == 1
    assert added["Sol Ring"].max_price_usd == 0.0
    assert added["Sol Ring"].min_condition == Condition.MP  # default
    assert OFF_LIST_TAG in added["Sol Ring"].tags
    assert len(buy_list) == 1  # caller's list untouched


def test_resolve_forced_cards_off_list_condition_override():
    forced = resolve_forced_cards(
        [], frozenset({"Sol Ring"}), {},
        allow_off_list=True, scryfall_client=_StubNameResolver({"Sol Ring": "Sol Ring"}),
        off_list_condition=Condition.LP,
    )
    assert forced.buy_list[0].min_condition == Condition.LP


def test_build_request_items_ignore_price_cap_keeps_zero_max_price_item():
    result = _matched(
        _item(name="Sol Ring", max_price=0.0, qty=1),
        _listing(name="Sol Ring", set_code="C21", price=1.50, qty=1),
    )
    result.best_price = 1.50
    assert build_request_items([result]) == []
    items = build_request_items([result], ignore_price_cap=True)
    assert len(items) == 1
    assert items[0].estimated_margin == pytest.approx(-1.50)


# ---------------------------------------------------------------------------
# split_forced_value / UB exclusion in expansion phases
# ---------------------------------------------------------------------------

def test_split_forced_value_excludes_forced_cards_from_net_value():
    forced = CartRequestItem(
        buy_list_item=_item(name="Sol Ring", max_price=0.0, qty=1),
        set_code="C21", estimated_price=3.00, estimated_margin=-3.00,
        condition_ids=["NM"], finish_ids=["NF"],
    )
    optional = CartRequestItem(
        buy_list_item=_item(name="Lightning Bolt", max_price=2.00, qty=2),
        set_code="M10", estimated_price=1.00, estimated_margin=1.00,
        condition_ids=["NM"], finish_ids=["NF"],
    )
    # value budget $4 (bolts only), total $6.50 → raw net -$2.50
    cart = CartResult(
        items=[forced, optional], raw_cart=[],
        subtotal_usd=5.00, shipping_usd=1.50, fees_usd=0.0, total_usd=6.50,
        value_budget_usd=4.00, net_value_usd=-2.50,
    )
    forced_cost, net = split_forced_value(cart, frozenset({"Sol Ring"}))
    assert forced_cost == pytest.approx(3.00)
    assert net == pytest.approx(0.50)  # $4 value − ($6.50 − $3 forced)
    assert split_forced_value(cart, frozenset()) == (0.0, pytest.approx(-2.50))


# ---------------------------------------------------------------------------
# Free riders: any profitable listing from a seller already in the cart
# ---------------------------------------------------------------------------

def _seller_listing(seller: str, price: float, set_code: str = "M10", name: str = "Lightning Bolt") -> PriceListing:
    l = _listing(name=name, set_code=set_code, price=price, qty=1)
    l.seller_id = seller
    return l


def test_build_optimizer_payload_sets_is_token_for_pinned_token():
    """A row pinned to a token printing must send is_token=true — ManaPool indexes
    tokens that way and 409s on a mismatch. Real cards keep is_token=false."""
    token_listing = _listing(scryfall_id="token-id", name="Inkling", set_code="PLST")
    token_listing.is_token = True
    token_item = _item(name="Inkling")
    token_item.scryfall_id = "token-id"
    real_item = _item(name="Counterspell")
    cart_items = build_request_items([
        _matched(token_item, token_listing),
        _matched(real_item, _listing(name="Counterspell", set_code="ICE")),
    ])
    payload = {p["name"]: p for p in _build_optimizer_payload(cart_items)}
    assert payload["Inkling"]["is_token"] is True
    assert payload["Counterspell"]["is_token"] is False


# --- run_optimizer: HTTP 429 rate limiting (2026-11-30) ---

_OPT_CART = [{"type": "mtg_single", "name": "Lightning Bolt", "card_id": "c1",
              "quantity_requested": 1, "condition_ids": ["NM"], "finish_ids": ["NF"]}]
_RATE_LIMITED = {"status": 429, "message": "Rate limit exceeded"}


@resp_mock.activate
def test_run_optimizer_retries_429_then_succeeds(mp_client, monkeypatch):
    waits = []
    monkeypatch.setattr("manabot.api.manapool.time.sleep", waits.append)
    url = f"{MANAPOOL_BASE}/buyer/optimizer"
    resp_mock.add(resp_mock.POST, url, json=_RATE_LIMITED, status=429)
    resp_mock.add(resp_mock.POST, url, json=_RATE_LIMITED, status=429)
    resp_mock.add(resp_mock.POST, url, body=_optimizer_ndjson(subtotal_cents=600),
                  content_type="application/x-ndjson")
    result = mp_client.run_optimizer(_OPT_CART)
    assert result["totals"]["subtotal_cents"] == 600
    assert waits == [2.0, 4.0]  # exponential backoff
    assert len(resp_mock.calls) == 3


@resp_mock.activate
def test_run_optimizer_honors_retry_after(mp_client, monkeypatch):
    waits = []
    monkeypatch.setattr("manabot.api.manapool.time.sleep", waits.append)
    url = f"{MANAPOOL_BASE}/buyer/optimizer"
    resp_mock.add(resp_mock.POST, url, json=_RATE_LIMITED, status=429, headers={"Retry-After": "7"})
    resp_mock.add(resp_mock.POST, url, body=_optimizer_ndjson(subtotal_cents=600),
                  content_type="application/x-ndjson")
    mp_client.run_optimizer(_OPT_CART)
    assert waits == [7.0]


@resp_mock.activate
def test_run_optimizer_gives_up_after_persistent_429(mp_client, monkeypatch):
    monkeypatch.setattr("manabot.api.manapool.time.sleep", lambda s: None)
    url = f"{MANAPOOL_BASE}/buyer/optimizer"
    for _ in range(ManaPoolClient._OPTIMIZER_429_RETRIES + 1):
        resp_mock.add(resp_mock.POST, url, json=_RATE_LIMITED, status=429)
    with pytest.raises(ManaPoolAPIError, match="429"):
        mp_client.run_optimizer(_OPT_CART)
    assert len(resp_mock.calls) == ManaPoolClient._OPTIMIZER_429_RETRIES + 1


# ---------------------------------------------------------------------------
# Call-budgeted search, against a simulated market (2026-11-30 redesign)
# ---------------------------------------------------------------------------

from urllib.parse import parse_qs, urlparse

from manabot.api.manapool import ManaPoolQuotaExhausted


class _Market:
    """Simulated ManaPool. Each card has one seller and a unit price; every seller in
    the cart adds ship_per_seller; fees are fee_rate × subtotal. Mocks POST
    /buyer/optimizer (totals computed from the request, like the real optimizer would)
    and GET /inventory/listings (each line's real price). quota=N makes the RateLimit
    header report the hourly window spent after N calls, and a 429 beyond that."""

    def __init__(self, cards, ship_per_seller=1.50, fee_rate=0.04, quota=None):
        self.cards = cards  # name -> (seller, unit price)
        self.ship_cents = round(ship_per_seller * 100)
        self.fee_rate = fee_rate
        self.quota = quota
        self.requests: list[list[str]] = []
        resp_mock.add_callback(resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer", callback=self._optimize)
        resp_mock.add_callback(resp_mock.GET, f"{MANAPOOL_BASE}/inventory/listings", callback=self._listings)

    @property
    def calls(self) -> int:
        return len(self.requests)

    def _optimize(self, request):
        if self.quota is not None and self.calls >= self.quota:
            return (429, {"Retry-After": "320", "Content-Type": "application/json"},
                    json.dumps({"status": 429, "message": "Rate limit exceeded"}))
        payload = json.loads(request.body)
        self.requests.append(sorted(e["name"] for e in payload["cart"]))
        lines, sellers, subtotal = [], set(), 0
        for e in payload["cart"]:
            seller, price = self.cards[e["name"]]
            qty = e["quantity_requested"]
            lines.append({"inventory_id": f"inv-{e['name']}", "quantity_selected": qty})
            subtotal += round(price * 100) * qty
            sellers.add(seller)
        shipping = self.ship_cents * len(sellers)
        fees = round(subtotal * self.fee_rate)
        cart = {"cart": lines, "totals": {
            "subtotal_cents": subtotal, "shipping_cents": shipping, "buyer_fee_cents": fees,
            "total_cents": subtotal + shipping + fees, "seller_count": len(sellers),
        }}
        headers = {"Content-Type": "application/x-ndjson"}
        if self.quota is not None:
            headers["RateLimit"] = f'"permin";r=2;t=20,"perhr";r={self.quota - self.calls};t=3000'
        return (200, headers, json.dumps({"stats": {}}) + "\n" + json.dumps(cart) + "\n")

    def _listings(self, request):
        items = []
        for inv in parse_qs(urlparse(request.url).query).get("id", []):
            name = inv[len("inv-"):]
            _, price = self.cards[name]
            items.append({"id": inv, "price_cents": round(price * 100),
                          "product": {"single": {"name": name, "scryfall_id": ""}}})
        return (200, {"Content-Type": "application/json"}, json.dumps({"inventory_items": items}))


def _names(cart) -> set[str]:
    return {x.buy_list_item.card_name for x in cart.items}


def _free_rider_market():
    """A sells well above its price; B and C are worth $0.36 more than they cost. B
    ships with A (free rider, worth keeping); C is alone with seller s2, whose $1.50
    shipping it can't cover."""
    market = _Market({"A": ("s1", 1.00), "B": ("s1", 1.00), "C": ("s2", 1.00)})
    items = [
        _cart_item("A", est_price=1.00, margin=5.00),
        _cart_item("B", est_price=1.00, margin=0.40),
        _cart_item("C", est_price=1.00, margin=0.40),
    ]
    return market, items


@resp_mock.activate
def test_search_stops_after_baseline_when_nothing_to_improve(mp_client):
    market = _Market({"A": ("s1", 1.00)})
    cart = find_best_cart([], mp_client, preselected=[_cart_item("A", est_price=1.00, margin=4.00)])
    assert _names(cart) == {"A"}
    assert market.calls == 1
    assert cart.optimizer_calls == 1


@resp_mock.activate
def test_search_prunes_card_whose_real_price_exceeds_max(mp_client):
    """B looked cheap in the pre-fetch, but the optimizer's line for it costs $3 against a
    $2 max. The real line price (GET /inventory/listings) exposes it; one call drops it."""
    market = _Market({"A": ("s1", 1.00), "B": ("s1", 3.00)})
    cart = find_best_cart([], mp_client, preselected=[
        _cart_item("A", est_price=1.00, margin=4.00),
        _cart_item("B", est_price=1.00, margin=1.00),
    ])
    assert _names(cart) == {"A"}
    assert market.calls == 2


@resp_mock.activate
def test_search_keeps_free_rider_and_drops_lone_marginal_card(mp_client):
    market, items = _free_rider_market()
    cart = find_best_cart([], mp_client, preselected=items)
    assert _names(cart) == {"A", "B"}
    # baseline, batch prune of B+C, batch re-add (rejected), B alone, C alone
    assert market.calls == 5
    assert cart.net_value_usd == pytest.approx(7.40 - (2.00 + 1.50 + 0.08))


@resp_mock.activate
def test_search_adds_expansion_batch_in_one_call(mp_client):
    market = _Market({"A": ("s1", 1.00), "D": ("s1", 2.00), "E": ("s1", 2.00), "F": ("s2", 2.00)})
    cart = find_best_cart(
        [], mp_client,
        preselected=[_cart_item("A", est_price=1.00, margin=4.00)],
        expansion_pool=[_cart_item(n, est_price=2.00, margin=3.00) for n in ("D", "E", "F")],
    )
    assert _names(cart) == {"A", "D", "E", "F"}
    assert market.requests[1] == ["A", "D", "E", "F"]  # all three added in one call
    assert market.calls == 2


@resp_mock.activate
def test_search_addition_batch_respects_cap_headroom(mp_client):
    """Only as many pool cards as fit under the cap go into the batch."""
    market = _Market({"A": ("s1", 1.00), "D": ("s1", 2.00), "E": ("s1", 2.00), "F": ("s1", 2.00)})
    cart = find_best_cart(
        [], mp_client, max_cart_usd=8.25,
        preselected=[_cart_item("A", est_price=1.00, margin=4.00)],
        expansion_pool=[_cart_item(n, est_price=2.00, margin=3.00) for n in ("D", "E", "F")],
    )
    # Each pool card is budgeted at $2.08 + half a seller's shipping ($0.75): two fit
    # the $5.71 headroom, the third doesn't, and isn't tried once the cart is near the cap.
    assert market.requests[1] == ["A", "D", "E"]
    assert cart.total_usd <= 8.25
    assert market.calls == 2


@resp_mock.activate
def test_search_no_single_card_lottery_after_failed_batch(mp_client):
    """Live run 2026-11-30: a pool of cheap cards each worth less than a seller's shipping,
    each from its own seller. The batch add fails, and none of them can pay for a new
    seller alone, so the search stops instead of trying them one per call."""
    cheap = {f"c{i}": (f"s{i + 2}", 0.15) for i in range(20)}
    market = _Market({"A": ("s1", 1.00), **cheap})
    cart = find_best_cart(
        [], mp_client,
        preselected=[_cart_item("A", est_price=1.00, margin=4.00)],
        expansion_pool=[_cart_item(n, est_price=0.15, margin=0.85) for n in cheap],
    )
    assert _names(cart) == {"A"}
    assert market.calls == 2  # baseline, one rejected batch of all 20


@resp_mock.activate
def test_search_stops_after_stale_calls(mp_client):
    """Pool cards look good on estimates ($1 vs $4 max) but really cost $2.50 and each
    brings its own $2.50 seller, so every add loses. The search gives up after
    _MAX_STALE_CALLS calls in a row without an improvement."""
    pool_cards = {f"p{i}": (f"s{i + 2}", 2.50) for i in range(20)}
    market = _Market({"A": ("s1", 1.00), **pool_cards}, ship_per_seller=2.50)
    cart = find_best_cart(
        [], mp_client,
        preselected=[_cart_item("A", est_price=1.00, margin=4.00)],
        expansion_pool=[_cart_item(n, est_price=1.00, margin=3.00) for n in pool_cards],
    )
    assert _names(cart) == {"A"}
    assert market.calls == 1 + _MAX_STALE_CALLS


@resp_mock.activate
def test_search_trims_over_cap_by_value_per_dollar(mp_client):
    """Over the cap, the worst value-per-dollar card goes first (B: $0.38 over $3.12),
    not the lowest-margin one (R: $0.90 on $0.10, which also rides free with A)."""
    market = _Market({"A": ("s1", 5.00), "B": ("s2", 3.00), "R": ("s1", 0.10)})
    cart = find_best_cart([], mp_client, max_cart_usd=9.50, preselected=[
        _cart_item("A", est_price=5.00, margin=2.00),
        _cart_item("B", est_price=3.00, margin=0.50),
        _cart_item("R", est_price=0.10, margin=0.90),
    ])
    assert _names(cart) == {"A", "R"}
    assert cart.total_usd <= 9.50
    # baseline (over cap), trim B, then a rejected prune of R (it shares A's seller)
    assert market.calls == 3


@resp_mock.activate
def test_search_never_prunes_forced_card(mp_client):
    market = _Market({"A": ("s1", 1.00), "F": ("s1", 3.00)})
    cart = find_best_cart(
        [], mp_client,
        preselected=[_cart_item("A", est_price=1.00, margin=4.00), _cart_item("F", est_price=1.00, margin=1.00)],
        forced_card_names=frozenset({"F"}),
    )
    assert _names(cart) == {"A", "F"}
    assert market.calls == 1


@resp_mock.activate
def test_search_respects_max_calls(mp_client):
    market, items = _free_rider_market()
    cart = find_best_cart([], mp_client, preselected=items, max_calls=3)
    assert market.calls == 3
    assert cart.optimizer_calls == 3
    assert _names(cart) == {"A"}  # best so far: after the batch prune


@resp_mock.activate
def test_search_stops_when_hourly_quota_used_up(mp_client):
    """Once ManaPool's RateLimit header says the hourly window is spent, the run stops
    without another call and returns the best cart so far."""
    market, items = _free_rider_market()
    market.quota = 2
    cart = find_best_cart([], mp_client, preselected=items)
    assert market.calls == 2
    assert cart.optimizer_calls == 2
    assert _names(cart) == {"A"}


@resp_mock.activate
def test_find_best_cart_raises_when_quota_already_used(mp_client):
    market = _Market({"A": ("s1", 1.00)}, quota=0)
    with pytest.raises(ManaPoolQuotaExhausted):
        find_best_cart([], mp_client, preselected=[_cart_item("A", est_price=1.00, margin=4.00)])
    assert market.calls == 0



@resp_mock.activate
def test_search_swaps_weak_card_for_better_one_at_the_cap(mp_client):
    """At the cap, G doesn't fit alongside A and B. A earns $0.24 on $4.16; swapping it
    for G ($3.84 on the same money) is one call. The earlier prune keeps A (dropping it
    alone loses value), which must not stop the swap."""
    market = _Market({"A": ("s1", 4.00), "B": ("s1", 1.00), "G": ("s1", 4.00)})
    cart = find_best_cart(
        [], mp_client, max_cart_usd=7.50,
        preselected=[_cart_item("A", est_price=4.00, margin=0.40), _cart_item("B", est_price=1.00, margin=4.00)],
        expansion_pool=[_cart_item("G", est_price=4.00, margin=4.00)],
    )
    assert _names(cart) == {"B", "G"}
    assert market.requests[-1] == ["B", "G"]
    assert market.calls == 3  # baseline, rejected prune of A, swap


# --- _attach_actual_costs

def _detail(inv_id, name, cents, scryfall_id=""):
    return {"id": inv_id, "price_cents": cents,
            "product": {"single": {"name": name, "scryfall_id": scryfall_id}}}


def test_attach_actual_costs_matches_front_face_and_pinned_printing():
    delver = _cart_item("Delver of Secrets", est_price=0.10, margin=1.00, qty=2)
    pinned = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    pinned.buy_list_item.scryfall_id = "sid-pinned"
    unpinned = _cart_item("Lightning Bolt", est_price=1.00, margin=1.00)
    result = _cart_result([delver, pinned, unpinned], total_usd=10.0, net_value_usd=0.0)
    result.raw_cart = [
        {"inventory_id": "i1", "quantity_selected": 2},
        {"inventory_id": "i2", "quantity_selected": 1},
        {"inventory_id": "i3", "quantity_selected": 1},
    ]
    client = MagicMock()
    client.get_inventory_details.return_value = [
        _detail("i1", "Delver of Secrets // Insectile Aberration", 50),
        _detail("i2", "Lightning Bolt", 100, scryfall_id="sid-pinned"),
        _detail("i3", "Lightning Bolt", 200, scryfall_id="sid-other"),
    ]
    _attach_actual_costs(result, client)
    assert result.item_costs == {
        id(delver): pytest.approx(1.00), id(pinned): pytest.approx(1.00), id(unpinned): pytest.approx(2.00),
    }


def test_attach_actual_costs_falls_back_when_lookup_fails():
    item = _cart_item("A", est_price=1.00, margin=1.00)
    result = _cart_result([item], total_usd=1.0, net_value_usd=1.0)
    result.raw_cart = [{"inventory_id": "i1", "quantity_selected": 1}]
    client = MagicMock()
    client.get_inventory_details.side_effect = ManaPoolAPIError("boom")
    _attach_actual_costs(result, client)
    assert result.item_costs == {}


# --- ManaPoolClient optimizer rate limiting

def test_parse_ratelimit_header():
    from manabot.api.manapool import parse_ratelimit_header
    assert parse_ratelimit_header('"permin";r=3;t=20,"perhr";r=0;t=320') == {
        "permin": (3, 20), "perhr": (0, 320),
    }
    assert parse_ratelimit_header(None) == {}


@resp_mock.activate
def test_run_optimizer_waits_out_per_minute_window(mp_client, monkeypatch):
    waits = []
    monkeypatch.setattr("manabot.api.manapool.time.sleep", waits.append)
    url = f"{MANAPOOL_BASE}/buyer/optimizer"
    for _ in range(2):
        resp_mock.add(resp_mock.POST, url, body=_optimizer_ndjson(), content_type="application/x-ndjson",
                      headers={"RateLimit": '"permin";r=0;t=15,"perhr";r=20;t=3000'})
    mp_client.run_optimizer(_OPT_CART)
    assert waits == []
    mp_client.run_optimizer(_OPT_CART)
    assert len(waits) == 1 and 14 < waits[0] <= 15
    assert mp_client.optimizer_calls_made == 2


@resp_mock.activate
def test_run_optimizer_raises_quota_exhausted_instead_of_long_sleep(mp_client, monkeypatch):
    waits = []
    monkeypatch.setattr("manabot.api.manapool.time.sleep", waits.append)
    resp_mock.add(resp_mock.POST, f"{MANAPOOL_BASE}/buyer/optimizer", json=_RATE_LIMITED, status=429,
                  headers={"Retry-After": "320"})
    with pytest.raises(ManaPoolQuotaExhausted) as exc:
        mp_client.run_optimizer(_OPT_CART)
    assert exc.value.reset_in_s == 320
    assert waits == []
    assert len(resp_mock.calls) == 1


def test_cart_card_list_sums_listings_per_card_front_face():
    from manabot.optimizer import cart_card_list

    class _Client:
        def get_inventory_details(self, ids):
            names = {"a": "Big Score", "b": "Big Score", "c": "Glóin the Mighty // Easy Pickings"}
            return [{"id": i, "product": {"single": {"name": names[i]}}} for i in ids if i in names]

    result = CartResult(items=[], raw_cart=[
        {"inventory_id": "a", "quantity_selected": 1},
        {"inventory_id": "b", "quantity_selected": 1},
        {"inventory_id": "c", "quantity_selected": 2},
        {"inventory_id": "zz", "quantity_selected": 1},
    ], subtotal_usd=0, shipping_usd=0, fees_usd=0, total_usd=0, value_budget_usd=0, net_value_usd=0)
    assert cart_card_list(result, _Client()) == [
        (1, "(inventory zz)"), (2, "Big Score"), (2, "Glóin the Mighty"),
    ]
