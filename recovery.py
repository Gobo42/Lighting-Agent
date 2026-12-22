"""Dedicated power supplies, driven by the controller's single worker."""

import logging
import time
import uuid

from controller import DeviceIdentityError

LOG = logging.getLogger("lighting-agent.recovery")
COOLDOWN = 1800
OFF_SECONDS = {"restart": 5, "hard_reset": 60}


def recovery_links(items):
    """A managed target has its own card. External equipment uses the switch card."""
    links = {}
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("invalid device")
        if item.get("recovery") is None:
            continue
        settings = item["recovery"]
        if (item.get("adapter") not in ("hs103", "p100", "kp115") or not item.get("mac")
                or not isinstance(settings, dict)):
            raise ValueError("recovery requires a dedicated power plug with a MAC")
        if set(settings) == {"equipment"}:
            label = settings["equipment"]
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= 128:
                raise ValueError("specify the external equipment name")
            target = item["id"]
        elif "target" in settings and set(settings) <= {"target", "automatic"}:
            target = settings["target"]
            if (not isinstance(target, str) or type(settings.get("automatic", False)) is not bool
                    or not any(isinstance(x, dict) and x.get("id") == target
                               and x.get("adapter") == "skylora" for x in items)):
                raise ValueError("recovery needs a Skylora target and optional Boolean automatic")
        else:
            raise ValueError("recovery requires either target or equipment")
        if target in links.values():
            raise ValueError("a device can have only one recovery switch")
        if any(isinstance(x, dict) and x is not item and x.get("host") == item.get("host") for x in items):
            raise ValueError("a recovery switch must have a dedicated IP")
        links[item["id"]] = target
    return links


class Recovery:
    """Record the obligation to restore power before attempting any off write."""

    def __init__(self, switch, target, relay, saved, persist):
        self.switch, self.target, self.relay = switch, target, relay
        self.persist = persist
        self.last = saved.get("started", 0)
        self.phase = saved.get("phase", "idle")
        self.token = saved.get("token")
        self.duration = saved.get("duration", 5)
        self.off_verified = saved.get("off_verified", False)
        self.restore_at = saved.get("restore_at", 0)
        remaining = min(60, max(0, self.restore_at - time.time()))
        self.next_check = time.monotonic() + remaining if self.phase == "restore" else 0
        self.deadline = time.time() + 120
        self.attempts = 0
        self.clear_failures()

    @property
    def busy(self):
        return self.phase in ("requested", "restore", "waiting", "schedule")

    def clear_failures(self):
        self.armed = False
        self.failures = 0

    def info(self, name, settings, available):
        return {"switch": name, "switch_id": self.switch, "equipment": settings.get("equipment"),
                "automatic": settings.get("automatic", False), "phase": self.phase,
                "busy": self.busy, "available": available,
                "remaining": max(0, int(self.next_check - time.monotonic() + 0.999))
                             if self.phase == "restore" and self.off_verified else 0}

    def request(self, mode):
        if self.busy:
            raise ValueError("recovery already in progress")
        if self.phase == "power_unknown":
            # An operator can retry an interrupted restoration, never cycle again.
            if mode != "restore":
                raise ValueError("restore power first")
            self.attempts = self.next_check = 0
            self.phase = "restore"
            return
        if not isinstance(mode, str) or mode not in OFF_SECONDS:
            raise ValueError("choose restart or hard_reset")
        if time.time() < self.last + 15:
            raise ValueError("wait 15 seconds between restart requests")
        self.duration = OFF_SECONDS[mode]
        self.phase = "requested"

    def poll_result(self, ok, automatic):
        if self.busy:
            return
        if ok:
            self.armed = True
            self.failures = 0
        elif automatic and self.armed:
            self.failures += 1
            if self.failures >= 3 and time.time() >= self.last + COOLDOWN and self.phase != "power_unknown":
                self.request("restart")

    def _record(self, phase):
        # A storage fault after restoration must not cause repeated relay writes.
        self.phase = phase
        self.persist({"phase": phase, "started": self.last, "token": self.token,
                      "duration": self.duration, "off_verified": self.off_verified,
                      "restore_at": self.restore_at})
        LOG.info("supply %s for %s: %s", self.switch, self.target, phase)

    def _begin(self):
        self.clear_failures()
        try:
            if self.relay.read_state()["power_on"] is not True:
                self.phase = "already_off"
                return
        except Exception as exc:
            self.phase = "unreachable"
            LOG.warning("supply %s preflight: %s", self.switch, type(exc).__name__)
            return
        self.token = uuid.uuid4().hex
        self.last = time.time()
        self.attempts = 0
        self.off_verified = False
        self.restore_at = self.next_check = 0
        try:
            self._record("restore")
        except Exception:
            self.phase = "storage_error"
            raise
        try:
            self.relay.set_supply(False)
            self.off_verified = self.relay.read_state()["power_on"] is False
        except Exception as exc:
            LOG.warning("supply %s off uncertain: %s", self.switch, type(exc).__name__)
        if not self.off_verified:
            self._restore()
            return
        self.next_check = time.monotonic() + self.duration
        self.restore_at = time.time() + self.duration
        self._record("restore")

    def _restore(self):
        self.attempts += 1
        try:
            self.relay.set_supply(True)
            if self.relay.read_state()["power_on"] is not True:
                raise RuntimeError("power unconfirmed")
        except Exception as exc:
            LOG.warning("supply %s restore: %s", self.switch, type(exc).__name__)
            self.next_check = time.monotonic() + 5
            if self.attempts >= 3 or isinstance(exc, DeviceIdentityError):
                self._record("power_unknown")
            return
        self.deadline = time.time() + 120
        if not self.off_verified:
            self._record("off_unconfirmed")
        else:
            self._record("waiting" if self.target != self.switch else "power_on")

    def step(self, controller):
        if not self.busy or time.monotonic() < self.next_check:
            return
        if self.phase == "requested":
            self._begin()
        elif self.phase == "restore":
            self._restore()
        elif self.phase == "waiting":
            try:
                if type(controller.observe(self.target).get("power_on")) is not bool:
                    raise RuntimeError("missing power state")
            except Exception:
                self.next_check = time.monotonic() + 5
                if time.time() >= self.deadline:
                    self._record("timeout")
                return
            self._record("schedule")
        elif self.phase == "schedule":
            controller.schedule(recover=self.target, token=self.token)
            self._record("reconnected")

