# Protocol notes

**The wire format is not documented here.** It is specified by Ebeco, publicly:

> **Ebeco EB300 Open Local API, Rev 1.2 (2026-12-04)** — *source: Ebeco AB*
> <https://www.ebeco.com/en/solutions/underfloor-heating/ebeco-open-api>

Read that first. Ebeco's terms ask that they be named as the source, and note
that available features vary by model and firmware, and that some functions are
reserved for their own apps and backend.

This document covers only what implementing it taught us that the specification
does not say. Section references like "§5.7" point into Ebeco's document.

The integration was first written against Rev 1.0 (2026-03-27). Rev 1.2 writes
down much of what this file and [HARDWARE_NOTES.md](HARDWARE_NOTES.md) had
found on hardware, and corrects Rev 1.0 in places that mattered here. See
[What changed from Rev 1.0](#what-changed-from-rev-10) at the end.

---

## Shape of the implementation

```
crypto.py         HKDF key derivation, HMAC transcript, AES-GCM wrap/unwrap
protocol.py       pure codec — no I/O, no crypto: inner messages, counters,
                  the status struct, the home-program struct
client.py         EB300Client (session state machine) + BleakTransport
advertisement.py  advert parsing, including burst-chunk reassembly
```

`protocol.py` being pure — bytes in, dataclasses out — is what makes the whole
thing testable without a radio. `EB300Client` talks to a `Transport` protocol;
`tests/lib/fakes.py::FakeEB300` implements the device side entirely in Python.
`BleakTransport` is the only part that needs hardware.

---

## Handshake

### A device with no PSK answers with an error, not a nonce

If the Open API key slot is not provisioned, step 1 of the handshake returns
**`0x4F 0x07`** (`INVALID_PARAMETER`) instead of `0x41` + the server nonce.

The trap: that response is two bytes, and a client that does not check the
header will happily treat it as a server nonce. Key derivation then proceeds
with garbage and fails several steps later at the HMAC comparison — reported as
a crypto mismatch, which sends you looking at your AES implementation instead
of at the actual cause, which is "this device has no key".

`client.py` checks the header explicitly and raises a distinct error. It is
worth doing the same in any other implementation.

### Not every handshake error is a wrong key

Firmware 1.5 added link errors that also arrive as an `0x4F` frame in answer
to the client nonce (§6): `SESSION_EXPIRED` (21), `BUSY` (22) and
`MTU_TOO_SMALL` (23), alongside the older `COMMUNICATION_ERROR` (20). None of
them say anything about the PSK. `HandshakeError.is_psk_rejection` excludes
them (`TRANSIENT_HANDSHAKE_ERRORS` in `const.py`), so HA retries instead of
asking the user for a new key; on `BUSY` the coordinator waits
`HANDSHAKE_BUSY_RETRY_DELAY` (1 s) first, as §6 asks.

`BUSY` comes either from a handshake in progress on another channel or from
throttling after three failed handshakes on one connection (about 1 s, doubling
up to about 16 s; the device disconnects after eight). Each attempt here is a
fresh connection, and a rejected key is never retried, so the throttle should
not be reached.

`MTU_TOO_SMALL` means the ATT MTU is below 185. The desktop stacks and ESPHome
proxies negotiate more on their own; `tools/gatt_dump.py` reports it.

You can detect this condition *before* connecting: bit 5 of the advertisement's
encryption-flags byte is set when an Open API PSK is provisioned.

From the owner's side, provisioning is self-service: Ebeco Connect app →
device → Settings → Functions → Enable local API, which emails them the key.

### Key derivation

Session key and HMAC key are both derived from the PSK with HKDF, salted with
the literal ASCII string `bg22-psk-salt-ebeco`, over the two nonces. The vectors
in `tests/lib/test_crypto.py` pin the derivation — if you refactor `crypto.py`,
those are what tell you the key schedule still matches the device.

---

## Counters and sessions

Message counters are strictly increasing within a session and cannot be reset
or reused. The library tracks them in `protocol.py` and raises
`SessionExhaustedError` when the counter space approaches its limit
(`COUNTER_REHANDSHAKE_THRESHOLD`) — at which point the correct move is a fresh
handshake, not a wrap-around.

Rev 1.0 said the counter "wraps from 65535 to 0", which contradicted "strictly
increasing"; the library never wrapped. Rev 1.2 settles it: there is no wrap,
and firmware 1.5+ answers the request after 65535 with `SESSION_EXPIRED` (21)
and closes the channel. An `0x4F` frame after the handshake carries no counter,
so `EB300Client` fails every request in flight with it rather than letting each
one time out, and on 21 drops the session.

In practice a connect-per-poll design never gets close, because each poll is
its own session. It matters for any long-lived-connection implementation.

---

## Advertisements

The EB300 advertises **continuously while powered**. It does not sleep its
radio, and it does not need the Ebeco Connect app to be open or connected. This
was verified over a 276-second window with the app closed, the app open, and
during a physical button press: 29 sightings, continuous throughout.

That matters because it was not obvious. A phone BLE scanner appeared to only
show the device while the app was running, which suggested the radio was gated
on app activity — which, if true, would have made the device unconnectable to
anything and killed the whole poll-based design. It was an artifact of the
phone's scanner UI.

### Offsets depend on where you start counting

Ebeco's document gives offsets into the **raw advertisement frame** — package
type at offset 7, encryption flags at offset 14. Bleak (and therefore Home
Assistant) hands you the manufacturer-specific data with the AD header and the
2-byte company ID already stripped, which shifts everything by 7.

`advertisement.py` works in bleak's frame, so its offsets are relative to the
**16-byte manufacturer payload**:

| Offset | Field |
|---|---|
| 0 | Package type |
| 1–6 | Device MAC (6 raw bytes) |
| 7 | Encryption flags |
| 8–9 | Event flags (`<H`) |
| 10–11 | Regulator error flags (`<H`) |

Two advertisement types, by package type:

| Value | Meaning |
|---|---|
| `0x01` | Normal advertisement |
| `0x03` | Burst data chunk (status-advertisement mode) |

And in the encryption-flags byte:

| Bit | Mask | Meaning |
|---|---|---|
| 0 | `0x01` | Channel 1 (Backend) PSK provisioned |
| 3 | `0x08` | Channel 2 (User) PSK provisioned |
| 4 | `0x10` | Channel 3 (Gateway) PSK provisioned |
| **5** | `0x20` | **Open API PSK provisioned** |
| 6 | `0x40` | Advert channel is Open API |
| 7 | `0x80` | Status-advertisement mode active |

Bit 5 is the one to check before attempting a connection. Bit 6 tells whether
an active status-advertisement setup is the Open API channel's or an Ebeco
gateway's: there is one setup per thermostat, and a gateway's replaces ours.

### Burst chunks: the high nibble is the last index, not the count

A status advertisement is a 72-byte blob — 12-byte GCM nonce, the 44-byte inner
message, 16-byte tag, no outer header byte — sent as four chunks of 21, 21, 21
and 9 bytes. In the Chunk Info byte, the high nibble is the **index of the last
chunk** (3), not the number of chunks. Rev 1.0 said "total chunks" and gave the
payload as about 54 bytes; read that way, the reassembler stopped after three
chunks and every status advert failed to decrypt. `parse_burst_chunk` adds one,
and `test_c13_status_advert_end_to_end_from_wire_chunks` pins the real layout.

Nothing in the HA integration uses status advertisements yet, so this never
showed up in use.

---

## Device info quirks

Two things `read_device_info()` returns that Rev 1.0 got wrong, both found on
hardware and both documented from Rev 1.2:

- **The serial-number PID (`0x0003`) returns the device's own MAC as a
  string** — e.g. `"AA:BB:CC:DD:EE:FF"` — not a distinct serial number. Fine
  as a `unique_id`, but do not expect it to differ from the MAC.
- **`firmware_version` is an opaque two-part string**: `"1.2"`, `"1.7"`, or
  `"1.5B3"` for a beta — not the `"1.2.0"` Rev 1.0's example suggested. Do not
  parse it as semver.

**PID `0x1020` (Energy Meter) returns `NOT_IMPLEMENTED` (error 9) before
firmware 1.5.** The energy figure is a field inside the `0x1004` status struct
on every version, which is what this integration uses.

## The status struct

Bytes 10 and 11 were "Reserved" in Rev 1.0. Rev 1.2 names them
`RegulatingSensor` and `LimitingSensor` (0 = room, 1 = floor; equal when no
limiter is used). They are decoded as `ThermostatStatus.regulating_sensor` /
`limiting_sensor` and shown in diagnostics. The entities do not use them yet:
see HARDWARE_NOTES.md, *Open API Rev 1.2: still to verify*.

Other Rev 1.2 corrections to the struct:

- `ErrorFlags` bit 13 (`0x2000`), "power control active" in Rev 1.0, is now
  reserved. It is no longer named, so it no longer turns on the `Problem`
  binary sensor.
- Sensor error code 4 is "no reading yet" (the first seconds after start), not
  "sensor not configured". An unwired sensor reads code 1 and sets no
  `ErrorFlags` bit, which is what the hardware showed.
- With any non-zero sensor error code the reading is the last valid one, or 200
  (20.0 °C) if there has been none since start — the placeholder this
  integration already suppresses.
- On firmware 1.7 and earlier, `CurrentSetTemperature` and `CurrentProgram`
  follow a SET after up to about 1.5 s; later firmware updates them before
  answering. `POST_WRITE_SETTLE_SECONDS` (3 s) covers both.

---

## The home program struct

112 bytes: 7 days × 4 events × 4 bytes.

Three rules the device enforces, all of which produced bugs before they were
understood:

1. **All four slots always exist.** There is no "empty" slot. A slot is
   switched off with its active flag; it keeps a real time and a real
   temperature.

2. **Chronological order is validated across inactive slots too.** An inactive
   slot with an out-of-order time is rejected by the device. This is why a slot
   cannot be disabled by blanking its time.

3. **Inactive slots hold real temperatures, not zeros.** A real device's
   factory schedule stores in-range temperatures in its disabled weekend slots.
   An early validator here assumed inactive slots would be zeroed, and
   consequently rejected the device's own live schedule as invalid. The
   round-trip test in `tests/lib/test_protocol.py` pins a real device's actual
   112 bytes against this.

Ordering is validated on a **virtual timeline anchored at 02:00**, not on raw
clock time — a schedule may legitimately span midnight, which makes raw
"first ≥ 02:00 / last ≤ 01:50" checks mutually unsatisfiable. Rev 1.2 now says
exactly this: the program day runs 02:00 to 02:00, equal times are allowed, and
all four slots are checked whether active or not. Rev 1.0's example padded
unused slots with all-zero events, which the device rejects.

Event times are **local time**: the thermostat keeps UTC and applies its own
time zone and European DST, neither of which the Open API can read or set.

### Temperature resolution

One `s8` unit is 5 decidegrees, i.e. **0.5 °C**. A value that is not a multiple
of 5 decidegrees would be silently truncated on encode, so `protocol.py`
rejects it instead — storing something other than what the caller asked for is
worse than an error.

Device range: **5.0 – 35.0 °C**.

---

## Writes worth knowing about

### `0x1082` is inert while the Home program is active

PID `0x1082` (Manual Control Temp) is the obvious-looking way to set a
temperature. While the Home program is the active program it does not change
the active target: no error, no change. Rev 1.2 explains it — the value is
stored and used once the Manual program is selected.

The default write path is therefore PID `0x10D0` (Override Temperature), which
takes effect immediately regardless of the active program. That matches what a
user dragging a thermostat slider expects. Its SET response carries two zero
bytes, not the value (Rev 1.0's example said it echoes it): check the error
code and read the result from the status.

### The clock is written on every poll

The thermostat has no time source, and Rev 1.2 §5.2 asks for the time on every
connection, as the Ebeco app does. The poll's batched frame therefore ends with
an NTP Time SET (`0x0230`) — no extra round trip. The value is UTC epoch
seconds; adding the UTC offset would move the whole home program. A refused
clock write is logged at debug and does not fail the poll
(`request_batch(..., raise_on_error=False)`); a refused GET in the same frame
still does.

### Calibration is one triplet, not three values

PID `0x10B2` is written as a single `s16[3]` — room, floor, relay. The relay
axis is always forced to `0` by the device. Writing one axis means writing back
the other's current value alongside it, which is why the two calibration
entities read each other's state before writing.

---

## Error codes

`ErrorCode` in `const.py` mirrors Ebeco's §6 table, including the outer-only
link codes 16–23 that never appear in `OpStatus`. The one worth calling out is
`CRYPTO_ERROR` (10) — "decryption or key error". In practice that almost always
means the PSK is wrong for this device, not that the message was corrupted.

---

## What changed from Rev 1.0

What Rev 1.2 changed or added that touched this code:

| Rev 1.2 | Rev 1.0 said | Here |
|---|---|---|
| Burst Chunk Info high nibble = last chunk index | total chunks | fixed (`advertisement.py`) |
| Link errors 20–23 at handshake (firmware 1.5+) | not listed | not treated as a wrong PSK; 1 s wait on `BUSY` |
| Counter does not wrap; 21 after 65535 | wraps to 0 | already never wrapped; error frame now fails requests in flight |
| Status bytes 10/11 = regulating / limiting sensor | reserved | decoded; in diagnostics |
| `ErrorFlags` `0x2000` reserved | power control active | no longer named |
| Sensor error 4 = no reading yet | not configured | renamed `NO_READING_YET` |
| Write the clock on every connection, UTC | not said | every poll writes it |
| PSK in the e-mail is Base64 | hex in the example | already Base64 |
| ATT MTU ≥ 185 before the handshake | not said | handled by the BLE stacks |
| `0x46` closes the session, link stays up | "close connection" | renamed `CLOSE_SESSION`; unused |
| `0x10D0` SET answers zeros | echoes the value | already ignored the data |
| Home program: 02:00 day, all slots checked | "≤ 01:50", zero padding | already matched hardware |
| Popup timeout in ms, A–Z / digits / `!,-./:?` only | seconds, "CAPS" | popups not used |
| Status after a SET lags up to 1.5 s on ≤ 1.7 | not said | 3 s settle poll already |
| Energy Meter PID from firmware 1.5 | always | status field used instead |
