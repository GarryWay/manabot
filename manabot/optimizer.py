"""Cart value optimization using the ManaPool /buyer/optimizer endpoint.

Goal: maximize net value (Σ max_price_i × qty_i  −  total_cart_cost) by finding
the best subset of eligible buy-list items to send in a single optimizer run.

Scoring
-------
    value_budget  = Σ(buy_list_item.max_price_usd × target_quantity)
    net_value     = value_budget − optimizer_total_cost_usd

Search
------
    ManaPool allows 30 optimizer calls per hour, and a call can take minutes, so each
    call is made to count:

    1.  Build eligible items. An item whose cheapest listing is above max_price
        (× over_budget_pct) is never eligible: it can't add value at any shipping cost.
    2.  Resolve each item's ManaPool identifier via GET /products/singles (batched).
    3.  Greedily pre-select the best value-per-dollar items within the build budget
        (target_cart_usd, or 80% of max_cart_usd); the rest form the expansion pool.
    4.  Baseline optimizer call. After every call, GET /inventory/listings prices each
        cart line (not rate-limited), so decisions use real prices, not the pre-fetch.
    5.  Search (_search) until OPTIMIZER_CALLS_PER_RUN calls are spent, ManaPool reports
        the quota used up, or nothing is left to try: trim to the cap, prune losers and
        marginal items in batches, and add pool items in batches sized to the headroom.

    Neither /prices/singles nor the optimizer response says which seller a listing
    belongs to, so shipping can't be attributed per seller; each batch's validation
    call is what measures it.
"""
from __future__ import annotations

import dataclasses
import logging
import re
from typing import Iterable, TYPE_CHECKING

if TYPE_CHECKING:
    from manabot.api.scryfall import ScryfallClient
    from manabot.api.scryfall_bulk import ScryfallBulk

from manabot.models import (
    BuyListItem,
    CartRequestItem,
    CartResult,
    Condition,
    Finish,
    MatchResult,
    MatchStatus,
    PriceListing,
    _CONDITION_RANK,
)
from manabot.matcher import _normalize_name
from manabot.api.manapool import (
    ManaPool409Error,
    ManaPoolAPIError,
    ManaPoolClient,
    ManaPoolQuotaExhausted,
)

log = logging.getLogger(__name__)

_CONDITIONS_BEST_FIRST: list[Condition] = [
    Condition.NM, Condition.LP, Condition.MP, Condition.HP, Condition.DMG
]

_FINISH_IDS: dict[Finish, list[str]] = {
    Finish.NONFOIL: ["NF"],
    Finish.FOIL: ["FO"],
    Finish.ANY: ["NF", "FO"],
}


_FORCED_QTY_RE = re.compile(r"^(\d+)x?\s+(.+)$", re.IGNORECASE)


def parse_forced_cards(entries: Iterable[str]) -> tuple[frozenset[str], dict[str, int]]:
    """Parse forced-card entries into (names, quantity overrides).

    Each entry is a card name, optionally prefixed decklist-style with a quantity:
    "Sol Ring", "2 Mystic Gate", or "2x Mystic Gate". Entries without a quantity
    buy the buy list row's full target_quantity.
    """
    names: set[str] = set()
    quantities: dict[str, int] = {}
    for raw in entries:
        entry = raw.strip()
        if not entry:
            continue
        m = _FORCED_QTY_RE.match(entry)
        if m and int(m.group(1)) > 0:
            name = m.group(2).strip()
            quantities[name] = int(m.group(1))
        else:
            name = entry
        names.add(name)
    return frozenset(names), quantities



OFF_LIST_TAG = "forced-off-list"


@dataclasses.dataclass
class ForcedCards:
    """Forced cards checked against the buy list — see resolve_forced_cards()."""
    buy_list: list[BuyListItem]
    names: frozenset[str]
    quantities: dict[str, int]
    not_on_buylist: list[str] = dataclasses.field(default_factory=list)
    unresolved: list[str] = dataclasses.field(default_factory=list)


def resolve_forced_cards(
    buy_list: list[BuyListItem],
    names: frozenset[str],
    quantities: dict[str, int],
    allow_off_list: bool = False,
    scryfall_client: "ScryfallClient | None" = None,
    off_list_condition: Condition = Condition.MP,
) -> ForcedCards:
    """Check forced card names against the buy list (exact card_name, as find_best_cart keys on).

    Without allow_off_list, names not on the buy list are only reported in
    not_on_buylist — the caller should stop and tell the user. With allow_off_list,
    each one is resolved to Scryfall's spelling (front face for multi-face cards, the
    way the buy list stores them) and appended to the returned buy_list as a temporary
    row: any printing, any finish, off_list_condition or better, max price $0 so it contributes nothing to net
    value. If the corrected name is already on the buy list, that row is used instead.
    Names Scryfall can't match are reported in unresolved. The buy list file is never
    touched.
    """
    on_list = {i.card_name for i in buy_list}
    missing = sorted(n for n in names if n not in on_list)
    if not missing:
        return ForcedCards(list(buy_list), names, dict(quantities))
    if not allow_off_list:
        return ForcedCards(list(buy_list), names, dict(quantities), not_on_buylist=missing)

    out_list = list(buy_list)
    out_names = set(names) - set(missing)
    out_qty = {n: q for n, q in quantities.items() if n not in missing}
    unresolved: list[str] = []
    for name in missing:
        canonical = scryfall_client.resolve_canonical_name(name) if scryfall_client else None
        if not canonical:
            unresolved.append(name)
            continue
        canonical = canonical.split(" // ")[0]
        out_names.add(canonical)
        if name in quantities:
            out_qty[canonical] = quantities[name]
        if canonical in on_list:
            continue
        log.info("Forcing off-list card %r (requested as %r)", canonical, name)
        out_list.append(BuyListItem(
            card_name=canonical,
            target_quantity=quantities.get(name, 1),
            max_price_usd=0.0,
            min_condition=off_list_condition,
            tags=[OFF_LIST_TAG],
        ))
        on_list.add(canonical)
    return ForcedCards(out_list, frozenset(out_names), out_qty, unresolved=unresolved)

