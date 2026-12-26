"""Multi-region flight search for Fli-Tracker.

Two-phase pipeline:
  Phase 1 — SearchDates (price-graph equivalent) to shortlist cheap date pairs.
  Phase 2 — SearchFlights on the shortlist for times, airlines, and booking URLs.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta
from threading import Lock

from fli.cli.utils import serialize_flight_result
from fli.core import (
    build_date_search_segments,
    build_flight_segments,
    parse_airlines,
    parse_cabin_class,
    parse_max_stops,
    resolve_airport,
)
from fli.models import DateSearchFilters, FlightSearchFilters, PassengerInfo
from fli.search import SearchDates, SearchFlights
from fli.search.dates import DatePrice
from tracker_config import (
    EXCLUDED_AIRLINES,
    MAX_FARE_GROUPS_PER_REGION,
    MAX_TIMES_PER_GROUP,
    OUTPUT_JSON,
    REGIONS,
    SHORTLIST_SIZE,
    SHORTLIST_SIZE_TEST,
    is_current_travel_date,
    region_active,
    region_adults,
    region_origins,
    region_trip_durations,
)
from tracker_io import atomic_write_json

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("find_direct")

_flight_searcher: SearchFlights | None = None
_dates_searcher: SearchDates | None = None
_searcher_lock = Lock()
_stats = {
    "dates_ok": 0,
    "dates_empty": 0,
    "flights_ok": 0,
    "flights_empty": 0,
    "flights_filtered": 0,
    "errors": 0,
}
_stats_lock = Lock()
MAX_RETRIES = 3
RETRY_BACKOFF_SEC = 2.0


def _get_flight_searcher() -> SearchFlights:
    global _flight_searcher
    with _searcher_lock:
        if _flight_searcher is None:
            _flight_searcher = SearchFlights()
        return _flight_searcher


def _get_dates_searcher() -> SearchDates:
    global _dates_searcher
    with _searcher_lock:
        if _dates_searcher is None:
            _dates_searcher = SearchDates()
        return _dates_searcher


def _domestic_time_valid(out_dep: datetime, ret_arr: datetime) -> bool:
    out_valid = False
    if out_dep.weekday() == 2 and out_dep.hour >= 12:
        out_valid = True
    elif out_dep.weekday() == 3 and out_dep.hour < 12:
        out_valid = True
    elif out_dep.weekday() == 4:
        out_valid = True
    return out_valid and ret_arr.hour < 16


def _domestic_date_pair_valid(out_date: datetime, ret_date: datetime) -> bool:
    if out_date.weekday() not in (2, 3, 4):
        return False
    return ret_date.weekday() in (5, 6)


def _flight_matches(flight: dict, r_type: str) -> bool:
    if flight.get("price") is None:
        return False
    try:
        out_dep = datetime.fromisoformat(flight["outbound"]["legs"][0]["departure_time"])
        ret_arr = datetime.fromisoformat(flight["return"]["legs"][-1]["arrival_time"])
    except (KeyError, TypeError, ValueError):
        return False
    if r_type == "domestic":
        return _domestic_time_valid(out_dep, ret_arr)
    return True


def _count_flights(all_results: dict[str, list[dict]]) -> int:
    return sum(len(flights) for flights in all_results.values())


def current_flights(flights: list[dict], *, today: datetime | None = None) -> list[dict]:
    """Keep fares whose outbound date is today or later."""
    return [
        flight
        for flight in flights
        if is_current_travel_date(flight.get("out_date") or "", today=today)
    ]


def restore_prior_region_if_empty(
    region_name: str,
    all_results: dict[str, list[dict]],
    prior_results: dict[str, list[dict]] | None,
    *,
    today: datetime | None = None,
) -> None:
    """When today's search finds nothing, keep still-bookable fares from yesterday."""
    if all_results.get(region_name):
        return
    if not prior_results:
        return
    kept = current_flights(prior_results.get(region_name, []), today=today)
    if not kept:
        return
    for flight in kept:
        flight["stale"] = True
    all_results[region_name] = kept
    log.info("%s: empty search — keeping %d prior current fares", region_name, len(kept))


