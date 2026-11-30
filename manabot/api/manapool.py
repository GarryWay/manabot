"""
ManaPool API client.

Field name mapping lives entirely in _parse_listing() / _parse_listing_csv().
If the API returns different field names than expected, update those two methods.
Run `python -m manabot run --verbose` after first auth to see raw response structure.
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Optional

import requests

from manabot.models import Condition, Finish, PriceListing, SellerListing, CompletedSale

log = logging.getLogger(__name__)

# Header names as specified in ManaPool OpenAPI securitySchemes
_EMAIL_HEADER = "X-ManaPool-Email"
_TOKEN_HEADER = "X-ManaPool-Access-Token"

# Mapping from ManaPool condition strings to our Condition enum.
# Update if the API uses different values.
_CONDITION_MAP: dict[str, Condition] = {
    "NM": Condition.NM,
    "Near Mint": Condition.NM,
    "LP": Condition.LP,
    "Lightly Played": Condition.LP,
    "MP": Condition.MP,
    "Moderately Played": Condition.MP,
    "HP": Condition.HP,
    "Heavily Played": Condition.HP,
    "DMG": Condition.DMG,
    "Damaged": Condition.DMG,
}

_FINISH_MAP: dict[str, Finish] = {
    "foil": Finish.FOIL,
    "nonfoil": Finish.NONFOIL,
    "non_foil": Finish.NONFOIL,
    "normal": Finish.NONFOIL,
}

_FINISH_TO_ID: dict[Finish, str] = {
    Finish.NONFOIL: "NF",
    Finish.FOIL: "FO",
    Finish.ANY: "NF",
}

_FINISH_FROM_ID: dict[str, Finish] = {
    "NF": Finish.NONFOIL,
    "FO": Finish.FOIL,
    "EF": Finish.FOIL,  # etched foil
}


class ManaPoolAPIError(Exception):
    """Raised for HTTP errors and network failures from the ManaPool API."""


class ManaPool409Error(ManaPoolAPIError):
    """Raised when the optimizer returns 409 — specific items could not be resolved.

    unresolvable_names contains the card names extracted from the 'details' array.
    """
    def __init__(self, message: str, unresolvable_names: list[str]) -> None:
        super().__init__(message)
        self.unresolvable_names = unresolvable_names


class ManaPoolQuotaExhausted(ManaPoolAPIError):
    """The optimizer's longer rate-limit window (30 calls/hour) is used up.

    Raised instead of sleeping until the window resets; callers stop exploring and
    keep the best cart found so far. reset_in_s is ManaPool's estimate, when known.
    """
    def __init__(self, message: str, reset_in_s: float | None = None) -> None:
        super().__init__(message)
        self.reset_in_s = reset_in_s


# "permin";r=3;t=20,"perhr";r=0;t=320 — remaining calls (r) and seconds until the
# window resets (t), per window. Policy (2026-11-30): 3/minute and 30/hour.
_RATELIMIT_RE = re.compile(r'"?([A-Za-z0-9_-]+)"?\s*;\s*r\s*=\s*(\d+)\s*;\s*t\s*=\s*(\d+)')


def parse_ratelimit_header(value: str | None) -> dict[str, tuple[int, int]]:
    """Parse a RateLimit header into {window: (remaining, reset_seconds)}."""
    return {m.group(1): (int(m.group(2)), int(m.group(3))) for m in _RATELIMIT_RE.finditer(value or "")}


class ManaPoolClient:
    BASE_URL = "https://manapool.com/api/v1"

    def __init__(self, email: str, token: str, use_bulk_export: bool = False) -> None:
        self.use_bulk_export = use_bulk_export
        self._session = requests.Session()
        self._session.headers.update({
            _EMAIL_HEADER: email,
            _TOKEN_HEADER: token,
        })
        # Optimizer rate-limit state from the last response: window -> (remaining,
        # monotonic time the window resets). See _post_optimizer().
        self._optimizer_limits: dict[str, tuple[int, float]] = {}
        self.optimizer_calls_made = 0

    def get_singles_prices(self) -> list[PriceListing]:
        """Fetch all in-stock singles prices. Uses bulk export if configured."""
        if self.use_bulk_export:
            return self._get_singles_bulk()
        return self._get_singles_live()

    def _get_singles_live(self) -> list[PriceListing]:
        raw = self._get("/prices/singles")
        # API wraps results in {"meta": {...}, "data": [...]}
        if isinstance(raw, dict) and "data" in raw:
            items = raw["data"]
        elif isinstance(raw, list):
            items = raw
        else:
            raise ManaPoolAPIError(
                f"Unexpected response shape from GET /prices/singles: {type(raw).__name__}. "
                f"Response: {str(raw)[:300]}. "
                f"Check your MANAPOOL_EMAIL and MANAPOOL_TOKEN credentials."
            )
        if items:
            log.debug("Raw singles response keys (first item): %s", list(items[0].keys()))
        fetched_at = datetime.now(timezone.utc)
        listings: list[PriceListing] = []
        for item in items:
            listings.extend(self._expand_listings(item, fetched_at))
        return listings

    def _get_singles_bulk(self) -> list[PriceListing]:
        """Fetch the daily gzip export for more efficient bulk pulls."""
        raw_bytes = self._get_raw("/prices/singles", headers={"Accept": "application/octet-stream"})
        fetched_at = datetime.now(timezone.utc)
        listings: list[PriceListing] = []
        with gzip.open(io.BytesIO(raw_bytes)) as f:
            reader = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8"))
            for row in reader:
                try:
                    listings.append(self._parse_listing_csv(row, fetched_at))
                except (KeyError, ValueError) as e:
                    log.warning("Skipping unparseable bulk row: %s", e)
        return listings

    # ------------------------------------------------------------------
    # Field mapping — update here if ManaPool changes its response shape
    # ------------------------------------------------------------------

    @staticmethod
    def _parse_listing(raw: dict[str, Any], fetched_at: datetime) -> PriceListing:
        """Map a raw JSON dict from GET /prices/singles to a PriceListing.

        Verified field names from live API (v0.27.0):
          price_cents        — price in cents (integer); divide by 100 for USD
          available_quantity — total quantity in stock
          set_code           — set abbreviation
          scryfall_id        — Scryfall UUID
          name               — card name

        Condition and finish field names are not yet confirmed from a live response.
        Update the lookups below once verified.
        """
        condition_str = raw.get("condition", "")
        condition = _CONDITION_MAP.get(condition_str, Condition.LP)

        finish_str = str(raw.get("finish", raw.get("foil", "nonfoil"))).lower()
        finish = _FINISH_MAP.get(finish_str, Finish.NONFOIL)

        # price_cents is the confirmed live field; fall back to price/price_usd for future changes
        price_cents = raw.get("price_cents")
        if price_cents is not None:
            price_usd = float(price_cents) / 100.0
        else:
            price_usd = float(raw.get("price", raw.get("price_usd", 0.0)))

        return PriceListing(
            scryfall_id=str(raw.get("scryfall_id") or raw.get("scryfallId") or ""),
            card_name=str(raw.get("name", raw.get("card_name", ""))),
            set_code=str(raw.get("set_code", raw.get("set", ""))).upper(),
            condition=condition,
            finish=finish,
            price_usd=price_usd,
            quantity_available=int(raw.get("available_quantity", raw.get("quantity", raw.get("qty", 0)))),
            seller_id=str(raw.get("seller_id", raw.get("sellerId", ""))),
            fetched_at=fetched_at,
        )

    @staticmethod
    def _expand_listings(raw: dict[str, Any], fetched_at: datetime) -> list[PriceListing]:
        """Expand one API aggregate row into separate condition/finish tier listings.

        ManaPool returns one row per card printing with separate price fields for
        each condition tier and finish:
          price_cents_nm        / price_cents_nm_foil        — NM copies
          price_cents_lp_plus   / price_cents_lp_plus_foil   — LP-or-better copies
          price_cents           / price_cents_foil            — any-condition copies

        A value of 0 means no copies exist at that tier/finish; only non-zero fields
        produce listings. Condition is assigned to match the tier semantics so the
        matcher's condition filter works correctly (e.g. a buyer requiring NM only
        matches the NM-tier listing).
        """
        # price_market / price_market_foil use the same cents convention as price_cents_*
        def _market(val: Any) -> Optional[float]:
            try:
                cents = float(val)
                return (cents / 100.0) if cents > 0 else None
            except (TypeError, ValueError):
                return None

        market_nonfoil = _market(raw.get("price_market"))
        market_foil = _market(raw.get("price_market_foil"))

        base = dict(
            # null for double-sided tokens; str(None) would send "None" to
            # /products/singles, which 400s the optimizer with "Invalid UUID".
            scryfall_id=str(raw.get("scryfall_id") or ""),
            card_name=str(raw.get("name", "")),
            set_code=str(raw.get("set_code", raw.get("set", ""))).upper(),
            quantity_available=int(raw.get("available_quantity", 0) or 0),
            seller_id=str(raw.get("seller_id", "")),
            fetched_at=fetched_at,
            url=str(raw.get("url", "")),
        )

        tiers: list[tuple[str, Condition, Finish]] = [
            ("price_cents_nm",           Condition.NM, Finish.NONFOIL),
            ("price_cents_lp_plus",      Condition.LP, Finish.NONFOIL),
            ("price_cents",              Condition.MP, Finish.NONFOIL),
            ("price_cents_nm_foil",      Condition.NM, Finish.FOIL),
            ("price_cents_lp_plus_foil", Condition.LP, Finish.FOIL),
            ("price_cents_foil",         Condition.MP, Finish.FOIL),
        ]

        listings: list[PriceListing] = []
        for field, condition, finish in tiers:
            cents = raw.get(field, 0) or 0
            if cents > 0:
                market = market_foil if finish == Finish.FOIL else market_nonfoil
                listings.append(PriceListing(
                    price_usd=float(cents) / 100.0,
                    condition=condition,
                    finish=finish,
                    market_price_usd=market,
                    **base,
                ))
        return listings

    @staticmethod
    def _parse_listing_csv(row: dict[str, str], fetched_at: datetime) -> PriceListing:
        """Map a CSV row from the bulk export to a PriceListing."""
        condition_str = row.get("condition", "")
        condition = _CONDITION_MAP.get(condition_str, Condition.LP)

        finish_str = row.get("finish", row.get("foil", "nonfoil")).lower()
        finish = _FINISH_MAP.get(finish_str, Finish.NONFOIL)

        return PriceListing(
            scryfall_id=row.get("scryfall_id") or row.get("scryfallId") or "",
            card_name=row.get("name", row.get("card_name", "")),
            set_code=row.get("set", row.get("set_code", "")).upper(),
            condition=condition,
            finish=finish,
            price_usd=float(row.get("price", row.get("price_usd", 0))),
            quantity_available=int(row.get("quantity", row.get("qty", 0))),
            seller_id=row.get("seller_id", row.get("sellerId", "")),
            fetched_at=fetched_at,
        )

    # ------------------------------------------------------------------
    # HTTP helpers
    # ------------------------------------------------------------------

    def _get(self, path: str, **kwargs) -> Any:
        url = f"{self.BASE_URL}{path}"
        try:
            resp = self._session.get(url, timeout=30, **kwargs)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(f"HTTP {e.response.status_code} from {url}: {e.response.text[:200]}") from e
        except requests.ConnectionError as e:
            raise ManaPoolAPIError(f"Connection error fetching {url}") from e
        except requests.Timeout as e:
            raise ManaPoolAPIError(f"Timeout fetching {url}") from e
        return resp.json()

    def get_card_ids_by_scryfall_id(self, scryfall_ids: list[str]) -> dict[str, str]:
        """GET /products/singles?scryfall_ids=... — resolve Scryfall IDs to ManaPool's card_id.

        card_id is ManaPool's own catalog identifier, required on every POST
        /buyer/optimizer cart item as of ~2026-08 (name alone is no longer enough).
        It's an mtgjson-style UUID per ManaPool's own docs ("as accepted by the
        mtgjson_uuids filter and by unique single creation") — sourced directly from
        their catalog here rather than derived, since guessing at that mapping (e.g.
        assuming it equals scryfall_id or a Scryfall oracle_id) was tried and confirmed
        wrong via live 400/409 responses.

        Despite being looked up per printing (via scryfall_id), the optimizer treats
        card_id as card-level, not printing-level: verified live by requesting 600x a
        card via one printing's card_id when that printing only had 528 in stock — the
        optimizer filled the rest from 17 other printings. "Any printings" search is
        preserved; use mtgjson_id instead of card_id if a specific printing must be pinned.

        Batches at 100 IDs per call (API max). Returns {scryfall_id: card_id}; IDs with
        no match are simply absent from the result rather than raising.
        """
        return {
            sid: entry["card_id"]
            for sid, entry in self.get_singles_by_scryfall_id(scryfall_ids).items()
            if entry.get("card_id")
        }

    def get_singles_by_scryfall_id(self, scryfall_ids: list[str]) -> dict[str, dict]:
        """GET /products/singles?scryfall_ids=... — raw catalog entry per Scryfall ID.

        Each entry carries card_id plus the printing's own set_code and number, which
        the optimizer accepts as a set_code+collector_number identifier. Unlike card_id,
        that pair pins one exact printing — verified live: 50x M10 #146 Lightning Bolt
        came back entirely from M10 #146 listings, and 600x (M10 had 373 in stock)
        409'd instead of substituting other printings the way card_id does.

        Batches at 100 IDs per call (API max). IDs with no match are absent.
        """
        if not scryfall_ids:
            return {}
        result: dict[str, dict] = {}
        unique_ids = list(dict.fromkeys(scryfall_ids))  # de-dup, keep order
        for i in range(0, len(unique_ids), 100):
            batch = unique_ids[i:i + 100]
            data = self._get("/products/singles", params={"scryfall_ids": batch})
            for entry in data.get("data", []):
                sid = entry.get("scryfall_id")
                if sid:
                    result[sid] = entry
        return result

    # ManaPool rate-limits /buyer/optimizer: 3 calls/minute and 30/hour (RateLimit-Policy
    # header, 2026-11-30). Short waits (the per-minute window) are slept through;
    # anything longer means the hourly quota is spent, and we raise
    # ManaPoolQuotaExhausted so the optimizer can stop with the best cart so far.
    _OPTIMIZER_MAX_SLEEP_S = 90.0
    _OPTIMIZER_429_RETRIES = 6
    _OPTIMIZER_429_BASE_WAIT_S = 2.0

    @property
    def optimizer_quota_remaining(self) -> int | None:
        """Fewest calls left in any optimizer rate-limit window, per the last response
        (None before the first call or if ManaPool sent no RateLimit header)."""
        if not self._optimizer_limits:
            return None
        now = time.monotonic()
        live = [r for r, reset_at in self._optimizer_limits.values() if reset_at > now]
        return min(live) if live else None

    def _record_ratelimit(self, headers) -> None:
        parsed = parse_ratelimit_header(headers.get("RateLimit") or headers.get("Ratelimit"))
        if parsed:
            now = time.monotonic()
            self._optimizer_limits = {w: (r, now + t) for w, (r, t) in parsed.items()}

    def _wait_for_optimizer_window(self) -> None:
        """Before a call: sleep through a short exhausted window, or raise
        ManaPoolQuotaExhausted if the exhausted window won't reset soon."""
        now = time.monotonic()
        waits = [reset_at - now for r, reset_at in self._optimizer_limits.values() if r <= 0 and reset_at > now]
        if not waits:
            return
        wait = max(waits)
        if wait > self._OPTIMIZER_MAX_SLEEP_S:
            raise ManaPoolQuotaExhausted(
                f"ManaPool optimizer quota used up; resets in {wait / 60:.0f} min", reset_in_s=wait,
            )
        log.info("Optimizer rate limit: waiting %.0fs for the next call", wait)
        time.sleep(wait)

    def _post_optimizer(self, url: str, payload: dict) -> requests.Response:
        """POST to the optimizer within its rate limits. Retries a 429 caused by the
        per-minute window; raises ManaPoolQuotaExhausted when the hourly one is spent,
        and requests.HTTPError for any other error status."""
        for attempt in range(self._OPTIMIZER_429_RETRIES + 1):
            self._wait_for_optimizer_window()
            resp = self._session.post(
                url, json=payload, stream=True, timeout=120,
                headers={"Accept": "application/x-ndjson"},
            )
            self._record_ratelimit(resp.headers)
            if resp.status_code != 429:
                self.optimizer_calls_made += 1
                resp.raise_for_status()
                return resp
            resp.close()
            retry_after: float | None = None
            try:
                retry_after = float(resp.headers.get("Retry-After", ""))
            except ValueError:
                pass
            if retry_after is not None and retry_after > self._OPTIMIZER_MAX_SLEEP_S:
                raise ManaPoolQuotaExhausted(
                    f"ManaPool optimizer quota used up; resets in {retry_after / 60:.0f} min",
                    reset_in_s=retry_after,
                )
            if attempt == self._OPTIMIZER_429_RETRIES:
                resp.raise_for_status()
            if self._optimizer_limits:
                continue  # the window wait at the top of the loop handles it
            wait = retry_after if retry_after is not None else self._OPTIMIZER_429_BASE_WAIT_S * (2 ** attempt)
            log.info("Optimizer rate-limited (429); retrying in %.0fs (attempt %d/%d)",
                     wait, attempt + 1, self._OPTIMIZER_429_RETRIES)
            time.sleep(min(wait, self._OPTIMIZER_MAX_SLEEP_S))
        raise AssertionError("unreachable")

    def run_optimizer(
        self,
        cart: list[dict],
        model: str = "lowest_price",
        destination_country: str = "US",
        ship_from_countries: list[str] | None = None,
        exclude_universes_beyond: bool = False,
        exclude_preorder: bool = False,
    ) -> dict:
        """POST /buyer/optimizer — streams NDJSON and returns the last (best) cart.

        The endpoint emits progressively optimized carts as newline-delimited JSON.
        We consume the full stream and return the last cart object, which represents
        the most optimized result. Stats summary lines are skipped.
        """
        url = f"{self.BASE_URL}/buyer/optimizer"
        payload: dict = {
            "cart": cart,
            "model": model,
            "destination_country": destination_country,
            "ship_from_countries": ship_from_countries if ship_from_countries is not None else ["US", "CA"],
            "include_replacement_warehouses": False,
        }
        single_filters: dict = {}
        if exclude_universes_beyond:
            single_filters["excludeUniversesBeyond"] = True
        if exclude_preorder:
            single_filters["excludePreRelease"] = True
        if single_filters:
            payload["filters"] = {"productFilters": {"singleFilters": single_filters}}

        try:
            resp = self._post_optimizer(url, payload)
        except requests.HTTPError as e:
            if e.response.status_code == 409:
                try:
                    body = e.response.json()
                    names = [
                        d["item"]["name"]
                        for d in body.get("details", [])
                        if isinstance(d, dict) and "item" in d and "name" in d["item"]
                    ]
                except Exception:
                    names = []
                raise ManaPool409Error(
                    f"HTTP 409 from optimizer: could not resolve {names or 'unknown items'}",
                    unresolvable_names=names,
                ) from e
            log.error(
                "HTTP %s from POST /buyer/optimizer — full response body: %s",
                e.response.status_code, e.response.text,
            )
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} from POST /buyer/optimizer: {e.response.text[:500]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError("Network error calling optimizer") from e

        best: dict | None = None
        for line in resp.iter_lines():
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                log.warning("Unparseable optimizer response line: %r", line[:100])
                continue
            if "stats" in data:
                continue  # skip stats summary objects
            if "cart" in data:
                best = data  # each successive cart is better; keep the last one

        if best is None:
            raise ManaPoolAPIError(
                "Optimizer returned no valid cart. "
                "Check that your cart items are available on ManaPool."
            )
        return best

    def create_pending_order(
        self,
        raw_cart: list[dict],
        shipping_address: dict | None = None,
    ) -> dict:
        """POST /buyer/orders/pending-orders — create a pending order for human review.

        raw_cart is the list of {inventory_id, quantity_selected} dicts returned
        by run_optimizer(). Creates the order in "pending" status — it does NOT
        charge or process a payment. Call purchase_order() to finalise.

        shipping_address (optional): dict with line1, city, state, postal_code, country.
        If provided, taxes are calculated against it. Required before purchase.

        Response fields: id, status, totals (subtotal_cents, shipping_cents,
        tax_cents, total_cents), order (null while pending).
        """
        url = f"{self.BASE_URL}/buyer/orders/pending-orders"
        payload: dict = {"line_items": raw_cart}
        if shipping_address:
            payload["shipping_address"] = shipping_address
        try:
            resp = self._session.post(url, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} from POST /buyer/orders/pending-orders: {e.response.text[:200]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError("Network error creating pending order") from e
        return resp.json()

    def purchase_order(
        self,
        pending_order_id: str,
        payment_method: str,
        billing_address: dict,
        shipping_address: dict,
    ) -> dict:
        """POST /buyer/orders/pending-orders/{id}/purchase — finalise a pending order.

        This charges the account and places the order. Only call after human review.

        payment_method: currently only "user_credit" is supported by the API.
        billing_address / shipping_address: dicts with line1, city, state (2-char),
        postal_code, country ("US" or "CA").

        Response: same pending-order shape with status="completed" and
        order.id set to the created buyer order ID.
        """
        url = f"{self.BASE_URL}/buyer/orders/pending-orders/{pending_order_id}/purchase"
        payload = {
            "payment_method": payment_method,
            "billing_address": billing_address,
            "shipping_address": shipping_address,
        }
        try:
            resp = self._session.post(url, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} from POST /buyer/orders/pending-orders/{pending_order_id}/purchase: {e.response.text[:200]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError("Network error purchasing order") from e
        return resp.json()

    def get_inventory_details(self, inventory_ids: list[str]) -> list[dict]:
        """GET /inventory/listings?id[]=... — resolve inventory IDs to card details.

        Returns a list of inventory_item dicts. Each has:
          id, price_cents, product.single.{name, set, condition_id, finish_id}
        Unknown IDs are silently omitted by the API.
        """
        if not inventory_ids:
            return []
        try:
            resp = self._session.get(
                f"{self.BASE_URL}/inventory/listings",
                params={"id": inventory_ids},
                timeout=30,
            )
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} from GET /inventory/listings: {e.response.text[:200]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError("Network error fetching inventory details") from e
        return resp.json().get("inventory_items", [])

    def get_pending_order(self, pending_order_id: str) -> dict:
        """GET /buyer/orders/pending-orders/{id} — fetch a pending order by ID."""
        url = f"{self.BASE_URL}/buyer/orders/pending-orders/{pending_order_id}"
        try:
            resp = self._session.get(url, timeout=30)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} from GET /buyer/orders/pending-orders/{pending_order_id}: {e.response.text[:400]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError("Network error fetching pending order") from e
        return resp.json()

    def get_seller_inventory(self, min_quantity: int = 1) -> list[SellerListing]:
        """GET /seller/inventory — all our ManaPool listings with qty >= min_quantity (cursor-paginated)."""
        items: list[SellerListing] = []
        cursor: str | None = None
        while True:
            params: dict = {"limit": 100}
            if cursor:
                params["cursor"] = cursor
            data = self._get("/seller/inventory", params=params)
            for item in data.get("inventory", []):
                if int(item.get("quantity", 0)) < min_quantity:
                    continue
                try:
                    items.append(self._parse_seller_listing(item))
                except (KeyError, ValueError) as e:
                    log.warning("Skipping unparseable seller listing: %s — %r", e, item)
            cursor = data.get("pagination", {}).get("next_cursor")
            if not cursor:
                break
        log.info("Fetched %d seller listing(s) with qty >= %d", len(items), min_quantity)
        return items

    @staticmethod
    def _parse_seller_listing(item: dict) -> SellerListing:
        single = item.get("product", {}).get("single", {})
        condition_id = single.get("condition_id", "NM")
        finish_id = single.get("finish_id", "NF")
        return SellerListing(
            inventory_id=item["id"],
            product_id=item["product"]["id"],
            # Double-sided tokens come back with scryfall_id null (seen live 2026-11-17;
            # identify them by mtgjson_id / product_id instead). Normalize to "" so the
            # str-typed field never carries None into NOT NULL DB columns.
            scryfall_id=single.get("scryfall_id") or "",
            card_name=single["name"],
            set_code=str(single.get("set", "")).upper(),
            condition=_CONDITION_MAP.get(condition_id, Condition.NM),
            finish=_FINISH_FROM_ID.get(finish_id, Finish.NONFOIL),
            language=single.get("language_id", "EN"),
            quantity=int(item.get("quantity", 0)),
            price_usd=float(item.get("price_cents", 0)) / 100.0,
            number=str(single.get("number") or ""),
            mtgjson_id=str(single.get("mtgjson_id") or ""),
        )

    def update_seller_listing_price(
        self,
        listing: "SellerListing",
        new_price_usd: float,
        quantity: int,
    ) -> None:
        """Update price/quantity for an existing seller listing.

        Prefers PUT /seller/inventory/product/mtg_single/{product_id} (exact product
        match, works for DFTs). Falls back to PUT /seller/inventory/scryfall_id/{id}
        if product_id is absent.
        """
        finish_id = _FINISH_TO_ID.get(listing.finish, "NF")
        params = {
            "language_id": listing.language,
            "finish_id": finish_id,
            "condition_id": listing.condition.value,
        }
        payload = {"price_cents": round(new_price_usd * 100), "quantity": quantity}
        if listing.product_id:
            url = f"{self.BASE_URL}/seller/inventory/product/mtg_single/{listing.product_id}"
            label = listing.product_id
        else:
            url = f"{self.BASE_URL}/seller/inventory/scryfall_id/{listing.scryfall_id}"
            label = listing.scryfall_id
        try:
            resp = self._session.put(url, params=params, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} updating seller listing {label}: {e.response.text[:200]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError(f"Network error updating seller listing {label}") from e

    def delete_seller_listing(self, listing: "SellerListing") -> None:
        """Remove a listing by setting quantity to 0 via PUT.

        ManaPool has no dedicated DELETE endpoint; setting quantity=0 removes the listing.
        Uses product_id endpoint so DFTs are targeted correctly.
        """
        self.update_seller_listing_price(listing, new_price_usd=0.15, quantity=0)

    def create_seller_listing(
        self,
        scryfall_id: str,
        condition: Condition,
        finish: Finish,
        price_usd: float,
        quantity: int,
        language: str = "EN",
    ) -> None:
        """PUT /seller/inventory/scryfall_id/{scryfall_id} — create (upsert) a listing.

        The endpoint only accepts GET, PUT, DELETE and HEAD (verified live 2026-11-17
        via OPTIONS → ``Allow: GET, PUT, DELETE, HEAD``). This used to send POST,
        which 405'd on every double-sided-token relist; PUT sets price/quantity for
        the (scryfall_id, language, finish, condition) variant whether or not we
        already list it.
        """
        finish_id = _FINISH_TO_ID.get(finish, "NF")
        url = f"{self.BASE_URL}/seller/inventory/scryfall_id/{scryfall_id}"
        params = {
            "language_id": language,
            "finish_id": finish_id,
            "condition_id": condition.value,
        }
        payload = {"price_cents": round(price_usd * 100), "quantity": quantity}
        try:
            resp = self._session.put(url, params=params, json=payload, timeout=30)
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(
                f"HTTP {e.response.status_code} creating seller listing {scryfall_id}: {e.response.text[:200]}"
            ) from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError(f"Network error creating seller listing {scryfall_id}") from e

    def get_completed_sales(
        self,
        since: Optional[datetime] = None,
    ) -> list[CompletedSale]:
        """GET /seller/orders (fulfilled) with per-order detail calls for items.

        ``since`` filters on order creation time. The detail response wraps the
        order in an ``order`` key (verified live 2026-11-04 — reading ``items`` at
        the top level silently found nothing, so no sale had ever been recorded).
        """
        sales: list[CompletedSale] = []
        n_orders = 0
        cursor: str | None = None
        while True:
            params: dict = {"limit": 50, "is_fulfilled": "true"}
            if cursor:
                params["cursor"] = cursor
            if since:
                params["since"] = since.isoformat()
            data = self._get("/seller/orders", params=params)
            for summary in data.get("orders", []):
                n_orders += 1
                try:
                    details = self._get(f"/seller/orders/{summary['id']}")
                    order = details.get("order", details)
                    for item in order.get("items", []):
                        single = item.get("product", {}).get("single")
                        if not single:
                            continue
                        condition_id = single.get("condition_id", "NM")
                        finish_id = single.get("finish_id", "NF")
                        sold_at_str = summary.get("created_at", "")
                        try:
                            sold_at = datetime.fromisoformat(sold_at_str.replace("Z", "+00:00"))
                        except (ValueError, AttributeError):
                            sold_at = datetime.now(timezone.utc)
                        sales.append(CompletedSale(
                            order_id=summary["id"],
                            scryfall_id=single.get("scryfall_id") or "",  # null for DFT tokens
                            card_name=single["name"],
                            set_code=str(single.get("set", "")).upper(),
                            condition=_CONDITION_MAP.get(condition_id, Condition.NM),
                            finish=_FINISH_FROM_ID.get(finish_id, Finish.NONFOIL),
                            quantity=int(item.get("quantity", 1)),
                            sold_price_usd=float(item.get("price_cents", 0)) / 100.0,
                            sold_at=sold_at,
                        ))
                except (KeyError, ValueError, ManaPoolAPIError) as e:
                    log.warning("Skipping order %s: %s", summary.get("id", "?"), e)
            cursor = data.get("pagination", {}).get("next_cursor")
            if not cursor:
                break
        log.info("Fetched %d fulfilled order(s) with %d single item(s)", n_orders, len(sales))
        return sales

    def _get_raw(self, path: str, headers: Optional[dict] = None) -> bytes:
        url = f"{self.BASE_URL}{path}"
        try:
            resp = self._session.get(url, timeout=60, headers=headers or {})
            resp.raise_for_status()
        except requests.HTTPError as e:
            raise ManaPoolAPIError(f"HTTP {e.response.status_code} from {url}") from e
        except (requests.ConnectionError, requests.Timeout) as e:
            raise ManaPoolAPIError(f"Network error fetching {url}") from e
        return resp.content
