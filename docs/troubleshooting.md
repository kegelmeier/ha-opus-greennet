# Troubleshooting

- [Find the failing link](#find-the-failing-link)
- [Gateway not discovered](#gateway-not-discovered)
- [Devices not appearing](#devices-not-appearing)
- [Recovery](#recovery)
- [Diagnostics](#diagnostics)
- [Debug logging](#debug-logging)
- [Measuring update lag](#measuring-update-lag)

## Find the failing link

Three independent links are involved. Find out which one fails before changing
the configuration:

| Link | Symptom | Check |
|------|---------|-------|
| Network to the gateway | All entities unavailable and actions report "The OPUS gateway is unavailable" | Check gateway power and address. The health endpoint is `http://<gateway>:8080/system/uptime` with API credentials. WebUI 2026 uses `https://<gateway>/api/core/system/uptime` with a login token, or `/api/core/system/info` if uptime is unsupported. |
| Gateway credentials | The entry asks for re-authentication | User and password of the gateway API. After a gateway update to WebUI 2026: enter the user and password of its web interface (Home Assistant notices the update by itself after the gateway stayed unreachable for a few minutes, or at the next start of the integration). A *Confirm the gateway certificate* step means the gateway presents another certificate than the remembered one |
| EnOcean radio | Entities available, but the device does not follow | Range, power and pairing of the actuator; the debug log of the follow-up status queries |

A gateway outage makes the entities unavailable and cancels queued commands;
they are not replayed afterwards. A quiet radio device never makes an entity
unavailable.

## Gateway not discovered

Discovery relies on mDNS (`_enocean._tcp`). It does not work when Home
Assistant cannot receive multicast from the gateway, for example in Docker
without host networking, across VLANs without an mDNS repeater, or when the
gateway's announcement is blocked. Add the gateway by its address instead; the
integration works the same.

A gateway that was ignored under **Discovered** stays ignored; remove the
ignored entry to see it again.

### "The gateway address is not in the local network"

For gateways that use unencrypted HTTP, the integration checks the configured
address during setup, and a host name again with every new connection. An entry
with an IP address outside the local network still loads if it can connect, and
**Settings → System → Repairs** shows this notice because the login can be read
on the way. A host name is connected only to those of its addresses that are in
the local network. If it has none, nothing is sent and the gateway stays
unavailable. Choose
**Reconfigure** in the integration's menu and enter the gateway's local
address, or reach the gateway through a VPN. The notice disappears the next
time the integration loads with a local address, or when the host name leads
only to local addresses again.

### "The gateway will soon stop answering on its HTTP port"

An entry that connects over unencrypted HTTP (port 8080 by default) shows this
notice under **Settings → System → Repairs** when the gateway reports firmware
2.x in its firmware version (`systemInfo.version`; the app and API versions do
not count). A coming firmware update removes the old port, and the entry would
then lose its connection. The integration changes nothing on its own. Set up a
user in the gateway's web interface, then choose **Reconfigure** in the
integration's menu and enter port 443 with that user and password. Devices and
entities are kept. The notice disappears as soon as the integration loads over
HTTPS, even before the gateway answers there.

## Devices not appearing

1. Check that the integration entry is loaded and the gateway is available.
2. Check that the device is paired with the gateway and visible in the OPUS
   app.
3. Look for messages from `custom_components.opus_greennet` in the log.
4. Newly paired devices appear on the next stream start or device list refresh,
   at the latest after 30 minutes. Reloading the entry adds them at once.

## Recovery

- If the gateway does not answer at startup, Home Assistant retries the setup
  automatically.
- After a connection loss or a gateway restart, the event stream is reopened
  and every device is resynchronised.
- The `opus_greennet.reload_entry` action restarts the integration without
  restarting Home Assistant. Pending requests are cancelled.
- An action that timed out may still have been executed: check the physical
  state before repeating it.
- A change of a device setting that is refused with "Write access to device
  settings is not enabled" was not sent. A new entry starts with write access
  off: enable it under **Settings → Devices & services → Opus GreenNet Bridge →
  Configure** (after the warning). Reading settings is not affected.
- Changing a setting of a device (for example the vertical movement time of a
  blind) is a write followed by a read-back. If the gateway rejects the
  **write** (for example `504`, no response from device), the message says
  the new value could not be written and that it is unknown whether the device
  received it. If
  it rejects the **read-back**, the message says the gateway accepted the
  value but reading it back failed; the value may be stored. In both cases
  Home Assistant keeps the previous value, nothing is repeated automatically,
  and the device configuration should be read before trying again: press the
  device's **Read settings** button (diagnostic) or use the
  `opus_greennet.get_device_configuration` action. A timeout of the write or an
  unreachable gateway keeps its own message; a read-back that fails in any other
  way is reported as not confirmed.
- A `504` for radio configuration requests (read or write) can point to a radio
  reach problem. In one installation two blinds answered none of them at the
  gateway's original position, with the repeaters off and ViNET being switched
  on, although the blinds drove normally; they answered after the gateway was
  moved to another room and again after it was moved back. Position, active
  ViNET and the gateway restart could not be told apart, so this is an
  observation, not a diagnosis.

## Diagnostics

**Settings → Devices & services → Opus GreenNet Bridge → ⋮ → Download
diagnostics** creates a redacted report: gateway status, devices, channel
state, last update source and the latest command error. Addresses,
credentials, identifiers and the gateway's HomeKit setup code (also as QR
payload) are redacted. Of the gateway information and of the links of a device, only
fields the integration knows show their value (versions, model, processes,
counters, limits, rocker and channel); any other field keeps its name only. A
field whose name contains *password*, *secret*, *token* or the like is redacted
wherever it appears. Share
only the relevant part of the report when asking for help.

The same facts are visible in Home Assistant without a download: the gateway
device shows its serial number, and its diagnostic sensors show firmware, app
and API version, received telegrams and the average signal strength. EURID, hostname, IPv4 and IPv6 address have sensors too, but
they are disabled by default (the download itself keeps them redacted).

Useful fields:

- `first_device_list_seconds` (gateway): time from opening the event stream to
  its first device list at startup.
- `versions` (gateway): `firmware`, `app` and `api` version from the gateway's
  `/system/info` (also written to the log at startup as
  `OPUS gateway versions: firmware=… app=… api=…`, and again when a version
  changes). It is read at startup and then every 30 minutes together with
  the device list refresh (a plain gateway read without radio traffic, never
  with the health probe). `receive_counter` (received telegrams) and
  `average_dbm` (mean signal strength) come from the same read, so they are as
  old as `info_read_at`. A field the gateway does not report stays empty.
  The sensor *Gateway processes not running* (disabled by default) counts
  processes explicitly marked active whose reported state is other than
  `running`. Its `processes` attribute includes entries with incomplete data.
- `connection` (gateway): `hostname`, `ipv4` and `ipv6` of the configured
  gateway address (IPv6 only if the host name has one), resolved when the download is made. Both are redacted when they have
  a value. An empty value means the name or address could not be resolved; that
  is no error.
- `stream` (gateway): facts about the event stream, read from the integration's
  memory (no request to the gateway):
  - `connected`: whether the stream is open now.
  - `framing_requested`: `line` (one document per line) or `plain` (the
    gateway refused the line request); empty before the first stream. It is
    the request the gateway accepted; firmware that ignores the parameter
    answers in the plain format anyway.
  - `attempts`: opened stream requests since the integration was loaded.
  - `connects` and `reconnects`: streams that delivered a document, and those
    after the first one. Many attempts with few connects point to a
    gateway or network that is often unreachable.
  - `limit_rejections`: stream requests the gateway refused because too many
    streams were open (HTTP 409, code 8700). The integration then waits about
    a minute before the next attempt and logs one warning. Other clients of
    the gateway may hold the streams.
  - `radio_queue_depth`: requests waiting for the gateway's radio queue at the
    moment of the download. Values above 0 for long are worth reporting.
  The counters start at 0 whenever the integration is reloaded.
- `radio_journal` (in the block of every device): what the integration sent to
  that device over the radio, from the last 300 requests of all devices
  together, oldest first. It is kept in memory only (empty after a reload or
  restart). Each entry has:
  - `seq`: a counter that orders the entries across devices.
  - `at`: when the request ended (UTC).
  - `request`: `command` (a state command), `status_query`,
    `configuration_write`, `configuration_read` (also the read-back after a
    write), `parameters_read`, `link_tables_read`,
    `link_table_capacity_read`, or `feedback`.
  - `priority`, `duration_ms` and `waited_ms` (time in the queue before the
    request was sent).
  - `values`: the keys and values that were sent. Text is shortened, nested
    values show their type.
  - `outcome`: `ok` (the gateway accepted the request), `deferred` (the gateway
    stored it for a sleeping device), `rejected` (with `gateway_status`, the
    optional `http_status` and the gateway's text in `message`), `timeout`,
    `connection_error`, `auth_rejected`, `cancelled` (the caller gave up while
    the request was in flight, so it may still have been sent) or `error`.
  - A `feedback` entry is written when a device reported a field that one of
    our commands was still waiting for (`fields`, `channel`).
  - A `reman_session` entry is written when the gateway reported the end of a
    remote management session with the device: `outcome` is `succeeded`,
    `failed`, `aborted` or `unknown` (a status the integration does not know),
    `dbm` the reported signal strength (empty when the gateway reported 0).

  `ok` only means that the gateway accepted the request; it is neither the
  stored value nor the device's state. A configuration write has two entries:
  the write and the read-back. If the write is `ok` and the read-back is
  `rejected` (for example `504`, no response from device), the value may have
  been stored. Nothing is repeated automatically. Requests that were not sent
  (gateway offline, device unknown, queued check dropped) have no entry.
- `last_vertical_movement_time` (covers): the last run duration the gateway
  reports. It is not a measurement of the travel: on 24 D2-05-02 blinds in one
  installation (firmware 1.21.30) it equalled the stored vertical movement time
  plus about 5 s on 20 of them, and a partial run did not change it. Two blinds
  reported 0 and one an older value.
- Calibration tip (vertical movement time): the stored time should equal the real
  moving time, ideally measured from the start of the movement. A value that is too
  large lengthens the blind's own run, the travel estimate and the last run time,
  and may delay reactions to a wall switch.
- `local_travel_times` (covers, per channel): seconds of a full run entered in
  Home Assistant for a blind that reports no travel time.
- `position_origin` (covers, per channel): `device list`, `reported`,
  `estimated`, `assumed` (the travel estimate ended without a report) or
  `restored` (last reported position after an unconfirmed command).
- The profile source of every D2-01 device (gateway profile or EEP table).

## Debug logging

For a one-off check use **Settings → Devices & services → Opus GreenNet Bridge
→ ⋮ → Enable debug logging**, reproduce the problem and disable it again to
download the log.

With debug logging every radio request writes one line, `OPUS radio request:
device=… request=… outcome=… gateway_status=… duration_ms=… values=…
message=…`, with the same content as a `radio_journal` entry, and a device
report that confirms a command writes `OPUS device … reported […]`. The
journal in the diagnostics download is filled without debug logging; the log
adds the exact time order with other messages.

Gateway messages in the radio journal and command errors replace the gateway's
EURID and known serial number with `<gateway-id>`. Setup warnings mask the
configured EURID. If the gateway reports a different EURID, the error shows
only its last four characters. Gateways before WebUI 2026 use the EURID as
their default password.

For persistent logging add to `configuration.yaml`:

```yaml
logger:
  default: info
  logs:
    custom_components.opus_greennet: debug
```

## Measuring update lag

With debug logging every applied telegram is logged as
`OPUS telegram/from <device> ... gateway_to_ha_ms=<n>`: the time from the
gateway's telegram timestamp until Home Assistant received it (clock offsets
between the two affect this value). Entity writes are logged as
`OPUS update latency entity_write` with the time since the telegram arrived.

Press a physical switch and compare both values. If `gateway_to_ha_ms` is
already high, the delay is in the gateway or the network.
