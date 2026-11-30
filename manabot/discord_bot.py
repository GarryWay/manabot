"""Discord slash-command bot for manabot.

Commands
--------
/run              Fetch prices and show good buys from the buy list
/optimize         Run the ManaPool optimizer and show the best cart
/arbitrage        Find listings trading below market value
/add-card         Add a single card to the buy list (tagged with your username + Discord ID)
/add-cards        Add multiple cards at once via a multi-line form popup (one per line: name;qty;price)
                  Both accept an optional exact Scryfall id, or a set code + collector number, to pin
                  one specific printing instead of a bare set code (which doesn't guarantee a specific
                  card — e.g. multiple printings/collector numbers within one set). Set + collector
                  number is what's printed on the card itself, so it's the more user-accessible of the
                  two; a scryfall_id is still accepted directly for anyone who already has one.
/buylist          Display the current buy list, with optional tag filter (e.g. user:Garrett)
/mark-purchased   Remove purchased cards; pings the Discord user who added each card
/remove-card      Remove a buy list entry you added (force=True to remove any entry)
/edit-card        Edit quantity, price, condition, or set restriction on your entry
/check-inventory  Check if buy list cards are already in ManaPool inventory (force_remove=True to delist + decrement buy list)

Parameters of note:
  /optimize margin_pct     — require cards to be X% below max price (replaces over_budget_pct)
  /optimize target_cart_usd — initial budget before free-rider expansion
  /optimize|/arbitrage max_iterations — override removal trial count for large carts

Install deps:  pip install ".[full]"
Start the bot: python -m manabot bot
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord
from discord import app_commands

from manabot.api.scryfall_bulk import load_token_scryfall_ids
from manabot.config import Config
from manabot.models import BuyListItem, Condition, Finish

log = logging.getLogger(__name__)

_VALID_CONDITIONS = [c.value for c in Condition]
_VALID_FINISHES = [f.value for f in Finish]

# Deliberately Scryfall's id, not ManaPool's card_id or mtgjson_id: those are only
# obtainable by calling ManaPool's authenticated API, so a Discord user has no way
# to look one up themselves. A Scryfall id IS user-searchable — it's the "id" field
# on any Scryfall card page/API response — and it already round-trips end-to-end
# (BuyListItem.scryfall_id, the CSV column, and matcher stage 1); this just wires it
# into the bot commands. Same UUID-detection pattern as cli.py's `history --card`.
_SCRYFALL_ID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def _parse_scryfall_id(raw: str) -> str:
    """Validate and normalize a user-supplied Scryfall id. Raises ValueError if malformed."""
    value = raw.strip().lower()
    if not _SCRYFALL_ID_RE.match(value):
        raise ValueError(
            f"{raw!r} doesn't look like a Scryfall id (expected a UUID, e.g. "
            "bd8fa327-dd41-4737-8f19-2cf5eb1f7cdd — find it via a card's Scryfall API entry)"
        )
    return value


def _resolve_printing_id(scryfall_client, set_code: str, collector_number: str) -> str:
    """Resolve a (set_code, collector_number) pair — printed right on the card, so
    more user-accessible than a scryfall_id — to its exact Scryfall id via
    ScryfallClient.lookup_by_set_number(). Raises ValueError if either field is
    missing or Scryfall has no matching card.
    """
    set_code = set_code.strip()
    collector_number = collector_number.strip()
    if not set_code or not collector_number:
        raise ValueError("collector_number needs set_code too (and vice versa) to pin an exact printing")
    found = scryfall_client.lookup_by_set_number(set_code, collector_number)
    if not found:
        raise ValueError(f"No Scryfall card found for set {set_code.upper()} number {collector_number!r}")
    return found

_SCRYFALL_REFRESH_INTERVAL = 7 * 24 * 3600  # weekly


async def _scryfall_refresh_loop(oracle_path: Path) -> None:
    """Download oracle data immediately, then refresh weekly."""
    from manabot.api.scryfall_bulk import download_oracle_cards
    while True:
        try:
            downloaded = await asyncio.to_thread(download_oracle_cards, oracle_path)
            log.info("Scryfall oracle: %s", "updated" if downloaded else "already current")
        except Exception as exc:
            log.warning("Scryfall oracle refresh failed: %s", exc)
        await asyncio.sleep(_SCRYFALL_REFRESH_INTERVAL)


# ── Last-cart persistence ────────────────────────────────────────────────────

def _last_cart_path(config: Config) -> Path:
    return config.db_path.parent / "last_cart.json"


def _save_last_cart(config: Config, items: list[dict], command: str) -> None:
    path = _last_cart_path(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"timestamp": datetime.now(timezone.utc).isoformat(), "command": command, "items": items}, indent=2),
        encoding="utf-8",
    )


def _load_last_cart(config: Config) -> list[dict] | None:
    path = _last_cart_path(config)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("items")
    except Exception:
        return None


# ── Discord message helpers ──────────────────────────────────────────────────

def _send_as_file_or_text(text: str, filename: str) -> tuple[str | None, discord.File | None]:
    """Return (content, file) — use a file attachment when text exceeds Discord's limit."""
    if len(text) <= 1950:
        return f"```\n{text}\n```", None
    return None, discord.File(io.BytesIO(text.encode()), filename=filename)


def _mass_entry_kwargs(items: list[dict]) -> dict:
    """Build followup.send kwargs for a plain 'quantity name' list, one card per line
    (e.g. "4 Lightning Bolt") — the exact format ManaPool's own Mass Entry box accepts,
    so the cart can be pasted straight in rather than retyped from the detailed
    cost/set/margin breakdown. Deliberately omits price/margin: those are useful for
    reviewing the decision here, but ManaPool's own Mass Entry only wants quantity +
    name (+ an optional printing pin — see below).

    When an item carries a `collector_number` (i.e. its buy list entry was pinned to
    one exact scryfall_id printing, not just a card name — see /add-card's
    scryfall_id / set_code+collector_number pinning), the line also appends
    ManaPool's own "[SET] NUM" printing-pin syntax, e.g. "4 Lightning Bolt [2X2] 133",
    so Mass Entry lands on that exact printing instead of substituting any
    interchangeable one.
    """
    lines = []
    for x in items:
        line = f"{x['quantity']} {x['card_name']}"
        number = x.get("collector_number")
        if number:
            line += f" [{x['set_code']}] {number}"
        lines.append(line)
    content, file = _send_as_file_or_text("\n".join(lines), "manapool_mass_entry.txt")
    kw: dict = {"content": "**Paste into ManaPool's Mass Entry:**" + (f"\n{content}" if content else "")}
    if file is not None:
        kw["file"] = file
    return kw


def _attach_pinned_printings(items_data: list[dict], cart_items: list, scryfall_client) -> None:
    """Mutate items_data in place, adding a `collector_number` key to any item whose
    buy list entry was pinned to one exact scryfall_id printing (not just a card name
    — see /add-card's scryfall_id / set_code+collector_number pinning). `set_code` is
    already that printing's own set (matcher stage 1 only returns listings sharing the
    pinned scryfall_id), so only the collector number needs resolving here, via a live
    Scryfall lookup — the cached oracle_cards bulk data only carries one "canonical"
    printing per card, which wouldn't necessarily be the pinned one.

    Best-effort: a lookup failure just leaves that item unpinned in the mass-entry
    output rather than failing the whole cart.
    """
    for data, x in zip(items_data, cart_items):
        sid = x.buy_list_item.scryfall_id
        if not sid:
            continue
        try:
            number = scryfall_client.get_card_metadata(sid).get("collector_number")
        except Exception as e:
            log.warning("Could not resolve collector number for pinned printing %s: %s", sid, e)
            continue
        if number:
            data["collector_number"] = str(number)


