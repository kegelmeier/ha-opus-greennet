# Backup page

Administrators get an **Opus GreenNet Bridge** entry in the Home Assistant sidebar. It
saves what the gateway keeps about your devices, which no Home Assistant backup
contains. The page only reads: nothing on it writes to the gateway.

The entry is there as long as a gateway is set up, whether or not **write access
to device settings** is enabled. The page and its commands always need an
administrator.

The page follows the language in the user's Home Assistant profile: German for
German users, English for everyone else.

## Save the gateway

Start with **Thorough backup** switched off. The optional scan generates extra
radio traffic and can take several minutes. During an earlier experimental
scan a gateway went offline and its uptime reset. The cause is unknown.
If the gateway drops offline, wait for it to recover and check the log
before considering another scan.

**Back up gateway** only reads. It saves names, rooms, profiles, settings, link
tables and device keys. **Thorough backup** also asks every actuator by radio,
one after the other, and reads repeater modes and heating calendars. What an
actuator did not answer is asked again at the end, up to two times with half a
minute in between, and listed as an error if that fails as well. If an actuator
stays silent at the first part of such an attempt, its other parts are skipped until
the next one, which then begins with one of them.

What is still missing after that is not lost: the backup also holds what the gateway
itself had stored for the actuator, usually from the last read that worked. The log and
the opened backup name these devices and parts. For settings they also say from when
the stored values are, in the gateway's time. For links and the repeater mode the
gateway does not tell.

The log also shows for each actuator how strong the last signal was that the gateway
had received from it before the backup, and when. The value changes from one telegram
to the next. An actuator that often stays silent and is mostly near -85 dBm or below is
probably at the edge of the gateway's range; a repeater in between can help.

The last line of the log is the result:

- **Successful**: everything is there, read by radio or from settings the gateway had
  stored within the last 24 hours.
- **Successful, with a note**: everything is there, but stored values are older or of
  unknown age. That is always so for links and the repeater mode of a silent actuator.
- **Incomplete**: something is missing, or the gateway stopped answering. Only in the
  second case the list marks the backup as incomplete.

For a backup without radio reads the result only says whether the gateway delivered
everything.

The log names devices and rooms as in Home Assistant, and as on the gateway where Home
Assistant does not know them. A different name on the gateway is added. In an opened backup the saved name and room come first,
because they are what you set again; other ones in Home Assistant are shown beside them.

After four failed reads in a row the page waits 10 seconds and checks that the gateway
still answers. If the gateway leaves a read without any answer for 45 seconds, the page
waits a minute and leaves that device alone: it is not asked again in this backup. If
that happens a second time, the backup ends.

If the gateway stops answering meanwhile, the backup ends right there: nothing is asked
again and no further device is queried. What was read until then is saved, for the
other devices with the values the gateway had stored. The list, the message at the
end and the opened backup call it **incomplete**, and it does not count as the last
backup. Back up again once the gateway is back.

The list shows when each backup was made and which firmware the gateway had. The
version is part of the file name, because the content is encrypted.

Open a backup with its password to see the devices. **Saved values** shows the
settings, buttons and sensors of a device. Device keys are never shown. A linked
device that neither the backup nor Home Assistant knows can be another gateway, whose
ID is its password. The page then shows only the last four characters, unless it is a
button or a sensor that no device reports to.

An uploaded backup keeps the date in its file name (`opus-gateway-<date>-…`). If you
renamed the file, the page shows it as uploaded and does not count it as the last
backup.

## A device was deleted on the gateway

The page cannot restore anything. It shows the saved values, and you set them
yourself:

| What | How it comes back |
|---|---|
| The device itself | You learn it in again. No backup can create it |
| Name, room, settings, links to buttons and sensors, repeater mode | By hand, the page shows the saved values |
| Heating calendar | By hand. It is in the file after a thorough backup, but not shown on the page |
| States | Not restored, the device reports them again |

If you delete a **host device**, all its associated devices are gone as well. Each
one has to be learned in again.

The page compares the backup with the gateway it came from. If that gateway is not
set up in Home Assistant, the page says that no comparison is possible and reports
no device as missing. You can then choose another gateway to compare with, for
example a replacement.

1. Learn the device in again (**Start learn mode** at the gateway in Home
   Assistant, then the learn button on the device).
2. Open the gateway backup. Devices that the gateway does not know are listed
   first and marked as missing.
3. Set the values under **Saved values** by hand.

## When something goes wrong

- A file that is not an encrypted gateway backup is refused on upload.
- If the gateway goes offline before it has delivered the device list, there is no
  backup. After that an incomplete one is saved, see above. A gateway that has
  restarted and is back already counts as gone offline too.
- A document that the gateway does not deliver is noted in the log, the rest is
  saved. Without the device list there is no backup. Entries without a valid
  device ID are counted there as well.
- If Home Assistant stops during a backup, start it again. After a power cut an
  unfinished `.part` file can be left; the page never shows it and removes it with a
  later backup.
- If the gateway is reloaded or removed in Home Assistant during a backup, the backup
  ends with an error and is not saved.
- A gateway that does not answer is named as such. Its devices are not reported
  as missing.

## Files and protection

Backups are in `<config>/opus_greennet_backups`, readable by the owner only. An
update or removal of the integration does not touch them, and a full Home
Assistant backup includes them. After a deleted gateway was added again, the page
is back with all backups. A backup larger than 64 MiB is refused instead of stored,
because it could not be opened again.

`gateway-*.ogwp` holds device keys and is encrypted with a password of at least
12 characters (scrypt, AES-256-GCM). The password is not stored. Without it the
content is lost.

Without HTTPS the password crosses the network unencrypted between browser and
Home Assistant; the page says so. No additional ports or firewall rules are
needed: the browser talks to Home Assistant, and Home Assistant uses its existing
connection to the gateway.
