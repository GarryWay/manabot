import os
from dataclasses import dataclass
from pathlib import Path

import yaml
from dotenv import load_dotenv

load_dotenv()


@dataclass
class Config:
    manapool_email: str
    manapool_token: str
    discord_webhook_url: str = ""
    discord_bot_token: str = ""
    discord_guild_id: int | None = None  # sync slash commands to this guild (instant) vs globally (up to 1h)
    buylist_path: Path = Path("data/buylist.csv")
    db_path: Path = Path("data/manabot.db")
    reports_dir: Path = Path("data/reports")
    history_db_path: Path = Path("data/price_history.db")   # daily price archive for forecasting
    history_min_price_usd: float = 0.50   # skip archiving printings priced below this (all finishes)
    scryfall_default_cards_path: Path = Path("data/scryfall_default_cards.jsonl.gz")
    use_bulk_export: bool = False
    max_price_age_days: int = 1
    trend_window_days: int = 7
    trend_threshold_pct: float = 5.0
    optimizer_over_budget_pct: float = 0.0   # allow items up to this % above max_price
    optimizer_arb_margin_pct: float = 10.0   # arb riders must be at least this % below market
    optimizer_max_cart_usd: float | None = None  # hard spending cap per run (None = no limit)
    optimizer_target_cart_usd: float | None = None  # initial build budget (leaves headroom for expansion)
    optimizer_destination: str = "US"        # shipping destination country code
    arbitrage_min_market_price_usd: float = 2.00  # NM floor below this = skip card entirely
    arbitrage_min_liquidity_sales: float = 0.0    # min sales/30d to include in arb (0 = no filter)
    arbitrage_liquidity_lookback_days: int = 60   # days to count sales for liquidity
    # Demand rules for arbitrage / arb riders (0 turns a rule off) — see arbitrage.DemandRules
    arbitrage_max_edhrec_rank: int = 2000         # card must be in EDHREC's top N
    arbitrage_min_printing_sales: int = 3         # copies of the printing+finish sold in the lookback
    arbitrage_sales_lookback_days: int = 30
    arbitrage_max_spike_pct: float = 50.0         # skip cards this far above their 60-day median market
    arbitrage_max_drop_pct: float = 20.0          # skip cards whose market fell this much in 14 days
    pricer_race_to_bottom_threshold: float = 0.20  # low_price < trend × (1 - this) = race to bottom
    pricer_race_to_bottom_min_gap_usd: float = 0.10  # ...and trend - low_price must be at least this
    pricer_schedule_hour: int = 2             # hour (local time) for daily price update job
    pricer_schedule_timezone: str = "America/Chicago"  # IANA timezone for the scheduler
    pricer_iqr_fence_factor: float = 1.5      # Tukey IQR fence multiplier for outlier removal
    pricer_min_sales_for_regression: int = 3  # minimum sales count to run regression
    pricer_max_sale_age_days: int = 90        # ignore sales data if most recent sale is older
    pricer_finish_merge_max_price_usd: float = 2.0   # pool foil+NF sales only when market < this
    pricer_finish_merge_threshold_usd: float = 1.0   # pool foil+NF sales only when prices within this
    pricer_cross_market_min_usd: float = 20.0   # cap at TCGPlayer target for cards worth at least this
    pricer_cross_market_max_mp_qty: int = 4     # ...or with at most this many competing ManaPool copies
    pricer_bounds_report_pct: float = 0.15      # report sell-rule listings this far outside min/max
    sell_rules_path: Path = Path("data/sell_rules.csv")
    catalog_cache_path: Path = Path("data/manapool_catalog.json.gz")
    tcg_cache_dir: Path = Path("data/tcgtracking")
    # schedule_cron: str | None = None  # future: APScheduler cron expression


# arbitrage: keys in config.yaml (and ARBITRAGE_<KEY> env vars) for the demand rules
_ARBITRAGE_DEMAND_KEYS = {
    "max_edhrec_rank": int,
    "min_printing_sales": int,
    "sales_lookback_days": int,
    "max_spike_pct": float,
    "max_drop_pct": float,
}