def _send_kwargs(
    embed: discord.Embed,
    content: str | None = None,
    file: discord.File | None = None,
) -> dict:
    """Build followup.send kwargs, omitting None values (discord.py uses MISSING, not None)."""
    kw: dict = {"embed": embed}
    if content is not None:
        kw["content"] = content
    if file is not None:
        kw["file"] = file
    return kw


async def _notify_dead_interaction(interaction: discord.Interaction, message: str) -> None:
    """Post a plain channel message when the interaction token itself is dead —
    every interaction-based response (defer/send_message/followup) is a dead end
    at that point, but a normal channel message is a separate REST call and still
    works. Without this, a timed-out command fails completely silently and the
    user has no way to tell whether it ran.
    """
    channel = interaction.channel
    if channel is None:
        return
    try:
        mention = interaction.user.mention if interaction.user else ""
        allowed = discord.AllowedMentions(
            users=[interaction.user] if interaction.user else [], everyone=False, roles=False,
        )
        await channel.send(f"{mention} {message}".strip(), allowed_mentions=allowed)
    except discord.HTTPException:
        cmd_name = interaction.command.name if interaction.command else "?"
        log.warning("Also failed to post fallback notice to channel for /%s (interaction dead)", cmd_name)


# Discord interaction (followup webhook) tokens are valid for ~15 minutes from the
# initial response. Long-running commands (e.g. /optimize with a high max_iterations
# on a big buy list) can outlive that — leave a safety margin rather than finding out
# via a failed followup.send().
_INTERACTION_TOKEN_SAFE_WINDOW = timedelta(minutes=13)


async def _reply(interaction: discord.Interaction, started_at: datetime, **kwargs) -> None:
    """Deliver a command's result via the interaction followup, or fall back to a plain
    channel message if the run took long enough that the token may have expired.

    Without this, a long-running command silently fails to deliver even its own error
    message once the token's ~15-minute window has passed (observed live: a 51-item
    /optimize run took ~50 minutes and the fallback "Optimizer error: ..." followup.send
    itself raised discord.HTTPException 401 Invalid Webhook Token).

    kwargs are forwarded as-is to followup.send()/channel.send() — both accept the same
    content/embed/file keywords, so callers don't need to know which path was taken.
    """
    elapsed = datetime.now(timezone.utc) - started_at
    if elapsed < _INTERACTION_TOKEN_SAFE_WINDOW:
        try:
            await interaction.followup.send(**kwargs)
            return
        except discord.HTTPException:
            log.warning(
                "Interaction followup failed after %.0fs elapsed — falling back to channel message",
                elapsed.total_seconds(),
            )

    channel = interaction.channel
    if channel is None:
        return
    mention = interaction.user.mention if interaction.user else ""
    allowed = discord.AllowedMentions(
        users=[interaction.user] if interaction.user else [], everyone=False, roles=False,
    )
    content = kwargs.pop("content", None)
    kwargs["content"] = f"{mention} {content}".strip() if content else mention
    try:
        await channel.send(allowed_mentions=allowed, **kwargs)
    except discord.HTTPException:
        cmd_name = interaction.command.name if interaction.command else "?"
        log.warning("Also failed to post fallback channel message for /%s (token expired)", cmd_name)


# ── Synchronous pipeline helpers (run in thread via asyncio.to_thread) ───────

def _run_pipeline(config: Config) -> dict:
    from manabot.buylist import load_buylist
    from manabot.db import open_db, insert_listings, record_fetch_run
    from manabot.api.manapool import ManaPoolClient
    from manabot.api.scryfall import ScryfallClient
    from manabot.matcher import match
    from manabot.analyzer import analyze, summarize

    buy_list = load_buylist(config.buylist_path)
    scryfall_client = ScryfallClient()
    client = ManaPoolClient(email=config.manapool_email, token=config.manapool_token, use_bulk_export=config.use_bulk_export)

    started_at = datetime.now(timezone.utc)
    listings = client.get_singles_prices()

    with open_db(config.db_path) as conn:
        insert_listings(conn, listings)
        results = match(
            buy_list, listings, scryfall_client=scryfall_client,
            token_ids=load_token_scryfall_ids(config.scryfall_default_cards_path),
        )
        results = analyze(results, conn, config.trend_window_days, config.trend_threshold_pct)
        summary = summarize(results)
        completed_at = datetime.now(timezone.utc)
        record_fetch_run(conn, started_at, completed_at, len(listings), summary["good_buy_count"])

    good_buys = [r for r in results if r.is_good_buy]
    return {
        "good_buys": [
            {"card_name": r.buy_list_item.card_name, "quantity": r.buy_list_item.target_quantity,
             "price": r.best_price, "max_price": r.buy_list_item.max_price_usd}
            for r in good_buys
        ],
        "good_buy_count": summary["good_buy_count"],
        "total_checked": summary["total_checked"],
        "unresolved_count": summary["unresolved_count"],
        "completed_at": completed_at.strftime("%Y-%m-%d %H:%M UTC"),
    }


def _optimize_pipeline(
    config: Config,
    over_budget_pct: float,
    max_cart_usd: float | None,
    arb_riders: bool,
    exclude_preorder: bool,
    forced_card_names: frozenset[str] | None = None,
    target_cart_usd: float | None = None,
    max_iterations: int | None = None,
    forced_quantities: dict[str, int] | None = None,
    force_off_list: bool = False,
    force_condition: str = "MP",
) -> dict:
    from manabot.buylist import load_buylist
    from manabot.db import open_db, insert_listings
    from manabot.api.manapool import ManaPoolClient
    from manabot.api.scryfall import ScryfallClient
    from manabot.api.scryfall_bulk import ScryfallBulk
    from manabot.matcher import match
    from manabot.analyzer import analyze
    from manabot.models import MatchStatus
    import manabot.optimizer as opt

    buy_list = load_buylist(config.buylist_path)
    scryfall_bulk = ScryfallBulk()
    scryfall_client = ScryfallClient()

    # Check forced cards before the (slow) listings fetch so a typo fails fast.
    if forced_card_names:
        forced = opt.resolve_forced_cards(
            buy_list, forced_card_names, forced_quantities or {},
            allow_off_list=force_off_list, scryfall_client=scryfall_client,
            off_list_condition=Condition(force_condition),
        )
        if forced.not_on_buylist:
            return {"blocked": (
                "Forced card(s) not on the buy list: " + ", ".join(f"**{n}**" for n in forced.not_on_buylist)
                + "\nCheck the spelling, or re-run with `force_off_list: True` to buy them anyway "
                "(any printing, any finish, `force_condition` or better — default MP)."
            )}
        if forced.unresolved:
            return {"blocked": (
                "Couldn't find these forced card(s) on Scryfall: "
                + ", ".join(f"**{n}**" for n in forced.unresolved)
            )}
        buy_list, forced_card_names, forced_quantities = forced.buy_list, forced.names, forced.quantities

    client = ManaPoolClient(email=config.manapool_email, token=config.manapool_token, use_bulk_export=config.use_bulk_export)
    listings = client.get_singles_prices()

    with open_db(config.db_path) as conn:
        insert_listings(conn, listings)
        results = match(
            buy_list, listings, scryfall_client=scryfall_client,
            token_ids=load_token_scryfall_ids(config.scryfall_default_cards_path),
        )
        results = analyze(results, conn, config.trend_window_days, config.trend_threshold_pct)

    matched_count = sum(1 for r in results if r.status == MatchStatus.MATCHED)
    eligible = opt.build_request_items(results, over_budget_pct, scryfall=scryfall_bulk if scryfall_bulk.available else None)
    if not eligible:
        return {"error": f"No eligible items (over_budget_pct={over_budget_pct:.0f}%)"}

    arb_expansion = None
    if arb_riders:
        import manabot.arbitrage as arb
        arb_candidates = arb.find_candidates(
            listings, scryfall=scryfall_bulk if scryfall_bulk.available else None,
            min_discount_pct=10.0, min_quantity=20,
            min_market_price_usd=config.arbitrage_min_market_price_usd,
        )
        if arb_candidates:
            arb_results = arb.candidates_to_match_results(arb_candidates)
            arb_expansion = opt.build_request_items(arb_results, over_budget_pct=0.0)

    effective_max_iter = max_iterations if max_iterations is not None else config.optimizer_max_iterations
    cart = opt.find_best_cart(
        results, client,
        over_budget_pct=over_budget_pct,
        target_cart_usd=target_cart_usd if target_cart_usd is not None else config.optimizer_target_cart_usd,
        max_cart_usd=max_cart_usd,
        max_iterations=effective_max_iter,
        destination_country=config.optimizer_destination,
        scryfall=scryfall_bulk if scryfall_bulk.available else None,
        exclude_preorder=exclude_preorder,
        forced_card_names=forced_card_names,
        forced_quantities=forced_quantities,
        expansion_pool=arb_expansion,
    )
    if cart is None:
        return {"error": "Optimizer returned no result"}

    items_data = [
        {"card_name": x.buy_list_item.card_name, "quantity": x.buy_list_item.target_quantity,
         "set_code": x.set_code, "price": x.estimated_price,
         "max_price": x.buy_list_item.max_price_usd, "margin": x.estimated_margin,
         "off_list": opt.OFF_LIST_TAG in x.buy_list_item.tags,
         "forced": x.buy_list_item.card_name in (forced_card_names or ())}
        for x in cart.items
    ]
    _attach_pinned_printings(items_data, cart.items, scryfall_client)
    # With forced cards, judge the cart on the cards the optimizer chose: forced cards'
    # value and estimated cost are reported separately (see split_forced_value).
    forced_cost, net_value = opt.split_forced_value(cart, forced_card_names or frozenset())
    return {
        "items": items_data,
        "subtotal": cart.subtotal_usd, "shipping": cart.shipping_usd,
        "fees": cart.fees_usd, "total": cart.total_usd,
        "value_budget": cart.value_budget_usd, "net_value": net_value,
        "forced_cost": forced_cost,
        "is_profitable": net_value > 0, "matched_count": matched_count,
    }


