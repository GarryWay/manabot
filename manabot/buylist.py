from __future__ import annotations

import csv
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from manabot.matcher import _normalize_name
from manabot.models import BuyListItem, Condition, Finish

if TYPE_CHECKING:
    from manabot.api.scryfall import ScryfallClient
    from manabot.api.scryfall_bulk import ScryfallBulk

log = logging.getLogger(__name__)

REQUIRED_COLUMNS = {"card_name", "target_quantity", "max_price_usd", "min_condition"}
VALID_CONDITIONS = {c.value for c in Condition}
VALID_FINISHES = {f.value for f in Finish}


def enrich_buylist(items: list[BuyListItem], scryfall_client: "ScryfallClient") -> list[BuyListItem]:
    """Resolve missing scryfall_ids via Scryfall name lookup.

    Mutates items in-place. Items that already have a scryfall_id are skipped.
    Items whose name cannot be resolved keep scryfall_id=None and will fall
    through to name-based matching in the matcher.
    """
    needs_resolution = [item for item in items if item.scryfall_id is None]
    if not needs_resolution:
        return items

    log.info("Resolving scryfall_ids for %d item(s) via Scryfall...", len(needs_resolution))
    for item in needs_resolution:
        scryfall_id = scryfall_client.lookup_by_name(item.card_name)
        if scryfall_id:
            item.scryfall_id = scryfall_id
            log.debug("Resolved %r → %s", item.card_name, scryfall_id)
        else:
            log.warning("Could not resolve Scryfall ID for %r — will use name matching", item.card_name)
    return items


_DEFAULT_FIELDNAMES = [
    "card_name", "scryfall_id", "target_quantity", "max_price_usd",
    "min_condition", "foil", "allowed_sets", "in_universe_only", "tags", "notes",
]


