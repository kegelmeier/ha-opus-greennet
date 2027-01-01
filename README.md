<div align="center">

<img src="https://raw.githubusercontent.com/kegelmeier/ha-opus-greennet/main/custom_components/opus_greennet/brand/logo.png" alt="Opus GreenNet Bridge" width="180">

# Opus GreenNet Bridge

Local Home Assistant integration for **OPUS greenNet** EnOcean smart homes.
Works with both OPUS gateways, the black **OPUS greenNet gateway** and the newer
**OPUS IQ-DOT**, connected directly to their EnOcean over IP REST API.

[![Home Assistant Marketplace][marketplace-shield]][marketplace-repo]
[![GitHub Release][release-shield]][releases]
[![License][license-shield]][license]
![HA Min Version][ha-shield]

[![Open in the Marketplace][marketplace-repo-badge]][marketplace-repo]

</div>

> [!NOTE]
> **Version 1.0 connects to the gateway directly over its REST API** instead of
> MQTT. Updating from 0.x keeps all devices and entities; see
> [Upgrading](docs/upgrading.md). v0.8.0 stays available as the last MQTT
> release.

## Features

- **Local and fast.** One event stream from the gateway delivers every telegram
  within a fraction of a second, including wall switches, rocker presses and
  commands from the OPUS app or HomeKit. No cloud, no MQTT broker.
- **Automatic discovery** of the gateway in the local network and of all
  devices paired with it; newly paired devices appear without a restart.
  Devices the gateway has only found but not yet taken over are left out;
  each one appears under Repairs and can be taken over from there after a
  confirmation.
  Upgrades from the MQTT versions find the gateway on their own.
- **Lights, switches, blinds, heating areas, sensors and window handles**, with
  per-button rocker events for automations.
- **Reliable commands.** Every command waits for the gateway's acknowledgement
  and is confirmed with status checks.
- **Recovers on its own** after network outages or gateway restarts and
  resynchronises every device.
