# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Git workflow

Commit directly to `main` — don't create a branch first. The user deploys straight from `main`
themselves; a feature branch just adds a manual merge step they don't want.

## Commands

```bash
# Install (editable, with test deps)
pip install -e ".[test]"

# Run all tests
python -m pytest

# Run a single test file
python -m pytest tests/test_matcher.py -v

# Run a single test by name
python -m pytest tests/test_matcher.py::test_condition_lp_fails_nm_requirement -v

# Run with coverage
python -m pytest --cov=manabot

# CLI entry points
python -m manabot --help
python -m manabot run --buylist data/buylist.csv --dry-run
python -m manabot optimize --buylist data/buylist.csv --dry-run
python -m manabot optimize --target-cart-usd 150 --max-cart-usd 250 --arb-riders
python -m manabot validate-buylist --buylist data/buylist.csv
python -m manabot validate-buylist --buylist data/buylist.csv --fix-names
python -m manabot history --card "Lightning Bolt" --days 30
python -m manabot price-update --dry-run
python -m manabot sell-rules add --set FRA --number 460 --strategy hold --min 280
python -m manabot sell-rules resolve
python -m manabot sell-rules from-inventory --min-price 20
python -m manabot history-ingest            # archive today's prices (also runs nightly)
```

## Architecture

The bot runs a linear pipeline: **Fetch → Match → Analyze → Report**. Each stage is a discrete module; `cli.py:run` is the only place that wires them together.

### Domain model (`manabot/models.py`)

All pipeline stages communicate through four dataclasses:
- `BuyListItem` — one row from the user's CSV
- `PriceListing` — one listing fetched from ManaPool
- `MatchResult` — a `BuyListItem` paired with its filtered `PriceListing` candidates
- `TrendData` — attached to a `MatchResult` by the analyzer

`Condition` supports comparison operators (`>=`, `<`, etc.) via `_CONDITION_RANK`. Always use these operators rather than raw string comparison when checking card condition.

### Pipeline stages

**`manabot/buylist.py`** — Reads the buy list CSV with `csv.DictReader` using `utf-8-sig` encoding (handles Excel BOM). Required columns: `card_name`, `target_quantity`, `max_price_usd`, `min_condition`. Optional: `scryfall_id`, `foil`, `allowed_sets`, `in_universe_only`, `tags`. Extra columns are silently ignored. `validate_and_fix_names()` corrects `card_name` typos against Scryfall: pinned rows (`scryfall_id` set) are corrected to that id's own name since matcher stage 1 already matches by id and the text is cosmetic; unpinned rows are corrected via exact/fuzzy name lookup (`ScryfallClient.resolve_canonical_name()`) without writing a `scryfall_id`, so name-based matching still considers every printing rather than getting silently pinned. For a two-faced card the front face alone is accepted; typos are corrected to the front face (to the full name if the row spells out both faces, since a split card's front half can be another card's name). Scryfall's fuzzy match also maps Universes Beyond printed names to the oracle name ("Glenn, the Voice of Calm" → "Gregor, Shrewd Magistrate"). The nightly run posts corrections and unresolvable names to the Discord webhook (`send_buylist_name_report()`). Unpinned names are checked against the local oracle file first (`ScryfallBulk.canonical_name()`, no network); only unknown names hit the API, whose `/cards/named` is limited to ~2 req/s (the client spaces those calls 500 ms and retries 429s). A failed lookup is skipped, never reported as unresolved, and 5 failures in a row end the check: on 2026-11-30, 100 ms spacing got the nightly check rate-limited and 379 real cards were reported as unresolvable. Runs nightly via `scheduler.py`, or on demand via `validate-buylist --fix-names`.

**`manabot/api/manapool.py`** — `ManaPoolClient` authenticates with `Email` + `Access-Token` headers. All API response field mapping lives in `_parse_listing()` (JSON) and `_parse_listing_csv()` (bulk export). These are the only methods to update if ManaPool's response schema changes. The API is v0.27.0 and still in active development — verify field names against a live response before assuming they're correct.

