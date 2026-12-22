"""Read-only Tuya lighting diagnostics for a single owner-selected device."""
import argparse
import getpass
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
import sys
from urllib.parse import urlsplit
import warnings

import qrcode
import tinytuya
from tuya_sharing import CustomerApi, LoginControl
from tuya_sharing.customerapi import CustomerTokenInfo

# Public QR client identifier and schema from Home Assistant's Tuya integration.
# The app can display "Home Assistant" during this explicit compatibility flow.
CLIENT = "HA_3y9q4ak7g4ephrvke"
SCHEMA = "haauthorize"
VERSIONS = ("3.5", "3.4", "3.3")
NETWORKS = tuple(map(ipaddress.ip_network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
LIGHT_CODES = {
    "switch_led", "work_mode", "bright_value", "bright_value_v2", "temp_value",
    "temp_value_v2", "colour_data", "colour_data_v2", "scene_data", "scene_data_v2",
    "control_data", "control_data_v2", "countdown_1", "switch_1", "bright_min",
    "bright_max", "rhythm_mode", "sleep_mode", "wakeup_mode", "do_not_disturb",
}


class Failure(Exception):
    """Only fixed, shareable diagnostic messages may leave this exception."""


def target(value):
    try:
        address = ipaddress.IPv4Address(value)
    except ValueError:
        raise Failure("Supply one private IPv4 address.") from None
    if not any(address in net and address not in (net.network_address, net.broadcast_address)
               for net in NETWORKS):
        raise Failure("Use a private LAN address in the 10, 172.16/12 or 192.168 ranges.")
    return str(address)


def probe(ip, port):
    if not 1 <= port <= 65535:
        raise Failure("--port must be between 1 and 65535.")
    try:
        with socket.create_connection((ip, port), timeout=4):
            return {f"tcp_{port}": "reachable", "tuya_status": "unverified"}
    except TimeoutError:
        raise Failure(f"TCP {port} timed out. Check the address and LAN routing.") from None
    except ConnectionRefusedError:
        raise Failure(f"TCP {port} refused the connection.") from None
    except OSError:
        raise Failure(f"TCP {port} connection failed. Check the network path.") from None


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{6,64}", value)


def validate(device, key):
    if not valid_id(device) or not isinstance(key, str) or not re.fullmatch(r"[ -~]{16}", key):
        raise Failure("Expected a Virtual ID and a 16-character local key.")
    return device, key


def check_path(path, create=False):
    if ".." in path.parts or any(p.is_symlink() for p in (path, *path.parents)):
        raise Failure("Use a credential path without symlinks or parent traversal.")
    if create:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if path.exists():
            raise Failure("Credential file already exists. Choose a new file.")
    info = path.parent.stat()
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) not in (0o700, 0o750):
        raise Failure("Use an owner-controlled 0700 or 0750 credential directory.")


def save(path, device, key):
    validate(device, key)
    check_path(path, create=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump({"device_id": device, "local_key": key}, stream)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def load(path):
    check_path(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise Failure("Credentials must be an owner-only regular file with mode 0600.")
        raw = stream.read(4097)
        if len(raw) > 4096:
            raise Failure("Credential file exceeds 4096 bytes.")
        try:
            data = json.loads(raw)
        except ValueError:
            raise Failure("Invalid credential JSON.") from None
    if not isinstance(data, dict) or set(data) != {"device_id", "local_key"}:
        raise Failure("Expected only device_id and local_key in credential JSON.")
    return validate(data["device_id"], data["local_key"])


def dp_number(value):
    return bool(re.fullmatch(r"[1-9][0-9]{0,2}", str(value))) and int(value) <= 255


def snapshot(ip, device, key, version):
    for protocol in VERSIONS if version == "auto" else (version,):
        connection = tinytuya.Device(device, address=ip, local_key=key,
                                     version=float(protocol), connection_timeout=3,
                                     connection_retry_limit=1, send_retry_limit=0)
        try:
            reply = connection.status()
        except (OSError, ValueError, RuntimeError):
            continue
        finally:
            connection.close()
        if not isinstance(reply, dict) or "Err" in reply or "Error" in reply:
            continue
        if any(reply.get(k, device) != device for k in ("devId", "gwId")):
            raise Failure("The reply identifies a different device.")
        dps = reply.get("dps")
        if not isinstance(dps, dict) or not dps or not all(dp_number(k) for k in dps):
            continue
        return protocol, {str(k): v for k, v in dps.items()}
    raise Failure("No valid status. Check the address, device credentials and protocol, then close the mobile device panel and retry.")


def read_status(ip, path, version, compare):
    device, key = load(path)
    protocol, dps = snapshot(ip, device, key, version)
    result = {"tuya_status": "received", "protocol": protocol}
    if compare:
        pause("First reading complete. Change one setting in the app, close the device panel, "
              "and press Enter for the second reading. ")
        before = dps
        _, dps = snapshot(ip, device, key, protocol)
        changed = before.keys() ^ dps.keys()
        for k in before.keys() & dps.keys():
            if type(before[k]) is not type(dps[k]) or before[k] != dps[k]:
                changed.add(k)
        result["changed"] = sorted(changed, key=int)
    result["dps"] = {
        k: v if type(v) in (bool, int) and abs(v) < 2**32 else f"<{type(v).__name__}>"
        for k, v in dps.items()
    }
    return result


def pause(message):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise Failure("Run interactively in a private terminal.")
    print(message, end="", file=sys.stderr, flush=True)
    input()


def prompt(label):
    if not sys.stdin.isatty() or not sys.stderr.isatty():
        raise Failure("Run interactively in a private terminal.")
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(label).strip()


def show_qr(token):
    qr = qrcode.QRCode(border=4)
    qr.add_data("tuyaSmart--qrLogin?token=" + token)
    qr.make()
    print("Scan in the Lumary app. Review the account permissions before approving.",
          file=sys.stderr)
    qr.print_ascii(out=sys.stderr, tty=True)
    pause("Press Enter after approval, or Ctrl-C to cancel. ")


def cloud_result(data, message):
    if not isinstance(data, dict) or data.get("success") is not True or not data.get("result"):
        code = str(data.get("code", "")) if isinstance(data, dict) else ""
        raise Failure(message + (f" Provider code {code}." if re.fullmatch(r"[0-9]{1,8}", code) else ""))
    return data["result"]


def capabilities(api, device):
    result = {}
    try:
        spec = api.get(f"/v1.1/m/life/{device}/specifications")["result"]
        result["advertised_functions"] = sorted({f["code"] for f in spec["functions"]
                                                 if f.get("code") in LIGHT_CODES})
    except Exception:
        result["advertised_functions"] = None
    try:
        status = api.get(f"/v1.0/m/life/devices/{device}/status")["result"]
        result["mapping"] = {str(entry["dpId"]): entry["statusCode"]
                             for entry in status["dpStatusRelationDTOS"]
                             if dp_number(entry.get("dpId")) and entry.get("statusCode") in LIGHT_CODES}
    except Exception:
        result["mapping"] = None
    return result


def link(path):
    check_path(path, create=True)
    device = prompt("Skylora Virtual ID (hidden): ")
    if not valid_id(device):
        raise Failure("Invalid Virtual ID format.")
    user = prompt("Tuya sharing uses the public Home Assistant QR client. The app may grant account-wide access.\n"
                  "Continue only if you accept that scope. Enter Lumary User Code (hidden), or Ctrl-C to cancel: ")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{4,64}", user):
        raise Failure("Invalid User Code format.")
    login = LoginControl()
    with login.session:
        token = cloud_result(login.qr_code(CLIENT, SCHEMA, user),
                             "QR request rejected. Lumary account linking may be unsupported.")["qrcode"]
        if not re.fullmatch(r"[A-Za-z0-9_.~-]{1,512}", token):
            raise Failure("Unexpected QR response.")
        show_qr(token)
        ok, info = login.login_result(token, CLIENT, user)
    if not ok:
        cloud_result(info, "Login was declined, expired, or unsupported by this app.")
        raise Failure("Login unsuccessful.")
    endpoint = urlsplit(info["endpoint"])
    if (endpoint.scheme != "https" or not endpoint.hostname or endpoint.username is not None
            or endpoint.port not in (None, 443) or endpoint.path not in ("", "/")
            or endpoint.query or endpoint.fragment):
        raise Failure("Unexpected Tuya endpoint.")
    api = CustomerApi(CustomerTokenInfo(info), CLIENT, user, info["endpoint"].rstrip("/"), None)
    with api.session:
        devices = cloud_result(api.get("/v1.0/m/life/ha/devices/detail", {"devIds": device}),
                               "No matching device was returned for this account.")
        if len(devices) != 1 or devices[0].get("id") != device:
            raise Failure("Account did not return exactly the requested device.")
        key = devices[0].get("local_key")
        if not key:
            raise Failure("Device found, but the provider supplied no local key.")
        save(path, device, key)
        return {"credentials_saved": True, **capabilities(api, device)}


def main(argv=None):
    logging.disable(logging.CRITICAL)  # Provider errors can include tokens or payloads.
    parser = argparse.ArgumentParser(prog="lighting-diagnostic", description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version",
                        version="%(prog)s v" + Path(__file__).with_name("VERSION").read_text().strip())
    commands = parser.add_subparsers(dest="command", required=True)
    probe_cmd = commands.add_parser("probe", help="Check one LAN TCP endpoint without sending a command.")
    probe_cmd.add_argument("ip")
    probe_cmd.add_argument("--port", type=int, required=True, help="Device TCP port (1-65535)")
    link_cmd = commands.add_parser("link", help="Use Tuya's Home Assistant QR flow to save one device's credentials.")
    status_cmd = commands.add_parser("status", help="Read local data points using a protected credential file.")
    status_cmd.add_argument("ip")
    status_cmd.add_argument("--compare", action="store_true", help="Compare two readings around a manual app change.")
    status_cmd.add_argument("--version", choices=("auto", *VERSIONS, "3.1"), default="auto")
    for cmd in (link_cmd, status_cmd):
        cmd.add_argument("--credentials", required=True, metavar="FILE")
    args = parser.parse_args(argv)
    try:
        if args.command != "probe":
            if os.path.basename(args.credentials) in ("", ".", ".."):
                raise Failure("Supply a credential filename.")
            args.credentials = Path(args.credentials)
        if args.command == "probe":
            result = probe(target(args.ip), args.port)
        elif args.command == "link":
            result = link(args.credentials)
        else:
            result = read_status(target(args.ip), args.credentials, args.version, args.compare)
    except Failure as exc:
        result = {"error": str(exc)}
    except (EOFError, KeyboardInterrupt):
        result = {"error": "Cancelled."}
    except FileNotFoundError:
        result = {"error": "Credential file or parent directory not found."}
    except PermissionError:
        result = {"error": "Credential path access denied."}
    except Exception:
        result = {"error": f"{args.command} failed. Check connectivity, file access and provider compatibility."}
    print(json.dumps(result, indent=2, sort_keys=True))
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