- **Diagnostics** with redacted downloads, plus actions for device
  configuration (ReCom) and [on-demand status queries](docs/examples.md#request-a-device-status-update).
- **Gateway backup and restore.** Administrators can save encrypted backups
  and preview changes. Writing names, settings and links back to a device
  requires write access and confirmation. Start with **Thorough backup** off
  to avoid extra radio traffic. See the [backup page](docs/backup-page.md).
- **Backup of what Home Assistant keeps around your devices:** names, areas,
  helpers, automations and dashboards, for when the gateway entry was deleted.
- **Undo for both.** The page saves the present state before it writes anything.
- **UI setup** with re-authentication and reconfiguration; English and German.

## Supported devices

| Device | EEP | Home Assistant entities |
|--------|-----|-------------------------|
| Switch actuators | D2-01-00, -01, -06 … -0F (1 channel); D2-01-10, -11, -12 (2 channels) | Switch per channel, actuator buttons |
| Dimmers | D2-01-02 … -05, -09; A5-38-08 | Light |
| Gateway switching | A5-38-09 | Light |
| Blinds and shutters | D2-05-00, -01, -02 | Cover with position and tilt; blockage, reference run, last run time |
| Heating areas | D1-4B-03, -04, -05, -06, -07 (Moellenhoff 3.0 physical and virtual, Valve, CosiTherm, Electro) | Climate, feed temperature, power, humidity, window open, errors, battery |
| Temperature and humidity sensors | A5-04-01, -02, -03 | Temperature, humidity |
| More sensors (read-only) | A5-08-01, A5-30-03, D2-11-01, D2-14-41, D2-14-54, D2-32-00, D2-32-02 | Temperature, humidity, illuminance, motion, contact, leak, digital inputs, current, room panel values; see [docs/devices.md](docs/devices.md) |
| More heating devices (mostly read-only) | A5-20-06, D2-34-10, D2-35-00 (mode and setpoint, experimental), D1-4B-00, -01, -02, -10, -15, -50 (LEDs, experimental) | Temperature, setpoint, valve, mode, errors, power; see [docs/devices.md](docs/devices.md) |
| Presence detectors (SMS) | A5-07-01, A5-07-03 | Motion, illuminance (A5-07-03), supply voltage, sensor error; A5-07-03 also shows alive cycle, PIR off time and ReCom readiness cycle as read-only diagnostic values |
| OPUS motion detector | F6-02-01 + A5-04-01 | Motion, temperature, humidity |
| Smoke detectors (RWM) | F6-05-02 | Smoke alarm, low battery |
| Water sensors | F6-05-01 | Moisture |
| Contacts | D5-00-01 | Contact |
| HOPPE window handles | D2-06-40, F6-10-00, D2-03-10 | Handle position, open / tilted / closed, battery; AutoLock lock (D2-06-40) |
| Rocker switches | F6-02-01, -02, -03; F6-03-01, -02 | Button events |

Signal strength and battery level are available where the gateway reports them.
Every device also has a diagnostic **Last seen** time, and the gateway's own
device shows when it started (**Uptime**). Signal strength and Last seen are
disabled by default because they change with every telegram; enable them where
you need them.
A **Transmit modes** sensor (also disabled by default, read only) shows the
gateway's transmit switches per function.

The gateway's device information shows its **serial number** (as reported by
`/system/info`, not the EURID). Further diagnostic sensors show the
**firmware version**, **app version** and **API version**. The **EURID**,
**hostname**, **IPv4 address** and **IPv6 address** sensors exist too but are
disabled by default; enable them where you need them. Versions are read at
startup and every 30 minutes; host name and addresses are looked up from the
configured host at the same times, and stay *unknown* where they do not
resolve. The EURID is the default gateway password, so enabling its sensor
makes it visible in the entity history. For the same reason the entry title and
the gateway device name show only its last four characters, for example
`Opus GreenNet (C3D4)`; Home Assistant writes the title into its log when a
setup fails. An entry that still has the former title with the full EURID gets
the short one at its next start. A title you chose yourself stays.

Details per device type: [docs/devices.md](docs/devices.md).

## Compatibility