**`manabot/matcher.py`** — Five-stage filter pipeline applied to each `BuyListItem`:
1. Match by `scryfall_id` (exact) or normalized card name (`_normalize_name()`: accents folded, so "Dain" matches "Dáin"; case and punctuation dropped; no fuzzy matching — ambiguous items become `UNRESOLVED`). Two-faced listings are also indexed by their front face, and a buy list name spelling out both faces falls back to its front face. Name matching never returns tokens: callers pass `token_ids` (`scryfall_bulk.load_token_scryfall_ids()` — per-printing layout token/double_faced_token/emblem or set_type token, from the nightly `default_cards` file, ~3 s), and those listings are indexed by id only, so a row gets a token only by pinning its scryfall_id (the optimizer then sends `is_token: true`). Listings with no scryfall_id (double-sided tokens) are skipped entirely. If the default_cards file is missing, token filtering is off with a warning.
2. Filter by `allowed_sets`
3. Filter by `min_condition` (uses `Condition` comparison operators)
4. Filter by `foil`/`nonfoil`/`any`
5. In-universe filter via Scryfall metadata — degrades to `WARN_SCRYFALL_NEEDED` if `ScryfallClient` is not implemented

**`manabot/analyzer.py`** — Classifies each matched card's trend as UP/DOWN/FLAT/NEW (configurable `trend_threshold_pct`) from the nightly price history archive (`forecast.history.get_daily_low_history()`: daily lowest ManaPool ask across finishes, from `price_history.db`). Printings under `history_min_price_usd` aren't archived, so they show NEW. Only `run` uses trends (reports); `optimize` skips the analyzer.

**`manabot/db.py`** — Thin `sqlite3` wrapper (no ORM). Schema: `fetch_runs` (audit log), `price_updates`, `sales_history`, and the legacy `price_snapshots` table. On-demand commands (`run`, `optimize`, `arbitrage`, and their Discord equivalents) no longer write snapshots (removed 2026-11-30): inserting all ~470k ManaPool listings per run took ~40 minutes on a large manabot.db, and price history now comes from the nightly archive. Nothing writes `price_snapshots` any more; `insert_listings()` remains only for tests/legacy data.

**`manabot/reporter/`** — Four independent reporters all accept `list[MatchResult]`:
- `terminal.py` — Rich table; pass `Console(file=StringIO(), width=200)` in tests to capture output
- `html.py` — Jinja2 template at `manabot/templates/report.html.j2`; self-contained HTML (inline CSS)
- `csv_report.py` — machine-readable summary
- `discord.py` — webhook POST; `dry_run=True` prints payload instead of sending

### Config

`manabot/config.py` loads `config.yaml` first, then overlays environment variables. Required: `MANAPOOL_EMAIL`, `MANAPOOL_TOKEN`. Copy `.env.example` → `.env` to configure.

### Cart optimizer (`manabot/optimizer.py`)

The `optimize` command maximizes **net value** = Σ(max_price_usd × qty) − total_cart_cost, rather than minimizing cost as ManaPool's own optimizer does.

