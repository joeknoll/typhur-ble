# Typhur BLE for Home Assistant

A custom [Home Assistant](https://www.home-assistant.io/) integration that
connects to Typhur wireless meat thermometers over Bluetooth and shows
live probe temperatures, ambient temperatures, cook state and battery levels
in Home Assistant.

- **Local only.** It talks to the base station directly over Bluetooth LE, with no Typhur account or cloud.
- **Automatic discovery.** Home Assistant finds the base station when it is switched on and in range.
- **Push updates.** Readings arrive as soon as the base station sends them.
- **No extra Python packages.** Nothing is installed when the integration loads.

> [!NOTE]
> This is an unofficial, community project. It is not affiliated with or
> endorsed by Typhur. The protocol was worked out from Bluetooth packet captures.

## Supported models

| Model | Name | Probes |
|---|---|---|
| WT01 | Typhur Sync One | 1 |
| WT03 | Typhur Sync Dual | 2 |
| WT04 | Typhur Sync Gold Quad | 4 |
| WT05 | Typhur Sync Gold Dual | 2 |
| WT08 | Typhur Sync Quad | 4 |
| WT10 | Typhur Sync Gold Lite | 1 |

The probes don't connect to Home Assistant themselves; the base station
relays their readings. Typhur's air fryers and ovens only use Bluetooth for setting the Wi-Fi and are not supported by this integration.

## Requirements

- Home Assistant **2025.1** or newer.
- A Bluetooth adapter that Home Assistant can use, **or** an
  [ESPHome Bluetooth proxy](https://esphome.io/components/bluetooth_proxy.html)
  with `active: true`. The integration keeps a connection open, so the adapter
  or proxy needs a free connection slot.
- The base station must be within Bluetooth range of that adapter or proxy.

## Installation

### Option 1: Marketplace (recommended)

In Home Assistant **2026.11** or newer, Marketplace replaces HACS.

[![Open your Home Assistant instance and open a repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=joeknoll&repository=typhur-ble&category=integration)

Click the button above, or add it by hand:

1. In Home Assistant, open **Marketplace**.
2. Click **Add from link** in the upper-right corner.
3. Paste `https://github.com/joeknoll/typhur-ble` and add it.
4. Open **Typhur** and click **Download**.
5. Restart Home Assistant.

### Option 2: HACS (older Home Assistant versions)

1. In Home Assistant, open **HACS**.
2. Open the menu (⋮) in the top-right corner and choose **Custom repositories**.
3. Add `https://github.com/joeknoll/typhur-ble` with the type **Integration**.
4. Search for **Typhur**, open it, and click **Download**.
5. Restart Home Assistant.

Marketplace and HACS both install the latest
[release](https://github.com/joeknoll/typhur-ble/releases) and show its
version number.

### Option 3: Manual

1. Download this repository.
2. Copy the `custom_components/typhur_ble` folder into your Home Assistant
   `config/custom_components/` folder. Create `custom_components` first if
   it doesn't exist.
3. Restart Home Assistant.

## Setup

1. **Close the Typhur app on your phone**, or turn off Bluetooth on the
   phone. The base station accepts one Bluetooth connection at a time, so
   the integration can't connect while the app is connected.
2. Switch the base station on.
3. In Home Assistant, go to **Settings → Devices & services**. The base
   station should appear under **Discovered**. Click **Add** to set it up.
4. If it doesn't appear, click **Add integration**, search for
   **Typhur**, and pick your base station from the list.
5. Stand by the base station and pair it (below).

### Pairing

A base station that hasn't been set up in the Typhur app (for example a new
one) has to be paired. Setup does this while the dialog is open:

1. Home Assistant connects and asks the base station to pair. The dialog
   says **Connecting…** while it waits.
2. The base station's **Bluetooth symbol starts blinking quickly**. Some
   models also show a pairing prompt on screen.
3. **Tap OK on the base station within about 30 seconds.** The dialog then
   finishes on its own.

If you miss it, the dialog offers **Try again**. You can also choose **Add it
without pairing** and pair later. After pairing, Home Assistant connects
without asking.

If the base station is later reset or paired with something else, Home
Assistant stops connecting and shows a **Reconfigure** prompt for it under
**Settings → Devices & services**. Open it to pair again the same way.

You don't need a Typhur account. If the base station has already been set up
in the Typhur app, it tells the integration which account it belongs to, and
the integration uses that instead of pairing. Nothing is sent to Typhur.

If the base station still isn't found, see [Troubleshooting](#troubleshooting).

## What you get

Entities for the base station:

| Entity | Type | Description |
|---|---|---|
| Battery | Sensor | Base station battery, 0–100 %. |
| Status | Sensor | Online, cooking, error, updating firmware or pairing a probe. |
| Charging | Binary sensor | On while the base station is charging. |
| Connected | Binary sensor | Whether Home Assistant is connected to the base station. |
| Battery status | Sensor | Normal, charging or charged. Diagnostic. |

Entities for each probe (Probe 1–4; on the Sync Dual, the dark probe is
Probe 1 and the bright probe is Probe 2):

| Entity | Type | Description |
|---|---|---|
| Probe *n* temperature | Sensor | Internal (food) temperature. |
| Probe *n* ambient temperature | Sensor | Temperature around the probe's handle end (the grill or oven). |
| Probe *n* target temperature | Sensor | Target set in the app or on the base. *Unknown* when no cook is set up. |
| Probe *n* battery | Sensor | Probe battery, 0–100 %. |
| Probe *n* state | Sensor | Standby, charging, charged, cooking, ready, remove from heat, resting, overheated, error, lost and more. |
| Probe *n* cook time | Sensor | Time since the cook started. |
| Probe *n* time remaining | Sensor | Estimated time until the target is reached. |
| Probe *n* problem | Binary sensor | On when the probe reports a failed sensor, overheating or an error. Its attributes list the failed sensors. |
| Reconnect probe *n* | Button | Tells the base station to search for the probe and reconnect to it. Useful when a probe is stuck at *Disconnected* or *Lost*. Confirmed on a WT10 (Sync Gold Lite) base with firmware 24: after a press, the probe shows *Searching* and then returns to its real state ("cooking", "charged", etc). Other models use the same command in Typhur's app but haven't been tested with this button yet. |

Temperatures are reported in °F with two decimals, and Home Assistant
converts them to the units your system uses. Temperature entities show
*unknown* while a probe is lost.

Some entities are **disabled by default**. You can turn them on from the
device page if you want them:

- **Probe *n* sensor 1–5.** The five individual temperature sensors along
  each probe. The probe temperature is normally the lowest of these.
- **Wi-Fi signal**, **Wi-Fi configured** and **Connection**: the base
  station's Wi-Fi state.

## Options

Open the integration's **Configure** dialog to choose the **base display
unit**. The base station sets its own screen to this unit each time Home
Assistant connects, the same way it does when the Typhur app connects. It
defaults to the temperature unit of your Home Assistant system. The readings
in Home Assistant follow your Home Assistant units either way.

The base's length and weight units are set at the same time: Fahrenheit
sets inches and ounces, and Celsius sets centimeters and grams.

## Troubleshooting

### The base station isn't discovered

- Make sure the Typhur app is closed (or the phone's Bluetooth is off) and the base station is switched on.
- Check that your Bluetooth adapter or proxy is working and has a free
  connection slot.
- The integration looks for devices whose Bluetooth name starts with
  `Typhur`, or starts with `TM-` and advertises the service
  `0000ffff-0000-1000-8000-00805f9b34fb`. To see what your base station
  actually advertises, go to **Settings → Connectivity → Bluetooth** and
  click the **advertisements** link to open the advertisement monitor. If
  your base station doesn't match, please open an issue with what you see there.

### It connects but shows no readings

- The integration asks for a status report when it connects and then once a
  minute if the base station hasn't sent one. Look in the debug log for
  `received {... status:report ...}`.
- Check that the base station has been paired: look for `paired with Home
  Assistant` in the log. If you see `the base needs to be paired`, open the
  **Reconfigure** prompt under **Settings → Devices & services** and pair it.
- Look for `the base refused to pair` in the log. Please open an issue with
  your diagnostics file if you see it.

### The phone app can't connect any more

The base station accepts one Bluetooth connection, and Home Assistant holds it
while the base station is in range. To use the app, disable the integration
entry (**Settings → Devices & services → Typhur → ⋮ → Disable**), or
turn off the Bluetooth adapter or proxy near the base station.

### Turn on debug logging

Add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.typhur_ble: debug
```

Every message to and from the base station is then written to the log as JSON.

### Download diagnostics

On the base station's device page, open the menu (⋮) and choose **Download
diagnostics**. The file contains the most recent status report, the last
reply to a command and the decoded Bluetooth advertisement, with account IDs
and serial numbers removed. Attaching it to an issue is very helpful.

## Contributing

Bug reports, diagnostics from other models, and pull requests are welcome.

### Running the tests

The protocol and zstd modules don't depend on Home Assistant, so the tests
run with plain `pytest` on Python 3.12 or newer:

```sh
pip install pytest
python -m pytest tests/
```

The tests that compare against the reference zstd encoder run only when the
`zstd` command-line tool is installed.

### Releasing (maintainers)

1. Set `version` in `custom_components/typhur_ble/manifest.json` to the
   new version (for example `0.2.0`) and commit it.
2. Create a GitHub release with the matching tag (`v0.2.0`). A tag alone is
   not enough: Marketplace and HACS read the latest published release.

The release workflow fails if the tag and the manifest version differ.
Otherwise it attaches `typhur_ble.zip` to the release, which Marketplace
and HACS install.

## How it works

The base station is built on an Espressif chip and speaks Espressif's
BluFi protocol with encryption turned off. The integration:

1. Connects to the base station and subscribes to notifications on
   characteristic `0xFF02`.
2. Sends `BT:apply:trust`, the session start the Typhur app sends. A new
   base station is paired first (`mode: "pair"`, only from the setup or
   reconfigure dialog): it asks you to tap OK, and afterwards accepts direct
   sessions (`mode: "direct"`) from Home Assistant.
   If the base station was set up in the Typhur app, it names that account
   when refusing a direct session, and the integration uses that ID instead.
3. Sends `device:status:request`. The base station replies with
   `<model>:status:report` messages holding the probe readings, and pushes more on
   its own.

Each message is JSON, zstd-compressed and wrapped with two CRC-16 checksums.
The integration decompresses with Python's built-in `compression.zstd` when
it's available, then the `zstandard` package if installed, and otherwise
with a small zstd decoder bundled in the integration.

## Credits

[ha-typhur-sync-gold-ble](https://github.com/miguelcaravantes/ha-typhur-sync-gold-ble)
by miguelcaravantes tested the protocol on WT01, WT03, WT04, WT05 and WT10
bases. This integration relies on what it found: the advertised names, that
the trust reply names the owning account, and that bases shorten the command
IDs they echo back.

## License

Released under the [MIT License](LICENSE).
