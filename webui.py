"""Authenticated control panel and JSON API on a validated bind address."""

from __future__ import annotations

import base64
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import logging
from pathlib import Path
import re
import socket
import sys
from zoneinfo import available_timezones

from openlocationcode import openlocationcode as olc

from locations import resolve_plus_code


def web_asset(name: str) -> str:
    """Load one allowlisted packaged asset without a runtime config path."""
    if name not in ("index.html", "editor.js", "devices.html", "devices.js"):
        raise ValueError("unknown web asset")
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return (base / "web_assets" / name).read_text(encoding="utf-8")


def jsonify(value: object) -> bytes:
    def default(item):
        if isinstance(item, datetime):
            return item.isoformat() + ("Z" if item.tzinfo is None else "")
        if isinstance(item, date):
            return item.isoformat()
        raise TypeError(type(item).__name__)
    return json.dumps(value, default=default, separators=(",", ":")).encode()


def proxy_identity(headers, client_address) -> bool:
    """Accept only an Authentik UID inserted by a same-host reverse proxy."""
    values = headers.get_all("X-authentik-uid", [])
    try:
        peer = ipaddress.ip_address(client_address[0])
    except ValueError:
        return False
    return (peer.is_loopback and not getattr(peer, "ipv4_mapped", None) and len(values) == 1
            and re.fullmatch(r"[0-9a-f]{64}", values[0]) is not None)


def serve_web(controller, host: str, port: int, credentials: dict | None,
              auth_mode: str = "basic") -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            logging.getLogger("lighting-agent.web").info(format, *args)

        def _auth(self) -> bool:
            if auth_mode == "authentik_proxy":
                return proxy_identity(self.headers, self.client_address)
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                raw = base64.b64decode(header[6:], validate=True).decode("utf-8")
                username, password = raw.split(":", 1)
            except (ValueError, UnicodeError, base64.binascii.Error):
                return False
            return hmac.compare_digest(username, credentials["username"]) and hmac.compare_digest(password, credentials["password"])

        def _send(self, code: int, value: object, content_type: str = "application/json") -> None:
            payload = value.encode() if isinstance(value, str) else jsonify(value)
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(payload)

        def _require_auth(self) -> bool:
            if self._auth():
                return True
            self.send_response(401)
            if auth_mode == "basic":
                self.send_header("WWW-Authenticate", 'Basic realm="Lighting Agent"')
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return False

        def _same_origin(self) -> bool:
            origin = self.headers.get("Origin")
            return not origin or origin in (f"http://{self.headers.get('Host')}",
                                            f"https://{self.headers.get('Host')}")

        def do_GET(self):
            if not self._require_auth():
                return
            try:
                if self.path == "/":
                    self._send(200, web_asset("index.html"), "text/html; charset=utf-8")
                elif self.path == "/devices":
                    self._send(200, web_asset("devices.html"), "text/html; charset=utf-8")
                elif self.path == "/assets/editor.js":
                    self._send(200, web_asset("editor.js"), "text/javascript; charset=utf-8")
                elif self.path == "/assets/devices.js":
                    self._send(200, web_asset("devices.js"), "text/javascript; charset=utf-8")
                elif self.path == "/api/state":
                    self._send(200, controller.store.state())
                elif self.path == "/api/devices":
                    self._send(200, controller.managed_devices())
                elif self.path == "/api/commands":
                    self._send(200, controller.store.recent_commands())
                elif self.path == "/api/scripts":
                    scripts = controller.store.scripts()
                    for script in scripts:
                        location = script.get("location")
                        script["location_code"] = (
                            olc.encode(location["latitude"], location["longitude"], 11)
                            if location else None)
                    self._send(200, scripts)
                elif self.path == "/api/solar":
                    self._send(200, controller.store.solar_days())
                elif self.path == "/api/timezones":
                    self._send(200, sorted(available_timezones()))
                else:
                    self._send(404, {"error": "not found"})
            except Exception:
                logging.getLogger("lighting-agent.web").exception("read failed")
                self._send(500, {"error": "server error"})

        def do_POST(self):
            if not self._require_auth():
                return
            if self.headers.get("Content-Type", "").split(";", 1)[0].strip() != "application/json":
                self._send(415, {"error": "JSON required"})
                return
            if not self._same_origin():
                self._send(403, {"error": "origin rejected"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 65536:
                    raise ValueError("request too large or empty")
                data = json.loads(self.rfile.read(length))
                if not isinstance(data, dict):
                    raise ValueError("JSON object required")
                if self.path == "/api/commands":
                    if set(data) != {"device_id", "action", "value"}:
                        raise ValueError("unexpected command fields")
                    command_id = controller.submit(data["device_id"], data["action"], data["value"])
                    self._send(201, {"id": command_id, "status": "queued"})
                elif self.path == "/api/scripts":
                    self._send(200, {"id": controller.save_script(data)})
                elif (match := re.fullmatch(r"/api/devices/([a-z][a-z0-9_-]{0,63})", self.path)):
                    self._send(200, controller.update_device(match.group(1), data))
                elif (match := re.fullmatch(r"/api/devices/([a-z][a-z0-9_-]{0,63})/matter-code", self.path)):
                    self._send(200, controller.set_matter_code(match.group(1), data))
                elif (match := re.fullmatch(r"/api/devices/([a-z][a-z0-9_-]{0,63})/restart", self.path)):
                    self._send(202, controller.restart_device(match.group(1), data))
                elif self.path == "/api/scripts/preview":
                    self._send(200, controller.preview_script(data))
                elif self.path == "/api/location/resolve":
                    if set(data) != {"plus_code"}:
                        raise ValueError("expected only plus_code")
                    self._send(200, resolve_plus_code(data["plus_code"]))
                else:
                    self._send(404, {"error": "not found"})
            except (ValueError, KeyError, TypeError) as exc:
                self._send(400, {"error": str(exc)[:200]})
            except Exception:
                logging.getLogger("lighting-agent.web").exception("write failed")
                self._send(500, {"error": "server error"})

        def do_DELETE(self):
            if not self._require_auth():
                return
            if not self._same_origin():
                self._send(403, {"error": "origin rejected"})
                return
            match = re.fullmatch(r"/api/scripts/([1-9][0-9]*)", self.path)
            if not match:
                self._send(404, {"error": "not found"})
                return
            script_id = int(match.group(1))
            if script_id > 2**64 - 1:
                self._send(400, {"error": "invalid script id"})
                return
            try:
                self._send(200, controller.delete_script(script_id))
            except ValueError as exc:
                code = 404 if str(exc) == "script not found" else 400
                self._send(code, {"error": str(exc)[:200]})
            except Exception:
                logging.getLogger("lighting-agent.web").exception("delete failed")
                self._send(500, {"error": "server error"})

    class HTTPServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ipaddress.ip_address(host).version == 6 else socket.AF_INET

    HTTPServer((host, port), Handler).serve_forever()