Key design choices:
- **Printing selection**: `build_request_items()` picks the cheapest valid listing's `set_code` to constrain the optimizer to the right printing. In-universe filtering has already happened in the matcher; the optimizer just picks which seller to use.
- **Scoring**: Cart net value uses the optimizer's returned totals (subtotal + shipping + fees). Item-level decisions use each cart line's *real* price: the optimizer returns only `inventory_id` + quantity per line, and `_attach_actual_costs()` prices them via `GET /inventory/listings` (not under the optimizer's rate limit), matching lines to items by pinned scryfall_id, else card name (front face). Falls back to pre-fetched estimates if that lookup fails.
- **Search (call-budgeted, 2026-11-30)**: ManaPool allows 30 optimizer calls/hour and 3/minute, and one call can take minutes, so there's no iteration count: each run spends up to `OPTIMIZER_CALLS_PER_RUN` (30) calls, stopping early when ManaPool reports the hourly quota spent (`ManaPoolQuotaExhausted`; the best cart so far is returned) or nothing is left to try, or after `_MAX_STALE_CALLS` (6) calls in a row without an improvement. Each rejected trial is logged at INFO. After the baseline, `_search()` loops, one batch per call: (1) over the cap → drop the worst value-per-dollar cards; (2) prune → drop losers (cost > value before shipping) plus marginal cards (net < average shipping per seller) together, falling back to losers only, then the weaker half; pruned marginal cards return to the pool once, since they may have been riding free with an in-cart seller; (3) expand → add as many pool cards (budget overflow + `expansion_pool`) as fit the cap's headroom, budgeting half a seller's shipping each; a failed batch retries only its cards that beat a full seller's shipping, then batches halve and admit only cards that can cover a new seller's shipping alone (or were pruned from this cart) — the 2026-11-30 live run burned 24 calls adding $0.85 arbitrage riders one at a time; (4) swap (at the cap) → trade the weakest cards for better pool cards with the freed money. Neither `/prices/singles` nor the optimizer response identifies sellers, so shipping attribution comes only from validation calls; free riders are found because a card landing with an in-cart seller adds no shipping. Calls used are reported as `CartResult.optimizer_calls` (CLI + Discord).
- **Over-budget threshold**: Items priced above `max_price_usd × (1 + over_budget_pct%)` are excluded before the first optimizer call.
- **Optimizer request format**: `type: "mtg_single"` with `name`, `card_id`, `set_code` (only when `allowed_sets` set), `condition_ids` (all conditions ≥ min_condition), `finish_ids` (`NF`/`FO`/both), `quantity_requested`. As of ~2026-08 the API requires one of `card_id`/`mtgjson_id`/`set_code`+`collector_number` per item (`name` alone stopped being enough — confirmed via `git log` that `_build_optimizer_payload()` hadn't changed since 2026-06-25, and confirmed live by resending a bare-`name` payload from a local `.env`-configured client on 2026-08-16, which still 400s identically — this is ManaPool-side, not a manabot regression). `card_id` is resolved via `ManaPoolClient.get_card_ids_by_scryfall_id()` — `GET /products/singles?scryfall_ids=...`, batched at 100/call, keyed by the pre-fetched listing's `scryfall_id`. This is ManaPool's own catalog identifier (an mtgjson-style UUID per their docs), sourced directly from their API rather than derived/guessed — two earlier guesses (scryfall_id itself, then a Scryfall oracle_id) were both tried and disproven via live 400/409 responses before landing on this.
  - **`card_id` does NOT pin to one printing** — verified live: requesting 600× Lightning Bolt with `card_id` from one specific printing (528 in stock) still fulfilled all 600, sourced across 18 different sets. This matches the API docs literally: "any interchangeable printing of it may be substituted." The `scryfall_id` used to resolve `card_id` only determines *which card* gets requested, not which printing gets bought — "Any printings" search is fully preserved, unlike `mtgjson_id` (documented separately as the field that pins one specific printing).
  - **Pinned rows (`scryfall_id` set) send `set_code` + `collector_number` instead of `card_id`** — the printing's own set/number from the same `/products/singles` lookup (`ManaPoolClient.get_singles_by_scryfall_id()`). Verified live 2026-10-02: 50× M10 #146 Lightning Bolt came back entirely from M10 #146 listings, and 600× (373 in stock) returned 409 rather than substituting. `/products/singles` does not return `mtgjson_id`, so that pair is the available printing pin. This applies to forced cards too (force is just a margin bypass keyed on `card_name`).
  - `optimizer._resolve_card_ids()` does the resolution inside `find_best_cart()` (skips items that already carry a `card_id`, e.g. from arbitrage candidates); items with no resolvable card_id are dropped with a warning rather than sent unidentified, since one bad item 400s the whole request.
- **Forced cards** (`--force-card` / Discord `force_cards`) bypass the margin filter and Phase 2 removal, keyed on exact `card_name`. `resolve_forced_cards()` runs before the listings fetch: a forced name not on the buy list stops the run (Discord shows it and suggests `force_off_list: True`; CLI `--force-off-list`). With the override, each off-list name is corrected via Scryfall (front face for DFCs) and added as an in-memory row — `force_condition` / `--force-condition` (default MP), any printing/finish, `max_price_usd` 0, tagged `forced-off-list` — never written to the buy list file. Forced items skip the price cap via `build_request_items(ignore_price_cap=True)`. Reported net value / profitability (Discord embed, CLI summary) excludes forced cards via `split_forced_value()` — forced value and estimated cost come out, shipping/fees stay in — so forced (especially $0-value off-list) cards don't make a good cart look unprofitable. The optimizer's own accept/reject comparisons are deltas, so forced cards already cancel out there. `parse_forced_cards()` accepts a decklist-style quantity prefix (`2 Mystic Gate`, `2x Mystic Gate`) that overrides the row's `target_quantity` for that run only; set, foil, and condition always come from the buy list row.
- `ManaPoolClient.run_optimizer()` streams NDJSON, skips stats lines, returns the last cart object (most optimized).
- **Rate limit**: `ManaPoolClient._post_optimizer()` reads the `RateLimit` header (`"permin";r=..;t=..,"perhr";r=..;t=..`). It sleeps through a short wait (≤ 90 s, the per-minute window) and raises `ManaPoolQuotaExhausted` instead of a longer one (the hourly window), before sending when the header already says it's spent, or on a 429 whose `Retry-After` is long. Optimizer calls are strictly sequential (the old parallel bisect removal drew ~230 429s on 2026-11-30 and was removed).
- Arbitrage (`find_candidates()`) skips listings with no scryfall_id (double-sided tokens, which the name-based `is_token()` misses), and non-playable sets (WC gold borders, Un-sets).
- **Arbitrage demand rules** (`arbitrage.DemandRules`, built from config by `demand_rules()`; used by `arbitrage` and optimize arb riders, CLI and Discord): the goal is cards that flip easily, and without them ~75% of candidate cards (2026-12-30) ranked past EDHREC #2000, with the deepest discounts on hard-to-resell obscurities, which the optimizer's margin-per-dollar ranking picked first. A candidate must be in EDHREC's top `arbitrage_max_edhrec_rank` (2000; `ScryfallBulk.edhrec_rank()`, oracle file). From the price history archive (`forecast/signals.py`): its exact printing+finish must have sold ≥ `arbitrage_min_printing_sales` (3) in `arbitrage_sales_lookback_days` (30; foil counts etched), and the card-level market (lowest ManaPool market across printings/finishes, per day) must not be > `arbitrage_max_spike_pct` (50%) above its 60-day median or have fallen > `arbitrage_max_drop_pct` (20%) in 14 days. Trend rules need ≥ 14 archived days for the card; the archive rules are skipped with a warning when the archive is missing or its latest ManaPool day is > 3 days old. 0 turns a rule off (config.yaml `arbitrage:` section or `ARBITRAGE_<KEY>` env vars). These are interim, rule-based stand-ins for forecasting plan Phase 4.

Config keys: `optimizer_over_budget_pct` (default 0.0; buy list cards — CLI/Discord `margin_pct` is its negation), `optimizer_arb_margin_pct` (default 10.0; arb riders must be this % below market — `find_candidates(min_discount_pct=...)`; CLI `--arb-margin-pct`, Discord `arb_margin_pct`, blank = config), `optimizer_destination` (default "US"). All overridable via env vars. (`optimizer_max_iterations` / `--max-iterations` were removed with the call-budgeted search.)

### Seller pricer (`manabot/pricer.py`, `manabot/sell_rules.py`)

`compute_price()` decides each listing's price; the module docstring has the full algorithm. In order: a ManaPool signal (beat the low, or hold at the sales-regression projection when the low is a race to the bottom), then a **TCGPlayer cap**, then the $0.15 hard floor, then the listing's **sell rule**. There is deliberately no cost basis / margin / cost floor (removed 2026-11-04): the user sells cards they no longer use to fund the hobby, so the goal is best sale value and purchase price is irrelevant. `sales_history` records our own sales (`get_completed_sales()`, synced in `run_pricing_update()` with a 14-day lookback) as realized-price data only.
- **TCGPlayer cap**: applies when the price is ≥ `pricer_cross_market_min_usd` ($20) or ManaPool has ≤ `pricer_cross_market_max_mp_qty` (4) competing copies. It caps the price at TCG low − $0.01, or at TCG market when TCG low is a race to the bottom (same `_is_race_to_bottom` guard). It only ever lowers the price, and only for English listings. Data comes from TCGTracking (`get_sku()` matches the SKU's `lng`; each product has one SKU per condition/finish/language).
- The ManaPool catalog's `low_price` / `available_quantity` **exclude our own listings** (verified 2026-10-02: our $300 listing sat under a catalog low of $429), so `available_quantity` is competitor stock as-is.
- **Sell rules**: one CSV row per printing (`data/sell_rules.csv`, gitignored like the buy list; see `sell_rules.csv.example`). Rows are matched by `mtgjson_id` (unique per double-sided token pairing) or else `scryfall_id`, with optional condition/finish; the most specific row wins. `aggressive` skips both race-to-bottom guards and always applies the TCG cap; `hold` keeps the current price. `min`/`max` clamp the price; only the hard floor beats them. `unclamped_price_usd` keeps what the strategy would have set (for `hold`, the balanced price), and `bounds_report()` flags listings whose unclamped price is more than `pricer_bounds_report_pct` (15%) outside min/max. The scheduler writes those to `reports_dir/sell_rules_review_<date>.csv` and posts them to the Discord webhook; `price-update` prints them and writes the CSV.
- **Double-sided token relist** (`apply_double_sided_upgrades()`): a token DFT is relisted as a single face only when that face is worth more, and always onto the face's exact printing. Faces are resolved only through the listing's compound number (`parse_dft_number()`: `3-11` same set, `12-TFRA-5` cross-set) in the catalog's number index, and the record's name must match a face. There is deliberately no name-based fallback (token sheets reuse names across printings); an unresolvable listing is skipped with a warning. ManaPool returns `scryfall_id` null for DFT listings (parsed as `""`); creates go through `PUT /seller/inventory/scryfall_id/{id}` (POST is 405).
- `sell-rules add|resolve|from-inventory` fill in the ids from set code + collector number. Our own seller inventory is checked first, because it carries ManaPool's `mtgjson_id` and handles compound DFT numbers like `2-7`; otherwise Scryfall's `/cards/:set/:number` lookup is used.

### Price history archive (`manabot/forecast/history.py`)

Training data for price forecasts — roadmap in `docs/forecasting_plan.md` (Phase 0 done; models not built yet). Its own SQLite file, `history_db_path` (`data/price_history.db`), not manabot.db. Nightly it archives Scryfall `default_cards` (gzipped JSONL, kept at `scryfall_default_cards_path`; `as_of` = the bulk file's `updated_at` date) into `printings` + `scryfall_daily`, and the ManaPool catalog (`as_of` = file download date, UTC) into `manapool_daily` + `manapool_sales`. Prices are integer cents; printings below `history_min_price_usd` in every finish get no daily rows. `ingest_runs` makes each (source, as_of) idempotent (`--force` re-ingests). The catalog's `recent_sales` is capped at the 20 most recent per variant, so `manapool_sales` (deduped via its composite primary key) is only complete from the first archive date onward. ManaPool's `price_market` is null for many high-end printings — use Scryfall's `usd` for market.

Scryfall's bulk index lists only `jsonl_download_uri` now (plain `download_uri` vanished after 2026-07-27, the last successful download; production ran on the stale file until 2026-11-04); `download_oracle_cards()` converts the JSONL to the JSON array `ScryfallBulk` loads.

### Scheduler (`manabot/scheduler.py`)

`schedule_daily_price_update()` is the real, implemented scheduler (requires `apscheduler`) — one daily APScheduler cron job (configurable hour + timezone) that runs, in order: seller inventory price update (`pricer.py`, plus the sell-rules bounds report), price history archive (reuses the catalog the price update just downloaded), buy list name validation (`validate_and_fix_names()`), then buy list coalesce (`coalesce_buylist()` — merges duplicate rows). Name validation runs before coalesce so a correction that makes two rows identical gets merged the same night. `schedule_run()` is an unrelated legacy stub that still raises `NotImplementedError` — don't confuse the two.

### Not implemented

- Ordering — ManaPool's API can't create orders, so the optimizer only reports the cart (`--submit-cart`, the pending-order client methods and `order-info` were removed 2026-11-30)

### Testing

All HTTP calls are mocked with the `responses` library — no real API calls in tests. The `tests/fixtures/` directory contains `sample_buylist.csv` and `sample_prices.json` used across multiple test files. DB tests use SQLite `":memory:"` connections.
