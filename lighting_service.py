"""Lighting controller service: schedule, execute, observe and serve the UI."""

from __future__ import annotations

import argparse
import copy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import fcntl
import ipaddress
import json
import logging
import math
import os
from pathlib import Path
import re
import stat
import threading
import tempfile
import time
import uuid
from decimal import Decimal
from zoneinfo import ZoneInfo

import pymysql

from controller import CommandError, DeviceIdentityError, PreWriteError, RecoverySwitch, Skylora, TPLink, canonical_mac, matches, validate
from recovery import Recovery, recovery_links
from locations import decode_full_code
from scheduling import (DEPRESSION, SOLAR_ANCHORS, block_time, due_changes,
                        power_sample, random_events, solar_day, tick_at)
from store import Store, utcnow
from webui import serve_web

LOG = logging.getLogger("lighting-agent")
ID = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def read_json(path: Path, secret: bool = False) -> dict:
    if path.is_symlink():
        raise ValueError(f"symlink config refused: {path}")
    info = path.stat()
    mode = stat.S_IMODE(info.st_mode)
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in ({os.geteuid()} if secret else {os.geteuid(), 0}):
        raise ValueError(f"config must be owned by the service or root: {path}")
    if secret and mode != 0o600:
        raise ValueError(f"secret file must be 0600: {path}")
    if secret:
        parent = path.parent
        parent_info = parent.stat()
        if parent.is_symlink() or parent_info.st_uid != os.geteuid() or stat.S_IMODE(parent_info.st_mode) != 0o700:
            raise ValueError(f"credential directory must be owned and 0700: {parent}")
    if not secret and mode & 0o137:
        raise ValueError(f"non-secret config must not be group writable or accessible by others: {path}")
    with path.open("r", encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, dict):
        raise ValueError(f"expected JSON object: {path}")
    return value


def relative_path(base: Path, name: str) -> Path:
    candidate = Path(name)
    if ".." in candidate.parts:
        raise ValueError("parent traversal in config path")
    return candidate if candidate.is_absolute() else base / candidate


def write_device_overrides(path: Path, data: dict) -> None:
    """Atomically publish non-secret device state in the service state tree."""
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("symlink device override path refused")
    directory = path.parent.stat()
    if (directory.st_uid != os.geteuid() or not stat.S_ISDIR(directory.st_mode)
            or stat.S_IMODE(directory.st_mode) & 0o027):
        raise ValueError("device state directory must be service-owned with safe permissions")
    if path.exists():
        info = path.stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) not in (0o600, 0o640)):
            raise ValueError("device override file must be service-owned with safe permissions")
    fd, temporary = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    try:
        os.fchmod(fd, 0o640)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def normalize_matter_code(value: str) -> str:
    """Accept a Matter manual setup code or QR payload without logging it."""
    if not isinstance(value, str):
        raise ValueError("Matter code must be text")
    code = value.strip()
    if code.upper().startswith("MT:"):
        code = code.upper()
        if re.fullmatch(r"MT:[0-9A-Z.\-]{10,125}", code):
            return code
    else:
        code = re.sub(r"[ -]", "", code)
        if re.fullmatch(r"[0-9]{11}|[0-9]{21}", code):
            return code
    raise ValueError("enter an 11- or 21-digit Matter code or an MT: QR payload")


