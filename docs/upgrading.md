# Upgrading

- [Upgrading to 1.4.0](#upgrading-to-140)
- [Switching to WebUI 2026](#switching-to-webui-2026)
- [From an MQTT version (0.x)](#from-an-mqtt-version-0x)
- [From the community test versions](#from-the-community-test-versions)

## Upgrading to 1.4.0

Install **v1.4.0** in the Marketplace and restart Home Assistant. The
[backup page](backup-page.md) appears for administrators. Run a standard
backup first. Open it and choose **Check** to preview a restore without
enabling writes. **Write back** changes device behavior and requires write
access and confirmation. Rolling back the integration cannot reverse those
changes. After an interruption check the current device state and **Check
what is open** before continuing.

Import [sun shading](examples.md#blueprints) separately. If you used a beta, re-import
the English or German blueprint to pick up the fix for overlapping runs
after startup or reload. Check the selected rocker (A or B), the optional
contact and the blind positions before enabling the automation.
Existing encrypted beta backups work with 1.4.0.

An update of the integration does not change a blueprint that is already
imported: open it under **Settings → Automations & scenes → Blueprints** and
choose **Re-import blueprint** to get its corrections. Automations keep their
settings. If you wrote a text of your own, check two of them afterwards:

- **Window handle, send a notification.** `trigger.for` is empty now. Write
  `{{ waiting_time }}` for the waiting time as text, for example `0:30:00`, or
  `{{ waiting_seconds }}` for the number of seconds. A text that calculates with
  `trigger.for` fails, and no message is sent.
- **Water leak, warn.** The warning now also comes for a leak that was already
  reported when Home Assistant started. In that case `trigger.to_state.name`
  lists all sensors that report a leak. `trigger.to_state.last_changed` is text
  then; write `{{ trigger.to_state.last_changed | as_datetime }}` to calculate with it.

To return to **v1.3.1**, disable the new automation, reinstall that version
and restart. Imported blueprints and encrypted files remain on disk, but
1.3.1 has no backup page.
For up to 26 hours after going back, a device setting you changed shortly before
can show its former value, although the device has the new one.

## Switching to WebUI 2026

The [gateway developer describes a phased rollout](https://github.com/kegelmeier/ha-opus-greennet/issues/203#issuecomment-7833379312).
If you want the upgrade, [contact Jäger Direkt](https://www.jaeger-direkt.com/UEber-uns/Kontakt/)
about availability for your device. You can continue using an existing HTTP
gateway while its API is available.

1. Sign in to the gateway’s web interface and check the account you want to use.
2. In Home Assistant, open **Settings → Devices & services → Opus GreenNet
   Bridge** and choose **Reconfigure** on your existing gateway. If Home
   Assistant already asks you to sign in again, use that prompt.
3. Enter port **443** and the web interface username and password. From version 1.3.0,
   the password field starts empty for existing HTTP connections, even when
   you only change the address. The old API password was often the gateway EURID.
4. Compare the certificate fingerprint with the one in the gateway interface
   and confirm it only if it matches. Check that events and switching still work.

The integration checks the gateway identity before saving the connection.
Keeping the same entry preserves your entities and automations.

## From an MQTT version (0.x)

Versions up to 0.8 reached the gateway through a Mosquitto bridge and the Home
Assistant MQTT integration. From 1.0 on the integration connects to the gateway
directly. Devices, entities, entity IDs, names, areas, dashboards and
automations are kept; only the connection changes. v0.8.0 is the last MQTT
release, and you can return to it at any time (entities keep their IDs in both
directions).

1. Update the integration and restart Home Assistant.
2. At the first start the entry looks for its gateway in the local network
   (mDNS, a few seconds). If exactly one OPUS gateway is announced, its address
   is suggested in the next step. It is not stored and nothing is sent to it
   yet: any device can announce itself, and the entry only knows the vendor
   default password.
3. The entry reports **Re-authentication required**. Check the port and
   username. Legacy defaults are port `8080`, username `admin` and the
   gateway EURID in capital letters for the password.
   - **Gateway found:** verify the suggested address and enter the password.
   - **Gateway not found** (for example Docker without host networking, or
     several gateways in the network): enter its IP address.

   The entry then loads with all existing entities. If the gateway is
   announced later, **Discovered** offers to use its address; after you
   confirm, the entry is completed and the re-authentication disappears.
4. Optional, once everything works: remove the OPUS connection block from your
   Mosquitto configuration (for example `/share/mosquitto/opus_bridge.conf`)
   and restart the broker. Keep the MQTT broker and integration only if other
   devices use them.

The integration checks that the address answers as the configured gateway
(same EURID) and rejects a different gateway.

**Check after updating:** some D2-01 actuator types now
follow the gateway profile. An actuator that changes from switch to light, or
whose channel count changes, gets new entities; update the dashboards and
automations that used the old ones. See
[Switches and dimmers](devices.md#switches-and-dimmers-d2-01).

## Entity IDs of the gateway from an early version

Early versions named the gateway device after its whole EURID, and Home
Assistant made the entity IDs of the gateway from that name. The name was
shortened later, the entity IDs stayed. If some are left, a notice appears under
**Settings → System → Repairs**. It shows the shorter IDs and names the
automations, scripts and dashboards that use the present ones. Nothing is renamed
until you confirm, and you have to enter the new IDs in those yourself. Names,
settings, history and unique IDs stay. New installations are not affected.

## From the community test versions

- The community fork's `_illumination` and `_window_handle_lock` unique IDs are
  migrated to the upstream ones. Entity IDs, custom names and settings are
  kept.
- If both the fork entity and a beta entity exist for the same device and
  gateway, the older fork entity is kept and the duplicate beta entity is
  removed. Its references must be updated manually; a repair issue and the log
  name both entity IDs. Entities of other gateways or devices are not touched.
- The unlock-request sensor uses `requested` / `not_requested`; update
  automations that compared its state with boolean text.
- German translations include “Beleuchtungsstärke” for illuminance and readable
  HOPPE unlock-request states. Custom entity names stay unchanged.
- Detector payloads of both the beta and OPUS IQ-DOT firmware 1.21.30 are
  accepted: `alarm` (on/off), boolean `batteryLow`, `motionDetected`,
  `illumination`, and HOPPE `handle`, `unlock` (requested/notRequested) and
  `mechanics` (error/ok).
