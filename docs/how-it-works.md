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
integration checks each address before requesting `/system/info`.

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
    which gateway it is, because the password would travel unencrypted. It
    lists every configured gateway that cannot be reached, and a new one. Only
    the credentials of the gateway you choose are sent; if the gateway reports
    the entry's EURID, the address is updated. If it is another gateway, you
    can choose again. If a WebUI 2026 gateway answers there, the stored password
    is not sent, because it needs another login. If the address cannot be
    checked, nothing changes and you can try again. If a firewall silently drops
    the request to port 443, the dialog says so: allow that port as well.
- **Entry of the former MQTT setup** (EURID only): handled like an entry of
  the earlier generation, with the vendor default credentials (`admin`,
  password = EURID) after the confirmation. The re-authentication of such an
  entry suggests the address of the only announced gateway without contacting
  it, says that nobody has checked it, and asks for the password.
- **New gateway:** offered under **Discovered** with its address; the user
  enters the password.

Discovery only reads `/system/info`; it sends no radio telegram. IPv6-only
announcements are ignored.

When a gateway is added, the integration first asks without credentials whether a
WebUI 2026 gateway answers: on port 443 when the default port 8080 is entered, and
on both the entered port and 443 for any other port. Setup permits the legacy HTTP
connection if the HTTPS port refuses the connection or a custom port speaks plain
HTTP and nothing on 443 answers as WebUI 2026. Timeouts, unexpected HTTPS replies,
other TLS errors and unreadable certificates stop setup before any password is sent.

A gateway that is already configured without HTTPS is not asked about it again if
you submit the same host, port, user name and password. Two gateways behind one
address (port forwarding) are a limit: if one with WebUI 2026 answers on port 443,
an earlier one on another port of that address cannot be added or get a new
password. Give Home Assistant a direct way to each gateway instead.

Before a user name or password goes unencrypted for the first time, a dialog names
the address and says so. Firmware before 2.0 knows no other way, so there you only
confirm it. If the gateway has WebUI 2026, close the dialog: something in the
network keeps its HTTPS port from answering. A gateway that is already
configured with HTTPS is not asked without it until you agree in a dialog of its
own: the password would go unencrypted, and the remembered certificate is dropped.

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
  gateway that closes every connection cannot cause a reconnect loop. Within 30
  seconds a new stream must deliver its first document; otherwise the devices
  become unavailable, because nothing tells whether their states are still true.
  Before that the gateway is asked for its ID: if the address belongs to another
  gateway now, its devices are neither added nor switched.
  Rejected credentials are not retried; they start a re-authentication.
- **Lost connections.** If a firewall silently drops only the stream
  connection, the health check still succeeds. TCP keepalive notices this after
  about 90 seconds and the stream is reopened. A stream that stays open without
  any data is reopened after 15 minutes.
- **Health check.** The gateway uptime is read about every 60 seconds. Entities
  become unavailable when the gateway does not answer twice in a row, or once
  while the stream is not connected either, and the stream is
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

The stream is requested with
`delimited=newLine&output=singleLine&duplicates=true` (one JSON document per
line). The gateway REST API documentation (section 5.7, firmware 2.1.002 and
later) pairs `delimited` and `output`; without `output` the gateway
default is `output=formatted`. Line framing was verified on a gateway with
firmware 1.21.30; `direction` and `levelOfDetail` are deliberately not
requested. Firmware that ignores the parameters answers in the older multi-line
or pretty-printed format, which the same reader handles. If the gateway answers the request
with any other status than 200 (except 401, 403, 429 and the stream limit 409 with code 8700), the
integration asks once more without the parameters. Once that plain stream
delivers, the choice is remembered until the gateway restarts, when line
delimiting is offered again. Timeouts and connection errors never switch the
format. Telegrams in the `to` direction (commands of other controllers, such as
Apple Home) were observed on a gateway with firmware 1.21.30, each followed by
the actuator's own report about 0.1 s later.

