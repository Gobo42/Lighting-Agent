# Lighting controller configuration

Install the bundled controller with [installation.md](installation.md). Build daily scripts with [scripts.md](scripts.md). The controller reads `/etc/lighting-agent/controller.json` by default; `--config PATH` selects another file, and `--check` validates local files without contacting MariaDB or devices. Config paths in `controller.json` may be absolute or relative to the directory containing that file. Parent traversal (`..`) and symlinked config files are refused.

## Main configuration

Start from `config/controller.example.json` or the copy created by the installer. Use your own addresses and credential paths in this example.

```json
{
  "database_credentials_file": "credentials/database.json",
  "web_auth_mode": "basic",
  "web_credentials_file": "credentials/web.json",
  "update_interval_seconds": 300,
  "web_listen": "127.0.0.1",
  "web_port": 8892,
  "log_level": "INFO",
  "devices": [
    {"id":"skylora-demo","name":"Demo skylight","adapter":"skylora","host":"192.0.2.10","mac":"02:00:00:00:00:10","credentials_file":"credentials/skylora.json","enabled":true},
    {"id":"hs103-lamp","name":"Lamp plug","adapter":"hs103","host":"192.0.2.11","mac":"02:00:00:00:00:11","credentials_file":"credentials/hs103.json","enabled":true},
    {"id":"p100-lamp","name":"Table lamp","adapter":"p100","host":"192.0.2.13","mac":"02:00:00:00:00:13","credentials_file":"credentials/tplink.json","enabled":false},
    {"id":"kp115-lamp","name":"Reading lamp","adapter":"kp115","host":"192.0.2.14","mac":"02:00:00:00:00:14","credentials_file":"credentials/tplink.json","enabled":false},
    {"id":"p135-dimmer","name":"Dimmer","adapter":"p135","host":"192.0.2.12","mac":"02:00:00:00:00:12","credentials_file":"credentials/tplink.json","enabled":false}
  ]
}
```

`192.0.2.x` addresses and `02:00:00:00:00:xx` MACs are documentation placeholders. Each device ID must be unique, start with a lowercase letter, and contain only lowercase letters, numbers, `_` or `-` (up to 64 characters). `host` must be an IP address. Optional `mac` is normalized to uppercase colon format, must be unique in the config, and is stored in MariaDB. Tapo/Kasa reads and writes verify it before any command; the Skylora's device ID and local key provide its protocol identity. `enabled` defaults to true. A disabled device still needs its credential file but is not polled or controlled.

The authenticated **Device management** screen at `/devices` displays each device's name, IP, MAC, enablement and last read error. It can update the name, IP and enablement, saving them atomically in `/var/lib/lighting-agent/device-overrides.json` and updating the running service. The overrides apply over `/etc/lighting-agent/controller.json` on restart; device IDs, adapters, MACs and credential paths remain in the protected main config. The MAC is read-only in the UI. Enabling a device or changing the IP of an enabled device requires a successful read at that address first; a Tapo/Kasa MAC mismatch is rejected. If polling fails, the screen shows an alert and the scripts page links to it. A connection failure can also mean an offline device or authentication problem, so compare the saved MAC to the DHCP lease before changing the IP. This release does not scan the routed subnet or change IPs automatically. DHCP reservations are recommended if available. The state directory must be service-owned, mode `0750`; the non-secret override file is mode `0640`. The systemd unit keeps `/etc/lighting-agent` read-only to the service.

For P135 devices, the same screen accepts a Matter manual setup code (11 or 21 digits) or an `MT:` QR payload. The code is stored only in `/var/lib/lighting-agent/credentials/matter-codes.json`, owned by `lightingagent` with mode `0600`; its parent directory is `0700`. The API reports only whether a code is saved, never the code itself. The Remove code button deletes it from the active credential file. Saving a setup code does **not** commission the device or change its current TP-Link connection. Matter access requires a separate Matter controller, commissioning into its fabric, and persistent operational credentials; this release does not implement those steps. A P135 controlled through the TP-Link adapter does not require a Matter code. TP-Link says a Tapo app code generated for an additional controller is valid for 15 minutes; save a fresh code shortly before commissioning rather than relying on an old saved value. Keep setup codes out of scripts, MariaDB, and MCP profiles.

| Key | Default / requirement |
| --- | --- |
| `database_credentials_file` | Required path to the protected MariaDB credentials JSON. |
| `web_auth_mode` | `basic` by default; `authentik_proxy` uses the same-host nginx and Authentik outpost. |
| `web_credentials_file` | Required only for `basic`. Omit it in `authentik_proxy` mode. |
| `update_interval_seconds` | 300; integer 10–3600. Scheduler sample interval. Queue execution is checked each second. |
| `web_listen` | Required IP address. Use loopback such as `127.0.0.1` or `::1` for `authentik_proxy`. Basic mode may also use an RFC 1918 IPv4 address with `web_allow_private_bind:true`. Public addresses and wildcard binds are rejected. |
| `web_allow_private_bind` | `false`; Boolean. Use only when a remote trusted reverse proxy needs access to the private address. |
| `web_port` | Required integer from 1 to 65535. Replace the example port with your chosen port and use the same port in nginx. |
| `log_level` | `INFO`. Logs go to systemd journal when run as the service. |
| `state_directory` | `/var/lib/lighting-agent`; existing absolute directory for the lock file. |
| `devices` | At least one device object. Choose `skylora`, `hs103`, `kp115`, `p100`, or `p135` as the adapter. |
| `devices[].mac` | Optional physical MAC address. Use it to identify a DHCP lease; Tapo/Kasa adapters also reject a different MAC at the configured IP. |

