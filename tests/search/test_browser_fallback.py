"""Offline checks for the Chrome fallback's payload gate."""

from datetime import datetime, timedelta

from fli.models import Airport, DateSearchFilters, FlightSegment, PassengerInfo
from fli.models.google_flights.base import TripType
from fli.search._browser import _round_trip_days, payload_has_flight_slots


def test_stub_page_has_no_flight_slots():
    """A short live stub must not look like an empty but valid board."""
    assert payload_has_flight_slots([None, None]) is False
    assert payload_has_flight_slots(None) is False


def test_genuine_board_keeps_flight_slots():
    """Empty row lists are still a readable shopping payload."""
    assert payload_has_flight_slots([None, None, [[]], None]) is True
    assert payload_has_flight_slots([None, None, None, [[]]]) is True


def test_round_trip_days_falls_back_to_segment_dates():
    """Live date fixtures omit duration; the stay length is still on the segments."""
    outbound = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    returned = (datetime.now() + timedelta(days=37)).strftime("%Y-%m-%d")
    filters = DateSearchFilters(
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[Airport.SFO, 0]],
                arrival_airport=[[Airport.JFK, 0]],
                travel_date=outbound,
            ),
            FlightSegment(
                departure_airport=[[Airport.JFK, 0]],
                arrival_airport=[[Airport.SFO, 0]],
                travel_date=returned,
            ),
        ],
        trip_type=TripType.ROUND_TRIP,
        from_date=outbound,
        to_date=returned,
        duration=7,
    )
    filters.duration = None
    assert _round_trip_days(filters) == 7
