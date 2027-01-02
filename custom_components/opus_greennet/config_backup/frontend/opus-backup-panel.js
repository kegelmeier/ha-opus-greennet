/**
 * Page of the Opus GreenNet integration: save and restore.
 *
 * Plain custom element without build step or external code. Everything that
 * comes from Home Assistant or a backup file is set as text, never as HTML.
 */

const PREFIX = "opus_greennet/config_backup";
const VIEW_URL = "/api/opus_greennet/config_backup";
const PAGE_URL = "/opus-backup";
const TITLE = "Opus GreenNet Bridge";
const MAX_UPLOAD = 64 * 1024 * 1024;
const LIST_LENGTH = 5;
const RETRIES = 40;
const RETRY_MS = 3000;
// A gateway that fails later is noticed after this time.
const WATCH_MS = 30000;

/** What a job is called while it runs, when it is done and when it failed. */
const JOBS = {
  create: ["Backing up Home Assistant", "Home Assistant is backed up", "Backup failed"],
  compare: ["Comparing", "Compared", "Comparison failed"],
  check: ["Checking", "Checked", "Check failed"],
  restore: ["Restoring", "Restored", "Restore failed"],
  gateway_create: ["Backing up the gateway", "The gateway is backed up", "Backup failed"],
  gateway_check: ["Checking the devices", "Checked", "Check failed"],
  gateway_restore: ["Writing to the gateway", "Written back", "Writing back failed"],
};

/** Parts of a Home Assistant backup that can be left out. */
const PARTS = {
  helpers: "Helpers",
  configs: "Automations, scripts, scenes",
  dashboards: "Dashboards",
};

/** German texts; the English ones are in the code. */
const GERMAN = {
  "Backing up Home Assistant": "Home Assistant wird gesichert",
  "Home Assistant is backed up": "Home Assistant ist gesichert",
  "Refresh": "Aktualisieren",
  "To: {gateway}": "An: {gateway}",
  "Only {gateway} is loaded in Home Assistant and will be backed up.": "Nur {gateway} ist in Home Assistant geladen und wird gesichert.",
  "Comparing …": "Wird verglichen …",
  "Backup failed": "Sichern fehlgeschlagen",
  "Comparing": "Wird verglichen",
  "Compared": "Verglichen",
  "Comparison failed": "Vergleichen fehlgeschlagen",
  "Checking": "Wird geprüft",
  "Checked": "Geprüft",
  "Check failed": "Prüfen fehlgeschlagen",
  "Restoring": "Wird zurückgespielt",
  "Restored": "Zurückgespielt",
  "Restore failed": "Zurückspielen fehlgeschlagen",
  "Backing up the gateway": "Gateway wird gesichert",
  "The gateway is backed up": "Gateway ist gesichert",
  "Checking the devices": "Geräte werden geprüft",
  "Writing to the gateway": "Wird ins Gateway geschrieben",
  "Written back": "Zurückgespielt",
  "Writing back failed": "Zurückspielen fehlgeschlagen",
  "Helpers": "Helfer",
  "Automations, scripts, scenes": "Automationen, Skripte, Szenen",
  "Names, areas, helpers, automations and dashboards around your OPUS devices. You need it when the gateway was deleted or replaced in Home Assistant.":
    "Namen, Bereiche, Helfer, Automationen und Dashboards rund um deine OPUS-Geräte. Brauchst du, wenn das Gateway in Home Assistant gelöscht oder getauscht wurde.",
  "What the gateway knows about each device. You need it when a device was deleted there. Name, settings and buttons come back. You set room, heating calendar and repeater by hand.":
    "Was das Gateway über jedes Gerät weiß. Brauchst du, wenn ein Gerät dort gelöscht wurde. Zurück kommen Name, Einstellungen und Taster. Raum, Heizkalender und Repeater stellst du von Hand ein.",
  "It is there as long as a gateway is set up. If you deleted the gateway, add it again. Your backups are kept.":
    "Sie ist da, solange ein Gateway eingerichtet ist. Hast du das Gateway gelöscht, füge es wieder hinzu. Deine Sicherungen bleiben erhalten.",
  "The backup is encrypted. Keep the password safe, without it the backup cannot be opened again.":
    "Die Sicherung wird verschlüsselt. Heb das Passwort gut auf, ohne es lässt sie sich nicht mehr öffnen.",
  "Without HTTPS the password crosses your network unencrypted. Use one that you use nowhere else.":
    "Ohne HTTPS geht das Passwort unverschlüsselt durch dein Netz. Nimm eins, das du sonst nirgends nutzt.",
  "Stored in: {folder}": "Speicherort: {folder}",
  "At least {number} characters, please.": "Bitte mindestens {number} Zeichen.",
  "{gateway} connected": "{gateway} verbunden",
  "{gateway} not connected": "{gateway} nicht verbunden",
  "Last backup {when}": "Zuletzt {when}",
  "Show all {number}": "Alle {number} anzeigen",
  ", without {parts}": ", ohne {parts}",
  " and ": " und ",
  "Something is left for you to do.": "Etwas bleibt für dich zu tun.",
  "Not everything could be saved, see the log.": "Nicht alles ließ sich sichern, siehe Protokoll.",
  "Backups of Home Assistant and gateways are stored": "Sicherungen von Home Assistant und Gateways vorhanden",
  "Successful. Everything is there.": "Erfolgreich. Alles ist da.",
  "Successful, with a note. See the end of the log.": "Erfolgreich mit Hinweis. Er steht am Ende des Protokolls.",
  "Something is missing, see the end of the log. The rest is saved.": "Es fehlt etwas, siehe Ende des Protokolls. Der Rest ist gespeichert.",
  "{name} is missing on the gateway": "{name} fehlt am Gateway",
  "{number} devices are missing on the gateway": "{number} Geräte fehlen am Gateway",
  "Select {name}": "{name} auswählen",
  "{name} is missing on the gateway. Learn the device in first.":
    "{name} fehlt am Gateway. Lerne das Gerät zuerst an.",
  "{devices} selected": "{devices} ausgewählt",
  "device": "Gerät",
  "devices": "Geräte",
  "helper": "Helfer",
  "helpers": "Helfer",
  "automation or script": "Automation oder Skript",
  "automations and scripts": "Automationen und Skripte",
  "error": "Fehler",
  "errors": "Fehler",
  "Not confirmed yet": "Noch nicht bestätigt",
  "Not confirmed yet: {what}": "Noch nicht bestätigt: {what}",
  "This was to go from the backup to the device. The device has not confirmed it, for example because it was out of reach.":
    "Das sollte aus der Sicherung zurück zum Gerät. Das Gerät hat es nicht bestätigt, zum Beispiel weil es per Funk nicht erreichbar war.",
  "This was to be undone. The device has not confirmed it, for example because it was out of reach.":
    "Das sollte rückgängig gemacht werden. Das Gerät hat es nicht bestätigt, zum Beispiel weil es per Funk nicht erreichbar war.",
  "The page can look what is really still missing. Nothing is written for that.":
    "Die Seite kann nachsehen, was wirklich noch fehlt. Dabei wird nichts geschrieben.",
  "Do not remind me": "Nicht mehr erinnern",
  "Stop reminding you?": "Nicht mehr daran erinnern?",
  "Nothing changes on the device. The page only forgets that something was not confirmed. The backup stays.":
    "Am Gerät ändert sich nichts. Die Seite vergisst nur, dass etwas nicht bestätigt wurde. Die Sicherung bleibt.",
  "Not written, because it could not be read:": "Nicht geschrieben, weil es sich nicht lesen ließ:",
  "Not everything can be written back.": "Nicht alles lässt sich zurückspielen.",
  "Not everything is confirmed yet.": "Noch ist nicht alles bestätigt.",
  "Not everything could be read.": "Nicht alles ließ sich lesen.",
  "What could not be read is not written. If the device was only out of radio reach, that can change within hours. The page remembers it: check again later.":
    "Was sich nicht lesen ließ, wird nicht geschrieben. War das Gerät nur per Funk nicht erreichbar, kann sich das in Stunden ändern. Die Seite merkt es sich: Prüfe später noch einmal.",
  "What could not be read is not written. The gateway lists a wrong secure code for {name}, so waiting will probably not help.":
    "Was sich nicht lesen ließ, wird nicht geschrieben. Das Gateway meldet für {name} einen falschen Sicherheitscode, Warten hilft dann wahrscheinlich nicht.",
  "See what is missing": "Nachsehen, was fehlt",
  "Do not remind me again: {name}": "Nicht mehr daran erinnern: {name}",
  "What has not arrived is remembered with this backup under “Not confirmed yet”, also after a restart. You can check and write it again there.":
    "Was nicht angekommen ist, steht bei dieser Sicherung unter „Noch nicht bestätigt“, auch nach einem Neustart. Dort kannst du es noch einmal prüfen und schreiben.",
  "links": "Verknüpfungen",
  "in Home Assistant: {name}": "in Home Assistant: {name}",
  "Saved values": "Gesicherte Werte",
  "Settings": "Einstellungen",
  "Wireless buttons and sensors": "Funktaster und Sensoren",
  "Reports to": "Meldet an",
  "setting": "Einstellung",
  "settings": "Einstellungen",
  "wireless button or sensor": "Funktaster oder Sensor",
  "wireless buttons or sensors": "Funktaster oder Sensoren",
  "Back": "Zurück",
  "Password of the backup": "Passwort der Sicherung",
  "Search for a device or room": "Gerät oder Raum suchen",
  "Help": "Hilfe",
  "Unknown error": "Unbekannter Fehler",
  "Cancel": "Abbrechen",
  "In short": "Kurz erklärt",
  "Device deleted in the gateway?": "Gerät im Gateway gelöscht?",
  "Learn it in again: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.":
    "Neu anlernen: beim Gateway in Home Assistant „Lernmodus starten“, dann die Lerntaste am Gerät drücken.",
  "Open the gateway backup, select the device, check it and write it back.":
    "Gateway-Sicherung öffnen, Gerät auswählen, prüfen und zurückspielen.",
  "Restore the Home Assistant backup.": "Home-Assistant-Sicherung zurückspielen.",
  "Page gone?": "Seite weg?",
  "Close": "Schließen",
  "New password": "Neues Passwort",
  "Repeat password": "Passwort wiederholen",
  "Thorough backup": "Gründlich sichern",
  "Queries actuators and heating zones by radio, including repeaters and heating calendars. Takes a few minutes.":
    "Fragt Aktoren und Heizzonen per Funk ab, auch Repeater und Heizkalender. Dauert einige Minuten.",
  "Back up": "Sichern",
  "The passwords do not match.": "Die Passwörter sind verschieden.",
  "Back up gateway": "Gateway sichern",
  "Restore now?": "Jetzt zurückspielen?",
  "Home Assistant will be changed as the check has shown.":
    "Home Assistant wird so geändert, wie es die Prüfung gezeigt hat.",
  "It is best to create a full Home Assistant backup first.":
    "Leg vorher am besten ein volles Home-Assistant-Backup an.",
  "Restore": "Zurückspielen",
  "Write to the gateway now?": "Jetzt ins Gateway schreiben?",
  "The checked values go to these devices by radio. Wrong values can change how they behave.":
    "Die geprüften Werte gehen per Funk an diese Geräte. Falsche Werte können ihr Verhalten ändern.",
  "Write back": "Zurückspielen",
  "Delete the backup?": "Sicherung löschen?",
  "This cannot be undone.": "Das lässt sich nicht rückgängig machen.",
  "Delete": "Löschen",
  "The file is too large.": "Die Datei ist zu groß.",
  "The backup has been uploaded.": "Die Sicherung ist hochgeladen.",
  "Home Assistant backup": "Home-Assistant-Sicherung",
  "Gateway backup": "Gateway-Sicherung",
  "This backup no longer exists.": "Diese Sicherung gibt es nicht mehr.",
  "To the overview": "Zur Übersicht",
  "No gateway set up": "Kein Gateway eingerichtet",
  "Your backups are still here. Add the gateway again to use them.":
    "Deine Sicherungen sind noch da. Füge das Gateway wieder hinzu, um sie zu nutzen.",
  "Add gateway": "Gateway hinzufügen",
  "Gateway not backed up yet": "Gateway noch nicht gesichert",
  "Home Assistant not backed up yet": "Home Assistant noch nicht gesichert",
  "Nothing backed up yet": "Noch nichts gesichert",
  "Never backed up": "Noch nie gesichert",
  "Devices, names, areas and labels are always included. Also:":
    "Geräte, Namen, Bereiche und Labels sind immer dabei. Dazu:",
  "Only what uses OPUS devices": "Nur was OPUS-Geräte nutzt",
  "Back up now": "Jetzt sichern",
  "Name, room, settings, button links and keys of every device.":
    "Name, Raum, Einstellungen, Taster-Verknüpfungen und Schlüssel jedes Geräts.",
  "Encrypted with your password. Nothing is changed on the gateway.":
    "Mit deinem Passwort verschlüsselt. Am Gateway wird nichts geändert.",
  "Backups": "Sicherungen",
  "Upload": "Hochladen",
  "Uploaded {when}": "Hochgeladen {when}",
  "Your backups will appear here.": "Hier erscheinen deine Sicherungen.",
  "Encrypted": "Verschlüsselt",
  "Download": "Herunterladen",
  "Log": "Protokoll",
  "Hide": "Ausblenden",
  "View": "Ansehen",
  "Not everything worked.": "Nicht alles hat geklappt.",
  "Another job is running right now.": "Gerade läuft ein anderer Vorgang.",
  "Check": "Prüfen",
  "The check first shows you what would change. Nothing happens yet.":
    "Prüfen zeigt dir zuerst, was sich ändern würde. Dabei passiert noch nichts.",
  "Only possible once the gateway is connected again.": "Geht erst, wenn das Gateway wieder verbunden ist.",
  "Overwrite what exists": "Vorhandenes überschreiben",
  "Off: existing automations, helpers and dashboards keep their content. Names, areas and labels always come back.":
    "Aus: Vorhandene Automationen, Helfer und Dashboards behalten ihren Inhalt. Namen, Bereiche und Labels kommen immer zurück.",
  "Compare only": "Nur vergleichen",
  "Bring back": "Zurückholen",
  "What is in it": "Das ist drin",
  "No differences from the backup.": "Keine Unterschiede zur Sicherung.",
  "new": "neu",
  "missing": "fehlt",
  "changed": "geändert",
  "This is different since the backup:": "Das ist seit der Sicherung anders:",
  "This would change:": "Das würde sich ändern:",
  "This was changed:": "Das wurde geändert:",
  "There is nothing to change automatically.": "Automatisch gibt es nichts zu ändern.",
  "No change was confirmed.": "Es wurde keine Änderung bestätigt.",
  "There is nothing to change. “Compare only” shows the details.":
    "Es gibt nichts zu ändern. Genaueres zeigt „Nur vergleichen“.",
  "Nothing is missing. What exists stays as it is, even if it differs. “Compare only” shows the differences.":
    "Es fehlt nichts. Vorhandenes bleibt, wie es ist, auch wenn es abweicht. Unterschiede zeigt „Nur vergleichen“.",
  "What would come back runs:": "Was zurückgeholt würde, führt aus:",
  "What came back runs:": "Das Zurückgeholte führt aus:",
  "What exists would then point to other devices:": "Vorhandenes würde danach auf andere Geräte zeigen:",
  "What exists now points to other devices:": "Vorhandenes zeigt jetzt auf andere Geräte:",
  "You do this yourself:": "Das machst du selbst:",
  "Select": "Auswählen",
  "Bring back devices": "Geräte zurückholen",
  "incomplete": "unvollständig",
  "Backup incomplete": "Sicherung unvollständig",
  "The gateway stopped answering. What was read until then is saved. Please back up again later.":
    "Das Gateway hat nicht mehr geantwortet. Was bis dahin gelesen war, ist gesichert. Bitte sichere später noch einmal.",
  "This backup is incomplete: the gateway stopped answering while it was made. Values that could not be read by radio are the ones the gateway had stored.":
    "Diese Sicherung ist unvollständig: Das Gateway hat währenddessen nicht mehr geantwortet. Was sich nicht per Funk lesen ließ, zeigt sie so, wie es im Gateway gespeichert war.",
  "Open backup": "Sicherung öffnen",
  "Open": "Öffnen",
  "Opening …": "Wird geöffnet …",
  "Compare with a gateway …": "Mit einem Gateway vergleichen …",
  "No comparison: the gateway of this backup is not set up here, so the page cannot tell which devices are missing.":
    "Kein Vergleich möglich: Das Gateway dieser Sicherung ist hier nicht eingerichtet. Welche Geräte fehlen, lässt sich darum nicht sagen.",
  "To compare with another gateway and write back to it, choose it below.":
    "Um mit einem anderen Gateway zu vergleichen und dort zurückzuspielen, wähle es unten aus.",
  "Learn in again first: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.":
    "Erst neu anlernen: beim Gateway in Home Assistant „Lernmodus starten“, dann die Lerntaste am Gerät drücken.",
  "It is learned in": "Ist angelernt",
  "The gateway is not answering right now. Check its power and network.":
    "Das Gateway antwortet gerade nicht. Schau, ob es Strom und Netzwerk hat.",
  "More about this backup": "Mehr zu dieser Sicherung",
  "Select a device first": "Wähle zuerst ein Gerät",
  "Select the devices to bring back, then press “Check”. That only compares, nothing is written yet.":
    "Wähle die Geräte aus, die du zurückholen willst, und drücke dann „Prüfen“. Das vergleicht nur, geschrieben wird noch nichts.",
  "Nothing is written yet. Look at the values below, then press “Undo”.":
    "Es ist noch nichts geschrieben. Sieh dir die Werte unten an und drücke dann „Rückgängig machen“.",
  "Not what you wanted?": "Doch nicht so gewollt?",
  "The state before is saved. The page first shows you what an undo would set back.":
    "Der Stand davor ist gesichert. Die Seite zeigt dir zuerst, was zurückgesetzt würde.",
  "Nothing is written yet. Look at the values below, then press “Write back”.":
    "Es ist noch nichts geschrieben. Sieh dir die Werte unten an und drücke dann „Zurückspielen“.",
  "Everything has arrived and was read back.": "Alles ist angekommen und wurde zurückgelesen.",
  "This would be written:": "Das würde geschrieben:",
  "Written and read back:": "Geschrieben und zurückgelesen:",
  "Not possible": "Nicht möglich",
  "Not everything worked": "Nicht alles hat geklappt",
  "Ready": "Bereit",
  "Confirmed": "Bestätigt",
  "By hand": "Von Hand",
  "Matches": "Stimmt überein",
  "Already matches the backup.": "Stimmt schon mit der Sicherung überein.",
  "Backup: {backup}": "Sicherung: {backup}",
  "The gateway had another firmware when the backup was made. Look at the checked values closely.":
    "Bei der Sicherung hatte das Gateway eine andere Firmware. Sieh dir die geprüften Werte genau an.",
  "The backup was made with another version of Home Assistant. Look at the check closely.":
    "Die Sicherung stammt aus einer anderen Version von Home Assistant. Sieh dir die Prüfung genau an.",
  "before writing": "vor dem Schreiben",
  "Undo": "Rückgängig machen",
  "Undo now?": "Jetzt rückgängig machen?",
  "The page made this backup right before it wrote to the gateway. It holds only the devices that were written to.":
    "Diese Sicherung hat die Seite gemacht, kurz bevor sie ins Gateway geschrieben hat. Sie enthält nur die Geräte, an die geschrieben wurde.",
  "Name, settings and links are set back, but only what the page wrote. Links it added are removed again. The check first shows you what would change and what you have to do yourself.":
    "Name, Einstellungen und Verknüpfungen werden zurückgesetzt, aber nur, was die Seite geschrieben hat. Ergänzte Verknüpfungen werden wieder entfernt. Prüfen zeigt dir zuerst, was sich ändern würde und was du selbst machen musst.",
  "The password is that of the backup you wrote back.": "Das Passwort ist das der Sicherung, die du zurückgespielt hast.",
  "The page made this backup right before a restore. Undo sets back what the restore changed. The check first shows you what that is.":
    "Diese Sicherung hat die Seite direkt vor einem Zurückspielen gemacht. Rückgängig machen setzt zurück, was dabei geändert wurde. Prüfen zeigt dir zuerst, was das ist.",
  "What the restore created is not deleted. What it changed is set back, also if you changed it again since.":
    "Was beim Zurückspielen neu angelegt wurde, wird nicht gelöscht. Was dabei geändert wurde, wird zurückgesetzt, auch wenn du es seitdem noch einmal geändert hast.",
  "The log is too long to show every step. What is missing there is only counted here.":
    "Das Protokoll ist zu lang, um jeden Schritt zu zeigen. Was dort fehlt, ist hier nur gezählt.",
  "The restore did not finish. Undo therefore sets back everything that is different now, also what you changed yourself since.":
    "Das Zurückspielen lief nicht bis zum Ende. Rückgängig machen setzt darum alles zurück, was jetzt anders ist, auch was du seitdem selbst geändert hast.",
  "Undo sets back what a restore changed. The check first shows you what that is.":
    "Rückgängig machen setzt zurück, was beim Zurückspielen geändert wurde. Prüfen zeigt dir zuerst, was das ist.",
  "This was added since and stays. Delete it by hand if you do not need it:":
    "Das kam seitdem dazu und bleibt. Lösche es von Hand, wenn du es nicht brauchst:",
  "This file was uploaded. Undo it only if you downloaded it from this page yourself: unlike a restore, an undo also removes links and overwrites what exists.":
    "Diese Datei wurde hochgeladen. Mach sie nur rückgängig, wenn du sie selbst von dieser Seite heruntergeladen hast: Anders als ein Zurückspielen entfernt Rückgängig machen auch Verknüpfungen und überschreibt Vorhandenes.",
  "There is nothing to undo.": "Es gibt nichts rückgängig zu machen.",
  "Without it, what was written can no longer be undone.": "Ohne sie lässt sich das Geschriebene nicht mehr rückgängig machen.",
  "Firmware {version}": "Firmware {version}",
  "unknown": "unbekannt",
  "Today, {time}": "Heute, {time}",
  "Yesterday, {time}": "Gestern, {time}",
  "Turn on write access first: Settings > Devices & services > {title} > Configure.":
    "Schalte zuerst den Schreibzugriff ein: Einstellungen > Geräte & Dienste > {title} > Konfigurieren.",
  "This only works with the same device, not with a replacement.":
    "Das geht nur mit demselben Gerät, nicht mit einem Ersatzgerät.",
};

