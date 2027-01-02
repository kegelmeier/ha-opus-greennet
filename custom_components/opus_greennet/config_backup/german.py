"""German texts of the backup page; the English ones are in the code."""

# ruff: noqa: E501
from __future__ import annotations

GERMAN: dict[str, str] = {
    "The file is too large.": "Die Datei ist zu groß.",
    "The password needs at least {min_password_length} characters.": "Das Passwort braucht mindestens {min_password_length} Zeichen.",
    "This is not an encrypted gateway backup.": "Das ist keine verschlüsselte Gateway-Sicherung.",
    "The file is not valid JSON.": "Die Datei ist kein gültiges JSON.",
    "The file is not an OPUS backup.": "Die Datei ist keine OPUS-Sicherung.",
    "The backup comes from a newer version.": "Die Sicherung stammt von einer neueren Version.",
    "The backup belongs to another integration.": "Die Sicherung gehört zu einer anderen Integration.",
    "The backup is incomplete ({key}).": "Die Sicherung ist unvollständig ({key}).",
    "The backup is damaged (categories).": "Die Sicherung ist beschädigt (categories).",
    "The backup is damaged (configs).": "Die Sicherung ist beschädigt (configs).",
    "The backup is damaged (blueprints).": "Die Sicherung ist beschädigt (blueprints).",
    "The backup is damaged (storage_helpers).": "Die Sicherung ist beschädigt (storage_helpers).",
    "The content is not a gateway backup.": "Der Inhalt ist keine Gateway-Sicherung.",
    "The backup holds more values than can be read.": "Die Sicherung enthält mehr Werte, als gelesen werden können.",
    "The backup holds more than {count} entries of one kind ({key}).": "Die Sicherung enthält mehr als {count} Einträge einer Art ({key}).",
    "The backup holds a name that is too long ({key}).": "Die Sicherung enthält einen zu langen Namen ({key}).",
    "The backup holds more than {count} links for one device. No device can have that many.": "Die Sicherung enthält mehr als {count} Verknüpfungen für ein Gerät. So viele kann kein Gerät haben.",
    "The log is too long. What came after this is missing.": "Das Protokoll ist zu lang. Was danach kam, fehlt.",
    "Further notes from the backup: {count}": "Weitere Hinweise aus der Sicherung: {count}",
    "{name} (according to the backup)": "{name} (laut Sicherung)",
    "Neither the gateway nor Home Assistant knows these buttons or sensors: {names}. Once linked, they control this device directly by radio. Only go on if you know them.": "Weder das Gateway noch Home Assistant kennt diese Taster oder Sensoren: {names}. Sind sie verknüpft, steuern sie dieses Gerät direkt per Funk. Mach nur weiter, wenn du sie kennst.",
    "The gateway still lists links that the device itself does not have: {names}. They are not written.": "Das Gateway führt noch Verknüpfungen, die das Gerät selbst nicht hat: {names}. Sie werden nicht geschrieben.",
    "The gateway backup is damaged.": "Die Gateway-Sicherung ist beschädigt.",
    "Unknown backup.": "Unbekannte Sicherung.",
    "The backup cannot be read.": "Die Sicherung ist nicht lesbar.",
    "The backup is too large to be stored.": "Die Sicherung ist zu groß zum Speichern.",
    "The present state could not be saved, so nothing was changed: {err}": "Der jetzige Stand ließ sich nicht sichern, darum wurde nichts geändert: {err}",
    "The present state is saved, so this can be undone.": "Der jetzige Stand ist gesichert, das lässt sich also rückgängig machen.",
    "What the restore has changed could not be determined.": "Was das Zurückspielen geändert hat, ließ sich nicht feststellen.",
    "The backup from before writing also holds what was not written in the end.": "Die Sicherung von vor dem Schreiben enthält auch, was am Ende nicht geschrieben wurde.",
    "{name} cannot be read and was left alone.": "{name} lässt sich nicht lesen und blieb unverändert.",
    "The options of '{title}' could not be read before. An undo does not set them back.": "Die Optionen von „{title}“ ließen sich vorher nicht lesen. Rückgängig machen setzt sie nicht zurück.",
    "The gateway was called '{title}' before. Please rename it by hand.": "Das Gateway hieß vorher „{title}“. Bitte von Hand umbenennen.",
    "{name} was switched off before. Please do it by hand.": "{name} war vorher ausgeschaltet. Bitte von Hand ausschalten.",
    "{name} was hidden before. Please do it by hand.": "{name} war vorher versteckt. Bitte von Hand verstecken.",
    "{describe_link}: remove": "{describe_link} entfernen",
    "{describe_link} was changed since it was added, please remove it by hand.": "{describe_link} wurde seit dem Ergänzen geändert, bitte von Hand entfernen.",
    "{describe_link}: please remove it by hand, for example with the OPUS ConfigTool. Until then this link keeps working. The list would be empty without it, and the page writes no empty list because some actuators may answer wrongly after that.": "{describe_link} bitte von Hand entfernen, zum Beispiel mit dem OPUS ConfigTool. Bis dahin wirkt diese Verknüpfung weiter. Ohne diesen Eintrag wäre die Liste leer, und eine leere Liste schreibt die Seite nicht, weil manche Aktoren danach falsch antworten könnten.",
    "The device had no name before. The page cannot remove one, please do it by hand.": "Das Gerät hatte vorher keinen Namen. Die Seite kann keinen entfernen, bitte von Hand machen.",
    "{name} is now {new}, before it was {old}. The page did not write this, please check by hand.": "{name} ist jetzt {new}, vorher war es {old}. Das hat die Seite nicht geschrieben, bitte von Hand prüfen.",
    " (not the value that was written back)": " (nicht der zurückgespielte Wert)",
    "The backup no longer exists.": "Die Sicherung gibt es nicht mehr.",
    "Something is already running. Wait until it has finished.": "Es läuft schon ein Vorgang. Warte, bis er fertig ist.",
    "The gateway does not answer.": "Das Gateway antwortet nicht.",
    "The gateway refused the login.": "Das Gateway hat die Anmeldung abgelehnt.",
    "The gateway user is not allowed to do this.": "Der Gateway-Benutzer darf das nicht.",
    "The gateway is still starting. Please try again in a minute.": "Das Gateway startet noch. Bitte in einer Minute noch einmal versuchen.",
    "The login at the gateway has expired. Please try again.": "Die Anmeldung am Gateway ist abgelaufen. Bitte noch einmal versuchen.",
    "The gateway refuses logins for the moment. Please try again in a few minutes.": "Das Gateway lässt gerade keine Anmeldung zu. Bitte in ein paar Minuten noch einmal versuchen.",
    "The certificate of the gateway is not the one that was confirmed. Please check the gateway under Settings > Devices & services.": "Das Zertifikat des Gateways ist nicht das bestätigte. Bitte das Gateway unter Einstellungen > Geräte & Dienste prüfen.",
    "The gateway answered with an error: {text}": "Das Gateway hat mit einem Fehler geantwortet: {text}",
    "The answer holds no data.": "Die Antwort enthält keine Daten.",
    "Unexpected error, see the Home Assistant log for details.": "Unerwarteter Fehler, Details stehen im Protokoll.",
    "The job was cancelled.": "Der Vorgang wurde abgebrochen.",
    "No OPUS gateway is set up, there is nothing to back up.": "Es ist kein OPUS-Gateway eingerichtet, es gibt nichts zu sichern.",
    "Note: {line}": "Hinweis: {line}",
    "No OPUS gateway is set up.": "Es ist kein OPUS-Gateway eingerichtet.",
    "Please check first, then restore.": "Bitte zuerst prüfen, dann zurückspielen.",
    (
        "This version of Home Assistant does not fit: {commands} is "
        "missing. Nothing was written. Update the integration."
    ): "Diese Version von Home Assistant passt nicht: {commands} fehlt. Es wurde nichts geschrieben. Aktualisiere die Integration.",
    "The gateway is not connected. Add it again first.": "Das Gateway ist nicht verbunden. Füge es zuerst wieder hinzu.",
    "The backup was changed since the check. Please check again.": "Die Sicherung wurde seit dem Prüfen geändert. Bitte neu prüfen.",
    (
        "Home Assistant has changed since the check. Nothing was written, please "
        "check again."
    ): (
        "Home Assistant hat sich seit dem Prüfen geändert. Es wurde nichts "
        "geschrieben, bitte neu prüfen."
    ),
    (
        "The gateway was reloaded or removed in Home Assistant meanwhile. Please "
        "start again."
    ): (
        "Das Gateway wurde inzwischen in Home Assistant neu geladen oder entfernt. "
        "Bitte noch einmal starten."
    ),
    "The gateway is not connected.": "Das Gateway ist nicht verbunden.",
    "Select at least one device.": "Wähle mindestens ein Gerät aus.",
    "A selected device is not in the backup.": "Ein gewähltes Gerät steht nicht in der Sicherung.",
    "The gateway is still reading in this device. Wait about a minute, then "
    "check again. If it stays like this, learn it in once more.": "Das Gateway "
    "liest dieses Gerät noch ein. Warte etwa eine Minute und prüfe dann noch "
    "einmal. Bleibt es dabei, lerne es noch einmal an.",
    "The device profile is missing or invalid. Nothing is written.": "Das Geräteprofil fehlt oder ist ungültig. Es wird nichts geschrieben.",
    "Nothing is written to this device. Please check again.": "An dieses Gerät wird nichts geschrieben. Bitte noch einmal prüfen.",
    "{name} = {value}: the device has settings for each channel, please set it by hand.": "{name} = {value}: Das Gerät hat Einstellungen je Kanal, bitte von Hand setzen.",
    "Missing on the gateway: learn it in first": "Fehlt am Gateway: zuerst anlernen",
    "Please check first, then write back.": "Bitte zuerst prüfen, dann zurückspielen.",
    "The gateway did not return the requested device.": "Das Gateway hat nicht das angeforderte Gerät gemeldet.",
    "Changed in the meantime, so they were not sent.": "Haben sich inzwischen geändert und wurden darum nicht gesendet.",
    "The links were not sent, because the settings are not written.": (
        "Die Verknüpfungen wurden nicht gesendet, weil die Einstellungen nicht "
        "geschrieben sind."
    ),
    "Changed since the check.": "Hat sich seit dem Prüfen geändert.",
    (
        "The device could not be read afterwards. Possibly only a part has "
        "arrived. Please check again."
    ): (
        "Das Gerät ließ sich danach nicht auslesen. Es kann sein, dass nur ein "
        "Teil angekommen ist. Bitte neu prüfen."
    ),
    "Not accepted: {c}": "Nicht übernommen: {c}",
    "Room": "Raum",
    # What changed between two backups.
    (
        "{label}: it is not known whether it was on. Please check after the restore "
        "whether it is on or off."
    ): (
        "{label}: Es ist nicht bekannt, ob sie an war. Bitte nach dem "
        "Zurückspielen prüfen, ob sie an oder aus ist."
    ),
    (
        "{label} is not working right now. Please reload the automations and check "
        "whether it is on or off."
    ): (
        "{label} funktioniert gerade nicht. Bitte die Automationen neu laden und "
        "prüfen, ob sie an oder aus ist."
    ),
    (
        "The backup does not know whether these automations are on, because they are "
        "not working right now: {names}"
    ): (
        "Die Sicherung weiß nicht, ob diese Automationen an sind, weil sie gerade "
        "nicht funktionieren: {names}"
    ),
    (
        "Note: this backup was made by an older version, which saved less. What is "
        "shown as new can have been there before."
    ): (
        "Hinweis: Diese Sicherung stammt aus einer älteren Fassung, die weniger "
        "gesichert hat. Was als neu angezeigt wird, kann schon da gewesen sein."
    ),
    "Categories": "Kategorien",
    (
        "{label} was written, but Home Assistant does not load it. Does "
        "configuration.yaml include {kind}s.yaml?"
    ): (
        "{label} wurde geschrieben, aber Home Assistant lädt es nicht. Ist "
        "{kind}s.yaml in der configuration.yaml eingebunden?"
    ),
    (
        "{entity_id} is in a YAML file and still names what is gone. Please "
        "replace it there: {names}"
    ): (
        "{entity_id} steht in einer YAML-Datei und nennt noch IDs, die es nicht mehr "
        "gibt. Bitte dort ersetzen: {names}"
    ),
    (
        '{label} exists, but Home Assistant cannot read it. "Overwrite" brings '
        "the saved version back."
    ): (
        "{label} ist vorhanden, aber Home Assistant kann es nicht lesen. "
        "„Überschreiben“ holt die gesicherte Fassung zurück."
    ),
    "{name} is now {new}, before it was {old}.": (
        "{name} ist jetzt {new}, vorher war es {old}."
    ),
    (
        "{name} = {value}: does not go together with {other}, please set both by hand."
    ): "{name} = {value}: passt nicht zu {other}, bitte beide von Hand einstellen.",
    "The link {link} was there before and is now missing.": (
        "Die Verknüpfung {link} war vorher da und fehlt jetzt."
    ),
    "The link {link} is now there, but was not sent.": (
        "Die Verknüpfung {link} ist jetzt da, wurde aber nicht gesendet."
    ),
    "The link {link} is now there more than once.": (
        "Die Verknüpfung {link} ist jetzt mehrfach da."
    ),
    "Read back and confirmed": "Zurückgelesen und bestätigt",
    "Nothing can be deleted while a job is running.": "Während eines Vorgangs lässt sich nichts löschen.",
    "Automations": "Automationen",
    "Scripts": "Skripte",
    "Scenes": "Szenen",
    "Devices": "Geräte",
    "Entities": "Entitäten",
    "Floors": "Etagen",
    "Areas": "Bereiche",
    "Helpers": "Helfer",
    "Not a gateway backup.": "Keine Gateway-Sicherung.",
    "Unknown version {version}.": "Unbekannte Version {version}.",
    "/devices: no device list in the answer.": "/devices: keine Geräteliste in der Antwort.",
    "{count} entries without a valid device ID left out": "{count} Einträge ohne gültige Geräte-ID ausgelassen",
    "System information read.": "Systeminformationen gelesen.",
    "Device list read: {count} devices.": "Geräteliste gelesen: {count} Geräte.",
    (
        "Reading {count} actuators over the radio, one after the other. This takes "
        "a few minutes."
    ): (
        "Funkabfrage bei {count} Aktoren, eine nach der anderen. Das dauert einige "
        "Minuten."
    ),
    "[{number}/{count}] {name}: {count_2} parts read": "[{number}/{count}] {name}: {count_2} Teile gelesen",
    "Asking once more for {count} parts.": "Noch einmal werden {count} Teile abgefragt.",
    "Asking once more for 1 part.": "Noch einmal wird 1 Teil abgefragt.",
    (
        "{count} part is still missing. Waiting {seconds} s, then attempt "
        "{attempt} of {rounds}."
    ): (
        "{count} Teil fehlt noch. {seconds} s Pause, dann Versuch {attempt} von "
        "{rounds}."
    ),
    (
        "{count} parts are still missing. Waiting {seconds} s, then attempt "
        "{attempt} of {rounds}."
    ): (
        "{count} Teile fehlen noch. {seconds} s Pause, dann Versuch {attempt} von "
        "{rounds}."
    ),
    "no answer": "keine Antwort",
    "skipped": "ausgelassen",
    "wrong secure code": "falscher Sicherheitscode",
    "The gateway lists a wrong secure code for this device, so backing up again "
    "will probably not help.": "Das Gateway meldet für dieses Gerät einen falschen "
    "Sicherheitscode, erneutes Sichern hilft dann wahrscheinlich nicht.",
    "read": "gelesen",
    "Calendars of {count} heating zones read.": "Kalender von {count} Heizzonen gelesen.",
    "Backup of {created} ({gateway_header})": "Sicherung vom {created} ({gateway_header})",
    (
        "Devices: {count} (with name {named}, with room {located}, with stored "
        "parameters {with_cfg})"
    ): (
        "Geräte: {count} (mit Namen {named}, mit Raum {located}, mit gespeicherten "
        "Parametern {with_cfg})"
    ),
    "Profiles: ": "Profile: ",
    "Radio readout: {complete} of {count} actuators complete": "Funkabfrage: {complete} von {count} Aktoren vollständig",
    "settings": "Einstellungen",
    "settings (as of {time})": "Einstellungen (Stand {time})",
    "settings (time unknown)": "Einstellungen (Stand unbekannt)",
    "links": "Verknüpfungen",
    "links (time unknown)": "Verknüpfungen (Stand unbekannt)",
    "repeater mode": "Repeater",
    "heating calendar": "Heizkalender",
    "repeater mode (time unknown)": "Repeater (Stand unbekannt)",
    "Not read by radio, the backup holds what the gateway had stored: {parts}": "Per Funk nicht gelesen, gesichert ist der Stand aus dem Speicher des Gateways: {parts}",
    "Result: incomplete. The gateway stopped answering during the backup.": "Ergebnis: Unvollständig. Das Gateway hat während der Sicherung nicht mehr geantwortet.",
    "Result: incomplete. Missing: {parts}": "Ergebnis: Unvollständig. Es fehlt: {parts}",
    (
        "Result: successful, with a note. Everything is there, but for these actuators "
        "stored values are older than 24 hours or of unknown age: {names}"
    ): (
        "Ergebnis: Erfolgreich mit Hinweis. Alles ist da, aber bei diesen Aktoren sind "
        "gespeicherte Werte älter als 24 Stunden oder ihr Alter ist unbekannt: {names}"
    ),
    (
        "Result: successful, with a note. Entries of the gateway without a valid device "
        "ID were left out."
    ): (
        "Ergebnis: Erfolgreich mit Hinweis. Einträge des Gateways ohne gültige "
        "Geräte-ID wurden ausgelassen."
    ),
    (
        "Result: successful. Everything is there, for {count} actuators partly from "
        "what the gateway had stored within the last 24 hours."
    ): (
        "Ergebnis: Erfolgreich. Alles ist da, bei {count} Aktoren teilweise aus dem "
        "Speicher des Gateways, höchstens 24 Stunden alt."
    ),
    "Result: successful. Everything is there.": "Ergebnis: Erfolgreich. Alles ist da.",
    "last signal {dbm} dBm": "letztes Signal {dbm} dBm",
    "last signal {dbm} dBm ({time})": "letztes Signal {dbm} dBm ({time})",
    "Reception: {signal}": "Empfang: {signal}",
    "Missing, the gateway had not stored it either: {parts}": "Fehlt, auch das Gateway hatte dazu nichts gespeichert: {parts}",
    "Calendars: {count}": "Kalender: {count}",
    "Radio readout: not done (gateway cache only)": "Funkabfrage: nicht ausgeführt (nur Gateway-Cache)",
    "Errors: {count}": "Fehler: {count}",
    (
        "The gateway stopped answering: {err} The backup ends here and keeps what "
        "was read until then."
    ): (
        "Das Gateway antwortet nicht mehr: {err} Die Sicherung endet hier und behält, "
        "was bis dahin gelesen wurde."
    ),
    "Incomplete: the gateway stopped answering while it was read ({err})": "Unvollständig: Das Gateway hat beim Lesen nicht mehr geantwortet ({err})",
    "Several reads failed. Waiting {seconds} s.": "Mehrere Abfragen sind fehlgeschlagen. {seconds} s Pause.",
    "The gateway did not answer in time. Waiting {seconds} s.": "Das Gateway hat nicht rechtzeitig geantwortet. {seconds} s Pause.",
    "Dimming mode": "Dimmverfahren",
    "External input function": "Funktion externer Eingang",
    "Rocker A function": "Funktion Wippe A",
    "Rocker B function": "Funktion Wippe B",
    "Brightness threshold": "Helligkeitsschwelle",
    "Long press time": "Zeit langer Druck",
    "Lower dimming limit": "Untere Dimmgrenze",
    "Maximum holding time": "Maximale Haltezeit",
    "Operating mode": "Betriebsart",
    "Dimming ramp": "Dimmrampe",
    "Slat rotation time": "Drehzeit der Lamellen",
    "Short press time": "Zeit kurzer Druck",
    "Switch-off warning": "Ausschaltwarnung",
    "Warning signal duration": "Dauer des Warnsignals",
    "Timer after a long press": "Timer bei langem Druck",
    "Upper dimming limit": "Obere Dimmgrenze",
    "Travel time": "Laufzeit",
    "Repeater: {state}": "Repeater: {state}",
    "channel {channel}": "Kanal {channel}",
    "rocker {value}": "Wippe {value}",
    "{deviceid} has unknown details, please link it by hand.": "{deviceid} enthält unbekannte Angaben, bitte von Hand verknüpfen.",
    "{describe_link} is already linked with other values, please check by hand.": (
        "{describe_link} ist schon mit anderen Werten verknüpft, bitte von Hand prüfen."
    ),
    "{describe_link}: add": "{describe_link} ergänzen",
    (
        "The device is learned in with another profile ({eep}) than in the backup "
        "({eep_2}). Nothing is written."
    ): (
        "Das Gerät ist mit einem anderen Profil angelernt ({eep}) als in der "
        "Sicherung ({eep_2}). Es wird nichts geschrieben."
    ),
    (
        "Set the room “{location}” in the gateway by hand, the gateway does not "
        "accept it here."
    ): (
        "Raum „{location}“ im Gateway von Hand setzen, das Gateway nimmt ihn hier "
        "nicht an."
    ),
    (
        "Check the settings of this sensor by hand: it sleeps most of the time and "
        "cannot be reached reliably over the radio."
    ): (
        "Einstellungen dieses Sensors von Hand prüfen: Er schläft meist und ist "
        "per Funk nicht verlässlich erreichbar."
    ),
    "Settings cannot be read: {err}": "Einstellungen nicht lesbar: {err}",
    "{name} = {value}: the device does not accept this, please check by hand.": "{name} = {value}: nimmt das Gerät so nicht an, bitte von Hand prüfen.",
    "Not confirmed yet: {reason}": "Noch nicht bestätigt: {reason}",
    "{reason} Sent, but not confirmed.": "{reason} Gesendet, aber nicht bestätigt.",
    "in Home Assistant: {name}": "in Home Assistant: {name}",
    "Links cannot be read: {err}": "Verknüpfungen nicht lesbar: {err}",
    "unknown": "unbekannt",
    "the answer leaves out links the gateway knows.": "In der Antwort fehlen Verknüpfungen, die das Gateway kennt.",
    "{name}: different now, but not written.": "{name}: jetzt anders, aber nicht geschrieben.",
    "unexpected answer.": "unerwartete Antwort.",
    "Button/sensor": "Taster/Sensor",
    "Receiver": "Empfänger",
    "{title} sent": "{title} gesendet",
    "Nothing to write": "Nichts zu schreiben",
    "Settings": "Einstellungen",
    "Links": "Verknüpfungen",
    "{msg_type}: no answer": "{msg_type}: keine Antwort",
    "Summary": "Zusammenfassung",
    "Nothing is changed automatically.": "Automatisch geändert wird nichts.",
    "No change confirmed.": "Keine Änderung bestätigt.",
    "Nothing is missing. Existing items stay, even if they differ.": "Es fehlt nichts. Vorhandenes bleibt, auch wenn es abweicht.",
    "Nothing to do.": "Nichts zu tun.",
    "The content of the backup runs": "Die Inhalte aus der Sicherung führen aus",
    "Existing items will then point to other devices or entities": "Vorhandenes zeigt danach auf andere Geräte oder Entitäten",
    "To be done by hand ({count})": "Von Hand zu erledigen ({count})",
    "Errors ({count})": "Fehler ({count})",
    "The options flow ended with {type}": "Optionsfluss endete mit {type}",
    (
        "Dashboard '{title}' is defined in YAML. It is backed up but not written "
        "by a restore."
    ): (
        "Dashboard '{title}' ist in YAML definiert. Es wird gesichert, beim "
        "Restore aber nicht geschrieben."
    ),
    "shows the web page {url}": "zeigt die Webseite {url}",
    "loads a picture or style from {url}": "lädt ein Bild oder einen Stil von {url}",
    "has a text that is only put together when it is shown and can load pictures from addresses not listed here": (
        "enthält einen Text, der erst beim Anzeigen entsteht und Bilder von Adressen "
        "laden kann, die hier nicht stehen"
    ),
    "uses the web address {url}": "nutzt die Webadresse {url}",
    "uses an address that is only known when it runs": (
        "nutzt eine Adresse, die erst beim Ausführen entsteht"
    ),
    "has the web address {url} in a text": "enthält in einem Text die Adresse {url}",
    "opens the web page {url}": "öffnet die Webseite {url}",
    "uses the add-on {name}, which may run code": (
        "nutzt die Erweiterung {name}, die Code ausführen kann"
    ),
    "an action from an input (!input)": "eine Aktion aus einer Eingabe (!input)",
    "fires the event {name}": "löst das Ereignis {name} aus",
    "fires an event from an input (!input)": (
        "löst ein Ereignis aus einer Eingabe aus (!input)"
    ),
    "{domain}: {type} (device action)": "{domain}: {type} (Geräteaktion)",
    "an action whose name is only known when it runs": "eine Aktion, deren Name erst beim Ausführen entsteht",
    "No entries of the integration '{integration}' found.": "Keine Einträge der Integration '{integration}' gefunden.",
    "address unknown": "Adresse unbekannt",
    "  Entry '{title}' ({state}), gateway {address}": "  Eintrag '{title}' ({state}), Gateway {address}",
    (
        "No gateway ID was found for '{title}'. Matching then uses the full "
        "unique_id (same gateway only)."
    ): (
        "Für '{title}' wurde keine Gateway-ID gefunden. Zuordnung läuft dann über "
        "die volle unique_id (nur gleiches Gateway)."
    ),
    (
        "{ref} is defined in YAML and is not backed up (it is in "
        "configuration.yaml or in packages)."
    ): (
        "{ref} ist in YAML definiert und wird nicht gesichert (liegt in der "
        "configuration.yaml bzw. in packages)."
    ),
    (
        "Helpers are not backed up. Automations that use some only work after a "
        "restore if the helpers still exist."
    ): (
        "Helfer sind nicht gesichert. Automationen, die welche nutzen, laufen nach "
        "dem Zurückspielen nur, wenn die Helfer noch da sind."
    ),
    (
        "Blueprint {kind}/{path}: the file cannot be read or lies outside the "
        "blueprint folder. Only the reference is backed up."
    ): (
        "Blueprint {kind}/{path}: Die Datei ist nicht lesbar oder liegt außerhalb "
        "des Blueprint-Ordners. Nur der Verweis ist gesichert."
    ),
    "The options of helper '{title}' ({domain}) could not be read.": "Optionen von Helfer '{title}' ({domain}) konnten nicht gelesen werden.",
    "{names} (according to the backup) → {names_2}": "{names} (laut Sicherung) → {names_2}",
    (
        "{label}: {entity_id} cannot be renamed to {wanted}, that ID is already "
        "taken. What is created from the backup uses {entity_id}. Existing "
        "automations and dashboards stay with {wanted}, please check."
    ): (
        "{label}: {entity_id} kann nicht in {wanted} umbenannt werden, die ID ist "
        "schon vergeben. Was aus der Sicherung angelegt wird, nutzt {entity_id}. "
        "Vorhandene Automationen und Dashboards bleiben bei {wanted}, bitte prüfen."
    ),
    "Entities renamed": "Entitäten umbenannt",
    "rename {entity_id} to {wanted}": "{entity_id} in {wanted} umbenennen",
    "Entities adjusted": "Entitäten angepasst",
    "adjust {entity_id}: {names}": "{entity_id} anpassen: {names}",
    "Entity options set": "Entitäts-Optionen gesetzt",
    "{entity_id}: set options '{domain}'": "{entity_id}: Optionen '{domain}' setzen",
    "Floors, labels, categories, areas": "Etagen, Labels, Kategorien, Bereiche",
    "Floors created": "Etagen angelegt",
    "Labels created": "Labels angelegt",
    "Categories created": "Kategorien angelegt",
    "Areas created": "Bereiche angelegt",
    "Areas with a new ID (references are rewritten): ": "Bereiche mit neuer ID (Verweise werden umgeschrieben): ",
    ("Check templates with area_entities('...') or similar for the new area IDs: "): (
        "Templates mit area_entities('...') o. ä. auf die neuen Bereichs-IDs prüfen: "
    ),
    (
        "Check templates with floor_areas('...') or similar for the new floor IDs: "
    ): "Templates mit floor_areas('...') o. ä. auf die neuen Etagen-IDs prüfen: ",
    (
        "Check templates with label_entities('...') or similar for the new label IDs: "
    ): "Templates mit label_entities('...') o. ä. auf die neuen Label-IDs prüfen: ",
    "create '{name}'": "'{name}' anlegen",
    "Devices and entities of {integration}": "Geräte und Entitäten von {integration}",
    (
        " Home Assistant found a gateway at {names}: Settings > Devices & services "
        "> Discovered."
    ): (
        " Home Assistant hat ein Gateway unter {names} gefunden: Einstellungen > "
        "Geräte & Dienste > Entdeckt."
    ),
    " Address according to the backup: {names}.": " Adresse laut Sicherung: {names}.",
    (
        "There is no entry of {integration}. Add the gateway first, then repeat "
        "the restore.{hint}"
    ): (
        "Kein Eintrag von {integration} vorhanden. Erst das Gateway hinzufügen, "
        "dann den Restore wiederholen.{hint}"
    ),
    "Target: '{title}' ({state})": "Ziel: '{title}' ({state})",
    (
        "Gateway '{title}' is not set up. Its devices are left out. Add the "
        "gateway and restore again."
    ): (
        "Gateway '{title}' ist nicht eingerichtet. Seine Geräte werden "
        "ausgelassen. Gateway hinzufügen und noch einmal zurückspielen."
    ),
    "Device '{name_by_user}' is missing on the gateway (not learned in?).": "Gerät '{name_by_user}' fehlt am Gateway (nicht angelernt?).",
    "Device '{name}'": "Gerät '{name}'",
    "Devices adjusted": "Geräte angepasst",
    "adjust device '{name_by_user}': {names}": "Gerät '{name_by_user}' anpassen: {names}",
    "Entity": "Entität",
    "{count} of {count_2} entities matched, {value} of {count_3} devices.": "{count} von {count_2} Entitäten zugeordnet, {value} von {count_3} Geräten.",
    (
        "{missing_entities} saved entities do not exist in the target (devices are "
        "missing or have other functions)."
    ): (
        "{missing_entities} gesicherte Entitäten gibt es am Ziel nicht (Geräte "
        "fehlen oder Funktionen sind anders)."
    ),
    "{label} now runs at {host}, the backup has {host_2}.": "{label} läuft jetzt unter {host}, gesichert war {host_2}.",
    "Gateway settings applied": "Gateway-Einstellungen gesetzt",
    (
        "{label}: '{key}' was on in the backup. Please confirm that yourself in "
        "the options of the entry."
    ): (
        "{label}: '{key}' war in der Sicherung eingeschaltet. Das bestätigst du "
        "bitte selbst in den Optionen des Eintrags."
    ),
    "{label}: options {names}": "{label}: Optionen {names}",
    "{label}: travel times of blinds: {n}": "{label}: Fahrzeiten von Jalousien: {n}",
    "{label}: the travel times cannot be stored.": "{label}: Die Fahrzeiten lassen sich nicht speichern.",
    "{label}: please reload the entry, the travel times of the blinds only count then.": "{label}: Bitte den Eintrag neu laden, erst dann gelten die Fahrzeiten der Jalousien.",
    "{label}: options cannot be changed (HTTP {status})": "{label}: Optionen nicht änderbar (HTTP {status})",
    "{label}: options: HTTP {status}: {result}": "{label}: Optionen: HTTP {status}: {result}",
    "{label}: the options have several steps, please set them yourself.": "{label}: Die Optionen haben mehrere Schritte, bitte selbst setzen.",
    "{label}: options not accepted ({type})": "{label}: Optionen nicht übernommen ({type})",
    "Helpers (input_*, counters, timers, schedules)": "Helfer (input_*, Zähler, Timer, Zeitpläne)",
    "{domain} not available: {err}": "{domain} nicht verfügbar: {err}",
    "Helpers updated": "Helfer aktualisiert",
    "set {entity_id} back to the backup": "{entity_id} auf Stand der Sicherung bringen",
    "Helper": "Helfer",
    "{entity_id} already exists (YAML?), not created.": "{entity_id} existiert schon (YAML?), nicht angelegt.",
    "Helpers created": "Helfer angelegt",
    "create {entity_id} ('{name}')": "{entity_id} anlegen ('{name}')",
    "Leftovers of deleted helpers removed": "Reste gelöschter Helfer entfernt",
    "remove {entity_id} (its helper is gone)": "{entity_id} entfernen (der Helfer dazu fehlt)",
    "Helpers skipped, integrations cannot be read: {err}": "Helfer übersprungen, Integrationen unlesbar: {err}",
    (
        "Helper '{title}' skipped: the integration '{domain}' is not a helper in "
        "this Home Assistant or is not installed."
    ): (
        "Helfer '{title}' übersprungen: Die Integration '{domain}' ist in diesem "
        "Home Assistant kein Helfer oder nicht installiert."
    ),
    "Helpers (switch as X, groups, templates, ...)": "Helfer (Schalter als X, Gruppen, Templates, ...)",
    "Helper '{title}' ({domain})": "Helfer '{title}' ({domain})",
    "{label}: the options are missing in the backup, create it by hand.": "{label}: Optionen fehlen in der Sicherung, von Hand anlegen.",
    "{label}: {source} is still missing, helper not created.": "{label}: {source} fehlt noch, Helfer nicht angelegt.",
    "create {label}": "{label} anlegen",
    " for {entity_id}": " für {entity_id}",
    "{label}: title not set ({err})": "{label}: Titel nicht gesetzt ({err})",
    "{label}: the options could not be compared, please check yourself.": "{label}: Optionen ließen sich nicht vergleichen, bitte selbst prüfen.",
    "{label}: the flow does not start (HTTP {status}: {result})": "{label}: Flow startet nicht (HTTP {status}: {result})",
    "{label}: aborted ({reason})": "{label}: abgebrochen ({reason})",
    "{label}: type '{helper_type}' is not in the menu {choices}": "{label}: Typ '{helper_type}' nicht im Menü {choices}",
    "{label}: refused {errors}": "{label}: abgelehnt {errors}",
    "{label}: values are missing for {missing}": "{label}: Werte fehlen für {missing}",
    "{label}: unexpected answer {kind}": "{label}: unerwartete Antwort {kind}",
    "{label}: the flow does not end": "{label}: Flow endet nicht",
    "Scripts, scenes, automations": "Skripte, Szenen, Automationen",
    "{entity_domain} (scene)": "{entity_domain} (Szene)",
    "Dashboards cannot be read: {err}": "Dashboards nicht lesbar: {err}",
    "{label} is YAML, please copy it by hand.": "{label} ist YAML, bitte von Hand übernehmen.",
    "Dashboards created": "Dashboards angelegt",
    "{label}: cannot be read ({err})": "{label}: nicht lesbar ({err})",
    ('{label} differs from the backup. "Overwrite" brings the saved version back.'): (
        "{label} weicht von der Sicherung ab. Mit 'Überschreiben' wird die "
        "gesicherte Fassung eingespielt."
    ),
    "Dashboards written": "Dashboards geschrieben",
    (
        "{kept_ids} devices or entities of the backup still exist under their old "
        "internal ID. Automations and dashboards keep pointing there."
    ): (
        "{kept_ids} Geräte oder Entitäten aus der Sicherung sind noch unter ihrer "
        "alten internen ID vorhanden. Automationen und Dashboards zeigen weiter "
        "dorthin."
    ),
    "References repaired": "Verweise repariert",
    "{kind} '{name}': replace old device and entity IDs": "{kind} '{name}': alte Geräte-/Entitäts-IDs ersetzen",
    "{label} skipped: the path leaves the folder.": "{label} übersprungen: Der Pfad verlässt den Ordner.",
    (
        "{label} is missing and its content is not in the backup. Import it by "
        "hand, otherwise automations that use it stay empty."
    ): (
        "{label} fehlt und der Inhalt ist nicht in der Sicherung. Von Hand "
        "importieren, sonst bleiben Automationen damit leer."
    ),
    " Source according to the backup: {source}": " Quelle laut Sicherung: {source}",
    "Blueprints created": "Blueprints angelegt",
    "blueprint only searched roughly, please have a look": "Blueprint nur grob durchsucht, bitte ansehen",
    (
        "{label} skipped: it reads more files, secrets or environment variables "
        "with {names}. Please have a look and create it by hand."
    ): (
        "{label} übersprungen: Er liest mit {names} weitere Dateien, Geheimnisse "
        "oder Umgebungsvariablen. Bitte ansehen und von Hand anlegen."
    ),
    (
        "{label} skipped: its content could not be checked. Please have a look and "
        "create it by hand."
    ): (
        "{label} übersprungen: Sein Inhalt ließ sich nicht prüfen. Bitte ansehen und "
        "von Hand anlegen."
    ),
    (
        "{label} exists but could not be compared with the backup. Please check "
        "yourself."
    ): (
        "{label} ist vorhanden, ließ sich aber nicht mit der Sicherung "
        "vergleichen. Bitte selbst prüfen."
    ),
    "Blueprints overwritten": "Blueprints überschrieben",
    "overwrite {label} (comments in the YAML get lost)": "{label} überschreiben (Kommentare im YAML gehen verloren)",
    "Backup of {created_at} (HA {ha_version}), target HA {ha_version_2}": "Sicherung, Stand {created_at} (HA {ha_version}), Ziel HA {ha_version_2}",
    "Note from the backup: {line}": "Hinweis aus der Sicherung: {line}",
    "Helpers (input_*)": "Helfer (input_*)",
    "Automations, scripts, scenes": "Automationen, Skripte, Szenen",
    "~ Gateway replaced: {prefix} -> {prefix_2}": "~ Gateway getauscht: {prefix} -> {prefix_2}",
    "Backup of {created_at} (HA {ha_version}) against now (HA {ha_version_2})": (
        "Sicherung, Stand {created_at} (HA {ha_version}) gegen jetzt (HA {ha_version_2})"
    ),
    "Dry run: nothing is changed.": "Trockenlauf: Es wird nichts geändert.",
    "This was a dry run. Nothing was changed.": "Das war ein Trockenlauf. Geändert wurde nichts.",
    "Overview": "Übersicht",
    "overwrite {label}": "{label} überschreiben",
    (
        "finish {label}: take out 'initial_state: false', which an interrupted "
        "restore leaves behind"
    ): (
        "{label} fertigstellen: „initial_state: false“ herausnehmen, das ein "
        "abgebrochenes Zurückspielen zurücklässt"
    ),
    (
        "{label} names entities whose ID changes with the restore. Please check "
        "it: {names}"
    ): (
        "{label} verwendet Entitäten, deren ID sich durch das Zurückspielen "
        "ändert. Bitte prüfen: {names}"
    ),
    "{old} → {new}, {old} is another entity then": (
        "{old} → {new}, {old} ist danach eine andere Entität"
    ),
    "Automations/scripts/scenes written": "Automationen/Skripte/Szenen geschrieben",
    "write {label}": "{label} schreiben",
    "repair references in {label}": "{label} Verweise reparieren",
    "Timer": "Timer",
    "Routing": "Routing",
    "LED channel": "LED-Kanal",
    "LED colour": "LED-Farbe",
    "Channel 1": "Kanal 1",
    "Channel 2": "Kanal 2",
    "Channel 1 + 2": "Kanal 1 + 2",
    "Inactive": "Inaktiv",
    "Trailing edge": "Phasenabschnitt",
    "Leading edge": "Phasenanschnitt",
    "Both": "Beide",
    "Green": "Grün",
    "Off": "Aus",
    "Red": "Rot",
    "Bottom on": "Unten EIN",
    "Toggle": "Umschalten",
    "Top on": "Oben EIN",
    "States: yes": "Zustände: ja",
    "States: no": "Zustände: nein",
    "see the Home Assistant log": "siehe Home-Assistant-Protokoll",
    "{label}: the backup does not say what {names} were set to, please check.": "{label}: In der Sicherung steht nicht, wie {names} eingestellt war, bitte prüfen.",
    "{label}: {names} differ from the backup and cannot be set here, please check.": "{label}: {names} weicht von der Sicherung ab und lässt sich hier nicht setzen, bitte prüfen.",
    "{entity_id}: its own area was not accepted, set the area on the device ({err})": "{entity_id}: Der eigene Bereich wurde nicht angenommen, bitte den Bereich am Gerät setzen ({err})",
    "Area '{name}': its sensor {entity_id} does not exist.": "Bereich '{name}': Der Sensor {entity_id} ist nicht vorhanden.",
    "Area '{name}': set {names}": "Bereich '{name}': {names} setzen",
    "Area sensors set": "Sensoren von Bereichen gesetzt",
    "Automations turned off": "Automationen ausgeschaltet",
    "turn off {label}, as in the backup": "{label} ausschalten, wie in der Sicherung",
    "Automations turned on": "Automationen eingeschaltet",
    "turn on {label}, as in the backup": "{label} einschalten, wie in der Sicherung",
    "{label}: could not be turned on ({err})": "{label}: ließ sich nicht einschalten ({err})",
    "{label}: could not be turned off ({err})": "{label}: ließ sich nicht ausschalten ({err})",
    "{label}: could not be loaded again ({err})": "{label}: ließ sich nicht neu laden ({err})",
    "{label} is off, in the backup it was on.": "{label} ist aus, in der Sicherung war sie an.",
    "{label} is on, in the backup it was off.": "{label} ist an, in der Sicherung war sie aus.",
    "'{name}' is not created: another one was given this name after the backup, please check.": "'{name}' wird nicht angelegt: Der Name wurde nach der Sicherung anderweitig vergeben, bitte prüfen.",
    "'{current}' cannot get its name '{name}' back: another one has it now, please check.": "'{current}' kann nicht wieder '{name}' heißen: Der Name ist inzwischen anderweitig vergeben, bitte prüfen.",
    "{label} is not created: there is another one with this title and other options, please check.": "{label} wird nicht angelegt: Es gibt einen anderen mit diesem Titel und anderen Einstellungen, bitte prüfen.",
    "{label} is in YAML now and is not changed. The backup has a version of it that was made in Home Assistant.": "{label} liegt jetzt in YAML und wird nicht geändert. Die Sicherung enthält eine Fassung, die in Home Assistant angelegt war.",
    "Floors, labels, categories, areas updated": "Etagen, Labels, Kategorien, Bereiche angepasst",
    "set '{name}' back to the backup: {names}": "'{name}' auf den Stand der Sicherung setzen: {names}",
    "Not backed up, because they are in YAML files that Home Assistant does not edit: {names}": "Nicht gesichert, weil sie in YAML-Dateien stehen, die Home Assistant nicht bearbeitet: {names}",
    "Not backed up, because Home Assistant could not read them (HTTP {status}): {names}. A !secret in the same file is a common reason.": "Nicht gesichert, weil Home Assistant sie nicht lesen konnte (HTTP {status}): {names}. Oft liegt es an einem !secret in derselben Datei.",
    "{label}: the ID {wanted} is already taken, it will get another one. Existing automations and dashboards stay with {wanted}, please check.": "{label}: Die ID {wanted} ist schon vergeben, es wird eine andere. Vorhandene Automationen und Dashboards bleiben bei {wanted}, bitte prüfen.",
    "{entity_id} is not created: there is another helper named '{name}' with other values, please check.": "{entity_id} wird nicht angelegt: Es gibt einen anderen Helfer namens '{name}' mit anderen Werten, bitte prüfen.",
    "{label}: title, now '{title}'": "{label}: Titel, jetzt '{title}'",
    "{label}: set {names}": "{label}: {names} setzen",
    "Wrong password, or the file is damaged.": "Falsches Passwort, oder die Datei ist beschädigt.",
    (
        "Write access to devices is off. Turn it on under Settings > Devices & "
        "services > Opus GreenNet Bridge > Configure."
    ): (
        "Der Schreibzugriff auf Geräte ist aus. Schalte ihn unter Einstellungen > "
        "Geräte & Dienste > Opus GreenNet Bridge > Konfigurieren ein."
    ),
}
