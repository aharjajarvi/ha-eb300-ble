# Ebeco EB-Therm 300 (BLE) — Home Assistant integration

[![Validate](https://github.com/aharjajarvi/ha-eb300-ble/actions/workflows/validate.yml/badge.svg)](https://github.com/aharjajarvi/ha-eb300-ble/actions/workflows/validate.yml)
[![Tests](https://github.com/aharjajarvi/ha-eb300-ble/actions/workflows/tests.yml/badge.svg)](https://github.com/aharjajarvi/ha-eb300-ble/actions/workflows/tests.yml)
[![Marketplace](https://img.shields.io/badge/Marketplace-Default-41BDF5.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=aharjajarvi&repository=ha-eb300-ble&category=integration)

> [!NOTE]
> **Built with AI assistance.** Written largely by an AI coding assistant
> (Claude), directed and reviewed by one human maintainer. Every feature was
> tested on a real EB-Therm 300 and there are 463 automated tests, but it has
> only been validated in one house, on two devices (firmware 1.2, 1.3 and 1.7), and
> no third party has reviewed the code. It controls your heating: read the
> known gaps in [`docs/HARDWARE_NOTES.md`](docs/HARDWARE_NOTES.md) before
> pointing automations at it.

Local Bluetooth control of the **Ebeco EB-Therm 300** underfloor heating
thermostat, over Ebeco's own Open Local API. No cloud and no account: Home
Assistant talks straight to the thermostat over an encrypted BLE session
(`iot_class: local_polling`).

---

## Before you install: you need a PSK

The Open API channel is encrypted with a 32-byte pre-shared key. You enable it
yourself in the Ebeco Connect app, and Ebeco emails you the key:

> **Ebeco Connect → your device → Settings → Functions → Enable local API**
>
> The key arrives by email, at the address on your Ebeco account.

Two things worth knowing:

- **The key is per device.** Two thermostats mean enabling local API twice and
  getting two different keys.
- **Nothing works without it.** With local API disabled, the handshake fails
  immediately — the thermostat answers with an error instead of a session, and
  setup stops at the PSK step. Retrying, re-pairing or moving the device closer
  will not help.

You can confirm a device is enabled before installing anything. The EB300's BLE
advertisement carries an encryption-flags byte, and **bit 5 set means the Open
API key is provisioned**. `tools/scan.py` in this repo decodes and prints
exactly that, and needs no key of its own. (The Marketplace installs only the integration;
clone the repository to run the tools — see
[docs/DEVELOPMENT.md](docs/DEVELOPMENT.md).)

Paste the key into Home Assistant exactly as it arrives — **base64**, 44
characters for 32 bytes. The config flow validates it with a real handshake
against the thermostat before creating the entry, so a wrong or mistyped key
fails during setup rather than silently later.

### Other requirements

| | |
|---|---|
| Home Assistant | **2026.11.0** or newer |
| Radio | A Bluetooth adapter on the HA host, **or** an ESPHome Bluetooth proxy in range. Proxies are tested and work. |
| Hardware | Ebeco EB-Therm 300. Developed against firmware 1.2, batch 2603; in daily use on firmware 1.3, batch 2606; both now run firmware 1.7. |

---

## Install

### Marketplace (recommended)

[![Open your Home Assistant instance and open this repository in the Marketplace.](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=aharjajarvi&repository=ha-eb300-ble&category=integration)

1. Click the button above, or go to **Settings → Marketplace** and search for
   **Ebeco EB-Therm 300 (BLE)**.
2. Download it, then restart Home Assistant.

The Marketplace is what HACS became when it was built into Home Assistant in
2026.11, so there is no separate HACS install needed.

### Manual

Copy `custom_components/eb300_ble/` into your Home Assistant `config/custom_components/`
directory and restart.

### Set it up

The thermostat is **discovered automatically** over Bluetooth — you should get
a notification offering to configure it. If not, go to
**Settings → Devices & Services → Add Integration → Ebeco EB-Therm 300** and
pick it from the list of thermostats Home Assistant's Bluetooth can see. If
the list would be empty, setup stops with "No unconfigured EB-Therm 300 is
visible" — see [Troubleshooting](#troubleshooting).

Then paste the base64 PSK. That's the whole setup.

---

## Entities

One device. A `climate` entity for control, plus twenty sensor, switch and
settings entities — and two optional derived sensors, power and energy.

### Control

| Entity | Platform | Notes |
|---|---|---|
| Thermostat | `climate` | Target temperature (5–35 °C, 0.5 °C steps), heat/off, and a preset for the active program (`manual` / `home`). |
| Key lock | `switch` | Locks the physical buttons on the unit. |
| Language | `select` | Display language. |
| Screensaver | `select` | See [the note below](#screensaver-has-fewer-real-modes-than-the-protocol) — on the tested firmware only `off` differs visually. |
| Room sensor calibration | `number` | −5.0 … +5.0 °C offset. |
| Floor sensor calibration | `number` | −5.0 … +5.0 °C offset. |
| Sync clock | `button` | Pushes Home Assistant's time to the thermostat. Every poll also does this, as Ebeco's app does on each connection; the button is for doing it right now. |

### Readings

| Entity | Platform | Notes |
|---|---|---|
| Floor temperature | `sensor` | `unknown` when the thermostat cannot read that sensor — see [No floor sensor](#no-floor-sensor-installed-the-floor-reading-goes-unknown). |
| Room temperature | `sensor` | `unknown` on a room-sensor fault, same rule. |
| Target temperature | `sensor` | The setpoint currently in force. |
| Program | `sensor` | `manual` or `home`. |
| Heating time | `sensor` | Cumulative relay-on hours, read from the device. |
| Energy | `sensor` | **Only created if you set a heating element wattage.** Derived from the device's relay-on minute counter × wattage — the thermostat has no energy metering of its own. |
| Power | `sensor` | **Only created if you set a heating element wattage.** The wattage while the relay is closed, 0 W while it is open. [Simulated](#power-and-energy-are-simulated), not measured. |
| Heating | `binary_sensor` | Relay state. |
| Powered on | `binary_sensor` | Whether the thermostat itself is switched on — not to be confused with the `Power` sensor above. |
| Problem | `binary_sensor` | Any active error flag. |
| Relay temperature | `sensor` | Diagnostic. |
| Time to target | `sensor` | Diagnostic. |
| Signal strength | `sensor` | Diagnostic, disabled by default. |
| Limited by limiting sensor | `binary_sensor` | Diagnostic. |
| Room / floor sensor fault | `binary_sensor` | Diagnostic. |

### If the key changes

Ebeco issues a **new** key every time local API is re-enabled in the Connect
app, which makes the one Home Assistant stored dead. Do not delete the device
to fix that — deleting the entry throws away renamed entities, area
assignments and every other setting Home Assistant keys to it.

**Settings → Devices & Services → Ebeco EB-Therm 300 → ⋮ → Reconfigure**, and
paste the new key. It is validated with a live handshake first, then swapped in
place: entity IDs, history and settings are all kept.

You will usually be asked before you get there. Once the thermostat starts
refusing the stored key, the integration raises a **"Reconfigure"** prompt on
its own rather than retrying a key the device will never accept.

### Options

**Settings → Devices & Services → Ebeco EB-Therm 300 → Configure**

| Option | Default | Notes |
|---|---|---|
| Poll interval | 300 s | 60–1800 s. Each poll is a full BLE connect; see [Bluetooth budget](#bluetooth-budget) before lowering it. |
| Heating element wattage | 0 (off) | Enables the derived `Power` and `Energy` sensors. Both are created together, or not at all. Changing it later makes `Energy` jump once — see [below](#changing-the-wattage-later). |
| Use room sensor for climate | off | By default the `climate` entity reports the **floor** sensor as current temperature. Turn this on if no floor sensor is wired. |

---

## Schedule (the Home program)

The thermostat's weekly schedule — 7 days × up to 4 events each — is exposed as
two services rather than as entities.

### `eb300_ble.get_home_program`

Returns the current schedule. Its output can be pasted straight back into
`set_home_program`.

```yaml
action: eb300_ble.get_home_program
target:
  entity_id: climate.hallway
```

### `eb300_ble.set_home_program`

Two ways in, both optional and combinable:

- **`days` + `events`** — apply one event list to several weekdays at once.
  This is what most real edits look like.
- **per-weekday fields** (`monday`, `tuesday`, …) — for days that differ.

A day may not be named both ways in one call; the service rejects that.

```yaml
action: eb300_ble.set_home_program
target:
  entity_id: climate.hallway
data:
  days: [monday, tuesday, wednesday, thursday, friday]
  events:
    - { time: "06:00", temperature: 22.0 }
    - { time: "08:00", temperature: 17.0 }
    - { time: "15:30", temperature: 22.0 }
    - { time: "22:00", temperature: 17.0 }
  saturday:
    - { time: "08:00", temperature: 22.0 }
    - { time: "23:00", temperature: 17.0 }
```

Two rules the device enforces, and so does this integration:

- **Events must be in chronological order within a day** — including events
  that are switched off.
- **A slot is disabled with `active: false`, never by blanking its time.** The
  device always stores 4 slots per day; an inactive one still needs a valid,
  in-order time. It keeps its time and temperature and simply stops firing.

```yaml
  monday:
    - { time: "06:00", temperature: 22.0 }
    - { time: "22:00", temperature: 17.0 }
    - { time: "23:00", temperature: 17.0, active: false }
    - { time: "23:30", temperature: 17.0, active: false }
```

`active` defaults to `true` when omitted.

The schedule day runs from **02:00 to 01:59**, so an event at 01:00 counts as
coming after one at 23:00.

If you give a day fewer than four events, the device's remaining slots are kept
but switched off, and any of their times that would now be out of order is
moved up to your last event's time. Events you give out of order are refused
before anything is sent, with a message naming the day and the two events.

Setting the schedule does **not** switch the thermostat into the Home program —
change the `climate` entity's preset to `home` for that.

---

## Automation example

```yaml
alias: Drop the floor overnight
triggers:
  - trigger: time
    at: "23:00:00"
actions:
  - action: climate.set_temperature
    target:
      entity_id: climate.hallway
    data:
      temperature: 17
```

---

## Things worth knowing

### Bluetooth budget

Every poll and every write is a full BLE connect. A Bluetooth proxy has only a
few connection slots, shared with **every** BLE device in the house — not just
this one. Dropping the poll interval from 300 s to 60 s is a 5× increase in
connection attempts. Two thermostats at a 120 s poll interval run without
problems on the author's instance; beyond that, keep it in mind before adding
more thermostats or a pile of other BLE devices.

The integration serializes its own connections so multiple thermostats never
contend with each other, and it caps any single operation at 45 seconds so an
unreachable device cannot occupy a proxy slot for minutes.

### Writes are debounced

Dragging the target-temperature slider fires a burst of `set_temperature`
calls. Only the last value in a burst is written, one second after you stop
moving. The UI shows the new value immediately; if the write then fails, the
displayed value reverts to what the device actually holds.

### Screensaver has fewer real modes than the protocol

The protocol defines four screensaver modes; the `select` exposes all four and
all four are correctly stored and read back. But on the tested firmware only
`off` looks different — `time_temp`, `time_date` and `temperature` all just
show the current temperature. This is a device limitation, not an integration
bug, and it is why Ebeco's own app only offers two of the four. See
[docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md).

### Power and energy are simulated

The EB-Therm 300 measures neither. Both sensors are the heating element
wattage you entered, multiplied by what the relay is doing:

| Sensor | Derived from | Caveat |
|---|---|---|
| `Power` (W) | the relay's state **at poll time** | A burst of heating that falls between two polls is invisible; one that spans a poll reads as if it ran the whole interval. |
| `Energy` (kWh) | the device's own cumulative **relay-on minute counter** | Misses nothing — the counter runs on the thermostat, so the poll interval does not matter. |

Point the energy dashboard at `Energy`, not `Power`. Both assume the element
draws its rated wattage whenever the relay is closed; for measured figures, put
an energy meter on the circuit.

#### Changing the wattage later

`Energy` is the thermostat's **lifetime** heating time multiplied by the
wattage currently set, so changing the wattage changes the total in one step.
Recorded history is not rewritten, but Home Assistant's statistics read that
step as consumption: raising the wattage shows up as a one-off spike in the
energy dashboard, and lowering it is read as a meter reset, which also spikes.

To correct it: **Developer tools → Statistics**, find the `Energy` sensor, and
use *Adjust sum* on the hour the wattage changed to remove the spike.

### No floor sensor installed: the floor reading goes `unknown`

Running the thermostat on its room sensor alone is a supported installation.
The thermostat still sends a floor temperature then, but it is a placeholder:
a constant 20.0 °C ([evidence](docs/HARDWARE_NOTES.md)). When the device reports
a sensor error, this integration shows that sensor as `unknown` instead, so the
fake value never reaches history or automations:

| Entity | With a working floor sensor | With none wired |
|---|---|---|
| `sensor.…_floor_temperature` | the measurement | `unknown` |
| `binary_sensor.…_floor_sensor_fault` | `off` | `on` |
| `climate.…` current temperature | the floor reading | `unknown`, **unless** you turn on *Use room sensor for climate* |

So with no floor sensor, turn on **Use room sensor for climate** in the
options. `Floor sensor fault` staying `on` is expected; the device's exact
error code is in the diagnostics download.

### The display does not show the setpoint

If you change the target temperature from Home Assistant and then look at the
thermostat expecting to see the new number: it shows the **current** measured
temperature, not the setpoint. Use the Ebeco app or Home Assistant to confirm
a write landed.

---

## Troubleshooting

**Setup fails with "Handshake failed — the PSK was rejected."**
The key is wrong, or it belongs to a different thermostat. Keys are per-device.
Re-check the email Ebeco sent when you enabled local API for *this* device, and
paste it whole — it is base64, 44 characters.

**A device that used to work now asks to be reconfigured.**
The thermostat is refusing the stored key — which happens when local API was
toggled in the Ebeco app, because that re-issues the key. Paste the new one
into the prompt, or [Reconfigure](#if-the-key-changes) the entry yourself.
Nothing is lost.

**Setup fails with "Could not connect."**
Check that the Ebeco app is closed (see below). Otherwise the device is out of
range or powered off: it advertises continuously while powered, so if nothing
sees it, it is a range or adapter problem.

> [!IMPORTANT]
> **Close the Ebeco app properly, or Home Assistant cannot reach the thermostat.**
>
> The thermostat serves one Bluetooth connection at a time. While the Ebeco
> Connect app holds it, every poll fails and the entities go unavailable, even
> though the device still shows up in scans. If the **Bluetooth glyph on the
> thermostat is lit**, something (the app) is connected.
>
> Backgrounding the app or locking the phone does not release the connection.
> Swipe the app out of the app switcher or force-stop it; Home Assistant
> recovers on its next poll, or straight away if you reload the integration.

**The device is never discovered, or setup says no thermostat is visible.**
Check that HA's Bluetooth integration is loaded, an adapter or proxy is in
range, and the Ebeco app is closed. `tools/scan.py` (clone the repository to
run it) shows whether the device is advertising and has the PSK provisioned
(bit 5).

**An entity shows `unknown` and the log mentions a value it "does not recognise".**
The thermostat reported a setting — a display language, say — that this
integration has no name for yet, probably from newer firmware. Only that entity
is affected. Please open an issue with the log line and your firmware version.

**Entities go unavailable, then come back.**
Expected if the device is briefly out of reach; it takes a few failed polls to
mark it unavailable. If it keeps happening, the usual cause is the Ebeco app
being open on a phone (see above).

**Filing a bug.** Include the diagnostics download from the device page — the
PSK, the device address and the serial are redacted automatically — plus your
HA version and whether you use a proxy.

---

## Development

See [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) for environments and test
commands, [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how the pieces fit,
[docs/PROTOCOL.md](docs/PROTOCOL.md) for implementation notes on the wire
protocol, and [docs/HARDWARE_NOTES.md](docs/HARDWARE_NOTES.md) for firmware
behaviour found on real hardware.

Two test suites, 441 tests, no thermostat required:

```sh
./tests/lib/run.sh      # library: protocol, crypto, advertisements, client
./tests/ha/run.sh       # the Home Assistant glue, against a real HA package
```

---

## Credits and legal

Implements the **Ebeco EB300 Open Local API, Rev 1.2** — *source: Ebeco AB*,
<https://www.ebeco.com/en/solutions/underfloor-heating/ebeco-open-api>.

"Ebeco" and "EB-Therm" are trademarks of Ebeco AB. This is an independent,
community-maintained integration: **not affiliated with, endorsed by, or
supported by Ebeco AB**, and not part of Home Assistant core. Available
features vary by model and firmware, and some device functions are reserved
for Ebeco's own apps and backend.

Licensed under the [MIT License](LICENSE). See [NOTICE](NOTICE) for
attributions.
