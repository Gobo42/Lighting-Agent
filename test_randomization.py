"""Daily randomized block timing, persistence boundaries and scheduler behavior."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from controller import Skylora
from lighting_service import Controller, check_script, preview_script
from scheduling import block_time, due_changes, effective, random_events, tick_at


UTC = ZoneInfo("UTC")
DAY = datetime(2026, 6, 21, tzinfo=timezone.utc)


class RandomizationTests(TestCase):
    def setUp(self):
        self.adapters = {"light": Skylora("192.0.2.10", "device", "key")}
        self.off = dict(device_id="light", at_second=3600, kind="independent",
                        action="power", value=False, randomize_minutes=60)
        self.script = dict(id=3, name="Night", revision=1, timezone="UTC",
                           enabled=True, keyframes=[self.off])

    def preview(self, day=DAY):
        return preview_script(self.script, self.adapters, day)["keyframes"]

    def test_hours_and_minutes_normalize_and_zero_is_fixed(self):
        row = self.preview()[0]
        self.assertEqual(row["window_start"], DAY.isoformat())
        self.assertEqual(row["window_end"], (DAY + timedelta(hours=2)).isoformat())
        del self.off["randomize_minutes"]
        self.off["randomize_hours"] = 1
        self.assertEqual(self.preview()[0], row)
        self.off["randomize_hours"] = 1.5
        self.assertEqual(check_script(self.script, self.adapters)[3][0]["randomize_minutes"], 90)
        self.off["randomize_hours"] = 0
        self.assertEqual(self.preview()[0]["scheduled_at"], (DAY + timedelta(hours=1)).isoformat())
        self.assertIsNone(self.preview()[0]["window_start"])
        del self.off["randomize_hours"]
        self.assertEqual(check_script(self.script, self.adapters)[3][0]["randomize_minutes"], 0)

    def test_bad_windows(self):
        for invalid in (None, True, -1, 0.5, 721, "60", float("nan")):
            self.off["randomize_minutes"] = invalid
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "randomization"):
                self.preview()
        self.off.update(randomize_minutes=60, randomize_hours=1)
        with self.assertRaisesRegex(ValueError, "either"):
            self.preview()
        del self.off["randomize_minutes"]
        for invalid in (0.01, 13, False):
            self.off["randomize_hours"] = invalid
            with self.assertRaises(ValueError):
                self.preview()

    def test_whole_block_picks_one_time_and_changes_across_days(self):
        frame = dict(device_id="light", at_second=3600, randomize_hours=1, actions=[
            dict(action="power", kind="independent", value=True),
            dict(action="brightness", kind="independent", value=80)])
        self.script["keyframes"] = [frame]
        rows = self.preview()
        self.assertEqual(rows[0]["scheduled_at"], rows[1]["scheduled_at"])
        self.script["keyframes"] = check_script(self.script, self.adapters)[3]
        self.assertEqual(rows, self.preview())
        picks = set()
        for n in range(32):
            start = DAY + timedelta(days=n)
            moment = datetime.fromisoformat(self.preview(start)[0]["scheduled_at"])
            picks.add(moment - start)
            self.assertTrue(start <= moment <= start + timedelta(hours=2))
            self.assertEqual([c["action"] for c in due_changes(self.script, moment, 300)],
                             ["power", "brightness"])
        self.assertGreater(len(picks), 1)

    def test_daily_picks_are_stable_on_restart_and_not_tied_to_weekdays_or_ticks(self):
        with TemporaryDirectory() as root:
            cfg = {"devices": [], "state_directory": root}
            first = Controller(cfg, Mock(), self.adapters)
            first.bootstrap()
            second = Controller(cfg, Mock(), self.adapters)
            second.bootstrap()
            self.assertEqual(first.timing_seed, second.timing_seed)
            self.assertTrue(first.timing_seed)
            self.assertEqual((Path(root) / "random-timing.json").stat().st_mode & 0o777, 0o640)
            script = dict(self.script, _timing_seed=first.timing_seed)
            shifts = []
            for n in range(365):
                day = DAY + timedelta(days=n)
                preview = preview_script(self.script, self.adapters, day, seed=second.timing_seed)
                pick = datetime.fromisoformat(preview["keyframes"][0]["scheduled_at"])
                self.assertTrue(day <= pick <= day + timedelta(hours=2))
                self.assertEqual(list(random_events(script, pick-timedelta(seconds=1), pick)),
                                 [(pick, ("light", "power"))])
                shifts.append(int((pick - day).total_seconds()))
            self.assertGreater(len(set(shifts[::7])), 40)
            self.assertTrue(any(s % 60 for s in shifts))

    def test_midnight_and_solar_offset(self):
        self.off["at_second"] = 0
        for shift in (-60, 60):
            with patch("scheduling._pick_time", side_effect=lambda *a: a[-1]+timedelta(minutes=shift)):
                moment = DAY + timedelta(minutes=shift)
                self.assertEqual(list(random_events(self.script, moment-timedelta(minutes=1), moment)),
                                 [(moment, ("light", "power"))])
        del self.off["at_second"]
        self.off.update(anchor="sunset", offset_seconds=600)
        self.script["location"] = dict(latitude=35, longitude=-100)
        base = block_time(dict(self.off, randomize_minutes=0), DAY.date(), UTC, self.script["location"])
        self.assertEqual(self.preview()[0]["window_start"], (base - timedelta(hours=1)).isoformat())
        self.assertEqual(self.preview()[0]["window_end"], (base + timedelta(hours=1)).isoformat())

    def test_spring_forward_skips_nonexistent_minutes(self):
        zone = ZoneInfo("America/Los_Angeles")
        self.off.update(at_second=2*3600+1800, randomize_minutes=10)
        self.assertIsNone(block_time(self.off, date(2026, 3, 8), zone))
        self.off.update(randomize_minutes=60)
        pick = block_time(self.off, date(2026, 3, 8), zone)
        self.assertIn(pick.hour, (1, 3))

    def test_fade_uses_chosen_endpoint(self):
        first = dict(self.off, at_second=0, action="brightness", value=10, randomize_minutes=0)
        end = dict(self.off, action="brightness", kind="dependent", value=100, randomize_minutes=15)
        target = block_time(end, DAY.date(), UTC, name="Night")
        self.assertEqual(effective([first, end], DAY+(target-DAY)/2, UTC, name="Night"), 55)

    def test_coincident_step_off_wins_regardless_of_storage_order(self):
        pick = datetime.fromisoformat(self.preview()[0]["scheduled_at"])
        fixed = dict(self.off, randomize_minutes=0, at_second=int((pick-DAY).total_seconds()), value=True)
        for order in ([self.off, fixed], [fixed, self.off]):
            self.assertIs(effective(order, pick, UTC, name=("", "Night")), False)

    def test_randomized_power_on_resumes_settings_across_scripts_once(self):
        self.off.update(at_second=3720, randomize_minutes=1, value=True)
        moment = datetime.fromisoformat(self.preview()[0]["scheduled_at"])
        self.script["keyframes"].append(dict(self.off, at_second=0, randomize_minutes=0, value=False))
        settings = dict(self.script, id=4, name="Settings", keyframes=[
            dict(device_id="light", action="brightness", at_second=0, kind="independent", value=90)])
        store = Mock()
        store.scripts.return_value = [settings, self.script]
        base = tick_at(moment, 300)
        keys = []
        for start in (base, moment):
            store.enqueue.reset_mock()
            controller = Controller({"devices": [{"id": "light"}]}, store, self.adapters)
            with patch("lighting_service.datetime", wraps=datetime) as clock:
                if start == base:
                    clock.now.return_value = base
                    controller.schedule()
                    # Startup reconciles the fixed midnight off before the chosen on time.
                    self.assertEqual(store.enqueue.call_args.args[3:5], ("power", False))
                    store.enqueue.reset_mock()
                for now in (moment, moment + timedelta(seconds=1), base + timedelta(minutes=5)):
                    clock.now.return_value = now
                    controller.schedule()
            calls = store.enqueue.call_args_list
            self.assertEqual([c.args[3] for c in calls], ["power", "brightness"])
            keys.append([c.args[0] for c in calls])
        self.assertEqual(keys[0], keys[1])

    def test_lone_off_event_fires_once_between_samples(self):
        # A one-minute window must still work with five-minute fade samples.
        self.off.update(at_second=3720, randomize_minutes=1)
        moment = datetime.fromisoformat(self.preview()[0]["scheduled_at"])
        base = tick_at(moment, 300)
        self.assertNotEqual(base, moment)
        store = Mock()
        store.scripts.return_value = [self.script]
        controller = Controller({"devices": [{"id": "light"}]}, store, self.adapters)
        with patch("lighting_service.datetime", wraps=datetime) as clock:
            for now in (base, moment - timedelta(seconds=1), moment, moment + timedelta(seconds=1),
                        base + timedelta(minutes=5)):
                clock.now.return_value = now
                controller.schedule()
                self.assertEqual(store.enqueue.call_count, int(now >= moment))
        call = store.enqueue.call_args
        self.assertEqual(call.args[1:5], ("light", "scheduler", "power", False))
        self.assertEqual(call.kwargs["due_at"], moment.replace(tzinfo=None))

    def test_solar_schedule_uses_same_pick_and_leaves_other_fades_alone(self):
        del self.off["at_second"]
        self.off.update(anchor="sunrise")
        self.script["location"] = dict(latitude=35, longitude=-100)
        moment = datetime.fromisoformat(self.preview()[0]["scheduled_at"])
        store = Mock()
        store.scripts.return_value = [self.script]
        controller = Controller({"devices": [{"id": "light"}]}, store, self.adapters)
        with patch("lighting_service.datetime", wraps=datetime) as clock:
            clock.now.return_value = moment
            controller.schedule()
        self.assertEqual(store.enqueue.call_args.kwargs["due_at"], moment.replace(tzinfo=None))
        self.assertEqual(store.upsert_solar_day.call_count, 2)
        fade = dict(self.script, keyframes=[
            dict(device_id="other", action="brightness", at_second=0, kind="independent", value=10),
            dict(device_id="other", action="brightness", at_second=86399, kind="dependent", value=1000)])
        self.assertEqual(due_changes(fade, moment, 300, event_only=True), [])