def _acceptable_conditions(min_condition: Condition) -> list[str]:
    """Return ManaPool condition IDs at or better than min_condition."""
    return [
        c.value for c in _CONDITIONS_BEST_FIRST
        if _CONDITION_RANK[c] >= _CONDITION_RANK[min_condition]
    ]


def build_request_items(
    match_results: list[MatchResult],
    over_budget_pct: float = 0.0,
    scryfall: "ScryfallBulk | None" = None,
    ignore_price_cap: bool = False,
) -> list[CartRequestItem]:
    """Convert match results into optimizer request items.

    Only MATCHED results are included. When scryfall is provided, listings from
    non-playable sets (memorabilia, funny, token) are excluded so the estimated
    price reflects a sanctioned printing. Items whose estimated price exceeds
    max_price × (1 + over_budget_pct/100) are excluded unless ignore_price_cap
    is set (forced cards).
    """
    items: list[CartRequestItem] = []
    for result in match_results:
        if result.status != MatchStatus.MATCHED or not result.listings or result.best_price is None:
            continue

        item = result.buy_list_item

        listings = result.listings
        if scryfall is not None:
            listings = [l for l in listings if scryfall.is_playable_set(l.set_code)]
        if not listings:
            log.debug("No playable-set listings for %r — skipping", item.card_name)
            continue

        best_listing = min(listings, key=lambda l: l.price_usd)
        best_price = best_listing.price_usd

        threshold = item.max_price_usd * (1.0 + over_budget_pct / 100.0)
        if best_price > threshold and not ignore_price_cap:
            log.debug(
                "Excluding %r: best playable-set price $%.2f exceeds threshold $%.2f",
                item.card_name, best_price, threshold,
            )
            continue

        items.append(CartRequestItem(
            buy_list_item=item,
            set_code=best_listing.set_code,
            estimated_price=best_price,
            estimated_margin=item.max_price_usd - best_price,
            condition_ids=_acceptable_conditions(item.min_condition),
            finish_ids=_FINISH_IDS[item.foil],
            seller_id=best_listing.seller_id,
            scryfall_id=best_listing.scryfall_id,
            is_token=best_listing.is_token,
        ))

    return items


def _resolve_card_ids(items: list[CartRequestItem], client: ManaPoolClient) -> list[CartRequestItem]:
    """Resolve each item's optimizer identifier via scryfall_id, batched in one call.

    Unpinned items get card_id (ManaPool's card-level id — any printing may fill them).
    Items whose buy list row is pinned by scryfall_id get set_code + collector_number
    instead, the only identifier that holds the optimizer to that exact printing (see
    ManaPoolClient.get_singles_by_scryfall_id). Callers may pre-supply card_id directly
    (e.g. arbitrage candidates already resolved elsewhere) to skip the lookup for those
    items. Items left with no identifier are dropped (logged as a warning) rather than
    sent unidentified, since one bad item 400s the whole request.
    """
    if not items:
        return items
    need_lookup = [
        x for x in items
        if x.scryfall_id and (not x.card_id or (x.buy_list_item.scryfall_id and not x.collector_number))
    ]
    if need_lookup:
        singles = client.get_singles_by_scryfall_id([x.scryfall_id for x in need_lookup])
        for item in need_lookup:
            entry = singles.get(item.scryfall_id, {})
            if not item.card_id:
                item.card_id = entry.get("card_id") or ""
            if item.buy_list_item.scryfall_id and entry.get("set_code") and entry.get("number"):
                item.set_code = str(entry["set_code"]).upper()
                item.collector_number = str(entry["number"])

    resolved: list[CartRequestItem] = []
    for item in items:
        if not (item.card_id or item.collector_number):
            log.warning(
                "No ManaPool card_id for %r (scryfall_id=%r) — skipping (optimizer requires an identifier per item)",
                item.buy_list_item.card_name, item.scryfall_id,
            )
            continue
        resolved.append(item)
    return resolved


def _select_within_budget(
    items: list[CartRequestItem],
    budget_usd: float,
) -> list[CartRequestItem]:
    """Greedily select the best items that fit within budget_usd (estimated prices).

    Items are sorted by relative margin rate (margin / price × qty) descending so
    the best-deal-per-dollar items are prioritised over high-price low-percentage
    discounts. Shipping and fees are excluded — the caller is responsible for headroom.
    """
    sorted_items = sorted(
        items,
        key=lambda x: (x.estimated_margin / x.estimated_price) * x.buy_list_item.target_quantity,
        reverse=True,
    )
    selected: list[CartRequestItem] = []
    running_total = 0.0
    for item in sorted_items:
        item_cost = item.estimated_price * item.buy_list_item.target_quantity
        if running_total + item_cost <= budget_usd:
            selected.append(item)
            running_total += item_cost
    return selected


