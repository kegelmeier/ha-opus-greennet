# OPUS EnOcean over IP REST protocol contract

This document describes the gateway interface the integration relies on and the
behaviour of the integration at that boundary. It replaces the MQTT contract of
versions up to 0.7 (see git history for `v0.7.0b1`). Entity identities, command
payloads and value validation are unchanged from that contract.

Verification legend: **[Code]** read from source, **[Test]** covered by tests,
**[HW]** observed on a real gateway (OPUS-GW v1.21.31, API 2.6.3.0, 65 devices),
**[Ref]** per vendor or EnOcean Alliance documentation, **[GW]** read from the
software, logs and recorded device lists of a gateway with firmware 1.21.30
(timestamps in some logs are inconsistent and are used with care),
**[Assumption]** not proven.

## 1. Transport

- Plain HTTP on port 8080, basic authentication. Vendor default user `admin`,
  password = gateway EURID in upper case. Wrong credentials: HTTP 401 with an
  empty body. **[HW][Code][Test]**
- **Gateway generation WebUI 2026** (entry key `generation` = `webui2026`; a
  missing key selects the earlier gateway generation): HTTPS on port 443, a
  self-signed certificate pinned by its SHA-256 fingerprint
  (`certificate_fingerprint`), user login and token. `GET /auth/setup-status`
  (no login) tells the generation apart. Source: vendor description of the
  ConfigTool. **[Ref][Code][Test]**
  - [Field report on v1.2.0](https://github.com/kegelmeier/ha-opus-greennet/issues/170#issuecomment-7823307187)
    confirmed migration from 8080 to 443, certificate pinning, login as
    Installateur, motion events, D2-01 switching and reconnection after a
    reboot. The [corrected report](https://github.com/kegelmeier/ha-opus-greennet/issues/170#issuecomment-7883529423) confirms firmware 2.1.002 and API 2.6.9.0 after the WebUI update.
    This report covers neither onboarding nor measurement corrections.
    The [Core API](https://docs.digital-concepts.eu/api/en/basis/index.html#get-apicoredevicesidkeyoverrides)
    documents no separate capability flag for the corrections endpoint.
    Keep the firmware check independent of WebUI detection and API version.
  - The MyOPUS app uses `POST /auth/login` with
    `{"username", "password"}` and answers `{"token": "..."}`; the token is sent
    as `Authorization: Bearer <token>`. The device and system routes are under
    `/api/core`. [MyOPUS protocol findings](https://github.com/kegelmeier/ha-opus-greennet/issues/170)
  - The [Core API](https://docs.digital-concepts.eu/api/en/basis/index.html)
    documents `/api/core/system/info` and `/api/core/system/uptime` for firmware
    2.1.002 and newer (§4.1). **[Ref]** If an earlier gateway
    reports that uptime is unsupported, setup continues and the health check
    uses `/api/core/system/info`. **[Code][Test]**
  - Token lifetime 30 days, extended by use (vendor text); the renewal is not
    known. The token is kept in memory only. HTTP 401 with a token: the token is
    dropped, the request is not repeated (`OpusTokenExpiredError`, a connection
    error); the next request logs in again. HTTP 403 on a Core request raises
    `OpusPermissionError` and keeps the token. A login
    answered 401/403: `OpusAuthError` (re-authentication). A different
    certificate: `OpusCertificateError` (an `OpusAuthError`), confirmed by the
    user in the flow before credentials are sent to it.
  - Roles: the REST documentation guarantees every call only for `admin`; the
    WebUI manual allows the Core API for Installateur or Administrator and the
    Base API for Administrator only. The integration uses only the Core API.
    See §14.3. **[Ref]**
- Every JSON answer carries `header.httpStatus`; `200` and `201` (SoftSmartAck)
  count as success. `201` means the gateway queued a state command until the
  sleeping device wakes up and fetches it: lights, switches and covers keep
  their reported state (no estimate, no travel estimate) and no status checks
  follow; the device's report arrives on the stream later. **[Ref][Code][Test]**
  Which devices answer `201` is unverified on hardware. Error answers carry `header.code` and `header.message`
  (e.g. 400 `no matching group found` for an unknown function, 500
  `internal error (java.lang.NullPointerException)` for an unknown device).
  `decode_response` rejects anything else; the gateway message becomes the
  `reason` of a `request_rejected` error. **[HW][Code][Test]**
- The HTTP status line is checked separately from `header.httpStatus`: both
  must report success. A non-2xx status line fails the request even if the
  body reports 200 (`reason` "HTTP status <h>, gateway status <g>");
  `OpusResponseError` carries `http_status` and `gateway_status`. Requests are
  never repeated. This includes aiohttp's own resend of idempotent methods
  after a broken connection: commands (`PUT`) and radio reads (timeout above
  the ordinary request bound) are not sent again, and a connection lost after
  the request was sent is reported like a timeout (`OpusTimeoutError`, outcome
  unknown). Ordinary reads (health probe, device list) keep aiohttp's single
  resend. **[Code][Test]**
- Shared Home Assistant aiohttp session (`async_get_clientsession`). Request
  bound 10 s (connect 10 s); ReCom requests 45 s. **[Code]**

## 2. Endpoints

| Method and path | Use | Notes |
|-----------------|-----|-------|
| `GET /system/info` | Config flow, setup, refresh every 30 min (with the device list; versions, `receiveCounter`, `averageDbm`) | `systemInfo.eurid` = EAG identifier; also version, serial number, base ID and the HomeKit setup code (redacted in diagnostics) **[HW]**. `systemInfo.temperatureSetpointLowerLimit` / `…UpperLimit` (numbers, left out when not set; REST API 4.1, firmware 2.1.002 or later) narrow the setpoint range of the heating zones; a refresh without a limit lifts it **[Ref][Code][Test]** |
| `GET /system/uptime` | Setup, health check every 60 s | `systemUptimeResponse.uptime` in seconds; a decrease means a gateway restart **[HW][Code][Test]** |
| `GET /devices` | Setup, device list refresh every 30 min | Same device objects as the stream snapshot **[HW]** |
| `GET /devices/stream` | Event stream | See §3 **[HW]** |
| `GET /devices/{id}` | Late discovery of a device that sends telegrams but was missing from the list | Retried at most once per hour per device; two at a time, at most 32 more wait **[Code][Test]** |
| `PUT /devices/{id}/state` | Commands, status queries | Body `{"state": {"functions": [...]}}`; answers in ~30 ms **[HW]** |
| `GET /devices?category=Heating` | Thorough backup | Query even if the device list appears to have no zones. A failure only leaves a gap when the list could include a zone, including unknown profiles or skipped entries. See [field reports](lessons-learned.md#thorough-backup-on-firmware-12131) **[Code][Test]** |
| `GET /devices/{id}` after failed radio reads | Thorough backup | For an actuator listed with `WrongSecureCode` and no successful parts, check the status once without radio. Only a matching device ID and another `WrongSecureCode` confirm the diagnosis. A timeout still stops further reads of that actuator **[Code][Test]** |
| `GET/PUT /devices/{id}/configuration` | Services (ReCom) | Several seconds over the radio (8 s observed) **[HW]**. A **text value** is accepted too (`{"key": "ledColor", "value": "green"}`), changed on the device and confirmed by reading back (`ledColor` on one D2-01-01, firmware 1.21.30) |
| `GET /devices/{id}/linkTablesMetadata` | Service (read only, on request) | `maxSize` and `currentLength` of `inbound` and `outbound` (REST API 1.0, section 5.5, firmware 2.1.002 or later) **[Ref]**; not yet read on a gateway. Other fields are ignored, a missing or invalid number keeps the known value. Section 5.5 names a radio read only for `linkTables` and says nothing for this path, so it is queued like a radio request with the ReCom timeout and never repeated. Refused before any request unless `systemInfo.version` names firmware 2.1.002 or newer **[Code][Test]** |
| `GET /devices/{id}/parameters` | Service (ReCom) | **[HW]** |
| `GET /devices/{id}/keyOverrides` | Service (read only, on request) | Object per measurement with `factor`, `offset`, `decimalPlaces`, `unit` (REST API 1.0, section 5.5, firmware 2.1.002 or later). Only these four fields with a value of the documented type are passed on; an invalid field is left out, a missing block reads as no corrections. Queued like a radio request with the ReCom timeout, because the documentation does not say whether the gateway asks the device. Firmware 1.21.30 answers HTTP 400 with code 2000 (unknown path) **[HW]**, so the action is refused before any request unless `systemInfo.version` names firmware 2.1.002 or newer (first three dotted numbers; no version, older or unknown means refused) **[Code][Test]**. `PUT` replaces the whole list and is not used **[Ref][Code][Test]** |
| `POST /system/receiveMode` | Buttons *Start learn mode* / *Stop learn mode*, firmware 1.21 or newer only, with write access | Body `{"receiveMode": "learnMode"}` or `"normalMode"` (no envelope, exact spelling), no `baseId`; the answer reports the mode now in force; learn mode ends after 180 s (REST API 4.1). Sent once, never repeated; only the answer to the newest request changes what is shown, and an answer arriving after unloading changes nothing **[Code][Test]**. On 1.21.30 `learnMode` and `normalMode` were each answered with HTTP 200 and the new mode, and `GET` read the same mode back; the end after 180 s was not observed **[HW]** |
| `PUT /devices/{id}/linkTables`, `POST /devices/{id}` with `friendlyId` and, before firmware 2.x, `deviceId` | Gateway restore of the backup page (administrator, write access, after a check) | Sent once, never repeated, then read back; the link table sent is the present one plus the saved links **[Code][Test]**. Firmware 1.21.30 answers a name without `deviceId` in the body with status 400 (`missing device ID`) and keeps room, settings and links when it is sent **[HW]**. On one D2-01-01 with firmware 1.21.30, `PUT linkTables` replaced each list (`inbound`, `outbound`) that was sent and kept one that was left out: an entry went away only with an explicit empty list **[HW]**. Link tables and names on 2.x **[Assumption]** |
| `GET /devices/{id}/linkTables` | Service (ReCom, read only) | Same structure as the `linkTables` block of the device object plus `lastUpdateTime`; `outbound` names the gateway itself **[HW]** |
| `DELETE /devices/{id}` | Separate opt-in after local removal | Warn about host deletion including all associated devices before the first confirmation. A 3804 stops the flow. Only a 3808 and a second confirmation permit `forceDelete=true` (REST API §5.4) **[Code][Test]** |
| `POST /devices` | Add by IoT label with write access on WebUI 2026 | Send once after checking a complete device list for the normalized ID, including devices awaiting adoption (REST API §5.4) **[Code][Test]** |
| `POST /devices/{id}` | Taking over a found device (Repairs, with write access and after the user submits the form) | Body `{"device": {"operable": true, "friendlyId": "<name>"}}` and nothing else (REST API 5.4: any other field is code 2005); sent once, never repeated; the `device` object of the answer is applied like a list entry **[Ref][Code][Test]**; on firmware 1.21.x **[Assumption]** |

Some gateways list their own EURID in the device inventory. Exclude that entry
from discovery, adoption and restore targets. For restore, compare device IDs
case-insensitively and require a matching, well-formed EEP. A single-device
reply must identify the requested device before planning writes or confirming
them. A different ID must never redirect a write. **[Code][Test]**

The device object of `GET /devices` and of the stream snapshot carries the same
`linkTables` block for actuators (37 of them in the recorded list), without a
radio request; sensors list an empty object **[HW]**. The integration keeps
only the wall switch entries and their parameters as text (`LinkTables`
model, `protocol.link_tables`). An empty object or a missing block means
"not read" and never replaces a known table (missing fields are no deletion);
a table with an `outbound` side and no `inbound` list is a read table with no
wall switch (0 links). That the gateway omits an empty `inbound` list is
inferred from the recorded list, not from documentation **[HW][Test]**. The
gateway's own address is masked (`gateway`) in the service response, and the
diagnostics download redacts all device addresses **[Code][Test]**.

Device identifiers are URL-quoted. An identifier has eight hexadecimal digits
**[HW]**. Lists, device objects, telegrams and link tables with anything but 1 to
32 letters and digits as `deviceId` are ignored **[Code][Test]**.

## 3. Event stream

`GET /devices/stream` keeps the response open. The gateway writes
pretty-printed JSON documents back to back without delimiters
(`JsonDocumentSplitter` cuts them by tracking nesting and strings; maximum
8 MB per document, also for a document that arrives complete in one chunk).
**[HW][Code][Test]**

1. The first document is always the complete device list
   (`header.content = "devices"`). It is applied as authoritative state: every
   new stream is a full resynchronisation. **[HW][Code][Test]** At setup it
   is the only state snapshot (stream first): setup reads `/system/info` and
   `/system/uptime`, opens the stream and waits up to 30 s for this list
   (`FIRST_DEVICE_LIST_TIMEOUT`); without it, or when the first attempt fails
   or ends before it, setup raises `ConfigEntryNotReady` (401/403 →
   `ConfigEntryAuthFailed`). Measured on OPUS-IQ-DOT 1.21.30 with 53 devices:
   0.076 s; diagnostics show `gateway.first_device_list_seconds`.
   **[HW][Code][Test]**
   The streamed list carries states and battery but **no `configuration`
   block** (cover movement and rotation times). Setup therefore reads
   `GET /devices` once right after the first list, non-authoritatively
   (configuration and battery only). **[HW][Code][Test]**
   A list is applied in parts of 20 devices and the event loop gets a turn after
   10 ms of work; the next document waits until the whole list is applied. At most
   2000 devices that are not registered yet are added (`MAX_DEVICES`), with a
   repair notice beyond that **[Code][Test]**.
2. Then one document per telegram (`header.content = "telegram"`) with
   `telegram.deviceId`, `friendlyId`, `timestamp`, `direction` (`from` = device
   report, `to` = command sent by the gateway), `functions` (list; per-function
   `channel` on multi-channel actuators) and `telegramInfo` (`dbm`, `rorg`,
   `data`, `status`). **[HW]**
   **Framing (phase 3).** The client requests
   `?delimited=newLine&output=singleLine&duplicates=true` (`duplicates`: see
   section 13.2). `delimited=newLine` alone was
   verified on OPUS-IQ-DOT 1.21.30 (one document per line, CRLF terminator,
   device list about 90 KB instead of 150 KB, same telegram fields; hardware
   evidence of phase 2) **[HW]**. The gateway REST API documentation (section
   5.7, firmware 2.1.002 and later) pairs `delimited=newLine` with
   `output=singleLine`; its default is `output=formatted`. Whether 1.21.x
   accepts the added `output` and how 2.x frames `output=formatted` is not
   verified on hardware. `direction` and `levelOfDetail` are not requested:
   `direction=from` is not proven to keep the needed directions,
   `levelOfDetail=high` is an open candidate. Firmware that ignores the
   parameters answers in the legacy or pretty-printed format;
   the same splitter reads both (blank lines, LF/CRLF and a last document
   without terminator are accepted). Any status other than 200 on the request
   with the parameter (except 401/403, 429 and the stream limit 409 with code 8700) gets one plain request in the
   same attempt; the plain stream is kept once it delivered a document.
   Timeouts and connection errors never switch. A gateway restart (falling uptime) offers the parameter
   again. A stream that ends inside a document raises
   `OpusResponseError` instead of ending silently. The splitter holds at most
   one unfinished document (8 MB) plus the documents of one network chunk.
   **[Code][Test]**; behaviour on firmware other than 1.21.30 is not verified.
3. Observed behaviour **[HW]**:
   - without `duplicates=true`, status replies that do not change state are not
     streamed (the gateway's own HomeKit status sweeps then appear only as `to`
     "query status" telegrams);
   - dimmers report an interim `dimValue: "invalid"` before the final value;
   - rocker telegrams of actuators with integrated rockers (`buttonA0`
     `pressed`/`released`) are streamed;
   - battery level is not streamed; it comes from the device list
     (`"batteryLevel": "96%"`).
   - Two parallel stream clients are served independently.
6. One reader per entry. Every started reader gets a new connection
   generation; a reader replaced by a restart applies no further document,
   changes no availability and closes its response at once
   (`contextlib.aclosing`). **[Code][Test]**
7. The 30 min device list never replaces the signal strength or last-seen
   time of a telegram received after its request started; stream snapshots
   are ordered with the telegrams and always apply. **[Code][Test]**
4. `content = "device"` (a single device object) is applied like a device list
   entry; other content types are ignored with a debug log. **[Code][Test]**
   A device object with `"deleted": true` (REST API 5.7, firmware 2.1.002 or
   newer) carries no state and is not applied: the device becomes unavailable
   and a repair notice explains the deletion. Registry entries, unique IDs and
   entity IDs stay; only **Delete** in Home Assistant removes them. A missing
   or false `deleted` changes nothing. A later device object or device list
   for the same ID restores availability after applying the new readings.
   The integration cancels queued commands on deletion and does not replay
   pre-deletion values when the device returns. A periodic list requested
   before the deletion cannot bring it back. **[Code][Test]**
5. Silent streams are reopened after 15 minutes without data (aiohttp
   `sock_read`); the reopened stream resynchronises. **[Code][Test]**
   TCP keepalive on the stream socket (60 s idle, then 3 probes 10 s apart)
   ends a connection that is silently dropped on the way after about 90 s; it
   is reopened like any lost stream. A proxy that accepts the connection
   itself or a hanging gateway process still acknowledges TCP: there the
   15 minutes apply. Where the platform lacks the options, too.
   **[Code][Test]** In one 30 s observation on firmware 1.21.30 the gateway
   sent nothing between documents (longest silence 14 s) **[HW]**; whether it
   sends anything during longer silence is not known.

## 4. Availability (A1–A3 of the former contract, adapted)

- `coordinator.available` = not unloaded and gateway available; every entity
  mirrors it, except entities of a device the gateway reported as deleted
  (§3, item 4), which stay unavailable. **[Code][Test]**
- Available after a successful setup and whenever a stream connects.
- Unavailable when a stream connection attempt fails, the health check fails,
  or the credentials are rejected. A stream that ends after it connected does
  not make the gateway unavailable. Every stream end is followed by a pause:
  nominal 1, 2, 4, 8, 16, 32, 60 s (bounded exponential), each lengthened by a
  random 0–25 % (jitter). A stream that ended within 10 s of its first
  document counts as a failed attempt; only a stream open for at least 10 s
  resets the schedule. Rejected credentials end the reader without another
  attempt. **[Code][Test]**
- A stream must deliver its first document within 30 s, otherwise the attempt
  failed. **[Code][Test]**
- Before every stream after the first one of a setup, `GET /system/info` tells
  whether the same gateway still answers. With another EURID no stream is opened
  and the devices stay unavailable; a gateway that names no EURID passes, as at
  setup. **[Code][Test]**
- A failed health check also replaces the stream (it may be half open towards
  a rebooting gateway); a falling uptime replaces the stream as well.
  **[Code][Test]**
- Becoming unavailable discards background work (cover estimates,
  reconciliation timers and queued checks). **[Code][Test]**
- HTTP 401 at runtime (stream, health check or request): unavailable, one
  reauthentication flow, no further stream attempts until reload. **[Code][Test]**

## 5. Requests

- One radio request (`PUT …/state`, ReCom) in flight at a time
  (`PriorityLock`): commands (0) before queries (10) before background status
  checks (20), FIFO within a priority. Among commands a Stop goes first, then a
  blockage (`block`). Fully opening a blind (`position` 0), which can be for the
  wind or a door, takes the turn of a waiting movement (`position` or `angle`);
  switches, dimmers, heating and locks keep theirs. None overtakes an earlier
  command for the same device: that one moves up with it. System and device-list
  reads bypass the queue. **[Code][Test]**
- A command that waited more than 8 seconds behind something else than commands
  is not sent if a newer one for the same output waits and leaves nothing of it;
  the newer one is sent however long it waited. A position with an angle or a
  reference run is only replaced by one that sets these too. Stop, blockage,
  fully opening a blind and the answer of an AutoLock handle are never replaced. **[Code][Test]**
- A queued background status check is dropped before sending if feedback or a
  newer command made it unnecessary (`superseded`). **[Code][Test]**
- A rejected repeat of an accepted blind movement preserves the original
  status checks. Rejecting a command on another channel also leaves those
  checks intact. **[Code][Test]**
- A delayed status check whose timer fires while the previous check of the
  same channel is in flight is sent after that one; it is not lost.
  **[Code][Test]**
- Error mapping: gateway error status → `request_rejected` (and
  `device.last_command_error`); timeout after sending → `request_timeout`
  (outcome unknown, no availability change); connection failure →
  `gateway_unavailable`; removed device or unload → `request_cancelled`.
  **[Code][Test]**
- HTTP request/response pairs are correlated by the connection; the former MQTT
  limitation of answers without request IDs no longer exists. **[Code]**

## 6. Command payloads (wire values, unchanged)

Format `{"state": {"functions": functions}}`; values are always strings.

| Action | functions |
|--------|-----------|
| Switch on/off | `[{"key": "switch", "value": "on"/"off"}]` |
| Dimmer on without brightness | `[{"key": "dimValue", "value": str(b)}, ramping]`; `b` is the current brightness when the dimmer is on, otherwise the last reported brightness above 0, `100` without one |
| Dimmer off | `[{"key": "dimValue", "value": "0"}, ramping]` |
| Dimmer brightness | `[{"key": "dimValue", "value": str(max(1, round(brightness_to_value((1, 100), b))))}, ramping]`; HA brightness 0 → off |

`ramping` is sent to D2-01 dimmers only: `{"key": "rampingMode", "value": "switch"}`
(new value at once, as Apple HomeKit commands do), or `"rampingTime1"` (the
dimmer's own configured fade) when the action has a `transition`. Without it the
gateway uses `rampingTime1`, a slow fade on many dimmers. The key is not part of
other dimmer profiles (A5-38-08), which the gateway would reject. **[HW]**
| Cover open / close | `position` `"0"` / `"100"` (OPUS 0 = open, 100 = closed) |
| Cover position | `position` `str(100 - ha_position)` |
| Cover tilt | `angle` `str(ha_tilt)` (not inverted) |
| Cover stop | `[{"key": "stop", "value": "true"}]` |
| Status query | `[{"key": "query", "value": "status"}]` |
| HeatArea setpoint | `[{"key": "temperatureSetpoint", "value": str(temperature)}]` |
| HeatArea off / on | `heaterMode` `off`; on: D1-4B-06 `on`, D1-4B-05/07 `heating` |

Channel selector: `{"key": "channel", "value": str(channel)}` is prepended when
`channel > 0` or the device has more than one channel; climate commands never
send it. **[Code][Test]**

Received channel indexes are accepted from 0 to 31 (`MAX_CHANNEL_ID`, the
range of the five-bit EEP channel field). A larger index, in a channel
selector or on a single function, is treated like a malformed selector: the
functions are dropped and no channel is created. The same goes for a telegram
whose selector has no value, if the device has several channels; for a device
with one channel it means that channel. **[Code][Test]**

## 7. Device list and telegram semantics

- Device list entries: state from `states` (list of `{key, value, channel?}`),
  RWM `transmitModes` value slots (index 0 `smokeAlarm`, 1 `batteryLow`),
  `batteryLevel`, and cover movement times from
  `configuration.parameters` (`verticalMovementTime`, `rotationTime`). Button
  keys in a device list are never events. **[Code][Test]**
- The periodic refresh applies only configuration and battery values plus
  metadata (`dbm`, `lastSeen` kept when missing); live state stays with the
  stream. **[Code][Test]**
- `from` telegrams are device feedback: they confirm pending fields per channel,
  end cover travel estimates on position feedback and clear
  `last_command_error` on operational feedback. **[Code][Test]**
- `to` telegrams of other controllers are applied optimistically (state keys,
  `channel`, `stop` only; `query` is ignored), start cover travel estimates
  (`repositioning` selects the way of a reference run; it is not stored and not
  compared for the echo below) and schedule status checks after 5 and 20 s (covers: 10 and 20 s after the
  estimate). While this integration's own command to a device awaits its
  acknowledgement, `to` telegrams for that device are ignored; within 2 s after
  the acknowledgement, a `to` telegram with the same target state (channel,
  key and value) is recognised as the echo of that command and ignored as
  well (the gateway's echo was observed ~40 ms after its HTTP answer).
  **[HW][Code][Test]**
- Value validation per key is unchanged (see `EnOceanDevice.update_from_telegram`
  and the former contract §4). **[Code][Test]**
- A device list updates a known device object in place
  (`EnOceanDevice.apply_listed_metadata`, REST phase 02): only the list
  metadata (`LISTED_METADATA_FIELDS`) is replaced; channels, the last command
  error and update timestamps stay. **[Code][Test]**
- `configuration.parameters` key `lastVerticalMovementTime` (duration of the
  last vertical run, seconds) is kept per device and channel and shown in
  diagnostics as `last_vertical_movement_time`. It is never used for
  estimates, timers or queries and causes no request. Present only in
  `GET /devices`, not in the streamed list. The key exists in the parameter
  catalog (`GET /devices/{id}/parameters`, 0 to 655.35 s, step 0.01) and in the
  configuration of a D2-05-02 on the maintainer's gateway (firmware 1.21.30).
  **[HW][Upstream note][Code][Test]**
- Diagnostics show per cover channel `position_origin`: `device list`,
  `reported` (device report or `device` document), `estimated` (foreign
  command, entity estimate after an acknowledgement, or the interpolated
  position after Stop), `assumed` (travel
  estimate ended after movement time + 5 s without a report) or `restored`
  (last reported position after a command without a report: 30 s after the
  travel estimate, 120 s after the command without a movement time or after
  an acknowledged Stop). `unknown`
  changes neither the position nor its origin. **[Code][Test]**
- Unconfirmed `dimValue` estimates (from entity commands or foreign `to`
  telegrams) expire 30 s after the command, restoring the last reported
  brightness and on/off state and logging a warning; valid `dimValue` feedback
  on the channel confirms the command and cancels the expiry timer, and a
  gateway outage or device removal clears the estimate without sending
  anything. A newer switch report takes precedence for on/off state even
  when brightness is still unconfirmed. When commands overlap, only the
  most recent command can revert the on/off estimate. **[Code][Test]**
- The brightness restored by switching on (`last_reported_brightness`, per
  channel) comes from `dimValue` feedback and the device list only. Estimates,
  their expiry and a reported 0 leave it unchanged. It is kept in memory and not
  across a restart of Home Assistant. **[Code][Test]**

## 8. Entity inventory and identities (A5, unchanged)

Device identifier `(opus_greennet, "<EAG>_<DEV>")`, gateway
`(opus_greennet, "<EAG>")`; entity unique IDs unchanged (`<EAG>_<DEV>`,
`<EAG>_<DEV>_ch<n>`, `<EAG>_<DEV>_<suffix>`). Verified on a real installation:
the REST integration creates exactly the 138 unique IDs that the MQTT version
had registered. **[HW][Test]**

## 9. Configuration entry

- Data: `eag_id`, `host`, `port`, `username`, `password`. Unique ID: EAG ID.
  **[Code][Test]**
- Entries of the former MQTT transport contain only `eag_id`. Their setup raises
  `ConfigEntryAuthFailed` (`gateway_address_required`); the reauthentication
  flow asks for the address and keeps entry, devices and entities. An address
  that was only announced is suggested with a warning and never stored before
  the gateway answered there as the configured one. **[Code][Test]**
- Reauthentication and reconfiguration reject an address that answers with a
  different EURID (`wrong_gateway`); setup does the same for a stored address.
  **[Code][Test]**
- A gateway before WebUI 2026 has no TLS (plain HTTP, basic authentication), so
  credentials are sent only to the local network (the same allowlist applies to
  WebUI 2026 gateways). `discovery.LOCAL_NETWORKS` is an allowlist
  (RFC 1918, link-local, loopback, `100.64.0.0/10`, `fc00::/7`), extended by
  the networks of Home Assistant's enabled adapters (`network` integration),
  so an on-link global IPv6 address counts as local. Host names are resolved
  with Home Assistant's shared session, like the connection. The config flow (user, reauth, reconfigure) refuses an
  address outside it (`host_not_local`) and judges a host name by **all** its
  addresses; a name that does not resolve is `cannot_connect`. A zeroconf
  announcement or mDNS search result outside it is ignored
  (`not_local_address`), so stored or default credentials are never tried on it.
  Entries stored with a public IP address still set up, log a warning and show
  the repair notice. A host name of an entry of the earlier generation is judged
  again at every setup and with every new connection, by **all** the addresses
  it resolves to then. The connection uses only the local ones
  (`async_get_basic_session`); without one it fails before anything is sent. A
  name that does not resolve (or not within `RESOLVE_HOST_SECONDS`) raises no
  notice **[Code][Test]**.
- The config flow never sends credentials in clear text to a TLS service. The
  ports 443 and the port of a configured WebUI 2026 gateway are not tried over
  plain HTTP. Manual setup checks `GET /auth/setup-status` without
  credentials on port 443 for default port 8080, or on the custom port entered
  and then on 443. Ambiguous HTTPS replies stop the flow, except on 443 behind
  a custom port that speaks plain HTTP. A user name or password that has not
  gone unencrypted before is sent over plain HTTP only after a dialog that
  names the address (`unencrypted_new`). Legacy entries require confirmation
  before using an address announced over mDNS, and their stored password is
  not sent to one where a WebUI 2026 gateway answers **[Code][Test]**.
- A gateway at a new address that reports the EURID of an entry pinned to
  another certificate replaces address and certificate only after a dialog of
  its own (`certificate_known`) **[Code][Test]**.
- A running entry of the earlier generation whose gateway fails three health
  probes in a row is asked, at most every ten minutes, whether a WebUI 2026
  gateway answers at its address (`GET /auth/setup-status`, certificate
  handshake: no credentials, no radio request). If so, the entry asks for a
  login (reauthentication) and its stream stops; a gateway that only restarts
  and answers again is left alone **[Code][Test]**.

## 10. Services (public, unchanged)

`opus_greennet.get_device_configuration` (response only),
`opus_greennet.get_device_link_table_capacity` (response only, read only),
`opus_greennet.set_device_configuration`, `opus_greennet.get_device_parameters`
(response only), `opus_greennet.get_device_link_tables` (response only; the
gateway's own EURID in the answer is replaced by `gateway`, and no write action
exists **[Code][Test]**), `opus_greennet.get_device_measurement_corrections`
(response only, read only), `opus_greennet.reload_entry`. All are admin services with an
optional `config_entry_id`. `set_device_configuration` refuses a body that is
not encodable JSON, nested deeper than 16 levels or larger than 64 KiB with the
translated error `invalid_configuration` before any request is queued
(`wire.json_body_problem`); the schema of the document is not known and not
checked **[Code][Test]**.

## 11. Dispatcher signals (internal, unchanged)

`opus_greennet_device_discovered_<EAG>` (payload: device),
`opus_greennet_device_state_update_<EAG>_<DEV>` (payload: device),
`opus_greennet_availability_update_<EAG>` (no payload),
`opus_greennet_device_removed_<EAG>` (payload: `device_id`),
`opus_greennet_learn_mode_update_<EAG>` (no payload).

## 12. Not verified on hardware

- Climate (HeatArea), RWM, SMS, HOPPE handles, contacts, temperature/humidity
  sensors and stand-alone rocker switches: not present on the test
  installation; covered by tests with the documented payloads.
- `content = "device"` documents on the stream: now documented for firmware
  2.1.002 and later (REST documentation 5.7): the gateway sends one when a
  device is created, changed or deleted, and a deleted device carries
  `"deleted": true`. **[Ref]** Not observed on firmware 1.21.x. The
  integration handles `deleted: true` as a removal notice and preserves
  the local device and its entity IDs (§3). **[Code][Test]**
- Taking over a found device (`POST /devices/{id}` with `operable: true`): taken
  from the REST API documentation for firmware 2.1.002 or newer; whether
  firmware 1.21.x reports found devices with `operable: false` and accepts the
  request is open.
- Text writes of `operationMode`, `functionExternalInput`, `functionRockerA/B`
  and `ledChannel`, a text write on other device types, and the answer to an
  invalid text value (only `ledColor` on one D2-01-01 was verified).

## 13. Findings from a gateway (firmware 1.21.30)

Source: the software (`core` 1.21.30), logs and recorded device lists of a
gateway, marked **[GW]**; observations on a running installation are marked
**[HW]**. Gateway texts and device data are treated as untrusted data.
No credentials, device addresses or serial numbers belong in this document.

### 13.1 Daily restart and remote pass

- The gateway reboots itself once a day from a scheduled job at a fixed time
  of day; a marker file on the gateway switches the reboot off. After the start
  it runs a remote workflow for every device (a few dozen devices), a few
  minutes in total: ReMan ping threshold, unlock, metadata query, ReCom
  version, device configuration, inbound and outbound link tables and repeater
  state, then ReMan lock. The gateway thereby refreshes its configuration cache
  (`configuration.lastUpdateTime`) itself every night. During the pass the log
  repeatedly shows `stream closed (Connection reset by peer)`, `remote
  timeout` and `Failed to update remote information`. **[GW]**
- Time of day. Logs from 2023 to mid 2025 place the restart between 03:00 and
  04:00 local time (shifted by the clock change in spring and autumn).
  **[GW]** On one installation with firmware 1.21.30 the gateway entities
  were unavailable every night at about the same time between 04:00 and 05:00
  CET for about five minutes (several consecutive nights observed); the uptime
  then starts again and the telegram counter falls back. **[HW]**
- **[Assumption]** The scheduler now runs in UTC instead of local time. The
  logs end before the change, so a changed fixed offset cannot be excluded.
- Integration behaviour (unchanged): the 60 s health check marks the gateway
  unavailable, the stream is reopened with the bounded back-off of section 4
  and a falling uptime replaces the stream. No request is repeated and no
  command is replayed after the outage. **[Code][Test]**

### 13.2 Stream query parameters and `duplicates`

- Parameter names (`RequestParameters` of the gateway): `direction`
  (`from`, `to`, `both`), `delimited` (`length`, `lengthBytes`,
  `lengthCharacters`, `newLine`, `emptyLine`), `output` (`formatted`,
  `singleLine`), `duplicates` (`true`, `false`), `levelOfDetail` (`full`,
  `high`, `medium`, `low`, `minimal`), `id`; for `/devices` `category`. Further
  names in the same class: `refresh`, `status`, `forceDelete`, `baseId`, `eep`,
  `variation`, `version`, `organisation`. **[GW]** The integration sends
  `forceDelete=true` only on `DELETE /devices/{id}`, after the gateway refused
  the deletion with code 3808 and the user confirmed a second time (gateway
  REST API 5.4). **[Code][Test]**
- The help text of the gateway lists `duplicates` as `false`/`true` without a
  default. The code reads it with the default `false`
  (`getParameterBooleanValue("duplicates", false, ...)` in `DevicesHandler`).
  **[GW]**
- With the default `false`, firmware 1.21.31 leaves out a report that repeats
  the known value: the answer of a resting D2-05-02 blind to a status query
  arrived only on a parallel stream with `duplicates=true` (issues #187 and
  #202). A report after an interim `unknown` counts as a change and arrives on
  both. **[HW]**
- The integration sets `duplicates=true`, so that a status query can correct
  the state after a missed command. It does not set `direction` or
  `levelOfDetail`. **[Code][Test]**
- Repeated identical button presses arrive one by one with the default `false`
  (firmware 1.21.30, button event entities over several days). **[HW]**
  Identical button telegrams may be separate events, so the integration does
  not filter them.
- `duplicates=true` does not repeat button telegrams: on firmware 1.21.31 both
  streams, read in parallel, delivered the same 130 events in the same order,
  among them 38 `pressed` and 38 `released` of four F6-02-01 rockers (short,
  rapid and held presses, one release received through a repeater). **[HW]**
  Other firmware was not tested.
- A Becker D2-05-02 motor that is moving reports `unknown` once and then
  answers a status query with its **target**, 16 to 18 s before it arrives
  (firmware 1.21.31, two full runs, issue #187). The answer shows that the
  command was received, not that the blind arrived, and it ends the movement
  estimate early. The integration's own checks run after the estimated travel;
  without a travel time the first one runs 5 s after the command. **[HW]**

### 13.3 `transmitModes` per function

- The device list carries `transmitModes` per function key, with the switches
  `transmitOnConnect`, `transmitOnEvent` and `transmitOnDuplicate`. In more
  than a hundred recorded device lists every button key (`buttonA0` to
  `buttonD0`, `buttonAI` to `buttonDI`, `multipleButtons`) has
  `transmitOnDuplicate` = `true` (`transmitOnConnect` `false`,
  `transmitOnEvent` `true`); `handle` and `occupancyButton` have
  `transmitOnDuplicate` = `false`. **[GW]**
- The profiles define these switches per function (their values are not
  readable in the gateway software). **[Assumption]** Whether and how the stream applies them, and how
  they relate to the `duplicates` parameter, is not proven.
- The integration reads state from `transmitModes` only for the two RWM value
  slots (section 7, `protocol.rwm_transmit_modes`). The switches are shown read
  only as a diagnostic sensor and in the diagnostics download
  (`protocol.transmit_modes`); they never influence events or state. A missing
  switch stays unknown, and a list without switches keeps the known ones.
  **[Code][Test]**
- The vendor's REST documentation (firmware 2.1.002 or newer, sections 5.4 and
  5.5) lists the same three Boolean switches in the device object without
  explaining them. When writing, a missing switch counts as `false`; the
  integration never writes them.

### 13.4 `deviceHealth`

- `deviceHealth` (values `Warning`, `Critical`, `Off`) appears in the gateway's
  `Handle device` log messages. In all of the several hundred such
  messages it is `Off`, so it carries no usable signal there. **[GW]**
- **[Assumption]** Its behaviour on other installations with firmware 1.21.30
  is not known.
- The integration does not read `deviceHealth`. **[Code]**

## 14. Vendor documentation (WebUI 2026)

### 14.1 Sources and scope

- WebUI manual "WebUI 2026", version 1.0 (OPUS and DC Business, each for CM4
  and Pi 3; the four editions agree on everything cited here, section
  numbers below are those of the OPUS edition), and "Gateway REST API",
  version 1.0. Both are published online at
  <https://enocean-gateway.eu/images/documents/Documentation/de/index.html>
  (REST API: `…/Documentation/api/de/basis/index.html`). **[Ref]**
- The REST documentation applies to gateway firmware **2.1.002 or later**. For
  older firmware it states that status codes, field names and single paths may
  differ. Everything in this section is therefore **[Assumption]** for firmware
  1.21.x until it is observed there. Where this section and §1 to §13 differ,
  §1 to §13 describe what the integration does today.
- The Core API (`/api/core`: devices, profiles, system information, uptime,
  receive mode) is the part the integration uses. The Base API (`/api/base`:
  network, radio, settings, services, release, reboot, reset) is not used.
  **[Ref][Code]**

### 14.2 Login and error codes

- `POST /auth/login` with `{"username", "password"}` answers
  `{"role", "token"}`. The token is sent as `Authorization: Bearer <token>`,
  is valid for 30 days and is extended by every use. `POST /auth/logout` with
  the bearer header makes it invalid. (REST 2.1 to 2.3) **[Ref]**
- Documented login and access errors (REST 2.4) **[Ref]**:

  | HTTP | Code | Meaning |
  |------|------|---------|
  | 400 | `INVALID_PASSWORD` | Password missing |
  | 401 | `INVALID_CREDENTIALS` | Wrong user or password; also any API call without a valid token |
  | 403 | (none) | API call without sufficient rights; the body is not in the API format |
  | 409 | `SETUP_REQUIRED` | The gateway is not set up yet |
  | 429 | `RATE_LIMITED` | Too many attempts; `retryAfter` in the body and the `Retry-After` header |
  | 503 | `BACKEND_UNAVAILABLE` | The gateway is starting |

- The WebUI manual (section 7; DC Business section 6) limits login attempts
  to five per minute and address, plus a limit per user. Browser sessions
  last 8 hours, app tokens 30 days; sessions can be ended one by one in the
  WebUI. **[Ref]**
- Login 401/403 requires reauthentication. A 409 asks the user to finish
  gateway setup and a 503 indicates startup. A 429 delays new login attempts
  to the same host and port across validation and setup retries for the
  lifetime of Home Assistant. Each client owns its own token. A Core API 403
  reports insufficient permissions. Validation, unload and shutdown end
  authenticated sessions with a best-effort logout. Failed commands are
  never replayed. **[Code][Test]**

### 14.3 Roles

- REST 2.5: every call of the REST documentation is possible with the role
  `admin`; which calls other roles may use "is still to be defined". **[Ref]**
- WebUI manual 2.4 names the roles Administrator, Installateur, Verwalter and
  Basic User (end customer); the rights matrix can be adjusted. What each role
  sees in the WebUI differs between the OPUS and DC Business editions. Both
  give the same API rights (manual section 6, DC Business section 5): Core API
  for Installateur or Administrator, Base API for Administrator only.
  **[Ref]**
- **[Assumption]** The exact `role` values of the login answer for roles other
  than `admin`, and whether an adjusted rights matrix changes the Core API
  access, are not documented.

### 14.4 Legacy ports 8080 and 8099

- Before WebUI 2026 the Core API (port 8080) and the Base API (port 8099) were
  reachable directly over HTTP. With WebUI 2026 both run behind the WebUI
  (HTTPS on port 443, user login). On the same gateway, paths, parameters and
  answers stay the same behind the prefix; only address and login change
  (manual). This does not cover older firmware (see §14.1). The ports 8080 and 8099 stay
  reachable for a transition period, can be switched on and off under
  Admin → APIs, and are removed with the next update (WebUI manual,
  section 6; DC Business section 5). No firmware version or date is given.
  **[Ref]**
- Integration today: an entry of the earlier generation keeps using HTTP on
  its stored port. When that port stops answering, the health probe fails and
  the entry checks for a WebUI 2026 gateway at the same address (§9, last
  item); nothing is switched over without the user. **[Code][Test]**

### 14.5 Open ports

- WebUI manual, section 7 (DC Business section 6): reachable in the local
  network are 443 (WebUI),
  80 (information page for the certificate download), 8086 (InfluxDB, behind
  the WebUI login), 1883 and 9001 (MQTT), 22222 (host maintenance) and the
  SimpleAPI port (7070 or 9090) only while it is switched on. The gateway
  firewall blocks the internal Core, Base and database ports at start (DC
  Business also Node-RED and Grafana).
  **[Ref]**
- The integration needs only TCP 443 or the entered port (WebUI 2026) or the
  configured HTTP port (earlier generation, 8080 by default) from Home
  Assistant to the gateway, plus mDNS (UDP 5353) for discovery. An entry on
  the default port 8080 also probes 443 when it looks for a WebUI 2026
  gateway (`discovery.async_detect_webui_2026`). **[Code]**

### 14.6 Endpoints the integration never calls

These calls change the gateway, restart it or start radio traffic for every
device. The integration does not send them, and a change that adds one needs
its own decision. Paths as in the REST documentation (firmware 2.1.002+); on
earlier firmware the same routes without the prefix are avoided as well
(design decision). **[Ref][Code]**

| Call | Effect (REST documentation) |
|------|-----------------------------|
| `/api/base/system/reboot` | Restarts the gateway at once. A `GET` on this path restarts it too |
| `/api/base/system/reset` | Resets user devices, HomeKit or Alexa data |
| `/api/base/system/factoryReset` | Factory reset (needs the serial number and the reset button) |
| `PUT /api/core/system/radio/baseId` | Writes to the EnOcean chip and restarts the gateway |
| `GET /api/core/devices?refresh=true` | Reads every directly reachable device again over the radio |
| `POST /api/base/system/processes` | Switches or restarts gateway processes |
| `POST /api/base/system/config/…` | Changes gateway settings |
| Network and radio writes of the Base API | Restart the gateway, the WLAN interface or services |
| `PUT /api/core/devices/discover` | Starts a device search |

Further documented writes (`learnIn`, measurement corrections) are not used either. Link
tables are written only by the gateway restore (section 2).
`GET /api/base/system/release/status` returns only a result code, not a
version, so it is no basis for a firmware check. **[Ref][Code]**