The integration sets `duplicates=true`. With the gateway's default (`false`),
firmware 1.21.31 leaves out a report that repeats the known value. A blind that
missed a command answered the status check with its old position, but Home
Assistant never received that answer and kept showing the target. If the
gateway refuses the parameters, the plain stream is used and unchanged reports
stay missing; the time limits under
[Commands and acknowledgements](#commands-and-acknowledgements) still apply.
Details are in the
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

If a `switch` or `dimValue` command goes 30 seconds without a usable report for
its channel, Home Assistant restores the last reported state and the integration
logs a warning. A channel with no previous report returns to `unknown`. A later
report updates the state as usual.

The same applies to a blind position: without a position report Home Assistant
restores the last reported position 30 seconds after the estimated end of the
movement, or 120 seconds after the command when the blind has neither a
configured nor an entered travel time. After an acknowledged Stop it is always
120 seconds. The command is not sent again. If the blind did move and only its
report was lost, the restored position is wrong until the next report.

A blind is shown as stopped as soon as Stop is pressed. If the gateway does not
take the Stop, the blind may still be moving: it is shown as moving again, and
its position is asked for after the end of the run.

If an action is not acknowledged within 10 seconds it fails, but the gateway
may still execute it: check the physical state before repeating it. Commands
and configuration writes are never retried automatically.

## Large installations

Gateway requests that use the radio share one queue: exactly one is in flight
at a time. Control commands go before status queries, and delayed background
checks wait behind both, so large batches take longer. Among the commands a Stop
goes first, then blocking an output. Opening a blind fully takes the turn of a
waiting command that moves another blind elsewhere, and is never left out. Commands
for the same device keep their order. A gateway outage
cancels the queued commands instead of replaying them after recovery. A command
given by hand that had to wait more than 8 seconds behind something else than
other commands, for example while the settings of an actuator are read, is not
sent any more and reports that. Commands of automations and a stop are always
sent, if need be late. If a newer command for the same output waits by then, only
that one is sent, whoever gave it: a late automation cannot undo it. A late position
is left out only for a newer command that sets the same. With 500 commands given by
hand waiting, further ones are refused. A stop and a status query are never refused for that; while one waits, the
same one again is not queued a second time and ends with it.

Home Assistant goes on working while a long device list or many reports are
applied; the next ones wait until then, and none is left out. Up to 2000 devices of
one gateway are added. If it lists more, a notice under **Settings → System →
Repairs** says so; devices that were set up before always stay.

## Known limitations

- An acknowledgement (`200`, `201`) confirms the gateway, not the actuator.
  Physical completion is only known from device feedback or a status query.
- Cover positions during movement are estimates from the configured travel
  time, or from the one entered in Home Assistant.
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
- Device management requires write access. Some settings are
  available only as actions (see the [roadmap](../README.md#roadmap)).
- Quiet devices are never removed automatically.
- The automated tests use a simulated gateway; physical devices are verified in
  beta testing.

## Gateway REST API

The integration implements the client side of the EnOcean Alliance
[EnOcean over IP REST API](https://www.enocean-alliance.org/ip/) with the
gateway's basic authentication on older firmware and bearer tokens on WebUI 2026. Core responses use JSON with a
`header.httpStatus`; the integration checks the HTTP status and the gateway
status separately.

WebUI 2026 adds the `/api/core` prefix to the routes below. If its uptime
endpoint is unsupported, the integration checks gateway health through
`/api/core/system/info`.

```
GET  /system/info                      # Gateway identity (EURID) and version
GET  /system/uptime                    # Health check
POST /system/receiveMode               # Start or stop learn mode
POST /devices                          # Add by IoT label (WebUI 2026)
POST /devices/{deviceId}               # Take over a discovered device
DELETE /devices/{deviceId}             # Separate confirmation in Repairs
GET  /devices                          # Device list with current state
GET  /devices/stream                   # Event stream: device list, then telegrams
GET  /devices/{deviceId}               # One device (late discovery)
GET  /devices/{deviceId}/profile       # Gateway profile (switch/dimmer, channels)
PUT  /devices/{deviceId}/state         # Commands and status queries
GET  /devices/{deviceId}/configuration # ReCom: stored configuration
PUT  /devices/{deviceId}/configuration # ReCom: write configuration
GET  /devices/{deviceId}/parameters    # ReCom: supported parameters
GET  /devices/{deviceId}/keyOverrides  # Measurement corrections (read only, 2.1.002+)
GET  /devices/{deviceId}/linkTables    # ReCom: link tables (read only)
GET  /devices/{deviceId}/linkTablesMetadata # Link table capacity (on request)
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
the integration sends `delimited=newLine`, `output=singleLine` and
`duplicates=true`, see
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
not use them, except `forceDelete=true` on `DELETE /devices/{id}` after a
second confirmation (gateway REST API 5.4, see
[Removing or replacing a device](devices.md#removing-or-replacing-a-device)). Not every combination was tried on a gateway.

### Vendor documentation

The manufacturer publishes the WebUI 2026 manual and a REST API description
[online](https://enocean-gateway.eu/images/documents/Documentation/de/index.html).
The REST description applies to gateway firmware 2.1.002 or later; on older
firmware (including 1.21.30 to 1.21.34) status codes, field names and single
paths may differ, so the integration keeps relying on what was observed there.
Details, with the source of each statement, are in
[§14 of the protocol contract](quality/protocol-contract.md#14-vendor-documentation-webui-2026).

- **Login.** `POST /auth/login` returns a role and a token that is valid for
  30 days and extended by use. The documented login errors are 400 (password
  missing), 401 (wrong user or password), 409 (gateway not set up), 429 (too
  many attempts, with a waiting time) and 503 (gateway starting); a 403 on an
  API call indicates insufficient privileges. Login 401 or 403 prompts for
  credentials. On a Core API 401 the client discards the token and logs in on
  the next request. A 409 asks you to complete setup in the gateway WebUI.
  A 429 delays login across setup retries for the same host and port. A 503
  signals that the gateway is starting. Failed commands are never replayed.
  The integration tries to log out after validation, on entry unload and at
  shutdown.
- **Roles.** The REST description guarantees all calls only for `admin`. The
  WebUI manual allows the Core API, which is all the integration uses, for
  Installateur and Administrator.
- **Ports 8080 and 8099.** Before WebUI 2026 the Core API (8080) and the Base
  API (8099) answered over plain HTTP. With WebUI 2026 both run behind the web
  interface on port 443. The old ports stay open for a transition period, can
  be switched under Admin → APIs, and are removed with the next update; no
  version or date is given. An entry that still uses port 8080 keeps doing so
  until the port stops answering, then checks for a WebUI 2026 gateway at the
  same address and asks you to sign in. Nothing is switched over on its own.
- **Open ports.** The manual lists 443 (web interface), 80 (certificate
  information page), 8086 (InfluxDB, behind the login), 1883 and 9001 (MQTT),
  22222 (host maintenance) and the SimpleAPI port while it is switched on.
  Home Assistant needs only TCP 443 (or the entered port), or the HTTP port of
  an earlier gateway, plus mDNS (UDP 5353) for discovery. An entry still on
  port 8080 also checks 443 when it looks for a WebUI 2026 gateway.
- **Never called.** The integration does not send calls that restart or reset
  the gateway, change its radio base ID, read every device again over the
  radio (`refresh=true`), start a device search or change gateway processes,
  settings, network or radio. A `GET` on the reboot path restarts the gateway
  as well. The full list is in §14.6 of the protocol contract.
