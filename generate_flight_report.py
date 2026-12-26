"""Generate static HTML reports from best_direct.json for Netlify deployment."""

from __future__ import annotations

import html
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fli.core import google_flights_url
from tracker_config import (
    DISPLAY_TIMEZONE,
    FLIGHTS_JSON,
    HEATMAP_THRESHOLDS,
    INTERNATIONAL_REGIONS,
    MAX_FARE_GROUPS_PER_REGION,
    MAX_TIMES_PER_GROUP,
    OUTPUT_JSON,
    PREMIUM_DEAL_DESTINATIONS,
    PREMIUM_DEAL_ORIGINS,
    PREMIUM_DEAL_OUTPUT_JSON,
    PREMIUM_DEALS_JSON,
    PRIOR_PRICES_JSON,
    REGIONS,
    SITE_URL,
    is_current_travel_date,
)
from tracker_io import atomic_write_json, atomic_write_text

_DOMESTIC_AIRPORTS = {
    dest["airport"] for dest in PREMIUM_DEAL_DESTINATIONS if dest.get("type") == "domestic"
}

_DISPLAY_TZ = ZoneInfo(DISPLAY_TIMEZONE)


def format_display_timestamp(instant: datetime) -> str:
    """Format an instant for the public site in the tracker home timezone."""
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=timezone.utc)
    local = instant.astimezone(_DISPLAY_TZ)
    return local.strftime("%a, %b %d, %Y at %I:%M %p %Z")


def resolve_last_updated(source_path: str | None = None) -> tuple[str, str]:
    """Return display label and ISO-8601 UTC for a data file's last update."""
    if source_path and os.path.exists(source_path):
        instant = datetime.fromtimestamp(os.path.getmtime(source_path), tz=timezone.utc)
    else:
        instant = datetime.now(timezone.utc)
    return format_display_timestamp(instant), instant.isoformat()


def is_valid_deep_booking_url(url: str | None) -> bool:
    """Return whether URL is a Google Flights itinerary deep link (tfs= booking page)."""
    if not url:
        return False
    cleaned = str(url).strip()
    return cleaned.startswith("https://") and "tfs=" in cleaned


def _premium_deal_sort_value(deal: dict) -> float:
    price = deal.get("price")
    if price is not None:
        return float(price)
    points = deal.get("points")
    if points is not None:
        return float(points) * 0.0125
    return float("inf")


def _premium_deal_rank_tier(deal: dict) -> int:
    has_cash = deal.get("hasCashPrice") if "hasCashPrice" in deal else deal.get("price") is not None
    deep_url = deal.get("booking_url") or ""
    search_url = deal.get("google_flights_url") or ""
    if has_cash and is_valid_deep_booking_url(deep_url):
        return 0
    if has_cash:
        return 1
    if deal.get("points") is not None and (search_url or deep_url):
        return 2
    return 3


def deal_sort_key(deal: dict) -> tuple[int, float]:
    """Sort key: bookable cash first, then best value within tier."""
    return (_premium_deal_rank_tier(deal), _premium_deal_sort_value(deal))


ALPINE_CORE = "https://cdn.jsdelivr.net/npm/alpinejs@3.14.9/dist/cdn.min.js"
ALPINE_COLLAPSE = "https://cdn.jsdelivr.net/npm/@alpinejs/collapse@3.14.9/dist/cdn.min.js"


def _parse_datetime(dt_str: str) -> datetime | None:
    if not dt_str:
        return None
    try:
        if "T" in dt_str:
            return datetime.fromisoformat(dt_str)
        return datetime.strptime(dt_str, "%Y-%m-%d")
    except (ValueError, TypeError):
        return None


def format_date(dt_str: str) -> str:
    dt = _parse_datetime(dt_str)
    if dt is None:
        return "—"
    return dt.strftime("%a, %b %d")


def format_datetime(dt_str: str) -> str:
    dt = _parse_datetime(dt_str)
    if dt is None:
        return "—"
    return dt.strftime("%a, %b %d, %I:%M %p")


def format_chart_date(dt_str: str) -> str:
    dt = _parse_datetime(dt_str)
    if dt is None:
        return "—"
    return dt.strftime("%a %b %d")


def priced_flights(flights: list[dict]) -> list[dict]:
    return [f for f in flights if f.get("price") is not None]


def drop_expired_flights(flights: list[dict], *, today: datetime | None = None) -> list[dict]:
    """Drop economy rows whose outbound date has already passed."""
    kept: list[dict] = []
    for flight in flights:
        out_date = flight.get("out_date") or flight.get("outDate") or ""
        if is_current_travel_date(out_date, today=today):
            kept.append(flight)
    return kept


def drop_expired_premium_deals(deals: list[dict], *, today: datetime | None = None) -> list[dict]:
    """Drop premium deals whose outbound date has already passed."""
    kept: list[dict] = []
    for deal in deals:
        out_date = deal.get("out_date") or deal.get("outDate") or ""
        if is_current_travel_date(out_date, today=today):
            kept.append(deal)
    return kept