const STYLE = `
  :host { display: block; min-height: 100%; background: var(--primary-background-color);
    color: var(--primary-text-color); font-family: var(--ha-font-family-body, Roboto, sans-serif);
    --tint: color-mix(in srgb, var(--primary-color) 12%, transparent);
    --good: var(--success-color, #43a047); --warn: var(--warning-color, #ffa600);
    --bad: var(--error-color, #db4437); --soft: var(--secondary-background-color); }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  .bar { position: sticky; top: 0; z-index: 2; display: flex; align-items: center; gap: 4px;
    height: var(--header-height, 56px); padding: 0 12px;
    background: var(--app-header-background-color, var(--primary-color));
    color: var(--app-header-text-color, #fff); font-size: 20px; }
  .bar .title { flex: 1; min-width: 0; padding-left: 4px; overflow: hidden; text-overflow: ellipsis;
    white-space: nowrap; }
  main { max-width: 920px; margin: 0 auto; padding: 24px 16px 48px; display: grid; gap: 20px;
    grid-template-columns: minmax(0, 1fr); }
  .card { background: var(--card-background-color); border-radius: 20px; padding: 24px; min-width: 0;
    border: 1px solid var(--divider-color); }
  .cards { display: grid; gap: 20px; grid-template-columns: repeat(auto-fit, minmax(min(320px, 100%), 1fr)); }
  .cards > .card { display: flex; flex-direction: column; gap: 16px; }
  h1, h2, h3, p, ul, ol { margin: 0; }
  h1 { font-size: 22px; font-weight: 500; line-height: 1.3; }
  h2 { font-size: 18px; font-weight: 500; line-height: 1.3; }
  h3 { font-size: 15px; font-weight: 500; }
  p, li { line-height: 1.5; overflow-wrap: anywhere; }
  .muted { color: var(--secondary-text-color); font-size: 14px; line-height: 1.45; }
  .stack { display: grid; gap: 16px; grid-template-columns: minmax(0, 1fr); }
  .tight { display: grid; gap: 4px; min-width: 0; }
  .row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
  .head { display: flex; gap: 16px; align-items: center; min-width: 0; }
  .head > .tight { flex: 1; }
  .push { margin-top: auto; }
  .badge { flex: none; display: grid; place-items: center; width: 48px; height: 48px; border-radius: 16px;
    background: var(--tint); color: var(--primary-color); --mdc-icon-size: 26px; }
  .badge.good { background: color-mix(in srgb, var(--good) 15%, transparent); color: var(--good); }
  .badge.warn { background: color-mix(in srgb, var(--warn) 18%, transparent); color: var(--warn); }
  .badge.bad { background: color-mix(in srgb, var(--bad) 14%, transparent); color: var(--bad); }
  .badge.small { width: 40px; height: 40px; border-radius: 12px; --mdc-icon-size: 22px; }
  .dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 6px;
    background: var(--good); vertical-align: 1px; }
  .dot.off { background: var(--bad); }
  button { font: inherit; color: inherit; cursor: pointer; }
  button:disabled { opacity: .45; cursor: default; }
  button:focus-visible, input:focus-visible, summary:focus-visible, select:focus-visible {
    outline: 2px solid var(--primary-color); outline-offset: 2px; }
  .btn { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-height: 44px;
    padding: 0 20px; border-radius: 22px; border: 0; background: var(--tint); color: var(--primary-text-color);
    font-size: 15px; font-weight: 500; --mdc-icon-size: 20px; transition: filter .15s; }
  .btn:hover:not(:disabled) { filter: brightness(1.08); }
  .btn.primary { background: color-mix(in srgb, var(--primary-color) 82%, #000); color: var(--text-primary-color, #fff); }
  .btn.danger { background: var(--bad); color: #fff; }
  .btn.plain { background: transparent; }
  .icon { flex: none; display: grid; place-items: center; width: 44px; height: 44px; border: 0; border-radius: 50%;
    background: transparent; --mdc-icon-size: 24px; }
  .icon:hover:not(:disabled) { background: var(--tint); }
  .chip { display: inline-flex; align-items: center; gap: 6px; min-height: 36px; padding: 0 14px 0 10px;
    border-radius: 18px; border: 1px solid var(--divider-color); background: transparent; font-size: 14px;
    text-align: left; --mdc-icon-size: 18px; }
  .chip[aria-pressed=true] { background: var(--tint); border-color: transparent; }
  .chip[aria-pressed=true] ha-icon { color: var(--primary-color); }
  .chip[aria-pressed=false] { color: var(--secondary-text-color); }
  .switch { display: flex; min-height: 44px; gap: 16px; align-items: center; justify-content: space-between; cursor: pointer; }
  .switch input { flex: none; appearance: none; margin: 0; width: 44px; height: 26px; border-radius: 13px;
    background: var(--disabled-color, #bdbdbd); position: relative; cursor: pointer; transition: background .15s; }
  .switch input::after { content: ""; position: absolute; top: 3px; left: 3px; width: 20px; height: 20px;
    border-radius: 50%; background: #fff; transition: transform .15s; }
  .switch input:checked { background: var(--primary-color); }
  .switch input:checked::after { transform: translateX(18px); }
  .switch input:disabled { opacity: .5; }
  input[type=password], input[type=search], select { font: inherit; min-height: 48px; width: 100%; padding: 0 16px;
    border-radius: 12px; border: 1px solid var(--divider-color); background: var(--primary-background-color);
    color: inherit; }
  .field { flex: 1; min-width: min(220px, 100%); }
  .list { display: grid; grid-template-columns: minmax(0, 1fr); }
  .item { display: flex; align-items: center; gap: 4px; border-radius: 14px; }
  .item:hover { background: var(--soft); }
  .item .open { flex: 1; min-width: 0; display: flex; align-items: center; gap: 16px; padding: 10px 8px; border: 0;
    background: transparent; text-align: left; opacity: 1; border-radius: 14px; }
  .device { display: flex; align-items: center; gap: 16px; padding: 12px 8px; border-radius: 14px; cursor: pointer; }
  .device:hover { background: var(--soft); }
  .device.missing { cursor: default; }
  .device input { flex: none; width: 20px; height: 20px; margin: 0; accent-color: var(--primary-color); }
  .device > .tight { flex: 1; }
  .tag { flex: none; font-size: 13px; padding: 4px 10px; border-radius: 12px;
    background: color-mix(in srgb, var(--warn) 20%, transparent); }
  .tag.good { background: color-mix(in srgb, var(--good) 18%, transparent); }
  .tag.bad { background: color-mix(in srgb, var(--bad) 16%, transparent); }
  .tag.info { background: var(--tint); }
  .result { display: grid; gap: 14px; grid-template-columns: minmax(0, 1fr); padding: 16px; border-radius: 16px;
    border: 1px solid var(--divider-color); }
  .undo { grid-template-columns: minmax(0, 1fr) auto; align-items: center; background: var(--tint); border: 0; }
  .undo .btn { background: var(--card-background-color); }
  .values { list-style: none; padding: 0; }
  .values li { padding: 8px 0; border-top: 1px solid var(--divider-color); }
  .values .value { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 2px 16px; }
  .note { display: flex; gap: 12px; padding: 14px 16px; border-radius: 14px; line-height: 1.45; font-size: 14px;
    background: var(--tint); --mdc-icon-size: 20px; }
  .note > ha-icon { flex: none; color: var(--primary-color); }
  .note > div { min-width: 0; overflow-wrap: anywhere; }
  .note.good { background: color-mix(in srgb, var(--good) 12%, transparent); }
  .note.good > ha-icon { color: var(--good); }
  .note.warn { background: color-mix(in srgb, var(--warn) 15%, transparent); }
  .note.warn > ha-icon { color: var(--warn); }
  .note.bad { background: color-mix(in srgb, var(--bad) 12%, transparent); }
  .note.bad > ha-icon { color: var(--bad); }
  .steps { display: flex; gap: 8px; list-style: none; padding: 0; }
  .steps li { flex: 1; display: grid; gap: 8px; font-size: 13px; color: var(--secondary-text-color); }
  .steps li::before { content: ""; height: 4px; border-radius: 2px; background: var(--divider-color); }
  .steps li.on::before { background: var(--primary-color); }
  .steps li.now { color: var(--primary-text-color); font-weight: 500; }
  .progress { height: 4px; border-radius: 2px; background: var(--tint); overflow: hidden; }
  .progress::after { content: ""; display: block; height: 100%; width: 35%; border-radius: 2px;
    background: var(--primary-color); animation: slide 1.4s ease-in-out infinite; }
  @keyframes slide { from { transform: translateX(-100%); } to { transform: translateX(300%); } }
  @media (prefers-reduced-motion: reduce) { .progress::after { animation: none; width: 100%; opacity: .5; } }
  .lines { list-style: none; padding: 0; display: grid; gap: 6px; }
  .lines li { display: flex; gap: 10px; font-size: 14px; }
  .lines li > :last-child { min-width: 0; }
  .lines b { flex: none; min-width: 28px; font-weight: 500; color: var(--primary-color); text-align: right; }
  details { border-radius: 14px; }
  summary { cursor: pointer; padding: 10px 0; font-size: 14px; color: var(--secondary-text-color); }
  details ul { padding: 0 0 8px 20px; font-size: 14px; }
  details > .lines { padding-left: 4px; }
  .group { --tone: var(--divider-color); padding: 16px 16px 16px 20px; border-left: 4px solid var(--tone);
    border-radius: 4px 14px 14px 4px; background: color-mix(in srgb, var(--tone) 7%, transparent); }
  .group.good { --tone: var(--good); }
  .group.warn { --tone: var(--warn); }
  .group.bad { --tone: var(--bad); }
  .group + .group { margin-top: 16px; }
  .group h4 { display: grid; gap: 4px; margin: 0 0 16px; font-size: 16px; font-weight: 600; line-height: 1.4;
    overflow-wrap: anywhere; }
  .group strong { font-weight: 600; }
  /* Mixed with the text colour, so that it stays readable in both themes. */
  .group .good strong { color: color-mix(in srgb, var(--good) 65%, var(--primary-text-color)); }
  .group .warn strong { color: color-mix(in srgb, var(--warn) 50%, var(--primary-text-color)); }
  .group .bad strong { color: color-mix(in srgb, var(--bad) 75%, var(--primary-text-color)); }
  .group strong.new { color: color-mix(in srgb, var(--primary-color) 60%, var(--primary-text-color)); }
  .group h4 .muted { font-size: 14px; font-weight: 400; }
  .group ul { display: grid; gap: 14px; list-style: none; padding: 0; font-size: 15px; }
  .group li { display: flex; gap: 12px; line-height: 1.6; --mdc-icon-size: 20px; }
  .group li > span { min-width: 0; overflow-wrap: anywhere; }
  .group li > ha-icon { flex: none; width: 20px; height: 20px; margin-top: 2px; color: var(--secondary-text-color); }
  .group li.good > ha-icon { color: var(--good); }
  .group li.warn > ha-icon { color: var(--warn); }
  .group li.bad > ha-icon { color: var(--bad); }
  .log { padding: 16px; max-height: 70vh; overflow: auto; border: 1px solid var(--divider-color); border-radius: 14px; }
  .foot { position: sticky; bottom: 12px; display: flex; gap: 12px; align-items: center;
    justify-content: space-between; padding: 12px 12px 12px 20px; border-radius: 28px;
    background: var(--card-background-color); border: 1px solid var(--divider-color);
    box-shadow: 0 4px 16px rgba(0, 0, 0, .18); }
  dialog { border: 0; border-radius: 24px; padding: 24px; width: min(480px, calc(100vw - 32px));
    max-height: calc(100vh - 32px); max-height: calc(100dvh - 32px); overflow: auto; background: var(--card-background-color);
    color: var(--primary-text-color); }
  dialog::backdrop { background: rgba(0, 0, 0, .5); }
  dialog .row.end { justify-content: flex-end; }
  dialog ol { padding-left: 20px; display: grid; gap: 6px; }
  @media (max-width: 600px) {
    .undo { grid-template-columns: minmax(0, 1fr); }
    main { padding: 16px 12px 40px; gap: 14px; } .cards { gap: 14px; } .card { padding: 18px; border-radius: 18px; }
    .item .open { flex-wrap: wrap; } .item .tight { flex: 1 1 150px; } .item .tag { margin-left: 56px; }
    .item.safety { flex-wrap: wrap; justify-content: flex-end; } .item.safety .open { flex-basis: 100%; }
  }
`;