def _arbitrage_pipeline(
    config: Config,
    min_discount_pct: float,
    min_quantity: int,
    max_cart_usd: float | None,
    target_cart_usd: float | None = None,
    max_iterations: int | None = None,
) -> dict:
    from manabot.db import open_db, insert_listings
    from manabot.api.manapool import ManaPoolClient
    from manabot.api.scryfall import ScryfallClient
    from manabot.api.scryfall_bulk import ScryfallBulk
    import manabot.optimizer as opt
    import manabot.arbitrage as arb

    scryfall = ScryfallBulk()
    scryfall_client = ScryfallClient()
    client = ManaPoolClient(email=config.manapool_email, token=config.manapool_token, use_bulk_export=config.use_bulk_export)
    listings = client.get_singles_prices()

    with open_db(config.db_path) as conn:
        insert_listings(conn, listings)

    candidates = arb.find_candidates(
        listings, scryfall=scryfall if scryfall.available else None,
        min_discount_pct=min_discount_pct, min_quantity=min_quantity,
        min_market_price_usd=config.arbitrage_min_market_price_usd,
    )
    if not candidates:
        return {"error": f"No arbitrage candidates (≥{min_discount_pct:.0f}% below market)"}

    budget_remaining = (max_cart_usd * 0.65) if max_cart_usd is not None else float("inf")
    selected: list = []
    for c in candidates:
        if c.listing.price_usd > budget_remaining:
            continue
        selected.append(c)
        budget_remaining -= c.listing.price_usd
        if budget_remaining < 0.50:
            break

    if not selected:
        return {"error": "No candidates fit within budget"}

    match_results = arb.candidates_to_match_results(selected)
    prebuilt = opt.build_request_items(match_results, over_budget_pct=0.0)
    if not prebuilt:
        return {"error": "No eligible items after optimizer filtering"}

    effective_max_iter = max_iterations if max_iterations is not None else config.optimizer_max_iterations
    cart = opt.find_best_cart(
        match_results, client,
        over_budget_pct=0.0,
        target_cart_usd=target_cart_usd if target_cart_usd is not None else config.optimizer_target_cart_usd,
        max_cart_usd=max_cart_usd,
        max_iterations=effective_max_iter,
        destination_country=config.optimizer_destination,
        preselected=prebuilt,
    )
    if cart is None:
        return {"error": "Optimizer returned no result"}

    items_data = [
        {"card_name": x.buy_list_item.card_name, "quantity": x.buy_list_item.target_quantity,
         "set_code": x.set_code, "price": x.estimated_price,
         "market_price": x.buy_list_item.max_price_usd,
         "discount_pct": (x.estimated_margin / x.buy_list_item.max_price_usd * 100) if x.buy_list_item.max_price_usd else 0}
        for x in cart.items
    ]
    _attach_pinned_printings(items_data, cart.items, scryfall_client)
    return {
        "items": items_data, "candidate_count": len(candidates),
        "subtotal": cart.subtotal_usd, "shipping": cart.shipping_usd,
        "fees": cart.fees_usd, "total": cart.total_usd, "net_value": cart.net_value_usd,
    }