def _is_better(
    new: CartResult,
    current_best: CartResult | None,
    max_cart_usd: float | None,
) -> bool:
    """True if new should replace current_best as the best cart seen so far."""
    if current_best is None:
        return True
    if max_cart_usd is None:
        return new.net_value_usd > current_best.net_value_usd

    new_ok = new.total_usd <= max_cart_usd
    best_ok = current_best.total_usd <= max_cart_usd

    if new_ok and best_ok:
        return new.net_value_usd > current_best.net_value_usd
    if new_ok and not best_ok:
        return True   # new is within budget; current isn't
    if not new_ok and best_ok:
        return False  # current is within budget; new isn't
    return new.total_usd < current_best.total_usd  # both over budget: prefer cheaper


def split_forced_value(cart: CartResult, forced_names: frozenset[str]) -> tuple[float, float]:
    """Return (forced_cost_usd, optional_net_value_usd) for a cart with forced cards.

    forced_cost_usd is the forced cards' estimated cost (pre-fetch price × qty; the
    optimizer's totals aren't broken down per card). optional_net_value_usd is net value
    with the forced cards' value and estimated cost taken out — i.e. what the cards the
    optimizer chose are worth on their own. Shipping and fees stay on the optional side,
    so it is a conservative figure.
    """
    forced = [x for x in cart.items if x.buy_list_item.card_name in forced_names]
    forced_cost = sum(x.estimated_price * x.buy_list_item.target_quantity for x in forced)
    forced_value = sum(x.buy_list_item.max_price_usd * x.buy_list_item.target_quantity for x in forced)
    return forced_cost, cart.net_value_usd - (forced_value - forced_cost)


def _build_optimizer_payload(items: list[CartRequestItem]) -> list[dict]:
    payload = []
    for item in items:
        entry: dict = {
            "type": "mtg_single",
            "name": item.buy_list_item.card_name,
            # ManaPool indexes tokens with is_token=true; a mismatch 409s. Only rows
            # pinned to a token's scryfall_id ever get one (see matcher.match).
            "is_token": item.is_token,
            "include_non_sanctioned_legal": False,  # excludes WC04, CE, etc.
            "language_ids": ["EN"],
            "condition_ids": item.condition_ids,
            "finish_ids": item.finish_ids,
            "quantity_requested": item.buy_list_item.target_quantity,
        }
        # Every item needs an identifier (see _resolve_card_ids). A row pinned by
        # scryfall_id sends set_code + collector_number, which holds the optimizer to that
        # exact printing; card_id alone lets it substitute any printing of the card.
        if item.collector_number:
            entry["set_code"] = item.set_code
            entry["collector_number"] = item.collector_number
        else:
            if item.card_id:
                entry["card_id"] = item.card_id
            # Only constrain set_code when the user explicitly specified allowed_sets,
            # so the optimizer can still find the cheapest printing across all sanctioned sets.
            if item.buy_list_item.allowed_sets:
                entry["set_code"] = item.set_code
        payload.append(entry)
    return payload


def _score(items: list[CartRequestItem], raw: dict) -> CartResult:
    totals = raw.get("totals", {})
    subtotal = totals.get("subtotal_cents", 0) / 100.0
    shipping = totals.get("shipping_cents", 0) / 100.0
    fees = totals.get("buyer_fee_cents", 0) / 100.0
    total = totals.get("total_cents", 0) / 100.0

    value_budget = sum(
        x.buy_list_item.max_price_usd * x.buy_list_item.target_quantity
        for x in items
    )

    return CartResult(
        items=items,
        raw_cart=raw.get("cart", []),
        subtotal_usd=subtotal,
        shipping_usd=shipping,
        fees_usd=fees,
        total_usd=total,
        value_budget_usd=value_budget,
        net_value_usd=value_budget - total,
        seller_count=int(totals.get("seller_count") or 0),
    )


def _run_single(
    items: list[CartRequestItem],
    client: ManaPoolClient,
    model: str,
    destination: str,
    exclude_universes_beyond: bool = False,
    exclude_preorder: bool = False,
) -> CartResult:
    payload = _build_optimizer_payload(items)
    raw = client.run_optimizer(
        payload,
        model=model,
        destination_country=destination,
        exclude_universes_beyond=exclude_universes_beyond,
        exclude_preorder=exclude_preorder,
    )
    return _score(items, raw)


# ---------------------------------------------------------------------------
# Call-budgeted search
# ---------------------------------------------------------------------------

# ManaPool allows 30 optimizer calls per hour and 3 per minute (RateLimit-Policy,
# 2026-11-30). A run spends at most this many and stops sooner if ManaPool reports the
# hourly quota is gone or the search runs out of things to try. ManaPoolClient sleeps
# through the per-minute window itself.
OPTIMIZER_CALLS_PER_RUN = 30

# Roughly how many of a batch of additions are assumed to bring a new seller (and its
# shipping) when sizing the batch against the cap's headroom. A guess; the validation
# call gives the real total and pruning fixes any overshoot.
_NEW_SELLER_SHARE = 0.5

_INVENTORY_LOOKUP_BATCH = 50


def _norm_name(name: str) -> str:
    """Card name key for matching cart lines to request items (front face, accents
    and case folded)."""
    return _normalize_name(name.split("//")[0])