const ICONS = { good: "mdi:check-circle", warn: "mdi:alert", bad: "mdi:alert-circle", info: "mdi:information" };

/** Create an element; children are nodes or plain text. */
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "onclick" || key === "onchange" || key === "oninput") {
      node.addEventListener(key.slice(2), value);
    } else if (key in node) {
      node[key] = value;
    } else {
      node.setAttribute(key, value);
    }
  }
  node.append(...children.filter((child) => child !== null && child !== undefined && child !== false));
  return node;
}

const icon = (name) => el("ha-icon", { icon: name });
const badge = (name, tone = "", small = false) =>
  el("span", { className: `badge ${tone}${small ? " small" : ""}` }, icon(name));

/** Language of the page: German, or English for everyone else. */
let german = false;
let locale = {};

const t = (text, values = {}) => ((german && Object.hasOwn(GERMAN, text) && GERMAN[text]) || text)
  .replace(/\{(\w+)\}/g, (whole, key) => (key in values ? String(values[key]) : whole));

const languageQuery = () => new URLSearchParams({ language: locale.language });

/** Follow the 12 or 24 hour clock of the user's profile. */
function hourCycle() {
  const format = locale.time_format;
  if (format === "12") return "h12";
  if (format === "24") return "h23";
  const language = format === "system" ? undefined : locale.language;
  return new Intl.DateTimeFormat(language, { hour: "numeric" }).resolvedOptions().hour12 ? "h12" : "h23";
}

/** "Today, December 14, 2026, 08:36", or without "Today" for an older one. */
function when(value) {
  const date = new Date(value);
  const language = german || /^en\b/.test(locale.language || "") ? locale.language : "en";
  const cycle = hourCycle();
  const time = date.toLocaleTimeString(language,
    { hour: cycle === "h12" ? "numeric" : "2-digit", minute: "2-digit", hourCycle: cycle });
  const full = `${date.toLocaleDateString(language, { day: "numeric", month: "long", year: "numeric" })}, ${time}`;
  const day = new Date();
  if (date.toDateString() === day.toDateString()) return t("Today, {time}", { time: full });
  day.setDate(day.getDate() - 1);
  if (date.toDateString() === day.toDateString()) return t("Yesterday, {time}", { time: full });
  return full;
}

