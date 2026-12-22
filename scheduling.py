"""Daily keyframes, regular fade samples and randomized event times."""

from __future__ import annotations

from bisect import bisect_left
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from random import Random
from zoneinfo import ZoneInfo

from astral import Observer
from astral import sun as astral_sun


SOLAR_ANCHORS = ("dawn", "sunrise", "noon", "sunset", "dusk")
DEPRESSION = {"civil": 6, "nautical": 12, "astronomical": 18}


@lru_cache(maxsize=512)
def solar_day(day: date, latitude: float, longitude: float, timezone_name: str,
              twilight: str = "civil") -> dict:
    """Return timezone-aware solar times. Missing events fail closed in scheduling."""
    zone = ZoneInfo(timezone_name)
    observer = Observer(latitude=latitude, longitude=longitude)
    depression = DEPRESSION[twilight]
    try:
        events = astral_sun.sun(observer, date=day, dawn_dusk_depression=depression, tzinfo=zone)
    except ValueError:
        events = {}
        for name in SOLAR_ANCHORS:
            function = getattr(astral_sun, name)
            kwargs = {"date": day, "tzinfo": zone}
            if name in ("dawn", "dusk"):
                kwargs["depression"] = depression
            try:
                events[name] = function(observer, **kwargs)
            except ValueError:
                events[name] = None
    return {**{name: events.get(name) for name in SOLAR_ANCHORS},
            "status": "available" if all(events.get(name) is not None for name in SOLAR_ANCHORS)
            else "unavailable"}


def interpolate(start: object, end: object, fraction: float) -> object:
    if type(start) is int and type(end) is int:
        return round(start + (end - start) * fraction)
    if isinstance(start, dict) and isinstance(end, dict) and start.keys() == end.keys():
        return {key: interpolate(start[key], end[key], fraction) for key in start}
    return start


@lru_cache(maxsize=8192)
def _pick_time(day, zone, name, device, anchor, at_second, offset, minutes, base):
    # No row IDs or action names: a draft, saved rows and a restarted worker
    # must all pick the same instant for every action in the block.
    rng = Random(repr((day.isoformat(), zone.key, name, device, anchor, at_second, offset)))
    # Choose a second uniformly, including both ends. Work in local wall time.
    radius = minutes * 60
    shift = rng.randint(-radius, radius)
    moment = base + timedelta(seconds=shift)
    if moment.astimezone(timezone.utc).astimezone(zone) == moment:
        return moment
    # The pick fell in a spring-forward gap. Find the valid seconds on
    # either side, even when the gap covers the entire window.
    def missing(second):
        candidate = base + timedelta(seconds=second)
        return candidate.astimezone(timezone.utc).astimezone(zone) != candidate

    left = bisect_left(range(-radius, shift), True, key=missing)
    right = bisect_left(range(radius, shift, -1), True, key=missing)
    if left + right == 0:
        return None
    pick = rng.randrange(left + right)
    return base + timedelta(seconds=pick - radius if pick < left else radius - (pick - left))


def timing_key(script):
    return (script.get("_timing_seed", ""), script.get("name", ""))


def block_time(frame, day, zone, location=None, twilight="civil", name=""):
    """Resolve a nominal local date, including offsets that cross midnight."""
    anchor = frame.get("anchor", "clock")
    offset = frame.get("offset_seconds", 0)
    if anchor == "clock":
        base = datetime.combine(day, time.min, zone) + timedelta(seconds=frame["at_second"])
    else:
        if location is None:
            return None
        event = solar_day(day, location["latitude"], location["longitude"], zone.key, twilight)[anchor]
        if event is None:
            return None
        base = event + timedelta(seconds=offset)
    minutes = frame.get("randomize_minutes", 0)
    if not minutes:
        return base
    return _pick_time(day, zone, name, frame["device_id"], anchor, frame.get("at_second", 86400),
                      offset, minutes, base)


def random_events(script, start, end):
    """Yield randomized action times in (start, end], including adjacent dates."""
    if not script["enabled"]:
        return
    zone = ZoneInfo(script["timezone"])
    today = start.astimezone(zone).date()
    for frame in script["keyframes"]:
        if not frame.get("randomize_minutes"):
            continue
        for delta in (-1, 0, 1):
            moment = block_time(frame, today + timedelta(days=delta), zone, script.get("location"),
                                script.get("twilight", "civil"), timing_key(script))
            if moment is not None:
                utc = moment.astimezone(timezone.utc)
                if start < utc <= end:
                    yield utc, (frame["device_id"], frame["action"])