def _attach_actual_costs(result: CartResult, client: ManaPoolClient) -> None:
    """Fill result.item_costs with what each item's cart lines actually cost.

    The optimizer returns only inventory_id + quantity per line; GET /inventory/listings
    turns those into price and card (but not seller). That endpoint isn't under the
    optimizer's rate limit. Lines are attributed to request items by pinned scryfall_id,
    else by card name. On any failure item_costs stays empty and callers fall back to the
    pre-fetched estimates.
    """
    lines = [l for l in result.raw_cart if l.get("inventory_id")]
    if not lines:
        return
    ids = [l["inventory_id"] for l in lines]
    details: dict[str, dict] = {}
    try:
        for i in range(0, len(ids), _INVENTORY_LOOKUP_BATCH):
            for d in client.get_inventory_details(ids[i:i + _INVENTORY_LOOKUP_BATCH]):
                if d.get("id"):
                    details[d["id"]] = d
    except Exception as e:  # noqa: BLE001 — pricing detail is an optimization, never fatal
        log.info("Couldn't look up cart line prices (%s) — using pre-fetched estimates", e)
        return

    by_sid: dict[str, list[CartRequestItem]] = {}
    by_name: dict[str, list[CartRequestItem]] = {}
    for item in result.items:
        if item.buy_list_item.scryfall_id:
            by_sid.setdefault(item.buy_list_item.scryfall_id, []).append(item)
        by_name.setdefault(_norm_name(item.buy_list_item.card_name), []).append(item)
    remaining = {id(x): x.buy_list_item.target_quantity for x in result.items}

    costs: dict[int, float] = {}
    unattributed = 0
    for line in lines:
        d = details.get(line["inventory_id"])
        single = ((d or {}).get("product") or {}).get("single") or {}
        candidates = (
            by_sid.get(single.get("scryfall_id") or "")
            or by_name.get(_norm_name(single.get("name") or ""))
        )
        if d is None or not candidates:
            unattributed += 1
            continue
        qty = int(line.get("quantity_selected") or 1)
        item = next((x for x in candidates if remaining[id(x)] > 0), candidates[0])
        remaining[id(item)] -= qty
        costs[id(item)] = costs.get(id(item), 0.0) + (d.get("price_cents") or 0) / 100.0 * qty
    if unattributed:
        log.debug("%d cart line(s) couldn't be matched to a buy list item", unattributed)
    result.item_costs = costs


def format_mass_entry(items: list[dict]) -> str:
    """A plain 'quantity name' list, one card per line (e.g. "4 Lightning Bolt"): the
    format ManaPool's Mass Entry box accepts, so a cart can be pasted straight in.

    items are dicts with quantity, card_name, set_code and, for a buy list row pinned to
    one printing, collector_number; those lines append ManaPool's "[SET] NUM" pin
    (e.g. "4 Lightning Bolt [2X2] 133") so Mass Entry lands on that exact printing.
    """
    lines = []
    for x in items:
        line = f"{x['quantity']} {x['card_name']}"
        if x.get("collector_number"):
            line += f" [{x['set_code']}] {x['collector_number']}"
        lines.append(line)
    return "\n".join(lines)


def attach_pinned_printings(items_data: list[dict], cart_items: list, scryfall_client) -> None:
    """Add `collector_number` to each items_data dict whose buy list row is pinned to one
    scryfall_id printing. `set_code` is already that printing's set (matcher stage 1 only
    returns listings with the pinned id), so only the number needs a live Scryfall lookup
    (the oracle bulk file has one canonical printing per card, maybe not the pinned one).

    Best-effort: a failed lookup leaves that line unpinned rather than failing the cart.
    """
    for data, x in zip(items_data, cart_items):
        sid = x.buy_list_item.scryfall_id
        if not sid:
            continue
        try:
            number = scryfall_client.get_card_metadata(sid).get("collector_number")
        except Exception as e:  # noqa: BLE001
            log.warning("Could not resolve collector number for pinned printing %s: %s", sid, e)
            continue
        if number:
            data["collector_number"] = str(number)


def _fee_rate(result: CartResult) -> float:
    return result.fees_usd / result.subtotal_usd if result.subtotal_usd > 0 else 0.0


def _shipping_per_seller(result: CartResult) -> float:
    """Average shipping per seller package: roughly what one more seller costs."""
    sellers = result.seller_count or len(result.raw_cart) or 1
    return result.shipping_usd / sellers


def _item_cost(item: CartRequestItem, result: CartResult) -> float:
    return result.item_costs.get(id(item), item.estimated_price * item.buy_list_item.target_quantity)


def _item_net(item: CartRequestItem, result: CartResult) -> float:
    """Item's value minus its card cost and fee share (no shipping) in this cart."""
    value = item.buy_list_item.max_price_usd * item.buy_list_item.target_quantity
    return value - _item_cost(item, result) * (1.0 + _fee_rate(result))


def _within_cap(result: CartResult, max_cart_usd: float | None) -> bool:
    return max_cart_usd is None or result.total_usd <= max_cart_usd