def _add_cards_sync(path: Path, cards_text: str, username: str, uid: int) -> tuple[list[str], list[str]]:
    """Parse and append each line of a bulk /add-cards submission. Runs in a worker
    thread (asyncio.to_thread) — each append_to_buylist call is its own blocking
    file open/read/write, and looping that directly on the event loop can stall
    other users' interactions long enough to make Discord expire them.

    Fields are semicolon-delimited (name;qty;price[;condition[;set[;foil[;scryfall_id[;collector_number]]]]]),
    not comma-delimited — plenty of real card names contain a comma as part of the name
    itself (e.g. "Muldrotha, the Gravetide"), which would otherwise get shredded into
    extra fields by a plain comma split. Semicolons essentially never appear in a
    card name, so they're unambiguous here.

    scryfall_id and set+collector_number both pin one exact printing (the latter is
    resolved to a scryfall_id via Scryfall — it's what's actually printed on the card,
    so it's the more user-accessible of the two); either drops the plain set restriction
    in favor of itself (see cmd_add_card's docstring note for why). scryfall_id wins if
    both are given.
    """
    from manabot.api.scryfall import ScryfallClient
    from manabot.buylist import append_to_buylist

    scryfall_client = ScryfallClient()  # reused across lines so its rate limiter applies batch-wide
    added: list[str] = []
    errors: list[str] = []

    for line_num, raw in enumerate(cards_text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            parts = [p.strip() for p in next(csv.reader([line], delimiter=";"))]
        except Exception:
            errors.append(f"Line {line_num}: could not parse — got: {line!r}")
            continue
        if len(parts) < 3:
            errors.append(f"Line {line_num}: need name;qty;price — got: {line!r}")
            continue
        card_name = parts[0]
        if not card_name:
            errors.append(f"Line {line_num}: card_name is empty")
            continue
        try:
            qty = int(parts[1])
            price = float(parts[2])
        except ValueError:
            errors.append(f"Line {line_num} ({card_name!r}): qty must be int, price must be float")
            continue

        cond_str = parts[3].strip().upper() if len(parts) > 3 and parts[3].strip() else "MP"
        if cond_str not in {c.value for c in Condition}:
            errors.append(f"Line {line_num} ({card_name!r}): invalid condition {cond_str!r}")
            continue
        set_str = parts[4].strip().upper() if len(parts) > 4 and parts[4].strip() else ""
        foil_str = parts[5].strip().lower() if len(parts) > 5 and parts[5].strip() else "any"
        if foil_str not in {f.value for f in Finish}:
            errors.append(f"Line {line_num} ({card_name!r}): invalid foil {foil_str!r}")
            continue

        scryfall_id: str | None = None
        if len(parts) > 6 and parts[6].strip():
            try:
                scryfall_id = _parse_scryfall_id(parts[6])
            except ValueError as e:
                errors.append(f"Line {line_num} ({card_name!r}): {e}")
                continue
        elif len(parts) > 7 and parts[7].strip():
            try:
                scryfall_id = _resolve_printing_id(scryfall_client, set_str, parts[7])
            except ValueError as e:
                errors.append(f"Line {line_num} ({card_name!r}): {e}")
                continue

        item = BuyListItem(
            card_name=card_name,
            target_quantity=qty,
            max_price_usd=price,
            min_condition=Condition(cond_str),
            scryfall_id=scryfall_id,
            foil=Finish(foil_str),
            allowed_sets=[] if scryfall_id else ([set_str] if set_str else []),
            tags=[f"user:{username}", f"uid:{uid}"],
        )
        try:
            append_to_buylist(path, item)
            if scryfall_id:
                id_label = f" ({scryfall_id})"
            else:
                id_label = f" [{set_str}]" if set_str else ""
            added.append(f"{qty}x {card_name}{id_label}  max ${price:.2f}  {cond_str}")
        except Exception as e:
            errors.append(f"Line {line_num} ({card_name!r}): {e}")

    return added, errors


def _check_inventory_pipeline(config: Config, force_remove: bool) -> dict:
    from manabot.buylist import load_buylist
    from manabot.api.manapool import ManaPoolClient
    from manabot.inventory_check import apply_force_remove, find_overlap

    buy_list = load_buylist(config.buylist_path)
    client = ManaPoolClient(email=config.manapool_email, token=config.manapool_token, use_bulk_export=config.use_bulk_export)
    seller_inventory = client.get_seller_inventory()

    overlaps = find_overlap(buy_list, seller_inventory)

    removed_from_inventory = 0
    removal_errors: list[str] = []
    decremented: list[dict] = []
    if force_remove and overlaps:
        result = apply_force_remove(overlaps, client, config.buylist_path)
        removed_from_inventory = result.listings_deleted + result.listings_updated
        removal_errors = result.removal_errors
        decremented = [
            {"card_name": r.get("card_name", ""), "qty": int(r.get("qty_purchased", "1") or "1")}
            for r in result.buylist_decremented
        ]

    return {
        "overlaps": [
            {
                "card_name": o.buy_list_item.card_name,
                "target_quantity": o.buy_list_item.target_quantity,
                "inventory_quantity": o.total_quantity,
                "matches": [
                    {
                        "set_code": m.set_code, "condition": m.condition.value,
                        "finish": m.finish.value, "quantity": m.quantity, "price": m.price_usd,
                    }
                    for m in o.matches
                ],
            }
            for o in overlaps
        ],
        "total_checked": len(buy_list),
        "inventory_count": len(seller_inventory),
        "force_remove": force_remove,
        "decremented": decremented,
        "removed_from_inventory": removed_from_inventory,
        "removal_errors": removal_errors,
    }


# ── Bot factory ──────────────────────────────────────────────────────────────

class _ManabotClient(discord.Client):
    def __init__(self, config: Config):
        intents = discord.Intents.default()
        intents.members = True  # needed for guild.get_member() to resolve all guild members
        super().__init__(intents=intents)
        self.config = config
        self.tree = app_commands.CommandTree(self)
        self._oracle_path = config.db_path.parent / "scryfall_oracle.json"
        self._scryfall_task: asyncio.Task | None = None

    async def setup_hook(self) -> None:
        guild = discord.Object(id=self.config.discord_guild_id) if self.config.discord_guild_id else None
        if guild:
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            log.info("Slash commands synced to guild %d.", self.config.discord_guild_id)
        else:
            await self.tree.sync()
            log.info("Slash commands synced globally (may take up to 1 hour to propagate).")

    async def on_ready(self) -> None:
        log.info("Discord bot ready: %s (ID %s)", self.user, self.user.id)  # type: ignore[union-attr]
        # Start (or restart after reconnect) the weekly Scryfall refresh task.
        if self._scryfall_task is None or self._scryfall_task.done():
            self._scryfall_task = asyncio.create_task(
                _scryfall_refresh_loop(self._oracle_path)
            )


def create_bot(config: Config) -> _ManabotClient:
    """Build and return the configured Discord client. Call bot.run(token) to start."""
    bot = _ManabotClient(config)
    tree = bot.tree

    @tree.error
    async def on_tree_error(interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        """Safety net for anything raised outside a command's own try/except —
        e.g. a failed interaction.response.defer() itself. Without this, discord.py's
        default handler still logs the traceback, but gives us no chance to add
        context or spare the log from noise on the one error we can't do anything about.
        """
        cmd_name = interaction.command.name if interaction.command else "?"
        # CommandInvokeError (raised when a command's own body throws) wraps the
        # real exception in .original; other AppCommandError subtypes (checks,
        # transformers, ...) are themselves the meaningful error.
        original = getattr(error, "original", None) or error

        if isinstance(original, discord.NotFound) and getattr(original, "code", None) == 10062:
            # Discord invalidated the interaction (no response reached it within
            # ~3s — usually the host too slow/busy to get the ack out in time)
            # before we could even defer. The interaction token is dead, so no
            # interaction-based response will land — but every handler defers (or
            # sends its first response) before touching any state, so if that's
            # what failed here, nothing was mutated. Safe to say so via a plain
            # channel message instead of leaving the user guessing.
            log.warning(
                "/%s: interaction expired before the bot could respond "
                "(Discord-side latency, not an app error) — user should just retry.",
                cmd_name,
            )
            await _notify_dead_interaction(
                interaction,
                f"`/{cmd_name}` timed out before I could respond (the server was too slow to "
                f"acknowledge it in time) — **nothing ran**. Please try again.",
            )
            return

        # Not inside an except block here, so log.exception()'s implicit sys.exc_info()
        # would be empty — pass the wrapped exception explicitly instead.
        log.error("Unhandled error in /%s", cmd_name, exc_info=original)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(f"Unexpected error: {original}", ephemeral=True)
            else:
                await interaction.response.send_message(f"Unexpected error: {original}", ephemeral=True)
        except discord.HTTPException:
            # Interaction is dead for some other reason. Unlike the timeout case
            # above, this can happen mid-command, so we can't promise nothing ran —
            # just make the failure visible instead of leaving it silent.
            await _notify_dead_interaction(
                interaction,
                f"`/{cmd_name}` hit an unexpected error and the bot couldn't respond directly "
                f"({original}) — it may or may not have completed; check with an admin if unsure.",
            )

    # ── /run ─────────────────────────────────────────────────────────────────

    @tree.command(name="run", description="Fetch prices and show good buys from your buy list")
    async def cmd_run(interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True)
        try:
            data = await asyncio.to_thread(_run_pipeline, bot.config)
        except Exception as e:
            log.exception("run pipeline error")
            await interaction.followup.send(f"Pipeline error: {e}")
            return

        count = data["good_buy_count"]
        good_buys = data["good_buys"]
        color = 0x57F287 if count > 0 else 0x95A5A6

        embed = discord.Embed(
            title=f"Manabot — {count} good {'buy' if count == 1 else 'buys'} found",
            color=color,
        )
        for item in good_buys[:10]:
            embed.add_field(
                name=item["card_name"],
                value=f"${item['price']:.2f} / max ${item['max_price']:.2f}",
                inline=True,
            )
        if count > 10:
            embed.add_field(name="…", value=f"and {count - 10} more (see list below)", inline=False)
        embed.set_footer(text=f"Checked {data['total_checked']} · {data['unresolved_count']} unresolved · {data['completed_at']}")

        list_lines = [f"{i['quantity']}x {i['card_name']}  ${i['price']:.2f}/ea" for i in good_buys]
        content, file = _send_as_file_or_text("\n".join(list_lines), "good_buys.txt") if list_lines else (None, None)
        await interaction.followup.send(**_send_kwargs(embed, content, file))

    # ── /optimize ─────────────────────────────────────────────────────────────

    @tree.command(name="optimize", description="Find the best-value cart using the ManaPool optimizer")
    @app_commands.describe(
        margin_pct="Require cards to be at least X% below your max price (default 0; negative allows going over budget)",
        target_cart_usd="Build to this subtotal first, then look for free-rider opportunities (0 = no target)",
        max_cart_usd="Hard spending cap in USD (0 = no cap)",
        max_iterations="Optimizer removal trials — increase for large carts (0 = use config default)",
        arb_riders="Pad cart with arbitrage free-riders from existing sellers",
        exclude_preorder="Exclude pre-order listings (default True)",
        force_cards="Pipe-separated cards to force in; prefix a qty to override the buy list (e.g. 2 Bolt|Sol Ring)",
        force_off_list="Allow forced cards that aren't on the buy list (any printing/finish)",
        force_condition="Minimum condition for off-list forced cards (default MP)",
    )
    @app_commands.choices(
        force_condition=[app_commands.Choice(name=c, value=c) for c in _VALID_CONDITIONS],
    )
    async def cmd_optimize(
        interaction: discord.Interaction,
        margin_pct: float = 0.0,
        target_cart_usd: float = 0.0,
        max_cart_usd: float = 0.0,
        max_iterations: int = 0,
        arb_riders: bool = False,
        exclude_preorder: bool = True,
        force_cards: str = "",
        force_off_list: bool = False,
        force_condition: str = "MP",
    ) -> None:
        await interaction.response.defer(thinking=True)
        started_at = datetime.now(timezone.utc)
        # margin_pct is user-facing (positive = require discount); optimizer uses over_budget_pct (inverted sign)
        over_budget_pct = -margin_pct
        max_cart = max_cart_usd if max_cart_usd > 0 else None
        target_cart = target_cart_usd if target_cart_usd > 0 else None
        max_iter = max_iterations if max_iterations > 0 else None
        from manabot.optimizer import parse_forced_cards
        forced_names, forced_qty = parse_forced_cards(force_cards.split("|"))
        try:
            data = await asyncio.to_thread(
                _optimize_pipeline, bot.config, over_budget_pct, max_cart, arb_riders, exclude_preorder,
                forced_names or None, target_cart, max_iter, forced_qty or None, force_off_list, force_condition,
            )
        except Exception as e:
            log.exception("optimize pipeline error")
            await _reply(interaction, started_at, content=f"Optimizer error: {e}")
            return

        if "blocked" in data:
            await _reply(interaction, started_at, content=data["blocked"])
            return
        if "error" in data:
            await _reply(interaction, started_at, content=f"No results: {data['error']}")
            return

        _save_last_cart(bot.config, data["items"], "optimize")

        items = data["items"]
        color = 0x57F287 if data["is_profitable"] else 0xE74C3C
        embed = discord.Embed(title=f"Optimized cart — {len(items)} item(s)", color=color)
        embed.add_field(name="Subtotal", value=f"${data['subtotal']:.2f}", inline=True)
        embed.add_field(name="Shipping", value=f"${data['shipping']:.2f}", inline=True)
        embed.add_field(name="Fees", value=f"${data['fees']:.2f}", inline=True)
        embed.add_field(name="Total", value=f"${data['total']:.2f}", inline=True)
        embed.add_field(name="Budget", value=f"${data['value_budget']:.2f}", inline=True)
        n_forced = sum(1 for x in items if x.get("forced"))
        if n_forced:
            embed.add_field(
                name="Forced cards (est.)", value=f"${data['forced_cost']:.2f} · {n_forced} card(s)", inline=True,
            )
        embed.add_field(
            name="Net value (excl. forced)" if n_forced else "Net value",
            value=f"${data['net_value']:+.2f}  {'✓ profitable' if data['is_profitable'] else '⚠ over budget'}",
            inline=True,
        )
        embed.set_footer(text="Cart saved — use /mark-purchased after completing your order.")

        lines = []
        for x in items:
            sign = "+" if x["margin"] >= 0 else "-"
            off_list = "  · not on buy list" if x.get("off_list") else ("  · forced" if x.get("forced") else "")
            lines.append(f"{x['quantity']}x {x['card_name']} [{x['set_code']}]  ${x['price']:.2f}/ea  ({sign}${abs(x['margin']):.2f}){off_list}")
        content, file = _send_as_file_or_text("\n".join(lines), "cart.txt")
        await _reply(interaction, started_at, **_send_kwargs(embed, content, file))
        await _reply(interaction, started_at, **_mass_entry_kwargs(items))

    # ── /arbitrage ────────────────────────────────────────────────────────────

    @tree.command(name="arbitrage", description="Find ManaPool listings trading below market value")
    @app_commands.describe(
        min_discount_pct="Minimum % below market price (default 10)",
        min_quantity="Minimum available quantity (default 20)",
        target_cart_usd="Build to this subtotal first, then look for free-rider opportunities (0 = no target)",
        max_cart_usd="Hard spending cap in USD (0 = no cap)",
        max_iterations="Optimizer removal trials — increase for large carts (0 = use config default)",
    )
    async def cmd_arbitrage(
        interaction: discord.Interaction,
        min_discount_pct: float = 10.0,
        min_quantity: int = 20,
        target_cart_usd: float = 0.0,
        max_cart_usd: float = 0.0,
        max_iterations: int = 0,
    ) -> None:
        await interaction.response.defer(thinking=True)
        started_at = datetime.now(timezone.utc)
        max_cart = max_cart_usd if max_cart_usd > 0 else None
        target_cart = target_cart_usd if target_cart_usd > 0 else None
        max_iter = max_iterations if max_iterations > 0 else None
        try:
            data = await asyncio.to_thread(
                _arbitrage_pipeline, bot.config, min_discount_pct, min_quantity, max_cart, target_cart, max_iter,
            )
        except Exception as e:
            log.exception("arbitrage pipeline error")
            await _reply(interaction, started_at, content=f"Arbitrage error: {e}")
            return

        if "error" in data:
            await _reply(interaction, started_at, content=f"No results: {data['error']}")
            return

        _save_last_cart(bot.config, data["items"], "arbitrage")

        items = data["items"]
        color = 0x57F287 if data["net_value"] > 0 else 0xE74C3C
        embed = discord.Embed(
            title=f"Arbitrage cart — {len(items)} item(s)",
            description=f"{data['candidate_count']} candidates found (≥{min_discount_pct:.0f}% below market)",
            color=color,
        )
        embed.add_field(name="Subtotal", value=f"${data['subtotal']:.2f}", inline=True)
        embed.add_field(name="Shipping", value=f"${data['shipping']:.2f}", inline=True)
        embed.add_field(name="Fees", value=f"${data['fees']:.2f}", inline=True)
        embed.add_field(name="Total", value=f"${data['total']:.2f}", inline=True)
        embed.add_field(name="Net value (resale)", value=f"${data['net_value']:+.2f}", inline=True)
        embed.set_footer(text="Cart saved — use /mark-purchased after completing your order.")

        lines = []
        for x in items:
            lines.append(
                f"{x['quantity']}x {x['card_name']} [{x['set_code']}]"
                f"  ${x['price']:.2f}/ea  (market ${x['market_price']:.2f}, -{x['discount_pct']:.1f}%)"
            )
        content, file = _send_as_file_or_text("\n".join(lines), "arbitrage_cart.txt")
        await _reply(interaction, started_at, **_send_kwargs(embed, content, file))
        await _reply(interaction, started_at, **_mass_entry_kwargs(items))

    # ── /add-card ─────────────────────────────────────────────────────────────

    @tree.command(name="add-card", description="Add a single card to the buy list")
    @app_commands.describe(
        card_name="Card name, e.g. Lightning Bolt",
        quantity="Number of copies to buy",
        max_price="Maximum price per copy in USD",
        condition="Minimum acceptable condition (default MP)",
        set_code="Restrict to a set code, e.g. LEA (pairs with collector_number to pin one printing)",
        foil="Foil preference: any, nonfoil, or foil (default any)",
        scryfall_id="Exact Scryfall id to pin one printing (overrides set_code/collector_number)",
        collector_number="Collector number on the card; pair with set_code to pin one exact printing",
    )
    @app_commands.choices(
        condition=[app_commands.Choice(name=c, value=c) for c in _VALID_CONDITIONS],
        foil=[app_commands.Choice(name=f, value=f) for f in _VALID_FINISHES],
    )
    async def cmd_add_card(
        interaction: discord.Interaction,
        card_name: str,
        quantity: int,
        max_price: float,
        condition: str = "MP",
        set_code: str = "",
        foil: str = "any",
        scryfall_id: str = "",
        collector_number: str = "",
    ) -> None:
        from manabot.buylist import append_to_buylist

        explicit_scryfall_id = bool(scryfall_id.strip())
        parsed_scryfall_id: str | None = None
        if explicit_scryfall_id:
            try:
                parsed_scryfall_id = _parse_scryfall_id(scryfall_id)
            except ValueError as e:
                await interaction.response.send_message(str(e), ephemeral=True)
                return
        elif collector_number.strip() and not set_code.strip():
            await interaction.response.send_message(
                "collector_number needs set_code too, e.g. set_code=LEA collector_number=233 "
                "— together they pin one exact printing.",
                ephemeral=True,
            )
            return

        await interaction.response.defer()

        if collector_number.strip() and not explicit_scryfall_id:
            from manabot.api.scryfall import ScryfallClient
            try:
                parsed_scryfall_id = await asyncio.to_thread(
                    _resolve_printing_id, ScryfallClient(), set_code, collector_number
                )
            except ValueError as e:
                await interaction.followup.send(str(e), ephemeral=True)
                return

        username = interaction.user.display_name
        # A pinned printing (scryfall_id, or set_code+collector_number resolved to one)
        # already identifies one exact card; a plain set_code alongside it is redundant
        # at best and, if it names a different set than the printing's own, would zero
        # out every candidate in the matcher (stage 2 filters on top of stage 1's id
        # match) — so it's dropped rather than passed through.
        allowed_sets = [] if parsed_scryfall_id else ([set_code.strip().upper()] if set_code.strip() else [])
        item = BuyListItem(
            card_name=card_name.strip(),
            target_quantity=quantity,
            max_price_usd=max_price,
            min_condition=Condition(condition),
            scryfall_id=parsed_scryfall_id,
            foil=Finish(foil),
            allowed_sets=allowed_sets,
            tags=[f"user:{username}", f"uid:{interaction.user.id}"],
        )

        try:
            await asyncio.to_thread(append_to_buylist, bot.config.buylist_path, item)
        except Exception as e:
            log.exception("add-card error")
            await interaction.followup.send(f"Error adding card: {e}", ephemeral=True)
            return

        if parsed_scryfall_id:
            id_str = f" ({parsed_scryfall_id})"
            ignored = []
            if explicit_scryfall_id and set_code.strip():
                ignored.append("set_code")
            if explicit_scryfall_id and collector_number.strip():
                ignored.append("collector_number")
            note = f" — {' and '.join(ignored)} ignored, scryfall_id pins the printing" if ignored else ""
        else:
            id_str = f" [{set_code.upper()}]" if set_code.strip() else ""
            note = ""
        await interaction.followup.send(
            f"Added **{quantity}x {card_name}{id_str}** to the buy list "
            f"(max ${max_price:.2f}, {condition}, {foil}).{note}"
        )

    # ── /add-cards ────────────────────────────────────────────────────────────
    #
    # A plain slash-command string option renders as a single-line field in every
    # Discord client — there's no way to type a newline into it, which makes "one
    # card per line" input impossible to paste. A Modal's TextInput, set to the
    # paragraph style, renders as a real multi-line textarea instead. The tradeoff:
    # modal text inputs cap at 4000 characters (Discord's hard limit), smaller than
    # what a command string option could technically hold — plenty for a normal bulk
    # add, but a genuinely huge paste may need splitting across two /add-cards calls.

    class AddCardsModal(discord.ui.Modal, title="Add Multiple Cards"):
        cards_input = discord.ui.TextInput(
            label="1/line: name;qty;price;cond;set;foil;id;num",
            style=discord.TextStyle.paragraph,
            placeholder="Lightning Bolt;4;1.50;LP\nSol Ring;1;5.00;NM;;any;;233",
            required=True,
            max_length=4000,
        )

        async def on_submit(self, interaction: discord.Interaction) -> None:
            await interaction.response.defer()

            username = interaction.user.display_name
            try:
                added, errors = await asyncio.to_thread(
                    _add_cards_sync, bot.config.buylist_path, self.cards_input.value,
                    username, interaction.user.id,
                )
            except Exception as e:
                log.exception("add-cards error")
                await interaction.followup.send(f"Error adding cards: {e}", ephemeral=True)
                return

            parts_msg: list[str] = []
            if added:
                parts_msg.append(f"Added {len(added)} card(s):\n" + "\n".join(f"  • {a}" for a in added))
            if errors:
                parts_msg.append(f"{len(errors)} error(s):\n" + "\n".join(f"  ✗ {e}" for e in errors))

            msg = "\n\n".join(parts_msg) or "Nothing to add."
            await interaction.followup.send(msg[:2000])

    @tree.command(
        name="add-cards",
        description="Add multiple cards to the buy list via a multi-line form (see popup for format)",
    )
    async def cmd_add_cards(interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(AddCardsModal())

    # ── /buylist ──────────────────────────────────────────────────────────────

    @tree.command(name="buylist", description="Display the current buy list")
    @app_commands.describe(tag="Filter by tag, e.g. user:Garrett")
    async def cmd_buylist(interaction: discord.Interaction, tag: str = "") -> None:
        from manabot.buylist import load_buylist

        await interaction.response.defer()

        try:
            items = await asyncio.to_thread(load_buylist, bot.config.buylist_path)
        except FileNotFoundError:
            await interaction.followup.send("Buy list file not found.", ephemeral=True)
            return
        except Exception as e:
            log.exception("buylist error")
            await interaction.followup.send(f"Error loading buy list: {e}", ephemeral=True)
            return

        if tag:
            items = [i for i in items if tag.lower() in {t.lower() for t in i.tags}]

        if not items:
            suffix = f" matching tag {tag!r}" if tag else ""
            await interaction.followup.send(f"No items in buy list{suffix}.")
            return

        lines = []
        for item in items:
            set_str = f" [{','.join(item.allowed_sets)}]" if item.allowed_sets else ""
            foil_str = f" {item.foil.value}" if item.foil != Finish.ANY else ""
            tags_str = f"  [{','.join(item.tags)}]" if item.tags else ""
            lines.append(
                f"{item.target_quantity}x {item.card_name}{set_str}{foil_str}"
                f"  max ${item.max_price_usd:.2f}  {item.min_condition.value}{tags_str}"
            )

        header = f"Buy list — {len(items)} item(s){f' (tag: {tag})' if tag else ''}:"
        body = "\n".join(lines)
        content, file = _send_as_file_or_text(body, "buylist.txt")
        if file:
            await interaction.followup.send(header, file=file)
        else:
            await interaction.followup.send(f"{header}\n{content}")

    # ── /mark-purchased ───────────────────────────────────────────────────────

    @tree.command(
        name="mark-purchased",
        description="Remove purchased cards from the buy list after a ManaPool order",
    )
    @app_commands.describe(
        cards=(
            "Comma-separated card names to remove (removes all copies FIFO). "
            "Leave blank to use quantities from the most recent /optimize or /arbitrage run."
        ),
    )
    async def cmd_mark_purchased(interaction: discord.Interaction, cards: str = "") -> None:
        from manabot.buylist import remove_purchases_fifo

        # Defer before any file I/O — even a small JSON read can add up with
        # other commands doing blocking work on the same event loop.
        await interaction.response.defer()

        if cards.strip():
            # Manual list — remove all copies of each named card, FIFO
            purchases: list[tuple[str, int]] = [
                (n.strip(), -1) for n in cards.split(",") if n.strip()
            ]
        else:
            last = await asyncio.to_thread(_load_last_cart, bot.config)
            if last is None:
                await interaction.followup.send(
                    "No recent run found. Provide card names or run `/optimize` first.",
                    ephemeral=True,
                )
                return
            # Use exact quantities from the last cart, consuming FIFO
            purchases = [(item["card_name"], item["quantity"]) for item in last]

        try:
            affected = await asyncio.to_thread(
                remove_purchases_fifo, bot.config.buylist_path, purchases
            )
        except Exception as e:
            log.exception("mark-purchased error")
            await interaction.followup.send(f"Error updating buy list: {e}", ephemeral=True)
            return

        if not affected:
            all_names = [p[0] for p in purchases]
            # Arb riders from /optimize arb_riders=True or /arbitrage are not in the
            # buy list — that's expected. Give a clearer message when the cart command
            # was arbitrage-sourced.
            last_meta_path = _last_cart_path(bot.config)
            try:
                last_meta = json.loads(last_meta_path.read_text(encoding="utf-8")) if last_meta_path.exists() else {}
            except Exception:
                last_meta = {}
            arb_hint = " (arb carts don't touch the buy list)" if last_meta.get("command") == "arbitrage" else ""
            await interaction.followup.send(
                "No matching cards found in buy list for: "
                + ", ".join(all_names[:10])
                + (f" ... and {len(all_names) - 10} more" if len(all_names) > 10 else "")
                + arb_hint
            )
            return

        # Summarise what was consumed
        total_qty = sum(int(r.get("qty_purchased", "1")) for r in affected)
        unique_cards = len({r.get("card_name", "") for r in affected})
        lines = []
        for r in affected:
            qty_purchased = int(r.get("qty_purchased", "1") or "1")
            qty_original = int(r.get("target_quantity", "1") or "1")
            partial = qty_purchased < qty_original
            lines.append(f"{r['qty_purchased']}x {r['card_name']}" + (" (partial)" if partial else ""))
        summary = (
            f"Marked **{total_qty}** cop{'y' if total_qty == 1 else 'ies'} "
            f"across **{unique_cards}** card(s) as purchased:\n"
            + "\n".join(f"  • {l}" for l in lines[:30])
            + (f"\n  ... and {len(lines) - 30} more" if len(lines) > 30 else "")
        )

        # Ping each Discord user whose entries were affected (once per unique uid).
        # Tags are stored as "user:Name,uid:SNOWFLAKE" — extract both for the message
        # so it's readable even when the Discord client hasn't loaded the mention yet.
        uid_to_name: dict[str, str] = {}
        for row in affected:
            name_tag = ""
            uid_tag = ""
            for tag in (row.get("tags") or "").split(","):
                tag = tag.strip()
                if tag.startswith("user:"):
                    name_tag = tag[5:].strip()
                elif tag.startswith("uid:"):
                    uid_tag = tag[4:].strip()
            if uid_tag and uid_tag.isdigit():
                uid_to_name.setdefault(uid_tag, name_tag or uid_tag)

        if uid_to_name:
            mention_parts = []
            for uid, name in sorted(uid_to_name.items()):
                member = interaction.guild.get_member(int(uid)) if interaction.guild else None
                if member:
                    mention_parts.append(member.mention)
                else:
                    mention_parts.append(f"<@{uid}> ({name})")
            summary += f"\n\nFYI {' '.join(mention_parts)} — your cards have been purchased."

        await interaction.followup.send(summary[:2000])

    # ── /remove-card ──────────────────────────────────────────────────────────

    @tree.command(name="remove-card", description="Remove a buy list entry you added (or any entry with force)")
    @app_commands.describe(
        card_name="Card name to remove",
        quantity="Number of copies to remove (default 1; 0 = remove all)",
        force="Remove any matching entry, not just your own",
    )
    async def cmd_remove_card(
        interaction: discord.Interaction,
        card_name: str,
        quantity: int = 1,
        force: bool = False,
    ) -> None:
        from manabot.buylist import remove_purchases_fifo

        caller_uid = str(interaction.user.id)
        uid_filter = None if force else caller_uid
        qty_to_remove = -1 if quantity <= 0 else quantity

        await interaction.response.defer()

        try:
            affected = await asyncio.to_thread(
                remove_purchases_fifo,
                bot.config.buylist_path,
                [(card_name.strip(), qty_to_remove)],
                uid_filter,
            )
        except Exception as e:
            log.exception("remove-card error")
            await interaction.followup.send(f"Error updating buy list: {e}", ephemeral=True)
            return

        if not affected:
            qualifier = "any entry" if force else "your entries"
            await interaction.followup.send(
                f"No {qualifier} found in buy list for **{card_name}**.",
                ephemeral=True,
            )
            return

        total_qty = sum(int(r.get("qty_purchased", "1")) for r in affected)
        msg = (
            f"Removed **{total_qty}x {card_name}** "
            f"({len(affected)} row(s)) from the buy list."
        )

        # If force-removed someone else's entry, ping the owner
        if force:
            other_uids = {
                tag[4:].strip()
                for row in affected
                for tag in (row.get("tags") or "").split(",")
                if tag.strip().startswith("uid:") and tag.strip()[4:] != caller_uid
            }
            if other_uids:
                mentions = " ".join(f"<@{u}>" for u in sorted(other_uids))
                msg += f"\n\nFYI {mentions} — your entry was removed by {interaction.user.display_name}."

        await interaction.followup.send(msg)

    # ── /edit-card ────────────────────────────────────────────────────────────

    @tree.command(name="edit-card", description="Edit an existing buy list entry (yours, or any with force)")
    @app_commands.describe(
        card_name="Card name to find and edit",
        quantity="New quantity (0 = keep current)",
        max_price="New max price in USD (0 = keep current)",
        condition="New minimum condition",
        set_code="New set restriction ('any' clears it); pairs with collector_number to pin a printing",
        foil="New foil preference",
        scryfall_id="New exact Scryfall id to pin one printing ('any' clears it)",
        collector_number="New collector number; pair with set_code to pin one exact printing",
        force="Edit any matching entry, not just your own",
    )
    @app_commands.choices(
        condition=[app_commands.Choice(name=c, value=c) for c in _VALID_CONDITIONS],
        foil=[app_commands.Choice(name=f, value=f) for f in _VALID_FINISHES],
    )
    async def cmd_edit_card(
        interaction: discord.Interaction,
        card_name: str,
        quantity: int = 0,
        max_price: float = 0.0,
        condition: str = "",
        set_code: str = "",
        foil: str = "",
        scryfall_id: str = "",
        collector_number: str = "",
        force: bool = False,
    ) -> None:
        from manabot.buylist import edit_buylist_entry

        if not any([quantity, max_price, condition, set_code, foil, scryfall_id, collector_number]):
            await interaction.response.send_message(
                "Nothing to change — provide at least one field to update.",
                ephemeral=True,
            )
            return

        explicit_scryfall_id = bool(scryfall_id.strip())
        scryfall_id_update: str | None = None
        if explicit_scryfall_id:
            if scryfall_id.strip().lower() in ("any", "clear"):
                scryfall_id_update = ""
            else:
                try:
                    scryfall_id_update = _parse_scryfall_id(scryfall_id)
                except ValueError as e:
                    await interaction.response.send_message(str(e), ephemeral=True)
                    return
        elif collector_number.strip() and not set_code.strip():
            await interaction.response.send_message(
                "collector_number needs set_code too, e.g. set_code=LEA collector_number=233 "
                "— together they pin one exact printing.",
                ephemeral=True,
            )
            return

        caller_uid = str(interaction.user.id)
        uid_filter = None if force else caller_uid

        await interaction.response.defer()

        if collector_number.strip() and not explicit_scryfall_id:
            from manabot.api.scryfall import ScryfallClient
            try:
                scryfall_id_update = await asyncio.to_thread(
                    _resolve_printing_id, ScryfallClient(), set_code, collector_number
                )
            except ValueError as e:
                await interaction.followup.send(str(e), ephemeral=True)
                return

        # Build CSV-field updates (None = keep current)
        allowed_sets_update = ("" if set_code.strip().lower() in ("any", "clear", "") and set_code.strip()
                                else set_code.strip().upper() if set_code.strip() else None)
        # Pinning a real scryfall_id (directly, or resolved from set_code+collector_number)
        # always clears any set restriction, even one the caller didn't touch this call —
        # a leftover allowed_sets naming a different set than the pinned printing would
        # zero out every candidate (see cmd_add_card's note on why the two are mutually
        # exclusive).
        if scryfall_id_update:
            allowed_sets_update = ""
        updates: dict[str, str | None] = {
            "target_quantity": str(quantity) if quantity > 0 else None,
            "max_price_usd": str(max_price) if max_price > 0 else None,
            "min_condition": condition if condition else None,
            "allowed_sets": allowed_sets_update,
            "foil": foil if foil else None,
            "scryfall_id": scryfall_id_update,
        }

        try:
            original = await asyncio.to_thread(
                edit_buylist_entry,
                bot.config.buylist_path,
                card_name.strip(),
                updates,
                uid_filter,
            )
        except Exception as e:
            log.exception("edit-card error")
            await interaction.followup.send(f"Error updating buy list: {e}", ephemeral=True)
            return

        if original is None:
            qualifier = "any entry" if force else "your entry"
            await interaction.followup.send(
                f"No {qualifier} found in buy list for **{card_name}**.",
                ephemeral=True,
            )
            return

        def _fmt_row(r: dict[str, str]) -> str:
            sets = r.get("allowed_sets", "")
            set_str = f" [{sets}]" if sets else ""
            sid = r.get("scryfall_id", "")
            sid_str = f" ({sid})" if sid else ""
            return (
                f"{r.get('target_quantity', '?')}x{set_str}{sid_str}"
                f"  max ${r.get('max_price_usd', '?')}"
                f"  {r.get('min_condition', '?')}"
                f"  {r.get('foil', '?')}"
            )

        # Re-read the updated row so we can show the new values
        from manabot.buylist import load_buylist as _load
        try:
            reloaded = await asyncio.to_thread(_load, bot.config.buylist_path)
            updated_items = [
                i for i in reloaded
                if i.card_name.lower() == card_name.strip().lower()
            ]
            updated_row = {
                "target_quantity": str(updated_items[0].target_quantity),
                "max_price_usd": str(updated_items[0].max_price_usd),
                "min_condition": updated_items[0].min_condition.value,
                "foil": updated_items[0].foil.value,
                "allowed_sets": ",".join(updated_items[0].allowed_sets),
                "scryfall_id": updated_items[0].scryfall_id or "",
            } if updated_items else {}
        except Exception:
            log.debug("edit-card: could not re-read updated row for display", exc_info=True)
            updated_row = {}

        msg = f"Updated **{card_name}**:\n  Before: `{_fmt_row(original)}`"
        if updated_row:
            msg += f"\n  After:  `{_fmt_row(updated_row)}`"

        # Ping the original owner if the admin edited someone else's entry
        if force and original:
            other_uids = {
                tag[4:].strip()
                for tag in (original.get("tags") or "").split(",")
                if tag.strip().startswith("uid:") and tag.strip()[4:] != caller_uid
            }
            if other_uids:
                mentions = " ".join(f"<@{u}>" for u in sorted(other_uids))
                msg += f"\n\nFYI {mentions} — your entry was edited by {interaction.user.display_name}."

        await interaction.followup.send(msg)

    # ── /check-inventory ─────────────────────────────────────────────────────

    @tree.command(
        name="check-inventory",
        description="Check if buy list cards are already in your ManaPool inventory",
    )
    @app_commands.describe(
        force_remove="Delist matched cards from inventory (qty=0) and decrement the buy list by the overlapping quantity",
    )
    async def cmd_check_inventory(interaction: discord.Interaction, force_remove: bool = False) -> None:
        await interaction.response.defer(thinking=True)
        try:
            data = await asyncio.to_thread(_check_inventory_pipeline, bot.config, force_remove)
        except Exception as e:
            log.exception("check-inventory pipeline error")
            await interaction.followup.send(f"Error: {e}")
            return

        overlaps = data["overlaps"]
        if not overlaps:
            await interaction.followup.send(
                f"No overlap — checked {data['total_checked']} buy list item(s) against "
                f"{data['inventory_count']} inventory listing(s)."
            )
            return

        color = 0xE74C3C if force_remove else 0xF1C40F
        title = f"{len(overlaps)} buy list card(s) already in inventory"
        if force_remove:
            title += " — decremented"
        embed = discord.Embed(title=title, color=color)
        embed.set_footer(text=f"Checked {data['total_checked']} buy list item(s) against {data['inventory_count']} inventory listing(s).")
        if not force_remove:
            embed.description = "Run again with `force_remove: True` to delist these and decrement the buy list by the overlapping quantity."

        lines = []
        for o in overlaps:
            match_str = ", ".join(
                f"{m['quantity']}x [{m['set_code']}] {m['condition']}/{m['finish']} ${m['price']:.2f}"
                for m in o["matches"]
            )
            lines.append(
                f"{o['card_name']} (want {o['target_quantity']}x, have {o['inventory_quantity']}x): {match_str}"
            )
        content, file = _send_as_file_or_text("\n".join(lines), "inventory_overlap.txt")
        await interaction.followup.send(**_send_kwargs(embed, content, file))

        if force_remove:
            decremented = data["decremented"]
            if decremented:
                total_qty = sum(d["qty"] for d in decremented)
                summary = "\n".join(f"  • {d['qty']}x {d['card_name']}" for d in decremented[:30])
                msg = (
                    f"Adjusted {data['removed_from_inventory']} inventory listing(s); "
                    f"decremented **{total_qty}** unit(s) across **{len(decremented)}** buy list row(s):\n{summary}"
                )
                if len(decremented) > 30:
                    msg += f"\n  ... and {len(decremented) - 30} more"
                await interaction.followup.send(msg[:2000])
            if data["removal_errors"]:
                errs = "\n".join(data["removal_errors"][:10])
                await interaction.followup.send(f"Some inventory removals failed:\n```\n{errs}\n```")

    return bot


def run_bot(config: Config) -> None:
    """Start the Discord bot. Blocks until the process is killed."""
    if not config.discord_bot_token:
        raise ValueError(
            "discord_bot_token is required. "
            "Set DISCORD_BOT_TOKEN env var or discord.bot_token in config.yaml."
        )
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s", datefmt="%H:%M:%S")
    bot = create_bot(config)
    bot.run(config.discord_bot_token)
