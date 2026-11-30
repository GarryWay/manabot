from __future__ import annotations

import logging
import time
from typing import Optional

import requests

log = logging.getLogger(__name__)

# Promo type values that indicate a non-in-universe (alternate name/universe) printing
_ALT_UNIVERSE_PROMO_TYPES = {"universesbeyond", "sourcematerial"}


class ScryfallAPIError(Exception):
    pass


def _retry_after_s(resp: requests.Response, default: float) -> float:
    try:
        return min(60.0, max(0.0, float(resp.headers.get("Retry-After", ""))))
    except ValueError:
        return default


class ScryfallClient:
    """Scryfall API client with in-memory caching and rate limiting.

    Scryfall allows ~10 requests/sec in general but only ~2/sec on its search-style
    endpoints (/cards/named among them), so those get 500 ms spacing; a 429 waits out
    Retry-After and retries. At 100 ms everywhere, the nightly name check of ~400 rows
    was refused after the first few dozen (2026-11-30).
    """
    BASE_URL = "https://api.scryfall.com"
    _MIN_DELAY = 0.1  # seconds between requests
    _SLOW_PATHS = ("/cards/named", "/cards/search", "/cards/random", "/cards/collection")
    _SLOW_DELAY = 0.5
    _429_RETRIES = 3

    def __init__(self) -> None:
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "manabot/0.1.0 (price-monitoring-bot)"})
        self._cache: dict[str, dict] = {}
        self._last_request_time: float = 0.0

    def lookup_by_name(self, name: str) -> Optional[str]:
        """Return the Scryfall ID for a card name, or None if not found.

        Tries exact match first; falls back to fuzzy. Returns the ID of the
        most iconic/default printing (Scryfall's choice).
        """
        for strategy, params in [("exact", {"exact": name}), ("fuzzy", {"fuzzy": name})]:
            try:
                data = self._get("/cards/named", params=params)
                found_id = data.get("id")
                if found_id:
                    log.debug("Resolved %r (%s match) → %s", name, strategy, found_id)
                    return found_id
            except ScryfallAPIError as e:
                if "404" in str(e):
                    continue  # try fuzzy next
                log.warning("Scryfall name lookup failed for %r: %s", name, e)
                return None
        log.warning("Could not resolve Scryfall ID for %r", name)
        return None

    def resolve_canonical_name(self, name: str, raise_errors: bool = False) -> Optional[str]:
        """Return Scryfall's own spelling for a card name query, or None if no match.

        Same exact-then-fuzzy strategy as lookup_by_name(), but returns the card's
        `name` field instead of its id — for correcting a misspelled buy list entry's
        display text without pinning it to one specific printing (name-based matching
        should keep considering every printing, same as before the fix).

        None means Scryfall has no such card. A failed lookup (not a 404) also returns
        None unless raise_errors, which re-raises it so callers can tell "no such card"
        from "couldn't check".
        """
        for strategy, params in [("exact", {"exact": name}), ("fuzzy", {"fuzzy": name})]:
            try:
                data = self._get("/cards/named", params=params)
                found_name = data.get("name")
                if found_name:
                    log.debug("Resolved %r (%s match) → %r", name, strategy, found_name)
                    return found_name
            except ScryfallAPIError as e:
                if "404" in str(e):
                    continue  # try fuzzy next
                if raise_errors:
                    raise
                log.warning("Scryfall name lookup failed for %r: %s", name, e)
                return None
        log.warning("Could not resolve a Scryfall name match for %r", name)
        return None

    def lookup_by_set_number(self, set_code: str, collector_number: str) -> Optional[str]:
        """Return the Scryfall ID for an exact (set_code, collector_number) printing.

        Set code + collector number is what's actually printed on the physical card —
        the most user-accessible way to pin one exact printing, since nothing on the
        card itself exposes a scryfall_id. Resolves via GET /cards/:code/:number, which
        is unambiguous by construction (Scryfall's own primary key for a printing).
        """
        code = set_code.strip().lower()
        number = collector_number.strip()
        if not code or not number:
            return None
        try:
            data = self._get(f"/cards/{code}/{number}")
        except ScryfallAPIError as e:
            if "404" in str(e):
                log.warning("No Scryfall card found for set=%s number=%s", code, number)
            else:
                log.warning("Scryfall set/number lookup failed for %s/%s: %s", code, number, e)
            return None
        return data.get("id")

    def get_card_metadata(self, scryfall_id: str) -> dict:
        """Fetch full card metadata for a Scryfall ID. Results are cached."""
        if scryfall_id in self._cache:
            return self._cache[scryfall_id]
        data = self._get(f"/cards/{scryfall_id}")
        self._cache[scryfall_id] = data
        return data

    def is_in_universe(self, scryfall_id: str) -> Optional[bool]:
        """Return True if this is a standard in-universe printing.

        Returns False when:
          - `flavor_name` is set (card has an alternate universe name printed on it,
            e.g. "Wild Rose Rebellion" instead of "Counterspell")
          - `promo_types` contains "universesbeyond" or "sourcematerial"

        Returns None if the metadata fetch fails — callers should treat None as
        "include with warning" rather than silently excluding.
        """
        try:
            meta = self.get_card_metadata(scryfall_id)
        except ScryfallAPIError as e:
            log.warning("Could not fetch Scryfall metadata for %s: %s", scryfall_id, e)
            return None

        if meta.get("flavor_name"):
            log.debug(
                "Excluding %s: flavor_name=%r (alternate universe name)",
                scryfall_id, meta["flavor_name"],
            )
            return False

        promo_types = set(meta.get("promo_types") or [])
        bad_types = promo_types & _ALT_UNIVERSE_PROMO_TYPES
        if bad_types:
            log.debug("Excluding %s: promo_types=%s", scryfall_id, bad_types)
            return False

        return True

    def _get(self, path: str, params: Optional[dict] = None) -> dict:
        url = f"{self.BASE_URL}{path}"
        for attempt in range(self._429_RETRIES + 1):
            self._rate_limit(path)
            try:
                resp = self._session.get(url, params=params, timeout=10)
                if resp.status_code == 429 and attempt < self._429_RETRIES:
                    wait = _retry_after_s(resp, default=2.0 * (attempt + 1))
                    log.info("Scryfall rate limit (429) on %s, waiting %.0fs", path, wait)
                    time.sleep(wait)
                    continue
                resp.raise_for_status()
            except requests.HTTPError as e:
                raise ScryfallAPIError(f"HTTP {e.response.status_code} from {url}") from e
            except requests.ConnectionError as e:
                raise ScryfallAPIError(f"Connection error fetching {url}") from e
            except requests.Timeout as e:
                raise ScryfallAPIError(f"Timeout fetching {url}") from e
            finally:
                self._last_request_time = time.monotonic()
            return resp.json()
        raise ScryfallAPIError(f"HTTP 429 from {url}")  # unreachable: the last attempt raises above

    def _rate_limit(self, path: str = "") -> None:
        delay = self._SLOW_DELAY if path.startswith(self._SLOW_PATHS) else self._MIN_DELAY
        elapsed = time.monotonic() - self._last_request_time
        if elapsed < delay:
            time.sleep(delay - elapsed)