def write_matter_codes(path: Path, codes: dict[str, str]) -> None:
    """Persist pairing codes under a service-owned 0700 state subdirectory."""
    parent = path.parent
    if parent.is_symlink() or path.is_symlink():
        raise ValueError("symlink Matter credential path refused")
    if not parent.exists():
        state = parent.parent.stat()
        if (not stat.S_ISDIR(state.st_mode) or state.st_uid != os.geteuid()
                or stat.S_IMODE(state.st_mode) & 0o027):
            raise ValueError("Matter credential parent must be service-owned")
        parent.mkdir(mode=0o700)
    info = parent.stat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700):
        raise ValueError("Matter credential directory must be service-owned and 0700")
    if path.exists():
        current = path.stat()
        if (not stat.S_ISREG(current.st_mode) or current.st_uid != os.geteuid()
                or current.st_nlink != 1 or stat.S_IMODE(current.st_mode) != 0o600):
            raise ValueError("Matter credential file must be service-owned and 0600")
    fd, temporary = tempfile.mkstemp(prefix=".matter-codes-", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump({"devices": codes}, file, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def validate_web_bind(host: str, allow_private: bool = False) -> None:
    if not isinstance(host, str) or "%" in host:
        raise ValueError("web_listen requires an IP address")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("web_listen must be an IP address") from None
    if address.is_loopback and not getattr(address, "ipv4_mapped", None):
        return
    private_networks = (ipaddress.ip_network("10.0.0.0/8"),
                        ipaddress.ip_network("172.16.0.0/12"),
                        ipaddress.ip_network("192.168.0.0/16"))
    if not allow_private or not isinstance(address, ipaddress.IPv4Address) or not any(
            address in network for network in private_networks):
        raise ValueError("web UI must listen on loopback or an explicitly allowed RFC 1918 IPv4 address")


def validate_web_auth(cfg: dict) -> str:
    mode = cfg.get("web_auth_mode", "basic")
    if mode not in ("basic", "authentik_proxy"):
        raise ValueError("web_auth_mode must be basic or authentik_proxy")
    if mode == "authentik_proxy":
        validate_web_bind(cfg.get("web_listen"))
    return mode


def configuration(path: Path) -> tuple[dict, Store, dict]:
    cfg = read_json(path)
    base = path.parent
    interval = cfg.get("update_interval_seconds", 300)
    if type(interval) is not int or not 10 <= interval <= 3600:
        raise ValueError("update_interval_seconds must be 10..3600")
    allow_private = cfg.get("web_allow_private_bind", False)
    if type(allow_private) is not bool:
        raise ValueError("web_allow_private_bind must be a Boolean")
    auth_mode = validate_web_auth(cfg)
    if auth_mode == "basic":
        validate_web_bind(cfg.get("web_listen"), allow_private)
    port = cfg.get("web_port")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("web_port requires an integer from 1 to 65535")
    db = read_json(relative_path(base, cfg["database_credentials_file"]), secret=True)
    if not db.get("socket", "").startswith("/") or not db.get("user") or not db.get("database"):
        raise ValueError("database credentials require absolute Unix socket, user and database")
    if not isinstance(db.get("password"), str) or db["password"].startswith("REPLACE_"):
        raise ValueError("set a database password")
    if auth_mode == "basic":
        auth = read_json(relative_path(base, cfg["web_credentials_file"]), secret=True)
        if not isinstance(auth.get("username"), str) or not isinstance(auth.get("password"), str) or len(auth["password"]) < 24 or auth["password"].startswith("REPLACE_"):
            raise ValueError("web credentials require username and password of at least 24 characters")
    items = cfg.get("devices", [])
    if not isinstance(items, list) or not items:
        raise ValueError("configure at least one device")
    state_dir = Path(cfg.get("state_directory", "/var/lib/lighting-agent"))
    if not state_dir.is_absolute() or state_dir.is_symlink():
        raise ValueError("state_directory must be an absolute directory without symlinks")
    overrides_path = state_dir / "device-overrides.json"
    if overrides_path.exists() or overrides_path.is_symlink():
        overrides_data = read_json(overrides_path)
        if set(overrides_data) != {"devices"} or not isinstance(overrides_data["devices"], dict):
            raise ValueError("invalid device override format")
        overrides = overrides_data["devices"]
    else:
        overrides = {}
    by_id = {item.get("id"): item for item in items if isinstance(item, dict)}
    for device_id, values in overrides.items():
        if (device_id not in by_id or not isinstance(values, dict)
                or set(values) - {"recovery"} != {"name", "host", "enabled"}):
            raise ValueError("device override references an unknown device or invalid fields")
        by_id[device_id].update(values)
    cfg["_device_overrides"] = overrides
    links = recovery_links(items)
    adapters = {}
    macs = set()
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not ID.fullmatch(item["id"]):
            raise ValueError("invalid device id")
        if (item["id"] in adapters or not isinstance(item.get("name"), str)
                or not item["name"].strip() or type(item.get("enabled", True)) is not bool):
            raise ValueError("duplicate device id or missing name")
        host = item.get("host")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValueError(f"device {item['id']} needs an IP address") from None
        if item.get("mac") is not None:
            item["mac"] = canonical_mac(item["mac"])
            if item["mac"] in macs:
                raise ValueError("duplicate device MAC address")
            macs.add(item["mac"])
        credentials = read_json(relative_path(base, item["credentials_file"]), secret=True)
        if item["adapter"] == "skylora":
            adapters[item["id"]] = Skylora(host, credentials["device_id"], credentials["local_key"])
        elif item["adapter"] in TPLink.MODELS:
            adapter = RecoverySwitch if item["id"] in links else TPLink
            adapters[item["id"]] = adapter(host, item["adapter"], credentials.get("username"),
                                            credentials.get("password"), item.get("mac"))
        else:
            raise ValueError(f"unknown adapter: {item['adapter']}")
    return cfg, Store(db), adapters


def script_mode(data: dict, frames: list[dict], adapters: dict) -> str | None:
    mode = data.get("mode")
    if mode not in (None, "white", "colour"):
        raise ValueError("mode must be white, colour, or null")
    required = set()
    for frame in frames:
        if isinstance(adapters[frame["device_id"]], Skylora):
            if frame["action"] == "color_temperature":
                required.add("white")
            elif frame["action"] == "color_hsv":
                required.add("colour")
    if len(required) > 1:
        raise ValueError("one script cannot mix white temperature and colour HSV actions")
    if required:
        needed = next(iter(required))
        if mode is not None and mode != needed:
            raise ValueError(f"{next(iter(required))} mode is required by this script's color actions")
        mode = needed
    return mode


def script_device_settings(data: dict, frames: list[dict], adapters: dict) -> dict[str, float]:
    settings = data.get("device_settings", {})
    if not isinstance(settings, dict):
        raise ValueError("device_settings must be an object keyed by device ID")
    used = {frame["device_id"] for frame in frames}
    normalized = {}
    for device_id, values in settings.items():
        if device_id not in adapters or device_id not in used:
            raise ValueError(f"device_settings references an unknown or unused device: {device_id}")
        if "brightness" not in adapters[device_id].capabilities():
            raise ValueError(f"device {device_id} does not support brightness scaling")
        if not isinstance(values, dict) or set(values) != {"brightness_scale"}:
            raise ValueError(f"device_settings for {device_id} needs only brightness_scale")
        scale = values["brightness_scale"]
        if type(scale) not in (int, float) or not 0.01 <= scale <= 10.0 or not math.isfinite(scale):
            raise ValueError(f"brightness_scale for {device_id} must be between 0.01 and 10.0")
        if Decimal(str(scale)).as_tuple().exponent < -4:
            raise ValueError(f"brightness_scale for {device_id} supports at most four decimal places")
        normalized[device_id] = float(scale)
    return normalized


def scaled_brightness(action: str, value: object, scale: float, capabilities: dict) -> object:
    """Scale a calculated scheduled target without altering its saved keyframe."""
    if action not in ("brightness", "color_hsv") or scale == 1.0:
        return value
    cap = capabilities["brightness"]
    minimum, maximum = cap.minimum, cap.maximum
    original = value if action == "brightness" else value["brightness"]
    scaled = min(max(math.floor(original * scale + 0.5), minimum), maximum)
    return scaled if action == "brightness" else {**value, "brightness": scaled}


def random_window(frame: dict) -> int:
    if "randomize_hours" in frame and "randomize_minutes" in frame:
        raise ValueError("choose either randomize_minutes or randomize_hours")
    hours = "randomize_hours" in frame
    value = frame["randomize_hours"] if hours else frame.get("randomize_minutes", 0)
    if type(value) not in (int, float) or not 0 <= value <= (12 if hours else 720):
        raise ValueError("randomization must be 0–720 minutes or 0–12 hours")
    minutes = Decimal(str(value)) * (60 if hours else 1)
    if minutes != int(minutes):
        raise ValueError("randomization must resolve to whole minutes")
    return int(minutes)


def check_script(data: dict, adapters: dict) -> tuple[str, str, bool, list[dict], dict | None, str]:
    name = data.get("name")
    zone = data.get("timezone")
    enabled = data.get("enabled", False)
    frames = data.get("keyframes")
    if not isinstance(name, str) or not 1 <= len(name) <= 128 or not isinstance(zone, str) or type(enabled) is not bool:
        raise ValueError("invalid script metadata")
    ZoneInfo(zone)
    location = data.get("location")
    twilight = data.get("twilight", "civil")
    if type(twilight) is not str or twilight not in DEPRESSION:
        raise ValueError("invalid twilight type")
    if location is not None:
        if isinstance(location, dict) and set(location) == {"plus_code"}:
            decoded = decode_full_code(location["plus_code"])
            location = {"latitude": decoded["latitude"], "longitude": decoded["longitude"]}
        if not isinstance(location, dict) or set(location) != {"latitude", "longitude"}:
            raise ValueError("location needs a full Plus Code or latitude and longitude")
        for field, limit in (("latitude", 90), ("longitude", 180)):
            value = location[field]
            if type(value) not in (int, float) or abs(value) > limit or not math.isfinite(value):
                raise ValueError(f"invalid {field}")
    if not isinstance(frames, list) or len(frames) > 1000:
        raise ValueError("keyframes must be an array of at most 1000 entries")
    seen = set()
    normalized = []
    timing_fields = {"device_id", "at_second", "anchor", "offset_seconds", "randomize_minutes", "randomize_hours"}
    for frame in frames:
        if not isinstance(frame, dict):
            raise ValueError("invalid keyframe fields")
        if "actions" in frame:
            if ("device_id" not in frame or
                    not set(frame) <= timing_fields | {"actions"} or
                    not isinstance(frame["actions"], list) or not frame["actions"]):
                raise ValueError("invalid grouped keyframe")
            actions = frame["actions"]
        else:
            if (not {"device_id", "kind", "action", "value"} <= set(frame) or
                    not set(frame) <= timing_fields | {"kind", "action", "value"}):
                raise ValueError("invalid keyframe fields")
            actions = [{key: frame[key] for key in ("action", "kind", "value")}]
        device_id = frame["device_id"]
        if device_id not in adapters:
            raise ValueError("invalid keyframe device")
        anchor = frame.get("anchor", "clock")
        offset = frame.get("offset_seconds", 0)
        minutes = random_window(frame)
        if anchor == "clock":
            at_second = frame.get("at_second")
            if type(at_second) is not int or not 0 <= at_second < 86400 or type(offset) is not int or offset != 0:
                raise ValueError("invalid clock keyframe time")
        elif anchor in SOLAR_ANCHORS:
            if location is None or frame.get("at_second", 86400) != 86400 or type(offset) is not int or not -7200 <= offset <= 7200:
                raise ValueError("solar keyframe needs location and an offset within two hours")
            at_second = 86400
        else:
            raise ValueError("unknown keyframe anchor")
        for entry in actions:
            if not isinstance(entry, dict) or set(entry) != {"action", "kind", "value"}:
                raise ValueError("invalid keyframe action")
            action, kind = entry["action"], entry["kind"]
            if kind not in ("independent", "dependent") or (kind == "dependent" and action == "power"):
                raise ValueError("dependent power and unknown keyframe kinds are unsupported")
            validate(adapters[device_id].capabilities(), action, entry["value"])
            identity = (device_id, action, anchor, at_second, offset)
            if identity in seen:
                raise ValueError("duplicate keyframe action")
            if len(normalized) >= 1000:
                raise ValueError("keyframes must contain at most 1000 actions")
            seen.add(identity)
            normalized.append({"device_id": device_id, "at_second": at_second, "anchor": anchor,
                               "offset_seconds": offset, "randomize_minutes": minutes,
                               "kind": kind, "action": action,
                               "value": entry["value"]})
    script_mode(data, normalized, adapters)
    script_device_settings(data, normalized, adapters)
    return name, zone, enabled, normalized, location, twilight


def preview_script(data: dict, adapters: dict, now: datetime | None = None, *, seed="") -> dict:
    """Resolve one local day's clock and solar blocks without storing or queuing work."""
    name, zone_name, _, frames, location, twilight = check_script(data, adapters)
    device_settings = script_device_settings(data, frames, adapters)
    zone = ZoneInfo(zone_name)
    day = (now or datetime.now(timezone.utc)).astimezone(zone).date()
    rows = []
    for index, frame in enumerate(frames):
        moment = block_time(frame, day, zone, location, twilight, (seed, name))
        window = timedelta(minutes=frame["randomize_minutes"])
        base = block_time(dict(frame, randomize_minutes=0), day, zone, location, twilight) if window else None
        scale = device_settings.get(frame["device_id"], 1.0)
        output = scaled_brightness(frame["action"], frame["value"], scale,
                                   adapters[frame["device_id"]].capabilities())
        rows.append({"index": index, "device_id": frame["device_id"], "action": frame["action"],
                     "kind": frame["kind"], "anchor": frame["anchor"],
                     "value": frame["value"], "scaled_value": output,
                     "scheduled_at": moment.isoformat() if moment else None,
                     "window_start": (base - window).isoformat() if base else None,
                     "window_end": (base + window).isoformat() if base else None,
                     "_order": moment.timestamp() if moment else float("inf")})
    rows.sort(key=lambda row: (row["_order"], row["index"]))
    for row in rows:
        del row["_order"]
    return {"name": name, "date": day.isoformat(), "timezone": zone_name, "keyframes": rows}


class Controller:
    def __init__(self, cfg: dict, store: Store, adapters: dict):
        self.cfg, self.store, self.adapters = cfg, store, adapters
        self.overrides_path = Path(cfg.get("state_directory", "/var/lib/lighting-agent")) / "device-overrides.json"
        self.matter_codes_path = self.overrides_path.parent / "credentials" / "matter-codes.json"
        self.interval = cfg.get("update_interval_seconds", 300)
        self.last_tick = None
        self.next_random_tick = None
        self.timing_seed = ""
        self.last_observed = 0.0
        self.solar_seen = set()
        self.pending_scripts = set()
        self.deleted_scripts = set()
        self.script_lock = threading.RLock()
        self.stop = threading.Event()
        self.recoveries = self._jobs(cfg, adapters)

    def _jobs(self, cfg, adapters):
        jobs = {}
        for switch, target in recovery_links(cfg.get("devices", [])).items():
            adapter = adapters[switch]
            old = getattr(self, "recoveries", {}).get(target)
            if old and old.switch == switch and adapter is old.relay:
                jobs[target] = old
                continue
            path = self.overrides_path.parent / ("recovery-" + adapter.expected_mac.replace(":", "") + ".json")
            saved = read_json(path) if path.exists() or path.is_symlink() else {}
            jobs[target] = Recovery(switch, target, adapter, saved,
                lambda data, path=path: write_device_overrides(path, data))
        return jobs

    def bootstrap(self) -> None:
        # One independent schedule per installation, stable through service restarts.
        path = self.overrides_path.parent / "random-timing.json"
        if not path.exists() and not path.is_symlink():
            write_device_overrides(path, {"seed": uuid.uuid4().hex})
        self.timing_seed = read_json(path).get("seed")
        if not isinstance(self.timing_seed, str) or not re.fullmatch("[a-f0-9]{32}", self.timing_seed):
            raise ValueError("invalid random-timing.json seed")
        self.store.sync_devices(self._registry_devices())
        self.store.recover_running()

    def _registry_devices(self) -> list[dict]:
        items = []
        for item in self.cfg["devices"]:
            caps = {name: asdict(cap) for name, cap in self.adapters[item["id"]].capabilities().items()}
            items.append({"id": item["id"], "name": item["name"], "adapter": item["adapter"],
                          "mac": item.get("mac"), "enabled": item.get("enabled", True),
                          "capabilities": caps})
        return items

    def managed_devices(self) -> list[dict]:
        with self.script_lock:
            return self._managed_devices_locked()

    def _managed_devices_locked(self) -> list[dict]:
        state = {row["id"]: row for row in self.store.state()}
        saved_codes = self._matter_codes()
        names = {item["id"]: item["name"] for item in self.cfg["devices"]}
        recovery = {}
        for target, job in self.recoveries.items():
            settings = self._settings(job)
            recovery[target] = job.info(names[job.switch], settings, self._available(job))
        return [{"id": item["id"], "name": item["name"], "adapter": item["adapter"],
                 "host": item["host"], "mac": item.get("mac"),
                 "recovery_settings": item.get("recovery"),
                 "power_on": state.get(item["id"], {}).get("power_on"),
                 "recovery": recovery.get(item["id"]),
                 "enabled": item.get("enabled", True),
                 "matter_code_saved": item["id"] in saved_codes,
                 "last_error": state.get(item["id"], {}).get("last_error"),
                 "observed_at": state.get(item["id"], {}).get("observed_at")}
                for item in self.cfg["devices"]]

    def _settings(self, job):
        return next(item["recovery"] for item in self.cfg["devices"] if item["id"] == job.switch)

    def _available(self, job):
        return self._enabled(job.switch) and self._enabled(job.target)

    def restart_device(self, device_id, data):
        with self.script_lock:
            job = self.recoveries.get(device_id)
            if (not job or set(data) != {"confirm", "switch_id", "mode"}
                    or data["confirm"] != device_id or data["switch_id"] != job.switch):
                raise ValueError("confirm the device to restart")
            if not self._available(job):
                raise ValueError("enable the recovery switch and device first")
            job.request(data["mode"])
            return {"status": "requested"}

    def _matter_codes(self) -> dict[str, str]:
        if not self.matter_codes_path.exists() and not self.matter_codes_path.is_symlink():
            return {}
        data = read_json(self.matter_codes_path, secret=True)
        codes = data.get("devices")
        if set(data) != {"devices"} or not isinstance(codes, dict):
            raise ValueError("invalid Matter credential format")
        return codes

    def set_matter_code(self, device_id: str, data: dict) -> dict:
        if set(data) != {"code"}:
            raise ValueError("expected only code")
        code = None if data["code"] is None else normalize_matter_code(data["code"])
        with self.script_lock:
            device = next((item for item in self.cfg["devices"] if item["id"] == device_id), None)
            if device is None:
                raise ValueError("device not found")
            if device["adapter"] != "p135":
                raise ValueError("Matter codes are supported only for P135 devices")
            codes = self._matter_codes()
            if code is None:
                codes.pop(device_id, None)
            else:
                codes[device_id] = code
            write_matter_codes(self.matter_codes_path, codes)
            return {"id": device_id, "matter_code_saved": code is not None}

    def update_device(self, device_id: str, data: dict) -> dict:
        if set(data) - {"recovery"} != {"name", "host", "enabled"}:
            raise ValueError("expected name, host and enabled")
        name, host, enabled = data["name"], data["host"], data["enabled"]
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 128 or type(enabled) is not bool:
            raise ValueError("invalid device name or enabled value")
        if not isinstance(host, str):
            raise ValueError("host must be an IP address")
        try:
            ipaddress.ip_address(host)
        except (ValueError, TypeError):
            raise ValueError("host must be an IP address") from None
        with self.script_lock:
            current = next((item for item in self.cfg["devices"] if item["id"] == device_id), None)
            if current is None:
                raise ValueError("device not found")
            if any(job.busy and device_id in (job.switch, job.target) for job in self.recoveries.values()):
                raise ValueError("wait for recovery to complete before editing this device")
            if any(item["id"] != device_id and item["host"] == host for item in self.cfg["devices"]):
                raise ValueError("IP address already belongs to another device")
            if enabled and (host != current["host"] or not current.get("enabled", True)):
                original = self.adapters[device_id]
                candidate = (Skylora(host, original.device_id, original.local_key)
                             if isinstance(original, Skylora) else
                             TPLink(host, original.model, original.username, original.password,
                                    original.expected_mac))
                try:
                    observed = candidate.read_state()
                except Exception as exc:
                    reason = "MAC mismatch" if isinstance(exc, DeviceIdentityError) else type(exc).__name__
                    raise ValueError(f"device read failed at {host}: {reason}") from None
            else:
                observed = None
            updated = copy.deepcopy(self.cfg)
            target = next(item for item in updated["devices"] if item["id"] == device_id)
            target.update(name=name.strip(), host=host, enabled=enabled)
            target["recovery"] = data.get("recovery", current.get("recovery"))
            links = recovery_links(updated["devices"])
            adapters = self.adapters.copy()
            if target["recovery"] != current.get("recovery"):
                if any(job.switch == device_id and job.phase == "power_unknown"
                       for job in self.recoveries.values()):
                    raise ValueError("restore supply power before changing its role")
                if target["recovery"] and any(frame["device_id"] == device_id
                        for script in self.store.scripts() for frame in script["keyframes"]):
                    raise ValueError("remove this switch from all scripts before reserving it for recovery")
                original = self.adapters[device_id]
                cls = RecoverySwitch if device_id in links else TPLink
                adapters[device_id] = cls(host, original.model, original.username, original.password,
                                          original.expected_mac)
            jobs = self._jobs(updated, adapters)
            overrides = copy.deepcopy(self.cfg.get("_device_overrides", {}))
            overrides[device_id] = {key: target[key] for key in ("name", "host", "enabled", "recovery")}
            updated["_device_overrides"] = overrides
            write_device_overrides(self.overrides_path, {"devices": overrides})
            previous, previous_adapters = self.cfg, self.adapters
            self.cfg, self.adapters = updated, adapters
            try:
                self.store.sync_devices(self._registry_devices())
            except Exception:
                self.cfg, self.adapters = previous, previous_adapters
                write_device_overrides(self.overrides_path,
                                       {"devices": previous.get("_device_overrides", {})})
                raise
            self.adapters[device_id].host = host
            self.recoveries = jobs
            for job in self.recoveries.values():
                if device_id in (job.switch, job.target):
                    job.clear_failures()
            if enabled and (not current.get("enabled", True) or host != current["host"]):
                self.last_tick = None
            if observed is not None:
                try:
                    self.store.record_state(device_id, observed)
                except Exception:
                    LOG.exception("device %s updated but readback could not be recorded", device_id)
            return {"id": device_id, "name": name.strip(), "host": host,
                    "enabled": enabled, "mac": current.get("mac")}

    def submit(self, device_id: str, action: str, value: object, source: str = "web") -> int | None:
        if device_id not in self.adapters:
            raise ValueError("unknown device")
        if not self._enabled(device_id):
            raise ValueError("device disabled")
        if self._recovering(device_id):
            raise ValueError("device is restarting")
        validate(self.adapters[device_id].capabilities(), action, value)
        return self.store.enqueue(str(uuid.uuid4()), device_id, source, action, value)

    def save_script(self, data: dict) -> int:
        name, zone, enabled, frames, location, twilight = check_script(data, self.adapters)
        mode = script_mode(data, frames, self.adapters)
        device_settings = script_device_settings(data, frames, self.adapters)
        mode_devices = sorted({frame["device_id"] for frame in frames
                               if isinstance(self.adapters[frame["device_id"]], Skylora)})
        script_id = data.get("id")
        if script_id is not None and (type(script_id) is not int or script_id <= 0):
            raise ValueError("invalid script id")
        with self.script_lock:
            if any(isinstance(self.adapters[f["device_id"]], RecoverySwitch) for f in frames):
                raise ValueError("recovery switches cannot be used in scripts")
            saved = self.store.save_script(name, zone, enabled, frames, script_id, location, twilight,
                                           mode, mode_devices, device_settings)
            self.pending_scripts.add(saved)
        return saved

    def delete_script(self, script_id: int) -> dict:
        if type(script_id) is not int or script_id <= 0:
            raise ValueError("invalid script id")
        with self.script_lock:
            deleted = self.store.delete_script(script_id)
            self.deleted_scripts.add(script_id)
            self.pending_scripts.discard(script_id)
        return deleted

    def preview_script(self, data: dict) -> dict:
        return preview_script(data, self.adapters, seed=self.timing_seed)

    def observe(self, device_id: str) -> dict:
        state = self.adapters[device_id].read_state()
        self.store.record_state(device_id, state)
        return state

    def _enabled(self, device_id: str) -> bool:
        return next(item for item in self.cfg["devices"] if item["id"] == device_id).get("enabled", True)

    def _recovering(self, device_id):
        return device_id in self.recoveries and self.recoveries[device_id].busy

    def execute_one(self) -> bool:
        with self.script_lock:
            return self._execute_locked()

    def _execute_locked(self) -> bool:
        command = self.store.claim()
        if not command:
            return False
        observed = None
        status, error = "failed", "validation_failed"
        try:
            adapter = self.adapters[command["device_id"]]
            if isinstance(adapter, RecoverySwitch):
                error = "recovery_switch_reserved"
                raise CommandError("reserved supply")
            if self._recovering(command["device_id"]):
                error = "device_restarting"
                raise CommandError("device is restarting")
            if not self._enabled(command["device_id"]):
                raise CommandError("device disabled")
            validate(adapter.capabilities(), command["action"], command["value"])
            if command.get("source") == "scheduler" and command["action"] != "power":
                status, error = "failed", "power_unconfirmed"
                observed = self.observe(command["device_id"])
                if observed.get("power_on") is not True:
                    error = "device_off" if observed.get("power_on") is False else "power_unconfirmed"
                    raise CommandError("scheduled setting suppressed while device power is off or unknown")
            status, error = "unverified", "write_uncertain"
            target_mode = command.get("target_mode")
            if target_mode and isinstance(adapter, Skylora):
                adapter.apply(command["action"], command["value"], target_mode)
            else:
                adapter.apply(command["action"], command["value"])
            status, error = "unverified", "readback_failed"
            for attempt in range(3):
                time.sleep(0.35 if attempt == 0 else 0.8)
                observed = self.observe(command["device_id"])
                if matches(command["action"], command["value"], observed, target_mode):
                    break
            status = "applied" if matches(command["action"], command["value"], observed, target_mode) else "unverified"
            error = None if status == "applied" else "readback_mismatch"
        except PreWriteError as exc:
            status, error = "failed", "prewrite_rejected"
            LOG.warning("command %s on %s rejected before write: %s", command["id"], command["device_id"], exc)
        except Exception as exc:
            LOG.warning("command %s on %s: %s", command["id"], command["device_id"], type(exc).__name__)
        self.store.finish(command["id"], status, observed, error)
        return True

    def schedule(self, recover=None, token=None) -> None:
        now = datetime.now(timezone.utc)
        base = tick_at(now, self.interval)
        tick = base
        step = timedelta(seconds=self.interval)
        pending = set()
        if recover is None:
            with self.script_lock:
                pending = self.pending_scripts
                self.pending_scripts = set()
            if self.next_random_tick and base - step < self.next_random_tick <= now:
                # A slow device read can cross the next regular sample boundary.
                tick = self.next_random_tick
                if tick < base:
                    base -= step
            elif self.last_tick is not None and base <= self.last_tick < base + step:
                if not pending:
                    return
                tick = self.last_tick
        try:
            scripts = [dict(script, _timing_seed=self.timing_seed) for script in self.store.scripts()]
            # Only fetch scripts on a regular sample, an edit or the next chosen
            # event. Extra wake-ups must not speed up unrelated fades.
            times = {s["id"]: list(random_events(s, base - step, base + step)) for s in scripts}
            if self.last_tick is None or recover is not None:
                # Reconcile the latest state without replaying intermediate steps.
                tick = max((t for hits in times.values() for t, _ in hits if base < t <= now),
                           default=base)
            event_only = tick != base
            next_random = min((t for hits in times.values() for t, _ in hits if tick < t < base + step),
                              default=None)
            event_times = {sid: {key: t for t, key in sorted(hits) if t <= tick}
                           for sid, hits in times.items()}
            mode_tracks = {}
            for script in scripts:
                if script["enabled"] and script.get("mode"):
                    for frame in script["keyframes"]:
                        if isinstance(self.adapters.get(frame["device_id"]), Skylora):
                            mode_tracks.setdefault(frame["device_id"], set()).add(script["mode"])
            mode_conflicts = {device_id for device_id, modes in mode_tracks.items() if len(modes) > 1}
            power_tracks = {}
            for script in scripts:
                if not script["enabled"]:
                    continue
                tracks = {}
                for frame in script["keyframes"]:
                    if frame["action"] == "power":
                        tracks.setdefault(frame["device_id"], []).append(frame)
                for device_id, frames in tracks.items():
                    power_event = event_times[script["id"]].get((device_id, "power"))
                    power = power_sample(script, frames, tick, tick - step, power_event, event_only)
                    if power:
                        power_tracks.setdefault(device_id, []).append(power)
            power_state = {device_id: states[0][0] if len(states) == 1 else None
                           for device_id, states in power_tracks.items()}
            resume_devices = {device_id for device_id, states in power_tracks.items()
                              if len(states) == 1 and states[0][0] is True and states[0][1] is not True}
            candidates = {}
            conflicts = set()
            for script in scripts:
                location = script.get("location")
                if location:
                    local_date = tick.astimezone(ZoneInfo(script["timezone"])).date()
                    for day in (local_date, local_date + timedelta(days=1)):
                        identity = (script["id"], script["revision"], day)
                        if identity not in self.solar_seen:
                            events = solar_day(day, location["latitude"], location["longitude"],
                                               script["timezone"], script.get("twilight", "civil"))
                            self.store.upsert_solar_day(script["id"], script["revision"], day, events)
                            self.solar_seen.add(identity)
                for change in due_changes(script, tick, self.interval,
                                          force=recover is not None or self.last_tick is None or script["id"] in pending,
                                          resume_devices=resume_devices, events=event_times[script["id"]],
                                          event_only=event_only):
                    if recover is not None and change["device_id"] != recover:
                        continue
                    if recover is None and self._recovering(change["device_id"]):
                        continue
                    if change["action"] != "power" and change["device_id"] in power_state and power_state[change["device_id"]] is not True:
                        continue
                    identity = (change["device_id"], change["action"])
                    if identity in candidates:
                        conflicts.add(identity)
                    else:
                        candidates[identity] = (script, change)

            def command_priority(entry):
                change = entry[1][1]
                if change["action"] == "power":
                    return 0 if change["value"] is True else 3
                return 1 if change["action"] in ("color_temperature", "color_hsv") else 2

            for identity, (script, change) in sorted(candidates.items(), key=command_priority):
                if identity in conflicts:
                    LOG.error("schedule conflict for %s %s", *identity)
                    continue
                if identity[0] in mode_conflicts and identity[1] != "power":
                    LOG.error("script mode conflict for %s; setting write suppressed", identity[0])
                    continue
                try:
                    if not self._enabled(identity[0]):
                        continue
                    capabilities = self.adapters[change["device_id"]].capabilities()
                    scale = script.get("device_settings", {}).get(change["device_id"], {}).get("brightness_scale", 1.0)
                    value = scaled_brightness(change["action"], change["value"], scale, capabilities)
                    validate(capabilities, change["action"], value)
                    # Keep legacy sample keys. Solar events can include fractional seconds.
                    sample = tick.strftime("%Y%m%d%H%M%S%f") if event_only else tick.isoformat()
                    key = f"schedule:{script['id']}:{script['revision']}:{sample}:{identity[0]}:{identity[1]}"
                    if recover is not None:
                        key = f"recovery:{token}:{identity[1]}"
                    with self.script_lock:
                        if script["id"] in self.deleted_scripts:
                            continue
                        target_mode = (script.get("mode") if identity[1] != "power" and
                                       isinstance(self.adapters[identity[0]], Skylora) else None)
                        self.store.enqueue(key, identity[0], "scheduler", identity[1], value,
                                           due_at=tick.replace(tzinfo=None), ttl_seconds=max(600, self.interval * 2),
                                           target_mode=target_mode)
                except (ValueError, KeyError) as exc:
                    LOG.warning("invalid scheduled command for %s: %s", identity[0], type(exc).__name__)
            if recover is None:
                self.last_tick = tick
                self.next_random_tick = next_random
        except Exception:
            with self.script_lock:
                self.pending_scripts.update(pending)
            raise

    def loop(self) -> None:
        while not self.stop.is_set():
            for job in self.recoveries.values():
                if job.busy and self._available(job):
                    try:
                        job.step(self)
                    except Exception:
                        LOG.exception("recovery failed for %s", job.target)
            try:
                self.schedule()
                if (not self.execute_one() and time.monotonic() - self.last_observed > 60
                        and not any(j.phase == "restore" for j in self.recoveries.values())):
                    self.last_observed = time.monotonic()
                    for device_id in self.adapters:
                        if not self._enabled(device_id) or self._recovering(device_id) or any(
                                j.busy and j.switch == device_id for j in self.recoveries.values()):
                            continue
                        job = self.recoveries.get(device_id)
                        try:
                            self.observe(device_id)
                            if job:
                                job.poll_result(True, False)
                        except pymysql.MySQLError:
                            raise
                        except Exception as exc:
                            with self.script_lock:
                                if (job and self.recoveries.get(device_id) is job and self._available(job)
                                        and not isinstance(exc, DeviceIdentityError)):
                                    job.poll_result(False, self._settings(job).get("automatic", False))
                            LOG.warning("read %s failed: %s", device_id, type(exc).__name__)
                            reason = "identity_mismatch" if isinstance(exc, DeviceIdentityError) else type(exc).__name__
                            self.store.record_error(device_id, reason)
            except Exception as exc:
                LOG.exception("controller cycle failed: %s", type(exc).__name__)
            self.stop.wait(1)


def import_script(path: Path, controller: Controller) -> int:
    if path.stat().st_size > 65536:
        raise ValueError("script file exceeds the 64 KiB limit")
    data = read_json(path)
    if "id" in data:
        raise ValueError("remove id; importing never replaces an existing script")
    if data.get("enabled", False) is not False:
        raise ValueError("set enabled to false; enable the script later in the web editor")
    return controller.save_script(data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Lighting controller")
    parser.add_argument("--version", action="version",
                        version="%(prog)s v" + Path(__file__).with_name("VERSION").read_text().strip())
    parser.add_argument("--config", type=Path, default=Path("/etc/lighting-agent/controller.json"))
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check", action="store_true", help="Validate local config without connecting to devices or MariaDB")
    action.add_argument("--import-script", type=Path, metavar="FILE",
                        help="Import one disabled JSON script; never replace an existing script")
    args = parser.parse_args()
    try:
        cfg, store, adapters = configuration(args.config)
        if args.import_script:
            script_id = import_script(args.import_script, Controller(cfg, store, adapters))
            print(f"Imported disabled script {script_id}")
            return
    except pymysql.err.IntegrityError as exc:
        if args.import_script:
            message = "script name already exists" if exc.args[0] == 1062 else "database constraint rejected the script"
            parser.exit(1, f"Import failed: {message}\n")
        raise
    except pymysql.MySQLError as exc:
        if args.import_script:
            parser.exit(1, f"Import failed: database error ({exc.args[0]})\n")
        raise
    except (OSError, ValueError, KeyError, UnicodeError, CommandError) as exc:
        if args.import_script:
            parser.exit(1, f"Import failed: {exc}\n")
        raise
    if args.check:
        print(f"valid config; {len(adapters)} device(s)")
        return
    logging.basicConfig(level=getattr(logging, cfg.get("log_level", "INFO").upper(), logging.INFO))
    state_dir = Path(cfg.get("state_directory", "/var/lib/lighting-agent"))
    if not state_dir.is_absolute() or state_dir.is_symlink() or not state_dir.is_dir():
        raise ValueError("state_directory must be an existing absolute directory without symlinks")
    lock_fd = os.open(state_dir / "service.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o640)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another lighting controller is running") from None
    controller = Controller(cfg, store, adapters)
    controller.bootstrap()
    worker = threading.Thread(target=controller.loop, daemon=True)
    worker.start()
    try:
        auth_mode = validate_web_auth(cfg)
        credentials = (read_json(relative_path(args.config.parent, cfg["web_credentials_file"]), secret=True)
                       if auth_mode == "basic" else None)
        serve_web(controller, cfg["web_listen"], cfg["web_port"], credentials, auth_mode)
    finally:
        controller.stop.set()
        worker.join(timeout=5)
        os.close(lock_fd)


if __name__ == "__main__":
    main()