class _Search:
    """Runs optimizer calls against the per-run call budget."""

    def __init__(self, client: ManaPoolClient, run_kwargs: dict, max_calls: int) -> None:
        self.client = client
        self.run_kwargs = run_kwargs
        self.max_calls = max_calls
        self.calls = 0
        self.quota_exhausted = False

    def can_call(self) -> bool:
        return not self.quota_exhausted and self.calls < self.max_calls

    def run(self, items: list[CartRequestItem], *, raise_errors: bool = False) -> CartResult | None:
        """One optimizer call, scored and priced. Returns None when the call fails (a
        rejected trial) or the budget is spent; raise_errors re-raises instead (baseline)."""
        if not self.can_call():
            return None
        self.calls += 1
        try:
            result = _run_single(items, self.client, **self.run_kwargs)
        except ManaPoolQuotaExhausted as e:
            self.calls -= 1  # nothing was spent
            self.quota_exhausted = True
            log.info("%s — stopping with the best cart so far", e)
            if raise_errors:
                raise
            return None
        except ManaPoolAPIError as e:
            if raise_errors:
                raise
            log.info("Optimizer trial failed (%s) — treated as rejected", e)
            return None
        _attach_actual_costs(result, self.client)
        result.optimizer_calls = self.calls
        return result


def _removal_rungs(
    current: CartResult, forced_names: frozenset[str], locked: set[int],
) -> list[list[CartRequestItem]]:
    """Batches to try removing, most aggressive first.

    Losers cost more than they're worth even before shipping. Marginal items are worth
    less than one seller's average shipping, so they only pay off when they share a
    seller with other cards; we can't see sellers, so the validation call decides.
    """
    ship = _shipping_per_seller(current)
    optional = [
        x for x in current.items
        if x.buy_list_item.card_name not in forced_names and id(x) not in locked
    ]
    losers = [x for x in optional if _item_net(x, current) < 0]
    marginal = sorted(
        (x for x in optional if 0 <= _item_net(x, current) < ship),
        key=lambda x: _item_net(x, current),
    )
    out: list[list[CartRequestItem]] = []
    for rung in (losers + marginal, losers, marginal[: len(marginal) // 2]):
        if rung and not any({id(x) for x in rung} == {id(x) for x in r} for r in out):
            out.append(rung)
    return out


def _trim_plan(
    current: CartResult, forced_names: frozenset[str], max_cart_usd: float, aggressiveness: float,
) -> list[CartRequestItem]:
    """Worst value-per-dollar items whose removal should bring the cart under the cap."""
    fee = _fee_rate(current)
    excess = (current.total_usd - max_cart_usd) * aggressiveness
    optional = sorted(
        (x for x in current.items if x.buy_list_item.card_name not in forced_names),
        key=lambda x: _item_net(x, current) / max(_item_cost(x, current), 0.01),
    )
    plan: list[CartRequestItem] = []
    freed = 0.0
    for x in optional:
        if freed >= excess:
            break
        plan.append(x)
        freed += _item_cost(x, current) * (1.0 + fee)
    return plan


def _pick_additions(
    pool: list[CartRequestItem],
    current: CartResult,
    max_cart_usd: float | None,
    rejected: set[str],
    limit: int | None,
    extra_headroom: float = 0.0,
    exclude: frozenset[str] = frozenset(),
    min_net: float = 0.0,
    min_net_exempt: frozenset[str] = frozenset(),
) -> list[CartRequestItem]:
    """Best value-per-dollar pool items that should fit the cap's headroom together
    (plus extra_headroom, e.g. what a swap frees up). Items estimated to net less than
    min_net are skipped unless named in min_net_exempt."""
    fee = _fee_rate(current)
    new_seller_cost = _shipping_per_seller(current) * _NEW_SELLER_SHARE
    in_cart = {x.buy_list_item.card_name for x in current.items}

    def net(x: CartRequestItem) -> float:
        return (x.buy_list_item.max_price_usd - x.estimated_price * (1.0 + fee)) * x.buy_list_item.target_quantity

    candidates = sorted(
        (x for x in pool
         if x.buy_list_item.card_name not in in_cart
         and x.buy_list_item.card_name not in rejected
         and x.buy_list_item.card_name not in exclude
         and x.estimated_price > 0 and net(x) > 0
         and (net(x) >= min_net or x.buy_list_item.card_name in min_net_exempt)),
        key=lambda x: net(x) / (x.estimated_price * x.buy_list_item.target_quantity),
        reverse=True,
    )
    headroom = (max_cart_usd - current.total_usd + extra_headroom) if max_cart_usd is not None else float("inf")
    picks: list[CartRequestItem] = []
    seen: set[str] = set()
    spend = 0.0
    for x in candidates:
        if limit is not None and len(picks) >= limit:
            break
        if x.buy_list_item.card_name in seen:
            continue
        cost = x.estimated_price * x.buy_list_item.target_quantity * (1.0 + fee) + new_seller_cost
        if spend + cost > headroom:
            continue
        picks.append(x)
        seen.add(x.buy_list_item.card_name)
        spend += cost
    return picks


def _pool_unit_rate(x: CartRequestItem, fee: float) -> float:
    """Estimated net value per dollar of a pool item."""
    cost = x.estimated_price * x.buy_list_item.target_quantity
    return (x.buy_list_item.max_price_usd * x.buy_list_item.target_quantity - cost * (1.0 + fee)) / cost


def _swap_plan(
    current: CartResult,
    pool: list[CartRequestItem],
    forced_names: frozenset[str],
    keep: set[int],
    rejected: set[str],
    max_cart_usd: float,
    size: int,
) -> tuple[list[CartRequestItem], list[CartRequestItem]]:
    """At the cap: swap up to `size` of the cart's worst value-per-dollar cards for pool
    cards that should earn more with the money freed. Returns (out, in), or two empty
    lists when no swap looks worthwhile on estimates."""
    fee = _fee_rate(current)
    in_cart = {x.buy_list_item.card_name for x in current.items}
    best_pool_rate = max(
        (_pool_unit_rate(x, fee) for x in pool
         if x.buy_list_item.card_name not in in_cart and x.buy_list_item.card_name not in rejected
         and x.estimated_price > 0),
        default=0.0,
    )
    weakest = sorted(
        (x for x in current.items
         if x.buy_list_item.card_name not in forced_names and id(x) not in keep),
        key=lambda x: _item_net(x, current) / max(_item_cost(x, current), 0.01),
    )
    out = [x for x in weakest[:size]
           if _item_net(x, current) / max(_item_cost(x, current), 0.01) < best_pool_rate]
    if not out:
        return [], []
    freed = sum(_item_cost(x, current) * (1.0 + fee) for x in out)
    incoming = _pick_additions(
        pool, current, max_cart_usd, rejected, None,
        extra_headroom=freed, exclude=frozenset(x.buy_list_item.card_name for x in out),
    )
    gain = sum(
        (x.buy_list_item.max_price_usd - x.estimated_price * (1.0 + fee)) * x.buy_list_item.target_quantity
        for x in incoming
    )
    if gain <= sum(_item_net(x, current) for x in out):
        return [], []
    return out, incoming


_INITIAL_SWAP_SIZE = 4
# Stop after this many calls in a row without a better cart: by then the remaining ideas
# are long shots, and each call costs minutes plus a share of the hourly quota.
_MAX_STALE_CALLS = 6


def _search(
    search: _Search,
    baseline: CartResult,
    pool: list[CartRequestItem],
    forced_names: frozenset[str],
    max_cart_usd: float | None,
) -> CartResult:
    """Improve the baseline until the call budget runs out or nothing is left to try.

    Each round is one of, in priority order:
      1. Over the cap: drop the worst value-per-dollar items in one batch.
      2. Prune: drop losers and marginal items in one batch (falling back to smaller
         batches), judged on each line's real price from the last call.
      3. Expand: add as many of the best pool items as fit the cap's headroom, in one
         call. A card that lands with a seller already in the cart adds no shipping, so
         free riders come out ahead here without knowing sellers in advance. If the
         batch doesn't pay off, its clearly good cards get one retry on their own and
         later batches shrink.
      4. Swap (at the cap, once nothing more fits): trade the cart's worst value-per-
         dollar cards for pool cards that should earn more with the freed money, in
         one call; failed swaps shrink until single cards are locked in.
    Every accepted call improves net value (or, over the cap, cuts the total), and every
    rejected one locks or rejects items or shrinks the batch, so the loop converges. Once
    a batch add fails, only cards that can pay for a seller of their own are tried
    (cheaper ones win only as free riders, and trying them one by one is a lottery over
    the whole pool), and the search stops after _MAX_STALE_CALLS calls in a row without
    an improvement.
    """
    current = baseline
    best = baseline
    locked: set[int] = set()     # removal tried and rejected
    rejected: set[str] = set()   # names that didn't pay off, or were pruned for good
    pruned_once: set[str] = set()
    pool = list(pool)
    add_limit: int | None = None
    swap_size = _INITIAL_SWAP_SIZE
    swap_kept: set[int] = set()  # swapping these out alone didn't pay
    trim_aggressiveness = 1.0
    add_min_net = 0.0            # raised to a seller's shipping once a batch add fails
    last_gain_call = search.calls

    def adopt(result: CartResult) -> None:
        nonlocal current, best, last_gain_call
        current = result
        last_gain_call = search.calls
        if _is_better(result, best, max_cart_usd):
            best = result

    def rejected_trial(what: str, trial: CartResult | None) -> None:
        if trial is None:
            log.info("%s: call failed — rejected", what)
        else:
            log.info("%s: net $%+.2f vs $%+.2f, total $%.2f — rejected",
                     what, trial.net_value_usd, current.net_value_usd, trial.total_usd)

    stalled = False
    while search.can_call():
        if search.calls - last_gain_call >= _MAX_STALE_CALLS:
            stalled = True
            break
        if not _within_cap(current, max_cart_usd):
            plan = _trim_plan(current, forced_names, max_cart_usd, trim_aggressiveness)
            if not plan or len(plan) >= len(current.items):
                log.warning("Cart is $%.2f, over the $%.2f cap, with nothing left to drop",
                            current.total_usd, max_cart_usd)
                break
            remove = {id(x) for x in plan}
            trial = search.run([x for x in current.items if id(x) not in remove])
            if trial is not None and _is_better(trial, current, max_cart_usd):
                log.info("Over cap: dropped %d item(s) — total $%.2f → $%.2f",
                         len(plan), current.total_usd, trial.total_usd)
                rejected.update(x.buy_list_item.card_name for x in plan)
                adopt(trial)
                trim_aggressiveness = 1.0
            else:
                rejected_trial(f"Over cap: dropping {len(plan)} item(s)", trial)
                trim_aggressiveness *= 2
            continue

        rungs = _removal_rungs(current, forced_names, locked)
        if rungs:
            for rung in rungs:
                if not search.can_call():
                    break
                remove = {id(x) for x in rung}
                kept = [x for x in current.items if id(x) not in remove]
                if not kept:
                    continue
                trial = search.run(kept)
                if trial is not None and _within_cap(trial, max_cart_usd) \
                        and trial.net_value_usd >= current.net_value_usd:
                    log.info("Pruned %d item(s) — net $%+.2f → $%+.2f",
                             len(rung), current.net_value_usd, trial.net_value_usd)
                    # Losers are out for good. A marginal card may have been riding
                    # free with a seller still in the cart, so it goes back in the pool
                    # once, to be re-added on its own merits.
                    for x in rung:
                        name = x.buy_list_item.card_name
                        if _item_net(x, current) < 0 or name in pruned_once:
                            rejected.add(name)
                        else:
                            pruned_once.add(name)
                            pool.append(x)
                    adopt(trial)
                    break
                rejected_trial(f"Pruning {len(rung)} item(s)", trial)
            else:
                # No rung paid off: these items stay.
                for rung in rungs:
                    locked.update(id(x) for x in rung)
            continue

        additions = _pick_additions(
            pool, current, max_cart_usd, rejected, add_limit,
            min_net=add_min_net, min_net_exempt=frozenset(pruned_once),
        )
        if not additions:
            # Nothing more fits. With calls left, trade the weakest cards for better ones.
            if max_cart_usd is None or swap_size < 1:
                break
            out, incoming = _swap_plan(current, pool, forced_names, swap_kept, rejected, max_cart_usd, swap_size)
            if not out or not incoming:
                break
            out_ids = {id(x) for x in out}
            trial = search.run([x for x in current.items if id(x) not in out_ids] + incoming)
            if trial is not None and _within_cap(trial, max_cart_usd)                     and trial.net_value_usd > current.net_value_usd:
                log.info("Swapped %d item(s) for %d — net $%+.2f → $%+.2f",
                         len(out), len(incoming), current.net_value_usd, trial.net_value_usd)
                rejected.update(x.buy_list_item.card_name for x in out)
                adopt(trial)
            else:
                rejected_trial(f"Swapping {len(out)} item(s) for {len(incoming)}", trial)
                if trial is not None and trial.item_costs:
                    rejected.update(x.buy_list_item.card_name for x in incoming if _item_net(x, trial) < 0)
                if len(out) == 1:
                    swap_kept.add(id(out[0]))
                swap_size = max(1, len(out) // 2) if len(out) > 1 else swap_size
            continue
        trial = search.run(current.items + additions)
        if trial is not None and _within_cap(trial, max_cart_usd) \
                and trial.net_value_usd > current.net_value_usd:
            log.info("Added %d item(s) — net $%+.2f → $%+.2f",
                     len(additions), current.net_value_usd, trial.net_value_usd)
            if len(additions) == 1:
                locked.add(id(additions[0]))  # this call already showed it pays its way
            adopt(trial)
            continue

        rejected_trial(f"Adding {len(additions)} item(s)", trial)
        # The batch didn't pay off as a whole. Cards that beat a whole seller's shipping
        # on their own get one retry without the rest; cards that lost money are out.
        keep: list[CartRequestItem] = []
        if trial is not None:
            ship = _shipping_per_seller(trial)
            keep = [x for x in additions if _item_net(x, trial) >= ship]
            if trial.item_costs:
                rejected.update(x.buy_list_item.card_name for x in additions if _item_net(x, trial) < 0)
        if keep and len(keep) < len(additions) and search.can_call():
            retry = search.run(current.items + keep)
            if retry is not None and _within_cap(retry, max_cart_usd) \
                    and retry.net_value_usd > current.net_value_usd:
                log.info("Added %d of %d item(s) — net $%+.2f → $%+.2f",
                         len(keep), len(additions), current.net_value_usd, retry.net_value_usd)
                keep_ids = {id(x) for x in keep}
                rejected.update(x.buy_list_item.card_name for x in additions if id(x) not in keep_ids)
                adopt(retry)
                continue
            rejected_trial(f"Adding {len(keep)} of those item(s)", retry)
        if len(additions) == 1:
            rejected.add(additions[0].buy_list_item.card_name)
        add_limit = max(1, len(additions) // 2)
        # From now on, only cards that can cover a new seller's shipping by themselves
        # (or that were pruned from this cart and may ride free with a seller still in it).
        add_min_net = max(add_min_net, _shipping_per_seller(current))

    log.info(
        "Optimizer search done: %d call(s)%s; best net $%+.2f, total $%.2f",
        search.calls,
        " (ManaPool quota used up)" if search.quota_exhausted
        else f" (stopped after {_MAX_STALE_CALLS} calls without an improvement)" if stalled else "",
        best.net_value_usd, best.total_usd,
    )
    best.optimizer_calls = search.calls
    return best


def find_best_cart(
    match_results: list[MatchResult],
    client: ManaPoolClient,
    over_budget_pct: float = 0.0,
    max_cart_usd: float | None = None,
    optimizer_model: str = "lowest_price",
    destination_country: str = "US",
    preselected: list[CartRequestItem] | None = None,
    scryfall: "ScryfallBulk | None" = None,
    exclude_preorder: bool = False,
    target_cart_usd: float | None = None,
    expansion_pool: list[CartRequestItem] | None = None,
    forced_card_names: frozenset[str] | None = None,
    forced_quantities: dict[str, int] | None = None,
    max_calls: int = OPTIMIZER_CALLS_PER_RUN,
) -> CartResult | None:
    """Find the cart configuration that maximizes net value.

    When max_cart_usd is set, the result's total (including shipping and fees)
    will not exceed that limit if at all possible.

    Args:
        target_cart_usd:   Initial build budget. Cards are pre-selected to fit within
                           this amount, leaving headroom for shipping and expansion.
                           Defaults to max_cart_usd × 0.80 when None.
        expansion_pool:    Additional CartRequestItems the search may add (e.g.
                           arbitrage riders), alongside buy list items that didn't fit
                           the build budget.
        forced_card_names: Card names that must always be in the cart. Forced items
                           bypass the build-budget selection and are never removed.
                           Their cost still counts toward max_cart_usd.
        forced_quantities: Per-card quantity overrides for forced cards (see
                           parse_forced_cards); replaces the buy list row's
                           target_quantity for this run only.
        max_calls:         Optimizer calls this run may spend (default: ManaPool's
                           hourly quota). The run also stops when ManaPool says the
                           quota is used up, keeping the best cart found.

    Pass preselected to bypass build_request_items and _select_within_budget
    (e.g. when the caller has already done greedy budget packing for arbitrage).

    Raises ManaPoolQuotaExhausted if not even the baseline call can be made.
    """
    forced_names: frozenset[str] = frozenset(forced_card_names or ())

    if forced_names:
        on_buylist = {r.buy_list_item.card_name for r in match_results}
        for name in sorted(forced_names - on_buylist):
            log.warning("Forced card %r is not on the buy list — ignoring", name)
    if forced_quantities:
        # Copy rather than mutate: the override only applies to this optimize run.
        match_results = [
            dataclasses.replace(
                r,
                buy_list_item=dataclasses.replace(
                    r.buy_list_item,
                    target_quantity=forced_quantities[r.buy_list_item.card_name],
                ),
            )
            if r.buy_list_item.card_name in forced_quantities and r.buy_list_item.card_name in forced_names
            else r
            for r in match_results
        ]

    if preselected is not None:
        eligible = list(preselected)
        pool: list[CartRequestItem] = list(expansion_pool or [])
    else:
        # build_request_items drops every item whose cheapest listing is over max_price
        # (× over_budget_pct): it can't add value whatever the shipping.
        all_eligible = build_request_items(match_results, over_budget_pct, scryfall=scryfall)

        # Forced items bypass the price filter.
        if forced_names:
            forced_results = [r for r in match_results if r.buy_list_item.card_name in forced_names]
            if forced_results:
                already_forced = {x.buy_list_item.card_name for x in all_eligible if x.buy_list_item.card_name in forced_names}
                extra_forced = build_request_items(forced_results, scryfall=scryfall, ignore_price_cap=True)
                all_eligible = all_eligible + [x for x in extra_forced if x.buy_list_item.card_name not in already_forced]

        if not all_eligible:
            log.warning("No eligible items for cart optimization")
            return None

        forced_eligible = [x for x in all_eligible if x.buy_list_item.card_name in forced_names]
        optional_eligible = [x for x in all_eligible if x.buy_list_item.card_name not in forced_names]

        build_budget = (
            target_cart_usd if target_cart_usd is not None
            else (max_cart_usd * 0.80 if max_cart_usd is not None else None)
        )

        if build_budget is not None:
            # Deduct forced items' estimated cost so they don't crowd out optional items.
            forced_cost = sum(
                x.estimated_price * x.buy_list_item.target_quantity for x in forced_eligible
            )
            selected_optional = _select_within_budget(optional_eligible, max(0.0, build_budget - forced_cost))
            eligible = selected_optional + forced_eligible
            if not eligible:
                log.warning(
                    "No items fit within the $%.2f build budget at estimated prices", build_budget
                )
                return None
            selected_names = {x.buy_list_item.card_name for x in eligible}
            overflow = [x for x in optional_eligible if x.buy_list_item.card_name not in selected_names]
        else:
            eligible = all_eligible
            overflow = []
        pool = overflow + list(expansion_pool or [])

    eligible = _resolve_card_ids(eligible, client)
    if not eligible:
        log.warning("No eligible items have a resolvable ManaPool card_id")
        return None
    pool = _resolve_card_ids(pool, client)

    log.info("Starting cart optimization: %d eligible item(s), %d in the expansion pool, "
             "up to %d optimizer call(s)", len(eligible), len(pool), max_calls)

    search = _Search(
        client,
        dict(
            model=optimizer_model,
            destination=destination_country,
            exclude_universes_beyond=any(r.buy_list_item.exclude_ub for r in match_results),
            exclude_preorder=exclude_preorder,
        ),
        max_calls,
    )

    # Baseline with 409 retry: some items may not exist in the optimizer index
    # (name mismatches, non-sanctioned-set printings, token DFCs, etc.).
    current = eligible
    baseline: CartResult | None = None
    while search.can_call():
        try:
            baseline = search.run(current, raise_errors=True)
            break
        except ManaPool409Error as e:
            if not e.unresolvable_names:
                raise
            name_set = set(e.unresolvable_names)
            for name in e.unresolvable_names:
                log.warning("Skipping %r — not found in optimizer index (409)", name)
            current = [x for x in current if x.buy_list_item.card_name not in name_set]
            if not current:
                log.warning("No items remain after removing unresolvable items")
                return None
    if baseline is None:
        log.warning("Could not establish a baseline cart within the call budget")
        return None

    log.info(
        "Baseline: %d items, budget $%.2f, cart $%.2f "
        "(sub $%.2f + ship $%.2f + fees $%.2f, %d seller(s)), net $%+.2f",
        len(current), baseline.value_budget_usd, baseline.total_usd,
        baseline.subtotal_usd, baseline.shipping_usd, baseline.fees_usd,
        baseline.seller_count, baseline.net_value_usd,
    )
    return _search(search, baseline, pool, forced_names, max_cart_usd)