/** "today" and "yesterday" are lower case inside a sentence. */
const inText = (text) => text.replace(/^(Today|Yesterday|Heute|Gestern|Uploaded|Hochgeladen)/, (word) => word.toLowerCase());

/** When a backup was made; for some uploads only the upload is known. */
const made = (backup) => (backup.uploaded ? t("Uploaded {when}", { when: inText(when(backup.stored_at)) }) : when(backup.stored_at));

/** A device with its room, as on the gateway, else as in Home Assistant. */
const placed = (device) => {
  const room = device.location || device.ha_area;
  return `${device.name || device.ha_name || device.id}${room ? ` (${room})` : ""}`;
};
/** The firmware a gateway had when a backup was made; opened, the file tells it. */
const firmware = (backup, opened) => t("Firmware {version}", { version: opened?.firmware || backup.firmware || t("unknown") });

/** What was running when a backup was made: the gateway's firmware or Home Assistant. */
const version = (backup, opened) => (backup.kind === "ha" ? `Home Assistant ${backup.ha_version || t("unknown")}` : firmware(backup, opened));
/** First sign of a log line, see texts.py: [tone, icon]. */
const MARKS = { "✓": ["good", "mdi:check"], "✗": ["bad", "mdi:close"], "!": ["warn", "mdi:alert-circle-outline"] };
/** Returns the mark of a log line, or "", and its text. */
const splitMark = (line) => {
  const text = line.trim();
  return MARKS[text[0]] && text[1] === " " ? [text[0], text.slice(2)] : ["", text];
};

/** Names a control by what it does and what it belongs to, to find it again. */
const FOCUSABLE = "button, input, select, summary, .log";
const focusKey = (node) => [node.closest("[data-key]")?.dataset.key, node.tagName,
  node.getAttribute("aria-label") || (node.classList.contains("log") ? "" : node.textContent)].join("|");

const count = (number, one, many) => `${number} ${t(number === 1 ? one : many)}`;

class OpusBackupPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._info = null;
    this._job = null;
    this._lines = [];
    this._closedJob = null;
    this._selected = null;
    this._overwrite = false;
    this._opened = null;
    this._password = null;
    this._chosen = new Set();
    this._contents = null;
    this._skip = new Set();
    this._onlyOpus = true;
    this._wasMissing = [];
    // The running request to open or compare; an older one has no say any more.
    this._opening = null;
    this._comparing = null;
    this._showAll = false;
    this._unfolded = new Set();
    this._message = null;
    this._unsubscribe = null;
    this._connection = null;
    // After a reconnect, for example a restart of Home Assistant.
    this._onReady = () => { this._subscribe(); this._refresh(); };
  }

  set hass(hass) {
    this._hass = hass;
    if (this._menu) this._menu.hass = hass;
    this._setLocale(hass);
    if (this.isConnected) this._connect();
  }

  /** Show the page in the user's language, also when it changes. */
  _setLocale(hass) {
    const next = { language: hass.locale?.language || hass.language || "en", time_format: hass.locale?.time_format };
    if (next.language === locale.language && next.time_format === locale.time_format) return;
    locale = next;
    german = /^de\b/i.test(locale.language);
    if (!this._main) return;
    // Titles inside a backup come from Home Assistant in the old language.
    this._contents = null;
    this.shadowRoot.replaceChildren();
    this._build();
    if (!this._connection) return;
    this._refresh();
    // Its texts come from Home Assistant, in the language of the request.
    if (this._opened) this._compareAgain();
  }

  set narrow(narrow) {
    this._narrow = narrow;
    if (this._menu) this._menu.narrow = narrow;
  }

  /** Each backup has its own address, so the back button works. */
  set route(route) {
    const id = (route?.path || "").replace(/^\//, "") || null;
    if (id === this._selected) return;
    const next = this._next;
    this._closeBackup();
    this._selected = id;
    this._message = null;
    if (this._info) this._loadContents();
    this._render();
    if (next?.id === id) this._request("_opening", id, next.password);
    window.scrollTo(0, 0);
  }

  connectedCallback() {
    if (!this._main) this._build();
    this._connect();
  }

  disconnectedCallback() {
    clearTimeout(this._watching);
    this._connection?.removeEventListener("ready", this._onReady);
    const unsubscribe = this._unsubscribe;
    this._unsubscribe = null;
    this._connection = null;
    this._dialog.close();
    this._closeBackup();
    if (unsubscribe) unsubscribe.then((stop) => stop()).catch(() => {});
  }

  _build() {
    this._menu = document.createElement("ha-menu-button");
    this._menu.hass = this._hass;
    this._menu.narrow = this._narrow;
    this._back = this._iconButton("mdi:arrow-left", t("Back"), () => this._go());
    this._heading = el("div", { className: "title" }, TITLE);
    this._main = el("main");
    this._dialog = el("dialog");
    // Nothing typed into a dialog outlives it.
    this._dialog.addEventListener("close", () => this._dialog.replaceChildren());
    // Password and search fields are reused, so rendering does not lose what
    // is being typed. Only the password of an opened gateway backup is kept,
    // in memory, until it is closed.
    this._openField = this._passwordField(t("Password of the backup"));
    this._openField.addEventListener("keydown", (event) => { if (event.key === "Enter") this._open(); });
    this._search = el("input", { type: "search", placeholder: t("Search for a device or room"),
      oninput: () => this._filter() });
    this._search.setAttribute("aria-label", t("Search for a device or room"));
    this._file = el("input", { type: "file", accept: ".json,.ogwp", hidden: true,
      onchange: () => this._upload() });
    this.shadowRoot.append(
      el("style", { textContent: STYLE }),
      el("div", { className: "bar" }, this._menu, this._back, this._heading,
        this._iconButton("mdi:help-circle-outline", t("Help"), () => this._help())),
      this._main,
      this._dialog,
      this._file,
    );
    this._render();
  }

  _passwordField(label, autocomplete = "off") {
    const field = el("input", { type: "password", placeholder: label, autocomplete });
    field.setAttribute("aria-label", label);
    return field;
  }

  _connect() {
    if (!this._hass || this._connection === this._hass.connection) return;
    this._connection?.removeEventListener("ready", this._onReady);
    this._connection = this._hass.connection;
    this._connection.addEventListener("ready", this._onReady);
    this._onReady();
  }

  /** Follow the job. The first answer is the whole job, or nothing if none ran. */
  _subscribe(attempt = 0) {
    const connection = this._connection;
    const subscription = connection.subscribeMessage((job) => this._onJob(job),
      { type: `${PREFIX}/subscribe` }, { resubscribe: false });
    this._unsubscribe = subscription;
    subscription.catch((err) => {
      if (this._unsubscribe !== subscription) return;
      // While Home Assistant starts, the commands do not exist yet.
      if (err?.code !== "unknown_command" || attempt >= RETRIES) {
        this._fail(err, true);
        return;
      }
      setTimeout(() => {
        if (this._unsubscribe !== subscription) return;
        this._subscribe(attempt + 1);
        this._refresh();
      }, RETRY_MS);
    });
  }

  _ws(command, data = {}) {
    return this._hass.connection.sendMessagePromise(
      { type: `${PREFIX}/${command}`, language: locale.language, ...data });
  }

  _navigate(path) {
    window.history.pushState(null, "", path);
    window.dispatchEvent(new CustomEvent("location-changed", { detail: { replace: false } }));
  }

  _go(id) {
    this._navigate(id ? `${PAGE_URL}/${encodeURIComponent(id)}` : PAGE_URL);
  }

  /** After a restart the gateways follow later than the page, and one can fail later. */
  _watch() {
    clearTimeout(this._watching);
    if (!this.isConnected) return;
    this._watching = setTimeout(async () => {
      const info = await this._ws("info").catch(() => null);
      if (info && JSON.stringify(info.gateways) !== JSON.stringify(this._info.gateways)) await this._refresh();
      else this._watch();
    }, this._info.gateways.every((gateway) => gateway.available) && !this._awaitsAccess ? WATCH_MS : RETRY_MS);
  }

  /** A check is ready to be written, but write access has to be turned on first. */
  get _awaitsAccess() {
    return this._job?.kind === "gateway_check" && this._job.id !== this._closedJob &&
      this._info.gateways.some((gateway) => gateway.entry_id === this._job.result?.entry_id && !gateway.writes_allowed);
  }

  async _refresh() {
    try {
      const state = () => JSON.stringify(this._loaded.map((gateway) => [gateway.entry_id, gateway.available]));
      const before = this._info && state();
      this._info = await this._ws("info");
      if (this._message?.connection) this._message = null;
      this._watch();
      this._loadContents();
      this._checkTarget(state() !== before);
    } catch (err) {
      // The subscription tries again and refreshes then.
      if (err?.code !== "unknown_command") this._fail(err, true);
    }
    this._render();
  }

  _onJob(job) {
    if (!job) {
      this._job = null;
      this._lines = [];
      this._render();
      return;
    }
    if (job.first_line === 0) this._lines = [];
    this._lines.push(...job.lines);
    const before = this._job;
    this._job = job;
    const news = !before || before.id !== job.id || before.state !== job.state;
    if (news && job.state === "failed") this._unfolded.add(`log-${job.id}`);
    if (news && job.state !== "running") this._refresh();
    // An opened backup shows only its own jobs. Rendering would close its list of gateways.
    if (news || !this._selected || job.backup_id === this._selected) this._render();
  }

  /** With ``connection`` the message goes as soon as Home Assistant answers again. */
  _fail(err, connection = false) {
    this._message = { tone: "bad", text: (err && err.message) || t("Unknown error"), connection };
    this._render();
  }

  async _run(action) {
    this._message = null;
    try {
      await action();
    } catch (err) {
      this._fail(err);
    }
  }

  get _busy() {
    return Boolean(this._job && this._job.state === "running");
  }

  get _loaded() {
    return this._info.gateways.filter((gateway) => gateway.loaded);
  }

  get _backup() {
    return this._info.backups.find((backup) => backup.id === this._selected);
  }

  // -- dialogs --------------------------------------------------------------

  _show(title, content, ...buttons) {
    this._dialog.replaceChildren(el("div", { className: "stack" }, el("h2", {}, title), ...content,
      el("div", { className: "row end" }, ...buttons)));
    this._dialog.setAttribute("aria-label", title);
    if (!this._dialog.open) this._dialog.showModal();
  }

  _confirm(title, lines, label, action, danger = false) {
    this._show(title, lines.map((line) => el("p", {}, line)),
      this._button(t("Cancel"), () => this._dialog.close(), { plain: true }),
      this._button(label, () => { this._dialog.close(); action(); }, { primary: !danger, danger }));
  }

  _help() {
    this._show(t("In short"), [
      el("div", { className: "tight" }, el("h3", {}, "Home Assistant"),
        el("p", { className: "muted" }, t("Names, areas, helpers, automations and dashboards around your OPUS devices. You need it when the gateway was deleted or replaced in Home Assistant."))),
      el("div", { className: "tight" }, el("h3", {}, "Gateway"),
        el("p", { className: "muted" }, t("What the gateway knows about each device. You need it when a device was deleted there. Name, settings and buttons come back. You set room, heating calendar and repeater by hand."))),
      el("div", { className: "tight" }, el("h3", {}, t("Device deleted in the gateway?")),
        el("ol", { className: "muted" },
          el("li", {}, t("Learn it in again: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.")),
          el("li", {}, t("Open the gateway backup, select the device, check it and write it back.")),
          el("li", {}, t("Restore the Home Assistant backup."))),
        el("p", { className: "muted" }, t("This only works with the same device, not with a replacement."))),
      el("div", { className: "tight" }, el("h3", {}, t("Page gone?")),
        el("p", { className: "muted" }, t("It is there as long as a gateway is set up. If you deleted the gateway, add it again. Your backups are kept."))),
      this._info && el("p", { className: "muted" }, t("Stored in: {folder}", { folder: this._info.folder })),
    ], this._button(t("Close"), () => this._dialog.close(), { primary: true }));
  }

  _gatewayDialog() {
    const first = this._passwordField(t("New password"), "new-password");
    const second = this._passwordField(t("Repeat password"), "new-password");
    const radio = this._switch(t("Thorough backup"),
      t("Queries actuators and heating zones by radio, including repeaters and heating calendars. Takes a few minutes."), false);
    const gateways = this._loaded;
    const target = this._gatewaySelect(gateways[0].entry_id, () => {});
    const error = el("div", { className: "note bad", role: "alert", hidden: true }, icon(ICONS.bad), el("div"));
    const complain = (text) => { error.lastChild.textContent = text; error.hidden = false; };
    const save = this._button(t("Back up"), async () => {
      const password = first.value;
      if (password.length < this._info.min_password_length) {
        return complain(t("At least {number} characters, please.", { number: this._info.min_password_length }));
      }
      if (password !== second.value) return complain(t("The passwords do not match."));
      save.disabled = true;
      try {
        await this._ws("gateway_create", { entry_id: target ? target.value : gateways[0].entry_id,
          password, radio: radio.querySelector("input").checked });
        this._message = null;
        // It may have been closed meanwhile, or show something else.
        if (save.isConnected) this._dialog.close();
      } catch (err) {
        if (!save.isConnected) return this._fail(err);
        save.disabled = false;
        complain(err.message || t("Unknown error"));
      }
      return undefined;
    }, { primary: true });
    this._show(t("Back up gateway"), [
      target,
      !target && this._info.gateways.length > 1
        && el("p", {}, t("Only {gateway} is loaded in Home Assistant and will be backed up.", { gateway: gateways[0].title })),
      el("p", { className: "muted" }, t("The backup is encrypted. Keep the password safe, without it the backup cannot be opened again.")),
      first, second,
      !window.isSecureContext && this._note("warn", t("Without HTTPS the password crosses your network unencrypted. Use one that you use nowhere else.")),
      radio, error,
    ], this._button(t("Cancel"), () => this._dialog.close(), { plain: true }), save);
    first.focus();
  }

  // -- actions --------------------------------------------------------------

  _create() {
    this._run(() => this._ws("create", { skip: [...this._skip], everything: !this._onlyOpus }));
  }

  _restore(job) {
    const backup = this._info.backups.find((b) => b.id === job.backup_id);
    const now = this._info.ha_version;
    const undo = backup?.safety;
    this._confirm(t(undo ? "Undo now?" : "Restore now?"), [
      backup && t("Backup: {backup}", { backup: `${inText(made(backup))}, ${version(backup)}` }),
      t("To: {gateway}", { gateway: `Home Assistant ${now}` }),
      backup?.ha_version && backup.ha_version !== now && t("The backup was made with another version of Home Assistant. Look at the check closely."),
      t("Home Assistant will be changed as the check has shown."),
      !undo && t("It is best to create a full Home Assistant backup first."),
    ].filter(Boolean), t(undo ? "Undo" : "Restore"), () => this._run(() => this._ws("restore",
      { backup_id: job.backup_id, apply: true, overwrite: job.result.overwrite, check_id: job.id })));
  }

  /** Go to what was saved before writing; it has the password of the open backup. */
  _undo(id) {
    this._next = this._password ? { id, password: this._password } : null;
    this._go(id);
  }

  _open() {
    const id = this._selected;
    const password = this._openField.value;
    this._openField.value = "";
    if (!password || this._opening) return;
    this._request("_opening", id, password);
  }

  /** Open or compare; leaving the backup or asking again drops the answer. */
  _request(kind, id, password) {
    const request = {};
    const current = () => this[kind] === request;
    this[kind] = request;
    this._run(async () => {
      this._render();
      try {
        await this._load(id, password, current);
      } catch (err) {
        if (current()) throw err;
      } finally {
        if (current()) {
          this[kind] = null;
          this._render();
        }
      }
    });
  }

  async _load(id, password, current) {
    // Compare with the gateway the backup came from. Refreshing keeps the choice.
    // One that was added again is another entry: ask for it by the backup.
    const chosen = this._opened && this._loaded.some((gateway) => gateway.entry_id === this._target) && this._target;
    const content = await this._ws("gateway_show", { backup_id: id, password, ...(chosen && { entry_id: chosen }) });
    if (!current()) return;
    if (!chosen) this._target = content.source;
    // A device that was learned in since the last look is most likely the one
    // to be written back. No answer is not "present".
    const missing = this._wasMissing;
    this._opened = content;
    this._password = password;
    const still = this._compared ? this._missing().map((device) => device.id) : missing;
    missing.filter((device) => !still.includes(device)).forEach((device) => this._chosen.add(device));
    still.forEach((device) => this._chosen.delete(device));
    this._wasMissing = still;
    this._render();
  }

  /** Whether the chosen gateway said which devices it has. */
  get _compared() {
    return this._opened.compared.includes(this._target);
  }

  _compareWith(entryId) {
    this._target = entryId;
    this._chosen.clear();
    // Only the gateway that was chosen before has been asked.
    this._wasMissing = [];
    if (!this._compared) return this._compareAgain();
    // The answer about another one, still on its way, must not replace it.
    this._comparing = null;
    this._wasMissing = this._missing().map((device) => device.id);
    return this._render();
  }

  /** What was compared with a gateway that is gone must not look like another one's. */
  _checkTarget(changed) {
    if (!this._opened) return;
    const { source } = this._opened;
    const has = (gateways, entryId) => gateways.some((gateway) => gateway.entry_id === entryId);
    if (this._target && !has(this._info.gateways, this._target)) {
      this._chosen.clear();
      // What another gateway lacks was never missing on this one.
      if (this._target !== source) this._wasMissing = [];
      this._target = has(this._info.gateways, source) ? source : null;
    } else if (!changed || this._compared || (this._target && !has(this._loaded, this._target))) {
      // Else nothing was compared yet: the backup's own gateway may be back as
      // another entry, or the chosen one is loaded now.
      return;
    }
    this._request("_comparing", this._selected, this._password);
  }

  _compareAgain() {
    const { source } = this._opened;
    if (this._target !== source && !this._loaded.some((gateway) => gateway.entry_id === this._target)) {
      this._target = source;
      this._chosen.clear();
      this._wasMissing = [];
    }
    this._request("_comparing", this._selected, this._password);
  }

  _missing() {
    return this._compared ? this._opened.devices.filter((d) => !d.present_on.includes(this._target)) : [];
  }

  _closeBackup() {
    this._selected = null;
    this._opened = null;
    this._password = null;
    this._next = null;
    this._contents = null;
    this._chosen.clear();
    this._overwrite = false;
    this._wasMissing = [];
    this._opening = null;
    this._comparing = null;
    // The log belongs to its job, not to the backup.
    [...this._unfolded].filter((key) => !key.startsWith("log-")).forEach((key) => this._unfolded.delete(key));
    if (this._openField) {
      this._openField.value = "";
      this._search.value = "";
    }
  }

  _loadContents() {
    const id = this._selected;
    if (!id || this._contents || this._backup?.kind !== "ha" || this._backup.error) return;
    this._run(async () => {
      const content = await this._ws("show", { backup_id: id });
      if (this._selected !== id) return;
      this._contents = content.contents;
      this._render();
    });
  }

  _gatewayRestore(job) {
    const names = job.result.devices.filter((d) => d.changes.length).map((d) => d.name);
    const gateway = this._info.gateways.find((g) => g.entry_id === job.result.entry_id);
    const backup = this._info.backups.find((b) => b.id === job.backup_id);
    const saved = job.result.firmware;
    this._confirm(t(job.result.undo ? "Undo now?" : "Write to the gateway now?"), [
      backup && t("Backup: {backup}", { backup: `${inText(made(backup))}, ${firmware(backup, job.result)}` }),
      t("To: {gateway}", { gateway: `${gateway.title}, ${firmware(gateway)}` }),
      saved && gateway.firmware && saved !== gateway.firmware && t("The gateway had another firmware when the backup was made. Look at the checked values closely."),
      names.join(", "),
      t("The checked values go to these devices by radio. Wrong values can change how they behave.")].filter(Boolean),
    t(job.result.undo ? "Undo" : "Write back"), () => this._run(() => this._ws("gateway_restore", { check_id: job.id })));
  }

  _download(id) {
    this._run(async () => {
      const signed = await this._hass.connection.sendMessagePromise(
        { type: "auth/sign_path", path: `${VIEW_URL}/${id}?${languageQuery()}`, expires: 30 });
      const link = el("a", { href: signed.path, download: "" });
      this.shadowRoot.append(link);
      link.click();
      link.remove();
    });
  }

  _delete(backup) {
    this._confirm(t("Delete the backup?"), [`${this._name(backup)}, ${inText(made(backup))}, ${version(backup, this._selected === backup.id && this._opened)}`,
      backup.safety && t("Without it, what was written can no longer be undone."),
      t("This cannot be undone.")].filter(Boolean), t("Delete"), () => this._run(async () => {
      await this._ws("delete", { backup_id: backup.id });
      if (this._selected === backup.id) this._go();
      await this._refresh();
    }), true);
  }

  _upload() {
    const file = this._file.files[0];
    this._file.value = "";
    if (!file) return;
    this._run(async () => {
      if (file.size > MAX_UPLOAD) throw new Error(t("The file is too large."));
      const query = languageQuery();
      query.set("name", file.name);
      const response = await this._hass.fetchWithAuth(`${VIEW_URL}?${query}`, { method: "POST", body: file });
      const answer = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(answer.message || `HTTP ${response.status}`);
      this._message = { tone: "good", text: t("The backup has been uploaded.") };
      await this._refresh();
    });
  }

  // -- building blocks ------------------------------------------------------

  _button(text, onclick, { primary, danger, plain, disabled, name } = {}) {
    return el("button", { type: "button", onclick, disabled: Boolean(disabled),
      className: `btn${primary ? " primary" : danger ? " danger" : plain ? " plain" : ""}` },
    name && icon(name), text);
  }

  _iconButton(name, label, onclick, disabled = false) {
    const button = el("button", { type: "button", className: "icon", title: label, onclick, disabled }, icon(name));
    button.setAttribute("aria-label", label);
    return button;
  }

  _note(tone, ...content) {
    return el("div", { className: `note ${tone}`, role: tone === "bad" ? "alert" : "status" },
      icon(ICONS[tone] || ICONS.info), el("div", {}, ...content));
  }

  _switch(title, text, checked, onchange, disabled = false) {
    const input = el("input", { type: "checkbox", checked, disabled });
    input.setAttribute("role", "switch");
    if (onchange) input.addEventListener("change", () => onchange(input.checked));
    return el("label", { className: "switch" }, el("span", { className: "tight" }, el("span", {}, title),
      text && el("span", { className: "muted" }, text)), input);
  }

  /** A gateway that was chosen instead of the saved one stays visible. */
  _gatewaySelect(selected, onchange, always = false) {
    const gateways = this._info.gateways.filter((gateway) => gateway.loaded || gateway.entry_id === selected);
    if (gateways.length < (selected && !always ? 2 : 1)) return null;
    const box = el("select", { onchange: (event) => onchange(event.target.value) },
      !selected && el("option", { value: "", selected: true, disabled: true }, t("Compare with a gateway …")),
      ...gateways.map((gateway) => el("option", { value: gateway.entry_id,
        selected: gateway.entry_id === selected }, gateway.title)));
    box.setAttribute("aria-label", "Gateway");
    return box;
  }

  /** A <details> that keeps its state over rendering. */
  _fold(key, title, ...content) {
    const box = el("details", { open: this._unfolded.has(key) }, el("summary", {}, title), ...content);
    box.dataset.key = key;
    box.addEventListener("toggle", () => {
      if (!box.isConnected) return;
      if (box.open) this._unfolded.add(key);
      else this._unfolded.delete(key);
    });
    return box;
  }

  _steps(names, now) {
    return el("ol", { className: "steps" }, ...names.map((name, index) => {
      const step = el("li", { className: index < now ? "on" : index === now ? "on now" : "" }, name);
      if (index === now) step.setAttribute("aria-current", "step");
      return step;
    }));
  }

  _name(backup) {
    return backup.kind === "ha" ? "Home Assistant" : "Gateway";
  }

  // -- rendering ------------------------------------------------------------

  _render() {
    if (!this._main) return;
    const focused = this.shadowRoot.activeElement;
    const key = focused && this._main.contains(focused) ? focusKey(focused) : null;
    const backup = this._info && this._selected ? this._backup : null;
    this._menu.hidden = Boolean(this._selected);
    this._back.hidden = !this._selected;
    this._heading.textContent = !backup ? TITLE : backup.kind === "ha" ? t("Home Assistant backup") : t("Gateway backup");
    const parts = [this._message && this._note(this._message.tone, this._message.text)];
    if (this._info) {
      if (!this._selected) parts.push(...this._home());
      else if (!backup) {
        parts.push(this._note("warn", t("This backup no longer exists.")),
          el("div", {}, this._button(t("To the overview"), () => this._go(), { primary: true })));
      } else parts.push(...this._detail(backup));
    }
    this._main.replaceChildren(...parts.filter(Boolean));
    this._filter();
    const log = this.shadowRoot.querySelector(".log");
    if (log && this._busy) log.scrollTop = log.scrollHeight;
    if (!focused || focused === this.shadowRoot.activeElement) return;
    // Everything else is new: go on with what does the same.
    if (focused.isConnected) focused.focus();
    else [...this._main.querySelectorAll(FOCUSABLE)].find((node) => focusKey(node) === key)?.focus({ preventScroll: true });
  }

  _home() {
    const { gateways, backups } = this._info;
    const latest = (kind) => backups.filter((b) => b.kind === kind && !b.error && !b.uploaded && !b.partial && !b.safety)
      .map((b) => b.stored_at).sort((a, b) => new Date(b) - new Date(a))[0];
    const ha = latest("ha");
    const gateway = latest("gateway");
    return [this._status(ha, gateway), this._homeJob(),
      gateways.length > 0 && el("div", { className: "cards" }, this._haCard(ha), this._gatewayCard(gateway)),
      this._list()];
  }

  _status(ha, gateway) {
    const { gateways } = this._info;
    if (!gateways.length) {
      return el("div", { className: "card stack" },
        el("div", { className: "head" }, badge("mdi:lan-disconnect", "warn"), el("div", { className: "tight" },
          el("h1", {}, t("No gateway set up")),
          el("p", { className: "muted" }, t("Your backups are still here. Add the gateway again to use them.")))),
        el("div", {}, this._button(t("Add gateway"), () => this._navigate("/config/integrations/dashboard"),
          { primary: true, name: "mdi:plus" })));
    }
    // The list cannot tell which gateway an encrypted backup belongs to.
    const title = ha && gateway ? t("Backups of Home Assistant and gateways are stored") : ha ? t("Gateway not backed up yet")
      : gateway ? t("Home Assistant not backed up yet") : t("Nothing backed up yet");
    return el("div", { className: "head" },
      badge(ha && gateway ? "mdi:shield-check" : "mdi:shield-alert", ha && gateway ? "good" : "warn"),
      el("div", { className: "tight" }, el("h1", {}, title),
        ...gateways.map((g) => el("p", { className: "muted" }, el("span", { className: `dot${g.available ? "" : " off"}` }),
          t(g.available ? "{gateway} connected" : "{gateway} not connected", { gateway: g.title })))));
  }

  _last(date) {
    return el("p", { className: "muted" }, date ? t("Last backup {when}", { when: inText(when(date)) }) : t("Never backed up"));
  }

  _haCard(last) {
    return el("section", { className: "card" },
      el("div", { className: "head" }, badge("mdi:home-assistant"),
        el("div", { className: "tight" }, el("h2", {}, "Home Assistant"), this._last(last))),
      el("p", {}, t("Devices, names, areas and labels are always included. Also:")),
      el("div", { className: "row" }, ...Object.entries(PARTS).map(([key, title]) => {
        const on = !this._skip.has(key);
        const chip = el("button", { type: "button", className: "chip", disabled: this._busy, onclick: () => {
          if (on) this._skip.add(key);
          else this._skip.delete(key);
          this._render();
          this.shadowRoot.querySelector(`[data-part=${key}]`)?.focus();
        } }, icon(on ? "mdi:check" : "mdi:plus"), t(title));
        chip.dataset.part = key;
        chip.setAttribute("aria-pressed", String(on));
        return chip;
      })),
      this._switch(t("Only what uses OPUS devices"), null, this._onlyOpus,
        (checked) => { this._onlyOpus = checked; }, this._busy),
      el("div", { className: "push" }, this._button(t("Back up now"), () => this._create(),
        { primary: true, disabled: this._busy, name: "mdi:content-save" })));
  }

  _gatewayCard(last) {
    return el("section", { className: "card" },
      el("div", { className: "head" }, badge("mdi:router-wireless"),
        el("div", { className: "tight" }, el("h2", {}, "Gateway"), this._last(last))),
      el("p", {}, t("Name, room, settings, button links and keys of every device.")),
      el("p", { className: "muted" }, t("Encrypted with your password. Nothing is changed on the gateway.")),
      el("div", { className: "push" }, this._button(t("Back up gateway"), () => this._gatewayDialog(),
        { primary: true, disabled: this._busy || !this._loaded.length, name: "mdi:lock" })));
  }

  _list() {
    const { backups } = this._info;
    const shown = this._showAll ? backups : backups.slice(0, LIST_LENGTH);
    return el("section", { className: "card stack" },
      el("div", { className: "head" }, el("h2", { style: "flex: 1" }, t("Backups")),
        this._button(t("Upload"), () => this._file.click(), { disabled: this._busy, name: "mdi:upload" })),
      backups.length ? el("div", { className: "list" }, ...shown.map((backup) => this._item(backup)))
        : el("p", { className: "muted" }, t("Your backups will appear here.")),
      backups.length > shown.length && el("div", {}, this._button(t("Show all {number}", { number: backups.length }),
        () => { this._showAll = true; this._render(); }, { plain: true })));
  }

  _summary(backup) {
    if (backup.error) return backup.error;
    if (backup.kind !== "ha") {
      const job = this._job;
      const read = job?.result?.firmware && job.backup_id === backup.id && job.result;
      return `${firmware(backup, (this._selected === backup.id && this._opened) || read)} · ${t("Encrypted")}`;
    }
    const { devices, helpers, configs } = backup.counts;
    const left = backup.skipped.length ? t(", without {parts}", { parts: backup.skipped.map((key) => t(Object.hasOwn(PARTS, key) ? PARTS[key] : key)).join(t(" and ")) }) : "";
    return `${version(backup)} · ${count(devices, "device", "devices")}, ${count(helpers, "helper", "helpers")}, ` +
      `${count(configs, "automation or script", "automations and scripts")}${left}`;
  }

  _item(backup) {
    const row = el("div", { className: `item${backup.safety ? " safety" : ""}`, "data-key": backup.id },
      el("button", { type: "button", className: "open", disabled: Boolean(backup.error), onclick: () => this._go(backup.id) },
        badge(backup.safety ? "mdi:undo" : backup.kind === "ha" ? "mdi:home-assistant" : "mdi:router-wireless", backup.error ? "bad" : "", true),
        el("span", { className: "tight" }, el("span", {}, `${this._name(backup)}, ${inText(made(backup))}`),
          el("span", { className: "muted" }, this._summary(backup))),
        backup.safety && el("span", { className: "tag" }, t("before writing")),
        backup.partial && el("span", { className: "tag" }, t("incomplete"))),
      backup.safety && !backup.error && this._button(t("Undo"), () => this._go(backup.id), { plain: true }),
      this._iconButton("mdi:download", t("Download"), () => this._download(backup.id)),
      this._iconButton("mdi:delete-outline", t("Delete"), () => this._delete(backup), this._busy));
    const missing = this._unconfirmed(backup);
    return missing ? el("div", {}, row, missing) : row;
  }

  /** Why something of a backup was to reach a device and is not known to have. */
  _openText(undo) {
    return undo ? "This was to be undone. The device has not confirmed it, for example because it was out of reach."
      : "This was to go from the backup to the device. The device has not confirmed it, for example because it was out of reach.";
  }

  /** Below a backup in the list: what is not confirmed, without opening the backup. */
  _unconfirmed(backup) {
    const parts = {};
    for (const devices of Object.values(this._info.open?.[backup.id] || {})) {
      for (const [id, list] of Object.entries(devices)) parts[id] = [...new Set([...(parts[id] || []), ...list])];
    }
    const ids = Object.keys(parts);
    if (!ids.length) return null;
    const names = { name: "Name", settings: t("Settings"), links: t("links") };
    const what = ids.map((id) => `${this._info.open_names?.[id] || id} (${parts[id].map((part) => names[part] || part).join(", ")})`).join(", ");
    const box = this._note("warn", el("strong", {}, t("Not confirmed yet: {what}", { what })),
      el("p", {}, t(this._openText(backup.safety)), " ", t("The page can look what is really still missing. Nothing is written for that.")),
      el("div", { className: "row", style: "margin-top: 8px" },
        this._button(t("See what is missing"), () => this._go(backup.id), { name: "mdi:magnify" }),
        this._button(t("Do not remind me"), () => this._forgetOpen(backup.id, ids, what), { plain: true, disabled: this._busy })));
    box.dataset.key = `open-${backup.id}`;
    box.style.margin = "4px 0 12px";
    return box;
  }

  /** Only the reminder goes: nothing is written to a device. */
  _forgetOpen(id, devices, what) {
    this._confirm(t("Stop reminding you?"), [what,
      t("Nothing changes on the device. The page only forgets that something was not confirmed. The backup stays.")],
    t("Do not remind me"), () => this._run(async () => {
      await this._ws("open_forget", { backup_id: id, devices });
      await this._refresh();
    }));
  }

  // -- jobs -----------------------------------------------------------------

  _log(job) {
    if (!this._lines.length) return null;
    return this._fold(`log-${job.id}`, t("Log"), el("div", { className: "log", tabIndex: 0 }, ...this._groups()));
  }

  /**
   * The log in sections, e.g. by device. A line at the margin is a heading if
   * indented ones follow, and always if it begins with "== ".
   */
  _groups() {
    const lines = this._lines.filter((line) => line.trim());
    const groups = [];
    lines.forEach((line, index) => {
      const heading = line.startsWith("== ") || !line.startsWith(" ") && lines[index + 1]?.startsWith(" ");
      if (heading) groups.push({ title: line, steps: [] });
      else if (!line.startsWith(" ") || !groups.length) {
        // Belongs to no section: next to lines of the same kind, never below a heading.
        if (!groups.length || groups.at(-1).title) groups.push({ steps: [] });
        groups.at(-1).steps.push(line);
      } else groups.at(-1).steps.push(line);
    });
    // The worst step gives a section its colour.
    const tone = (steps) => {
      const marks = steps.map((line) => splitMark(line)[0]);
      return (MARKS[["✗", "!", "✓"].find((mark) => marks.includes(mark))] || [""])[0];
    };
    // A section in which nothing happened is only shown while it runs.
    return groups.filter(({ steps }, index) => steps.length || index === groups.length - 1).map(({ title, steps }) => el("div", { className: `group ${tone(steps)}` }, title && this._groupTitle(title),
      el("ul", {}, ...steps.map((line) => {
        const [mark, text] = splitMark(line);
        const [tone, name] = MARKS[mark] || ["", "mdi:circle-small"];
        return el("li", { className: tone }, icon(name), el("span", {}, ...this._emphasis(text)));
      }))));
  }

  /** "LED colour: green → red": what it is about and the new value stand out. */
  _emphasis(text) {
    // One of many devices, "[3/35] Lamp (Hall): 3 parts read".
    const [, number, device, state] = text.match(/^\[(\d+\/\d+)\] (.+): (.+)$/s) || [];
    if (number) return [el("strong", {}, device), ` ${state}`, el("span", { className: "muted" }, ` · ${number.replace("/", " / ")}`)];
    const [, topic, rest] = text.match(/^([^:→]{1,40}:) (.+)$/s) || [null, "", text];
    const at = rest.lastIndexOf(" → ") + 3;
    return [topic && el("strong", {}, topic), topic && " ", at > 2 ? rest.slice(0, at) : rest,
      at > 2 && el("strong", { className: "new" }, rest.slice(at))].filter(Boolean);
  }

  /** "[1/3] Lamp (Hall)": the name, and below it the place and the count. */
  _groupTitle(title) {
    if (title.startsWith("== ")) return el("h4", {}, title.slice(3));
    const [, number, name, place] = title.match(/^(\[\d+\/\d+\] )?(.+?)( \(.*\))?$/) || [null, "", title];
    const below = [place?.slice(2, -1), number?.slice(1, -2).replace("/", " / ")].filter(Boolean).join(" · ");
    return el("h4", {}, name, below && el("span", { className: "muted" }, below));
  }

  _jobHead(job, tone, name, text, ...actions) {
    const [running, done, failed] = JOBS[job.kind] || [job.kind, job.kind, job.kind];
    const title = job.result?.outcome === "incomplete" ? t("Backup incomplete") : t({ running, done, failed }[job.state]);
    return el("div", { className: "head" }, badge(name, tone, true),
      el("div", { className: "tight" }, el("h2", {}, title), text && el("p", { className: "muted" }, text)), ...actions);
  }

  /** Progress and failure look the same for every job. */
  _jobState(job, ...actions) {
    if (job.state === "running") {
      const last = this._lines.findLast((line) => line.trim());
      return [this._jobHead(job, "", "mdi:progress-clock", splitMark(last || "")[1].replace(/^== /, "")), el("div", { className: "progress" }), this._log(job)];
    }
    if (job.state === "failed") return [this._jobHead(job, "bad", "mdi:alert-circle", job.error, ...actions), this._log(job)];
    return null;
  }

  /** Whether a restore that has ended did not write everything. */
  _wrong(job) {
    return job.state === "failed" || job.result.missing.length > 0 || job.result.devices.some((device) => device.errors.length);
  }

  _homeJob() {
    const job = this._job;
    if (!job || job.id === this._closedJob) return null;
    const close = this._iconButton("mdi:close", t("Hide"), () => { this._closedJob = job.id; this._render(); });
    const known = this._info.backups.some((backup) => backup.id === job.backup_id);
    const view = known && this._button(t("View"), () => this._go(job.backup_id));
    let parts = this._jobState(job, view, close);
    if (!parts && job.result.partial) {
      parts = [this._jobHead(job, "warn", "mdi:alert",
        t("The gateway stopped answering. What was read until then is saved. Please back up again later."), close), this._log(job)];
    }
    if (!parts && job.kind === "gateway_create") {
      const { outcome } = job.result;
      parts = [outcome === "incomplete"
        ? this._jobHead(job, "warn", "mdi:alert", t("Something is missing, see the end of the log. The rest is saved."), close)
        : this._jobHead(job, "good", "mdi:check", t(outcome === "note" ? "Successful, with a note. See the end of the log." : "Successful. Everything is there."), close),
      this._log(job)];
    }
    if (!parts && job.kind === "gateway_check") {
      const wrong = this._wrong(job);
      if (wrong || job.result.devices.some((device) => device.open?.length)) {
        parts = [this._jobHead(job, "warn", "mdi:alert", t(wrong ? "Not everything can be written back." : "Not everything could be read."), view, close)];
      }
    }
    if (!parts && job.kind === "gateway_restore") {
      parts = [this._writtenHead(job, close), ...this._gatewayResult(job), this._log(job)];
    }
    if (!parts && ["create", "check", "restore"].includes(job.kind)) {
      const { errors = [], manual = [], warnings = [] } = job.result;
      const open = errors.length ? t("Not everything worked.") : manual.length ? t("Something is left for you to do.")
        : warnings.length ? t("Not everything could be saved, see the log.") : null;
      if (open) parts = [this._jobHead(job, "warn", "mdi:alert", open, view, close), this._log(job)];
    }
    parts = parts || [this._jobHead(job, "good", "mdi:check", null, view, close), !known && this._log(job)];
    parts.push(this._undoHint(job));
    return el("section", { className: "card stack" }, ...parts);
  }

  /** Leads from what was just written to the backup that was made before. */
  _undoHint(job) {
    const id = job.result?.undo_id;
    return this._info.backups.some((backup) => backup.id === id) && el("div", { className: "result undo" },
      el("div", { className: "tight" }, el("h3", {}, t("Not what you wanted?")),
        el("p", { className: "muted" }, t("The state before is saved. The page first shows you what an undo would set back."))),
      this._button(t("Undo"), () => this._undo(id), { name: "mdi:undo" }));
  }

  /** What came of writing to the gateway, in one line. */
  _writtenHead(job, ...actions) {
    const wrong = this._wrong(job);
    const open = job.result.devices.some((device) => device.open?.length);
    return this._jobHead(job, wrong || open ? "warn" : "good", wrong || open ? "mdi:alert" : "mdi:check",
      t(wrong ? "Not everything worked." : open ? "Not everything is confirmed yet." : "Everything has arrived and was read back."), ...actions);
  }

  // -- one backup -----------------------------------------------------------

  _detail(backup) {
    const job = this._job;
    const own = job && job.id !== this._closedJob && job.backup_id === backup.id ? job : null;
    const again = () => { this._closedJob = job.id; this._render(); };
    const head = el("div", { className: "head" },
      badge(backup.kind === "ha" ? "mdi:home-assistant" : "mdi:router-wireless"),
      el("div", { className: "tight" }, el("h1", {}, made(backup)),
        el("p", { className: "muted" }, this._summary(backup))),
      this._iconButton("mdi:download", t("Download"), () => this._download(backup.id)),
      this._iconButton("mdi:delete-outline", t("Delete"), () => this._delete(backup), this._busy));
    if (backup.error) return [head, this._note("bad", backup.error)];
    const partial = (backup.partial || this._opened?.partial)
      && this._note("warn", t("This backup is incomplete: the gateway stopped answering while it was made. Values that could not be read by radio are the ones the gateway had stored."));
    const other = this._busy && !own && this._note("info", t("Another job is running right now."));
    // The name can say anything; what the page made itself always has the mark in it.
    const undo = Boolean(backup.safety || (this._opened || this._details || own?.result)?.undo);
    const foreign = undo && (backup.uploaded || !backup.safety);
    const rest = backup.kind === "ha" ? this._haDetail(backup, own, again, foreign) : this._gatewayDetail(own, again, undo, foreign);
    // An undo does more than a restore, so say where this one comes from.
    const origin = foreign
      && this._note("warn", t("This file was uploaded. Undo it only if you downloaded it from this page yourself: unlike a restore, an undo also removes links and overwrites what exists."));
    return [head, partial, origin, other, ...rest];
  }

  _haDetail(backup, job, again, foreign) {
    const connected = this._loaded.length > 0;
    const step = !job || job.kind === "compare" ? 0 : job.kind === "check" ? (job.state === "done" ? 1 : 0) : 2;
    const undo = backup.safety;
    const parts = [this._steps([t("Check"), t("View"), t(undo ? "Undo" : "Restore")], step)];
    if (job) {
      parts.push(...(this._jobState(job) || this._haResult(job, undo)), this._undoHint(job));
      if (job.state !== "running") {
        const pending = job.kind === "check" && job.state === "done" && Object.keys(job.result.counts).length > 0;
        parts.push(el("div", { className: "row" },
          pending && this._button(t(undo ? "Undo" : "Restore"), () => this._restore(job),
            { primary: true, disabled: this._busy || !connected, name: undo ? "mdi:undo" : "mdi:backup-restore" }),
          this._button(t("Close"), again, { plain: pending })));
      }
    } else {
      const start = (command, data) => () => this._run(() => this._ws(command, { backup_id: backup.id, ...data }));
      parts.push(
        el("p", {}, t(undo ? foreign ? "Undo sets back what a restore changed. The check first shows you what that is."
          : "The page made this backup right before a restore. Undo sets back what the restore changed. The check first shows you what that is."
          : "The check first shows you what would change. Nothing happens yet.")),
        undo ? this._note("info", t("What the restore created is not deleted. What it changed is set back, also if you changed it again since.")) : this._switch(t("Overwrite what exists"), t("Off: existing automations, helpers and dashboards keep their content. Names, areas and labels always come back."), this._overwrite,
          (checked) => { this._overwrite = checked; }, this._busy),
        !connected && this._note("warn", t("Only possible once the gateway is connected again.")),
        el("div", { className: "row" },
          this._button(t("Check"), () => start("restore", { apply: false, overwrite: undo || this._overwrite })(),
            { primary: true, disabled: this._busy || !connected, name: "mdi:magnify" }),
          !undo && this._button(t("Compare only"), start("compare", {}), { disabled: this._busy || !connected, name: "mdi:compare" })));
    }
    const contents = Object.entries(this._contents || {}).filter(([, items]) => items.length);
    return [
      el("section", { className: "card stack" }, el("h2", {}, t(undo ? "Undo" : "Bring back")), ...parts),
      contents.length > 0 && el("section", { className: "card" }, el("h2", {}, t("What is in it")),
        ...contents.map(([title, items]) => this._fold(`in-${title}`, `${title} (${items.length})`,
          el("ul", {}, ...items.map((item) => el("li", {}, item)))))),
    ];
  }

  _haResult(job, undo = false) {
    if (job.kind === "compare") {
      const sections = Object.entries(job.result.sections);
      if (!sections.length) return [this._note("good", t("No differences from the backup.")), this._log(job)];
      const marks = { "+": t("new"), "-": t("missing"), "~": t("changed") };
      return [
        el("p", {}, t("This is different since the backup:")),
        el("div", {}, ...sections.map(([title, lines]) => this._fold(`diff-${title}`, `${title} (${lines.length})`,
          el("ul", { className: "lines" }, ...lines.map((line) => {
            const mark = marks[line.trimStart()[0]];
            return el("li", {}, mark && el("b", { style: "min-width: 64px; text-align: left" }, mark),
              el("span", {}, mark ? line.trimStart().slice(1).trim() : line));
          }))))),
        this._log(job)];
    }
    const { counts, manual, errors, actions = [], references = [], stays = [], whole, log_cut: logCut } = job.result;
    const kinds = Object.entries(counts);
    const check = job.kind === "check";
    return [
      logCut && this._note("warn", t("The log is too long to show every step. What is missing there is only counted here.")),
      whole && this._note("warn", t("The restore did not finish. Undo therefore sets back everything that is different now, also what you changed yourself since.")),
      errors.length > 0 && this._note("bad", `${count(errors.length, "error", "errors")}:`,
        el("ul", {}, ...errors.map((line) => el("li", {}, line)))),
      kinds.length ? el("p", {}, check ? t("This would change:") : t("This was changed:"))
        // What is left to do by hand means Home Assistant does not match the backup yet.
        : manual.length ? el("p", {}, check ? t("There is nothing to change automatically.") : t("No change was confirmed."))
        : !errors.length && this._note("good", undo ? t("There is nothing to undo.") : job.result.overwrite ? t("There is nothing to change. “Compare only” shows the details.")
          : t("Nothing is missing. What exists stays as it is, even if it differs. “Compare only” shows the differences.")),
      kinds.length > 0 && el("ul", { className: "lines" },
        ...kinds.map(([kind, number]) => el("li", {}, el("b", {}, String(number)), el("span", {}, kind)))),
      actions.length > 0 && this._note("warn", el("strong", {},
        check ? t("What would come back runs:") : t("What came back runs:")),
        el("ul", { style: "padding-left: 18px" }, ...actions.map((line) => el("li", {}, line)))),
      references.length > 0 && this._note("warn", el("strong", {},
        check ? t("What exists would then point to other devices:") : t("What exists now points to other devices:")),
        el("ul", { style: "padding-left: 18px" }, ...references.map((line) => el("li", {}, line)))),
      manual.length > 0 && this._note("warn", el("strong", {}, t("You do this yourself:")),
        el("ul", { style: "padding-left: 18px" }, ...manual.map((line) => el("li", {}, line)))),
      stays.length > 0 && this._note("info", el("strong", {}, t("This was added since and stays. Delete it by hand if you do not need it:")),
        el("ul", { style: "padding-left: 18px" }, ...stays.map((line) => el("li", {}, line)))),
      this._log(job)];
  }

  _gatewayDetail(job, again, undo, foreign) {
    const step = !job ? 0 : job.kind === "gateway_check" ? 1 : 2;
    const steps = this._steps(undo ? [t("Open"), t("Check"), t("Undo")] : [t("Select"), t("Check"), t("Write back")], step);
    const title = t(undo ? "Undo" : "Bring back devices");
    if (job && job.kind !== "gateway_create") {
      const parts = this._jobState(job) || [
        job.kind === "gateway_restore" && this._writtenHead(job), ...this._gatewayResult(job, undo), this._undoHint(job), this._log(job)];
      if (job.state !== "running") {
        const gateway = this._info.gateways.find((g) => g.entry_id === job.result?.entry_id);
        const pending = job.kind === "gateway_check" && job.state === "done" &&
          job.result.devices.some((device) => device.changes.length);
        if (pending && gateway && !gateway.writes_allowed) {
          parts.push(this._note("warn", t("Turn on write access first: Settings > Devices & services > {title} > Configure.", { title: TITLE })));
        }
        if (pending) parts.unshift(el("p", {}, t(undo ? "Nothing is written yet. Look at the values below, then press “Undo”."
          : "Nothing is written yet. Look at the values below, then press “Write back”.")));
        parts.push(el("div", { className: "row" },
          pending && this._button(t(undo ? "Undo" : "Write back"), () => this._gatewayRestore(job), { primary: true, name: undo ? "mdi:undo" : "mdi:upload-network",
            disabled: this._busy || !gateway || !gateway.loaded || !gateway.writes_allowed }),
          this._button(t("Close"), again, { plain: pending })));
      }
      return [el("section", { className: "card stack" }, el("h2", {}, title), steps, ...parts)];
    }
    if (!this._opened) {
      return [el("section", { className: "card stack" }, el("h2", {}, t("Open backup")),
        undo && !foreign && el("p", {}, t("The page made this backup right before it wrote to the gateway. It holds only the devices that were written to.")),
        undo && el("p", { className: "muted" }, t("The password is that of the backup you wrote back.")),
        el("div", { className: "row" }, el("div", { className: "field" }, this._openField),
          this._button(t(this._opening ? "Opening …" : "Open"), () => this._open(), { primary: true, disabled: this._opening, name: "mdi:lock-open-variant" })))];
    }
    return this._opened.undo ? this._undoDevices(steps, title) : this._devices(steps);
  }

  /** All devices that were written to: an undo needs no choice. */
  _undoDevices(steps, title) {
    const { devices } = this._opened;
    const missing = this._missing();
    this._rows = null;
    return [
      this._openDevices(missing),
      el("section", { className: "card stack" }, el("h2", {}, title), steps,
        el("p", {}, t("Name, settings and links are set back, but only what the page wrote. Links it added are removed again. The check first shows you what would change and what you have to do yourself.")),
        el("ul", { style: "padding-left: 20px" }, ...devices.map((device) => el("li", {}, placed(device)))),
        ...missing.map((device) => this._note("warn", t("{name} is missing on the gateway. Learn the device in first.", { name: placed(device) }))),
        !this._target && !this._comparing && this._note("warn", t("No comparison: the gateway of this backup is not set up here, so the page cannot tell which devices are missing.")),
        ...this._compareState(),
        el("div", {}, this._button(t("Check"), () => this._checkDevices(devices.map((device) => device.id)),
          { primary: true, disabled: this._busy || !this._target, name: "mdi:magnify" }))),
    ];
  }

  /** Why nothing is said about missing devices; empty once it is compared. */
  _compareState() {
    if (this._compared) return [];
    if (this._comparing) return [el("p", { className: "muted" }, t("Comparing …"))];
    if (!this._target) return [];
    return [this._note("warn", t("The gateway is not answering right now. Check its power and network.")),
      el("div", {}, this._button(t("Refresh"), () => this._compareAgain(),
        { disabled: this._busy, name: "mdi:refresh" }))];
  }

  _devices(steps) {
    const { devices, summary } = this._opened;
    const missing = this._missing();
    this._chosenText = el("span", {});
    this._checkButton = this._button(t("Check"), () => this._checkDevices([...this._chosen]),
    { primary: true, name: "mdi:magnify" });
    this._rows = [...missing, ...devices.filter((device) => !missing.includes(device))]
      .map((device) => this._device(device, missing.includes(device)));
    return [
      missing.length > 0 && el("section", { className: "card stack" },
        el("div", { className: "head" }, badge("mdi:access-point-plus", "warn"),
          el("div", { className: "tight" },
            el("h2", {}, missing.length === 1 ? t("{name} is missing on the gateway", { name: placed(missing[0]) })
              : t("{number} devices are missing on the gateway", { number: missing.length })),
            el("p", { className: "muted" }, t("Learn in again first: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.")))),
        el("div", {}, this._button(t("It is learned in"), () => this._compareAgain(),
          { disabled: this._busy, name: "mdi:refresh" }))),
      this._openDevices(missing),
      el("section", { className: "card stack" }, el("h2", {}, t("Bring back devices")), steps,
        el("p", {}, t("Select the devices to bring back, then press “Check”. That only compares, nothing is written yet.")),
        !this._target && !this._comparing && this._note("warn",
          el("p", {}, t("No comparison: the gateway of this backup is not set up here, so the page cannot tell which devices are missing.")),
          this._loaded.length > 0 && el("p", {}, t("To compare with another gateway and write back to it, choose it below."))),
        ...this._compareState(),
        this._gatewaySelect(this._target, (value) => this._compareWith(value), this._target !== this._opened.source),
        devices.length > 8 && this._search,
        el("div", { className: "list" }, ...this._rows),
        this._fold("summary", t("More about this backup"), el("ul", {}, ...summary.map((line) => el("li", {}, line))))),
      el("div", { className: "foot" }, this._chosenText, this._checkButton),
    ];
  }

  _checkDevices(devices) {
    return this._run(() => this._ws("gateway_check", {
      backup_id: this._selected, entry_id: this._target, password: this._password, devices }));
  }

  /** What has not arrived yet when these devices were brought back. */
  _openDevices(missing) {
    const has = (list, id) => list.some((gateway) => gateway.entry_id === id);
    const names = { name: "Name", settings: t("Settings"), links: t("links") };
    // By gateway. One that is gone stands for the same one, added again.
    const open = Object.entries(this._info.open?.[this._selected] || {});
    const devices = this._opened.devices.map((device) => {
      const own = open.filter(([, parts]) => parts[device.id]);
      return { device, parts: Object.keys(names).filter((part) => own.some(([, parts]) => parts[device.id].includes(part))),
        here: this._target && !missing.includes(device) && own.some(([id]) => id === this._target || !has(this._info.gateways, id)) };
    }).filter(({ parts }) => parts.length);
    const here = devices.filter((entry) => entry.here).map(({ device }) => device.id);
    return devices.length > 0 && el("section", { className: "card stack" },
      el("div", { className: "head" }, badge("mdi:progress-wrench", "warn"),
        el("div", { className: "tight" }, el("h2", {}, t("Not confirmed yet")),
          el("p", { className: "muted" }, t(this._openText(this._opened.undo)), " ", t("The page can look what is really still missing. Nothing is written for that.")))),
      el("div", { className: "list" }, ...devices.map(({ device, parts }) => el("div", { className: "head" },
        el("div", { className: "tight" }, el("span", {}, placed(device)),
          el("span", { className: "muted" }, parts.map((part) => names[part]).join(", "))),
        this._iconButton("mdi:close", t("Do not remind me again: {name}", { name: placed(device) }), () => this._run(async () => {
          await this._ws("open_forget", { backup_id: this._selected, devices: [device.id] });
          await this._refresh();
        }), this._busy)))),
      here.length > 0 && el("div", {}, this._button(t("See what is missing"), () => this._checkDevices(here),
        { disabled: this._busy, name: "mdi:magnify" })));
  }

  _device(device, missing) {
    const mark = el("input", { type: "checkbox", checked: this._chosen.has(device.id),
      disabled: missing || this._busy || !this._target, onchange: () => {
        if (mark.checked) this._chosen.add(device.id);
        else this._chosen.delete(device.id);
        this._filter();
      } });
    mark.setAttribute("aria-label", t("Select {name}", { name: placed(device) }));
    // Links are wireless buttons and sensors. The rocker on the device itself is
    // part of its settings, so "0" would only confuse.
    // Name and room as saved come first: they are what is set again by hand.
    const here = [device.ha_name !== device.name && device.ha_name, device.ha_area !== device.location && device.ha_area].filter(Boolean);
    const facts = [device.location, here.length > 0 && t("in Home Assistant: {name}", { name: here.join(", ") }),
      device.parameters > 0 && count(device.parameters, "setting", "settings"),
      device.links > 0 && count(device.links, "wireless button or sensor", "wireless buttons or sensors"), device.id];
    const row = el("label", { className: `device${missing ? " missing" : ""}` }, mark,
      el("span", { className: "tight" }, el("span", {}, device.name || device.id),
        el("span", { className: "muted" }, facts.filter(Boolean).join(" · "))),
      missing && el("span", { className: "tag" }, t("missing")));
    const box = el("div", {}, row, ...device.notes.map((note) => el("p", { className: "muted" }, note)), this._values(device));
    box.dataset.text = [device.name, device.location, ...here, device.id].filter(Boolean).join(" ").toLowerCase();
    return box;
  }

  /** What was saved, for everything that has to be set by hand. */
  _values(device) {
    const { settings, inbound, outbound } = device.values;
    const lists = [[t("Settings"), settings], [t("Wireless buttons and sensors"), inbound], [t("Reports to"), outbound]]
      .filter(([, lines]) => lines.length);
    return lists.length > 0 && this._fold(`values-${device.id}`, t("Saved values"), ...lists.map(([title, lines]) =>
      el("div", { className: "tight" }, el("h3", {}, title), el("ul", {}, ...lines.map((line) => el("li", {}, line))))));
  }

  /** Apply the search and the number of chosen devices without rendering. */
  _filter() {
    if (!this._opened || !this._rows) return;
    const text = this._search.value.trim().toLowerCase();
    for (const row of this._rows) row.hidden = !row.dataset.text.includes(text);
    this._chosenText.textContent = this._chosen.size
      ? t("{devices} selected", { devices: count(this._chosen.size, "device", "devices") }) : t("Select a device first");
    this._checkButton.disabled = this._busy || !this._target || !this._chosen.size;
  }

  _gatewayResult(job, undo = false) {
    const { devices, missing } = job.result;
    const open = devices.filter((device) => device.open?.length);
    return [
      ...missing.map((name) => this._note("warn", t("{name} is missing on the gateway. Learn the device in first.", { name }))),
      ...devices.map((device) => this._deviceResult(device, job.kind === "gateway_check", undo)),
      job.kind === "gateway_restore" && this._info.open?.[job.backup_id] && devices.some((device) => device.errors.length) && this._note("info",
        t("What has not arrived is remembered with this backup under “Not confirmed yet”, also after a restart. You can check and write it again there.")),
      open.some((device) => !device.wrong_code) &&
        this._note("info", t("What could not be read is not written. If the device was only out of radio reach, that can change within hours. The page remembers it: check again later.")),
      ...open.filter((device) => device.wrong_code).map((device) =>
        this._note("warn", t("What could not be read is not written. The gateway lists a wrong secure code for {name}, so waiting will probably not help.", { name: device.title || device.name }))),
    ];
  }

  /** One device of a check or of what was written, with the state it is in. */
  _deviceResult(device, check, undo) {
    const { changes, manual, errors, open = [], values = [], notes = [] } = device;
    const [tone, state] = errors.length ? ["bad", check ? "Not possible" : "Not everything worked"]
      : open.length ? ["warn", "Not confirmed yet"]
      : changes.length ? (check ? ["", "Ready"] : ["good", "Confirmed"])
      : manual.length ? ["warn", "By hand"] : ["good", "Matches"];
    const row = (line) => {
      const value = values.find((entry) => entry.text === line);
      if (!value) return el("li", {}, line);
      return el("li", { className: "value" }, el("span", { className: "muted" }, value.name),
        el("span", {}, el("span", { className: "muted" }, value.before), " → ", el("strong", {}, value.after),
          value.note && el("span", { className: "muted" }, ` ${value.note}`)));
    };
    const list = (title, lines) => lines.length > 0 && el("div", { className: "tight" },
      el("p", { className: "muted" }, title), el("ul", { className: "values" }, ...lines.map(row)));
    return el("div", { className: "result" },
      el("div", { className: "head" },
        el("div", { className: "tight" }, el("h3", {}, device.title || device.name),
          device.place && el("p", { className: "muted" }, device.place)),
        el("span", { className: `tag ${tone || "info"}` }, t(state))),
      list(check ? t("This would be written:") : t("Written and read back:"), changes),
      list(t("Not written, because it could not be read:"), open),
      list(t("You do this yourself:"), manual),
      errors.length > 0 && this._note("bad", ...errors.map((line) => el("p", {}, line))),
      check && notes.length > 0 && this._note("warn", ...notes.map((line) => el("p", {}, line))),
      !errors.length && !changes.length && !manual.length && !open.length &&
        el("p", { className: "muted" }, t(undo ? "There is nothing to undo." : "Already matches the backup.")));
  }
}

if (!customElements.get("opus-backup-panel")) {
  customElements.define("opus-backup-panel", OpusBackupPanel);
}
