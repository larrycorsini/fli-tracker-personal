"""Headed-Chrome fallback for Google Flights searches the HTTP page no longer serves.

The public ``/travel/flights`` page used to inline shopping rows in ``ds:1``.
That blob is now a stub, and unsigned ``GetShoppingResults`` /
``GetCalendarPicker`` calls still come back as error 13. A normal Chrome
window — not headless, and not launched with WebDriver — can run the same
search the site runs for a person. The page signs those RPCs itself; this
module drives the form over the DevTools protocol and reads the responses.

Headless Chrome fills the form and even loads the calendar, but its shopping
call is rejected. The window is therefore real, placed off-screen, and reused
for the life of the process.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import pathlib
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fli.models.google_flights.base import MaxStops, SeatType, TripType
from fli.search._wire import parse_first_wrb_payload
from fli.search.exceptions import SearchClientError, SearchParseError, SearchRejectedError

logger = logging.getLogger(__name__)

_HOME = "https://www.google.com/travel/flights"
_SHOPPING = "GetShoppingResults"
_CALENDAR = "GetCalendarPicker"

_CABIN_LABEL = {
    SeatType.ECONOMY: "Economy",
    SeatType.PREMIUM_ECONOMY: "Premium economy",
    SeatType.BUSINESS: "Business",
    SeatType.FIRST: "First",
}

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
)

_lock = threading.Lock()
_session: _ChromeSession | None = None


class _locked:
    """Chrome lock with a deadline so one slow search cannot queue forever."""

    def __enter__(self):
        if not _lock.acquire(timeout=600):
            raise SearchClientError("Chrome search queue timed out after 600s")
        return self

    def __exit__(self, *exc):
        _lock.release()
        return False


def _invalidate_session() -> None:
    """Drop the shared Chrome session after a failure; next call restarts it."""
    global _session
    if _session is not None:
        try:
            _session.close()
        except Exception:  # noqa: BLE001
            pass
        _session = None


def browser_fallback_enabled() -> bool:
    """Whether a stub search page may be retried through Chrome.

    ``FLI_BROWSER=0`` disables the fallback. Offline tests set that so a
    canned page can never launch a browser.
    """
    return os.environ.get("FLI_BROWSER", "1").strip() != "0"


def chrome_binary() -> str | None:
    """Return a Chrome or Chromium executable, or ``None`` if none is installed."""
    override = os.environ.get("FLI_CHROME_PATH", "").strip()
    candidates = (override, *_CHROME_CANDIDATES) if override else _CHROME_CANDIDATES
    for candidate in candidates:
        if not candidate:
            continue
        path = Path(candidate)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        found = shutil.which(candidate)
        if found:
            return found
    return None


def payload_has_flight_slots(payload: Any) -> bool:
    """Whether a ``ds:1`` or shopping payload still has the flight-row slots.

    A live stub page is a short list with neither slot. An empty but genuine
    board still carries the lists, so this does not treat "no flights today"
    as a transport failure.
    """
    if not isinstance(payload, list) or len(payload) < 4:
        return False
    return isinstance(payload[2], list) or isinstance(payload[3], list)


def shopping_payload(
    filters: Any,
    *,
    currency: str | None,
    language: str | None,
    country: str | None,
) -> list[Any]:
    """Run one flights search in Chrome and return the shopping payload.

    Raises:
        SearchClientError: Chrome is missing or the page never finished.
        SearchRejectedError: Google rejected the signed shopping call.
        SearchParseError: The shopping body could not be decoded.

    """
    _require_browser()
    spec = _search_spec(filters, currency=currency, language=language, country=country)
    with _locked():
        session = _get_session()
        try:
            body = session.shop(spec)
        except Exception:
            _invalidate_session()
            raise
    return _decode_shopping(body)


def calendar_rows(
    filters: Any,
    *,
    currency: str | None,
    language: str | None,
    country: str | None,
) -> list[Any]:
    """Price a date range from Chrome's calendar picker.

    Returns the raw calendar rows. Each row is
    ``[depart_date, return_date, [[null, price], token], ...]``, which
    :class:`~fli.search.dates.SearchDates` already knows how to read.
    """
    _require_browser()
    spec = _search_spec(filters, currency=currency, language=language, country=country)
    spec["calendar"] = True
    spec["from_date"] = filters.from_date
    spec["to_date"] = filters.to_date
    if filters.trip_type == TripType.ROUND_TRIP:
        spec["duration"] = _round_trip_days(filters)
    with _locked():
        session = _get_session()
        try:
            priced = session.calendar(spec)
        except Exception:
            _invalidate_session()
            raise
    rows: list[Any] = []
    duration = _round_trip_days(filters) if filters.trip_type == TripType.ROUND_TRIP else None
    for day, price in priced:
        returned = None
        if duration:
            returned = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=duration)).strftime(
                "%Y-%m-%d"
            )
        rows.append([day, returned, [[None, price], None], 1])
    if not rows:
        with _lock:
            _invalidate_session()
        raise SearchParseError(
            "Chrome calendar search returned no priced dates — Google Flights "
            "may have changed the date picker."
        )
    return rows


def _require_browser() -> None:
    if not browser_fallback_enabled():
        raise SearchClientError(
            "Google Flights no longer inlines search results, and the Chrome "
            "fallback is disabled (FLI_BROWSER=0)."
        )
    if chrome_binary() is None:
        raise SearchClientError(
            "Google Flights no longer inlines search results. Install Google "
            "Chrome, or set FLI_CHROME_PATH to a Chrome or Chromium binary."
        )


def _iata(value: Any) -> str:
    name = getattr(value, "name", None)
    return (name or str(value)).removeprefix("_")


def _round_trip_days(filters: Any) -> int | None:
    """Stay length for a round-trip calendar search.

    ``DateSearchFilters.duration`` is optional in practice: the round-trip
    validator only runs when ``trip_type`` is already in the validation
    data, and the live fixtures omit the field. The segment dates still
    carry the stay length the calendar has to price.
    """
    duration = getattr(filters, "duration", None)
    if isinstance(duration, int) and duration > 0:
        return duration
    segments = getattr(filters, "flight_segments", None) or []
    if len(segments) < 2:
        return None
    start = datetime.strptime(segments[0].travel_date, "%Y-%m-%d")
    end = datetime.strptime(segments[1].travel_date, "%Y-%m-%d")
    days = (end - start).days
    return days if days > 0 else None


def _airport_codes(entries: Any) -> list[str]:
    codes: list[str] = []
    for entry in entries or []:
        code = _iata(entry[0] if isinstance(entry, list | tuple) else entry)
        if code and code not in codes:
            codes.append(code)
    return codes


def _search_spec(
    filters: Any,
    *,
    currency: str | None,
    language: str | None,
    country: str | None,
) -> dict[str, Any]:
    if filters.trip_type == TripType.MULTI_CITY:
        raise SearchClientError("Multi-city search is not available through the Chrome fallback.")
    segments = filters.flight_segments
    if not segments:
        raise SearchClientError("Search has no flight segments.")
    passengers = filters.passenger_info
    selected = segments[0].selected_flight
    selected_spec = None
    if selected is not None and selected.legs:
        leg = selected.legs[0]
        hour = leg.departure_datetime.hour % 12 or 12
        suffix = "AM" if leg.departure_datetime.hour < 12 else "PM"
        selected_spec = {
            "airline": selected.primary_airline_name or _iata(leg.airline),
            "flight_number": str(leg.flight_number),
            "depart": f"{hour}:{leg.departure_datetime.minute:02d} {suffix}",
            "price": selected.price,
        }
    return_date = None
    if filters.trip_type == TripType.ROUND_TRIP and len(segments) > 1:
        return_date = segments[1].travel_date
    return {
        "home": (
            f"{_HOME}?hl={language or 'en'}&gl={country or 'US'}"
            + (f"&curr={currency}" if currency else "")
        ),
        "one_way": filters.trip_type == TripType.ONE_WAY,
        "origins": _airport_codes(segments[0].departure_airport),
        "destinations": _airport_codes(segments[0].arrival_airport),
        "depart": segments[0].travel_date,
        "return_date": return_date,
        "adults": passengers.adults,
        "children": passengers.children,
        "infants_seat": passengers.infants_in_seat,
        "infants_lap": passengers.infants_on_lap,
        "cabin": _CABIN_LABEL.get(filters.seat_type, "Economy"),
        "selected": selected_spec,
        "stops": getattr(filters, "stops", MaxStops.ANY).value,
        "layover_min": getattr(
            getattr(filters, "layover_restrictions", None), "min_duration", None
        ),
        "layover_max": getattr(
            getattr(filters, "layover_restrictions", None), "max_duration", None
        ),
    }


def _decode_shopping(body: str) -> list[Any]:
    try:
        payload = parse_first_wrb_payload(body)
    except SearchRejectedError:
        raise
    except Exception as exc:
        raise SearchParseError(f"Chrome shopping response could not be decoded: {exc}") from exc
    if not isinstance(payload, list):
        raise SearchParseError("Chrome shopping response was not a flight payload.")
    return payload


def _extract_calendar_prices(body: str) -> list[tuple[str, float]]:
    """Pull ``(YYYY-MM-DD, price)`` pairs out of a GetCalendarPicker body.

    Calendar rows look like ``[depart, return, [[null, price], token], ...]``
    nested inside the wrb payload; walk the decoded structure and collect
    every list matching that shape rather than assuming a fixed index.
    """
    try:
        payload = parse_first_wrb_payload(body)
    except Exception:
        return []
    found: dict[str, float] = {}
    stack: list[Any] = [payload]
    while stack:
        node = stack.pop()
        if not isinstance(node, list):
            continue
        if (
            len(node) > 2
            and isinstance(node[0], str)
            and len(node[0]) == 10
            and node[0][4] == "-"
            and node[0][7] == "-"
            and isinstance(node[2], list)
            and node[2]
            and isinstance(node[2][0], list)
            and len(node[2][0]) > 1
            and isinstance(node[2][0][1], int | float)
        ):
            found[node[0]] = float(node[2][0][1])
        stack.extend(item for item in node if isinstance(item, list))
    return sorted(found.items())


def _get_session() -> _ChromeSession:
    global _session
    if _session is None or not _session.alive():
        if _session is not None:
            _session.close()
        _session = _ChromeSession()
        try:
            _session.start()
        except Exception:
            # Never leak a half-started Chrome/Xvfb/profile: clean up and
            # forget the session so the next call starts fresh.
            _session.close()
            _session = None
            raise
    return _session


def _shutdown_session() -> None:
    global _session
    if _session is not None:
        _session.close()
        _session = None


atexit.register(_shutdown_session)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _ChromeSession:
    """One off-screen Chrome window and its DevTools connection."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen[bytes] | None = None
        self._xvfb: subprocess.Popen[bytes] | None = None
        self._profile: tempfile.TemporaryDirectory[str] | None = None
        self._sock: Any = None
        self._msg_id = 0
        self._events: list[dict[str, Any]] = []
        self._port = 0
        self._owned_display: str | None = None

    def alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None and self._sock is not None

    def start(self) -> None:
        binary = chrome_binary()
        if binary is None:
            raise SearchClientError("Chrome is not installed.")
        self._ensure_display()
        self._profile = tempfile.TemporaryDirectory(
            prefix="fli-chrome-",
            ignore_cleanup_errors=True,
        )
        self._port = _free_port()
        # Keep the window off the Mac desktop. On Linux/Xvfb the virtual
        # screen is only as large as the display, so an off-screen window
        # would miss the mouse clicks that select a round-trip flight.
        window_position = "-2400,0" if sys.platform == "darwin" else "0,0"
        command = [
            binary,
            f"--remote-debugging-port={self._port}",
            f"--user-data-dir={self._profile.name}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--window-size=1280,900",
            f"--window-position={window_position}",
        ]
        if sys.platform != "darwin":
            command.extend(["--disable-gpu", "--disable-dev-shm-usage"])
        if os.environ.get("CI") or (hasattr(os, "geteuid") and os.geteuid() == 0):
            command.append("--no-sandbox")
        command.append("about:blank")
        self._proc = subprocess.Popen(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.time() + 20
        last_error = "Chrome did not open a debugging port"
        while time.time() < deadline:
            if self._proc.poll() is not None:
                raise SearchClientError("Chrome exited before the search fallback could attach.")
            try:
                self._connect()
                return
            except Exception as exc:  # noqa: BLE001 — retry until the port is up
                last_error = str(exc)
                time.sleep(0.2)
        raise SearchClientError(f"Could not attach to Chrome: {last_error}")

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        if self._xvfb is not None and self._xvfb.poll() is None:
            self._xvfb.terminate()
            try:
                self._xvfb.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._xvfb.kill()
        self._xvfb = None
        if self._owned_display and os.environ.get("DISPLAY") == self._owned_display:
            del os.environ["DISPLAY"]
        self._owned_display = None
        if self._profile is not None:
            try:
                self._profile.cleanup()
            except OSError:
                pass
            self._profile = None

    def shop(self, spec: dict[str, Any]) -> str:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                self._open_home(spec["home"])
                self._run_form(spec, calendar=False)
                body = self._wait_for_rpc(_SHOPPING, timeout=35)
                body = self._apply_layover_filters(spec, body)
                if spec.get("selected"):
                    self._wait_for_results()
                    self._click_selected(spec["selected"])
                    body = self._wait_for_rpc(_SHOPPING, timeout=35)
                    body = self._apply_layover_filters(spec, body)
                return body
            except SearchClientError as exc:
                last_error = exc
                logger.info("Chrome search attempt %d failed: %s", attempt + 1, exc)
                if attempt == 0:
                    time.sleep(5)
        assert last_error is not None
        raise last_error

    def calendar(self, spec: dict[str, Any]) -> list[tuple[str, float]]:
        """Return ``(YYYY-MM-DD, price)`` pairs shown by the date picker."""
        for attempt in range(2):
            priced = self._calendar_once(spec)
            if priced:
                return priced
            logger.warning("Chrome calendar attempt %d found no priced dates", attempt + 1)
            if attempt < 1:
                time.sleep(10)
        logger.warning("Calendar picker diagnostics: %s", self._calendar_diagnostics())
        return []

    def _calendar_diagnostics(self) -> str:
        """Describe the picker DOM when no priced dates were found."""
        try:
            info = self._evaluate(
                """
                (() => {
                  const labels = [...document.querySelectorAll('[aria-label]')]
                    .map(el => el.getAttribute('aria-label') || '');
                  const dated = labels.filter(l => /, [A-Za-z]+ \\d{1,2}, \\d{4}/.test(l));
                  const priced = labels.filter(l => /\\$[0-9,]+/.test(l));
                  return {
                    url: location.href,
                    title: document.title,
                    datedCells: dated.length,
                    pricedLabels: priced.length,
                    sampleDated: dated.slice(0, 3),
                    samplePriced: priced.slice(0, 3),
                    bodyStart: (document.body.innerText || '').slice(0, 300),
                  };
                })()
                """
            )
        except Exception as exc:  # diagnostics must never mask the failure
            return f"unavailable ({exc})"
        return repr(info)

    def _calendar_once(self, spec: dict[str, Any]) -> list[tuple[str, float]]:
        self._open_home(spec["home"])
        self._run_form(spec, calendar=True)
        found: dict[str, float] = {}
        try:
            body = self._wait_for_rpc(_CALENDAR, timeout=20)
            # Prices live in the RPC body even when the picker DOM never
            # renders them (observed in CI: 365 dated cells, no prices).
            for day, price in _extract_calendar_prices(body):
                found[day] = price
            if not found:
                import re

                dates_in_body = re.findall(r"20\d\d-\d\d-\d\d", body)
                logger.warning(
                    "Calendar RPC body unparsed: len=%d dates=%d sample=%r head=%r",
                    len(body),
                    len(dates_in_body),
                    dates_in_body[:5],
                    body[:400],
                )
        except SearchClientError as exc:
            # Rejected RPC means no picker prices either (observed in CI);
            # bail now so the caller can sample flight searches instead of
            # burning minutes polling and paging an unpriced picker.
            logger.warning("Calendar RPC not usable (%s); giving up on picker", exc)
            return []
        if not found:
            # Prices can render after the RPC lands (slower in CI); poll the
            # picker instead of scraping once immediately.
            for _ in range(15):
                if self._scrape_calendar():
                    break
                time.sleep(1.0)
        for _ in range(14):
            for day, price in self._scrape_calendar():
                found[day] = price
            if any(day >= spec["to_date"] for day in found):
                break
            if not self._evaluate(
                """
                (() => {
                  const next = [...document.querySelectorAll('button')]
                    .find(b => (b.getAttribute('aria-label') || '') === 'Next');
                  if (!next) return false;
                  next.click();
                  return true;
                })()
                """
            ):
                break
            try:
                body = self._wait_for_rpc(_CALENDAR, timeout=6)
                for day, price in _extract_calendar_prices(body):
                    found[day] = price
            except SearchClientError:
                time.sleep(1.2)
        start = spec["from_date"]
        stop = spec["to_date"]
        priced = sorted((day, price) for day, price in found.items() if start <= day <= stop)
        if not priced:
            days = sorted(found)
            logger.warning(
                "Calendar priced none in %s..%s; found %d dates %s",
                start,
                stop,
                len(days),
                (days[0], days[-1]) if days else None,
            )
        return priced

    def _scrape_calendar(self) -> list[tuple[str, float]]:
        rows = self._evaluate(
            """
            (() => {
              const months = {
                January: '01', February: '02', March: '03', April: '04',
                May: '05', June: '06', July: '07', August: '08',
                September: '09', October: '10', November: '11', December: '12'
              };
              const out = [];
              for (const cell of document.querySelectorAll('[aria-label]')) {
                const label = cell.getAttribute('aria-label') || '';
                const match = label.match(/, ([A-Za-z]+) (\\d{1,2}), (\\d{4})/);
                if (!match || !months[match[1]]) continue;
                // Price placement varies by page variant: cell text,
                // aria-label, parent, or grandparent may carry it.
                const sources = [
                  cell.innerText || '',
                  label,
                  cell.parentElement ? (cell.parentElement.innerText || '') : '',
                ];
                let price = null;
                for (const source of sources) {
                  price = source.match(/\\$([0-9,]+)/);
                  if (price) break;
                }
                if (!price) continue;
                const month = months[match[1]];
                const day = String(match[2]).padStart(2, '0');
                out.push([match[3] + '-' + month + '-' + day, Number(price[1].replace(/,/g, ''))]);
              }
              return out;
            })()
            """
        )
        if not isinstance(rows, list):
            return []
        scraped: list[tuple[str, float]] = []
        for row in rows:
            if isinstance(row, list) and len(row) == 2 and isinstance(row[1], int | float):
                scraped.append((str(row[0]), float(row[1])))
        return scraped

    def _open_home(self, url: str) -> None:
        self._call("Network.enable")
        self._call("Page.enable")
        self._call("Runtime.enable")
        self._events.clear()
        self._call("Page.navigate", {"url": url})
        self._wait_until(
            "document.readyState === 'complete'"
            " && !!document.querySelector('input')"
            " && !location.pathname.includes('/search')",
            timeout=20,
        )
        self._dismiss_consent()

    def _dismiss_consent(self) -> None:
        self._evaluate(
            """
            (() => {
              const labels = ['Accept all', 'I agree', 'Accept'];
              const btn = [...document.querySelectorAll('button')]
                .find(b => labels.includes((b.innerText || '').trim()));
              if (btn) btn.click();
              return true;
            })()
            """
        )

    def _run_form(self, spec: dict[str, Any], *, calendar: bool) -> None:
        result = self._evaluate(_FORM_JS, arg=spec, timeout=60)
        if not isinstance(result, dict) or not result.get("ok"):
            detail = result.get("error") if isinstance(result, dict) else result
            raise SearchClientError(f"Chrome could not fill the Google Flights form: {detail}")
        if calendar:
            return
        # Search click happens inside the form script.

    def _apply_layover_filters(self, spec: dict[str, Any], body: str) -> str:
        """Ask Google to reprice with the requested layover bounds.

        The first shopping board is the unfiltered short list. A minimum
        layover can exclude every row on that list even when longer
        connections exist, so the slider has to run before the payload is
        treated as the answer.
        """
        minimum = spec.get("layover_min")
        maximum = spec.get("layover_max")
        if minimum is None and maximum is None:
            return body
        self._wait_for_results()
        opened = self._evaluate(
            """
            (() => {
              const btn = [...document.querySelectorAll('button, [role="button"]')]
                .find((el) => ((el.innerText || '') + (el.getAttribute('aria-label') || ''))
                  .includes('All filters'));
              if (!btn) return false;
              btn.click();
              return true;
            })()
            """
        )
        if opened is not True:
            raise SearchClientError("Chrome could not open the Google Flights filters.")
        time.sleep(0.6)
        changed = self._evaluate(
            f"""
            (() => {{
              const setRange = (label, value) => {{
                if (value == null) return true;
                const el = document.querySelector('input[aria-label="' + label + '"]');
                if (!el) return false;
                const min = Number(el.min || value);
                const max = Number(el.max || value);
                const step = Number(el.step || 1);
                let next = Math.min(max, Math.max(min, Number(value)));
                if (step > 0) next = Math.round(next / step) * step;
                el.value = String(next);
                el.dispatchEvent(new Event('input', {{bubbles: true}}));
                el.dispatchEvent(new Event('change', {{bubbles: true}}));
                return true;
              }};
              return setRange('Minimum layover duration', {json.dumps(minimum)})
                && setRange('Maximum layover duration', {json.dumps(maximum)});
            }})()
            """
        )
        if changed is not True:
            raise SearchClientError("Chrome could not set the layover duration filters.")
        return self._wait_for_rpc(_SHOPPING, timeout=35)

    def _wait_for_results(self) -> None:
        self._wait_until(
            "[...document.querySelectorAll('li')].some((el) => {"
            " const text = el.innerText || '';"
            " return /\\$[0-9]/.test(text) && /\\b(AM|PM)\\b/.test(text);"
            "})",
            timeout=20,
        )

    def _click_selected(self, selected: dict[str, Any]) -> None:
        # Result cards show the departure time, airline and price. The flight
        # number is usually hidden until the card is expanded. A script click
        # on an inner node does not select the flight; Chrome needs a real
        # pointer event on the result row.
        price = selected.get("price")
        price_texts: list[str] = []
        if isinstance(price, int | float):
            rounded = int(round(price))
            price_texts = [f"${rounded}", f"${rounded:,}"]
        box = self._evaluate(
            f"""
            (() => {{
              const depart = {json.dumps(selected.get("depart", ""))};
              const airline = {json.dumps(selected.get("airline", ""))};
              const prices = {json.dumps(price_texts)};
              const card = [...document.querySelectorAll('li')].find((el) => {{
                const text = el.innerText || '';
                if (!text || text.length > 500) return false;
                return text.includes(depart)
                  && (!airline || text.includes(airline))
                  && (!prices.length || prices.some((price) => new RegExp('(^|[^0-9])' + price.replace(/[$]/g, '\\$') + '([^0-9]|$)').test(text)));
              }});
              if (!card) return null;
              card.scrollIntoView({{block: 'center'}});
              const rect = card.getBoundingClientRect();
              return {{x: rect.x + rect.width / 2, y: rect.y + Math.min(rect.height / 2, 24)}};
            }})()
            """
        )
        if not isinstance(box, dict) or "x" not in box or "y" not in box:
            raise SearchClientError(
                "Chrome found the outbound flights but could not select "
                f"{selected.get('airline', '')} {selected.get('depart', '')}."
            )
        self._mouse_click(float(box["x"]), float(box["y"]))

    def _mouse_click(self, x: float, y: float) -> None:
        self._call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
        self._call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
        )
        self._call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
        )

    def _wait_for_rpc(self, rpc_name: str, *, timeout: float) -> str:
        deadline = time.time() + timeout
        pending: dict[str, str] = {}
        finished: set[str] = set()
        while time.time() < deadline:
            self._drain(0.3)
            for event in self._events:
                method = event.get("method")
                params = event.get("params") or {}
                if method == "Network.responseReceived":
                    url = (params.get("response") or {}).get("url") or ""
                    if rpc_name in url:
                        pending[params.get("requestId", "")] = url
                if method == "Network.loadingFinished":
                    request_id = params.get("requestId")
                    if request_id:
                        finished.add(request_id)
            self._events.clear()
            ready = [request_id for request_id in pending if request_id in finished]
            if not ready:
                continue
            body = self._response_body(ready[-1])
            if _is_rejection(body):
                raise SearchRejectedError(
                    13,
                    detail="Chrome shopping call was rejected",
                )
            if len(body) < 200:
                raise SearchParseError(f"Chrome {rpc_name} response was too short to be a result.")
            return body
        raise SearchClientError(
            f"Chrome did not receive a {rpc_name} response from Google Flights."
        )

    def _response_body(self, request_id: str) -> str:
        result = self._call("Network.getResponseBody", {"requestId": request_id})
        body = (result.get("result") or {}).get("body") or ""
        if (result.get("result") or {}).get("base64Encoded"):
            import base64

            body = base64.b64decode(body).decode("utf-8", "replace")
        return body

    def _wait_until(self, expression: str, *, timeout: float) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if self._evaluate(expression):
                    return
            except SearchClientError:
                pass
            time.sleep(0.25)
        raise SearchClientError("Google Flights page did not finish loading in Chrome.")

    def _evaluate(self, expression: str, *, arg: Any = None, timeout: float = 20) -> Any:
        if arg is not None and not expression.lstrip().startswith("(async"):
            # Callers that pass ``arg`` must be a function expression.
            expression = f"({expression})({json.dumps(arg)})"
        elif arg is not None:
            expression = f"({expression})({json.dumps(arg)})"
        result = self._call(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": True,
            },
            timeout=timeout,
        )
        if result.get("result", {}).get("exceptionDetails"):
            detail = result["result"]["exceptionDetails"]
            raise SearchClientError(f"Chrome script failed: {detail.get('text', detail)}")
        return (result.get("result") or {}).get("result", {}).get("value")

    def _connect(self) -> None:
        import websockets.sync.client as wsclient

        with urllib.request.urlopen(f"http://127.0.0.1:{self._port}/json/list", timeout=2) as resp:
            pages = json.loads(resp.read().decode())
        page = next(item for item in pages if item.get("type") == "page")
        self._sock = wsclient.connect(page["webSocketDebuggerUrl"], max_size=80_000_000)
        self._msg_id = 0
        self._events = []

    def _call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 20) -> dict:
        if self._sock is None:
            raise SearchClientError("Chrome debugging connection is closed.")
        self._msg_id += 1
        msg_id = self._msg_id
        try:
            self._sock.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        except Exception as exc:  # noqa: BLE001 — dead socket = transport failure
            raise SearchClientError(f"Chrome DevTools send failed: {exc}") from exc
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                raw = self._sock.recv(timeout=max(0.1, deadline - time.time()))
            except TimeoutError:
                continue
            except Exception as exc:  # noqa: BLE001
                raise SearchClientError(f"Chrome DevTools recv failed: {exc}") from exc
            data = json.loads(raw)
            if data.get("id") == msg_id:
                if "error" in data:
                    raise SearchClientError(f"Chrome DevTools error: {data['error']}")
                return data
            self._events.append(data)
        raise SearchClientError(f"Chrome DevTools call timed out: {method}")

    def _drain(self, timeout: float) -> None:
        if self._sock is None:
            return
        try:
            raw = self._sock.recv(timeout=timeout)
        except Exception:  # noqa: BLE001 — timeout means no event arrived
            return
        self._events.append(json.loads(raw))

    def _ensure_display(self) -> None:
        if sys.platform == "darwin" or os.environ.get("DISPLAY"):
            return
        xvfb = shutil.which("Xvfb")
        if xvfb is None:
            raise SearchClientError(
                "Chrome needs a display for Google Flights searches. Install Xvfb or set DISPLAY."
            )
        display = f":{80 + (os.getpid() % 20)}"
        self._xvfb = subprocess.Popen(
            [xvfb, display, "-screen", "0", "1400x1000x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        os.environ["DISPLAY"] = display
        self._owned_display = display
        # Poll until Xvfb accepts connections instead of a fixed sleep.
        for _ in range(50):
            if self._xvfb.poll() is not None:
                raise SearchClientError("Xvfb exited before Chrome could start")
            if pathlib.Path(f"/tmp/.X11-unix/X{display[1:]}").exists():
                break
            time.sleep(0.1)


def _is_rejection(body: str) -> bool:
    return '"wrb.fr"' in body and "[13," in body and len(body) < 2000


# Filled by ``_ChromeSession._run_form``. The spec is the JSON argument.
_FORM_JS = r"""
async (spec) => {
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const labelOf = (el) => ((el.getAttribute('aria-label') || '') + ' ' + (el.innerText || ''));
  const clickText = (text) => {
    const nodes = [...document.querySelectorAll('[role="option"], button, li')];
    const el = nodes.find((node) => (node.innerText || '').trim() === text);
    if (!el) return false;
    el.click();
    return true;
  };
  const setTrip = async () => {
    const want = spec.one_way ? 'One way' : 'Round trip';
    const trip = [...document.querySelectorAll('[role="combobox"], button')]
      .find((el) => /^(Round trip|One way|Multi-city)/.test((el.innerText || '').trim())
        || /Round trip|One way|Multi-city/.test(el.getAttribute('aria-label') || ''));
    if (!trip) return false;
    const current = ((trip.getAttribute('aria-label') || '') + ' ' + (trip.innerText || ''));
    const other = want === 'One way' ? 'Round trip' : 'One way';
    if (current.includes(want) && !current.includes(other)) {
      return true;
    }
    trip.click();
    await sleep(400);
    const opt = [...document.querySelectorAll('[role="option"]')]
      .find((node) => (node.innerText || '').trim() === want);
    if (!opt) return false;
    opt.click();
    await sleep(400);
    const again = [...document.querySelectorAll('[role="combobox"], button')]
      .find((el) => /Round trip|One way|Multi-city/.test(
        (el.getAttribute('aria-label') || '') + ' ' + (el.innerText || '')
      ));
    const shown = again
      ? ((again.getAttribute('aria-label') || '') + ' ' + (again.innerText || ''))
      : '';
    return shown.includes(want);
  };
  const setPassengers = async () => {
    const opener = [...document.querySelectorAll('button')]
      .find((el) => /passenger/i.test(labelOf(el)));
    const solo = spec.adults === 1 && !spec.children && !spec.infants_seat && !spec.infants_lap;
    if (!opener) return solo;
    const current = labelOf(opener);
    if (solo && /^1\b/.test(current.trim())) {
      return true;
    }
    opener.click();
    await sleep(300);
        const bump = async (addLabel, removeLabel, target) => {
      for (let i = 0; i < 9; i++) {
        const add = [...document.querySelectorAll('button')]
          .find((el) => (el.getAttribute('aria-label') || '') === addLabel);
        const remove = [...document.querySelectorAll('button')]
          .find((el) => (el.getAttribute('aria-label') || '') === removeLabel);
        // "Add child aged 2 to 11" contains digits that are not the count.
        // Keep walking up until the row says "1 adult" / "0 children".
        let row = add;
        let count = 0;
        let found = false;
        for (let depth = 0; depth < 6 && row; depth++) {
          row = row.parentElement;
          const text = row ? (row.innerText || '') : '';
          const match = text.match(/(\d+)\s+(adult|child|infant)/i);
          if (match && text.length < 220) {
            count = Number(match[1]);
            found = true;
            break;
          }
        }
        if (!found) return false;
        if (count === target) return true;
        if (count < target && add) add.click();
        else if (count > target && remove) remove.click();
        else return false;
        await sleep(150);
      }
      return false;
    };
    const ok = (await bump('Add adult', 'Remove adult', spec.adults))
      && (await bump('Add child aged 2 to 11', 'Remove child aged 2 to 11', spec.children))
      && (await bump('Add infant in seat', 'Remove infant in seat', spec.infants_seat))
      && (await bump('Add infant on lap', 'Remove infant on lap', spec.infants_lap));
    clickText('Done');
    await sleep(200);
    return ok;
  };
  const setCabin = async () => {
    if (!spec.cabin || spec.cabin === 'Economy') return true;
    const cabin = [...document.querySelectorAll('[role="combobox"], button')]
      .find((el) => /Economy|Premium economy|Business|First/.test(labelOf(el)));
    if (!cabin) return false;
    if (labelOf(cabin).includes(spec.cabin)) return true;
    cabin.click();
    await sleep(300);
    return clickText(spec.cabin);
  };
  const typeInto = async (text) => {
    const el = document.activeElement;
    if (!el) return;
    el.focus();
    if ('value' in el) {
      el.value = '';
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }
    for (const ch of text) {
      if ('value' in el) el.value += ch;
      el.dispatchEvent(new InputEvent('input', {
        bubbles: true, data: ch, inputType: 'insertText'
      }));
    }
  };
  const fieldInput = (field) => [...document.querySelectorAll('input')]
    .find((el) => (el.getAttribute('aria-label') || '').startsWith(field));
  const fieldHasCode = (field, code) => {
    const input = fieldInput(field);
    return !!(input && (input.getAttribute('aria-label') || '').includes(code));
  };
  const closeAirportDialog = async (label) => {
    const dialog = [...document.querySelectorAll('[role="dialog"]')]
      .find((el) => (el.getAttribute('aria-label') || '') === label);
    if (!dialog) return;
    const done = [...dialog.querySelectorAll('button')]
      .find((el) => (el.getAttribute('aria-label') || '') === 'Done'
        || (el.innerText || '').trim() === 'Done');
    if (done) done.click();
    await sleep(200);
  };
  const pickAirport = async (field, codes, dialogLabel) => {
    for (const code of codes) {
      let picked = false;
      for (let attempt = 0; attempt < 3 && !picked; attempt++) {
        if (fieldHasCode(field, code)) {
          picked = true;
          break;
        }
        const input = fieldInput(field);
        if (!input) {
          await sleep(300);
          continue;
        }
        input.click();
        await sleep(300);
        const dialog = [...document.querySelectorAll('[role="dialog"]')]
          .find((el) => (el.getAttribute('aria-label') || '') === dialogLabel);
        const remove = dialog && [...dialog.querySelectorAll('button, [role="button"]')]
          .find((el) => (el.getAttribute('aria-label') || '') === 'Remove'
            || (el.innerText || '').trim() === 'Remove');
        if (remove) {
          remove.click();
          await sleep(250);
        }
        const editor = document.activeElement && document.activeElement.tagName === 'INPUT'
          ? document.activeElement
          : fieldInput(field);
        if (editor) editor.focus();
        await typeInto(code);
        for (let i = 0; i < 30; i++) {
          // Homepage deal cards also put "(LAX)" in an aria-label. Only a
          // listbox option is an airport choice; clicking a deal navigates
          // to that card's cities and dates.
          const opt = [...document.querySelectorAll('[role="option"]')]
            .find((el) => (el.getAttribute('aria-label') || '').includes('(' + code + ')'));
          if (opt) {
            opt.click();
            break;
          }
          await sleep(150);
        }
        await sleep(350);
        picked = fieldHasCode(field, code);
      }
      if (!picked) return false;
    }
    await closeAirportDialog(dialogLabel);
    return true;
  };
  const dateLabel = (iso) => {
    const [year, month, day] = iso.split('-').map(Number);
    const months = [
      'January', 'February', 'March', 'April', 'May', 'June',
      'July', 'August', 'September', 'October', 'November', 'December'
    ];
    return months[month - 1] + ' ' + day + ', ' + year;
  };
  const pickDate = async (iso) => {
    const needle = dateLabel(iso);
    for (let i = 0; i < 14; i++) {
      const cell = [...document.querySelectorAll('[aria-label]')]
        .find((el) => (el.getAttribute('aria-label') || '').includes(needle));
      if (cell) {
        cell.click();
        return true;
      }
      const next = [...document.querySelectorAll('button')]
        .find((el) => (el.getAttribute('aria-label') || '') === 'Next');
      if (!next) return false;
      next.click();
      await sleep(700);
    }
    return false;
  };
  const openDeparture = async () => {
    const dep = [...document.querySelectorAll('input')]
      .find((el) => (el.getAttribute('aria-label') || '') === 'Departure');
    if (!dep) return false;
    dep.click();
    await sleep(800);
    return true;
  };

  try {
    if (!(await setTrip())) return { ok: false, error: 'trip type' };
    await sleep(300);
    if (!(await setPassengers())) return { ok: false, error: 'passengers' };
    if (!(await setCabin())) return { ok: false, error: 'cabin' };
    if (!(await pickAirport('Where from', spec.origins, 'Enter your origin'))) {
      return { ok: false, error: 'origin' };
    }
    if (!(await pickAirport('Where to', spec.destinations, 'Enter your destination'))) {
      return { ok: false, error: 'destination' };
    }
    if (!fieldHasCode('Where from', spec.origins[0])
        || !fieldHasCode('Where to', spec.destinations[0])) {
      return { ok: false, error: 'airports' };
    }
    if (!(await openDeparture())) return { ok: false, error: 'departure field' };
    if (spec.calendar) {
      // Price the stay length the caller asked for, then leave the picker open
      // so the calendar responses can be read month by month.
      if (!spec.one_way && spec.duration) {
        if (!(await pickDate(spec.from_date))) return { ok: false, error: 'calendar start' };
        const start = new Date(spec.from_date + 'T00:00:00');
        start.setDate(start.getDate() + Number(spec.duration));
        const ret = start.toISOString().slice(0, 10);
        if (!(await pickDate(ret))) return { ok: false, error: 'calendar return' };
        await sleep(400);
        if (!(await openDeparture())) return { ok: false, error: 'reopen calendar' };
      }
      await sleep(1200);
      return { ok: true };
    }
    if (!(await pickDate(spec.depart))) return { ok: false, error: 'depart date' };
    if (!spec.one_way) {
      if (!(await pickDate(spec.return_date))) return { ok: false, error: 'return date' };
    }
    await sleep(300);
    clickText('Done');
    await sleep(500);
    const routeReady = () => fieldHasCode('Where from', spec.origins[0])
      && fieldHasCode('Where to', spec.destinations[0]);
    // Choosing the dates often starts the search and removes the Search button.
    if (location.pathname.includes('/search')) {
      return routeReady() ? { ok: true } : { ok: false, error: 'wrong route' };
    }
    let search = null;
    for (let i = 0; i < 40; i++) {
      if (location.pathname.includes('/search')) {
        return routeReady() ? { ok: true } : { ok: false, error: 'wrong route' };
      }
      search = [...document.querySelectorAll('button, [role="button"]')]
        .find((el) => {
          const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
          const aria = el.getAttribute('aria-label') || '';
          return text === 'Search' || text.endsWith(' Search') || aria === 'Search';
        });
      if (search) break;
      await sleep(250);
    }
    if (!search) return { ok: false, error: 'search button' };
    search.click();
    await sleep(800);
    return routeReady() ? { ok: true } : { ok: false, error: 'wrong route' };
  } catch (err) {
    return { ok: false, error: String(err) };
  }
}
"""
