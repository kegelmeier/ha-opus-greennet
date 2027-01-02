# Backup page

Administrators get an **Opus GreenNet Bridge** entry in the Home Assistant sidebar. It
saves and restores what Home Assistant and the gateway keep about your devices,
without a separate program and without an access token.

The page follows the language in the user's Home Assistant profile: German for
German users, English for everyone else. That includes messages, warnings and the
log. Notes saved inside a backup stay in the language they were written in.

The entry is there as long as a gateway is set up, whether or not **write access
to device settings** is enabled. The page and its commands always need an
administrator.

- **Save**: gateway entry, devices, entities, floors, areas and labels, and
  optionally helpers, automations/scripts/scenes (with blueprints) and
  dashboards. Each optional part can be left out. The page shows what a backup
  holds.
  An automation belongs to it if it names an OPUS entity or device, or an area, a
  floor or a label with one in it. Helpers on a saved dashboard are included.
- **Compare**: what changed since a backup. Changes nothing.
- **Date and version**: the list, an opened backup and the question before a restore
  show when a backup was made and with which version of Home Assistant or, for a gateway
  backup, which firmware. The page says so if the present version is another one. The
  file name of a gateway backup holds the firmware, because the content is encrypted.
- **Check, then restore**: a restore only runs within 15 minutes after its own
  check: same administrator, same file, same options. The check is repeated right
  before, and if it shows anything else, nothing is written. A restore continues when the browser is closed.
  For a restore of Home Assistant the check also lists what would come back and runs, such as
  actions of automations and, for dashboards, add-ons ("custom:") as well as web pages that
  buttons and web page cards show or open, web addresses written into text cards, and addresses pictures and styles are loaded from.
- **Save the gateway**: names, rooms, profiles, parameters, link tables and
  device keys, read only. An opened backup lists the saved values of each device.
  A linked device that neither the backup nor Home Assistant knows can be another
  gateway, whose ID is its password. The page then shows only the last four characters,
  unless it is a button or a sensor that no device reports to.
  A thorough one also asks every actuator by radio. What an actuator did not answer
  is asked again at the end, up to two times with half a minute in between, and
  listed as an error if that fails as well. If an actuator stays silent at the first
  part of such an attempt, its other parts are skipped until the next one, which then
  begins with one of them.
  What is still missing then comes from what the gateway itself had stored, usually
  from the last read that worked. The log and the opened backup name these devices and
  parts, and for settings the time of the stored values.
  The log also shows for each actuator how strong the last signal was that the gateway
  had received from it before the backup, and when. An actuator that often stays silent
  and is mostly near -85 dBm or below is probably at the edge of the gateway's range; a
  repeater in between can help.
  The last line of the log is the result. **Successful**: everything is there, read by
  radio or from settings the gateway had stored within the last 24 hours. **Successful,
  with a note**: stored values are older or of unknown age, which is always so for links
  and the repeater mode of a silent actuator. **Incomplete**: something is missing, or
  the gateway stopped answering. Only in the second case the list marks the backup as
  incomplete. For a backup without radio reads it only says whether
  the gateway delivered everything.
  The log names devices and rooms as in Home Assistant, and as on the gateway where
  Home Assistant does not know them. A different name on the gateway is added. In an opened backup the saved name and room come
  first, other ones in Home Assistant are shown beside them.
  After four failed reads in a row the page waits 10 seconds and checks that the
  gateway still answers. If the gateway leaves a read without any answer for 45
  seconds, the page waits a minute and does not ask that device again in this
  backup; the second time the backup ends.
  If the gateway stops answering meanwhile, the backup ends there and keeps what was
  read. The page calls such a backup **incomplete** and does not count it as the last
  one.
- **Write back to the gateway**: name, parameters and link tables of chosen
  devices, after a check.