def _load_checkpoint(*, force: bool) -> dict[str, list[dict]]:
    """Load prior results for resume; validate each region payload is a list of dicts."""
    all_results = {region: [] for region in REGIONS}
    if force or not os.path.exists(OUTPUT_JSON):
        return all_results

    try:
        with open(OUTPUT_JSON, encoding="utf-8") as handle:
            existing = json.load(handle)
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("Could not load existing results for resume: %s", exc)
        return all_results

    if not isinstance(existing, dict):
        log.warning("Ignoring checkpoint: root JSON value is not an object")
        return all_results

    for region_name in REGIONS:
        region_data = existing.get(region_name)
        if not isinstance(region_data, list):
            if region_data is not None:
                log.warning("Ignoring invalid checkpoint for %s (expected list)", region_name)
            continue
        valid_rows = [row for row in region_data if isinstance(row, dict)]
        if len(valid_rows) != len(region_data):
            log.warning(
                "Dropped %d invalid flight entries in %s checkpoint",
                len(region_data) - len(valid_rows),
                region_name,
            )
        all_results[region_name] = valid_rows

    return all_results


def _compute_exit_code(all_results: dict[str, list[dict]]) -> int:
    """Return 0 when the run produced usable output; 1 only on total failure."""
    has_results = any(len(flights) > 0 for flights in all_results.values())
    if has_results:
        if _stats["errors"] > 0:
            log.warning(
                "Search completed with %d errors; partial results saved to %s",
                _stats["errors"],
                OUTPUT_JSON,
            )
        return 0
    if _stats["errors"] > 0:
        log.error("Search failed with %d errors and no flights collected", _stats["errors"])
        return 1
    return 0


def _search_dates_route(
    origin: str,
    dest: str,
    start_date: str,
    end_date: str,
    trip_duration: int,
    max_stops: str,
    *,
    adults: int = 1,
) -> list[DatePrice]:
    try:
        origin_airport = resolve_airport(origin)
        dest_airport = resolve_airport(dest)
        stops = parse_max_stops(max_stops)
        seat = parse_cabin_class("ECONOMY")
        exclude_airlines = parse_airlines(EXCLUDED_AIRLINES)

        segments, trip_type = build_date_search_segments(
            origin=origin_airport,
            destination=dest_airport,
            start_date=start_date,
            trip_duration=trip_duration,
            is_round_trip=True,
        )
        filters = DateSearchFilters(
            trip_type=trip_type,
            passenger_info=PassengerInfo(adults=adults),
            flight_segments=segments,
            stops=stops,
            seat_type=seat,
            airlines_exclude=exclude_airlines,
            from_date=start_date,
            to_date=end_date,
            duration=trip_duration,
        )

        searcher = _get_dates_searcher()
        results: list[DatePrice] | None = None
        for attempt in range(MAX_RETRIES):
            try:
                results = searcher.search(filters)
                break
            except Exception as exc:
                if attempt < MAX_RETRIES - 1:
                    log.debug(
                        "Date search retry %d/%d %s→%s: %s",
                        attempt + 1,
                        MAX_RETRIES,
                        origin,
                        dest,
                        exc,
                    )
                    time.sleep(RETRY_BACKOFF_SEC * (attempt + 1) + random.uniform(0, 2))
                else:
                    raise exc

        if not results:
            with _stats_lock:
                _stats["dates_empty"] += 1
            return []

        with _stats_lock:
            _stats["dates_ok"] += 1
        return results
    except Exception as exc:
        with _stats_lock:
            _stats["errors"] += 1
        log.warning(
            "Date search failed %s→%s duration=%d: %s",
            origin,
            dest,
            trip_duration,
            exc,
        )
        return []


