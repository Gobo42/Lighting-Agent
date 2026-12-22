"""Daily keyframes sampled at the configured update interval."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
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


def effective(frames: list[dict], when: datetime, zone: ZoneInfo,
              location: dict | None = None, twilight: str = "civil") -> object | None:
    local_day = when.astimezone(zone).date()
    timeline = []
    for offset in (-2, -1, 0, 1):
        day = local_day + timedelta(days=offset)
        for frame in frames:
            anchor = frame.get("anchor", "clock")
            if anchor == "clock":
                local_time = datetime.combine(day, time.min, zone) + timedelta(seconds=frame["at_second"])
            else:
                if location is None:
                    return None
                events = solar_day(day, location["latitude"], location["longitude"], zone.key, twilight)
                local_time = events[anchor]
                if local_time is None:
                    return None
                local_time += timedelta(seconds=frame.get("offset_seconds", 0))
            timeline.append((local_time.astimezone(timezone.utc), frame))
    timeline.sort(key=lambda item: item[0])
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


def due_changes(script: dict, tick: datetime, interval: int, force: bool = False,
                resume_devices: set[str] | None = None) -> list[dict]:
    """Return only values that changed since the preceding tick."""
    if not script["enabled"]:
        return []
    zone = ZoneInfo(script["timezone"])
    location = script.get("location")
    twilight = script.get("twilight", "civil")
    grouped = defaultdict(list)
    power_by_device = {}
    for frame in script["keyframes"]:
        grouped[(frame["device_id"], frame["action"])].append(frame)
        if frame["action"] == "power":
            power_by_device.setdefault(frame["device_id"], []).append(frame)
    changes = []
    for (device_id, action), frames in grouped.items():
        power_frames = power_by_device.get(device_id)
        power_now = (effective(power_frames, tick, zone, location, twilight)
                     if power_frames else None)
        if action != "power" and power_frames and power_now is not True:
            continue
        power_before = (effective(power_frames, tick - timedelta(seconds=interval),
                                  zone, location, twilight) if power_frames else None)
        current = effective(frames, tick, zone, location, twilight)
        previous = effective(frames, tick - timedelta(seconds=interval), zone, location, twilight)
        turning_on = (action != "power" and
                      ((power_frames and power_now is True and power_before is not True) or
                       (resume_devices and device_id in resume_devices)))
        if current is not None and (force or turning_on or current != previous):
            changes.append({"device_id": device_id, "action": action, "value": current})
    return changes


def tick_at(now: datetime, interval: int) -> datetime:
    seconds = int(now.timestamp())
    return datetime.fromtimestamp(seconds - seconds % interval, timezone.utc)