- **Undo**: the page saves the present state before every restore and before writing
  to the gateway, see [Undo](#undo).

The start page shows the state, one card per kind of backup and the list of
backups. Each backup opens as its own page (`/opus-backup/<id>`) that leads
through the steps. The help button explains the rest in a few sentences.

Start with **Thorough backup** switched off. The optional scan generates extra
radio traffic and can take several minutes. During an earlier experimental
scan a gateway went offline and its uptime reset. The cause is unknown.
If the gateway drops offline, wait for it to recover and check the log
before considering another scan.

## Restoring the Home Assistant backup

**Check** counts what would change and lists what the automations,
scripts, scenes, helpers and dashboards to be written will run, including the events
they fire, embedded web pages and the web addresses they name or load pictures from,
also those of areas. An address that a template puts together is only known when it
runs: for text cards and helpers the list says so, for automations and scripts it does
not. Read that list before you restore a
file you did not create yourself. It is a list of names to look at, not a
security check.

Without **Overwrite what exists**, whatever is still there keeps its content, and the
check names what differs. Entities and devices are the exception: their names,
entity IDs, areas, labels and aliases are always set back. If an automation, script,
scene or dashboard that stays as it is still names an entity ID that moves this way,
the check lists it, because the ID can stand for another entity then. Their other settings,
such as icon, device class, category, hidden or disabled, are set back only if the
entity, device or gateway was added again since the backup. The same goes for the
title and the options of the gateway, and for the travel times of blinds that were
entered in Home Assistant. If the restore sets such times, it loads the gateway entry
again at the end: its entities are unavailable for a moment.
With it, these are set back as well: all settings of entities, devices and the
gateway, helpers with their titles and options, blueprints, dashboards, floors,
areas with their sensors, labels, categories and whether an automation is on or
off. Options of an entity that were set after the backup are removed.
Write access to device settings is never switched on or off by a restore.

- A new automation is on or off as in the backup. One that was off is never on in
  between, even if the restore stops halfway. The exception is an automation with
  `initial_state: true`: Home Assistant turns it on for a moment when it is written.
- An automation that does not work at the time of the backup is neither on nor off. The backup names it, and
  the restore asks you to check it.
- If a restore is interrupted, run **Check** and **Restore** again. What is missing is
  created. A helper that did not get all its options and an area that did not get its
  floor are named by the check, and **Overwrite what exists** sets them. After a power
  cut, an automation with `initial_state: true` that was off can be on until then.
  An interrupted restore can leave `initial_state: false` in an automation that was
  off. The next one takes it out, also without **Overwrite what exists**, and the
  check names it: if you set it yourself, set it again afterwards.
- What only looks like a saved item is not taken for it. If there is a helper with the
  same title and other options, or another area was given the saved name, the check
  leaves it to you.
- If an entity ID is taken by something else, the helper gets another one and the
  check says so.
- A helper that keeps its settings where Home Assistant shows them nowhere, such as
  a one-time password, is named and has to be created by hand.
- Automations, scripts, scenes and helpers in YAML files that Home Assistant does not
  edit are not backed up. The backup names those it knows about.
- With more than one gateway, a new one counts as the replacement only if it has at
  least one of the saved devices. Learn in a device first.
- The temperature and humidity sensors of an area are not compared. An existing area
  without them gets them back.

After a gateway was added again, its devices have new internal IDs. Existing
automations and dashboards that still name an ID that is gone are pointed to the
new device, also those that are not in the backup, and the check lists each one with
old and new name. The same goes for areas, floors and labels that get a new ID, also
as the input of a blueprint. An ID that still exists is never replaced. Automations
and scripts in YAML files are not changed; the check names the IDs to replace there.

Some blueprints are left to you, with a notice: those without content in the
backup (nothing is downloaded, neither for a backup nor for a restore; the notice
names the source), those that read other files, secrets or environment variables,
and those whose YAML cannot be checked. That includes lists and mappings that contain
themselves, the types `!!set`, `!!pairs` and `!!omap`, and blueprints with more than
200,000 values once repeated parts are written out. One that is there but that Home Assistant
cannot read is replaced only with **Overwrite what exists**.

In an installation in daily use only one entity name was restored. A full restore ran in
test installations: with the simulated gateway, and with a real one (firmware 1.21.30)
that was only read. The largest had 51 devices and 60 automations. Home Assistant was
also killed at several steps and the restore repeated.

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
4. Check and restore the Home Assistant backup for areas, helpers and
   automations.

Rules for writing back:

- Write access to device settings has to be on, and only what the last check
  (at most 15 minutes old) showed is written. Each device is compared once more
  right before; if anything moved, nothing is written to it. A part that no longer
  answers then is left out.
- Settings changed in Home Assistant meanwhile wait until the device is done. Links
  are read again right before they are sent; if a button was linked in between, they
  are not sent.
- Settings and links are read by radio, each on its own. One that cannot be read is
  **not confirmed yet**: nothing of it is written, the name and the other one are. The
  page remembers this for each backup, also after a restart. Below the backup in the
  list it names the device and the parts and says why. Once the device answers again,
  press **See what is missing** there and open the backup. **Do not remind me** only
  removes the reminder and needs no password; nothing is written to the device. Only the
  device ID, the gateway entry and the parts are kept in Home Assistant, no saved values.
  A check alone is enough to note a part.
  After a failed device read, the page checks the gateway’s last remote
  management status with one extra gateway request, without a radio query.
  If the gateway reports *Wrong secure code*, waiting is unlikely to help.
  An HTTP 502 alone does not establish the cause.
- Before the first write, the page notes everything it is about to write as open, and
  takes a part off once it is read back. So after a restart, a power cut or a gateway
  that went away in the middle, the backup names what has not been confirmed. The same
  goes for a value a device refused. If you do not want a device to be named any more,
  press the cross next to it. Once you have undone all that a run has written, the page
  does not remind you of its backup any more.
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
  other one, both are left to you. Link tables are merged: present links stay exactly as they are
  (only an undo removes links, namely those the page added),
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

## Undo

Before the page writes to the gateway or restores Home Assistant, it saves the state
that is about to be overwritten. If that fails, nothing is written. The result then
offers **Undo**, and so does the list of backups. It opens that backup, checks first and
shows what would change. Right after writing or restoring the open page still has the
password and uses it once more; later it asks for it. An undo is saved beforehand as well,
so it can be undone too.

In the list these backups are tagged **before writing**, and their file name holds
`-before`. They do not count as the last backup. The page does not delete backups on
its own today. Anything that tidies up later has to keep these for at least 30 days.
You can delete them yourself at any time, but then there is no undo.
One that is uploaded stays an undo backup only if its file name still holds `-before`,
and the page then warns that it was uploaded: an undo removes links and overwrites what
exists, which a restore never does. An uploaded gateway backup without `-before` in its name
is restored like a normal backup of those devices. One of Home Assistant stays an undo under
any name; the warning then appears as soon as it is open.

A backup of a gateway can also name a button or sensor that neither the gateway nor Home
Assistant knows. The check then says so and marks its name with "(according to the
backup)": once linked, it controls the device directly by radio. Only go on if you know it.