def append_to_buylist(path: Path, item: BuyListItem) -> None:
    """Append one item to the buylist CSV, creating the file (with header) if absent."""
    file_exists = path.exists()

    if file_exists:
        with path.open(encoding="utf-8-sig", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = list(reader.fieldnames or _DEFAULT_FIELDNAMES)
    else:
        fieldnames = _DEFAULT_FIELDNAMES
        path.parent.mkdir(parents=True, exist_ok=True)

    row: dict[str, str] = {fn: "" for fn in fieldnames}
    row.update({
        "card_name": item.card_name,
        "scryfall_id": item.scryfall_id or "",
        "target_quantity": str(item.target_quantity),
        "max_price_usd": str(item.max_price_usd),
        "min_condition": item.min_condition.value,
        "foil": item.foil.value,
        "allowed_sets": ",".join(item.allowed_sets),
        "in_universe_only": "true" if item.in_universe_only else "",
        "tags": ",".join(item.tags),
    })

    with path.open("a", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        if not file_exists:
            writer.writeheader()
        writer.writerow(row)


def _row_has_uid(row: dict[str, str], uid: str) -> bool:
    """Return True if 'uid:<uid>' appears in the row's tags field."""
    return f"uid:{uid}" in [t.strip() for t in (row.get("tags") or "").split(",")]


_PURCHASE_QTY_RE = re.compile(r"^(\d+)x?\s+(.+)$", re.IGNORECASE)


def parse_purchase_list(text: str) -> list[tuple[str, int]]:
    """Parse a pasted purchase list into (card_name, quantity) pairs.

    Entries are separated by commas or newlines, each optionally prefixed with a
    quantity ("2 Gleaming Bastion", "2x Gleaming Bastion"); an entry without one
    gets -1 (remove every copy). Names containing commas can be double-quoted,
    CSV-style, as ManaPool's order lists do: 1 "Gregor, Shrewd Magistrate".
    When the list starts with a quantity, a later piece without one is taken
    as the rest of the previous name, so an unquoted
    "1 Gregor, Shrewd Magistrate, 2 Snap" still parses.
    """
    # Split on commas/newlines outside double quotes. Not csv.reader: in
    # 1 "Gregor, Shrewd Magistrate" the quote follows the quantity, and csv only
    # honours a quote at the start of a field.
    pieces: list[str] = []
    current: list[str] = []
    in_quotes = False
    for ch in text:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch in ",\r\n" and not in_quotes:
            pieces.append("".join(current))
            current = []
            continue
        current.append(ch)
    pieces.append("".join(current))

    entries: list[list] = []  # [name, qty]
    quantity_style = False
    for raw in (p.strip() for p in pieces):
        if not raw:
            continue
        m = _PURCHASE_QTY_RE.match(raw)
        if m and int(m.group(1)) > 0:
            name, qty = m.group(2).strip(), int(m.group(1))
            if not entries:
                quantity_style = True
        elif quantity_style and entries:
            entries[-1][0] = f"{entries[-1][0]}, {raw}"
            continue
        else:
            name, qty = raw, -1
        entries.append([name, qty])
    return [(name.replace('"', "").strip(), qty) for name, qty in entries]


def _purchase_keys(name: str) -> tuple[str, str]:
    """(full, front-face) match keys for a card name."""
    return _normalize_name(name), _normalize_name(name.split("//")[0])


def remove_purchases_fifo(
    path: Path,
    purchases: list[tuple[str, int]],
    uid: str | None = None,
    unmatched: list[str] | None = None,
) -> list[dict[str, str]]:
    """Remove purchased quantities from the buylist using FIFO order.

    purchases: list of (card_name, qty_to_consume).
        qty == -1 removes every row for that card regardless of quantity.
        Duplicate card names in purchases are accumulated (except -1 wins).

    uid: if given, only rows tagged 'uid:<uid>' are eligible for removal.
        Non-matching rows for the same card name are left in place.

    Names match ignoring case, accents and punctuation; a two-faced card matches
    whether the row or the purchase names one face or both.

    unmatched: if given, the purchase names that matched no row are appended.

    Returns snapshots of every row that was fully removed or quantity-decremented,
    each augmented with a 'qty_purchased' key (str) showing how many units were
    consumed from that row. Callers can inspect the 'tags' field of returned rows
    to identify which Discord users should be notified.
    """
    if not path.exists():
        if unmatched is not None:
            unmatched.extend(dict.fromkeys(n.strip() for n, _ in purchases))
        return []

    # Build purchase_map: match key -> qty_remaining (-1 = remove all)
    purchase_map: dict[str, int] = {}
    display: dict[str, str] = {}      # key -> name as given
    front_alias: dict[str, str] = {}  # front-face key -> full key, for "A // B" purchases
    for name, qty in purchases:
        key, front = _purchase_keys(name)
        if not key:
            continue
        display.setdefault(key, name.strip())
        if front != key:
            front_alias.setdefault(front, key)
        if qty == -1 or purchase_map.get(key) == -1:
            purchase_map[key] = -1
        else:
            purchase_map[key] = purchase_map.get(key, 0) + qty

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    affected: list[dict[str, str]] = []
    new_rows: list[dict[str, str]] = []
    matched: set[str] = set()

    def _lookup(row_name: str) -> str | None:
        full, front = _purchase_keys(row_name)
        for key in (full, front, front_alias.get(full), front_alias.get(front)):
            if key and key in purchase_map:
                return key
        return None

    for row in rows:
        lower_name = _lookup(row.get("card_name", ""))
        if lower_name is None:
            new_rows.append(row)
            continue

        # uid filter: skip rows that don't belong to the specified user
        if uid is not None and not _row_has_uid(row, uid):
            new_rows.append(row)
            continue

        matched.add(lower_name)
        qty_remaining = purchase_map[lower_name]
        try:
            row_qty = max(1, int(row.get("target_quantity", "1") or "1"))
        except ValueError:
            row_qty = 1

        if qty_remaining == -1:
            # Remove all copies — don't touch purchase_map so subsequent rows also match
            snapshot = dict(row)
            snapshot["qty_purchased"] = str(row_qty)
            affected.append(snapshot)

        elif qty_remaining >= row_qty:
            # Consume this entire row
            snapshot = dict(row)
            snapshot["qty_purchased"] = str(row_qty)
            affected.append(snapshot)
            purchase_map[lower_name] -= row_qty
            if purchase_map[lower_name] <= 0:
                del purchase_map[lower_name]

        else:
            # Partial purchase — decrement this row's quantity and keep it
            snapshot = dict(row)
            snapshot["qty_purchased"] = str(qty_remaining)
            affected.append(snapshot)
            updated = dict(row)
            updated["target_quantity"] = str(row_qty - qty_remaining)
            new_rows.append(updated)
            del purchase_map[lower_name]

    if affected:
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(new_rows)

    if unmatched is not None:
        unmatched.extend(name for key, name in display.items() if key not in matched)
    return affected


def edit_buylist_entry(
    path: Path,
    card_name: str,
    updates: dict[str, str | None],
    uid: str | None = None,
) -> dict[str, str] | None:
    """Update the oldest (FIFO) matching row in the buylist.

    Matches card_name case-insensitively. If uid is provided, also requires
    'uid:<uid>' in the row's tags field.

    updates: {csv_fieldname: new_value}. None values are skipped (no change).
        Pass "" to explicitly clear a field.

    Returns a copy of the original row before edits, or None if no row matched.
    """
    if not path.exists():
        return None

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    lower_name = card_name.strip().lower()

    for i, row in enumerate(rows):
        if row.get("card_name", "").strip().lower() != lower_name:
            continue
        if uid is not None and not _row_has_uid(row, uid):
            continue

        original = dict(row)
        for field, value in updates.items():
            if value is not None and field in rows[i]:
                rows[i][field] = value

        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        return original

    return None


def coalesce_buylist(path: Path) -> list[dict[str, str]]:
    """Merge buy list rows that are duplicates in every field except target_quantity.

    Two rows are considered duplicates when every field other than
    target_quantity matches: card_name is compared via normalized text (so
    casing/punctuation differences still merge), allowed_sets/tags are
    compared as unordered sets (so field order doesn't block a merge),
    max_price_usd is compared numerically (so "8" and "8.0" match — a real
    case seen in production, where price strings written by different code
    paths didn't format identically despite being the same price),
    in_universe_only/exclude_ub are compared as booleans (so "true"/"1"/"yes"
    all match each other), and everything else is compared case-insensitively.
    This means rows tagged for different Discord users (different 'uid:' tags)
    are never merged into each other, since their tags field differs — and
    rows with genuinely different notes, price, or condition are correctly
    kept apart too.

    The first matching row (in file order) is kept — with its original
    casing/column order intact — and its target_quantity becomes the sum
    across the group. Later duplicate rows are dropped.

    After merging, rows are alphabetized by card_name (same normalized-text
    comparison used for matching duplicates, so punctuation/casing don't
    affect sort position; ties keep their prior relative order). The file
    is rewritten whenever a merge happened OR the alphabetized order differs
    from the file's current order — so a file that's already deduplicated
    but out of order still gets sorted on the next run. If nothing needs
    merging and the file is already in order, it is not rewritten at all.

    Returns one snapshot per merge group that had more than one row:
    {'card_name', 'target_quantity' (str, the new summed total), 'rows_merged' (str)}.
    """
    if not path.exists():
        return []

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    if not rows:
        return []

    _BOOLISH_FIELDS = {"in_universe_only", "exclude_ub"}

    def _signature(row: dict[str, str]) -> tuple:
        sig = []
        for fn in fieldnames:
            if fn == "target_quantity":
                continue
            value = (row.get(fn) or "").strip()
            if fn == "card_name":
                sig.append(_normalize_name(value))
            elif fn in ("allowed_sets", "tags"):
                sig.append(tuple(sorted(p.strip().lower() for p in value.split(",") if p.strip())))
            elif fn == "max_price_usd":
                try:
                    sig.append(round(float(value), 2))
                except ValueError:
                    sig.append(value.lower())  # unparseable — fall back to raw text
            elif fn in _BOOLISH_FIELDS:
                sig.append(value.lower() in {"true", "1", "yes"})
            else:
                sig.append(value.lower())
        return tuple(sig)

    def _row_qty(row: dict[str, str]) -> int:
        try:
            return max(1, int(row.get("target_quantity", "1") or "1"))
        except ValueError:
            return 1

    groups: dict[tuple, list[int]] = {}
    for i, row in enumerate(rows):
        groups.setdefault(_signature(row), []).append(i)

    merges: list[dict[str, str]] = []
    new_rows: list[dict[str, str]] = []
    emitted: set[tuple] = set()

    for i, row in enumerate(rows):
        sig = _signature(row)
        indices = groups[sig]
        if len(indices) == 1:
            new_rows.append(row)
            continue
        if sig in emitted:
            continue  # a later duplicate of a group already merged in
        emitted.add(sig)

        total_qty = sum(_row_qty(rows[j]) for j in indices)
        merged = dict(row)
        merged["target_quantity"] = str(total_qty)
        new_rows.append(merged)
        merges.append({
            "card_name": row.get("card_name", ""),
            "target_quantity": str(total_qty),
            "rows_merged": str(len(indices)),
        })

    sorted_rows = sorted(new_rows, key=lambda r: _normalize_name(r.get("card_name") or ""))

    if not merges and sorted_rows == new_rows:
        return []

    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(sorted_rows)

    return merges


def _name_ok(card_name: str, canonical: str) -> bool:
    """A buy list name is fine as Scryfall spells it, in full or front face only."""
    return card_name in (canonical, canonical.split(" // ")[0])


def _corrected_name(card_name: str, canonical: str) -> str:
    return canonical if "/" in card_name else canonical.split(" // ")[0]


# Stop checking after this many Scryfall failures in a row (rate limited or down): the
# rest would fail too, and a failure must not be reported as an unknown card name.
_MAX_CONSECUTIVE_LOOKUP_ERRORS = 5


def validate_and_fix_names(
    path: Path,
    scryfall_client: "ScryfallClient",
    bulk: "ScryfallBulk | None" = None,
) -> list[dict[str, str]]:
    """Check every buy list row's card_name against Scryfall and correct it in place
    when it doesn't match Scryfall's own spelling (e.g. a typo like "Hinnata the Dawn
    Crowned" for "Hinata, Dawn-Crowned").

    Two lookup paths, matching how the row is actually matched against listings:
      - Pinned rows (scryfall_id set): matcher stage 1 already matches by id, so a
        wrong card_name here is purely cosmetic — it's corrected to Scryfall's name
        for that exact scryfall_id. This is why a misspelled pinned row can still work
        fine end-to-end (optimizer included) despite the typo: matching never looked
        at the text.
      - Unpinned rows (name-based matching): resolved via the same exact-then-fuzzy
        strategy as ScryfallClient.lookup_by_name(), but only the name text is written
        back — scryfall_id is deliberately left blank, so the row keeps falling
        through to name-based matching (now against the corrected name) rather than
        silently pinning a printing the user never chose.

    A two-faced card ("Front // Back") may be listed by its front face alone; that and
    the full name are both accepted. A misspelled name is corrected to the front face,
    or to the full name when the row spells out both faces (a split card's front half
    can be another card's name, e.g. "Bind" vs "Bind // Liberate").

    Unpinned names are checked against the local oracle file first (bulk; no network,
    accents and case ignored); only names it doesn't know (typos, Universes Beyond
    printed names) go to the Scryfall API's fuzzy match. A failed API lookup is logged
    and skipped, never reported as unresolved; after _MAX_CONSECUTIVE_LOOKUP_ERRORS
    failures in a row the remaining rows are skipped.

    A name with no exact or fuzzy Scryfall match at all is left untouched and reported
    as 'unresolved' rather than 'corrected' — it may be for an un-cataloged card
    rather than a typo, and there's nothing to safely correct it to.

    Returns one entry per row that was changed or flagged, in file order:
      {'card_name': original text, 'new_name': corrected text (empty for unresolved),
       'scryfall_id': the row's pinned id or '', 'action': 'corrected' | 'unresolved'}.
    """
    from manabot.api.scryfall import ScryfallAPIError

    if not path.exists():
        return []

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        rows = list(reader)

    if not rows or "card_name" not in fieldnames:
        return []

    changes: list[dict[str, str]] = []
    changed = False
    errors_in_a_row = 0

    for n, row in enumerate(rows):
        card_name = (row.get("card_name") or "").strip()
        if not card_name:
            continue
        scryfall_id = (row.get("scryfall_id") or "").strip()

        canonical = None if scryfall_id or bulk is None else bulk.canonical_name(card_name)
        if canonical is None:
            try:
                if scryfall_id:
                    canonical = scryfall_client.get_card_metadata(scryfall_id).get("name")
                else:
                    canonical = scryfall_client.resolve_canonical_name(card_name, raise_errors=True)
                errors_in_a_row = 0
            except ScryfallAPIError as e:
                log.warning("Could not verify card_name %r: %s", card_name, e)
                errors_in_a_row += 1
                if errors_in_a_row >= _MAX_CONSECUTIVE_LOOKUP_ERRORS:
                    log.warning("Scryfall lookups keep failing; skipping the remaining %d row(s)",
                                len(rows) - n - 1)
                    break
                continue

        if not canonical:
            changes.append({
                "card_name": card_name, "new_name": "",
                "scryfall_id": scryfall_id, "action": "unresolved",
            })
            continue

        if not _name_ok(card_name, canonical):
            canonical = _corrected_name(card_name, canonical)
            changes.append({
                "card_name": card_name, "new_name": canonical,
                "scryfall_id": scryfall_id, "action": "corrected",
            })
            row["card_name"] = canonical
            changed = True

    if changed:
        with path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    return changes


def remove_from_buylist(path: Path, card_names: list[str]) -> int:
    """Remove all rows for the given card names (case-insensitive). Returns row count removed."""
    affected = remove_purchases_fifo(path, [(name, -1) for name in card_names])
    return len(affected)


class BuyListError(ValueError):
    pass


def load_buylist(path: Path) -> list[BuyListItem]:
    """Load and validate a buy list CSV. Raises BuyListError on any bad row."""
    if not path.exists():
        raise FileNotFoundError(f"Buy list not found: {path}")

    items: list[BuyListItem] = []
    errors: list[str] = []

    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames is None:
            raise BuyListError(f"Buy list is empty: {path}")

        missing = REQUIRED_COLUMNS - {c.strip().lower() for c in reader.fieldnames}
        if missing:
            raise BuyListError(f"Buy list is missing required columns: {', '.join(sorted(missing))}")

        for i, row in enumerate(_normalized_rows(reader), start=2):
            try:
                items.append(_parse_row(row, line=i))
            except BuyListError as e:
                errors.append(str(e))

    if errors:
        raise BuyListError("Buy list has errors:\n" + "\n".join(f"  {e}" for e in errors))

    return items


def _normalized_rows(reader: csv.DictReader) -> Iterator[dict[str, str]]:
    for row in reader:
        yield {k.strip().lower(): (v.strip() if v else "") for k, v in row.items()}


def _parse_row(row: dict[str, str], line: int) -> BuyListItem:
    card_name = row.get("card_name", "")
    if not card_name:
        raise BuyListError(f"Line {line}: card_name is empty")

    try:
        target_quantity = int(row["target_quantity"])
        if target_quantity < 1:
            raise ValueError
    except (ValueError, KeyError):
        raise BuyListError(f"Line {line} ({card_name!r}): target_quantity must be a positive integer")

    try:
        max_price_usd = float(row["max_price_usd"])
        if max_price_usd < 0:
            raise ValueError
    except (ValueError, KeyError):
        raise BuyListError(f"Line {line} ({card_name!r}): max_price_usd must be a non-negative number")

    condition_str = row.get("min_condition", "").upper()
    if condition_str not in VALID_CONDITIONS:
        raise BuyListError(
            f"Line {line} ({card_name!r}): min_condition must be one of {', '.join(sorted(VALID_CONDITIONS))}; got {condition_str!r}"
        )
    min_condition = Condition(condition_str)

    scryfall_id = row.get("scryfall_id") or None

    foil_str = (row.get("foil") or "any").lower()
    if foil_str not in VALID_FINISHES:
        raise BuyListError(
            f"Line {line} ({card_name!r}): foil must be one of {', '.join(sorted(VALID_FINISHES))}; got {foil_str!r}"
        )
    foil = Finish(foil_str)

    allowed_sets_raw = row.get("allowed_sets", "")
    allowed_sets = [s.strip().upper() for s in allowed_sets_raw.split(",") if s.strip()] if allowed_sets_raw else []

    in_universe_raw = (row.get("in_universe_only") or "").lower()
    in_universe_only = in_universe_raw in {"true", "1", "yes"}

    exclude_ub_raw = (row.get("exclude_ub") or "").lower()
    exclude_ub = exclude_ub_raw in {"true", "1", "yes"}

    tags_raw = row.get("tags", "")
    tags = [t.strip() for t in tags_raw.split(",") if t.strip()] if tags_raw else []

    return BuyListItem(
        card_name=card_name,
        target_quantity=target_quantity,
        max_price_usd=max_price_usd,
        min_condition=min_condition,
        scryfall_id=scryfall_id,
        foil=foil,
        allowed_sets=allowed_sets,
        in_universe_only=in_universe_only,
        exclude_ub=exclude_ub,
        tags=tags,
    )
