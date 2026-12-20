# How it works

- [Discovery](#discovery)
- [Updates and availability](#updates-and-availability)
- [Commands and acknowledgements](#commands-and-acknowledgements)
- [Large installations](#large-installations)
- [Known limitations](#known-limitations)
- [Gateway REST API](#gateway-rest-api)

## Discovery

OPUS gateways announce the service `_enocean._tcp` (instance `opusshgw`) over
mDNS. The announcement contains no EURID and no credentials, so the
integration reads `/system/info` of each announced gateway:

- **Configured gateway at a new address:** only while the entry cannot reach
  its gateway (not loaded, or the gateway does not answer) is the announced
  address considered. While the gateway answers at its configured address, no
  credentials are sent to an announcement, because any device in the network
  can announce the service.
  - WebUI 2026 entry: the address is tried directly. The pinned certificate
    stops a device that cannot present it before any credential is sent. If
    the gateway reports the entry's EURID, the address is updated and the
    entry reloads.
  - Entry of the earlier generation (plain HTTP): **Discovered** asks first
    whether the new address should be used, because its password would travel
    unencrypted. Only after that confirmation are the credentials sent; if
    the gateway reports the entry's EURID, the address is updated. Another
    gateway at that address is offered as a new one.
- **Entry of the former MQTT setup** (EURID only): handled like an entry of
  the earlier generation, with the vendor default credentials (`admin`,
  password = EURID) after the confirmation. When such an entry is set up,
  the only announced gateway is stored as its address without contacting it,
  and the re-authentication form asks to confirm address and password.
- **New gateway:** offered under **Discovered** with its address; the user
  enters the password.

Discovery only reads `/system/info`; it sends no radio telegram. IPv6-only
announcements are ignored.

When a gateway is added by hand, the integration first asks the HTTPS port
without credentials whether a WebUI 2026 gateway answers (port 443 when the
default port 8080 is entered). Only a clear answer that none is there (the
connection is refused, the port speaks no TLS, or another answer comes back)
lets the password go over plain HTTP to a gateway of the earlier generation.
A timeout, a lost connection or an unreadable certificate ends with
"cannot connect" instead, so a disturbed probe never sends the password
unencrypted.

## Updates and availability

The integration is a local push integration. It keeps one HTTP event stream
to the gateway open (`GET /devices/stream`):

- **Every stream starts with the complete device list**, which resynchronises
  all state, and then delivers each telegram as the gateway handles it,
  typically within a few hundredths of a second. This includes local switch
  operation, rocker presses and commands from other controllers such as
  HomeKit.
- **At startup** this first list is the setup snapshot. If it does not arrive
  within 30 seconds, Home Assistant retries the setup later. The streamed list
  has no cover movement times, so the device list is read once more right
  after startup for these settings; it never changes live state.
- **Reconnects.** If the stream ends, it is reopened after a pause that starts
  at 1 second, doubles up to 60 seconds and gets up to 25 % random jitter. A
  stream that closes within 10 seconds counts as a failed attempt, so a
  gateway that closes every connection cannot cause a reconnect loop.
  Rejected credentials are not retried; they start a re-authentication.
- **Health check.** The gateway uptime is read about every 60 seconds. Entities
  become unavailable when the gateway stops answering, and the stream is
  reopened after a gateway restart.
- **Device list refresh.** Every 30 minutes the device list is read again for
  values the stream does not carry (battery level, signal strength, cover
  movement times) and to add newly paired devices. A telegram arriving
  meanwhile keeps its newer signal strength and last-seen time.
- Batteryless EnOcean devices are not marked unavailable just because they are
  quiet.

### Daily gateway restart

The gateway restarts itself once a day and then reads the configuration of its
devices over the radio. The integration needs no setting for this; it only
shows up as a short outage at the same time every night.

- **What the gateway does.** A scheduled job reboots the gateway at a fixed
  time of day (a marker file on the gateway can switch this off). After the
  start the gateway runs a remote-management and remote-configuration pass
  (ReMan/ReCom) for every device: ping threshold, unlock, metadata query,
  version, device configuration, link tables and repeater state, then lock
  again. This is how the gateway refreshes its own configuration cache each
  night (`configuration.lastUpdateTime`). During the pass the gateway log shows
  closed streams and radio timeouts. Evidence: software and logs of a gateway
  with firmware 1.21.30 (a few dozen devices, restart in the early morning,
  pass finished a few minutes later).
- **What Home Assistant sees.** On one installation (firmware 1.21.30) the
  gateway entities became unavailable every night at about the same time in
  the early morning (between 04:00 and 05:00 CET) and returned after roughly
  five minutes. The reported uptime then starts again and the telegram counter
  falls back to a small value. The health check and the
  reconnect schedule above cover this; the stream is reopened by itself.
  A separate installation on firmware 1.21.31 reported a restart at about
  03:32 CET in November and a device refresh lasting just over three minutes.
  See [the field report](https://github.com/kegelmeier/ha-opus-greennet/issues/187).
- **Assumption.** Earlier logs of the same gateway family (2023 to mid 2025)
  place the restart between 03:00 and 04:00 local time, about an hour earlier
  than the Home Assistant observation. The scheduler may now run in UTC
  instead of local time; the logs end before the change, so this is not
  proven. In summer the local time would then move by another hour, which has
  not been observed.

### Stream format and fallback

The stream is requested with `delimited=newLine` (one JSON document per line).
This was verified on a gateway with firmware 1.21.30; the other stream
parameters (`direction`, `output`, `levelOfDetail`) are deliberately not
requested. Firmware that ignores the parameter answers in the older multi-line
format, which the same reader handles. If the gateway answers the request
with any other status than 200 (except rejected credentials and 429), the
integration asks once more without the parameter. Once that plain stream
delivers, the choice is remembered until the gateway restarts, when line
delimiting is offered again. Timeouts and connection errors never switch the
format. Telegrams in the `to` direction (commands of other controllers, such as
Apple Home) were observed on a gateway with firmware 1.21.30, each followed by
the actuator's own report about 0.1 s later.

The gateway also offers `duplicates=true|false` for the stream. The
integration does not set it. The gateway's built-in default is `false`, and
identical button telegrams still arrive as separate events on firmware
1.21.30: repeated presses of the same rocker are delivered one by one (button
event entities over several days). Details are in the
[protocol contract](quality/protocol-contract.md#13-findings-from-a-gateway-firmware-12130).

### Connections and state writes

All requests use Home Assistant's shared HTTP session; the integration neither
creates nor closes a session of its own. The event stream occupies one
connection, and requests to the gateway share one radio queue (see
[Large installations](#large-installations)).

Every telegram is applied to the device state at once. A telegram that changes
nothing the entity shows does not write the entity state again; rocker events,
availability changes and command feedback are never delayed or merged. The
integration does not delay or combine state updates, so Home Assistant sees
every changed value as the gateway reports it.

## Commands and acknowledgements

Commands are HTTP requests (`PUT /devices/<id>/state`); the gateway's response
is the acknowledgement:

| Status | Meaning |
|--------|---------|
| `200` | The gateway sent the telegram |
| `201` | Accepted for deferred delivery (for example to a sleeping device) |
| `202` | Target state stored by the gateway (HOPPE AutoLock) |
| other | The action fails with an error |

An acknowledgement confirms the gateway, not the radio actuator. Home Assistant
shows the expected state and checks it with channel-specific status queries 5
and 20 seconds later (for covers 10 and 20 seconds after the estimated end of
the movement). Only a valid value for the requested field on its channel
confirms a command; interim `unknown` / `invalid` readings do not cancel the
checks.

Commands sent by another controller (HomeKit, the gateway's own logic) also
appear on the event stream. They are shown immediately and verified the same
way.

If a `switch` command goes 30 seconds without a usable report for its channel,
Home Assistant restores the last reported state and the integration logs a
warning. A channel with no previous report returns to `unknown`. A later
report updates the state as usual.

If an action is not acknowledged within 10 seconds it fails, but the gateway
may still execute it: check the physical state before repeating it. Commands
and configuration writes are never retried automatically.

## Large installations

Gateway requests that use the radio share one queue: exactly one is in flight
at a time. Control commands go before status queries, and delayed background
checks wait behind both, so large batches take longer. A gateway outage
cancels the queued commands instead of replaying them after recovery.

## Known limitations

- An acknowledgement (`200`, `201`) confirms the gateway, not the actuator.
  Physical completion is only known from device feedback or a status query.
- Cover positions during movement are estimates from the configured travel
  time.
- A HOPPE AutoLock answer queued for the sleeping handle takes effect when the
  handle wakes up (for example at its next button press).
- Discovery needs mDNS between Home Assistant and the gateway. Without it, a
  changed gateway address has to be entered with **Reconfigure**.
- The gateway API before WebUI 2026 is plain HTTP with basic authentication, as
  provided by the manufacturer. Keep the gateway in a trusted network. Gateways
  with WebUI 2026 use HTTPS with a pinned certificate and a token (see the
  README).
- The gateway restarts itself every night and then reads device settings over
  the radio; its entities are unavailable for about five minutes in that time
  (see [Daily gateway restart](#daily-gateway-restart)).
- Battery level and signal strength are refreshed every 30 minutes.
- The signal strength is the direct link to the gateway, without repeaters. The
  gateway reports no radio path, so the integration cannot show which repeater
  serves a device (see [Devices](devices.md)).
- Devices cannot be added to or removed from the gateway from Home Assistant
  yet, and device settings are only available as actions (see the
  [roadmap](../README.md#roadmap)).
- Quiet devices are never removed automatically.
- The automated tests use a simulated gateway; physical devices are verified in
  beta testing.

## Gateway REST API

The integration implements the client side of the EnOcean Alliance
[EnOcean over IP REST API](https://www.enocean-alliance.org/ip/) with the
gateway's basic authentication. Every answer is a JSON document with a
`header.httpStatus`; the integration checks the HTTP status and the gateway
status separately.

WebUI 2026 adds the `/api/core` prefix to the routes below. If its uptime
endpoint is unsupported, the integration checks gateway health through
`/api/core/system/info`.

```
GET  /system/info                      # Gateway identity (EURID) and version
GET  /system/uptime                    # Health check
GET  /devices                          # Device list with current state
GET  /devices/stream                   # Event stream: device list, then telegrams
GET  /devices/{deviceId}               # One device (late discovery)
GET  /devices/{deviceId}/profile       # Gateway profile (switch/dimmer, channels)
PUT  /devices/{deviceId}/state         # Commands and status queries
GET  /devices/{deviceId}/configuration # ReCom: stored configuration
PUT  /devices/{deviceId}/configuration # ReCom: write configuration
GET  /devices/{deviceId}/parameters    # ReCom: supported parameters
GET  /devices/{deviceId}/linkTables    # ReCom: link tables (read only)
```

Each telegram on the stream is one JSON document (fictional values):

```json
{
  "header": {"content": "telegram"},
  "telegram": {
    "deviceId": "AABB1122",
    "friendlyId": "Example_Light",
    "timestamp": "2024-01-15T10:30:00.000+0100",
    "direction": "from",
    "functions": [
      {"key": "switch", "value": "on"},
      {"key": "dimValue", "value": "75"}
    ],
    "telegramInfo": {"data": "0000000A", "dbm": -65, "rorg": "A5"}
  }
}
```

`direction` is `from` for telegrams sent by a device and `to` for telegrams the
gateway sent to it. The full interface contract, including the payload
variants of older firmware, is in
[`docs/quality/protocol-contract.md`](quality/protocol-contract.md).

Query parameter names of the gateway (from the software of firmware 1.21.30;
the integration sends only `delimited=newLine`, see
[Stream format and fallback](#stream-format-and-fallback)):

| Parameter | Seen on | Values or use |
|-----------|---------|---------------|
| `direction` | `/devices/stream` | `from`, `to`, `both` |
| `delimited` | `/devices/stream` | `length`, `lengthBytes`, `lengthCharacters`, `newLine`, `emptyLine` |
| `output` | `/devices/stream` | `formatted`, `singleLine` |
| `duplicates` | `/devices/stream` | `true`, `false` (default `false`) |
| `levelOfDetail` | `/devices/stream` | `full`, `high`, `medium`, `low`, `minimal` |
| `id` | `/devices/stream` | device identifier (effect not tried) |
| `category` | `/devices` | filter by device category |

The gateway code knows further names (`refresh`, `status`, `forceDelete`,
`baseId`, `eep`, `variation`, `version`, `organisation`); the integration does
not use them. Not every combination was tried on a gateway.