**Gateway.** The backup holds only the devices that were written to, with the values
the check has read. It is encrypted with the password of the backup you wrote back.
Once the page is done, only what was really sent stays in it; if nothing was sent, it
is removed again. An undo touches only what the page wrote: it sets back the name and the settings, removes the links the page added
and leaves every other link alone. If one of the values was changed since, the check
says so. These stay with you, and the check names them:

- a name, if the device had none before: the page cannot remove one
- an added link that was changed since, or that was linked once more by hand
- the added links of a list that would be empty without them, see below
- a setting that is different now although the page did not write it
- a setting the device no longer accepts

Links are removed by sending the list without them, which firmware 1.21.30 accepts.
The page reads the list back afterwards. If the gateway keeps the link, that is
reported as not accepted. Settings are written before a link is removed. If an actuator
should get its own rocker back and the settings fail, the link stays: else it could be left
without any button at the wall. If only other settings fail, the link is removed all the
same.

The gateway replaces the list it gets. So before anything is written, the page compares the
answer of the actuator with the list the gateway has stored (no radio). Only lists that are
sent count. If the answer lacks links the gateway lists, the actuator is read once more. The
same answer twice is taken as what it holds, for example after a reset: the check then names
the links that only the gateway lists, and they are not written. If the answers differ or the
second one fails, the links of this device are not written and stay open. Links that show up
only after the check stop the writing as well.

