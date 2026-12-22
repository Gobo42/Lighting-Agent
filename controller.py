"""Capability validation and device adapters for the lighting controller."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from typing import Protocol


class CommandError(ValueError):
    """A command cannot safely be applied to a device."""


class PreWriteError(CommandError):
    """The adapter rejected a command before sending any device write."""


class DeviceIdentityError(CommandError):
    """The host answered for a different physical device."""


def canonical_mac(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-fA-F]{2}([:-][0-9a-fA-F]{2}){5}", value):
        raise ValueError("MAC address must contain six hexadecimal octets")
    return value.replace("-", ":").upper()


@dataclass(frozen=True)
class Capability:
    name: str
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[str, ...] = ()


class Device(Protocol):
    def capabilities(self) -> dict[str, Capability]: ...
    def read_state(self) -> dict: ...
    def apply(self, action: str, value: object) -> None: ...


def validate(capabilities: dict[str, Capability], action: str, value: object) -> None:
    cap = capabilities.get(action)
    if cap is None:
        raise CommandError(f"unsupported capability: {action}")
    if action == "power":
        if type(value) is not bool:
            raise CommandError("power requires a Boolean")
    elif action == "color_hsv":
        if not isinstance(value, dict) or set(value) != {"hue", "saturation", "brightness"}:
            raise CommandError("color_hsv requires hue, saturation and brightness")
        for key, maximum in (("hue", 360), ("saturation", 1000), ("brightness", 1000)):
            item = value[key]
            if type(item) is not int or not 0 <= item <= maximum:
                raise CommandError(f"invalid {key}")
        if value["brightness"] < 10:
            raise CommandError("brightness must be at least 10")
    elif cap.choices:
        if type(value) is not str or value not in cap.choices:
            raise CommandError(f"invalid {action}")
    elif type(value) is not int or cap.minimum is None or cap.maximum is None or not cap.minimum <= value <= cap.maximum:
        raise CommandError(f"{action} out of range")


class Skylora:
    """The verified Tuya 3.5 data points; raw/sky/diy writes are excluded."""

    def __init__(self, host: str, device_id: str, local_key: str):
        self.host, self.device_id, self.local_key = host, device_id, local_key

    def capabilities(self) -> dict[str, Capability]:
        return {"power": Capability("power"), "brightness": Capability("brightness", 10, 1000),
                "color_temperature": Capability("color_temperature", 0, 1000),
                "color_hsv": Capability("color_hsv")}

    def _connect(self):
        import tinytuya
        device = tinytuya.BulbDevice(self.device_id, self.host, self.local_key)
        device.set_version(3.5)
        device.set_socketTimeout(4)
        return device

    def read_state(self) -> dict:
        reply = self._connect().status()
        if not isinstance(reply, dict) or not isinstance(reply.get("dps"), dict):
            raise CommandError("device did not return data points")
        if "Error" in reply or "error" in reply:
            raise CommandError("device status failed")
        dps = reply["dps"]
        state = {"power_on": dps.get("20"), "mode": dps.get("21"),
                 "brightness": dps.get("22"), "color_temperature": dps.get("23")}
        raw = dps.get("24")
        if isinstance(raw, str) and re.fullmatch(r"[0-9a-fA-F]{12}", raw):
            state.update(hue=int(raw[0:4], 16), saturation=int(raw[4:8], 16),
                         color_brightness=int(raw[8:12], 16))
        return state

    def apply(self, action: str, value: object, target_mode: str | None = None) -> None:
        validate(self.capabilities(), action, value)
        if target_mode is not None and target_mode not in ("white", "colour"):
            raise PreWriteError("unsupported Skylora target mode")
        if target_mode == "white" and action == "color_hsv":
            raise PreWriteError("HSV color requires colour mode")
        if target_mode == "colour" and action == "color_temperature":
            raise PreWriteError("color temperature requires white mode")
        try:
            before = self.read_state()
        except CommandError as exc:
            raise PreWriteError(str(exc)) from exc
        mode = before["mode"]
        if target_mode == "colour" and action == "brightness" and (
                before.get("hue") is None or before.get("saturation") is None):
            raise PreWriteError("color state unavailable")
        if target_mode and action != "power":
            if mode not in ("white", "colour", "sky", "diy"):
                raise PreWriteError("current Skylora mode is unknown")
            if mode != target_mode:
                reply = self._connect().set_value(21, target_mode)
                if isinstance(reply, dict) and ("Error" in reply or "error" in reply):
                    raise CommandError("device rejected mode change")
                mode = target_mode
        if action == "brightness":
            if mode == "colour":
                if before.get("hue") is None or before.get("saturation") is None:
                    raise PreWriteError("color state unavailable")
                action = "color_hsv"
                value = {"hue": before["hue"], "saturation": before["saturation"], "brightness": value}
            elif mode != "white":
                raise PreWriteError("brightness needs white or colour mode")
        if action == "color_temperature" and mode != "white":
            raise PreWriteError("color temperature needs white mode")
        if action == "color_hsv" and mode != "colour":
            raise PreWriteError("HSV color needs colour mode")
        dp = {"power": 20, "brightness": 22, "color_temperature": 23, "color_hsv": 24}[action]
        if action == "color_hsv":
            value = "".join(f"{value[key]:04x}" for key in ("hue", "saturation", "brightness"))
        reply = self._connect().set_value(dp, value)
        if isinstance(reply, dict) and ("Error" in reply or "error" in reply):
            raise CommandError("device rejected command")


class TPLink:
    """Kasa and Tapo plugs via python-kasa. Only the P135 supports dimming."""

    MODELS = ("hs103", "kp115", "p100", "p135")

    def __init__(self, host: str, model: str, username: str | None = None,
                 password: str | None = None, expected_mac: str | None = None):
        if model not in self.MODELS:
            raise CommandError("unsupported TP-Link model")
        self.host, self.model, self.username, self.password = host, model, username, password
        self.expected_mac = canonical_mac(expected_mac) if expected_mac else None

    async def _device(self):
        from kasa import Discover
        device = await Discover.discover_single(self.host, username=self.username, password=self.password)
        if device is None:
            raise CommandError("device not discovered")
        try:
            await device.update()
            if self.expected_mac and canonical_mac(device.mac) != self.expected_mac:
                raise DeviceIdentityError("device MAC does not match configured address")
        except Exception:
            await device.protocol.close()
            raise
        return device

    def capabilities(self) -> dict[str, Capability]:
        caps = {"power": Capability("power")}
        if self.model == "p135":
            caps["brightness"] = Capability("brightness", 1, 100)
        return caps

    def _power(self, device) -> bool:
        return bool(device.is_on)

    async def _read(self) -> dict:
        device = await self._device()
        try:
            state = {"power_on": self._power(device), "mode": None, "brightness": None,
                     "color_temperature": None}
            light = device.modules.get("Light")
            if self.model == "p135" and light is not None:
                state["brightness"] = light.brightness
            return state
        finally:
            await device.protocol.close()

    def read_state(self) -> dict:
        return asyncio.run(self._read())

    async def _apply(self, action: str, value: object) -> None:
        device = await self._device()
        try:
            if action == "power":
                await (device.turn_on() if value else device.turn_off())
            elif action == "brightness":
                light = device.modules.get("Light")
                if light is None:
                    raise CommandError("dimmer feature unavailable on this device")
                await light.set_brightness(value)
        finally:
            await device.protocol.close()

    def apply(self, action: str, value: object) -> None:
        validate(self.capabilities(), action, value)
        asyncio.run(self._apply(action, value))


class RecoverySwitch(TPLink):
    """A dedicated supply. Only the recovery worker may change its relay."""

    def _power(self, device) -> bool:
        # Some python-kasa devices map missing device_on to False.
        info = device.sys_info
        value = info.get("device_on", info.get("relay_state"))
        if type(value) not in (bool, int) or value not in (0, 1) or bool(value) != device.is_on:
            raise CommandError("missing or inconsistent relay state")
        return bool(value)

    def capabilities(self) -> dict[str, Capability]:
        return {}

    def set_supply(self, on: bool) -> None:
        asyncio.run(self._apply("power", on))


def matches(action: str, value: object, state: dict, target_mode: str | None = None) -> bool:
    if target_mode and state.get("mode") != target_mode:
        return False
    if action == "power":
        return state.get("power_on") is value
    if action == "brightness":
        key = "color_brightness" if state.get("mode") == "colour" else "brightness"
        return state.get(key) == value
    if action == "color_temperature":
        return state.get("color_temperature") == value
    if action == "color_hsv":
        return all(state.get(k if k != "brightness" else "color_brightness") == v for k, v in value.items())
    return False