def load_config(config_path: Path | None = None) -> Config:
    """Load config from config.yaml, then overlay environment variables."""
    base: dict = {}

    path = config_path or Path("config.yaml")
    if path.exists():
        with path.open(encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}
        mp = raw.get("manapool", {})
        base["manapool_email"] = mp.get("email", "")
        base["manapool_token"] = mp.get("token", "")
        discord_cfg = raw.get("discord", {})
        base["discord_webhook_url"] = discord_cfg.get("webhook_url", "")
        if "bot_token" in discord_cfg:
            base["discord_bot_token"] = discord_cfg["bot_token"]
        if "guild_id" in discord_cfg:
            base["discord_guild_id"] = int(discord_cfg["guild_id"])
        paths = raw.get("paths", {})
        if "buylist" in paths:
            base["buylist_path"] = Path(paths["buylist"])
        if "db" in paths:
            base["db_path"] = Path(paths["db"])
        if "reports_dir" in paths:
            base["reports_dir"] = Path(paths["reports_dir"])
        if "history_db" in paths:
            base["history_db_path"] = Path(paths["history_db"])
        if "scryfall_default_cards" in paths:
            base["scryfall_default_cards_path"] = Path(paths["scryfall_default_cards"])
        history = raw.get("history", {})
        if "min_price_usd" in history:
            base["history_min_price_usd"] = float(history["min_price_usd"])
        if "sell_rules" in paths:
            base["sell_rules_path"] = Path(paths["sell_rules"])
        behavior = raw.get("behavior", {})
        if "use_bulk_export" in behavior:
            base["use_bulk_export"] = bool(behavior["use_bulk_export"])
        if "max_price_age_days" in behavior:
            base["max_price_age_days"] = int(behavior["max_price_age_days"])
        if "trend_window_days" in behavior:
            base["trend_window_days"] = int(behavior["trend_window_days"])
        if "trend_threshold_pct" in behavior:
            base["trend_threshold_pct"] = float(behavior["trend_threshold_pct"])
        optimizer = raw.get("optimizer", {})
        if "over_budget_pct" in optimizer:
            base["optimizer_over_budget_pct"] = float(optimizer["over_budget_pct"])
        if "arb_margin_pct" in optimizer:
            base["optimizer_arb_margin_pct"] = float(optimizer["arb_margin_pct"])
        if "max_cart_usd" in optimizer:
            base["optimizer_max_cart_usd"] = float(optimizer["max_cart_usd"])
        if "target_cart_usd" in optimizer:
            base["optimizer_target_cart_usd"] = float(optimizer["target_cart_usd"])
        if "destination" in optimizer:
            base["optimizer_destination"] = str(optimizer["destination"])
        if "min_market_price_usd" in optimizer:
            base["arbitrage_min_market_price_usd"] = float(optimizer["min_market_price_usd"])
        pricer = raw.get("pricer", {})
        if "race_to_bottom_threshold" in pricer:
            base["pricer_race_to_bottom_threshold"] = float(pricer["race_to_bottom_threshold"])
        if "race_to_bottom_min_gap_usd" in pricer:
            base["pricer_race_to_bottom_min_gap_usd"] = float(pricer["race_to_bottom_min_gap_usd"])
        if "schedule_hour" in pricer:
            base["pricer_schedule_hour"] = int(pricer["schedule_hour"])
        if "schedule_timezone" in pricer:
            base["pricer_schedule_timezone"] = str(pricer["schedule_timezone"])
        if "cross_market_min_usd" in pricer:
            base["pricer_cross_market_min_usd"] = float(pricer["cross_market_min_usd"])
        if "cross_market_max_mp_qty" in pricer:
            base["pricer_cross_market_max_mp_qty"] = int(pricer["cross_market_max_mp_qty"])
        if "bounds_report_pct" in pricer:
            base["pricer_bounds_report_pct"] = float(pricer["bounds_report_pct"])
        catalog_cfg = raw.get("catalog", {})
        if "cache_path" in catalog_cfg:
            base["catalog_cache_path"] = Path(catalog_cfg["cache_path"])
        arbitrage_cfg = raw.get("arbitrage", {})
        if "min_liquidity_sales" in arbitrage_cfg:
            base["arbitrage_min_liquidity_sales"] = float(arbitrage_cfg["min_liquidity_sales"])
        if "liquidity_lookback_days" in arbitrage_cfg:
            base["arbitrage_liquidity_lookback_days"] = int(arbitrage_cfg["liquidity_lookback_days"])
        for key, cast in _ARBITRAGE_DEMAND_KEYS.items():
            if key in arbitrage_cfg:
                base[f"arbitrage_{key}"] = cast(arbitrage_cfg[key])

    # Environment variables override config.yaml
    if os.getenv("MANAPOOL_EMAIL"):
        base["manapool_email"] = os.environ["MANAPOOL_EMAIL"]
    if os.getenv("MANAPOOL_TOKEN"):
        base["manapool_token"] = os.environ["MANAPOOL_TOKEN"]
    if os.getenv("DISCORD_WEBHOOK_URL"):
        base["discord_webhook_url"] = os.environ["DISCORD_WEBHOOK_URL"]
    if os.getenv("DISCORD_BOT_TOKEN"):
        base["discord_bot_token"] = os.environ["DISCORD_BOT_TOKEN"]
    if os.getenv("DISCORD_GUILD_ID"):
        base["discord_guild_id"] = int(os.environ["DISCORD_GUILD_ID"])
    if os.getenv("BUYLIST_PATH"):
        base["buylist_path"] = Path(os.environ["BUYLIST_PATH"])
    if os.getenv("DB_PATH"):
        base["db_path"] = Path(os.environ["DB_PATH"])
    if os.getenv("REPORTS_DIR"):
        base["reports_dir"] = Path(os.environ["REPORTS_DIR"])
    if os.getenv("HISTORY_DB_PATH"):
        base["history_db_path"] = Path(os.environ["HISTORY_DB_PATH"])
    if os.getenv("HISTORY_MIN_PRICE_USD"):
        base["history_min_price_usd"] = float(os.environ["HISTORY_MIN_PRICE_USD"])
    if os.getenv("SCRYFALL_DEFAULT_CARDS_PATH"):
        base["scryfall_default_cards_path"] = Path(os.environ["SCRYFALL_DEFAULT_CARDS_PATH"])
    if os.getenv("USE_BULK_EXPORT"):
        base["use_bulk_export"] = os.environ["USE_BULK_EXPORT"].lower() == "true"
    if os.getenv("MAX_PRICE_AGE_DAYS"):
        base["max_price_age_days"] = int(os.environ["MAX_PRICE_AGE_DAYS"])
    if os.getenv("TREND_WINDOW_DAYS"):
        base["trend_window_days"] = int(os.environ["TREND_WINDOW_DAYS"])
    if os.getenv("TREND_THRESHOLD_PCT"):
        base["trend_threshold_pct"] = float(os.environ["TREND_THRESHOLD_PCT"])
    if os.getenv("OPTIMIZER_OVER_BUDGET_PCT"):
        base["optimizer_over_budget_pct"] = float(os.environ["OPTIMIZER_OVER_BUDGET_PCT"])
    if os.getenv("OPTIMIZER_ARB_MARGIN_PCT"):
        base["optimizer_arb_margin_pct"] = float(os.environ["OPTIMIZER_ARB_MARGIN_PCT"])
    if os.getenv("OPTIMIZER_MAX_CART_USD"):
        base["optimizer_max_cart_usd"] = float(os.environ["OPTIMIZER_MAX_CART_USD"])
    if os.getenv("OPTIMIZER_TARGET_CART_USD"):
        base["optimizer_target_cart_usd"] = float(os.environ["OPTIMIZER_TARGET_CART_USD"])
    if os.getenv("OPTIMIZER_DESTINATION"):
        base["optimizer_destination"] = os.environ["OPTIMIZER_DESTINATION"]
    if os.getenv("PRICER_RACE_TO_BOTTOM_THRESHOLD"):
        base["pricer_race_to_bottom_threshold"] = float(os.environ["PRICER_RACE_TO_BOTTOM_THRESHOLD"])
    if os.getenv("PRICER_RACE_TO_BOTTOM_MIN_GAP_USD"):
        base["pricer_race_to_bottom_min_gap_usd"] = float(os.environ["PRICER_RACE_TO_BOTTOM_MIN_GAP_USD"])
    if os.getenv("PRICER_SCHEDULE_TIMEZONE"):
        base["pricer_schedule_timezone"] = os.environ["PRICER_SCHEDULE_TIMEZONE"]
    if os.getenv("PRICER_CROSS_MARKET_MIN_USD"):
        base["pricer_cross_market_min_usd"] = float(os.environ["PRICER_CROSS_MARKET_MIN_USD"])
    if os.getenv("PRICER_CROSS_MARKET_MAX_MP_QTY"):
        base["pricer_cross_market_max_mp_qty"] = int(os.environ["PRICER_CROSS_MARKET_MAX_MP_QTY"])
    if os.getenv("PRICER_BOUNDS_REPORT_PCT"):
        base["pricer_bounds_report_pct"] = float(os.environ["PRICER_BOUNDS_REPORT_PCT"])
    if os.getenv("SELL_RULES_PATH"):
        base["sell_rules_path"] = Path(os.environ["SELL_RULES_PATH"])
    if os.getenv("CATALOG_CACHE_PATH"):
        base["catalog_cache_path"] = Path(os.environ["CATALOG_CACHE_PATH"])
    if os.getenv("ARBITRAGE_MIN_LIQUIDITY_SALES"):
        base["arbitrage_min_liquidity_sales"] = float(os.environ["ARBITRAGE_MIN_LIQUIDITY_SALES"])
    if os.getenv("ARBITRAGE_LIQUIDITY_LOOKBACK_DAYS"):
        base["arbitrage_liquidity_lookback_days"] = int(os.environ["ARBITRAGE_LIQUIDITY_LOOKBACK_DAYS"])
    for key, cast in _ARBITRAGE_DEMAND_KEYS.items():
        env = f"ARBITRAGE_{key.upper()}"
        if os.getenv(env):
            base[f"arbitrage_{key}"] = cast(os.environ[env])

    email = base.get("manapool_email", "")

    token = base.get("manapool_token", "")
    if not email or not token:
        raise ValueError(
            "MANAPOOL_EMAIL and MANAPOOL_TOKEN are required. "
            "Set them in .env or config.yaml."
        )

    return Config(
        manapool_email=email,
        manapool_token=token,
        discord_webhook_url=base.get("discord_webhook_url", ""),
        discord_bot_token=base.get("discord_bot_token", ""),
        discord_guild_id=base.get("discord_guild_id", None),
        buylist_path=base.get("buylist_path", Path("data/buylist.csv")),
        db_path=base.get("db_path", Path("data/manabot.db")),
        reports_dir=base.get("reports_dir", Path("data/reports")),
        history_db_path=base.get("history_db_path", Path("data/price_history.db")),
        history_min_price_usd=base.get("history_min_price_usd", 0.50),
        scryfall_default_cards_path=base.get(
            "scryfall_default_cards_path", Path("data/scryfall_default_cards.jsonl.gz")
        ),
        use_bulk_export=base.get("use_bulk_export", False),
        max_price_age_days=base.get("max_price_age_days", 1),
        trend_window_days=base.get("trend_window_days", 7),
        trend_threshold_pct=base.get("trend_threshold_pct", 5.0),
        optimizer_over_budget_pct=base.get("optimizer_over_budget_pct", 0.0),
        optimizer_arb_margin_pct=base.get("optimizer_arb_margin_pct", 10.0),
        optimizer_max_cart_usd=base.get("optimizer_max_cart_usd", None),
        optimizer_target_cart_usd=base.get("optimizer_target_cart_usd", None),
        optimizer_destination=base.get("optimizer_destination", "US"),
        arbitrage_min_market_price_usd=base.get("arbitrage_min_market_price_usd", 2.00),
        arbitrage_min_liquidity_sales=base.get("arbitrage_min_liquidity_sales", 0.0),
        arbitrage_liquidity_lookback_days=base.get("arbitrage_liquidity_lookback_days", 60),
        **{f"arbitrage_{k}": base[f"arbitrage_{k}"] for k in _ARBITRAGE_DEMAND_KEYS if f"arbitrage_{k}" in base},
        pricer_race_to_bottom_threshold=base.get("pricer_race_to_bottom_threshold", 0.20),
        pricer_race_to_bottom_min_gap_usd=base.get("pricer_race_to_bottom_min_gap_usd", 0.10),
        pricer_schedule_hour=base.get("pricer_schedule_hour", 2),
        pricer_schedule_timezone=base.get("pricer_schedule_timezone", "America/Chicago"),
        pricer_cross_market_min_usd=base.get("pricer_cross_market_min_usd", 20.0),
        pricer_cross_market_max_mp_qty=base.get("pricer_cross_market_max_mp_qty", 4),
        pricer_bounds_report_pct=base.get("pricer_bounds_report_pct", 0.15),
        sell_rules_path=base.get("sell_rules_path", Path("data/sell_rules.csv")),
        catalog_cache_path=base.get("catalog_cache_path", Path("data/manapool_catalog.json.gz")),
    )
