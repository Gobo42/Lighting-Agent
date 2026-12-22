"""Plus Code and mixed-timeline behavior used by the graphical editor."""

from datetime import datetime, timezone
import json
import unittest
from unittest.mock import patch

from controller import Skylora
from lighting_service import check_script, preview_script
from locations import decode_full_code, geocode_place, resolve_plus_code
from webui import web_asset


class FakeResponse:
    status = 200

    def __init__(self, data):
        self.data = json.dumps(data).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, length):
        return self.data[:length]


class EditorTests(unittest.TestCase):
    def test_full_and_short_plus_codes_identify_the_same_cell(self):
        full = resolve_plus_code("849VCWC8+R9")
        short = resolve_plus_code("CWC8+R9 Mountain View, California", lambda _: {
            "latitude": 37.4, "longitude": -122.1, "timezone": "America/Los_Angeles"})
        self.assertEqual(short["plus_code"], full["plus_code"])
        self.assertAlmostEqual(full["latitude"], 37.421, delta=0.01)
        self.assertEqual(short["timezone"], "America/Los_Angeles")
        with self.assertRaisesRegex(ValueError, "city and region"):
            resolve_plus_code("CWC8+R9")
        with self.assertRaises(ValueError):
            decode_full_code("not-a-code")

    def test_short_code_place_must_match_one_geocoding_result(self):
        candidates = {"results": [
            {"name": "London", "admin1": "Ontario", "country": "Canada",
             "latitude": 42.98, "longitude": -81.25},
            {"name": "London", "admin1": "England", "country": "United Kingdom",
             "latitude": 51.5, "longitude": -0.1}]}
        with patch("locations.urlopen", return_value=FakeResponse(candidates)):
            self.assertEqual(geocode_place("London, Ontario")["admin1"], "Ontario")
        with patch("locations.urlopen", return_value=FakeResponse(candidates)):
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                geocode_place("London")

        for malformed in ([], {"results": {}}, {"results": "London"}):
            with patch("locations.urlopen", return_value=FakeResponse(malformed)):
                with self.assertRaisesRegex(ValueError, "lookup failed"):
                    geocode_place("London, Ontario")

        popular = {"results": [
            {"name": "Mountain View", "admin1": "California", "population": 80435,
             "latitude": 37.38605, "longitude": -122.08385},
            {"name": "Mountain View", "admin1": "California", "population": 2372,
             "latitude": 38.00881, "longitude": -122.11746}]}
        with patch("locations.urlopen", return_value=FakeResponse(popular)):
            self.assertEqual(geocode_place("Mountain View, California")["population"], 80435)

    def test_one_preview_sorts_clock_and_solar_blocks_together(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        script = {"name": "Mixed day", "timezone": "America/Los_Angeles", "enabled": False,
                  "location": {"plus_code": "849VCWC8+R9"},
                  "keyframes": [
                      {"device_id": "light", "at_second": 23 * 3600, "kind": "independent",
                       "action": "power", "value": False},
                      {"device_id": "light", "anchor": "sunrise", "kind": "dependent",
                       "action": "brightness", "value": 800},
                      {"device_id": "light", "at_second": 3600, "kind": "independent",
                       "action": "brightness", "value": 10}]}
        _, _, _, _, location, _ = check_script(script, {"light": adapter})
        self.assertAlmostEqual(location["latitude"], 37.421, delta=0.01)
        preview = preview_script(script, {"light": adapter},
                                 datetime(2026, 6, 21, 12, tzinfo=timezone.utc))
        self.assertEqual([row["anchor"] for row in preview["keyframes"]],
                         ["clock", "sunrise", "clock"])
        self.assertEqual([row["index"] for row in preview["keyframes"]], [2, 1, 0])

    def test_web_assets_contain_the_editor_controls(self):
        html = web_asset("index.html")
        script = web_asset("editor.js")
        devices_html = web_asset("devices.html")
        devices_script = web_asset("devices.js")
        self.assertIn("/devices", html)
        self.assertIn("Device management", devices_html)
        self.assertIn("/api/devices", devices_script)
        for marker in ("add-clock", "add-solar", "plus-code", "timezone-select", "timeline"):
            self.assertIn(marker, html)
        self.assertIn("/api/scripts/preview", script)
        self.assertIn("Randomize ±", script)
        self.assertIn("randomize_hours", script)
        self.assertIn("randomize_minutes", script)
        with self.assertRaises(ValueError):
            web_asset("../credentials/web.json")


if __name__ == "__main__":
    unittest.main()