def _date_pairs_from_results(
    results: list[DatePrice],
    origin: str,
    dest: str,
    r_type: str,
) -> list[tuple[str, str, str, str, float]]:
    """Return (origin, dest, out_date, ret_date, price) candidates."""
    pairs: list[tuple[str, str, str, str, float]] = []
    for item in results:
        if item.price is None:
            continue
        if len(item.date) < 2:
            continue
        out_dt, ret_dt = item.date[0], item.date[1]
        if r_type == "domestic" and not _domestic_date_pair_valid(out_dt, ret_dt):
            continue
        pairs.append(
            (
                origin,
                dest,
                out_dt.strftime("%Y-%m-%d"),
                ret_dt.strftime("%Y-%m-%d"),
                float(item.price),
            )
        )
    return pairs


def _phase1_shortlist(
    region_name: str,
    config: dict,
    *,
    dom_start: str,
    dom_end: str,
    int_start: str,
    int_end: str,
    is_test: bool,
) -> list[tuple[str, str, str, str]]:
    r_type = config.get("type", "domestic")
    max_stops = config["max_stops"]
    start_date = dom_start if r_type == "domestic" else int_start
    end_date = dom_end if r_type == "domestic" else int_end
    durations = region_trip_durations(config)
    origins = region_origins(config)
    adults = region_adults(config)

    if is_test:
        start_dt = datetime.strptime(start_date, "%Y-%m-%d")
        end_date = (start_dt + timedelta(days=7)).strftime("%Y-%m-%d")

    candidates: list[tuple[str, str, str, str, float]] = []
    dates_calls = 0

    for origin in origins:
        for dest in config["destinations"]:
            for duration in durations:
                results = _search_dates_route(
                    origin,
                    dest,
                    start_date,
                    end_date,
                    duration,
                    max_stops,
                    adults=adults,
                )
                dates_calls += 1
                candidates.extend(_date_pairs_from_results(results, origin, dest, r_type))

    best: dict[tuple[str, str, str, str], float] = {}
    for origin, dest, out_d, ret_d, price in candidates:
        key = (origin, dest, out_d, ret_d)
        if key not in best or price < best[key]:
            best[key] = price

    preferred_nights = durations[0] if durations else 3

    def _rank_key(row: tuple[str, str, str, str, float]) -> tuple[float, int]:
        out_d, ret_d, price = row[2], row[3], row[4]
        try:
            nights = (
                datetime.strptime(ret_d, "%Y-%m-%d") - datetime.strptime(out_d, "%Y-%m-%d")
            ).days
        except ValueError:
            nights = preferred_nights
        return (price, abs(nights - preferred_nights))

    ranked = sorted(
        [
            (origin, dest, out_d, ret_d, best[(origin, dest, out_d, ret_d)])
            for origin, dest, out_d, ret_d in best
        ],
        key=_rank_key,
    )
    limit = SHORTLIST_SIZE_TEST if is_test else SHORTLIST_SIZE
    shortlist = [(o, d, out_d, ret_d) for o, d, out_d, ret_d, _ in ranked[:limit]]

    log.info(
        "%s phase 1: %d date API calls → %d candidates → shortlist %d",
        region_name,
        dates_calls,
        len(best),
        len(shortlist),
    )
    return shortlist