The page never writes an empty list of links. The manufacturer's ConfigTool avoids it as
well, because some actuators then send their answer to a wrong address. Whether this also
happens through the gateway is not known; one switch with firmware 1.21.30 of the gateway
took an empty list without trouble. So if an actuator had no button before and the page
added one, the undo leaves that link in place and names it. The actuator keeps following
that button until you remove the link by hand, for example with the ConfigTool. A list that is
empty and stays empty is not sent.

**Home Assistant.** The page first saves everything, and once the restore is done
notes what it changed. An undo sets back exactly that, also if you changed it again
since, and leaves everything else alone. It never deletes: the check
lists what was added since, and you delete it by hand if you do not need it. Two
things Home Assistant or the page cannot set back are named by the check: an entity
that the integration itself had switched off or hidden, and a generated gateway title.
What cannot be read right before a restore is left alone, because it could not be
undone. If something cannot be read right after it, although it could be read before, the
whole state is kept as well. If a restore stops halfway, the whole state is kept. An undo then sets back everything
that is different, and the page warns about that.

On a real gateway (firmware 1.21.30) one undo was tested: the LED colour of one switch,
written and set back. Everything else was tested with the simulated gateway only.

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
- A file that is not an encrypted gateway backup or a Home Assistant backup is refused
  on upload.
- So is a file with more than any installation holds: over 200 gateways, 5,000 devices in
  a gateway, 500 links in one direction of a device, 50,000 entries in a list or
  3 million values in all.
- A damaged Home Assistant backup is refused on upload. One already in the folder
  is listed with its error, the other backups stay usable. Of a gateway backup only
  the format is checked: whether it is intact shows when it is opened with the
  password.
- A saved helper is created only if Home Assistant lists its integration as a
  helper. The check already names any other integration, or one that is not
  installed. Its entry is left out, the rest is restored.
- After a power or network interruption, wait for the gateway to recover. Open the
  backup again. For a gateway backup press **See what is missing**, for a Home Assistant
  backup check all of it. Verify the current values and review each remaining change
  before deciding whether to write again. Each run has its own undo; to get back to
  the very start, undo the newest one first.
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
- With several gateways each saved gateway is matched to its own counterpart. A
  gateway that is not set up is left out with a notice.

## Deleting the gateway

| Situation | Page |
|---|---|
| Gateway deleted | gone, the backups stay |
| Gateway added again | back at once, with all backups; writing to devices needs write access |

A restore needs a connected gateway anyway, so the gap only affects looking at
and downloading backups. The files stay in the configuration folder.

## Files and protection

Backups are in `<config>/opus_greennet_backups`, readable by the owner only. An
update or removal of the integration does not touch them, and a full Home
Assistant backup includes them. After a deleted gateway was added again, the page
is back with all backups. A backup larger than 64 MiB is refused instead of stored,
because it could not be opened again.

- `ha-*.json` is not encrypted. It holds automations and dashboards as they
  are, including anything secret written into them. It also holds the gateway ID,
  which is the factory password of the gateway: keep the file as safe as a password.
  The state saved before a restore is such a file too. If the restore is interrupted,
  it holds all automations, helpers and dashboards, not only those of OPUS devices.
- `gateway-*.ogwp` holds device keys and is encrypted with a password of at
  least 12 characters (scrypt, AES-256-GCM). The password is not stored. Without
  it the content is lost.

Without HTTPS the password crosses the network unencrypted between browser and
Home Assistant; the page says so. No additional ports or firewall rules are
needed: the browser talks to Home Assistant, and Home Assistant uses its existing
connection to the gateway.
