# Daily lighting scripts

The controller stores scripts in MariaDB. In the authenticated web UI, select **New script**, name it, choose a timezone, and add **Clock block** and **Solar block** cards as needed. Each block sets one device at a local clock time or solar event, and can contain several actions such as power, brightness, and color temperature. Clock and solar blocks can be mixed in one script. Use **Add action at this time** to add another target to a block. Each action independently chooses **Step immediately** or **Fade from previous target**; power is always a step. Use **Today's timeline** to see all actions ordered by their calculated time before saving. Preview never queues a command.

Leave **Enable this script after saving** off while preparing and checking a script. Choose **Save script**, inspect the device state and calculated solar times, and enable it only after the device behavior is accepted. Repository examples are in `config/clock-script.example.json`, `config/solar-script.example.json`, and `config/p135-daylight.example.json`; they show the JSON format but are not imported by the block editor. The **View script JSON** panel shows the current block data for reference.

The editor saves the whole script. Select an existing script to edit it, or choose **New script** to create another. Unsaved changes prompt before switching scripts. Existing single-action rows at the same time and device appear together in one block. A script can have at most 1,000 actions across its blocks. Duplicate actions for the same device, anchor, time and offset are rejected. If the browser reports that a save response was lost, check the script list before retrying: the database save may have succeeded.

## Randomize a block

For a lamp that switches off once between midnight and 2 a.m., add a
**Clock block**, select the lamp, set **Local time** to **01:00**, and
choose **Power → Off**. Set **Randomize ±** to **1** and **Unit** to
**Hours**. **60 Minutes** gives the same window. Check **Today's timeline**
for the window and today's chosen time. Zero keeps the original timing.

The same block in a JSON script looks like this.

```json
{
  "device_id": "hs103-lamp",
  "at_second": 3600,
  "randomize_hours": 1,
  "actions": [{"action": "power", "kind": "independent", "value": false}]
}
```

Use either `randomize_hours` or `randomize_minutes`. The maximum shift
in each direction is 12 hours (720 minutes). Fractional hours such as 1.5
are accepted when they convert to whole minutes. The database stores minutes.
Omit both fields for fixed timing.

Each local date gets an independent pseudorandom pick at one-second resolution,
including both ends of the window. There is no repeating weekday schedule.
Two days can land close together by chance. All actions in a block share the
pick. The time stays the same across previews and restarts. Renaming the
script, changing the device or editing timing settings can change it.
The controller generates an installation-specific random seed on first
startup. Preserve `random-timing.json` in the configured state directory
when moving the service to keep the same picks. A solar offset applies first.
An event can move into the previous or next day. Avoid overlapping windows if
order matters. At the exact same instant, off wins over on within one script.

The scheduler checks the chosen time even between regular fade samples.
A single randomized step for a device and action fires once daily, so an
off-only script works without an on event. With multiple targets the scheduler
orders the chosen times and uses them as fade endpoints. Execution can lag
slightly while the controller handles other work.

## Import a JSON file or delete a script