def _search_pair(
    origin: str,
    dest: str,
    out_date_str: str,
    ret_date_str: str,
    max_stops: str,
    r_type: str,
    *,
    adults: int = 1,
) -> list[dict]:
    matches: list[dict] = []
    passenger_info = PassengerInfo(adults=adults)
    try:
        origin_airport = resolve_airport(origin)
        dest_airport = resolve_airport(dest)
        stops = parse_max_stops(max_stops)
        seat = parse_cabin_class("ECONOMY")
        exclude_airlines = parse_airlines(EXCLUDED_AIRLINES)

        segments, trip_type = build_flight_segments(
            origin=origin_airport,
            destination=dest_airport,
            departure_date=out_date_str,
            return_date=ret_date_str,
        )
        filters = FlightSearchFilters(
            trip_type=trip_type,
            passenger_info=passenger_info,
            flight_segments=segments,
            stops=stops,
            seat_type=seat,
            airlines_exclude=exclude_airlines,
            show_all_results=True,
        )

        searcher = _get_flight_searcher()
        results = None
        for attempt in range(MAX_RETRIES):
            try:
                results = searcher.search(filters)
                break
            except Exception as exc:
                if attempt < MAX_RETRIES - 1:
                    log.debug(
                        "Flight search retry %d/%d %s→%s %s/%s: %s",
                        attempt + 1,
                        MAX_RETRIES,
                        origin,
                        dest,
                        out_date_str,
                        ret_date_str,
                        exc,
                    )
                    time.sleep(RETRY_BACKOFF_SEC * (attempt + 1) + random.uniform(0, 2))
                else:
                    raise exc

        if not results:
            with _stats_lock:
                _stats["flights_empty"] += 1
            return matches

        for result in results:
            booking_url = searcher.build_flight_booking_url(
                result,
                seat_type=seat,
                passenger_info=passenger_info,
            )
            flight = serialize_flight_result(result, booking_url=booking_url)
            if not _flight_matches(flight, r_type):
                with _stats_lock:
                    _stats["flights_filtered"] += 1
                continue
            airline_name = flight["outbound"]["legs"][0]["airline"]["name"]
            matches.append(
                {
                    "origin": origin,
                    "destination": dest,
                    "out_date": out_date_str,
                    "ret_date": ret_date_str,
                    "price": flight["price"],
                    "airline": airline_name,
                    "out_dep": flight["outbound"]["legs"][0]["departure_time"],
                    "ret_arr": flight["return"]["legs"][-1]["arrival_time"],
                    "url": flight.get("booking_url") or "",
                    "adults": adults,
                    "searched_at": datetime.now().isoformat(timespec="seconds"),
                    "stale": False,
                }
            )

        if matches:
            with _stats_lock:
                _stats["flights_ok"] += 1
    except Exception as exc:
        with _stats_lock:
            _stats["errors"] += 1
        log.warning(
            "Flight search failed %s→%s %s/%s: %s",
            origin,
            dest,
            out_date_str,
            ret_date_str,
            exc,
        )
    return matches


def _sort_region(flights: list[dict]) -> list[dict]:
    priced = [f for f in flights if f.get("price") is not None]
    priced.sort(key=lambda row: row["price"])
    return priced