For Authentik on the LAN, nginx and the controller run on the same host. Set `"web_auth_mode":"authentik_proxy"`, `"web_listen":"127.0.0.1"`, and `"web_allow_private_bind":false`; remove `web_credentials_file`. The proxy checks every request with Authentik and inserts the validated `X-authentik-uid` header. The controller rejects missing or duplicate identity headers. See the [Authentik setup](authentik-sso.md) and [nginx example](../deploy/nginx/lighting-agent.example.conf). The app is served from `/` on its own hostname; it has no URL-prefix setting.

## Recovery plugs

Open **Device management** at `/devices`. On an HS103, P100 or KP115 with a recorded MAC and a dedicated IP, select **Recovery device**. Under **Powers**, choose the connected Skylora or choose **Other equipment** and enter a label such as **Demo equipment**. Click **Save device**. The setting persists in `device-overrides.json` and takes precedence over the main configuration. Clear the checkbox and save to return the plug to normal use.

Remove the plug from all scripts before reserving it. A reserved plug is excluded from script choices and manual controls. The worker rejects ordinary commands to it, including queued MCP requests. The connected light stays available to scripts.

Alternatively, add entries like these to the main `devices` array, replacing the example addresses and MACs with the ones printed on your plugs or verified by discovery.

```json
[
  {"id":"light-supply","name":"Light power","adapter":"hs103","host":"192.0.2.15","mac":"02:00:00:00:00:15","credentials_file":"credentials/hs103.json","recovery":{"target":"skylora-demo","automatic":false}},
  {"id":"equipment-supply","name":"Equipment power","adapter":"p100","host":"192.0.2.16","mac":"02:00:00:00:00:16","credentials_file":"credentials/tplink.json","recovery":{"equipment":"Demo equipment"}}
]
```

In **Equipment recovery**, check that the equipment is idle, choose **Restart** (5 seconds off) or **Hard reset** (60 seconds off) and confirm. Both buttons cycle power and preserve device settings. The controller checks that the plug is on, records a restoration request, switches it off and starts the timer only after reading back off. On expiry it restores power and verifies the result. Network and worker delays can extend the interval. Closing the page leaves the job running. The controller resumes pending restoration from `recovery-<MAC>.json` in the state directory after a service restart.

If the initial read fails or the supply is already off, the controller leaves it alone. If off cannot be verified, it attempts immediate restoration. After three unsuccessful restore attempts or a MAC mismatch during restoration, check the plug and use **Restore power only**. Requests cannot overlap on one plug and cycle starts must be at least 15 seconds apart.

For **Other equipment**, only plug power is checked. The controller cannot check for active jobs or verify that the equipment has finished booting. For a linked Skylora it waits up to two minutes for a response and rechecks that light's schedule. Automatic recovery is optional and defaults to off. When enabled for a linked light, three consecutive failed polls following a successful poll trigger a 5-second restart. Automatic recovery requires a fresh successful poll to rearm and waits at least 30 minutes after the last cycle.

## Protected credentials

The installer makes `/etc/lighting-agent/credentials` owned by `lightingagent` with mode `0700`. Each real credentials file must be owned by the service user and have mode `0600`. The service also checks that it is a regular file and not a symlink. Non-secret `/etc/lighting-agent/controller.json` is `0640`, and application-owned config/state/runtime directories are `0750` with service owner/group. Do not put real credentials in `config/` or in a distribution archive.

Copy the examples in `config/credentials/` to filenames without `.example` and replace placeholders privately:

| File | Fields |
| --- | --- |
| `database.json` | Absolute local MariaDB `socket`, `database` (normally `lightingagent`), `user` (normally `lightingagent`), and its `password`. |
| `web.json` | Required only in `basic` mode: `username` and a random `password` of at least 24 characters. The Authentik proxy mode does not read it. |
| `skylora.json` | Authorized Tuya `device_id` and `local_key` for that fixture. Keep a separate file per fixture. |
| `tplink.json` | TP-Link account `username` (normally the Tapo sign-in email) and `password` for devices that require them. An HS103 that does not require login can use a file containing `{}`. |

If two TP-Link devices use different accounts, give each a different credential file. The installer copies database, web and Skylora examples initially; create the TP-Link file separately. The MariaDB-MCP account uses its own password under MariaDB-MCP's protected credentials tree, never `database.json`.

## Capabilities and state

Skylora supports power, brightness 10–1000, color temperature 0–1000 in white mode, and HSV color in colour mode. Manual brightness follows the current white or colour mode. A script can select its target mode. HS103, KP115 and P100 support on/off control. The lighting service does not collect KP115 energy readings. P135 supports power and brightness 1–100 when its discovered Light module is present. The controller does not expose Skylora raw, sky, DIY or rhythm operations.

The controller stores device state, scripts, calculated solar days and command outcomes in MariaDB. `queued` means accepted work; `applied` requires readback; `unverified` means the write may have happened but verification failed. The web UI can queue manual commands and edit scripts. See [scripts.md](scripts.md) for all JSON fields, timing keywords and samples. The [installation guide](installation.md) covers MariaDB provisioning, service startup, and the nginx reverse proxy.
