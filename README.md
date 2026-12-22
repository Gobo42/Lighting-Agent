# Lighting Agent

Lighting Agent has a standalone read-only Skylora diagnostic and a separately
packaged controller. The controller stores daily keyframes and command results
in MariaDB, serves an authenticated web UI, and supports a MariaDB-MCP profile with
separate `lighting:read` and `lighting:write` scopes. The controller and MCP
profile use a local MariaDB socket. Review
device behavior and command outcomes before enabling unattended scripts.
Scripts can anchor events to local clock time or calculated dawn, sunrise,
solar noon, sunset and dusk for a configured location. Dependent targets
interpolate brightness or HSV color at the global update interval.
Each clock or solar block can also [vary its time daily](docs/scripts.md#randomize-a-block)
by a chosen number of minutes or hours. Existing databases need the
[randomization upgrade](docs/installation.md#upgrade-for-randomized-events).
The web editor uses graphical blocks for clock and solar events on one preview
timeline, accepts full or place-qualified short Plus Codes, and offers a
searchable timezone selector.
Each script may set a brightness scale per device; omitted devices use 1.0.
The scheduler scales brightness after interpolation and clamps it to the
device's supported range.
Each block can set several actions. A per-script Skylora mode selects white
temperature or colour HSV behavior, and conflicting modes on one fixture are
rejected. Scheduled power-off periods suppress
brightness and color writes while their target curves continue; power-on
resumes at the current targets.

The controller supports Lumary Skylora, Kasa HS103 and KP115 plugs, and Tapo
P100 and P135 plugs. The HS103, KP115 and P100 offer on/off control. The P135
also supports dimming. Check command results before enabling scripts.
The Device management screen records MAC addresses, reports failed reads, and
lets an authenticated user update a device's IP and enablement. It requires a
successful identity-checked read before activating a device at a new address.
For P135 devices it can save or remove a protected Matter setup code. Matter
commissioning and control are pending; saving a code does not activate a device.

Use **Device management → Recovery device** to reserve a dedicated on/off
plug. Under **Equipment recovery**, confirm a 5-second restart or a 60-second
hard reset. See [recovery plugs](docs/configuration.md#recovery-plugs) for
setup, power verification and restoration.

Start with the [installation guide](docs/installation.md), then use the
[configuration reference](docs/configuration.md) and [script guide](docs/scripts.md).
The script guide covers the disabled JSON CLI importer and deletion in the web editor.
The web UI can use [Authentik sign-in](docs/authentik-sso.md) through a
same-host nginx forward-auth proxy.
The distribution includes disabled [Skylora daylight](config/solar-script.example.json),
[P135 daylight](config/p135-daylight.example.json), and
[HS103 fixed-time](config/clock-script.example.json) scripts plus an
[nginx reverse-proxy example](deploy/nginx/lighting-agent.example.conf).

## Standalone diagnostic

Use the standalone Linux x86_64 utility to check a Lumary Skylora for Tuya LAN
support. It sends no lighting commands. It does not install a service, enumerate
the LAN, or require a Home Assistant installation.

## Run the diagnostic

With the archive and its checksum together, substitute the actual filename below.
Use a private terminal and a directory you own. Run as your normal account.

```sh
archive=lighting-agent-v0.1-linux-x86_64.tar.gz
sha256sum -c "$archive.sha256" &&
  mkdir -m 0750 lighting-test &&
  tar -xzf "$archive" -C lighting-test &&
  cd lighting-test/lighting-agent
./bin/lighting-diagnostic/lighting-diagnostic --help
```

Use `lighting-diagnostic --version` or `lighting-controller --version` to
identify the installed build. The diagnostic's `status --version` option
selects the Tuya protocol.

Keep the entire bin directory together. Replace the example address and
required `--port` with the light's private IPv4 address and TCP port (1–65535).
The host must have a network route to the light.

```sh
./bin/lighting-diagnostic/lighting-diagnostic probe 10.0.0.50 --port 6668
```

An open TCP port confirms reachability only. No application data is sent.

### Get credentials once

If you already have the authorized local key, skip the QR flow. Create a
credentials directory with mode 0700. Use the example as a template for a new
credentials/skylora.json owned by you with mode 0600. Edit it privately. The
local key is 16 characters. The app's User Code and device sharing link serve
different purposes and cannot replace that key.

Otherwise, try the optional online Tuya device-sharing flow.

```sh
./bin/lighting-diagnostic/lighting-diagnostic link --credentials credentials/skylora.json
```

Enter the light's Virtual ID, then the account User Code at the hidden prompts.
This uses the [Tuya sharing SDK](https://github.com/tuya/tuya-device-sharing-sdk)
and the [Home Assistant public QR client](https://github.com/home-assistant/core/blob/dev/homeassistant/components/tuya/const.py).
The account grant may cover other devices and allow control. Only proceed if
you accept the permissions shown. Use the Lumary app scanner, review the grant,
approve on the phone, and press Enter in the terminal. Cancel with Ctrl-C.
Keep the QR code, terminal scrollback, and credentials private.

The [Home Assistant Tuya documentation](https://www.home-assistant.io/integrations/tuya/)
covers Tuya Smart and Smart Life. Lumary compatibility is unconfirmed. If the
app rejects the QR or the provider withholds the key, stop and keep the light
paired. The diagnostic requests details for one Virtual ID, saves only that
ID and its key, and reports recognized lighting functions and data point
mappings when available. A mapping is a hint about a function, not proof
of local write support. Cloud tokens stay in memory. Closing the program
does not revoke a provider-side grant. Review linked services in the app.

Use a new filename for each link attempt that follows a successful save. The
immediate credential directory is created as 0700 if missing. Existing 0700
or 0750 directories that you own are accepted. Symlinks, parent traversal and
overwriting files are refused. Keep credentials outside release directories
for repeated use and back them up securely.

### Read local state

Close the device panel in the mobile app first. These commands only contact
the supplied LAN address using [TinyTuya](https://github.com/jasonacox/tinytuya).

```sh
./bin/lighting-diagnostic/lighting-diagnostic status 10.0.0.50 --credentials credentials/skylora.json
./bin/lighting-diagnostic/lighting-diagnostic status 10.0.0.50 --credentials credentials/skylora.json --compare
```

Automatic mode tries 3.5, 3.4 and 3.3 in order with the same credentials.
Use `--version 3.4` to select one protocol. Legacy 3.1 is explicit only.
Firmware version numbers are separate from LAN protocol versions.

Comparison takes a first reading, pauses while you manually change one setting
such as brightness in the app, and reads again after you close the panel and
press Enter. The changed list includes added and removed data points. Repeat
one setting at a time. Other device activity may also change readings.

Standard output is a JSON report. Only data point numbers, booleans, small
integers and type labels are shown for local state. The report omits raw
provider replies and credentials. Review readings before sharing. An error
returns exit status 1 and invalid command syntax returns 2.

## Keeping local settings private

Keep real credentials in a protected directory outside the checkout or in
the ignored `credentials/` directory. Copy the examples before editing.
The example files, MCP profile and connection template are public. Keep
device addresses, MACs, precise locations and site-specific proxy settings
in local copies. Review `git status --short` before staging files.

## Build from source

On a compatible Linux x86_64 host with Python 3.13, its shared library, and uv,
run the following in the project root. A writable /build mount is required.

```sh
TMPDIR=/build/tmp python3 -B deploy/package.py
```

This installs pinned dependencies into a fresh environment under
/build/lighting-agent, runs the tests and prints the local executable path.
The archive and SHA-256 sidecar are written to `dist/`. Build on a system with
a glibc version compatible with the intended runtime.

The root `VERSION` file sets the version for both executables and the archive.
Regular builds append a UTC timestamp. To produce a numbered release such as
`lighting-agent-v0.1-linux-x86_64.tar.gz`, run
`TMPDIR=/build/tmp python3 -B deploy/package.py --release`. The packager
refuses to replace an existing archive or checksum.

## License

Lighting Agent is licensed under the [MIT License](LICENSE).