def cap_region_results(flights: list[dict]) -> list[dict]:
    """Keep top fare groups and time options per group to limit JSON payload size."""
    priced = [f for f in flights if f.get("price") is not None]
    if not priced:
        return []

    groups: dict[tuple, list[dict]] = {}
    for flight in priced:
        key = (
            flight["origin"],
            flight.get("destination", ""),
            flight["airline"],
            flight["price"],
            flight["out_date"],
            flight["ret_date"],
        )
        groups.setdefault(key, []).append(flight)

    # Cap per origin-destination pair, not per region: a cheaper origin
    # (PVU) would otherwise fill every slot and hide the other origin (SLC).
    by_pair: dict[tuple, list[tuple]] = {}
    for key in sorted(groups.keys(), key=lambda k: k[3]):
        by_pair.setdefault((key[0], key[1]), []).append(key)
    capped: list[dict] = []
    for pair_keys in by_pair.values():
        for key in pair_keys[:MAX_FARE_GROUPS_PER_REGION]:
            capped.extend(groups[key][:MAX_TIMES_PER_GROUP])
    capped.sort(key=lambda row: row["price"])
    return capped


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Two-phase multi-region flight search (SearchDates → SearchFlights).",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help=f"Smoke test: narrow date window, shortlist={SHORTLIST_SIZE_TEST} pairs per region.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Re-search all regions instead of resuming from best_direct.json checkpoint.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the two-phase search across all configured regions."""
    args = _parse_args(argv)

    prior_results: dict[str, list[dict]] | None = None
    if args.force and os.path.exists(OUTPUT_JSON):
        prior_results = _load_checkpoint(force=False)
        if _count_flights(prior_results) == 0:
            prior_results = None

    all_results = _load_checkpoint(force=args.force)

    log.info(
        "Starting two-phase search (test=%s, resume=%s, shortlist=%d)",
        args.test,
        not args.force,
        SHORTLIST_SIZE_TEST if args.test else SHORTLIST_SIZE,
    )

    today = datetime.now()
    dom_start = (today + timedelta(days=14)).strftime("%Y-%m-%d")
    dom_end = (today + timedelta(days=74)).strftime("%Y-%m-%d")
    int_start = (today + timedelta(days=14)).strftime("%Y-%m-%d")
    int_end = (today + timedelta(days=42)).strftime("%Y-%m-%d")

    for region_name, config in REGIONS.items():
        if not region_active(region_name, today):
            log.info("Skipping %s — off-season for month %d", region_name, today.month)
            # Keep still-bookable prior fares instead of checkpointing an
            # empty region for the whole off-season.
            restore_prior_region_if_empty(region_name, all_results, prior_results)
            # Persist now: off-season regions are last in REGIONS, so no
            # later checkpoint write would save the restored fares.
            atomic_write_json(OUTPUT_JSON, all_results)
            continue
        if all_results[region_name] and not args.force:
            log.info(
                "Skipping %s — already have %d flights (use --force to re-search)",
                region_name,
                len(all_results[region_name]),
            )
            continue

        r_type = config.get("type", "domestic")
        log.info("=== Region: %s ===", region_name)

        shortlist = _phase1_shortlist(
            region_name,
            config,
            dom_start=dom_start,
            dom_end=dom_end,
            int_start=int_start,
            int_end=int_end,
            is_test=args.test,
        )

        if not shortlist:
            log.warning("%s: empty shortlist, skipping phase 2", region_name)
            restore_prior_region_if_empty(region_name, all_results, prior_results)
            atomic_write_json(OUTPUT_JSON, all_results)
            continue

        log.info("%s phase 2: %d flight searches", region_name, len(shortlist))
        adults = region_adults(config)
        for i, (origin, dest, out_date, ret_date) in enumerate(shortlist, start=1):
            flights = _search_pair(
                origin,
                dest,
                out_date,
                ret_date,
                config["max_stops"],
                r_type,
                adults=adults,
            )
            all_results[region_name].extend(flights)
            if i % 5 == 0 or i == len(shortlist):
                log.info(
                    "%s phase 2: %d/%d pairs searched, %d flights collected",
                    region_name,
                    i,
                    len(shortlist),
                    len(all_results[region_name]),
                )

        sorted_flights = _sort_region(all_results[region_name])
        all_results[region_name] = cap_region_results(sorted_flights)
        if not all_results[region_name]:
            restore_prior_region_if_empty(region_name, all_results, prior_results)
        atomic_write_json(OUTPUT_JSON, all_results)
        log.info("Checkpoint %s: %d flights", region_name, len(all_results[region_name]))

    log.info(
        "Search complete — dates_ok=%d dates_empty=%d flights_ok=%d flights_empty=%d "
        "flights_filtered=%d errors=%d",
        _stats["dates_ok"],
        _stats["dates_empty"],
        _stats["flights_ok"],
        _stats["flights_empty"],
        _stats["flights_filtered"],
        _stats["errors"],
    )
    for region_name in REGIONS:
        log.info("%s: %d matching flights", region_name, len(all_results[region_name]))

    if _count_flights(all_results) == 0 and prior_results is not None:
        kept_prior = {name: current_flights(flights) for name, flights in prior_results.items()}
        log.warning(
            "Search returned zero flights — preserving prior %s (%d current flights)",
            OUTPUT_JSON,
            _count_flights(kept_prior),
        )
        atomic_write_json(OUTPUT_JSON, kept_prior)
        # Distinct exit code: data is preserved but stale. The daily script
        # treats non-zero as failure, so alerts/report/deploy are skipped
        # instead of re-publishing yesterday's fares as fresh.
        return 3

    return _compute_exit_code(all_results)


if __name__ == "__main__":
    raise SystemExit(main())
