"""German texts of the backup page; the English ones are in the code."""

# ruff: noqa: E501
from __future__ import annotations

GERMAN: dict[str, str] = {
    "The file is too large.": "Die Datei ist zu groß.",
    "The password needs at least {min_password_length} characters.": "Das Passwort braucht mindestens {min_password_length} Zeichen.",
    "This is not an encrypted gateway backup.": "Das ist keine verschlüsselte Gateway-Sicherung.",
    "Wrong password, or the file is damaged.": "Falsches Passwort, oder die Datei ist beschädigt.",
    "The content is not a gateway backup.": "Der Inhalt ist keine Gateway-Sicherung.",
    "The gateway backup is damaged.": "Die Gateway-Sicherung ist beschädigt.",
    "Unknown backup.": "Unbekannte Sicherung.",
    "The backup cannot be read.": "Die Sicherung ist nicht lesbar.",
    "The backup is too large to be stored.": "Die Sicherung ist zu groß zum Speichern.",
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
    (
        "The gateway was reloaded or removed in Home Assistant meanwhile. Please "
        "start again."
    ): (
        "Das Gateway wurde inzwischen in Home Assistant neu geladen oder entfernt. "
        "Bitte noch einmal starten."
    ),
    "The gateway is not connected.": "Das Gateway ist nicht verbunden.",
    "Nothing can be deleted while a job is running.": "Während eines Vorgangs lässt sich nichts löschen.",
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
    "  [{number}/{count}] {name}: {count_2} parts read": "  [{number}/{count}] {name}: {count_2} Teile gelesen",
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
    "Timer": "Timer",
    "Routing": "Routing",
    "LED channel": "LED-Kanal",
    "LED colour": "LED-Farbe",
    "States: yes": "Zustände: ja",
    "States: no": "Zustände: nein",
}
