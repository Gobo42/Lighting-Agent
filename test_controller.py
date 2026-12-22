"""Behavioral tests for command safety, scheduling and uncertain results."""

import json
import os
from datetime import date, datetime, timedelta, timezone
from email.message import Message
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from controller import CommandError, DeviceIdentityError, PreWriteError, Skylora, TPLink, canonical_mac, matches, validate
from lighting_service import Controller, check_script, configuration, import_script, normalize_matter_code, script_mode, validate_web_auth, validate_web_bind, write_device_overrides
from scheduling import due_changes, effective, solar_day
from webui import proxy_identity
from zoneinfo import ZoneInfo


class ControllerTests(unittest.TestCase):
    def test_cli_import_accepts_disabled_file_and_rejects_unsafe_inputs(self):
        with tempfile.TemporaryDirectory(dir="/build/tmp") as directory:
            path = Path(directory) / "script.json"
            controller = Mock()
            controller.save_script.return_value = 7
            data = {"name": "Example", "enabled": False, "keyframes": []}
            path.write_text(json.dumps(data))
            os.chmod(path, 0o640)
            self.assertEqual(import_script(path, controller), 7)
            controller.save_script.assert_called_once_with(data)
            for changed, message in ((dict(data, enabled=True), "enabled to false"),
                                     (dict(data, id=2), "never replaces")):
                path.write_text(json.dumps(changed))
                with self.assertRaisesRegex(ValueError, message):
                    import_script(path, controller)
            path.write_text('{"name":')
            with self.assertRaisesRegex(ValueError, "line 1 column"):
                import_script(path, controller)
            path.write_text(" " * 65537)
            with self.assertRaisesRegex(ValueError, "64 KiB"):
                import_script(path, controller)
            path.unlink()
            path.symlink_to(Path(directory) / "missing.json")
            with self.assertRaises(OSError):
                import_script(path, controller)

    def test_delete_script_reports_missing_and_updates_scheduler_state(self):
        store = Mock()
        store.delete_script.return_value = {"id": 4, "name": "Old", "canceled_commands": 2}
        controller = Controller({"update_interval_seconds": 300}, store, {})
        controller.pending_scripts.add(4)
        self.assertEqual(controller.delete_script(4)["canceled_commands"], 2)
        self.assertNotIn(4, controller.pending_scripts)
        self.assertIn(4, controller.deleted_scripts)
        store.delete_script.assert_called_once_with(4)
        with self.assertRaisesRegex(ValueError, "invalid script id"):
            controller.delete_script(0)
        store.delete_script.side_effect = ValueError("script not found")
        with self.assertRaisesRegex(ValueError, "script not found"):
            controller.delete_script(5)
        self.assertNotIn(5, controller.deleted_scripts)

    def test_web_bind_requires_explicit_private_address(self):
        for host in ("127.0.0.1", "127.0.0.2", "::1"):
            validate_web_bind(host)
        for host in ("10.0.0.10", "172.16.1.10", "192.168.50.10"):
            validate_web_bind(host, True)
            with self.assertRaises(ValueError):
                validate_web_bind(host)
        for host in ("0.0.0.0", "::", "8.8.8.8", "100.64.0.1", "localhost", "::1%lo", None, 0):
            with self.assertRaises(ValueError):
                validate_web_bind(host, True)

    def test_authentik_proxy_requires_loopback_and_valid_identity_header(self):
        self.assertEqual(validate_web_auth({"web_auth_mode": "authentik_proxy",
                                            "web_listen": "127.0.0.1"}), "authentik_proxy")
        for host in ("10.0.0.10", "0.0.0.0"):
            with self.assertRaises(ValueError):
                validate_web_auth({"web_auth_mode": "authentik_proxy", "web_listen": host})
        with self.assertRaises(ValueError):
            validate_web_auth({"web_auth_mode": "unknown"})
        headers = Message()
        self.assertFalse(proxy_identity(headers, ("127.0.0.1", 1234)))
        headers["X-authentik-uid"] = "a" * 64
        self.assertTrue(proxy_identity(headers, ("127.0.0.1", 1234)))
        self.assertTrue(proxy_identity(headers, ("::1", 1234)))
        self.assertFalse(proxy_identity(headers, ("invalid", 1234)))
        self.assertFalse(proxy_identity(headers, ("10.0.0.20", 1234)))
        headers["X-authentik-uid"] = "b" * 64
        self.assertFalse(proxy_identity(headers, ("127.0.0.1", 1234)))

    def test_authentik_proxy_config_omits_basic_credentials(self):
        with tempfile.TemporaryDirectory(dir="/build/tmp") as directory:
            base = Path(directory)
            private = base / "credentials"
            private.mkdir(mode=0o700)
            for name, data in (("database", {"socket": "/run/mysqld/mysqld.sock",
                                               "user": "lightingagent", "database": "lightingagent",
                                               "password": "test-only-password"}),
                               ("skylora", {"device_id": "test", "local_key": "test"})):
                path = private / f"{name}.json"
                path.write_text(json.dumps(data))
                os.chmod(path, 0o600)
            path = base / "controller.json"
            state = base / "state"
            state.mkdir(mode=0o750)
            override = state / "device-overrides.json"
            override.write_text(json.dumps({"devices": {"light": {
                "name": "Moved", "host": "192.0.2.11", "enabled": False}}}))
            os.chmod(override, 0o640)
            data = {"database_credentials_file": "credentials/database.json",
                    "web_auth_mode": "authentik_proxy", "web_listen": "::1", "web_port": 18892,
                    "state_directory": str(state),
                    "devices": [{"id": "light", "name": "Test", "host": "192.0.2.10",
                                 "adapter": "skylora", "credentials_file": "credentials/skylora.json"}]}
            path.write_text(json.dumps(data))
            os.chmod(path, 0o640)
            cfg, _, adapters = configuration(path)
            self.assertEqual(cfg["web_auth_mode"], "authentik_proxy")
            self.assertEqual((cfg["web_listen"], cfg["web_port"]), ("::1", 18892))
            for field in ("web_listen", "web_port"):
                path.write_text(json.dumps({k: v for k, v in data.items() if k != field}))
                with self.assertRaisesRegex(ValueError, field):
                    configuration(path)
            for port in (0, 65536, True, "8080"):
                path.write_text(json.dumps(dict(data, web_port=port)))
                with self.assertRaisesRegex(ValueError, "web_port"):
                    configuration(path)
            self.assertIn("light", adapters)
            self.assertEqual(adapters["light"].host, "192.0.2.11")
            self.assertFalse(cfg["devices"][0]["enabled"])
            data["web_listen"] = "10.0.0.10"
            data["web_allow_private_bind"] = True
            path.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                configuration(path)

    def test_skylora_color_brightness_preserves_hue_and_saturation(self):
        device = Skylora("192.0.2.10", "device", "key")
        transport = Mock()
        transport.status.return_value = {"dps": {"20": True, "21": "colour", "22": 390,
                                                  "23": 285, "24": "006403200186"}}
        device._connect = Mock(return_value=transport)
        device.apply("brightness", 400)
        transport.set_value.assert_called_once_with(24, "006403200190")
        self.assertTrue(matches("brightness", 390, device.read_state()))

    def test_skylora_switches_to_script_mode_before_temperature_write(self):
        device = Skylora("192.0.2.10", "device", "key")
        transport = Mock()
        transport.status.return_value = {"dps": {"20": True, "21": "colour", "22": 390,
                                                  "23": 285, "24": "006403200186"}}
        device._connect = Mock(return_value=transport)
        device.apply("color_temperature", 400, "white")
        self.assertEqual([call.args for call in transport.set_value.call_args_list],
                         [(21, "white"), (23, 400)])
        self.assertFalse(matches("color_temperature", 400,
                                 {"mode": "colour", "color_temperature": 400}, "white"))
        self.assertTrue(matches("color_temperature", 400,
                                {"mode": "white", "color_temperature": 400}, "white"))
        transport.set_value.reset_mock()
        with self.assertRaises(PreWriteError):
            device.apply("color_hsv", {"hue": 20, "saturation": 100, "brightness": 500}, "white")
        transport.set_value.assert_not_called()

    def test_script_mode_inference_and_incompatible_actions(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        data = {"name": "White day", "timezone": "UTC", "enabled": False,
                "keyframes": [{"device_id": "light", "at_second": 0, "kind": "independent",
                               "action": "color_temperature", "value": 300}]}
        frames = check_script(data, {"light": adapter})[3]
        self.assertEqual(script_mode(data, frames, {"light": adapter}), "white")
        data["mode"] = "colour"
        with self.assertRaisesRegex(ValueError, "white mode is required"):
            check_script(data, {"light": adapter})
        data["mode"] = "white"
        data["keyframes"].append({"device_id": "light", "at_second": 3600,
                                  "kind": "independent", "action": "color_hsv",
                                  "value": {"hue": 20, "saturation": 100, "brightness": 500}})
        with self.assertRaisesRegex(ValueError, "cannot mix"):
            check_script(data, {"light": adapter})

    def test_command_bounds_exclude_bool_and_unknown_capability(self):
        caps = Skylora("192.0.2.10", "device", "key").capabilities()
        with self.assertRaises(CommandError):
            validate(caps, "brightness", True)
        with self.assertRaises(CommandError):
            validate(caps, "brightness", 9)
        with self.assertRaises(CommandError):
            validate(caps, "sky_mode", "raw")

    def test_tp_link_dimmer_requires_discovered_feature(self):
        device = Mock()
        device.update = AsyncMock()
        device.protocol.close = AsyncMock()
        device.is_on = True
        light = Mock(brightness=42)
        light.set_brightness = AsyncMock()
        device.modules = {"Light": light}
        with patch("kasa.Discover.discover_single", new=AsyncMock(return_value=device)):
            adapter = TPLink("192.0.2.12", "p135")
            adapter.apply("brightness", 42)
            self.assertEqual(adapter.read_state()["brightness"], 42)
        light.set_brightness.assert_awaited_once_with(42)
        with self.assertRaises(CommandError):
            TPLink("192.0.2.11", "hs103").apply("brightness", 42)

    def test_switch_power_only_control_and_schedule(self):
        for model in ("p100", "kp115"):
            with self.subTest(model=model):
                self.check_power_plug(model)

    def check_power_plug(self, model):
        adapter = TPLink("192.0.2.13", model, expected_mac="02:00:00:00:00:13")
        device = Mock(mac="02-00-00-00-00-13", is_on=False, modules={})
        device.update = AsyncMock()
        device.protocol.close = AsyncMock()
        device.turn_on = AsyncMock()
        device.turn_off = AsyncMock()
        with patch("kasa.Discover.discover_single", new=AsyncMock(return_value=device)) as discover:
            self.assertFalse(adapter.read_state()["power_on"])
            adapter.apply("power", True)
            adapter.apply("power", False)
            device.turn_on.assert_awaited_once()
            device.turn_off.assert_awaited_once()
            with self.assertRaisesRegex(CommandError, "unsupported capability"):
                adapter.apply("brightness", 50)
            self.assertEqual(discover.await_count, 3)
        script = json.loads(Path("config/clock-script.example.json").read_text())
        for frame in script["keyframes"]:
            frame["device_id"] = "plug"
        check_script(script, {"plug": adapter})
        script["keyframes"][0].update(action="brightness", value=40)
        with self.assertRaisesRegex(ValueError, "unsupported capability"):
            check_script(script, {"plug": adapter})

    def test_tp_link_refuses_unexpected_mac_before_any_write(self):
        device = Mock()
        device.update = AsyncMock()
        device.protocol.close = AsyncMock()
        device.mac = "02-00-00-00-00-AB"
        device.turn_on = AsyncMock()
        with patch("kasa.Discover.discover_single", new=AsyncMock(return_value=device)):
            with self.assertRaises(DeviceIdentityError):
                TPLink("192.0.2.12", "p135", expected_mac="02:00:00:00:00:CD").apply("power", True)
        device.turn_on.assert_not_awaited()
        device.protocol.close.assert_awaited()
        self.assertEqual(canonical_mac("02-00-00-00-00-ab"), "02:00:00:00:00:AB")

    def test_device_address_update_persists_and_rejects_unsafe_config_path(self):
        with tempfile.TemporaryDirectory(dir="/build/tmp") as directory:
            path = Path(directory) / "device-overrides.json"
            old = {"state_directory": directory,
                   "devices": [{"id": "light", "name": "Lamp", "host": "192.0.2.10",
                                "adapter": "p135", "mac": "02:00:00:00:00:AB", "enabled": False}]}
            os.chmod(directory, 0o750)
            store = Mock()
            adapter = TPLink("192.0.2.10", "p135", expected_mac=old["devices"][0]["mac"])
            controller = Controller(old, store, {"light": adapter})
            controller.update_device("light", {"name": "Office", "host": "192.0.2.11", "enabled": False})
            self.assertEqual(json.loads(path.read_text())["devices"]["light"]["host"], "192.0.2.11")
            self.assertEqual(path.stat().st_mode & 0o777, 0o640)
            self.assertEqual(adapter.host, "192.0.2.11")
            self.assertEqual(store.sync_devices.call_args.args[0][0]["mac"], "02:00:00:00:00:AB")
            with self.assertRaisesRegex(ValueError, "host must be an IP"):
                controller.update_device("light", {"name": "Office", "host": "invalid", "enabled": False})
            path.unlink()
            path.symlink_to(Path(directory) / "missing")
            with self.assertRaisesRegex(ValueError, "symlink"):
                write_device_overrides(path, {"devices": {}})

    def test_matter_code_is_private_and_never_returned_by_device_api(self):
        with tempfile.TemporaryDirectory(dir="/build/tmp") as directory:
            state = Path(directory) / "state"
            state.mkdir(mode=0o750)
            store = Mock()
            store.state.return_value = []
            cfg = {"state_directory": str(state), "devices": [
                {"id": "plug", "name": "Plug", "host": "192.0.2.10", "adapter": "p135", "enabled": False},
                {"id": "light", "name": "Light", "host": "192.0.2.11", "adapter": "skylora"}]}
            adapters = {"plug": TPLink("192.0.2.10", "p135"),
                        "light": Skylora("192.0.2.11", "test", "test")}
            controller = Controller(cfg, store, adapters)
            self.assertFalse(controller.managed_devices()[0]["matter_code_saved"])
            controller.set_matter_code("plug", {"code": "1234-5678-901"})
            path = state / "credentials" / "matter-codes.json"
            self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(path.read_text())["devices"]["plug"], "12345678901")
            self.assertTrue(Controller(cfg, store, adapters).managed_devices()[0]["matter_code_saved"])
            self.assertNotIn("12345678901", json.dumps(controller.managed_devices()))
            for code in ("not-a-code", "12345678", "MT:bad!", "1234567890123456789012"):
                with self.assertRaises(ValueError):
                    controller.set_matter_code("plug", {"code": code})
            with self.assertRaisesRegex(ValueError, "only for P135"):
                controller.set_matter_code("light", {"code": "12345678901"})
            self.assertEqual(normalize_matter_code("mt:8IXS142C00KA0648G00"), "MT:8IXS142C00KA0648G00")
            controller.set_matter_code("plug", {"code": None})
            self.assertFalse(controller.managed_devices()[0]["matter_code_saved"])
            path.unlink()
            path.symlink_to(state / "missing.json")
            with self.assertRaisesRegex(ValueError, "symlink"):
                controller.set_matter_code("plug", {"code": "12345678901"})

    def test_disabled_devices_are_not_polled_and_identity_alert_is_recorded(self):
        store = Mock()
        controller = Controller({"devices": [{"id": "off", "enabled": False},
                                             {"id": "on", "enabled": True}]},
                                store, {"off": Mock(), "on": Mock()})
        controller.stop = Mock()
        controller.stop.is_set.side_effect = [False, True]
        controller.schedule = Mock()
        controller.execute_one = Mock(return_value=False)
        controller.observe = Mock(side_effect=DeviceIdentityError("wrong MAC"))
        controller.loop()
        controller.observe.assert_called_once_with("on")
        store.record_error.assert_called_once_with("on", "identity_mismatch")

    def test_dependent_target_interpolates_and_independent_is_step(self):
        zone = ZoneInfo("UTC")
        day = datetime(2026, 12, 21, tzinfo=timezone.utc)
        frames = [{"at_second": 0, "kind": "independent", "value": 10},
                  {"at_second": 3600, "kind": "dependent", "value": 100},
                  {"at_second": 7200, "kind": "independent", "value": 20}]
        self.assertEqual(effective(frames, day.replace(minute=30), zone), 55)
        self.assertEqual(effective(frames, day.replace(hour=1, minute=30), zone), 100)
        self.assertEqual(effective(frames, day.replace(hour=2), zone), 20)

    def test_solar_events_track_location_and_season(self):
        summer = solar_day(date(2026, 6, 21), 34.0, -118.0, "America/Los_Angeles")
        winter = solar_day(date(2026, 12, 21), 34.0, -118.0, "America/Los_Angeles")
        self.assertEqual(summer["status"], "available")
        self.assertTrue(summer["dawn"] < summer["sunrise"] < summer["noon"] < summer["sunset"] < summer["dusk"])
        self.assertNotEqual(summer["sunrise"].timetz(), winter["sunrise"].timetz())
        self.assertNotEqual(summer["sunrise"].utcoffset(), winter["sunrise"].utcoffset())

    def test_daylight_simulation_interpolates_solar_targets(self):
        location = {"latitude": 34.0, "longitude": -118.0}
        events = solar_day(date(2026, 6, 21), **location, timezone_name="America/Los_Angeles")
        halfway = events["dawn"] + (events["noon"] - events["dawn"]) / 2
        frames = [{"anchor": "dawn", "at_second": 86400, "offset_seconds": 0,
                   "kind": "independent", "value": {"hue": 30, "saturation": 600, "brightness": 10}},
                  {"anchor": "noon", "at_second": 86400, "offset_seconds": 0,
                   "kind": "dependent", "value": {"hue": 40, "saturation": 100, "brightness": 810}},
                  {"anchor": "dusk", "at_second": 86400, "offset_seconds": 0,
                   "kind": "dependent", "value": {"hue": 30, "saturation": 600, "brightness": 10}}]
        value = effective(frames, halfway, ZoneInfo("America/Los_Angeles"), location)
        self.assertEqual(value, {"hue": 35, "saturation": 350, "brightness": 410})

    def test_missing_polar_dawn_skips_solar_script(self):
        events = solar_day(date(2026, 6, 21), 80.0, 0.0, "Etc/UTC")
        self.assertEqual(events["status"], "unavailable")
        self.assertIsNone(events["dawn"])
        frames = [{"anchor": "dawn", "at_second": 86400, "offset_seconds": 0,
                   "kind": "independent", "value": 10}]
        self.assertIsNone(effective(frames, datetime(2026, 6, 21, 12, tzinfo=timezone.utc),
                                    ZoneInfo("Etc/UTC"), {"latitude": 80.0, "longitude": 0.0}))

    def test_sunrise_and_sunset_offsets_switch_at_expected_times(self):
        location = {"latitude": 34.0, "longitude": -118.0}
        zone = ZoneInfo("America/Los_Angeles")
        events = solar_day(date(2026, 6, 21), **location, timezone_name=zone.key)
        frames = [{"anchor": "sunrise", "at_second": 86400, "offset_seconds": -900,
                   "kind": "independent", "value": True},
                  {"anchor": "sunset", "at_second": 86400, "offset_seconds": 900,
                   "kind": "independent", "value": False}]
        start = events["sunrise"] - timedelta(seconds=900)
        end = events["sunset"] + timedelta(seconds=900)
        self.assertFalse(effective(frames, start - timedelta(seconds=1), zone, location))
        self.assertTrue(effective(frames, start, zone, location))
        self.assertFalse(effective(frames, end, zone, location))

    def test_solar_script_validation_requires_location_and_bounded_offset(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        script = {"name": "Solar", "timezone": "America/Los_Angeles", "enabled": False,
                  "keyframes": [{"device_id": "light", "anchor": "dawn", "kind": "independent",
                                 "action": "brightness", "value": 10}]}
        with self.assertRaises(ValueError):
            check_script(script, {"light": adapter})
        script["location"] = {"latitude": 34.0, "longitude": -118.0}
        _, _, _, frames, _, _ = check_script(script, {"light": adapter})
        self.assertEqual((frames[0]["at_second"], frames[0]["anchor"]), (86400, "dawn"))
        script["keyframes"][0]["offset_seconds"] = 7201
        with self.assertRaises(ValueError):
            check_script(script, {"light": adapter})

    def test_packaged_solar_example_is_valid_but_disabled(self):
        example = json.loads(Path("config/solar-script.example.json").read_text())
        adapter = Skylora("192.0.2.10", "device", "key")
        name, zone, enabled, frames, location, twilight = check_script(
            example, {"skylora-demo": adapter})
        self.assertFalse(enabled)
        self.assertEqual((frames[1]["anchor"], frames[2]["anchor"], frames[3]["anchor"]),
                         ("dawn", "noon", "dusk"))
        self.assertEqual(twilight, "civil")

    def test_other_packaged_script_examples_are_valid_and_disabled(self):
        examples = (("clock-script.example.json", "hs103-lamp", "hs103"),
                    ("p135-daylight.example.json", "p135-dimmer", "p135"))
        for filename, device_id, model in examples:
            with self.subTest(filename=filename):
                example = json.loads((Path("config") / filename).read_text())
                adapter = TPLink("192.0.2.12", model)
                _, _, enabled, frames, _, _ = check_script(example, {device_id: adapter})
                self.assertFalse(enabled)
                self.assertGreaterEqual(len(frames), 2)

    def test_duplicate_schedule_sample_is_stable(self):
        script = {"enabled": True, "timezone": "UTC", "keyframes": [
            {"device_id": "light", "action": "brightness", "at_second": 0,
             "kind": "independent", "value": 10},
            {"device_id": "light", "action": "brightness", "at_second": 3600,
             "kind": "dependent", "value": 100}]}
        tick = datetime(2026, 12, 21, 0, 30, tzinfo=timezone.utc)
        self.assertEqual(due_changes(script, tick, 300), [{"device_id": "light", "action": "brightness", "value": 55}])
        self.assertEqual(due_changes(script, tick, 300), due_changes(script, tick, 300))

    def test_editing_one_script_does_not_reassert_other_scripts(self):
        tick = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        def script(number):
            return {"id": number, "revision": 2, "enabled": True, "timezone": "UTC",
                    "keyframes": [{"device_id": f"light{number}", "action": "power",
                                   "at_second": 0, "kind": "independent", "value": True}]}
        store = Mock()
        store.scripts.return_value = [script(1), script(2)]
        adapter = Skylora("192.0.2.10", "device", "key")
        controller = Controller({"devices": [{"id": "light1"}, {"id": "light2"}]},
                                store, {"light1": adapter, "light2": adapter})
        controller.last_tick = tick
        controller.pending_scripts.add(1)
        with patch("lighting_service.tick_at", return_value=tick):
            controller.schedule()
        store.enqueue.assert_called_once()
        self.assertEqual(store.enqueue.call_args.args[1], "light1")

    def test_restart_uncertainty_and_readback_mismatch(self):
        adapter = Mock()
        adapter.capabilities.return_value = Skylora("192.0.2.10", "device", "key").capabilities()
        adapter.read_state.return_value = {"power_on": False}
        store = Mock()
        store.claim.return_value = {"id": 7, "device_id": "light", "action": "power", "value": True}
        controller = Controller({"devices": [{"id": "light"}]}, store, {"light": adapter})
        self.assertTrue(controller.execute_one())
        store.finish.assert_called_once_with(7, "unverified", {"power_on": False}, "readback_mismatch")

    def test_prewrite_rejection_is_failed_without_write_uncertainty(self):
        adapter = Mock()
        adapter.capabilities.return_value = Skylora("192.0.2.10", "device", "key").capabilities()
        adapter.apply.side_effect = PreWriteError("mode unavailable")
        store = Mock()
        store.claim.return_value = {"id": 77, "device_id": "light", "source": "web",
                                    "action": "color_temperature", "value": 400}
        controller = Controller({"devices": [{"id": "light"}]}, store, {"light": adapter})
        self.assertTrue(controller.execute_one())
        store.finish.assert_called_once_with(77, "failed", None, "prewrite_rejected")

    def test_conflicting_enabled_script_modes_suppress_setting_commands(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        store = Mock()
        store.scripts.return_value = [
            {"id": 1, "enabled": True, "mode": "white", "timezone": "UTC", "revision": 1,
             "keyframes": [{"device_id": "light", "action": "color_temperature"}]},
            {"id": 2, "enabled": True, "mode": "colour", "timezone": "UTC", "revision": 1,
             "keyframes": [{"device_id": "light", "action": "color_hsv"}]}]
        controller = Controller({"devices": [{"id": "light"}]}, store, {"light": adapter})
        tick = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        changes = [
            [{"device_id": "light", "action": "color_temperature", "value": 300}],
            [{"device_id": "light", "action": "color_hsv",
              "value": {"hue": 20, "saturation": 100, "brightness": 500}}]]
        with patch("lighting_service.tick_at", return_value=tick), \
             patch("lighting_service.due_changes", side_effect=changes):
            controller.schedule()
        store.enqueue.assert_not_called()

    def test_scheduler_does_not_write_settings_when_power_on_failed(self):
        adapter = Mock()
        adapter.capabilities.return_value = Skylora("192.0.2.10", "device", "key").capabilities()
        adapter.read_state.return_value = {"power_on": False}
        store = Mock()
        store.claim.return_value = {"id": 8, "device_id": "light", "source": "scheduler",
                                    "action": "brightness", "value": 500}
        controller = Controller({"devices": [{"id": "light"}]}, store, {"light": adapter})
        self.assertTrue(controller.execute_one())
        adapter.apply.assert_not_called()
        store.finish.assert_called_once_with(8, "failed", {"power_on": False}, "device_off")

    def test_power_cannot_be_dependent(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        data = {"name": "Evening", "timezone": "UTC", "enabled": True,
                "keyframes": [{"device_id": "light", "at_second": 0, "kind": "dependent",
                               "action": "power", "value": True}]}
        with self.assertRaises(ValueError):
            check_script(data, {"light": adapter})

    def test_grouped_actions_keep_color_curve_running_while_power_is_off(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        data = {"name": "Daylight with off period", "timezone": "UTC", "enabled": True,
                "keyframes": [
                    {"device_id": "light", "at_second": 0, "actions": [
                        {"action": "power", "kind": "independent", "value": False},
                        {"action": "brightness", "kind": "independent", "value": 10},
                        {"action": "color_temperature", "kind": "independent", "value": 200}]},
                    {"device_id": "light", "at_second": 3600, "actions": [
                        {"action": "brightness", "kind": "dependent", "value": 100},
                        {"action": "color_temperature", "kind": "dependent", "value": 800}]},
                    {"device_id": "light", "at_second": 1800, "actions": [
                        {"action": "power", "kind": "independent", "value": True}]},
                    {"device_id": "light", "at_second": 2700, "actions": [
                        {"action": "power", "kind": "independent", "value": False}]},
                    {"device_id": "light", "at_second": 7200, "actions": [
                        {"action": "power", "kind": "independent", "value": True}]}]}
        _, zone, enabled, frames, location, twilight = check_script(data, {"light": adapter})
        script = {"timezone": zone, "enabled": enabled, "keyframes": frames,
                  "location": location, "twilight": twilight}
        at = lambda seconds: datetime(2026, 12, 21, tzinfo=timezone.utc) + timedelta(seconds=seconds)
        self.assertEqual(due_changes(script, at(900), 300), [])
        self.assertEqual(due_changes(script, at(1800), 300), [
            {"device_id": "light", "action": "power", "value": True},
            {"device_id": "light", "action": "brightness", "value": 55},
            {"device_id": "light", "action": "color_temperature", "value": 500}])
        self.assertEqual(due_changes(script, at(2700), 300), [
            {"device_id": "light", "action": "power", "value": False}])
        self.assertEqual(due_changes(script, at(3600), 300), [])
        self.assertEqual(due_changes(script, at(7200), 300), [
            {"device_id": "light", "action": "power", "value": True},
            {"device_id": "light", "action": "brightness", "value": 100},
            {"device_id": "light", "action": "color_temperature", "value": 800}])

        duplicate = {**data, "keyframes": [{"device_id": "light", "at_second": 0,
            "actions": [{"action": "power", "kind": "independent", "value": True},
                        {"action": "power", "kind": "independent", "value": False}]}]}
        with self.assertRaisesRegex(ValueError, "duplicate keyframe action"):
            check_script(duplicate, {"light": adapter})

    def test_power_track_gates_settings_from_another_script(self):
        at = lambda seconds: datetime(2026, 12, 21, tzinfo=timezone.utc) + timedelta(seconds=seconds)
        power = {"id": 1, "revision": 1, "enabled": True, "timezone": "UTC",
                 "keyframes": [
                     {"device_id": "light", "at_second": 0, "action": "power",
                      "kind": "independent", "value": False},
                     {"device_id": "light", "at_second": 1800, "action": "power",
                      "kind": "independent", "value": True},
                     {"device_id": "light", "at_second": 2700, "action": "power",
                      "kind": "independent", "value": False}]}
        settings = {"id": 2, "revision": 1, "enabled": True, "timezone": "UTC",
                    "keyframes": [
                        {"device_id": "light", "at_second": 0, "action": "brightness",
                         "kind": "independent", "value": 10},
                        {"device_id": "light", "at_second": 3600, "action": "brightness",
                         "kind": "dependent", "value": 100}]}
        store = Mock()
        store.scripts.return_value = [power, settings]
        adapter = Skylora("192.0.2.10", "device", "key")
        controller = Controller({"devices": [{"id": "light"}]}, store, {"light": adapter})
        for second, expected in ((900, []), (1800, ["power", "brightness"]),
                                 (2700, ["power"]), (3600, [])):
            with self.subTest(second=second):
                store.enqueue.reset_mock()
                controller.last_tick = at(second - 300)
                with patch("lighting_service.tick_at", return_value=at(second)):
                    controller.schedule()
                self.assertEqual([call.args[3] for call in store.enqueue.call_args_list], expected)

    def test_mcp_profile_is_bounded_and_uses_separate_account(self):
        profile = json.loads(Path("config/mcp/apps.d/lighting.json").read_text())
        self.assertEqual(profile["database_user"], "mcp_lighting")
        self.assertEqual(profile["access"], "read_write")
        self.assertEqual({x["name"] for x in profile["tools"] if x["kind"] == "execute"},
                         {"queue_power", "queue_brightness", "queue_color_temperature", "queue_color_hsv"})
        for tool in profile["tools"]:
            if tool["kind"] == "execute":
                self.assertEqual(tool["max_affected_rows"], 1)
                self.assertIn("INSERT INTO commands", tool["sql"])

    def test_per_device_brightness_scales_validate(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        base = {"name": "Two rooms", "timezone": "UTC", "enabled": False,
                "keyframes": [
                    {"device_id": "a", "at_second": 3600, "kind": "independent",
                     "action": "brightness", "value": 600},
                    {"device_id": "b", "at_second": 3600, "kind": "independent",
                     "action": "brightness", "value": 600}]}
        adapters = {"a": adapter, "b": adapter}
        check_script({**base, "device_settings": {"a": {"brightness_scale": 0.5}}}, adapters)
        for settings in ({"a": {"brightness_scale": 0}},
                         {"a": {"brightness_scale": True}},
                         {"a": {"brightness_scale": 11}},
                         {"a": {"brightness_scale": float("nan")}},
                         {"a": {"brightness_scale": 0.12345}},
                         {"missing": {"brightness_scale": 0.5}},
                         {"a": {"brightness_scale": 0.5, "extra": 1}}):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                check_script({**base, "device_settings": settings}, adapters)

    def test_scheduler_scales_each_device_after_interpolation_and_clamps(self):
        adapter = Skylora("192.0.2.10", "device", "key")
        script = {"id": 1, "revision": 2, "enabled": True, "timezone": "UTC",
                  "mode": "colour", "device_settings": {
                      "a": {"brightness_scale": 0.5},
                      "b": {"brightness_scale": 10.0}},
                  "keyframes": [{"device_id": "a", "action": "brightness"},
                                {"device_id": "b", "action": "color_hsv"}]}
        changes = [{"device_id": "a", "action": "brightness", "value": 101},
                   {"device_id": "b", "action": "color_hsv",
                    "value": {"hue": 20, "saturation": 300, "brightness": 400}},
                   {"device_id": "a", "action": "power", "value": True},
                   {"device_id": "a", "action": "color_temperature", "value": 300}]
        store = Mock()
        store.scripts.return_value = [script]
        controller = Controller({"devices": [{"id": "a"}, {"id": "b"}]}, store,
                                {"a": adapter, "b": adapter})
        tick = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
        with patch("lighting_service.tick_at", return_value=tick), \
             patch("lighting_service.due_changes", return_value=changes):
            controller.schedule()
        sent = {call.args[1:4]: call.args[4] for call in store.enqueue.call_args_list}
        self.assertEqual(sent[("a", "scheduler", "brightness")], 51)
        self.assertEqual(sent[("b", "scheduler", "color_hsv")],
                         {"hue": 20, "saturation": 300, "brightness": 1000})
        self.assertIs(sent[("a", "scheduler", "power")], True)
        self.assertEqual(sent[("a", "scheduler", "color_temperature")], 300)
        self.assertEqual(changes[1]["value"]["brightness"], 400)


if __name__ == "__main__":
    unittest.main()
