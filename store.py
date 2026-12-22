"""MariaDB persistence. All timestamps are UTC DATETIME(6)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pymysql


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


class Store:
    def __init__(self, config: dict):
        self.config = config

    def connect(self):
        return pymysql.connect(unix_socket=self.config["socket"], user=self.config["user"],
                               password=self.config["password"], database=self.config["database"],
                               charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor,
                               autocommit=False, connect_timeout=5,
                               init_command="SET time_zone = '+00:00'")

    def devices(self) -> list[dict]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id, name, adapter, mac, enabled, capabilities FROM devices ORDER BY id")
            rows = cur.fetchall()
        for row in rows:
            row["capabilities"] = json.loads(row["capabilities"])
        return rows

    def sync_devices(self, devices: list[dict]) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            placeholders = ",".join(["%s"] * len(devices))
            cur.execute(f"UPDATE devices SET enabled=0 WHERE id NOT IN ({placeholders})",
                        tuple(item["id"] for item in devices))
            for item in devices:
                cur.execute("INSERT INTO devices (id,name,adapter,mac,enabled,capabilities) VALUES (%s,%s,%s,%s,%s,%s) "
                            "ON DUPLICATE KEY UPDATE name=VALUES(name),adapter=VALUES(adapter),"
                            "mac=VALUES(mac),enabled=VALUES(enabled),capabilities=VALUES(capabilities)",
                            (item["id"], item["name"], item["adapter"], item.get("mac"), item.get("enabled", True),
                             compact(item["capabilities"])))
            conn.commit()

    def state(self) -> list[dict]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT d.id,d.name,d.adapter,d.mac,d.enabled,d.capabilities,s.power_on,s.mode,"
                        "s.brightness,s.color_temperature,s.hue,s.saturation,s.color_brightness,"
                        "s.observed_at,s.last_error FROM devices d LEFT JOIN device_state s ON d.id=s.device_id ORDER BY d.id")
            rows = cur.fetchall()
        for row in rows:
            row["capabilities"] = json.loads(row["capabilities"])
        return rows

    def record_state(self, device_id: str, state: dict, error: str | None = None) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO device_state (device_id,power_on,mode,brightness,color_temperature,"
                        "hue,saturation,color_brightness,observed_at,last_error) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE "
                        "power_on=VALUES(power_on),mode=VALUES(mode),brightness=VALUES(brightness),"
                        "color_temperature=VALUES(color_temperature),hue=VALUES(hue),"
                        "saturation=VALUES(saturation),color_brightness=VALUES(color_brightness),"
                        "observed_at=VALUES(observed_at),last_error=VALUES(last_error)",
                        (device_id, state.get("power_on"), state.get("mode"), state.get("brightness"),
                         state.get("color_temperature"), state.get("hue"), state.get("saturation"),
                         state.get("color_brightness"), utcnow(), error))
            conn.commit()

    def record_error(self, device_id: str, error: str) -> None:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO device_state (device_id,observed_at,last_error) VALUES (%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE last_error=VALUES(last_error)",
                        (device_id, utcnow(), error[:128]))
            conn.commit()

    def enqueue(self, request_key: str, device_id: str, source: str, action: str, value: object,
                due_at: datetime | None = None, ttl_seconds: int = 600,
                target_mode: str | None = None) -> int | None:
        due_at = due_at or utcnow()
        with self.connect() as conn, conn.cursor() as cur:
            try:
                cur.execute("INSERT INTO commands (request_key,device_id,source,action,value_json,target_mode,"
                            "due_at,expires_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                            (request_key, device_id, source, action, compact(value), target_mode, due_at,
                             due_at + timedelta(seconds=ttl_seconds)))
            except pymysql.err.IntegrityError as error:
                if error.args[0] != 1062:
                    raise
                conn.rollback()
                return None
            command_id = cur.lastrowid
            conn.commit()
        return command_id

    def recover_running(self) -> None:
        """A crash might have applied a command; never replay it blindly."""
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE commands SET status='unverified',finished_at=%s,error_code='service_restart' "
                        "WHERE status='running'", (utcnow(),))
            conn.commit()

    def claim(self) -> dict | None:
        """One contender wins the conditional update; no connection is held during I/O."""
        with self.connect() as conn, conn.cursor() as cur:
            now = utcnow()
            cur.execute("UPDATE commands SET status='expired',finished_at=%s WHERE status='queued' AND expires_at<=%s",
                        (now, now))
            cur.execute("SELECT id,device_id,source,action,value_json,target_mode FROM commands "
                        "WHERE status='queued' AND due_at<=%s ORDER BY due_at,id LIMIT 1", (now,))
            row = cur.fetchone()
            if row:
                cur.execute("UPDATE commands SET status='running',claimed_at=%s "
                            "WHERE id=%s AND status='queued'", (now, row["id"]))
                if cur.rowcount != 1:
                    row = None
            conn.commit()
        if row:
            row["value"] = json.loads(row.pop("value_json"))
        return row

    def finish(self, command_id: int, status: str, observed: dict | None, error_code: str | None = None) -> None:
        if status not in ("applied", "failed", "unverified"):
            raise ValueError("invalid finish status")
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("UPDATE commands SET status=%s,finished_at=%s,observed_json=%s,error_code=%s "
                        "WHERE id=%s AND status='running'",
                        (status, utcnow(), compact(observed) if observed is not None else None,
                         error_code, command_id))
            conn.commit()

    def recent_commands(self, limit: int = 50) -> list[dict]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id,device_id,source,action,value_json,target_mode,status,created_at,"
                        "due_at,finished_at,error_code FROM commands ORDER BY id DESC LIMIT %s", (min(limit, 100),))
            rows = cur.fetchall()
        for row in rows:
            row["value"] = json.loads(row.pop("value_json"))
        return rows

    def scripts(self) -> list[dict]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT id,name,timezone,latitude,longitude,twilight,mode,enabled,revision FROM scripts ORDER BY name")
            scripts = cur.fetchall()
            cur.execute("SELECT k.id,k.script_id,k.device_id,k.at_second,k.anchor,k.offset_seconds,"
                        "k.randomize_minutes,k.kind,k.action,k.value_json "
                        "FROM keyframes k ORDER BY k.script_id,k.device_id,k.action,k.at_second")
            frames = cur.fetchall()
            cur.execute("SELECT script_id,device_id,brightness_scale FROM script_device_settings")
            settings = cur.fetchall()
        by_script = {item["id"]: item for item in scripts}
        for item in scripts:
            item["keyframes"] = []
            item["device_settings"] = {}
            latitude, longitude = item.pop("latitude"), item.pop("longitude")
            item["location"] = ({"latitude": float(latitude), "longitude": float(longitude)}
                                if latitude is not None and longitude is not None else None)
        for frame in frames:
            frame["value"] = json.loads(frame.pop("value_json"))
            by_script[frame.pop("script_id")]["keyframes"].append(frame)
        for entry in settings:
            by_script[entry["script_id"]]["device_settings"][entry["device_id"]] = {
                "brightness_scale": float(entry["brightness_scale"])}
        return scripts

    def save_script(self, name: str, zone: str, enabled: bool, frames: list[dict],
                    script_id: int | None = None, location: dict | None = None,
                    twilight: str = "civil", mode: str | None = None,
                    mode_devices: list[str] | None = None,
                    device_settings: dict[str, float] | None = None) -> int:
        latitude = location["latitude"] if location else None
        longitude = location["longitude"] if location else None
        with self.connect() as conn, conn.cursor() as cur:
            if enabled and mode and mode_devices:
                placeholders = ",".join(["%s"] * len(mode_devices))
                cur.execute("SELECT s.name FROM scripts s JOIN keyframes k ON k.script_id=s.id "
                            "WHERE s.enabled=1 AND s.mode IS NOT NULL AND s.mode<>%s AND s.id<>%s "
                            f"AND k.device_id IN ({placeholders}) LIMIT 1",
                            (mode, script_id or 0, *mode_devices))
                other = cur.fetchone()
                if other:
                    raise ValueError(f"mode conflicts with enabled script: {other['name']}")
            if script_id is None:
                cur.execute("INSERT INTO scripts (name,timezone,latitude,longitude,twilight,mode,enabled) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
                            (name, zone, latitude, longitude, twilight, mode, enabled))
                script_id = cur.lastrowid
            else:
                cur.execute("UPDATE scripts SET name=%s,timezone=%s,latitude=%s,longitude=%s,"
                            "twilight=%s,mode=%s,enabled=%s,revision=revision+1,updated_at=%s WHERE id=%s",
                            (name, zone, latitude, longitude, twilight, mode, enabled, utcnow(), script_id))
                if cur.rowcount != 1:
                    raise ValueError("script not found")
                cur.execute("DELETE FROM keyframes WHERE script_id=%s", (script_id,))
                cur.execute("DELETE FROM script_device_settings WHERE script_id=%s", (script_id,))
            for device_id, scale in (device_settings or {}).items():
                cur.execute("INSERT INTO script_device_settings (script_id,device_id,brightness_scale) "
                            "VALUES (%s,%s,%s)", (script_id, device_id, scale))
            for frame in frames:
                cur.execute("INSERT INTO keyframes (script_id,device_id,at_second,anchor,offset_seconds,"
                            "randomize_minutes,kind,action,value_json) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                            (script_id, frame["device_id"], frame["at_second"], frame["anchor"],
                             frame["offset_seconds"], frame.get("randomize_minutes", 0), frame["kind"], frame["action"],
                             compact(frame["value"])))
            conn.commit()
        return script_id

    def delete_script(self, script_id: int) -> dict:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT name FROM scripts WHERE id=%s FOR UPDATE", (script_id,))
            script = cur.fetchone()
            if script is None:
                raise ValueError("script not found")
            cur.execute("UPDATE commands SET status='expired',finished_at=%s,error_code='script_deleted' "
                        "WHERE status='queued' AND source='scheduler' AND request_key LIKE %s",
                        (utcnow(), f"schedule:{script_id}:%"))
            canceled = cur.rowcount
            cur.execute("DELETE FROM solar_days WHERE script_id=%s", (script_id,))
            cur.execute("DELETE FROM keyframes WHERE script_id=%s", (script_id,))
            cur.execute("DELETE FROM scripts WHERE id=%s", (script_id,))
            conn.commit()
        return {"id": script_id, "name": script["name"], "canceled_commands": canceled}

    def upsert_solar_day(self, script_id: int, revision: int, local_day, events: dict) -> None:
        def utc_naive(name):
            value = events.get(name)
            return value.astimezone(timezone.utc).replace(tzinfo=None) if value else None

        values = tuple(utc_naive(name) for name in ("dawn", "sunrise", "noon", "sunset", "dusk"))
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("INSERT INTO solar_days (script_id,local_date,revision,status,dawn_at,sunrise_at,"
                        "noon_at,sunset_at,dusk_at,calculated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) "
                        "ON DUPLICATE KEY UPDATE revision=VALUES(revision),status=VALUES(status),"
                        "dawn_at=VALUES(dawn_at),sunrise_at=VALUES(sunrise_at),noon_at=VALUES(noon_at),"
                        "sunset_at=VALUES(sunset_at),dusk_at=VALUES(dusk_at),calculated_at=VALUES(calculated_at)",
                        (script_id, local_day, revision, events["status"], *values, utcnow()))
            conn.commit()

    def solar_days(self) -> list[dict]:
        with self.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT sd.script_id,s.name,s.timezone,sd.local_date,sd.status,sd.dawn_at,sd.sunrise_at,"
                        "sd.noon_at,sd.sunset_at,sd.dusk_at FROM solar_days sd "
                        "JOIN scripts s ON s.id=sd.script_id AND s.revision=sd.revision "
                        "ORDER BY sd.local_date DESC,sd.script_id LIMIT 100")
            return cur.fetchall()
