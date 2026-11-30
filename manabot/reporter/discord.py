from __future__ import annotations

import json
import logging
from datetime import datetime

import requests

from manabot.models import MatchResult, TrendDirection

log = logging.getLogger(__name__)

_TREND_ARROW = {
    TrendDirection.UP: "↑",
    TrendDirection.DOWN: "↓",
    TrendDirection.FLAT: "→",
    TrendDirection.NEW: "·",
}


def send(
    results: list[MatchResult],
    webhook_url: str,
    summary: dict,
    run_at: datetime,
    dry_run: bool = False,
) -> None:
    if not webhook_url:
        log.info("Discord webhook not configured — skipping notification.")
        return

    good_buys = [r for r in results if r.is_good_buy]
    payload = _build_payload(good_buys, summary, run_at)

    if dry_run:
        print("[dry-run] Discord payload:")
        print(json.dumps(payload, indent=2))
        return

    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
        log.info("Discord notification sent.")
    except requests.RequestException as e:
        log.warning("Discord notification failed: %s", e)


def _build_payload(good_buys: list[MatchResult], summary: dict, run_at: datetime) -> dict:
    count = summary["good_buy_count"]
    color = 0x57F287 if count > 0 else 0x95A5A6  # green or grey

    fields = []
    for r in good_buys[:5]:
        item = r.buy_list_item
        arrow = _TREND_ARROW.get(r.trend.direction, "") if r.trend else ""
        fields.append({
            "name": item.card_name,
            "value": f"${r.best_price:.2f} / max ${item.max_price_usd:.2f} {arrow}",
            "inline": True,
        })

    return {
        "embeds": [
            {
                "title": f"Manabot — {count} good {'buy' if count == 1 else 'buys'} found",
                "color": color,
                "fields": fields,
                "footer": {
                    "text": f"Checked {summary['total_checked']} cards · {run_at.strftime('%Y-%m-%d %H:%M UTC')}"
                },
            }
        ]
    }


def send_bounds_report(
    flagged: list,
    webhook_url: str,
    threshold: float,
    report_path: str = "",
    dry_run: bool = False,
) -> None:
    """Post sell-rule listings whose market price is well outside their min/max.

    flagged is a list of pricer.PriceRecommendation (see pricer.bounds_report)."""
    from manabot.pricer import format_bounds_line

    if not flagged:
        return
    if not webhook_url:
        log.info("Discord webhook not configured — skipping sell rules review notification.")
        return

    max_lines = 15
    lines = [f"• {format_bounds_line(r, threshold)}" for r in flagged[:max_lines]]
    if len(flagged) > max_lines:
        lines.append(f"…and {len(flagged) - max_lines} more")
    if report_path:
        lines.append(f"\nFull report: `{report_path}`")
    payload = {
        "embeds": [{
            "title": f"Sell rules review — {len(flagged)} listing(s) priced >{threshold:.0%} outside bounds",
            "description": "\n".join(lines)[:4000],
            "color": 0xF1C40F,
        }],
    }

    if dry_run:
        print("[dry-run] Discord payload:")
        print(json.dumps(payload, indent=2))
        return

    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
        log.info("Discord sell rules review sent.")
    except requests.RequestException as e:
        log.warning("Discord sell rules review failed: %s", e)


def send_buylist_name_report(
    changes: list[dict[str, str]],
    webhook_url: str,
    dry_run: bool = False,
) -> None:
    """Post the nightly buy list name check: names corrected to Scryfall's spelling, and
    names Scryfall couldn't resolve (those rows can't match any listing until fixed).

    changes is validate_and_fix_names()'s return value."""
    corrected = [c for c in changes if c["action"] == "corrected"]
    unresolved = [c for c in changes if c["action"] == "unresolved"]
    if not corrected and not unresolved:
        return
    if not webhook_url:
        log.info("Discord webhook not configured — skipping buy list name report.")
        return

    max_lines = 20
    lines: list[str] = []
    if unresolved:
        lines.append(f"**Not found on Scryfall ({len(unresolved)})** — fix these rows by hand:")
        lines += [f"• {c['card_name']}" for c in unresolved[:max_lines]]
        if len(unresolved) > max_lines:
            lines.append(f"…and {len(unresolved) - max_lines} more")
    if corrected:
        if lines:
            lines.append("")
        lines.append(f"**Corrected ({len(corrected)}):**")
        lines += [f"• {c['card_name']} → {c['new_name']}" for c in corrected[:max_lines]]
        if len(corrected) > max_lines:
            lines.append(f"…and {len(corrected) - max_lines} more")
    payload = {
        "embeds": [{
            "title": "Buy list name check",
            "description": "\n".join(lines)[:4000],
            "color": 0xE74C3C if unresolved else 0x3498DB,
        }],
    }

    if dry_run:
        print("[dry-run] Discord payload:")
        print(json.dumps(payload, indent=2))
        return

    try:
        resp = requests.post(webhook_url, json=payload, timeout=10)
        resp.raise_for_status()
        log.info("Discord buy list name report sent.")
    except requests.RequestException as e:
        log.warning("Discord buy list name report failed: %s", e)