def compute_max_price(all_results: dict[str, list[dict]]) -> int:
    prices = [f["price"] for flights in all_results.values() for f in priced_flights(flights)]
    if not prices:
        return 1500
    return max(1500, int((max(prices) + 49) // 50 * 50))


def load_prior_prices() -> dict[str, int]:
    if not os.path.exists(PRIOR_PRICES_JSON):
        return {}
    try:
        with open(PRIOR_PRICES_JSON, encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): int(v) for k, v in data.items() if v is not None}


def save_prior_prices(all_results: dict[str, list[dict]]) -> None:
    """Snapshot today's lowest fare per region for next-run price-drop badges."""
    snapshot: dict[str, int] = {}
    for region_name, flights in normalized_results(all_results).items():
        priced = priced_flights(flights)
        if priced:
            snapshot[region_name] = int(min(priced, key=lambda row: row["price"])["price"])
    os.makedirs(os.path.dirname(PRIOR_PRICES_JSON), exist_ok=True)
    atomic_write_json(PRIOR_PRICES_JSON, snapshot)


def is_weekend_escape(out_date: str, ret_date: str, region_name: str) -> bool:
    """Domestic Wed–Fri depart / Sat–Sun return; international passes through."""
    if REGIONS.get(region_name, {}).get("type") != "domestic":
        return True
    try:
        out_dt = datetime.strptime(out_date[:10], "%Y-%m-%d")
        ret_dt = datetime.strptime(ret_date[:10], "%Y-%m-%d")
    except (ValueError, TypeError):
        return False
    return out_dt.weekday() in (2, 3, 4) and ret_dt.weekday() in (5, 6)


def get_base_html_head(
    title: str, description: str, *, extra_scripts: list[str] | None = None
) -> list[str]:
    scripts = extra_scripts or []
    head = [
        "<!DOCTYPE html>",
        "<html lang='en'>",
        "<head>",
        "    <meta charset='UTF-8'>",
        "    <meta name='viewport' content='width=device-width, initial-scale=1.0'>",
        f"    <title>{html.escape(title)}</title>",
        f"    <meta name='description' content='{html.escape(description)}'>",
        "    <link rel='manifest' href='manifest.json'>",
        "    <meta name='apple-mobile-web-app-capable' content='yes'>",
        "    <meta name='apple-mobile-web-app-status-bar-style' content='black-translucent'>",
        "    <link rel='apple-touch-icon' href='apple-touch-icon.png'>",
        "    <link rel='preconnect' href='https://cdn.tailwindcss.com'>",
        "    <link rel='preconnect' href='https://cdn.jsdelivr.net'>",
        "    <link rel='preconnect' href='https://images.unsplash.com'>",
        "    <script src='https://cdn.tailwindcss.com'></script>",
        f"    <script defer src='{ALPINE_COLLAPSE}'></script>",
        f"    <script defer src='{ALPINE_CORE}'></script>",
        "    <link rel='preconnect' href='https://fonts.googleapis.com'>",
        "    <link rel='preconnect' href='https://fonts.gstatic.com' crossorigin>",
        "    <link href='https://fonts.googleapis.com/css2?family=Roboto:wght@400;500;700&display=swap' rel='stylesheet'>",
        "    <style>",
        "        :root {",
        "            --brand-primary: #1F2A37;",
        "            --brand-primary-hover: #374151;",
        "            --accent-interactive: #1A73E8;",
        "            --accent-interactive-hover: #1557B0;",
        "            --accent-interactive-muted: #E8F0FE;",
        "            --accent-interactive-border: #AECBFA;",
        "            --price-positive: #188038;",
        "            --earn-badge: #137333;",
        "            --deal-badge-bg: #D1FAE5;",
        "            --deal-badge-text: #065F46;",
        "            --best-value-bg: #ECFDF5;",
        "            --best-value-border: #A7F3D0;",
        "            --best-value-text: #047857;",
        "            --heatmap-low: #188038;",
        "            --heatmap-mid: #F9AB00;",
        "            --heatmap-high: #D93025;",
        "            --text-primary: #111827;",
        "            --text-secondary: #6B7280;",
        "            --text-muted: #9CA3AF;",
        "            --text-color: var(--text-primary);",
        "            --surface-page: #F9FAFB;",
        "            --surface-card: #FFFFFF;",
        "            --surface-muted: #F3F4F6;",
        "            --border-default: #E5E7EB;",
        "            --surface: var(--surface-card);",
        "            --background: var(--surface-page);",
        "            --success: #188038;",
        "            --warning: #F9AB00;",
        "            --warning-text: #111827;",
        "            --font-family-sans-serif: 'Roboto', system-ui, sans-serif;",
        "            --button--primary-background-color: var(--accent-interactive);",
        "            --button--primary-border: 2px solid var(--accent-interactive);",
        "            --button--primary-color: #ffffff;",
        "            --button--primary--hover-background-color: var(--accent-interactive-hover);",
        "            --button--primary--hover-border: 2px solid var(--accent-interactive-hover);",
        "            --button--primary--hover-box-shadow: 0px 4px 12px rgba(26, 115, 232, 0.25);",
        "        }",
        "        body { font-family: var(--font-family-sans-serif); -webkit-font-smoothing: antialiased; letter-spacing: -.01em; background: var(--background); color: var(--text-color); overflow-x: hidden; }",
        "        .skip-link { position: absolute; left: -9999px; top: auto; width: 1px; height: 1px; overflow: hidden; z-index: 100; }",
        "        .skip-link:focus { position: fixed; top: 12px; left: 12px; width: auto; height: auto; padding: 12px 20px; background: var(--accent-interactive); color: #fff; font-weight: 700; font-size: 14px; border-radius: 8px; box-shadow: 0 4px 12px rgba(26,115,232,0.35); text-decoration: none; }",
        "        .hero-section {",
        "            position: relative; overflow: hidden;",
        "            background-image: linear-gradient(to right, rgba(249,250,251,0.97) 20%, rgba(249,250,251,0.55) 100%),",
        "                url('https://images.unsplash.com/photo-1436491865332-7a61a109cc05?auto=format&fit=crop&w=1600&q=70');",
        "            background-size: cover; background-position: center;",
        "        }",
        "        h1, .page-header { font-weight: 700; font-size: 48px; line-height: 1.2; color: var(--brand-primary); margin-bottom: 20px; letter-spacing: -0.02em; }",
        "        @media (max-width: 640px) { h1, .page-header { font-size: 40px; } }",
        "        p.hero-text { font-size: 20px; line-height: 1.6; color: var(--text-color); opacity: 0.85; margin-bottom: 24px; }",
        "        .dt-btn-primary {",
        "            background: var(--button--primary-background-color); border: var(--button--primary-border);",
        "            color: var(--button--primary-color); border-radius: 40px; font-weight: 700;",
        "            padding: 12px 32px; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;",
        "            text-decoration: none; text-transform: uppercase; letter-spacing: 1px; font-size: 14px; transition: all .3s ease;",
        "        }",
        "        .dt-btn-primary:hover {",
        "            background: var(--button--primary--hover-background-color);",
        "            box-shadow: var(--button--primary--hover-box-shadow); transform: translateY(-2px); color: #fff;",
        "        }",
        "        .btn-accent {",
        "            background: var(--accent-interactive); color: #fff; font-weight: 700; border-radius: 8px;",
        "            padding: 12px 24px; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;",
        "            transition: background .2s ease;",
        "        }",
        "        .btn-accent:hover { background: var(--accent-interactive-hover); color: #fff; }",
        "        .price-text { font-weight: 500; font-size: 32px; color: var(--price-positive); display: flex; justify-content: flex-end; }",
        "        .price-points { font-weight: 500; font-size: 14px; color: var(--brand-primary); margin-top: 4px; text-align: right; }",
        "        .earn-badge { color: var(--earn-badge); }",
        "        .card-container { border-radius: 12px; box-shadow: 0 10px 40px -10px rgba(31, 42, 55, 0.08); }",
        "        .nav-logo { font-size: 24px; font-weight: 700; color: var(--brand-primary); letter-spacing: 2px; text-transform: uppercase; }",
        "        .nav-link-accent { color: var(--accent-interactive); font-weight: 700; }",
        "        .nav-link-accent:hover { color: var(--accent-interactive-hover); }",
        "        .tab-scroll { scroll-behavior: smooth; -webkit-overflow-scrolling: touch; }",
        "        .tab-fade { mask-image: linear-gradient(to right, transparent, black 12px, black calc(100% - 12px), transparent); }",
        "        .tab-active { border-bottom-color: var(--accent-interactive) !important; color: var(--accent-interactive) !important; font-weight: 700; }",
        "        .tab-inactive { border-color: transparent; color: var(--text-muted); font-weight: 500; }",
        "        .tab-inactive:hover { color: var(--text-color); }",
        "        .tab-btn { min-height: 44px; padding: 12px 16px; }",
        "        .deal-chip {",
        "            font-size: 14px; padding: 10px 16px; min-height: 44px; border-radius: 9999px;",
        "            border: 1px solid var(--accent-interactive-border); background: var(--accent-interactive-muted); color: var(--brand-primary);",
        "            transition: background .2s ease; cursor: pointer;",
        "        }",
        "        .deal-chip:hover { background: #DCE8FC; }",
        "        .deal-chip-active {",
        "            background: var(--accent-interactive); color: #fff; border-color: var(--accent-interactive);",
        "        }",
        "        .deal-chip-active:hover { background: var(--accent-interactive-hover); }",
        "        .deal-chip-disabled {",
        "            opacity: 0.6; cursor: not-allowed; border-color: #E5E7EB; background: #F3F4F6; color: var(--text-muted);",
        "        }",
        "        .deal-chip-disabled:hover { background: #F3F4F6; }",
        "        .deal-badge { background: var(--deal-badge-bg); color: var(--deal-badge-text); }",
        "        .best-value-box { background: var(--best-value-bg); border: 1px solid var(--best-value-border); border-radius: 16px; }",
        "        .best-value-title { color: var(--best-value-text); font-weight: 700; text-transform: uppercase; letter-spacing: .08em; font-size: 12px; }",
        "        .best-value-price { color: var(--best-value-text); font-weight: 700; }",
        "        .callout-accent {",
        "            background: var(--accent-interactive-muted); border: 1px solid var(--accent-interactive-border);",
        "            border-left: 4px solid var(--accent-interactive); border-radius: 16px;",
        "        }",
        "        .callout-accent-title { color: var(--accent-interactive); font-weight: 700; text-transform: uppercase; letter-spacing: .08em; font-size: 12px; }",
        "        .accent-text { color: var(--accent-interactive); }",
        "        .scroll-top-btn {",
        "            background: var(--accent-interactive); color: #fff; width: 50px; height: 50px; border-radius: 9999px;",
        "            box-shadow: 0 4px 14px rgba(31, 42, 55, 0.2); transition: background .2s ease;",
        "        }",
        "        .scroll-top-btn:hover { background: var(--accent-interactive-hover); }",
        "        .filter-toggle { min-height: 44px; }",
        "        .heatmap-cell { display: block; padding: 12px; border-radius: 8px; text-align: center; text-decoration: none; border: 1px solid transparent; transition: opacity .15s ease; }",
        "        .heatmap-cell:hover { opacity: 0.92; }",
        "        .heatmap-low { background: var(--heatmap-low); color: #fff; }",
        "        .heatmap-mid { background: var(--heatmap-mid); color: #111827; }",
        "        .heatmap-high { background: var(--heatmap-high); color: #fff; }",
        "        .focus-ring:focus-visible { outline: none; box-shadow: 0 0 0 2px #fff, 0 0 0 4px var(--accent-interactive); }",
        "        .time-option-card {",
        "            display: flex; flex-direction: column; gap: 12px; padding: 12px 16px;",
        "            background: var(--surface-card); border: 1px solid var(--border-default); border-radius: 8px;",
        "        }",
        "        .time-option-times { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 4px; }",
        "        .time-option-row {",
        "            display: grid; grid-template-columns: 5.5rem 1fr; gap: 0 0.5rem; align-items: baseline;",
        "            font-size: 14px; line-height: 1.4; color: var(--text-primary);",
        "        }",
        "        .time-option-label { font-weight: 500; color: var(--text-secondary); white-space: nowrap; }",
        "        .time-option-value { white-space: nowrap; font-variant-numeric: tabular-nums; }",
        "        .time-option-cta {",
        "            flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center;",
        "            background: var(--accent-interactive); color: #fff; font-weight: 600; font-size: 13px;",
        "            padding: 10px 16px; border-radius: 8px; text-decoration: none; transition: background .2s ease;",
        "            width: 100%; min-height: 44px; border: none; cursor: pointer; font-family: inherit;",
        "        }",
        "        @media (min-width: 640px) { .time-option-cta { width: auto; min-width: 5.5rem; } }",
        "        .time-option-cta:hover { background: var(--accent-interactive-hover); color: #fff; }",
        "        .nav-shell { transition: padding 200ms ease; }",
        "        .nav-links { transition: opacity 200ms ease, max-height 200ms ease; }",
        "        @media (max-width: 767px) {",
        "            .nav-links { max-height: 44px; opacity: 1; }",
        "            .nav-shell-compact .nav-links { opacity: 0; max-height: 0; overflow: hidden; pointer-events: none; }",
        "            .nav-shell-compact.nav-shell { padding-top: 8px; padding-bottom: 8px; gap: 0; }",
        "        }",
        "        @media (prefers-reduced-motion: reduce) {",
        "            .chevron-rotate { transition: none !important; }",
        "            html { scroll-behavior: auto; }",
        "            .nav-shell, .nav-links { transition: none !important; }",
        "            .hero-airplane { animation: none !important; opacity: 0 !important; }",
        "            .deal-highlight { animation: none; }",
        "        }",
        "        .hero-airplane {",
        "            position: absolute; top: 18%; right: -80px; width: 72px; height: 72px;",
        "            opacity: 0.35; pointer-events: none; z-index: 1;",
        "            animation: hero-fly 28s linear infinite;",
        "        }",
        "        @keyframes hero-fly {",
        "            0% { transform: translateX(110vw) translateY(0) rotate(-8deg); }",
        "            100% { transform: translateX(-120px) translateY(-24px) rotate(-8deg); }",
        "        }",
        "        @media (max-width: 640px) { .hero-airplane { width: 48px; height: 48px; top: 12%; } }",
        "        .hero-cta-group { display: flex; flex-wrap: wrap; gap: 12px; align-items: stretch; max-width: 28rem; }",
        "        .dt-btn-outline {",
        "            background: transparent; color: var(--accent-interactive);",
        "            border: 2px solid var(--accent-interactive); border-radius: 40px; font-weight: 700;",
        "            padding: 12px 24px; min-height: 44px; display: inline-flex; align-items: center; justify-content: center;",
        "            text-decoration: none; text-transform: uppercase; letter-spacing: 0.06em; font-size: 13px;",
        "            transition: background .2s ease, border-color .2s ease, color .2s ease;",
        "        }",
        "        .dt-btn-outline:hover {",
        "            background: var(--accent-interactive-muted); color: var(--accent-interactive-hover);",
        "            border-color: var(--accent-interactive-hover);",
        "        }",
        "        .time-option-actions { display: flex; flex-direction: column; gap: 8px; width: 100%; }",
        "        @media (min-width: 640px) {",
        "            .time-option-actions { flex-direction: row; flex-wrap: wrap; }",
        "            .time-option-cta { width: auto; min-width: 5.5rem; }",
        "        }",
        "        .time-option-cta-outline {",
        "            background: transparent; color: var(--accent-interactive);",
        "            border: 1px solid var(--accent-interactive);",
        "        }",
        "        .time-option-cta-outline:hover {",
        "            background: var(--accent-interactive-muted); color: var(--accent-interactive-hover);",
        "        }",
        "        .watch-toast {",
        "            position: fixed; bottom: calc(16px + env(safe-area-inset-bottom, 0px)); left: 16px; right: 16px;",
        "            max-width: 24rem; margin: 0 auto; z-index: 60; padding: 14px 18px; border-radius: 12px;",
        "            background: var(--brand-primary); color: #fff; font-size: 14px; font-weight: 500;",
        "            box-shadow: 0 8px 24px rgba(31,42,55,0.25); display: flex; align-items: center; justify-content: space-between; gap: 12px;",
        "        }",
        "        .watch-toast button { color: #93C5FD; font-weight: 700; background: none; border: none; cursor: pointer; min-height: 44px; padding: 0 8px; }",
        "        .watch-panel {",
        "            margin-bottom: 1.5rem; padding: 1rem 1.25rem; border-radius: 12px;",
        "            background: var(--accent-interactive-muted); border: 1px solid var(--accent-interactive-border);",
        "        }",
        "        .watch-panel-item {",
        "            display: flex; flex-direction: column; gap: 8px; padding: 10px 0; border-bottom: 1px solid var(--accent-interactive-border);",
        "        }",
        "        .watch-panel-item:last-child { border-bottom: none; padding-bottom: 0; }",
        "        .deal-highlight {",
        "            box-shadow: inset 0 0 0 3px var(--accent-interactive), 0 8px 24px rgba(26, 115, 232, 0.18);",
        "            background: var(--accent-interactive-muted) !important;",
        "            border-radius: 12px;",
        "            animation: deal-pulse 1.4s ease-in-out 3;",
        "        }",
        "        @keyframes deal-pulse {",
        "            0%, 100% { box-shadow: inset 0 0 0 3px var(--accent-interactive), 0 8px 24px rgba(26, 115, 232, 0.18); }",
        "            50% { box-shadow: inset 0 0 0 5px var(--accent-interactive), 0 12px 28px rgba(26, 115, 232, 0.28); }",
        "        }",
        "        @media (min-width: 640px) {",
        "            .watch-panel-item { flex-direction: row; align-items: center; justify-content: space-between; }",
        "        }",
        "        @media (max-width: 639px) {",
        "            .hero-cta-group { flex-direction: column; gap: 10px; max-width: none; }",
        "            .hero-cta-group .dt-btn-primary, .hero-cta-group .dt-btn-outline { width: 100%; }",
        "            p.hero-text { font-size: 17px; margin-bottom: 20px; }",
        "            .price-text { font-size: 26px; justify-content: flex-start; }",
        "            .price-points, .earn-badge { text-align: left; }",
        "            .section-pad { padding-left: 1rem !important; padding-right: 1rem !important; }",
        "            .fare-row-price { width: 100%; margin-top: 8px; }",
        "            .fare-row-price .price-text { justify-content: flex-start; }",
        "        }",
        "        @media (max-width: 380px) {",
        "            h1, .page-header { font-size: 32px; }",
        "            .dt-btn-primary, .dt-btn-outline { font-size: 12px; padding: 12px 16px; }",
        "        }",
        "        [x-cloak] { display: none !important; }",
        "    </style>",
    ]
    head.extend(scripts)
    head.extend(
        ["</head>", "<body class='antialiased bg-gray-50 text-gray-800 overflow-x-hidden'>"]
    )
    return head


def get_skip_link(target: str, label: str) -> str:
    return (
        f"    <a href='{html.escape(target)}' class='skip-link focus-ring'>{html.escape(label)}</a>"
    )


_NAV_LINK_CLASS = (
    "text-xs sm:text-sm font-bold uppercase tracking-wider focus-ring rounded "
    "px-1 py-2 min-h-[44px] inline-flex items-center"
)
_NAV_SHELL_CLASS = (
    "max-w-7xl mx-auto px-4 sm:px-6 py-3 sm:py-4 flex flex-col sm:flex-row "
    "justify-between items-center gap-3 min-h-[60px] sm:min-h-[72px]"
)


def render_nav(active_page: str, links: list[tuple[str, str, bool]]) -> list[str]:
    """Render the shared site header nav.

    Args:
        active_page: Page id for aria-current (``index``, ``heatmap``, ``history``).
        links: ``(href, label_html, accent)`` tuples for right-side nav links.

    """
    page_href = {"index": "index.html", "heatmap": "heatmap.html", "history": "history.html"}
    current_href = page_href.get(active_page, "")

    link_lines: list[str] = []
    for href, label, accent in links:
        if accent:
            link_class = f"{_NAV_LINK_CLASS} nav-link-accent"
        else:
            link_class = f"{_NAV_LINK_CLASS} text-gray-500 hover:opacity-80"
        aria = " aria-current='page'" if href == current_href else ""
        link_lines.append(
            f"                <a href='{html.escape(href)}' class='{link_class}'{aria}>{label}</a>"
        )

    return [
        "    <nav class='bg-white shadow-sm border-b border-gray-100 sticky top-0 z-50'",
        "         x-data='{ navCompact: false }'",
        "         @scroll.window='navCompact = window.innerWidth < 768 && window.scrollY > 40'",
        "         @resize.window='if (window.innerWidth >= 768) navCompact = false'>",
        f"        <div class='{_NAV_SHELL_CLASS} nav-shell' :class=\"{{ 'nav-shell-compact': navCompact }}\">",
        "            <a href='index.html' class='nav-logo no-underline'>Fli-Tracker</a>",
        "            <div class='nav-links flex items-center gap-4 sm:gap-6' :inert='navCompact' :aria-hidden='navCompact'>",
        *link_lines,
        "            </div>",
        "        </div>",
        "    </nav>",
    ]


def get_footer(nav_links: list[tuple[str, str]] | None = None) -> list[str]:
    links_html = ""
    if nav_links:
        links_html = " &nbsp;&middot;&nbsp; ".join(
            f"<a href='{html.escape(href)}' class='text-gray-400 hover:text-white transition-colors'>{html.escape(label)}</a>"
            for label, href in nav_links
        )
    return [
        "    <footer class='text-white py-12 mt-12' style='background: var(--brand-primary);'>",
        "        <div class='max-w-7xl mx-auto px-6 flex flex-col md:flex-row justify-between items-center gap-6 text-center md:text-left'>",
        "            <div>",
        "                <div class='nav-logo text-white mb-2'>Fli-Tracker</div>",
        "                <p class='text-gray-400 text-sm'>Generated automatically. Updated every morning at 6 AM.</p>",
        "            </div>",
        f"            <div class='text-sm flex flex-wrap justify-center gap-4'>{links_html}</div>",
        f"            <div class='text-sm text-gray-600'>&copy; {datetime.now().year} Fli-Tracker</div>",
        "        </div>",
        "    </footer>",
        "    <script>",
        "        if ('serviceWorker' in navigator) {",
        "            window.addEventListener('load', () => {",
        "                navigator.serviceWorker.register('/sw.js').catch(err => console.error('SW registration failed:', err));",
        "            });",
        "        }",
        "    </script>",
        "</body>",
        "</html>",
    ]


def normalized_results(all_results: dict[str, list[dict]]) -> dict[str, list[dict]]:
    """Ensure every configured region key exists (empty list when no fares)."""
    return {name: all_results.get(name, []) for name in REGIONS}


def _existing_flights_json_has_data() -> bool:
    if not os.path.exists(FLIGHTS_JSON):
        return False
    try:
        with open(FLIGHTS_JSON, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return False
    region_data = payload.get("regionData", {})
    if not isinstance(region_data, dict):
        return False
    return any(
        isinstance(region_payload, dict) and region_payload.get("groupCount", 0) > 0
        for region_payload in region_data.values()
    )


def load_results() -> dict[str, list[dict]]:
    if not os.path.exists(OUTPUT_JSON):
        return {}
    with open(OUTPUT_JSON, encoding="utf-8") as handle:
        data = json.load(handle)
    if isinstance(data, list):
        return normalized_results({"DFW": data})
    if isinstance(data, dict):
        return normalized_results(data)
    return normalized_results({})


def region_history_destinations(region_name: str) -> list[str]:
    """Destination keys in search_history for a region (name plus legacy airport codes)."""
    aliases = [region_name]
    for code in REGIONS.get(region_name, {}).get("destinations", []):
        if code not in aliases:
            aliases.append(code)
    return aliases


def fetch_region_daily_mins(
    cursor: sqlite3.Cursor, region_name: str, *, limit: int = 14
) -> list[tuple[str, float]]:
    """Lowest price per day for a region, merging region-name and legacy airport rows."""
    dests = region_history_destinations(region_name)
    placeholders = ",".join("?" * len(dests))
    cursor.execute(
        f"""
        SELECT SUBSTR(searched_at, 1, 10) AS day, MIN(price) AS min_price
        FROM search_history
        WHERE destination IN ({placeholders})
        GROUP BY day
        ORDER BY day DESC
        LIMIT ?
        """,
        (*dests, limit),
    )
    return cursor.fetchall()


def log_region_price(
    cursor: sqlite3.Cursor, region_name: str, price: float, searched_at: str
) -> None:
    """Insert or lower today's logged price for a region (idempotent per day)."""
    day = searched_at[:10]
    cursor.execute(
        """
        SELECT id, price FROM search_history
        WHERE destination = ? AND SUBSTR(searched_at, 1, 10) = ?
        ORDER BY price ASC LIMIT 1
        """,
        (region_name, day),
    )
    row = cursor.fetchone()
    if row:
        if price < row[1]:
            cursor.execute(
                "UPDATE search_history SET price = ?, searched_at = ? WHERE id = ?",
                (price, searched_at, row[0]),
            )
        return
    cursor.execute(
        "INSERT INTO search_history (origin, destination, departure_date, price, searched_at) VALUES (?, ?, ?, ?, ?)",
        ("SLC/PVU", region_name, "multi", price, searched_at),
    )


def update_history(all_results: dict[str, list[dict]]) -> dict[str, float | None]:
    """Log today's lowest price per region; return 14-day average per region."""
    all_results = normalized_results(all_results)
    averages: dict[str, float | None] = dict.fromkeys(REGIONS)
    db_path = "app/data/tracker.db"
    if not os.path.exists(db_path):
        return averages

    today_str = datetime.now().strftime("%Y-%m-%d")
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    for region_name in REGIONS:
        priced = priced_flights(all_results.get(region_name, []))
        if not priced:
            continue
        lowest = min(priced, key=lambda row: row["price"])["price"]
        log_region_price(cursor, region_name, lowest, today_str)

    conn.commit()

    for region_name in REGIONS:
        rows = fetch_region_daily_mins(cursor, region_name)
        if rows:
            averages[region_name] = sum(row[1] for row in rows) / len(rows)

    conn.close()
    return averages


def build_deal_board(all_results: dict[str, list[dict]]) -> list[tuple[str, dict | None]]:
    """Return all configured regions; None fare when no priced flights (disabled pill)."""
    deals: list[tuple[str, dict | None]] = []
    for region_name in REGIONS:
        flights = all_results.get(region_name, [])
        best_priced = priced_flights(flights)
        best = min(best_priced, key=lambda row: row["price"]) if best_priced else None
        deals.append((region_name, best))
    deals.sort(key=lambda item: (item[1] is None, item[1]["price"] if item[1] else 0))
    return deals


def cap_region_flights(flights: list[dict]) -> list[dict]:
    """Cap fare groups and time options per group for display and JSON export."""
    priced = priced_flights(flights)
    if not priced:
        return []

    groups: dict[tuple, list[dict]] = defaultdict(list)
    for flight in priced:
        key = (
            flight["origin"],
            flight.get("destination", ""),
            flight["airline"],
            flight["price"],
            flight["out_date"],
            flight["ret_date"],
        )
        groups[key].append(flight)

    # Cap per origin-destination pair, not per region: a cheaper origin
    # (PVU) would otherwise fill every slot and hide the other origin (SLC).
    by_pair: dict[tuple, list[tuple]] = defaultdict(list)
    for key, group_flights in sorted(groups.items(), key=lambda item: item[0][3]):
        by_pair[(key[0], key[1])].append((key, group_flights))
    capped: list[dict] = []
    for pair_groups in by_pair.values():
        for _key, group_flights in pair_groups[:MAX_FARE_GROUPS_PER_REGION]:
            capped.extend(group_flights[:MAX_TIMES_PER_GROUP])
    capped.sort(key=lambda row: row["price"])
    return capped


def build_region_groups(
    flights: list[dict],
    region_name: str,
    hist_avg: dict[str, float | None],
    prior_prices: dict[str, int] | None = None,
) -> dict:
    """Serialize capped fare groups for client-side rendering."""
    capped = cap_region_flights(flights)
    priced = priced_flights(capped)
    if not priced:
        return {"groups": [], "best": None, "groupCount": 0, "stale": False}

    prior_prices = prior_prices or {}
    prior_region_best = prior_prices.get(region_name)

    groups_map: dict[tuple, list[dict]] = defaultdict(list)
    for flight in priced:
        key = (
            flight["origin"],
            flight.get("destination", region_name),
            flight["airline"],
            flight["price"],
            flight["out_date"],
            flight["ret_date"],
        )
        groups_map[key].append(flight)

    groups_out: list[dict] = []
    for key, group_flights in sorted(groups_map.items(), key=lambda item: item[0][3]):
        origin, dest, airline, price, out_date, ret_date = key
        avg = hist_avg.get(region_name)
        drop_pct = 0
        if avg and price < avg:
            drop_pct = int(round((avg - price) / avg * 100))

        price_delta = None
        if prior_region_best is not None:
            price_delta = int(prior_region_best - price)

        groups_out.append(
            {
                "stale": any(f.get("stale") for f in group_flights),
                "searchedAt": max((f.get("searched_at") or "" for f in group_flights), default="")
                or None,
                "origin": origin,
                "destination": dest,
                "airline": airline,
                "price": int(price),
                "points": int((int(price) * 100) / 1.25),
                "earn": int(price) * 5,
                "outDate": out_date,
                "retDate": ret_date,
                "outDateFmt": format_date(out_date),
                "retDateFmt": format_date(ret_date),
                "dropPct": drop_pct,
                "priceDelta": price_delta,
                "weekendEscape": is_weekend_escape(out_date, ret_date, region_name),
                "times": [
                    {
                        "outDepFmt": format_datetime(f["out_dep"]),
                        "retArrFmt": format_datetime(f["ret_arr"]),
                        "url": f.get("url") or "",
                        "searchUrl": google_flights_url(origin, dest, out_date, ret_date or None),
                    }
                    for f in group_flights
                ],
            }
        )

    best = min(priced, key=lambda row: row["price"])
    return {
        "groups": groups_out,
        "groupCount": len(groups_out),
        "best": {
            "airline": best["airline"],
            "destination": best.get("destination", region_name),
            "price": int(best["price"]),
            "outDateFmt": format_date(best["out_date"]),
            "retDateFmt": format_date(best["ret_date"]),
        },
    }


def build_flights_payload(
    all_results: dict[str, list[dict]],
    last_updated: str,
    hist_avg: dict[str, float | None],
    prior_prices: dict[str, int] | None = None,
    last_updated_at: str | None = None,
) -> dict:
    """Build external JSON payload for lazy-loaded index page."""
    all_results = normalized_results(all_results)
    global_airlines: set[str] = set()
    regions_payload: dict[str, dict] = {}

    for region_name, flights in all_results.items():
        for flight in flights:
            if flight.get("airline"):
                global_airlines.add(flight["airline"])
        regions_payload[region_name] = build_region_groups(
            flights, region_name, hist_avg, prior_prices
        )

    deals = []
    for region_name, best in build_deal_board(all_results):
        if best:
            deals.append({"region": region_name, "price": int(best["price"])})
        else:
            deals.append({"region": region_name, "price": None})

    max_price = compute_max_price(all_results)
    domestic_regions = [name for name, cfg in REGIONS.items() if cfg.get("type") == "domestic"]
    return {
        "lastUpdated": last_updated,
        "lastUpdatedAt": last_updated_at,
        "siteUrl": SITE_URL,
        "plannerUrl": SITE_URL,
        "intlTabs": INTERNATIONAL_REGIONS,
        "domesticRegions": domestic_regions,
        "heatmapThresholds": HEATMAP_THRESHOLDS,
        "regions": list(REGIONS.keys()),
        "maxPriceDefault": max_price,
        "airlines": sorted(global_airlines),
        "deals": deals,
        "regionData": regions_payload,
    }


def write_flights_json(payload: dict) -> None:
    os.makedirs(os.path.dirname(FLIGHTS_JSON), exist_ok=True)
    atomic_write_json(FLIGHTS_JSON, payload)
    print(f"Flights JSON written: {FLIGHTS_JSON}")


def load_premium_deals() -> dict:
    """Load premium_deals.json produced by find_deals.py."""
    if not os.path.exists(PREMIUM_DEAL_OUTPUT_JSON):
        return {"deals": [], "origins": PREMIUM_DEAL_ORIGINS}
    try:
        with open(PREMIUM_DEAL_OUTPUT_JSON, encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return {"deals": [], "origins": PREMIUM_DEAL_ORIGINS}
    if not isinstance(data, dict):
        return {"deals": [], "origins": PREMIUM_DEAL_ORIGINS}
    deals = data.get("deals", [])
    if not isinstance(deals, list):
        deals = []
    valid = [
        row
        for row in deals
        if isinstance(row, dict) and (row.get("price") is not None or row.get("points") is not None)
    ]
    valid.sort(key=deal_sort_key)
    origins = data.get("origins", PREMIUM_DEAL_ORIGINS)
    return {"deals": valid, "origins": origins, "last_run": data.get("last_run")}


def premium_deal_google_flights_url(deal: dict) -> str:
    """Round-trip Google Flights search URL for points-only or fallback rows."""
    url = deal.get("google_flights_url") or ""
    if url:
        return url
    origin = deal.get("origin", "SLC")
    airport = deal.get("airport", "")
    out_date = deal.get("out_date") or deal.get("outDate", "")
    ret_date = deal.get("ret_date") or deal.get("retDate", "")
    if origin and airport and out_date:
        return google_flights_url(origin, airport, out_date, ret_date or None)
    return ""


def premium_deal_booking_url(deal: dict) -> str:
    """Itinerary deep link for cash round-trip deals only."""
    if deal.get("price") is None and not deal.get("hasCashPrice"):
        return ""
    url = deal.get("booking_url") or deal.get("url") or ""
    if is_valid_deep_booking_url(url):
        return url
    return ""


def infer_premium_deal_is_domestic(deal: dict) -> bool:
    """Return whether a premium deal is US domestic (for client-side filters)."""
    if "is_domestic" in deal:
        return bool(deal["is_domestic"])
    if deal.get("type") == "domestic":
        return True
    airport = deal.get("airport", "")
    return airport in _DOMESTIC_AIRPORTS


def _public_deal_to_sort_row(deal: dict) -> dict:
    """Map public JSON deal fields to find_deals sort key shape."""
    return {
        "price": deal.get("price"),
        "points": deal.get("points"),
        "booking_url": deal.get("booking_url"),
        "google_flights_url": deal.get("google_flights_url"),
        "hasCashPrice": deal.get("hasCashPrice"),
    }


def build_premium_deals_payload(
    raw: dict, last_updated: str, last_updated_at: str | None = None
) -> dict:
    """Serialize premium deals for the public dashboard JSON."""
    deals_out: list[dict] = []
    for deal in raw.get("deals", []):
        out_date = deal.get("out_date", "")
        ret_date = deal.get("ret_date", "")
        stops = deal.get("stops")
        if stops is not None:
            try:
                stops = int(stops)
            except (TypeError, ValueError):
                stops = None
        price = deal.get("price")
        points = deal.get("points")
        has_cash = deal.get("hasCashPrice")
        if has_cash is None:
            has_cash = price is not None
        booking_url = premium_deal_booking_url(deal)
        gf_url = premium_deal_google_flights_url(deal)
        deals_out.append(
            {
                "destination": deal.get("destination", deal.get("airport", "")),
                "airport": deal.get("airport", ""),
                "regionLabel": deal.get("region_label", ""),
                "origin": deal.get("origin", "SLC"),
                "cabin": deal.get("cabin", ""),
                "price": int(price) if price is not None else None,
                "points": int(points) if points is not None else None,
                "paymentType": deal.get("paymentType", "cash"),
                "valueScore": deal.get("value_score", ""),
                "hasCashPrice": bool(has_cash),
                "isRoundTrip": bool(deal.get("isRoundTrip", True)),
                "tripDuration": deal.get("trip_duration"),
                "outDate": out_date,
                "retDate": ret_date,
                "outDateFmt": format_date(out_date),
                "retDateFmt": format_date(ret_date),
                "airline": deal.get("airline", ""),
                "duration": deal.get("duration"),
                "stops": stops,
                "isDomestic": infer_premium_deal_is_domestic(deal),
                "booking_url": booking_url,
                "google_flights_url": gf_url,
            }
        )
    deals_out.sort(key=lambda row: deal_sort_key(_public_deal_to_sort_row(row)))
    return {
        "lastUpdated": last_updated,
        "lastUpdatedAt": last_updated_at,
        "origins": raw.get("origins", PREMIUM_DEAL_ORIGINS),
        "deals": deals_out,
    }


def write_premium_deals_json(payload: dict) -> None:
    os.makedirs(os.path.dirname(PREMIUM_DEALS_JSON), exist_ok=True)
    atomic_write_json(PREMIUM_DEALS_JSON, payload)
    print(f"Premium deals JSON written: {PREMIUM_DEALS_JSON}")


def _existing_premium_deals_json_has_data() -> bool:
    if not os.path.exists(PREMIUM_DEALS_JSON):
        return False
    try:
        with open(PREMIUM_DEALS_JSON, encoding="utf-8") as handle:
            payload = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return False
    deals = payload.get("deals", [])
    return isinstance(deals, list) and len(deals) > 0


def render_premium_deals_report(last_updated: str, last_updated_at: str) -> None:
    """Write public/data/premium-deals.json from find_deals.py output."""
    raw = load_premium_deals()
    raw = {**raw, "deals": drop_expired_premium_deals(raw.get("deals", []))}
    if os.path.exists(PREMIUM_DEAL_OUTPUT_JSON):
        premium_updated, premium_updated_at = resolve_last_updated(PREMIUM_DEAL_OUTPUT_JSON)
    else:
        premium_updated, premium_updated_at = last_updated, last_updated_at
    payload = build_premium_deals_payload(raw, premium_updated, premium_updated_at)
    if (
        not payload.get("deals")
        and not os.path.exists(PREMIUM_DEAL_OUTPUT_JSON)
        and _existing_premium_deals_json_has_data()
    ):
        print("No premium_deals.json source — keeping existing premium-deals.json")
        return
    write_premium_deals_json(payload)


def render_premium_deals_section() -> list[str]:
    """Standalone premium-deals discovery section (above economy region board)."""
    return [
        "    <section id='premium-deals' class='py-12 md:py-16 px-4 sm:px-6 max-w-5xl mx-auto scroll-mt-24 section-pad'",
        "             x-data='premiumDeals()' x-init='init()'>",
        "        <div class='mb-8 text-center'>",
        "            <h2 class='text-3xl font-bold text-gray-800 mb-2'>Premium deals from SLC</h2>",
        "            <p class='text-gray-500'>Round-trip business &amp; premium economy · cash fares open a Book link on Google Flights</p>",
        "            <p class='text-sm text-gray-500'>Points are award estimates (seats.aero / Chase portal) — use Search on Google Flights to shop cash alternatives</p>",
        "            <p class='text-sm text-gray-500 mt-2' x-show='lastUpdatedAt || lastUpdated' x-text=\"'Updated: ' + (lastUpdatedAt ? fliFormatUpdatedAt(lastUpdatedAt) : lastUpdated)\"></p>",
        "        </div>",
        "        <div x-show='!loading && !error && allDeals.length > 0' x-cloak",
        "             class='mb-6 p-5 bg-white border border-gray-200 rounded-xl shadow-sm'>",
        "            <div class='flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 mb-4'>",
        "                <h3 class='text-xs font-bold uppercase tracking-wider text-gray-500'>Filter deals</h3>",
        "                <p class='text-sm text-gray-500' x-show='filtersActive'",
        "                   x-text=\"'Showing ' + filteredDeals.length + ' of ' + allDeals.length + ' deals'\"></p>",
        "            </div>",
        "            <div class='flex flex-col gap-5'>",
        "                <div class='flex flex-wrap items-center gap-x-6 gap-y-3'>",
        "                    <label class='inline-flex items-center gap-2 min-h-[44px] cursor-pointer select-none'>",
        "                        <input type='checkbox' class='w-5 h-5 rounded border-gray-300'",
        "                               style='accent-color: var(--accent-interactive)'",
        "                               x-model='cashOnly' aria-label='Show cash round-trip deals only'>",
        "                        <span class='text-sm font-medium text-gray-700'>Cash deals only</span>",
        "                    </label>",
        "                    <label class='inline-flex items-center gap-2 min-h-[44px] cursor-pointer select-none'>",
        "                        <input type='checkbox' class='w-5 h-5 rounded border-gray-300'",
        "                               style='accent-color: var(--accent-interactive)'",
        "                               x-model='domesticOnly' aria-label='Show domestic destinations only'>",
        "                        <span class='text-sm font-medium text-gray-700'>Domestic only</span>",
        "                    </label>",
        "                    <label class='inline-flex items-center gap-2 min-h-[44px] cursor-pointer select-none'>",
        "                        <input type='checkbox' class='w-5 h-5 rounded border-gray-300'",
        "                               style='accent-color: var(--accent-interactive)'",
        "                               x-model='maxOneStop' aria-label='Show flights with at most one stop'>",
        "                        <span class='text-sm font-medium text-gray-700'>Max 1 stop</span>",
        "                    </label>",
        "                    <button type='button' x-show='filtersActive' x-cloak @click='clearFilters()'",
        "                            class='text-sm font-semibold accent-text focus-ring min-h-[44px] px-2'",
        "                            aria-label='Clear all premium deal filters'>Clear filters</button>",
        "                </div>",
        "                <div role='group' aria-label='Payment type filter'>",
        "                    <p class='text-sm font-semibold text-gray-700 mb-2'>Payment</p>",
        "                    <div class='flex flex-wrap gap-2'>",
        "                        <template x-for='opt in paymentOptions' :key='opt.value'>",
        "                            <button type='button' @click='paymentFilter = opt.value'",
        "                                    :class=\"paymentFilter === opt.value ? 'deal-chip deal-chip-active focus-ring' : 'deal-chip focus-ring'\"",
        '                                    :aria-pressed="paymentFilter === opt.value"',
        "                                    x-text='opt.label'></button>",
        "                        </template>",
        "                    </div>",
        "                </div>",
        "                <div role='group' aria-label='Maximum price filter'>",
        "                    <p class='text-sm font-semibold text-gray-700 mb-2'>Max price</p>",
        "                    <div class='flex flex-wrap gap-2'>",
        "                        <template x-for='preset in pricePresets' :key='preset.label'>",
        "                            <button type='button' @click='setMaxPrice(preset.value)'",
        "                                    :class=\"maxPrice === preset.value ? 'deal-chip deal-chip-active focus-ring' : 'deal-chip focus-ring'\"",
        '                                    :aria-pressed="maxPrice === preset.value"',
        "                                    x-text='preset.label'></button>",
        "                        </template>",
        "                    </div>",
        "                </div>",
        "            </div>",
        "        </div>",
        "        <div x-show='loading' class='text-center py-12 text-gray-500'>Loading premium deals…</div>",
        "        <div x-show='error' x-cloak class='text-center py-12 text-red-600' x-text='error'></div>",
        "        <div x-show='!loading && !error && allDeals.length === 0' x-cloak",
        "             class='card-container bg-white border border-gray-200 p-8 text-center text-gray-500'>",
        "            No premium deals meet today's thresholds. Check back after the morning search (~6 AM).",
        "        </div>",
        "        <div x-show='!loading && !error && allDeals.length > 0 && filteredDeals.length === 0' x-cloak",
        "             class='card-container bg-white border border-gray-200 p-8 text-center text-gray-500'>",
        "            <p class='mb-4'>No deals match your filters.</p>",
        "            <button type='button' @click='clearFilters()' class='btn-accent focus-ring text-sm'>Clear filters</button>",
        "        </div>",
        "        <div x-show='!loading && !error && filteredDeals.length > 0' x-cloak",
        "             class='card-container bg-white border border-gray-200 overflow-hidden divide-y divide-gray-100'",
        "             role='list' aria-label='Premium flight deals'>",
        "            <template x-for='(deal, i) in filteredDeals' :key=\"'premium-' + i\">",
        "                <article class='p-6 md:p-8 flex flex-col md:flex-row md:items-center justify-between gap-4 hover:bg-gray-50 transition-colors'",
        "                         :class=\"isHighlighted(deal) ? 'deal-highlight' : ''\"",
        "                         :aria-current=\"isHighlighted(deal) ? 'true' : 'false'\"",
        "                         role='listitem'>",
        "                    <div class='flex-1 min-w-0'>",
        "                        <div class='flex flex-wrap items-center gap-2 mb-2'>",
        "                            <h3 class='text-xl font-bold text-gray-800' x-text='deal.destination'></h3>",
        "                            <span class='text-xs font-semibold px-3 py-1 rounded-full bg-gray-100 text-gray-600 border' x-text='deal.airport'></span>",
        "                            <span class='text-xs font-semibold px-3 py-1 rounded-full' style='background:var(--accent-interactive-muted);color:var(--accent-interactive);border:1px solid var(--accent-interactive-border)' x-text='deal.cabin'></span>",
        "                            <span x-show='isHighlighted(deal)' class='text-xs font-bold px-3 py-1 rounded-full text-white'",
        "                                  style='background: var(--accent-interactive)'>From your text</span>",
        "                        </div>",
        "                        <p class='text-sm text-gray-500 mb-1'>",
        "                            <span x-text='deal.origin'></span> → <span x-text='deal.airport'></span>",
        "                            <span x-show='deal.regionLabel'> · </span>",
        "                            <span x-text='deal.regionLabel'></span>",
        "                        </p>",
        "                        <p class='text-[15px] text-gray-600'>",
        "                            <span class='font-semibold text-gray-800' x-text='deal.airline'></span>",
        "                            · <span x-text=\"deal.outDateFmt + ' — ' + deal.retDateFmt\"></span>",
        "                            <span x-show='deal.tripDuration'> · ",
        "                                <span x-text=\"deal.tripDuration + ' night' + (deal.tripDuration !== 1 ? 's' : '')\"></span>",
        "                            </span>",
        "                            <span x-show='deal.stops !== null && deal.stops !== undefined'> · ",
        "                                <span x-text=\"deal.stops === 0 ? 'Nonstop' : (deal.stops + ' stop' + (deal.stops !== 1 ? 's' : ''))\"></span>",
        "                            </span>",
        "                        </p>",
        "                    </div>",
        "                    <div class='flex items-center gap-4 shrink-0 w-full sm:w-auto flex-col sm:flex-row'>",
        "                        <div class='text-right'>",
        "                            <div class='price-text' x-show='deal.hasCashPrice && deal.price !== null && deal.price !== undefined'>",
        "                                <span class='text-xs font-semibold text-gray-500 uppercase tracking-wide mr-1'>RT</span>",
        "                                <span class='mr-1'>$</span><span x-text='deal.price'></span>",
        "                            </div>",
        "                            <div class='price-points' x-show='deal.points'",
        "                                 x-text=\"deal.points.toLocaleString() + ' pts est.'\"></div>",
        "                        </div>",
        "                        <a x-show='deal.hasCashPrice && deal.booking_url' :href='deal.booking_url' target='_blank' rel='noopener noreferrer'",
        "                           class='btn-accent focus-ring text-sm w-full sm:w-auto text-center' :aria-label=\"'Book round trip to ' + deal.destination + ' on Google Flights'\">Book</a>",
        "                        <a x-show='deal.google_flights_url' :href='deal.google_flights_url' target='_blank' rel='noopener noreferrer'",
        "                           class='btn-accent focus-ring text-sm w-full sm:w-auto text-center'",
        "                           :class=\"deal.hasCashPrice && deal.booking_url ? 'time-option-cta-outline' : ''\"",
        "                           :aria-label=\"'Search round trip to ' + deal.destination + ' on Google Flights'\"",
        "                           x-text=\"deal.hasCashPrice && deal.booking_url ? 'Search dates' : 'Search on Google Flights'\"></a>",
        "                    </div>",
        "                </article>",
        "            </template>",
        "        </div>",
        "    </section>",
        "    <script>",
        "        function premiumDeals() {",
        "            return {",
        "                loading: true,",
        "                error: null,",
        "                allDeals: [],",
        "                lastUpdated: null,",
        "                lastUpdatedAt: null,",
        "                domesticOnly: false,",
        "                cashOnly: true,",
        "                maxOneStop: false,",
        "                maxPrice: null,",
        "                paymentFilter: 'cash',",
        "                highlight: null,",
        "                paymentOptions: [",
        "                    { label: 'Any', value: 'any' },",
        "                    { label: 'Cash', value: 'cash' },",
        "                    { label: 'Points', value: 'points' },",
        "                ],",
        "                pricePresets: [",
        "                    { label: '$800', value: 800 },",
        "                    { label: '$1500', value: 1500 },",
        "                    { label: '$2500', value: 2500 },",
        "                    { label: '$4000', value: 4000 },",
        "                    { label: 'Any', value: null },",
        "                ],",
        "                get filteredDeals() {",
        "                    return this.allDeals.filter((deal) => {",
        "                        if (this.cashOnly && this.paymentFilter === 'cash' && !deal.hasCashPrice) return false;",
        "                        if (this.domesticOnly && !deal.isDomestic) return false;",
        "                        if (this.maxOneStop && deal.stops !== null && deal.stops !== undefined && deal.stops > 1) {",
        "                            return false;",
        "                        }",
        "                        if (this.maxPrice !== null && deal.price !== null && deal.price > this.maxPrice) {",
        "                            return false;",
        "                        }",
        "                        if (this.paymentFilter === 'cash' && deal.paymentType === 'points') return false;",
        "                        if (this.paymentFilter === 'points' && deal.paymentType === 'cash') return false;",
        "                        return true;",
        "                    });",
        "                },",
        "                get filtersActive() {",
        "                    return !this.cashOnly || this.domesticOnly || this.maxOneStop || this.maxPrice !== null || this.paymentFilter !== 'cash';",
        "                },",
        "                setMaxPrice(value) {",
        "                    this.maxPrice = value;",
        "                },",
        "                clearFilters() {",
        "                    this.cashOnly = true;",
        "                    this.domesticOnly = false;",
        "                    this.maxOneStop = false;",
        "                    this.maxPrice = null;",
        "                    this.paymentFilter = 'cash';",
        "                },",
        "                isHighlighted(deal) {",
        "                    const h = this.highlight;",
        "                    if (!h || !deal) return false;",
        "                    if (h.airport && deal.airport !== h.airport) return false;",
        "                    if (h.origin && deal.origin !== h.origin) return false;",
        "                    if (h.out && deal.outDate !== h.out) return false;",
        "                    return true;",
        "                },",
        "                applyDealHighlight() {",
        "                    const params = new URLSearchParams(window.location.search);",
        "                    const airport = params.get('deal');",
        "                    if (!airport) return;",
        "                    this.highlight = {",
        "                        airport: airport,",
        "                        origin: params.get('o') || params.get('origin') || '',",
        "                        out: params.get('out') || '',",
        "                    };",
        "                    const match = this.allDeals.find((deal) => this.isHighlighted(deal));",
        "                    if (match && !match.hasCashPrice) {",
        "                        this.cashOnly = false;",
        "                        this.paymentFilter = 'any';",
        "                    }",
        "                    this.$nextTick(() => {",
        "                        const el = document.querySelector('#premium-deals .deal-highlight');",
        "                        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });",
        "                    });",
        "                },",
        "                async init() {",
        "                    try {",
        "                        const resp = await fetch('data/premium-deals.json', { cache: 'no-store' });",
        "                        if (!resp.ok) throw new Error('Could not load premium deals (' + resp.status + ')');",
        "                        const data = await resp.json();",
        "                        this.allDeals = data.deals || [];",
        "                        this.lastUpdated = data.lastUpdated || null;",
        "                        this.lastUpdatedAt = data.lastUpdatedAt || null;",
        "                        this.loading = false;",
        "                        this.applyDealHighlight();",
        "                    } catch (err) {",
        "                        this.error = err.message || 'Failed to load premium deals';",
        "                        this.loading = false;",
        "                    }",
        "                },",
        "            };",
        "        }",
        "    </script>",
    ]


def render_index(
    all_results: dict[str, list[dict]],
    last_updated: str,
    hist_avg: dict[str, float | None],
    prior_prices: dict[str, int] | None = None,
    last_updated_at: str | None = None,
) -> None:
    all_results = {
        name: drop_expired_flights(flights)
        for name, flights in normalized_results(all_results).items()
    }
    payload = build_flights_payload(
        all_results, last_updated, hist_avg, prior_prices, last_updated_at
    )
    write_flights_json(payload)

    regions_json = json.dumps(payload["regions"]).replace("</", "<\\/")
    max_price_init = payload["maxPriceDefault"]

    lines = get_base_html_head(
        "Fli-Tracker | Multi-Destination Flight Search",
        "Daily curated flights from SLC/PVU to DFW, California, Cancun, Europe, Japan, and more.",
    )
    lines.append(get_skip_link("#flights", "Skip to flights"))
    lines.extend(
        render_nav(
            "index",
            [
                ("heatmap.html", "Heatmap", False),
                ("history.html", "Trends &rarr;", True),
            ],
        )
    )
    lines.extend(
        [
            "    <section class='hero-section py-16 md:py-28 px-4 sm:px-6 section-pad'>",
            "        <div class='hero-airplane' aria-hidden='true'>",
            "            <svg viewBox='0 0 64 32' fill='none' xmlns='http://www.w3.org/2000/svg'>",
            "                <path d='M2 16 L14 14 L18 8 L26 8 L30 14 L62 16 L30 18 L26 24 L18 24 L14 18 Z' fill='#1A73E8'/>",
            "                <path d='M18 15 L46 16 L18 17 Z' fill='#1F2A37' opacity='0.35'/>",
            "            </svg>",
            "        </div>",
            "        <div class='max-w-2xl mx-auto relative z-10'>",
            "            <p class='text-sm font-bold tracking-[3px] text-gray-500 uppercase mb-4'>Weekend Escapes &amp; Global Travel</p>",
            "            <h1 class='page-header text-left'>Track your next adventure.</h1>",
            "            <p class='hero-text'>Daily curated fares from SLC and PVU across every tracked region. Points values optimized for Chase Sapphire Preferred.</p>",
            f"            <p class='text-sm text-gray-500 mb-6' x-data x-text=\"fliLastUpdatedLabel(window.__FLI_META) || 'Last updated: {html.escape(last_updated)}'\"></p>",
            "            <div class='hero-cta-group'>",
            "                <a href='#premium-deals' class='dt-btn-primary focus-ring'>Premium deals</a>",
            "                <a href='#flights' class='dt-btn-outline focus-ring'>Economy regions</a>",
            "                <a href='?weekend=1#flights' class='dt-btn-outline focus-ring'>Weekend escapes</a>",
            "            </div>",
            "        </div>",
            "    </section>",
        ]
    )
    lines.extend(render_premium_deals_section())
    lines.extend(
        [
            "    <section id='flights' class='py-12 md:py-20 px-4 sm:px-6 max-w-5xl mx-auto scroll-mt-24 section-pad'",
            "             x-data='flightTracker()' x-init='init()' @scroll.window='showScrollTop = window.scrollY > 400'>",
            "        <div x-show='watchToast' x-cloak x-transition",
            "             class='watch-toast' role='status' aria-live='polite'>",
            "            <span x-text='watchToast'></span>",
            "            <button type='button' @click='showWatchPanel = !showWatchPanel' x-text=\"showWatchPanel ? 'Hide' : 'View'\"></button>",
            "        </div>",
            "        <div x-show='showWatchPanel && watchlist.length' x-cloak class='watch-panel' id='watchlist'>",
            "            <h4 class='text-xs font-bold uppercase tracking-wider text-gray-600 mb-3'>Saved fares</h4>",
            "            <template x-for='(item, wi) in watchlist' :key=\"'watch-' + wi\">",
            "                <div class='watch-panel-item'>",
            "                    <div class='text-sm text-gray-800'>",
            "                        <span class='font-semibold' x-text=\"item.origin + ' → ' + item.destination\"></span>",
            "                        <span class='text-gray-500' x-text=\"' · ' + item.outDateFmt + ' – ' + item.retDateFmt\"></span>",
            "                        <span x-show='item.price' class='text-green-700 font-semibold' x-text=\"' · $' + item.price\"></span>",
            "                    </div>",
            "                    <div class='flex flex-wrap gap-2'>",
            "                        <a x-show='item.url' :href='item.url' target='_blank' rel='noopener noreferrer' class='time-option-cta focus-ring text-sm'>Book</a>",
            "                        <button type='button' @click='removeWatch(wi)' class='time-option-cta time-option-cta-outline focus-ring text-sm'>Remove</button>",
            "                    </div>",
            "                </div>",
            "            </template>",
            "        </div>",
            "        <div x-show='loading' class='text-center py-16 text-gray-500'>Loading flight data…</div>",
            "        <div x-show='error' x-cloak class='text-center py-16 text-red-600' x-text='error'></div>",
            "        <template x-if='!loading && !error'>",
            "        <div>",
            "        <div class='mb-8 text-center'>",
            "            <h3 class='text-3xl font-bold text-gray-800 mb-2'>Flight Options for <span x-text='activeTab'></span></h3>",
            "            <p class='text-gray-500' x-text=\"intlTabs.includes(activeTab) ? 'Departure: Any Day | Return: 7–10 Days later' : 'Departure: Wed / Thu / Fri | Return: Sat or Sun before 4 PM'\"></p>",
            "        </div>",
            "        <div class='mb-8 p-5 bg-white border border-gray-200 rounded-xl shadow-sm'>",
            "            <h4 class='text-xs font-bold uppercase tracking-wider text-gray-500 mb-3'>Best deals right now</h4>",
            "            <div class='flex flex-wrap gap-2'>",
            "                <template x-for='deal in deals' :key='deal.region'>",
            "                    <span>",
            "                    <button type='button' x-show='deal.price !== null' @click='setTab(deal.region)'",
            "                        class='deal-chip focus-ring' x-text=\"deal.region + ' $' + deal.price\"></button>",
            "                    <span x-show='deal.price === null' class='deal-chip deal-chip-disabled' aria-disabled='true'",
            "                        :title=\"'No fares yet — check back after the morning update'\" x-text=\"deal.region + ' —'\"></span>",
            "                    </span>",
            "                </template>",
            "            </div>",
            "        </div>",
            "        <div class='p-6 mb-8 callout-accent flex flex-col sm:flex-row justify-between gap-4'>",
            "            <div>",
            "                <h4 class='callout-accent-title mb-1'>Chase Sapphire Preferred</h4>",
            "                <p class='text-[15px] text-gray-700'><strong>Points:</strong> 1.25&cent; value shown. <strong>Cash:</strong> 5x via Chase Travel Portal.</p>",
            "            </div>",
            "            <a href='https://secure.chase.com/web/auth/dashboard#/dashboard/travel' target='_blank' rel='noopener noreferrer' class='shrink-0 text-center btn-accent focus-ring'>Go to Chase Travel</a>",
            "        </div>",
            "        <div class='mb-6 overflow-x-auto tab-scroll tab-fade border-b border-gray-200'>",
            "            <nav class='flex space-x-6 min-w-max px-1' role='tablist' aria-label='Destination regions'>",
            "                <template x-for='region in regions' :key='region'>",
            "                    <button type='button' role='tab' :aria-selected=\"activeTab === region\" @click='setTab(region)'",
            "                        :class=\"activeTab === region ? 'tab-active' : 'tab-inactive'\"",
            "                        class='tab-btn focus-ring whitespace-nowrap border-b-2 transition-colors' x-text='region'></button>",
            "                </template>",
            "            </nav>",
            "        </div>",
            "        <div class='flex justify-end mb-4'>",
            "            <button type='button' @click='showFilters = !showFilters' class='filter-toggle focus-ring text-sm font-semibold text-gray-500 hover:text-gray-800 flex items-center gap-1 bg-white border border-gray-200 px-4 py-2 rounded-full shadow-sm'>",
            "                <span x-text=\"showFilters ? 'Hide filters' : 'Show filters'\"></span>",
            "            </button>",
            "        </div>",
            "        <div x-show='showFilters' x-collapse x-cloak class='flex flex-col md:flex-row gap-6 mb-8 p-6 card-container bg-white border border-gray-200'>",
            "            <div class='flex-1'>",
            "                <label class='block text-sm font-semibold text-gray-700 mb-2'>Max Price: $<span x-text='maxPrice'></span></label>",
            f"                <input type='range' min='100' max='{max_price_init}' step='10' :value='maxPrice' @input='setMaxPrice($event.target.value)' class='w-full'>",
            "            </div>",
            "            <div class='flex-1'>",
            "                <label class='block text-sm font-semibold text-gray-700 mb-2'>Filter Airline</label>",
            "                <select :value='airlineFilter' @change='setAirlineFilter($event.target.value)' class='w-full border border-gray-300 rounded-md p-2 bg-white'>",
            "                    <option value='All'>All Airlines</option>",
            "                    <template x-for='airline in airlines' :key='airline'>",
            "                        <option :value='airline' x-text='airline'></option>",
            "                    </template>",
            "                </select>",
            "            </div>",
            "            <div class='flex-1 flex items-end'>",
            "                <label class='flex items-center gap-2 text-sm font-semibold text-gray-700 cursor-pointer'>",
            "                    <input type='checkbox' class='rounded border-gray-300' :checked='weekendOnly' @change='weekendOnly = $event.target.checked'>",
            "                    Weekend escapes only (domestic Wed–Sun)",
            "                </label>",
            "            </div>",
            "        </div>",
            "        <div class='card-container bg-white border border-gray-200 overflow-hidden'>",
            "            <div class='divide-y divide-gray-100'>",
            "                <template x-for='region in regions' :key=\"'panel-' + region\">",
            "                    <div x-show=\"activeTab === region\" x-cloak role='tabpanel'>",
            "                        <div x-show='!(regionData[region]?.groups?.length)' class='p-8 text-center text-gray-500'>",
            "                            No flights found for <span x-text='region'></span>. Check back after the next daily search (~6 AM).",
            "                        </div>",
            "                        <template x-for='(group, gi) in (regionData[region]?.groups || [])' :key=\"region + '-' + gi\">",
            "                            <div x-show='groupMatches(group)' x-cloak>",
            "                                <div x-data='{ expanded: false }' x-effect='if (groupIsHighlighted(group)) expanded = true'",
            "                                     :class=\"(groupIsHighlighted(group) ? 'deal-highlight ' : '') + 'hover:bg-gray-50 transition-colors'\"",
            "                                     :aria-current=\"groupIsHighlighted(group) ? 'true' : 'false'\">",
            "                                    <button type='button' @click='expanded = !expanded' :aria-expanded='expanded'",
            "                                        class='focus-ring w-full text-left cursor-pointer p-6 md:p-8 flex flex-col md:flex-row md:items-center justify-between'>",
            "                                        <div class='flex-1 mb-4 md:mb-0'>",
            "                                            <div class='flex items-center flex-wrap gap-2 mb-2'>",
            "                                                <span class='text-[22px] font-bold text-gray-800' x-text='group.airline'></span>",
            "                                                <span class='text-xs font-semibold px-3 py-1 rounded-full bg-gray-100 text-gray-600 border'",
            "                                                    x-text=\"group.origin + ' → ' + group.destination\"></span>",
            "                                                <span x-show='groupIsHighlighted(group)' class='text-xs font-bold px-3 py-1 rounded-full text-white'",
            "                                                    style='background: var(--accent-interactive)'>From your text</span>",
            "                                                <span x-show='group.dropPct > 0' class='deal-badge text-xs font-bold px-2 py-1 rounded-full'",
            "                                                    x-text=\"'↓' + group.dropPct + '% vs avg'\"></span>",
            "                                                <span x-show='group.priceDelta > 0' class='deal-badge text-xs font-bold px-2 py-1 rounded-full'",
            "                                                    x-text=\"'↓ $' + group.priceDelta + ' since yesterday'\"></span>",
            "                                            </div>",
            "                                            <div class='text-[15px] text-gray-500'>",
            "                                                <span class='font-semibold text-gray-800'>Dates:</span>",
            "                                                <span x-text=\"group.outDateFmt + ' — ' + group.retDateFmt\"></span>",
            "                                                &nbsp;|&nbsp;",
            "                                                <span class='font-semibold accent-text' x-text=\"group.times.length + ' time option' + (group.times.length !== 1 ? 's' : '')\"></span>",
            "                                            </div>",
            "                                        </div>",
            "                                        <div class='flex items-center gap-6 fare-row-price'>",
            "                                            <div class='text-right'>",
            "                                                <div class='price-text'><span class='mr-1'>$</span><span x-text='group.price'></span></div>",
            "                                                <div class='price-points' x-text=\"group.points.toLocaleString() + ' pts'\"></div>",
            "                                                <div class='text-xs earn-badge font-semibold' x-text=\"'+' + group.earn.toLocaleString() + ' pts'\"></div>",
            "                                            </div>",
            "                                            <div class='accent-text chevron-rotate' :class=\"expanded ? 'rotate-180' : ''\" style='transition: transform .3s' aria-hidden='true'>",
            "                                                <svg xmlns='http://www.w3.org/2000/svg' class='h-6 w-6' fill='none' viewBox='0 0 24 24' stroke='currentColor'><path stroke-linecap='round' stroke-linejoin='round' stroke-width='2' d='M19 9l-7 7-7-7'/></svg>",
            "                                            </div>",
            "                                        </div>",
            "                                    </button>",
            "                                    <div x-show='expanded' x-collapse x-cloak class='p-6 md:p-8 bg-gray-50 border-t border-gray-100'>",
            "                                        <h3 class='text-[13px] font-bold text-gray-500 uppercase tracking-wider mb-4'>Available Times</h3>",
            "                                        <div class='grid grid-cols-1 lg:grid-cols-2 gap-3'>",
            "                                            <template x-for='(time, ti) in group.times' :key=\"gi + '-' + ti\">",
            "                                                <div class='time-option-card'>",
            "                                                    <div class='time-option-times'>",
            "                                                        <div class='time-option-row'>",
            "                                                            <span class='time-option-label'>Outbound:</span>",
            "                                                            <span class='time-option-value' x-text='time.outDepFmt'></span>",
            "                                                        </div>",
            "                                                        <div class='time-option-row'>",
            "                                                            <span class='time-option-label'>Return:</span>",
            "                                                            <span class='time-option-value' x-text='time.retArrFmt'></span>",
            "                                                        </div>",
            "                                                    </div>",
            "                                                    <div class='time-option-actions'>",
            "                                                        <a x-show='time.url' :href='time.url' target='_blank' rel='noopener noreferrer' class='time-option-cta focus-ring'>Book</a>",
            "                                                        <a x-show='time.searchUrl' :href='time.searchUrl' target='_blank' rel='noopener noreferrer' class='time-option-cta time-option-cta-outline focus-ring'>Search dates</a>",
            "                                                        <button type='button' @click.stop='watchFare(group)' class='time-option-cta time-option-cta-outline focus-ring'>Watch</button>",
            "                                                    </div>",
            "                                                </div>",
            "                                            </template>",
            "                                        </div>",
            "                                    </div>",
            "                                </div>",
            "                            </div>",
            "                        </template>",
            "                        <div class='p-8 text-center text-gray-500' x-show=\"regionData[region]?.groups?.length && !(regionData[region]?.groups || []).some(g => groupMatches(g))\" x-cloak>",
            "                            No fares match your filters. Widen max price or choose All Airlines.",
            "                        </div>",
            "                        <div class='px-6 py-8' x-show='regionData[region]?.best'>",
            "                            <div class='flex items-start gap-4 p-6 best-value-box'>",
            "                                <div class='text-2xl' aria-hidden='true'>&#127775;</div>",
            "                                <div>",
            "                                    <div class='best-value-title mb-1' x-text=\"'Best value to ' + region\"></div>",
            "                                    <div class='text-gray-800 font-semibold text-lg'>",
            "                                        <span x-text=\"regionData[region].best.outDateFmt + ' — ' + regionData[region].best.retDateFmt\"></span>",
            "                                        &middot; <span x-text='regionData[region].best.airline'></span>",
            "                                        to <span x-text='regionData[region].best.destination'></span>",
            "                                        &middot; <span class='best-value-price' x-text=\"'$' + regionData[region].best.price\"></span>",
            "                                    </div>",
            "                                    <div class='text-sm text-gray-500 mt-1' x-text=\"regionData[region].groupCount + ' fare group' + (regionData[region].groupCount !== 1 ? 's' : '') + ' for this region'\"></div>",
            "                                </div>",
            "                            </div>",
            "                        </div>",
            "                        <p class='px-6 pb-6 text-center text-sm text-gray-500'>Use filters above to narrow results by price or airline.</p>",
            "                    </div>",
            "                </template>",
            "            </div>",
            "        </div>",
            "        </div>",
            "        </template>",
            "        <button type='button' x-show='showScrollTop' x-cloak @click='window.scrollTo({top: 0, behavior: \"smooth\"})' ",
            "            class='fixed bottom-6 right-6 scroll-top-btn focus-ring p-3 z-50' ",
            "            aria-label='Scroll to top'>",
            "            <svg xmlns='http://www.w3.org/2000/svg' class='h-6 w-6 mx-auto' fill='none' viewBox='0 0 24 24' stroke='currentColor'><path stroke-linecap='round' stroke-linejoin='round' stroke-width='2.5' d='M5 10l7-7m0 0l7 7m-7-7v18'/></svg>",
            "        </button>",
            "    </section>",
            f"    <script>window.__FLI_REGIONS = {regions_json};</script>",
            "    <script>",
            "        const FLI_WATCH_KEY = 'fli-watchlist';",
            "        function fliLoadWatchlist() {",
            "            try { return JSON.parse(localStorage.getItem(FLI_WATCH_KEY) || '[]'); }",
            "            catch (e) { return []; }",
            "        }",
            "        function fliSaveWatchlist(list) {",
            "            localStorage.setItem(FLI_WATCH_KEY, JSON.stringify(list.slice(0, 50)));",
            "        }",
            "        function fliFormatUpdatedAt(iso) {",
            "            if (!iso) return '';",
            "            const d = new Date(iso);",
            "            if (Number.isNaN(d.getTime())) return '';",
            "            return d.toLocaleString('en-US', {",
            "                weekday: 'short', month: 'short', day: '2-digit', year: 'numeric',",
            "                hour: 'numeric', minute: '2-digit', hour12: true,",
            f"                timeZone: '{DISPLAY_TIMEZONE}', timeZoneName: 'short',",
            "            });",
            "        }",
            "        function fliLastUpdatedLabel(meta) {",
            "            if (!meta) return '';",
            "            const formatted = meta.lastUpdatedAt",
            "                ? fliFormatUpdatedAt(meta.lastUpdatedAt)",
            "                : meta.lastUpdated;",
            "            return formatted ? 'Last updated: ' + formatted : '';",
            "        }",
            "        function flightTracker() {",
            "            return {",
            "                loading: true,",
            "                error: null,",
            "                activeTab: window.__FLI_REGIONS[0] || 'DFW',",
            "                regions: [],",
            "                deals: [],",
            "                regionData: {},",
            "                intlTabs: [],",
            "                airlines: [],",
            "                globalMaxPrice: 1500,",
            "                tabFilters: {},",
            "                showFilters: false,",
            "                showScrollTop: false,",
            "                weekendOnly: false,",
            "                domesticRegions: [],",
            "                watchlist: [],",
            "                watchToast: '',",
            "                showWatchPanel: false,",
            "                watchToastTimer: null,",
            "                highlightFare: null,",
            "                get maxPrice() {",
            "                    const f = this.tabFilters[this.activeTab];",
            "                    return f ? f.maxPrice : this.globalMaxPrice;",
            "                },",
            "                get airlineFilter() {",
            "                    const f = this.tabFilters[this.activeTab];",
            "                    return f ? f.airlineFilter : 'All';",
            "                },",
            "                ensureTabFilters(tab) {",
            "                    if (!this.tabFilters[tab]) {",
            "                        this.tabFilters[tab] = { maxPrice: this.globalMaxPrice, airlineFilter: 'All' };",
            "                    }",
            "                },",
            "                setMaxPrice(val) {",
            "                    this.ensureTabFilters(this.activeTab);",
            "                    this.tabFilters[this.activeTab].maxPrice = Number(val);",
            "                },",
            "                setAirlineFilter(val) {",
            "                    this.ensureTabFilters(this.activeTab);",
            "                    this.tabFilters[this.activeTab].airlineFilter = val;",
            "                },",
            "                groupMatches(group) {",
            "                    if ((this.airlineFilter !== 'All' && this.airlineFilter !== group.airline) || group.price > this.maxPrice) {",
            "                        return false;",
            "                    }",
            "                    if (this.weekendOnly && this.domesticRegions.includes(this.activeTab) && !group.weekendEscape) {",
            "                        return false;",
            "                    }",
            "                    return true;",
            "                },",
            "                resolveInitialTab(regions) {",
            "                    const params = new URLSearchParams(window.location.search);",
            "                    const tabParam = params.get('tab');",
            "                    if (tabParam && regions.includes(tabParam)) return tabParam;",
            "                    const hash = decodeURIComponent(window.location.hash.slice(1));",
            "                    if (hash && regions.includes(hash)) return hash;",
            "                    return regions[0] || 'DFW';",
            "                },",
            "                updateUrl(tab, replaceHighlight) {",
            "                    const url = new URL(window.location.href);",
            "                    url.searchParams.set('tab', tab);",
            "                    if (replaceHighlight) {",
            "                        ['o', 'd', 'out', 'ret', 'origin', 'dest', 'airline'].forEach((key) => url.searchParams.delete(key));",
            "                        this.highlightFare = null;",
            "                    }",
            "                    const keepHash = window.location.hash === '#premium-deals' ? '#premium-deals' : '';",
            "                    history.replaceState(null, '', url.pathname + url.search + keepHash);",
            "                },",
            "                setTab(tab) {",
            "                    this.activeTab = tab;",
            "                    this.ensureTabFilters(tab);",
            "                    this.updateUrl(tab, true);",
            "                },",
            "                groupIsHighlighted(group) {",
            "                    const h = this.highlightFare;",
            "                    if (!h || !group) return false;",
            "                    if (h.origin && group.origin !== h.origin) return false;",
            "                    if (h.dest && group.destination !== h.dest) return false;",
            "                    if (h.out && group.outDate !== h.out) return false;",
            "                    if (h.ret && group.retDate !== h.ret) return false;",
            "                    return true;",
            "                },",
            "                applyFareHighlight() {",
            "                    const params = new URLSearchParams(window.location.search);",
            "                    if (params.get('deal')) return;",
            "                    const origin = params.get('o') || params.get('origin');",
            "                    const dest = params.get('d') || params.get('dest');",
            "                    const out = params.get('out');",
            "                    const ret = params.get('ret');",
            "                    if (!origin && !dest && !out) return;",
            "                    this.highlightFare = { origin: origin || '', dest: dest || '', out: out || '', ret: ret || '' };",
            "                    const scrollToHighlight = () => {",
            "                        const el = document.querySelector('#flights .deal-highlight');",
            "                        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });",
            "                    };",
            "                    this.$nextTick(() => {",
            "                        scrollToHighlight();",
            "                        setTimeout(scrollToHighlight, 200);",
            "                    });",
            "                },",
            "                refreshWatchlist() {",
            "                    this.watchlist = fliLoadWatchlist();",
            "                },",
            "                watchFare(group) {",
            "                    const url = (group.times && group.times[0] && group.times[0].url) || '';",
            "                    const entry = {",
            "                        origin: group.origin,",
            "                        destination: group.destination,",
            "                        outDate: group.outDate,",
            "                        retDate: group.retDate,",
            "                        outDateFmt: group.outDateFmt,",
            "                        retDateFmt: group.retDateFmt,",
            "                        price: group.price,",
            "                        airline: group.airline,",
            "                        url: url,",
            "                        savedAt: Date.now(),",
            "                    };",
            "                    const list = fliLoadWatchlist().filter((w) => !(",
            "                        w.origin === entry.origin && w.destination === entry.destination",
            "                        && w.outDate === entry.outDate && w.retDate === entry.retDate",
            "                    ));",
            "                    list.unshift(entry);",
            "                    fliSaveWatchlist(list);",
            "                    this.refreshWatchlist();",
            "                    this.watchToast = 'Saved ' + entry.origin + '→' + entry.destination + ' to your watchlist';",
            "                    this.showWatchPanel = true;",
            "                    clearTimeout(this.watchToastTimer);",
            "                    this.watchToastTimer = setTimeout(() => { this.watchToast = ''; }, 5000);",
            "                },",
            "                removeWatch(index) {",
            "                    const list = fliLoadWatchlist();",
            "                    list.splice(index, 1);",
            "                    fliSaveWatchlist(list);",
            "                    this.refreshWatchlist();",
            "                },",
            "                handleWatchQuery() {",
            "                    const params = new URLSearchParams(window.location.search);",
            "                    const raw = params.get('watch') || params.get('track');",
            "                    if (!raw) return;",
            "                    const parts = raw.split(',');",
            "                    if (parts.length < 3) return;",
            "                    const [origin, destination, outDate, retDate = ''] = parts;",
            "                    this.watchFare({",
            "                        origin, destination, outDate, retDate,",
            "                        outDateFmt: outDate, retDateFmt: retDate || '—',",
            "                        price: null, airline: '', times: [{ url: '' }],",
            "                    });",
            "                    params.delete('watch');",
            "                    params.delete('track');",
            "                    const qs = params.toString();",
            "                    history.replaceState(null, '', window.location.pathname + (qs ? '?' + qs : '') + window.location.hash);",
            "                },",
            "                async init() {",
            "                    this.refreshWatchlist();",
            "                    try {",
            "                        const resp = await fetch('data/flights.json', { cache: 'no-store' });",
            "                        if (!resp.ok) throw new Error('Could not load flight data (' + resp.status + ')');",
            "                        const data = await resp.json();",
            "                        window.__FLI_META = {",
            "                            lastUpdated: data.lastUpdated,",
            "                            lastUpdatedAt: data.lastUpdatedAt,",
            "                        };",
            "                        this.regions = data.regions || window.__FLI_REGIONS;",
            "                        this.deals = data.deals || [];",
            "                        this.regionData = data.regionData || {};",
            "                        this.intlTabs = data.intlTabs || [];",
            "                        this.domesticRegions = data.domesticRegions || [];",
            "                        this.airlines = data.airlines || [];",
            "                        this.globalMaxPrice = data.maxPriceDefault || 1500;",
            "                        this.weekendOnly = new URLSearchParams(window.location.search).get('weekend') === '1';",
            "                        if (this.weekendOnly) this.showFilters = true;",
            "                        this.activeTab = this.resolveInitialTab(this.regions);",
            "                        this.ensureTabFilters(this.activeTab);",
            "                        this.updateUrl(this.activeTab);",
            "                        this.loading = false;",
            "                        this.applyFareHighlight();",
            "                        this.handleWatchQuery();",
            "                    } catch (err) {",
            "                        this.error = err.message || 'Failed to load flights';",
            "                        this.loading = false;",
            "                    }",
            "                },",
            "            };",
            "        }",
            "    </script>",
        ]
    )
    lines.extend(
        get_footer(
            [
                ("Chase Travel", "https://secure.chase.com/web/auth/dashboard#/dashboard/travel"),
                ("Source Code", "https://github.com/punitarani/fli"),
            ]
        )
    )

    atomic_write_text("public/index.html", "\n".join(lines))
    print("Report generated: public/index.html")


def render_heatmap(all_results: dict[str, list[dict]]) -> None:
    all_results = {
        name: drop_expired_flights(flights)
        for name, flights in normalized_results(all_results).items()
    }
    heatmap_data: dict[str, dict[str, dict]] = {}
    for region_name, flights in all_results.items():
        by_date: dict[str, dict] = {}
        for flight in priced_flights(flights):
            day = flight["out_date"]
            if day not in by_date or flight["price"] < by_date[day]["price"]:
                by_date[day] = flight
        heatmap_data[region_name] = by_date

    regions = list(REGIONS.keys())
    data_json = json.dumps(heatmap_data).replace("</", "<\\/")
    thresholds_json = json.dumps(HEATMAP_THRESHOLDS)
    region_types_json = json.dumps(
        {name: cfg.get("type", "domestic") for name, cfg in REGIONS.items()}
    )

    lines = get_base_html_head(
        "Fli-Tracker | Calendar Heatmap",
        "Visual calendar heatmap of best flight prices from SLC/PVU by destination region.",
    )
    lines.extend(
        [
            f"    <script>window.HEATMAP_DATA = {data_json};</script>",
            f"    <script>window.HEATMAP_THRESHOLDS = {thresholds_json};</script>",
            f"    <script>window.HEATMAP_REGION_TYPES = {region_types_json};</script>",
            f"    <script>window.HEATMAP_DEFAULT = {json.dumps(regions[0])};</script>",
            "    <script>",
            "        function heatmapPage() {",
            "            return {",
            "                activeRegion: window.HEATMAP_DEFAULT,",
            "                get heatmapData() { return window.HEATMAP_DATA; },",
            "                get thresholds() { return window.HEATMAP_THRESHOLDS; },",
            "                get regionTypes() { return window.HEATMAP_REGION_TYPES; },",
            "                heatmapClass(price, region) {",
            "                    const kind = this.regionTypes[region] || 'domestic';",
            "                    const t = this.thresholds[kind] || this.thresholds.domestic;",
            "                    if (price < t.low) return 'heatmap-low';",
            "                    if (price <= t.mid) return 'heatmap-mid';",
            "                    return 'heatmap-high';",
            "                },",
            "            };",
            "        }",
            "    </script>",
            get_skip_link("#main-content", "Skip to heatmap"),
            *render_nav("heatmap", [("index.html", "&larr; Back to Flights", True)]),
            "    <section id='main-content' class='py-12 px-6 max-w-5xl mx-auto scroll-mt-24' x-data='heatmapPage()'>",
            "        <div class='mb-8 text-center'>",
            "            <h3 class='text-3xl font-bold text-gray-800 mb-2'>Calendar Heatmap</h3>",
            "            <p class='text-gray-500'>Best outbound price per day — <span x-text='activeRegion'></span></p>",
            "        </div>",
            "        <div class='mb-6 overflow-x-auto tab-scroll tab-fade'>",
            "            <nav class='flex gap-4 min-w-max border-b border-gray-200 pb-1' role='tablist' aria-label='Destination regions'>",
        ]
    )
    for region in regions:
        region_esc = html.escape(region)
        lines.append(
            f"                <button type='button' role='tab' :aria-selected=\"activeRegion === '{region_esc}'\" "
            f"@click=\"activeRegion = '{region_esc}'\" "
            f":class=\"activeRegion === '{region_esc}' ? 'tab-active border-b-2' : 'tab-inactive'\" "
            f"class='tab-btn focus-ring whitespace-nowrap'>{region_esc}</button>"
        )
    lines.extend(
        [
            "            </nav>",
            "        </div>",
            "        <template x-for='region in Object.keys(heatmapData)' :key='region'>",
            "            <div x-show='activeRegion === region' x-cloak role='tabpanel' class='card-container bg-white border border-gray-200 p-6 overflow-x-auto'>",
            "                <p class='text-gray-500 text-center py-12' x-show='Object.keys(heatmapData[region] || {}).length === 0'>No data for this region yet.</p>",
            "                <div class='grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 lg:grid-cols-5 gap-3' x-show='Object.keys(heatmapData[region] || {}).length > 0'>",
            "                    <template x-for='[date, flight] in Object.entries(heatmapData[region] || {}).sort((a,b) => a[0].localeCompare(b[0]))' :key='date'>",
            "                        <a x-show='flight.url' :href='flight.url' target='_blank' rel='noopener noreferrer' class='heatmap-cell focus-ring' :class=\"heatmapClass(flight.price, region)\">",
            '                            <div class=\'text-xs opacity-90\' x-text=\'new Date(date + "T12:00:00").toLocaleDateString(undefined, {weekday:"short", month:"short", day:"numeric"})\'></div>',
            "                            <div class='text-lg font-bold' x-text=\"'$' + flight.price\"></div>",
            "                        </a>",
            "                        <div x-show='!flight.url' class='heatmap-cell' :class=\"heatmapClass(flight.price, region)\">",
            '                            <div class=\'text-xs opacity-90\' x-text=\'new Date(date + "T12:00:00").toLocaleDateString(undefined, {weekday:"short", month:"short", day:"numeric"})\'></div>',
            "                            <div class='text-lg font-bold' x-text=\"'$' + flight.price\"></div>",
            "                        </div>",
            "                    </template>",
            "                </div>",
            "            </div>",
            "        </template>",
            "    </section>",
        ]
    )
    lines.extend(get_footer())
    atomic_write_text("public/heatmap.html", "\n".join(lines))
    print("Heatmap generated: public/heatmap.html")


def render_history(all_results: dict[str, list[dict]]) -> None:
    all_results = normalized_results(all_results)
    db_path = "app/data/tracker.db"
    history: dict[str, dict[str, list]] = {
        region: {"labels": [], "prices": []} for region in REGIONS
    }

    if os.path.exists(db_path):
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        for region_name in REGIONS:
            rows = list(reversed(fetch_region_daily_mins(cursor, region_name)))
            history[region_name]["labels"] = [format_chart_date(row[0]) for row in rows]
            history[region_name]["prices"] = [row[1] for row in rows]
        conn.close()

    regions = list(REGIONS.keys())
    history_json = json.dumps(history).replace("</", "<\\/")

    lines = get_base_html_head(
        "Fli-Tracker | Price History",
        "Price trends over the last 14 recorded days for flights from SLC/PVU by destination region.",
        extra_scripts=[
            "    <script src='https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js'></script>"
        ],
    )
    lines.extend(
        [
            get_skip_link("#main-content", "Skip to chart"),
            *render_nav(
                "history",
                [
                    ("heatmap.html", "Heatmap", False),
                    ("index.html", "&larr; Flights", True),
                ],
            ),
            "    <section id='main-content' class='py-12 px-6 max-w-5xl mx-auto scroll-mt-24' x-data='historyPage()' x-init='init()'>",
            "        <div class='mb-8 text-center'>",
            "            <h3 class='text-3xl font-bold text-gray-800 mb-2'>Price Trends — Last 14 Recorded Days</h3>",
            "            <p class='text-gray-500'>Lowest fare for <span x-text='activeRegion'></span></p>",
            "        </div>",
            "        <div class='mb-6 overflow-x-auto tab-scroll tab-fade'>",
            "            <nav class='flex gap-4 min-w-max border-b border-gray-200 pb-1' role='tablist' aria-label='Destination regions'>",
        ]
    )
    for region in regions:
        region_esc = html.escape(region)
        lines.append(
            f"                <button type='button' role='tab' :aria-selected=\"activeRegion === '{region_esc}'\" "
            f"@click=\"activeRegion = '{region_esc}'\" "
            f":class=\"activeRegion === '{region_esc}' ? 'tab-active border-b-2' : 'tab-inactive'\" "
            f"class='tab-btn focus-ring whitespace-nowrap'>{region_esc}</button>"
        )
    lines.extend(
        [
            "            </nav>",
            "        </div>",
            "        <div role='tabpanel' class='card-container bg-white border border-gray-200 p-4 md:p-8' style='position:relative;height:50vh;min-height:300px'>",
            "            <canvas id='priceChart' x-show='hasData' x-cloak></canvas>",
            "            <p class='absolute inset-0 flex items-center justify-center text-gray-500' x-show='!hasData' x-cloak>No history yet for this region.</p>",
            "        </div>",
            "    </section>",
            f"    <script>window.HISTORY_DATA = {history_json}; window.HISTORY_DEFAULT = {json.dumps(regions[0])};</script>",
            "    <script>",
            "        let _priceChart = null;",
            "        function historyPage() {",
            "            return {",
            "                activeRegion: window.HISTORY_DEFAULT,",
            "                get hasData() {",
            "                    const d = window.HISTORY_DATA[this.activeRegion] || { labels: [], prices: [] };",
            "                    return d.labels && d.labels.length > 0;",
            "                },",
            "                init() { this.$nextTick(() => this.renderChart()); this.$watch('activeRegion', () => this.$nextTick(() => this.renderChart())); },",
            "                renderChart() {",
            "                    const canvas = document.getElementById('priceChart');",
            "                    if (!canvas || typeof Chart === 'undefined') return;",
            "                    const d = window.HISTORY_DATA[this.activeRegion] || { labels: [], prices: [] };",
            "                    if (_priceChart) _priceChart.destroy();",
            "                    if (!d.labels.length) { _priceChart = null; return; }",
            "                    const pointRadius = d.labels.length <= 2 ? 6 : 3;",
            "                    const ctx = canvas.getContext('2d'); if (!ctx) return; _priceChart = new Chart(ctx, {",
            "                        type: 'line',",
            "                        data: {",
            "                            labels: d.labels,",
            "                            datasets: [{ data: d.prices, borderColor: '#1A73E8', backgroundColor: 'rgba(26,115,232,0.12)', fill: true, tension: 0.4, borderWidth: 3, pointRadius, pointHoverRadius: pointRadius + 2 }]",
            "                        },",
            "                        options: {",
            "                            responsive: true,",
            "                            maintainAspectRatio: false,",
            "                            plugins: { legend: { display: false } },",
            "                            scales: { y: { ticks: { callback: (v) => '$' + v } } }",
            "                        }",
            "                    });",
            "                }",
            "            };",
            "        }",
            "    </script>",
        ]
    )
    lines.extend(get_footer())
    atomic_write_text("public/history.html", "\n".join(lines))
    print("History generated: public/history.html")


def main() -> None:
    all_results = load_results()
    source = OUTPUT_JSON if os.path.exists(OUTPUT_JSON) else None
    last_updated, last_updated_at = resolve_last_updated(source)

    if not all_results:
        print("No flight data found.")
        render_premium_deals_report(last_updated, last_updated_at)
        return

    has_priced = any(
        priced_flights(drop_expired_flights(flights)) for flights in all_results.values()
    )
    if not has_priced:
        render_premium_deals_report(last_updated, last_updated_at)
        if _existing_flights_json_has_data():
            print("No flight data in best_direct.json — keeping existing reports.")
            return
        print("No flight data found.")
        return

    hist_avg = update_history(all_results)
    prior_prices = load_prior_prices()
    render_index(all_results, last_updated, hist_avg, prior_prices, last_updated_at)
    render_premium_deals_report(last_updated, last_updated_at)
    render_heatmap(all_results)
    render_history(all_results)
    save_prior_prices(all_results)

    manifest_path = "public/manifest.json"
    if os.path.exists(manifest_path):
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        manifest["description"] = (
            "Daily curated multi-destination flight tracking from SLC/PVU — DFW, California, Europe, and more."
        )
        manifest["theme_color"] = "#1F2A37"
        manifest["background_color"] = "#F9FAFB"
        atomic_write_json(manifest_path, manifest)


if __name__ == "__main__":
    main()