def standalone_event(frames):
    """A single randomized step (e.g. off at night) is a daily command, not a constant."""
    return (len(frames) == 1 and frames[0].get("randomize_minutes", 0) > 0
            and frames[0]["kind"] == "independent")


def effective(frames: list[dict], when: datetime, zone: ZoneInfo,
              location: dict | None = None, twilight: str = "civil", name: str = "") -> object | None:
    local_day = when.astimezone(zone).date()
    timeline = []
    # Tomorrow's only event may move before tonight, so include the following day too.
    days = (-2, -1, 0, 1, 2) if any(f.get("randomize_minutes") for f in frames) else (-2, -1, 0, 1)
    for offset in days:
        day = local_day + timedelta(days=offset)
        for frame in frames:
            local_time = block_time(frame, day, zone, location, twilight, name)
            if local_time is None:
                if frame.get("anchor", "clock") == "clock":
                    continue  # This day's entire window falls in a DST gap.
                return None
            timeline.append((local_time.astimezone(timezone.utc), frame))
    # Resolve coincident power commands consistently regardless of SQL row order.
    timeline.sort(key=lambda item: (item[0], item[1]["value"] is False))
    previous = None
    for moment, frame in timeline:
        if moment > when:
            if previous is None:
                return None
            start_at, start = previous
            if frame["kind"] == "dependent" and isinstance(start["value"], (int, dict)):
                fraction = (when - start_at) / (moment - start_at)
                return interpolate(start["value"], frame["value"], fraction)
            return start["value"]
        previous = (moment, frame)
    return previous[1]["value"] if previous else None


def track_values(script, frames, tick, before, last_event):
    """Compare against the last sample, including any intermediate event on this track."""
    args = (ZoneInfo(script["timezone"]), script.get("location"),
            script.get("twilight", "civil"), timing_key(script))
    if last_event is not None and last_event < tick:
        before = last_event
    return effective(frames, tick, *args), effective(frames, before, *args)


def power_sample(script, frames, tick, before, event, event_only):
    """Share identical power gating between local and cross-script settings."""
    if not frames or (standalone_event(frames) and event != tick):
        return None
    current, previous = track_values(script, frames, tick, before, event)
    if event == tick:
        previous = None  # Reassert settings at an explicit power-on.
    elif event_only:
        previous = current
    return current, previous


def due_changes(script: dict, tick: datetime, interval: int, force: bool = False,
                resume_devices: set[str] | None = None, *, events=None, event_only=False) -> list[dict]:
    """Return changed targets and explicit randomized actions at this instant."""
    if not script["enabled"]:
        return []
    before = tick - timedelta(seconds=interval)
    if events is None:
        events = {key: moment for moment, key in sorted(random_events(script, before, tick))}
    grouped = defaultdict(list)
    power_by_device = {}
    for frame in script["keyframes"]:
        grouped[(frame["device_id"], frame["action"])].append(frame)
        if frame["action"] == "power":
            power_by_device.setdefault(frame["device_id"], []).append(frame)
    changes = []
    for (device_id, action), frames in grouped.items():
        power_frames = power_by_device.get(device_id)
        power_event = events.get((device_id, "power"))
        power = power_sample(script, power_frames, tick, before, power_event, event_only)
        if action != "power" and power and power[0] is not True:
            continue
        last_event = events.get((device_id, action))
        hit = last_event == tick
        if standalone_event(frames) and not hit:
            continue
        turning_on = (action != "power" and
                      ((power and power[0] is True and power[1] is not True) or
                       (resume_devices and device_id in resume_devices)))
        if event_only and not (hit or turning_on or force):
            continue
        current, previous = track_values(script, frames, tick, before, last_event)
        if current is not None and (force or hit or turning_on or current != previous):
            changes.append({"device_id": device_id, "action": action, "value": current})
    return changes


def tick_at(now: datetime, interval: int) -> datetime:
    seconds = int(now.timestamp())
    return datetime.fromtimestamp(seconds - seconds % interval, timezone.utc)
