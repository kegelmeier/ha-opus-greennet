# Backup page

Administrators get an **Opus GreenNet Bridge** entry in the Home Assistant sidebar. It
saves what the gateway keeps about your devices, which no Home Assistant backup
contains, and writes most of it back after a deleted device was learned in again.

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

| What | How it comes back |
|---|---|
| The device itself | You learn it in again. No backup can create it |
| Name, settings, links to buttons and sensors | The page writes them back after a check |
| Room, repeater mode | By hand, the page shows the saved value |
| Heating calendar | By hand. It is in the file after a thorough backup, but not shown on the page |
| Settings of battery sensors | By hand, they sleep and cannot be reached reliably |
| Settings a device keeps for each channel | By hand, the page shows the value and its channel |
| States | Not restored, the device reports them again |

If you delete a **host device**, all its associated devices are gone as well. Each
one has to be learned in again.

The page compares the backup with the gateway it came from. If that gateway is not
set up in Home Assistant, the page says that no comparison is possible and reports
no device as missing. You can then choose another gateway to compare with and to
write back to, for example a replacement.

1. Learn the device in again (**Start learn mode** at the gateway in Home
   Assistant, then the learn button on the device).
2. Open the gateway backup, press **It is learned in**, which selects the
   device, then **Check** (only reads).
3. **Write back**. Before anything is written, the page names the backup with its date
   and firmware and the gateway with its present one.

Rules for writing back:

- Write access to device settings has to be on, and only what the last check
  (at most 15 minutes old) showed is written. Each device is compared once more
  right before; if anything moved, nothing is written to it. A part that no longer
  answers then is left out.
- Settings changed in Home Assistant meanwhile wait until the device is done. Links
  are read again right before they are sent; if a button was linked in between, they
  are not sent.
- Settings and links are read by radio, each on its own. One that cannot be read stays
  **open**: nothing of it is written, the name and the other one are. The page
  remembers what is open for each backup, also after a restart. Once the device
  answers again, open the backup and press **Check what is open**. Only the device ID,
  the gateway entry and the open parts are kept in Home Assistant, no saved values.
  A check alone is enough to note a part as open.
  After a failed device read, the page checks the gateway’s last remote
  management status with one extra gateway request, without a radio query.
  If the gateway reports *Wrong secure code*, waiting is unlikely to help.
  An HTTP 502 alone does not establish the cause.
- Before the first write, the page notes everything it is about to write as open, and
  takes a part off once it is read back. So after a restart, a power cut or a gateway
  that went away in the middle, the backup names what has not been confirmed. The same
  goes for a value a device refused. If you do not want a device to be named any more,
  press the cross next to it.
- If the gateway fails or refuses access during the pre-write check, the
  device is skipped. A failure during writing can leave some changes applied.
- If the answer of a device does not name a list of links, it counts as empty only if
  the gateway has none stored either. Otherwise the links stay open.
- Every request is sent once and read back. What did not arrive is reported.
  After writing links, the whole list is compared: a link that is missing, new or
  there twice is reported as well. So is a name, a room or a setting that is
  different afterwards although it was not written.
- Parameters are written only if the device reports them and its catalog allows
  the value. If only one of two limits could be written and it would contradict the
  other one, both are left to you. Link tables are merged: present links stay exactly as they are,
  saved links are added, and the link to the gateway of the backup is never
  copied. A saved link with unknown fields, or one that is present with other
  values, is left to you.
- A device that the gateway is still reading in (about a minute after learning it
  in) is left alone, with a notice to check again.
- An actuator can keep its settings and links while it is deleted on the gateway.
  The check then shows nothing to write for them.
- The device ID and profile must match the backup. A missing or invalid
  profile blocks writing. The gateway itself is never a restore target.
  Replacing a device changes its ID and requires manual setup.

In [beta 2 hardware testing](https://github.com/kegelmeier/ha-opus-greennet/pull/257#issuecomment-8146162232)
on firmware 1.21.30, restoring a socket’s name and LED colour preserved its
settings and links. The beta 3 fixes were tested with a simulated gateway.
During earlier hardware tests on firmware 1.21.30, the name and one setting (LED colour) were
written back to one switch, also with the connection cut in the middle and
finished afterwards. Room, other settings and links stayed as they were. A wall
switch entry was added to the link table of another switch in the same way, also
with the connection cut before and after the write. The entries for the two
gateways stayed. The other switch was also deleted on the gateway and learned in again:
it had kept its settings and links, and its name and LED colour, changed by hand
afterwards, were written back. Other kinds of links and devices were not tried.

## When something goes wrong

- If all radio reads fail for a device already marked *Wrong secure code*, the
  integration checks the gateway's status for that device without another radio
  request. If the gateway confirms the code problem, the backup skips retries,
  explains why and uses any values the gateway had stored.
- If the gateway cannot list its heating zones, the backup reports missing
  calendars unless every device profile rules out a heating zone. The extra
  profile D1-6C-00 counts next to a known blind profile, because Becker blinds
  list both. Unknown or
  malformed profiles keep the warning.
- Deleting a backup clears the finished banner of the job that made or checked it.
- Deleting a backup invalidates the last restore preview immediately. Wait for
  deletion to finish before starting another check. If deletion fails, run
  **Check** again before writing.
- A file that is not an encrypted gateway backup is refused on upload.
- After a power or network interruption, wait for the gateway to recover.
  Open the backup and choose **Check what is open**. Verify the current values
  and review each remaining change before deciding whether to write again.
- The gateway takes each name only once. A device whose name another one still has is
  reported and stays open; write it back once more when the other one has its own name
  again. If two devices have swapped their names, change one by hand first.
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