Reserved [recovery plugs](configuration.md#recovery-plugs) are excluded from the editor and cannot be targeted by imported scripts. Schedule the light itself. To reserve a plug that already has keyframes, remove those keyframes from all scripts, including disabled ones.

Scripts live in MariaDB, not in a watched directory. The controller CLI imports one JSON object in the format below. It requires `"enabled": false`, refuses an `id` field, and never replaces a script with the same name. The file must be a regular non-symlink file, at most 64 KiB, owned by `lightingagent` or root, with no group write or access for others. On the deployment host, stage and import a local file:

```sh
sudo install -o lightingagent -g lightingagent -m 0640 ./my-script.json /var/lib/lighting-agent/my-script-import.json
sudo -u lightingagent /opt/lighting-agent/current/bin/lighting-controller/lighting-controller \
  --config /etc/lighting-agent/controller.json \
  --import-script /var/lib/lighting-agent/my-script-import.json
sudo rm /var/lib/lighting-agent/my-script-import.json
```

The CLI prints the new script ID on success. On failure it exits nonzero with an explanation, such as invalid JSON, an unknown device, an out-of-range value, or a duplicate name; the database transaction does not leave a partial script. The running service discovers the disabled script on its next scheduling cycle. Open the web editor to inspect its timeline, then enable it only after confirming device behavior.

To remove a script, select it in the web editor and choose **Delete script**. The confirmation names the script and warns that deletion is permanent. The service removes its keyframes and calculated solar days and expires its queued scheduled commands. It keeps command history; a command already running can finish. Deletion requires the same Authentik access as editing.

For solar blocks, enter a **full Plus Code** such as `849VCWC8+R9` or a **short Plus Code with a place** such as `CWC8+R9 Mountain View, California`, then choose **Resolve location**. Full codes decode on the server without network access. Short codes use Open-Meteo place lookup and require an unambiguous city and region. The resolved full code is stored as latitude and longitude in MariaDB. A clock-only script needs no location. Search the **Timezone** selector by city or region and select an IANA zone; a resolved short code may suggest a zone, but does not change it automatically. Check that the timezone matches the device location.

## Script fields

| Field | Meaning |
| --- | --- |
| `name` | Display name, 1–128 characters. |
| `timezone` | IANA timezone such as `Europe/London` or `America/Los_Angeles`. Clock times and solar dates use this zone. |
| `enabled` | Boolean; use `false` while preparing a script. |
| `mode` | Optional `"white"` or `"colour"` for every Skylora in this script. `white` supports brightness and color temperature; `colour` supports brightness and HSV. If omitted, the controller infers it from color actions, otherwise preserves the device's current mode. |
| `device_settings` | Optional object keyed by device ID. Each used brightness-capable device may set `{"brightness_scale":0.5}`; omitted devices use `1.0`. |
| `location` | Required for any solar anchor: `{"plus_code":"9C3XGW22+222"}` or numeric `latitude` and `longitude` in degrees. The API accepts full codes; resolve short codes in the web UI first. Use the location of the lights. |
| `twilight` | Optional: `civil` (default), `nautical`, or `astronomical`. Affects dawn and dusk. |
| `keyframes` | Array of event objects described below. |

Every keyframe needs `device_id` and an `actions` array. Each action needs `action`, `kind`, and `value`. Older single-action keyframes with top-level `kind`, `action`, and `value` remain valid. `device_id` must match a configured device. A keyframe selects its time with either a clock time or a solar keyword:

For different room brightnesses in one script, set scales at the script's top level:

```json
"device_settings": {
  "skylora-demo": {"brightness_scale": 0.5},
  "skylora-hall": {"brightness_scale": 0.8}
}
```

The scale is a finite number from 0.01 to 10.0. The scheduler first calculates each device's timeline value, then multiplies brightness by its scale, rounds to the nearest integer, and clamps to that device's supported brightness range. This applies to `brightness` and the `brightness` component of `color_hsv`. It does not scale power, hue, saturation, or color temperature. Saved keyframe values stay unchanged, so editing the scale changes the effective output without rewriting every block. The web editor shows a scale input for each brightness-capable device used in the script and displays scaled keyframe targets in the preview. Manual commands are unaffected. A device may appear in only one `device_settings` entry; devices with no entry use `1.0`.

```json
{
  "device_id": "skylora-demo",
  "anchor": "clock",
  "at_second": 21600,
  "actions": [
    {"action": "power", "kind": "independent", "value": true},
    {"action": "brightness", "kind": "dependent", "value": 700},
    {"action": "color_temperature", "kind": "dependent", "value": 650}
  ]
}
```

The example is a target at 06:00 local time. Dependent brightness and temperature use their preceding targets for the same device and action. Add earlier targets to define the starting values of those fades.

| Time form | Fields | Meaning |
| --- | --- | --- |
| Clock | `"anchor":"clock", "at_second":64800` | 18:00 local time. `anchor` can be omitted; `at_second` is required and ranges from 0 to 86399. `offset_seconds` must be omitted or zero. |
| Solar | `"anchor":"dawn"` | Uses today's calculated event for the script location and timezone. Do not supply `at_second`. |
| Shifted solar | `"anchor":"sunset", "offset_seconds":-900` | Fifteen minutes before sunset. Offset is an integer from -7200 to 7200 seconds. |

Solar `anchor` keywords are `dawn`, `sunrise`, `noon`, `sunset`, and `dusk`. `noon` means **solar noon**, not 12:00 on the wall clock. `twilight` chooses the sun's depression for dawn and dusk: civil 6°, nautical 12°, astronomical 18°. It does not change sunrise, noon, or sunset. Solar times are calculated locally; no weather service is contacted. The web UI's **Solar times** table shows calculated values. A missing event, such as polar dawn on some dates, is marked unavailable and the affected schedule is skipped. Clock times at a daylight-saving transition can be ambiguous or nonexistent; avoid scheduling them at that hour until this is resolved.

## Event keywords and values

`kind` is one of:

- `independent`: an immediate step when the keyframe becomes effective. Use this for on/off, and for the starting brightness or color of a fade.
- `dependent`: a target reached gradually from the previous effective keyframe **for the same device and action**. The controller interpolates values at each global update interval. It does not use a device-native fade. Power cannot be dependent.

Power and color are separate tracks. Turning a device off does not reset or step its brightness or color curve. The scheduler continues calculating those targets while power is off, but does not queue setting writes. When the script turns power on, it queues power first and then the brightness and color targets effective at that moment, even if those targets have not changed since the previous sample. Before executing each scheduled setting, the controller reads the device and skips the write if power is still off or cannot be confirmed on. A skipped command is marked `failed` with `device_off` or `power_unconfirmed`; check **Recent commands** if a power-on did not apply. This also applies when one script controls power and another supplies settings for the same device. If more than one enabled script controls power for that device, setting writes are suppressed because the intended power state is ambiguous. Manual commands are separate from this scheduled gating.

| `action` | `value` | Supported adapters |
| --- | --- | --- |
| `power` | `true` or `false` | Skylora, HS103, KP115, P100, P135. Independent only. |
| `brightness` | Integer 10–1000 for Skylora; 1–100 for P135 | Skylora in white or colour mode; P135 when its Light module is available. |
| `color_temperature` | Integer 0–1000 | Skylora in white mode only. |
| `color_hsv` | Object with integer `hue` 0–360, `saturation` 0–1000, `brightness` 10–1000 | Skylora in colour mode only. Components interpolate separately. |

HS103, KP115 and P100 accept power only. Use the clock example below with your plug's device ID. The editor checks action values before saving. The controller rejects unsupported actions.

For scheduled Skylora setting writes, the script's mode is applied first when the fixture is in another known mode. A white-mode script switches to `white` before writing temperature or brightness; a colour-mode script switches to `colour` before writing HSV or brightness. The controller verifies both the target mode and the value in readback. Power-off suppresses setting writes, so it also defers a mode switch until settings resume. A script cannot mix white temperature and colour HSV actions. When two enabled scripts target the same Skylora with different modes, saving the second enabled script is rejected with the conflicting script's name. The scheduler independently suppresses setting writes if conflicting modes appear through out-of-band database changes. A script with several Skyloras uses the same mode for all of them; use separate scripts if they require different modes. Manual commands without a script mode keep the fixture's current mode and report a pre-write rejection if the requested action needs another mode.

The scheduler samples every `update_interval_seconds` (300 seconds by default). A due event is applied at the next sample, so a 15-minute solar offset is not exact to the second. The executor checks accepted commands every second. On startup, the scheduler queues the current effective values allowed by the power state once. Later it queues changed values. A manual command can be superseded by the next scheduled change. If two enabled scripts demand the same device and action in a sample, the controller skips that conflicting change and logs it. Review **Recent commands**: `queued` is pending; `applied` requires matching readback; `unverified` means the write may have happened but could not be confirmed. Do not assume `queued` means a light changed.

## Example: fixed-time plug

`config/clock-script.example.json` turns an HS103 on at 18:00 and off at 23:00 in the example timezone. Change `timezone` and `device_id`, save disabled, then enable. The `at_second` values are seconds since local midnight: `18 * 3600 = 64800`, `23 * 3600 = 82800`.

## Example: daylight simulation

`config/solar-script.example.json` powers a Skylora on and starts at a warm, dim HSV target at civil dawn. Dependent targets move toward a brighter noon and a warm dusk, then power off at dusk. `config/p135-daylight.example.json` does the same with the P135's 1–100 brightness range. Replace the example location with the location of the devices. The actual color appearance and device support require a live test before unattended use. To create these with the UI, add a block for each keyframe and use the solar event selector; add clock blocks to the same timeline if needed.

For a simple relative event, add a keyframe like this to a script with `location`:

```json
{"device_id":"hs103-lamp","anchor":"sunset","offset_seconds":-900,"kind":"independent","action":"power","value":true}
```

Add a second independent `power:false` keyframe for when the plug should turn off.
