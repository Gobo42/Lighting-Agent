"""Exercise recovery without connecting to a real relay."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

from controller import CommandError, RecoverySwitch, Skylora, TPLink
from lighting_service import Controller, configuration
from recovery import Recovery, recovery_links


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        clock = patch("recovery.time")
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.now = 10000
        self.clock.time.side_effect = self.clock.monotonic.side_effect = lambda: self.now
        self.saved = {}
        self.relay = Mock()
        self.controller = Mock()
        self.job = Recovery("plug", "lamp", self.relay, {}, self.saved.update)

    def test_countdown_starts_after_verified_off_and_survives_restart(self):
        for mode, duration in (("restart", 5), ("hard_reset", 60)):
            with self.subTest(mode=mode):
                self.relay.reset_mock()
                def verify_off():
                    self.now += 2
                    return {"power_on": False}
                responses = iter([lambda: {"power_on": True}, verify_off, lambda: {"power_on": True}])
                self.relay.read_state.side_effect = lambda: next(responses)()
                job = Recovery("plug", "plug", self.relay, {}, self.saved.update)
                job.request(mode)
                job.step(self.controller)
                self.assertEqual(self.relay.method_calls, [call.read_state(), call.set_supply(False), call.read_state()])
                self.now += duration - 1
                job = Recovery("plug", "plug", self.relay, self.saved, self.saved.update)
                job.step(self.controller)
                self.relay.set_supply.assert_called_once_with(False)
                self.now += 1
                job.step(self.controller)
                self.assertEqual(self.relay.set_supply.call_args_list, [call(False), call(True)])
                self.assertEqual(job.phase, "power_on")
                self.controller.schedule.assert_not_called()

    def test_supply_needs_explicit_relay_readback(self):
        switch = RecoverySwitch("192.0.2.10", "p100")
        for info in ({}, {"device_on":None}, {"device_on":True}, {"relay_state":"0"}):
            with self.assertRaises(CommandError):
                switch._power(Mock(sys_info=info, is_on=False))
        for info in ({"device_on":False}, {"relay_state":0}):
            self.assertIs(switch._power(Mock(sys_info=info, is_on=False)), False)

    def test_readback_failure_restores_immediately_and_never_repeats_off(self):
        self.relay.read_state.side_effect = [{"power_on": True}, TimeoutError(), {"power_on": True}]
        self.job.request("hard_reset")
        self.job.step(self.controller)
        self.assertEqual(self.job.phase, "off_unconfirmed")
        self.assertEqual(self.relay.set_supply.call_args_list, [call(False), call(True)])
        self.assertFalse(self.job.busy)
        self.controller.schedule.assert_not_called()

    def test_power_on_retries_are_bounded_then_restore_only(self):
        self.relay.read_state.side_effect = [{"power_on": True}] + [{"power_on": False}] * 4 + [{"power_on": True}]
        self.job.request("restart")
        self.job.step(self.controller)
        for _ in range(3):
            self.now += 5
            self.job.step(self.controller)
        self.assertEqual(self.job.phase, "power_unknown")
        with self.assertRaises(ValueError):
            self.job.request("hard_reset")
        self.job.request("restore")
        self.job.step(self.controller)
        self.assertEqual(self.job.phase, "waiting")
        self.assertEqual(self.relay.set_supply.call_args_list, [call(False)] + [call(True)] * 4)

    def test_recovery_requires_readable_on_supply_and_durable_marker(self):
        self.relay.read_state.side_effect = [TimeoutError(), {"power_on": False}, {"power_on": True}]
        for expected in ("unreachable", "already_off"):
            self.job.request("restart")
            self.job.step(self.controller)
            self.assertEqual(self.job.phase, expected)
        self.job.persist = Mock(side_effect=OSError("disk full"))
        self.job.request("restart")
        with self.assertRaises(OSError):
            self.job.step(self.controller)
        self.relay.set_supply.assert_not_called()

    def test_failed_final_save_does_not_repeat_power_on(self):
        job = Recovery("plug", "plug", self.relay, {"phase":"restore", "off_verified":True},
                       Mock(side_effect=OSError("disk full")))
        self.relay.read_state.return_value = {"power_on": True}
        with self.assertRaises(OSError):
            job.step(self.controller)
        job.step(self.controller)
        self.relay.set_supply.assert_called_once_with(True)
        self.assertFalse(job.busy)

    def test_only_reconnected_target_is_rescheduled(self):
        self.relay.read_state.side_effect = [{"power_on": True}, {"power_on": False}, {"power_on": True}]
        self.controller.observe.side_effect = [TimeoutError(), {"power_on": False}]
        self.job.request("restart")
        with self.assertRaises(ValueError):
            self.job.request("hard_reset")
        for _ in range(3):
            self.job.step(self.controller)
            self.now += 5
        self.controller.schedule.assert_not_called()
        self.job.step(self.controller)
        self.job.step(self.controller)
        self.controller.schedule.assert_called_once_with(recover="lamp", token=self.job.token)
        self.assertEqual(self.job.phase, "reconnected")
        store = Mock()
        store.scripts.return_value = [{"id": 1, "revision": 1, "enabled": True, "timezone": "UTC",
            "keyframes": [{"device_id": dev, "at_second": 0, "action": "power",
                           "kind": "independent", "value": True} for dev in ("lamp", "other")]}]
        c = Controller({"devices": [{"id": "lamp"}, {"id": "other"}]}, store,
                       {"lamp": Skylora("192.0.2.8", "a", "b"), "other": TPLink("192.0.2.9", "p100")})
        c.schedule(recover="lamp", token=self.job.token)
        store.enqueue.assert_called_once()
        self.assertEqual(store.enqueue.call_args.args[1:], ("lamp", "scheduler", "power", True))
        self.assertIsNone(c.last_tick)

    def test_auto_requires_prior_success_and_three_consecutive_failures(self):
        for _ in range(4):
            self.job.poll_result(False, True)
        self.assertFalse(self.job.busy)
        self.job.poll_result(True, True)
        for _ in range(4):
            self.job.poll_result(False, False)
        self.job.poll_result(False, True)
        self.job.poll_result(True, True)
        self.job.poll_result(False, True)
        self.job.poll_result(False, True)
        self.assertFalse(self.job.busy)
        self.job.poll_result(False, True)
        self.assertTrue(self.job.busy)
        self.assertEqual(self.job.duration, 5)

    def test_checkbox_persists_and_blocks_scripts_web_and_mcp(self):
        with tempfile.TemporaryDirectory(dir="/build/tmp") as directory:
            state = Path(directory)
            state.chmod(0o750)
            private = state / "credentials"
            private.mkdir(mode=0o700)
            db = private / "db.json"
            db.write_text(json.dumps(dict(user="test", password="test", database="test", socket="/example")))
            db.chmod(0o600)
            cred = private / "plug.json"
            cred.write_text("{}")
            cred.chmod(0o600)
            item = dict(id="plug", host="192.0.2.10", adapter="hs103", name="Demo equipment", enabled=True,
                        mac="02:00:00:00:00:10", credentials_file="credentials/plug.json")
            cfg = dict(state_directory=directory, devices=[item], web_auth_mode="authentik_proxy",
                       web_listen="127.0.0.1", web_port=18892,
                       database_credentials_file="credentials/db.json")
            path = state / "controller.json"
            path.write_text(json.dumps(cfg))
            path.chmod(0o640)
            store = Mock()
            store.scripts.return_value = []
            c = Controller(cfg, store, configuration(path)[2])
            update = dict(name=item["name"], host=item["host"], enabled=True, recovery={"equipment":"Demo equipment"})
            c.update_device("plug", update)
            cfg, _, adapters = configuration(path)
            c = Controller(cfg, store, adapters)
            self.assertIsInstance(adapters["plug"], RecoverySwitch)
            self.assertEqual(c._registry_devices()[0]["capabilities"], {})
            with self.assertRaises(CommandError):
                c.submit("plug", "power", False)
            with self.assertRaises(CommandError):
                c.save_script(dict(name="Bad", timezone="UTC", keyframes=[
                    dict(device_id="plug", at_second=0, action="power", kind="independent", value=False)]))
            store.claim.return_value = dict(id=4, device_id="plug", source="mcp", action="power", value=False)
            c.execute_one()
            store.finish.assert_called_once_with(4, "failed", None, "recovery_switch_reserved")
            for mode in ("shutdown", 60, None):
                with self.assertRaises(ValueError):
                    c.restart_device("plug", dict(mode=mode, confirm="plug", switch_id="plug"))
            c.update_device("plug", dict(update, recovery=None))
            self.assertIn("power", configuration(path)[2]["plug"].capabilities())
            store.scripts.return_value = [{"keyframes":[{"device_id":"plug"}]}]
            with self.assertRaisesRegex(ValueError, "remove this switch"):
                c.update_device("plug", update)
            with self.assertRaises(ValueError):
                recovery_links([dict(item, recovery={"equipment":"Demo equipment", "automatic":True})])