| | Requirement |
|---|---|
| Home Assistant | 2026.11.0 or newer |
| Gateway | OPUS greenNet (`OPUS-GW`) and OPUS IQ-DOT (`OPUS-IQ-DOT`). Firmware 1.21.30 to 1.21.34 was tested over HTTP on port 8080. [WebUI 2026](#gateways-with-webui-2026) was tested over HTTPS on port 443 with integration v1.2.0 and firmware 2.1.002. The manufacturer documents the current REST API from firmware 2.1.002. |
| Network | Home Assistant and the gateway in the same local network. Discovery uses mDNS; without it (for example Docker without host networking) enter the address once |
| Devices | Paired with the gateway in the OPUS app |

No MQTT broker, MQTT integration or Mosquitto bridge is needed.

## Installation

### Marketplace (recommended)

The integration is in the Home Assistant Marketplace.

1. Open **Settings → Marketplace** and search for **Opus GreenNet Bridge**, or
   open it directly:

   [![Open in the Marketplace][marketplace-repo-badge]][marketplace-repo]

2. Install it and restart Home Assistant.

The first time you open the Marketplace, Home Assistant asks you to confirm a
notice; installs and updates work only after that.

If you installed the integration through HACS before, Home Assistant 2026.11
moved it into the Marketplace for you, and updates keep coming from there.

To try a beta, open the integration in the Marketplace, choose **Install other
version** and select the beta.

### Manual

1. Copy `custom_components/opus_greennet` into the `custom_components` folder of
   your Home Assistant configuration.
2. Restart Home Assistant.

> [!IMPORTANT]
> A manual copy does not check the Home Assistant version. Use it only on
> Home Assistant 2026.11.0 or newer.

## Configuration

Home Assistant discovers the gateway in the local network: it appears under
**Settings → Devices & services → Discovered** with its address filled in, and
you only enter the password. To add it by hand, use

[![Add Integration][config-flow-badge]][config-flow]

…or **Settings → Devices & services → Add integration → Opus GreenNet Bridge**:

| Field | Description |
|-------|-------------|
| **Host** | IP address or host name of the gateway. It must be in the local network (see below) |
| **Port** | Port of the REST API, `8080` by default. A gateway with WebUI 2026 is recognised automatically and uses `443` |
| **Username** | API user, `admin` by default |
| **Password** | API password, by default the gateway's EURID in capital letters (printed on the gateway; fictional example: `A1B2C3D4`) |

On firmware below 2.0 this password cannot be changed. Anyone who knows the EURID
and reaches the gateway controls every device. Keep the gateway in a network of
its own and allow only Home Assistant and the computer you manage it from to
connect to it (TCP port 8080, with WebUI 2026 port 443), not tablets, guests or
other smart devices.

If you also limit what the gateway itself may reach, keep name resolution (DNS,
port 53 over UDP and TCP) and time synchronisation (NTP, UDP port 123) open to your
router or the servers you use. The integration does not need either of them, but the
gateway's clock does.

### Write access to device settings

Settings that change an actuator (the number and select entities except *Travel
time (Home Assistant)*, the repeater mode, ViNET and the action `opus_greennet.set_device_configuration`) are written
directly to the device by radio, and a wrong value can make it malfunction. A
**new entry therefore starts with write access off**. Reading settings (the
*Read settings* button) is not affected. To switch it on, open
**Settings → Devices & services → Opus GreenNet Bridge → Configure**, read the
warning and tick the confirmation. If you enable an entity that changes a setting
while write access is off, a notice appears under **Settings → System → Repairs**,
and a change is refused with a message that says where to enable it. Command
entities of a profile (for example the LEDs of a REG central unit) send a
command, not a setting: write access does not block them, and they raise no
notice. Taking over a discovered device in Repairs and adding a device by
[IoT label](docs/devices.md#adding-a-device-by-its-iot-label) (WebUI 2026)
also need write access. Older entries keep their existing write access.
Use the same dialog to switch it off.

### Gateways with WebUI 2026

WebUI 2026 serves the device API and event stream under `/api/core` over HTTPS
on port 443. Use the user and password of the gateway's web interface. The
manufacturer's REST description guarantees every call for the `admin` role;
its WebUI manual also allows the device API for the Installateur role and does
not list Verwalter or Basic User for any API. If the gateway accepts the login
but refuses a request for the user's role (HTTP 403), setup shows the reported
role and asks for another user instead of a new password.

In a [hardware report on v1.2.0](https://github.com/kegelmeier/ha-opus-greennet/issues/170#issuecomment-7823307187),
a user switched from HTTP to HTTPS with an Installateur account and kept all
306 entities. Motion events and switching worked again after a gateway reboot
without another login. The [corrected report](https://github.com/kegelmeier/ha-opus-greennet/issues/170#issuecomment-7883529423) confirms firmware 2.1.002 and API 2.6.9.0 after the WebUI update.
Measurement corrections and link table capacity require firmware 2.1.002 or newer.

The manufacturer documents WebUI 2026 and its REST API
[online](https://enocean-gateway.eu/images/documents/Documentation/de/index.html).
The REST description applies to firmware 2.1.002 or later; details and sources
are in [docs/how-it-works.md](docs/how-it-works.md#vendor-documentation).

- **Old ports 8080 and 8099.** With WebUI 2026 the former HTTP ports stay open
  for a transition period (switch under Admin → APIs) and are removed with
  the next update. An entry that still uses port 8080 keeps working until the
  port closes; it then finds the WebUI 2026 gateway at the same address and
  asks you to sign in. Devices and entities are kept.
- **Firewall.** Home Assistant connects to the gateway on TCP 443 (or the
  port you entered), an earlier gateway on its HTTP port (8080 by default).
  An entry still on 8080 also checks 443 when it looks for a WebUI 2026
  gateway, so keep both open during the switch. Setting up any gateway
  checks 443 before a password is sent, also when you enter another port
  (not if you submit the saved connection unchanged).
  If a firewall silently drops that request, the setup stops there and says
  so (with port 8080 or 443). Discovery uses mDNS
  (UDP 5353). Across VLANs, allow only these from Home Assistant to the
  gateway, let the replies back (established/related) and reflect mDNS, or
  enter the address by hand.

- **Set the user up in the gateway's web interface first.** Home Assistant never
  creates users on the gateway.
- Add the gateway as before. Before anything is sent to the old port, Home
  Assistant looks for a WebUI 2026 gateway on port 443 (`/auth/setup-status`,
  no login). Enter the web interface user and password.
- The gateway's self-signed certificate is remembered at the first connection
  and checked on every later one. Home Assistant shows its fingerprint and asks
  you to confirm it before anything is sent to the gateway, also when a gateway
  of an earlier generation is updated. If it changes (factory reset, replaced
  device), or when you add a configured gateway again, the entry asks you to
  confirm the new certificate; nothing is sent to it before. A gateway at a new
  address that says it is a configured one, with another certificate, replaces
  that one only after a question of its own.
- A gateway that answers without HTTPS gets the password only after you confirmed
  that it goes unencrypted through your network.
- The access token is requested by Home Assistant and kept in memory only; the
  password is stored in the entry like before. A rejected token is requested
  again with the next request; the request that met the rejection is not
  repeated.
- After a [gateway upgrade](docs/upgrading.md#switching-to-webui-2026), choose
  **Reconfigure** on the existing entry. Enter port 443 and the username and
  password of the web interface. The old API password is no longer filled in.
- If the gateway reports firmware 2.x but the entry still connects over HTTP,
  a notice appears under **Settings → System → Repairs**: a coming firmware
  update removes the old HTTP port. Choose **Reconfigure** and enter port 443
  with the web interface user. Nothing is switched automatically.
- The integration follows the MyOPUS app for login (`POST /auth/login`), bearer
  tokens, and REST routing. If the gateway reports that its uptime endpoint is
  unsupported, the health check uses `/api/core/system/info` and the gateway
  start-time sensor shows `unknown`.

The gateway's EURID becomes the stable identifier of the entry, its devices and
entities. If the gateway gets a new IP address, discovery checks a WebUI
gateway against its saved certificate. For older HTTP gateways, confirm the
new address in **Discovered** before Home Assistant sends any credentials.
To change credentials, use **Reconfigure** on the entry.

**Local addresses only:** gateways before WebUI 2026 speak unencrypted HTTP, so
Home Assistant sends its credentials only to private addresses (`10/8`, `172.16/12`,
`192.168/16`), link-local (`169.254/16`, `fe80::/10`), unique local
(`fc00::/7`), loopback, carrier-grade NAT (`100.64/10`, used by VPN meshes) and
the networks Home Assistant itself is attached to (so a global IPv6 address on
your home network works too). A host name must resolve only to such addresses. For remote access use a VPN,
not a port forward. Entries that already use a public IP address keep working and
log a warning at setup. A host name is checked with every new connection: only
its local addresses are used, and if it has none, the gateway is unavailable and
a notice appears under **Settings → System → Repairs**.

**Upgrading from an MQTT version (0.x)** requires confirming the address
and credentials. Discovery can suggest a local address. The integration keeps
your entities. See
[docs/upgrading.md](docs/upgrading.md).

## Troubleshooting

- **All entities unavailable:** the gateway is not reachable. Check its power
  and address. A gateway before WebUI 2026 must answer
  `http://<gateway>:8080/system/uptime`; a WebUI 2026 gateway must show its
  web interface at `https://<gateway>`.
- **Entities available, but a device does not react:** a radio problem (range,
  power, pairing). The debug log shows the status checks after each command.
- **A new device is missing:** it appears within 30 minutes; reloading the
  entry adds it at once.

Before reporting a problem, download the redacted diagnostics (**⋮ → Download
diagnostics** on the integration entry). More in
[docs/troubleshooting.md](docs/troubleshooting.md).

## Known limitations

- An acknowledgement confirms the gateway, not the actuator; the actual state
  follows from the device's report or a status check.
- Cover positions during movement are estimated from the configured travel
  time. For motors without one (for example Becker), a time can be
  [entered in Home Assistant](docs/devices.md#travel-time-entered-in-home-assistant).
- The gateway API before WebUI 2026 is plain HTTP with basic authentication (no
  TLS). Keep the gateway in a trusted network; new or changed addresses must be
  local, for both generations.
- Manual pairing by EURID and EEP and the rocker A and B settings are not available (see [Roadmap](#roadmap)).

All limitations: [docs/how-it-works.md](docs/how-it-works.md#known-limitations).

## Roadmap

| Status | Topic |
|--------|-------|
| ✅ Released | 1.0 with the REST API instead of MQTT |
| 🚧 In progress | Device settings as Home Assistant entities. Available: blind times, dimmer times and switch timers as numbers, switch operation mode, LED, external input, routing (off/on; switches and blinds) and repeater mode (switches, dimmers, blinds) as selects, link tables read-only. The universal dimmer 563.076 (recognised by its product ID) gets four ramp times, dimming limits and the dimming principle instead of the three times (writing not yet verified on hardware). Setting entities are created only for keys the device reports, and writing an unreported key is refused. Still open: function of rocker A and B and gateway diagnostics (see below) |
| ✅ Hardware tested | WebUI 2026 migration, certificate confirmation, event stream, switching and reconnect with v1.2.0 |
| 🚧 Untested | Taking over a device the gateway has found (Repairs), following the REST API documentation for firmware 2.1.002 or newer; never tried on a real gateway |
| ✅ Released | Learn mode and QR onboarding with write access in 1.3.0 |
| 🔍 Investigating | The OPUS REG multifunction actuator (CPU D2-70-00, blind D2-05-04, heating circuit D2-34-20 / D2-74-20): the gateway has no profiles for them yet, so support follows with a firmware that provides them |
| 💡 Idea | Write support for the read-only device profiles (valve position, mode, setpoint), only after it was tested on hardware |

### Device settings

The OPUS app configures every actuator and the gateway. The gateway already
reports the current values, and the integration can read and write them with
the ReCom actions. The travel and rotation times and the maximum holding time
of blinds, the ramping, short-press and long-press time of D2-01-03 dimmers and
the timer durations, switch-off warning, its signal duration and the
illumination threshold of D2-01-01/-11 switches are already offered as number
entities, and the operation mode, LED colour, LED channel and external input
function of these switches as select entities (all disabled by default). What
is still open is offered the same way once it is safe to write:

| Device | Settings |
|--------|----------|
| Switch actuators (D2-01-00/-01, 2-channel D2-01-11) | Function of rocker A and B (channel assignment). Available: timer durations, switch-off warning, its signal duration and illumination threshold are available as numbers; operation mode, LED colour, LED channel, external input function, routing off/on and repeater mode as selects |
| Blinds (D2-05-02) | Function of rocker A and B (vertical movement time, rotation time and maximum holding time are available as numbers; ViNET routing off/on and repeater mode as selects) |
| All actuators | Link tables (linked wall switches and their role, e.g. central on/off or up/down) can already be read with the `get_device_link_tables` action, and a diagnostic *Wall switch links* sensor and the diagnostics download show them without a radio request; writing them is not planned |
| Gateway | Services such as HomeKit, Alexa, MQTT, InfluxDB, scheduler and heating zones. Available as diagnostic sensors: firmware, app and API version, received telegrams and average signal strength, plus (disabled by default) the number of activated gateway processes that do not run |

Settings are written over the radio, so a change can take several seconds and
needs the actuator to answer. Every device with settings also shows the stored
values as read-only diagnostic sensors (enabled by default, named *… (stored)*)
and has a *Read settings* diagnostic button that reads them from the device
once, for example after a write whose outcome was unclear. The integration
never reads them on its own. A diagnostic
*Settings read* sensor shows when the stored values were last read. The entities that
change a setting stay disabled until you enable them.

#### What was verified on hardware

"Written on hardware" means the value was changed on a real device, read back
from it and restored, with the other parameters unchanged (gateway firmware
1.21.30, one device each). Everything else is **read from the gateway but never
written by the integration on hardware so far**: try a single device first.

| Setting | Entity | Written on hardware |
|---------|--------|---------------------|
| Blind: vertical movement time | Number | ✅ 24 blinds in one installation (effect confirmed by run durations) |
| Blind: maximum holding time | Number | ✅ one blind |
| Blind: rotation time | Number | not tested |
| Dimmer D2-01-03: ramping, short-press and long-press time | Number | not confirmed: *Ramping time* 0.5 s and 1.0 s were not stored by one dimmer (short and long press not tested); correspondence to the settings of the configuration tool not verified |
| Switch D2-01-01/-11: timers, switch-off warning and signal, illumination threshold | Number | ✅ one switch, through the gateway API (not through these entities) |
| Switch: LED colour | Select | ✅ one D2-01-01 (text value) |
| Switch: operation mode | Select | ✅ one switch, through the gateway API (not through this entity) |
| Switch: LED channel, external input function | Select | not tested |
| Repeater mode (blinds) | Select | ✅ 24 blinds of a second installation: *off* on four blinds that had a repeater (two at level 2, two at level 1), level 2 on one blind and back to *off*, read back each time; the repeater indicator of the MyOPUS app disappeared. Whether the radio behaviour changes at level 2 was not verified |
| ViNET Router (switches) | Select | ✅ *on* on 28 of 28 switches of a second installation (the gateway reported *on*); whether routing takes place was not verified |
| ViNET routing (blinds) | Action `set_device_configuration` | ✅ 0.3 s accepted and read back by 22 of 24 blinds of a second installation; two did not answer radio configuration requests at first |
| Link table capacity (maximum and used entries) | Action `get_device_link_table_capacity`, sensor attributes, diagnostics | read only, on request; gateway firmware 2.1.002 or later only, not yet read on such a gateway |
| Link tables (wall switch links) | Action, sensor, diagnostics | read only, read on hardware |
| Measurement corrections (factor, offset, decimal places, unit) | Action `get_device_measurement_corrections` | read only; gateway firmware 2.1.002 or later only (1.21.30 does not know the endpoint), not yet read on such a gateway |


### Adding and removing devices

Gateways with firmware 1.21 or newer get two buttons and a sensor on the
gateway device: **Start learn mode**, **Stop learn mode** and **Learn mode
ends** (shows the time left). Learn mode follows the gateway's REST API
documentation (section 4.1, `/system/receiveMode`, written for firmware
2.1.002; starting and ending it was also checked on 1.21.30): the gateway accepts teach-in
telegrams of new devices and ends learn mode by itself after 180 seconds. The
buttons only work while write access to device settings is enabled (see
[Devices](docs/devices.md#gateway-learn-mode)). Older firmware gets none of
these entities.

With write access enabled, use **Repairs** to take over devices found by
the gateway. WebUI 2026 also supports [adding a device by its IoT label](docs/devices.md#adding-a-device-by-its-iot-label).
The integration checks the gateway inventory before submitting a label.

Removing a device in Home Assistant is local. With write access enabled,
a separate [Repair](docs/devices.md#removing-or-replacing-a-device) offers
permanent deletion on the gateway. **Deleting a host also deletes its
associated devices without a further warning from the gateway.** Leave
the checkbox unchecked and close the dialog to keep them. Save the gateway with
the [backup page](docs/backup-page.md) before you delete anything there.

## Documentation

Looking for an automation you can import? Browse the
[blueprints](docs/examples.md#blueprints) for rockers, window handles, water leak warnings and sun shading.

| Page | Contents |
|------|----------|
| [Devices](docs/devices.md) | Behaviour per device type, removing devices, actions |
| [Examples and use cases](docs/examples.md) | Automations, actions and typical uses |
| [How it works](docs/how-it-works.md) | Updates, availability, commands, all known limitations, REST API |
| [Backup page](docs/backup-page.md) | Saving and restoring gateway and Home Assistant data, what stays manual |
| [Troubleshooting](docs/troubleshooting.md) | Diagnosis, diagnostics, debug logging, update lag |
| [Upgrading](docs/upgrading.md) | From the MQTT versions and the community test versions |
| [Development](docs/development.md) | Project structure, tests, CI, beta testing, contributing |
| [Changelog](CHANGELOG.md) | Changes per release |

## Removing the integration

1. **Settings → Devices & services → Opus GreenNet Bridge → ⋮ → Delete** removes
   the entry, its devices and entities. The gateway and the pairing of the
   EnOcean devices are not changed.
   Home Assistant also deletes every helper built on these entities (for
   example *Switch as X*), and device triggers in automations lose their
   target. Before deleting an entry you want to add again, or before moving to
   a replacement gateway, save these with the
   [backup page](docs/backup-page.md) and restore them afterwards.
2. Remove the integration in the Marketplace (or delete
   `custom_components/opus_greennet`)
   and restart Home Assistant.

What stays on purpose, so that a backup can still be opened later:

- the folder `opus_greennet_backups` in the configuration folder,
- the settings of the backup page: the files `.storage/opus_greennet.*`,
- blueprints you imported, and automations made with them.

The saved address and password of the gateway are removed with the entry. Home
Assistant backups made earlier still contain them. To remove the rest as well,
stop Home Assistant and delete the files named above.

## Contributing

Bug reports, test results from real devices and pull requests are welcome. See
[docs/development.md](docs/development.md#contributing) before opening a pull
request.

This is a community project. It is not affiliated with or endorsed by OPUS
greenNet, Jaeger Direkt or the EnOcean Alliance.

## License

Released under the [MIT License](LICENSE).

<!-- badges -->
[marketplace-shield]: https://img.shields.io/badge/Marketplace-Opus%20GreenNet%20Bridge-41BDF5.svg?style=for-the-badge
[releases]: https://github.com/kegelmeier/ha-opus-greennet/releases
[release-shield]: https://img.shields.io/github/v/release/kegelmeier/ha-opus-greennet?style=for-the-badge
[license]: https://github.com/kegelmeier/ha-opus-greennet/blob/main/LICENSE
[license-shield]: https://img.shields.io/github/license/kegelmeier/ha-opus-greennet?style=for-the-badge
[ha-shield]: https://img.shields.io/badge/Home%20Assistant-2026.11.0%2B-41BDF5.svg?style=for-the-badge&logo=home-assistant&logoColor=white
[marketplace-repo]: https://my.home-assistant.io/redirect/marketplace_repository/?owner=kegelmeier&repository=ha-opus-greennet&category=integration
[marketplace-repo-badge]: https://my.home-assistant.io/badges/marketplace_repository.svg
[config-flow]: https://my.home-assistant.io/redirect/config_flow_start/?domain=opus_greennet
[config-flow-badge]: https://my.home-assistant.io/badges/config_flow_start.svg
