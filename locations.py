"""Resolve copied Plus Codes for the lighting script editor."""

from __future__ import annotations

import json
import math
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from openlocationcode import openlocationcode as olc


def decode_full_code(code: str) -> dict[str, float | str]:
    """Decode a full Plus Code to the centre of its cell without a network call."""
    if not isinstance(code, str) or not olc.isFull(code):
        raise ValueError("A full Plus Code is required")
    canonical = code.upper()
    area = olc.decode(canonical)
    return {"plus_code": canonical, "latitude": area.latitudeCenter,
            "longitude": area.longitudeCenter}


def geocode_place(place: str) -> dict:
    """Resolve an unambiguous named reference for a short Plus Code."""
    parts = [part.strip() for part in place.split(",")]
    city = parts[0]
    if not city or len(place) > 160:
        raise ValueError("A city and region are required after a short Plus Code")
    url = "https://geocoding-api.open-meteo.com/v1/search?" + urlencode(
        {"name": city, "count": 100, "language": "en", "format": "json"})
    try:
        with urlopen(Request(url, headers={"User-Agent": "lighting-agent/1"}), timeout=8) as response:
            if response.status != 200:
                raise ValueError("Place lookup failed")
            body = response.read(131073)
        if len(body) > 131072:
            raise ValueError("Place lookup response is too large")
        payload = json.loads(body)
        if not isinstance(payload, dict) or not isinstance(payload.get("results", []), list):
            raise ValueError("Invalid place lookup response")
        results = payload.get("results", [])
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("Place lookup failed; try a full Plus Code") from exc
    matches = []
    for result in results:
        if not isinstance(result, dict) or str(result.get("name", "")).casefold() != city.casefold():
            continue
        regions = [str(result.get(key, "")).casefold() for key in ("admin1", "admin2", "country")]
        if all(any(part.casefold() == region for region in regions) for part in parts[1:]):
            lat, lon = result.get("latitude"), result.get("longitude")
            if (type(lat) in (int, float) and type(lon) in (int, float)
                    and math.isfinite(lat) and math.isfinite(lon)
                    and -90 <= lat <= 90 and -180 <= lon <= 180):
                matches.append(result)
    if len(matches) > 1:
        ranked = sorted(matches, key=lambda item: item.get("population")
                        if type(item.get("population")) is int and item["population"] > 0 else 0,
                        reverse=True)
        highest = ranked[0].get("population")
        runner_up = ranked[1].get("population")
        if (type(highest) is int and highest > 0 and
                highest > 2 * (runner_up if type(runner_up) is int and runner_up > 0 else 0)):
            matches = ranked[:1]
    if len(matches) != 1:
        raise ValueError("Place is ambiguous or unavailable; use a full Plus Code")
    return matches[0]


def resolve_plus_code(text: str, lookup=geocode_place) -> dict:
    """Accept a full code, or a short code followed by a named place."""
    if not isinstance(text, str) or not 1 <= len(text) <= 200:
        raise ValueError("Enter a Plus Code")
    pieces = text.strip().split(maxsplit=1)
    if not pieces:
        raise ValueError("Enter a Plus Code")
    code = pieces[0].upper()
    if len(code) > 16 or not olc.isValid(code):
        raise ValueError("Invalid Plus Code")
    if olc.isFull(code):
        return {**decode_full_code(code), "place": None, "timezone": None}
    if not olc.isShort(code):
        raise ValueError("Invalid Plus Code")
    if len(pieces) != 2 or not pieces[1].strip():
        raise ValueError("Add a city and region after the short Plus Code")
    reference = lookup(pieces[1].strip())
    full = olc.recoverNearest(code, reference["latitude"], reference["longitude"])
    return {**decode_full_code(full), "place": pieces[1].strip(),
            "timezone": reference.get("timezone")}
