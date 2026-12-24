/**
 * Page of the Opus GreenNet integration: save the gateway. It never writes there.
 *
 * Plain custom element without build step or external code. Everything that
 * comes from the gateway or a backup file is set as text, never as HTML.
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
  gateway_create: ["Backing up the gateway", "The gateway is backed up", "Backup failed"],
};

/** German texts; the English ones are in the code. */
const GERMAN = {
  "What the gateway knows about each device. You need it when a device was deleted there. A Home Assistant backup does not contain it.":
    "Was das Gateway über jedes Gerät weiß. Brauchst du, wenn ein Gerät dort gelöscht wurde. In einem Home-Assistant-Backup steht es nicht.",
  "Open the backup here and set name, room, settings, buttons and repeater by hand. The page shows the saved values but does not write them.":
    "Die Sicherung hier öffnen und Name, Raum, Einstellungen, Taster und Repeater von Hand einstellen. Die Seite zeigt die gesicherten Werte, schreibt sie aber nicht.",
  "Set heating calendars by hand as well. A thorough backup contains them, but the page does not show them.":
    "Auch Heizkalender von Hand einstellen. Eine gründliche Sicherung enthält sie, die Seite zeigt sie aber nicht an.",
  "If you deleted a host device, learn in each of its devices again.":
    "Hast du ein Host-Gerät gelöscht, lerne jedes seiner Geräte einzeln neu an.",
  "Then set the saved values by hand. This page does not write to the gateway.":
    "Danach stellst du die gesicherten Werte von Hand ein. Diese Seite schreibt nichts ins Gateway.",
  "Refresh": "Aktualisieren",
  "Only {gateway} is loaded in Home Assistant and will be backed up.": "Nur {gateway} ist in Home Assistant geladen und wird gesichert.",
  "Comparing …": "Wird verglichen …",
  "Saved devices": "Gesicherte Geräte",
  "Backup failed": "Sichern fehlgeschlagen",
  "Backing up the gateway": "Gateway wird gesichert",
  "The gateway is backed up": "Gateway ist gesichert",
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
  "Successful. Everything is there.": "Erfolgreich. Alles ist da.",
  "Successful, with a note. See the end of the log.": "Erfolgreich mit Hinweis. Er steht am Ende des Protokolls.",
  "Something is missing, see the end of the log. The rest is saved.": "Es fehlt etwas, siehe Ende des Protokolls. Der Rest ist gespeichert.",
  "{name} is missing on the gateway": "{name} fehlt am Gateway",
  "{number} devices are missing on the gateway": "{number} Geräte fehlen am Gateway",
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
  "Delete the backup?": "Sicherung löschen?",
  "This cannot be undone.": "Das lässt sich nicht rückgängig machen.",
  "Delete": "Löschen",
  "The file is too large.": "Die Datei ist zu groß.",
  "The backup has been uploaded.": "Die Sicherung ist hochgeladen.",
  "Gateway backup": "Gateway-Sicherung",
  "This backup no longer exists.": "Diese Sicherung gibt es nicht mehr.",
  "To the overview": "Zur Übersicht",
  "No gateway set up": "Kein Gateway eingerichtet",
  "Your backups are still here. Add the gateway again to use them.":
    "Deine Sicherungen sind noch da. Füge das Gateway wieder hinzu, um sie zu nutzen.",
  "Add gateway": "Gateway hinzufügen",
  "Gateway not backed up yet": "Gateway noch nicht gesichert",
  "Never backed up": "Noch nie gesichert",
  "Name, room, settings, button links and keys of every device.":
    "Name, Raum, Einstellungen, Taster-Verknüpfungen und Schlüssel jedes Geräts.",
  "Encrypted with your password. Nothing is changed on the gateway.":
    "Mit deinem Passwort verschlüsselt. Am Gateway wird nichts geändert.",
  "Backups": "Sicherungen",
  "Upload": "Hochladen",
  "Uploaded {when}": "Hochgeladen {when}",
  "Gateway backups are stored": "Gateway-Sicherungen vorhanden",
  "Your backups will appear here.": "Hier erscheinen deine Sicherungen.",
  "Encrypted": "Verschlüsselt",
  "Download": "Herunterladen",
  "Log": "Protokoll",
  "Hide": "Ausblenden",
  "missing": "fehlt",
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
  "To compare with another gateway, choose it below.":
    "Für einen Vergleich mit einem anderen Gateway wähle es unten aus.",
  "Learn in again first: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.":
    "Erst neu anlernen: beim Gateway in Home Assistant „Lernmodus starten“, dann die Lerntaste am Gerät drücken.",
  "The gateway is not answering right now. Check its power and network.":
    "Das Gateway antwortet gerade nicht. Schau, ob es Strom und Netzwerk hat.",
  "More about this backup": "Mehr zu dieser Sicherung",
  "Firmware {version}": "Firmware {version}",
  "unknown": "unbekannt",
  "Today, {time}": "Heute, {time}",
  "Yesterday, {time}": "Gestern, {time}",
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
  .btn.primary { background: var(--primary-color); color: var(--text-primary-color, #fff); }
  .btn.danger { background: var(--bad); color: #fff; }
  .btn.plain { background: transparent; }
  .icon { flex: none; display: grid; place-items: center; width: 44px; height: 44px; border: 0; border-radius: 50%;
    background: transparent; --mdc-icon-size: 24px; }
  .icon:hover:not(:disabled) { background: var(--tint); }
  .switch { display: flex; gap: 16px; align-items: center; justify-content: space-between; cursor: pointer; }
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
  .device { display: flex; align-items: center; gap: 16px; padding: 12px 8px; }
  .device > .tight { flex: 1; }
  .tag { flex: none; font-size: 13px; padding: 4px 10px; border-radius: 12px;
    background: color-mix(in srgb, var(--warn) 20%, transparent); }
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
  .progress { height: 4px; border-radius: 2px; background: var(--tint); overflow: hidden; }
  .progress::after { content: ""; display: block; height: 100%; width: 35%; border-radius: 2px;
    background: var(--primary-color); animation: slide 1.4s ease-in-out infinite; }
  @keyframes slide { from { transform: translateX(-100%); } to { transform: translateX(300%); } }
  @media (prefers-reduced-motion: reduce) { .progress::after { animation: none; width: 100%; opacity: .5; } }
  details { border-radius: 14px; }
  summary { cursor: pointer; padding: 10px 0; font-size: 14px; color: var(--secondary-text-color); }
  details ul { padding: 0 0 8px 20px; font-size: 14px; }
  pre { margin: 0; padding: 14px; max-height: 320px; overflow: auto; font-size: 12.5px; background: var(--soft);
    border-radius: 14px; white-space: pre-wrap; overflow-wrap: anywhere; }
  dialog { border: 0; border-radius: 24px; padding: 24px; width: min(480px, calc(100vw - 32px));
    max-height: calc(100vh - 32px); overflow: auto; background: var(--card-background-color);
    color: var(--primary-text-color); }
  dialog::backdrop { background: rgba(0, 0, 0, .5); }
  dialog .row.end { justify-content: flex-end; }
  dialog ol { padding-left: 20px; display: grid; gap: 6px; }
  @media (max-width: 600px) {
    main { padding: 16px 12px 40px; gap: 14px; } .card { padding: 18px; border-radius: 18px; }
    .item .open { flex-wrap: wrap; } .item .tight { flex: 1 1 150px; } .item .tag { margin-left: 56px; }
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

const t = (text, values = {}) => ((german && GERMAN[text]) || text)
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
const inText = (text) => text.replace(/^(Today|Yesterday|Heute|Gestern)/, (word) => word.toLowerCase());

/** When a backup was made; for some uploads only the upload is known. */
const made = (backup) => (backup.uploaded ? t("Uploaded {when}", { when: inText(when(backup.stored_at)) }) : when(backup.stored_at));

/** The firmware a gateway had when a backup was made; opened, the file tells it. */
const firmware = (backup, opened) => t("Firmware {version}", { version: opened?.firmware || backup.firmware || t("unknown") });

/** Names a control by what it does and what it belongs to, to find it again. */
const FOCUSABLE = "button, input, select, summary, pre";
const focusKey = (node) => [node.closest("[data-key]")?.dataset.key, node.tagName,
  node.getAttribute("aria-label") || (node.tagName === "PRE" ? "" : node.textContent)].join("|");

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
    this._opened = null;
    this._password = null;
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
    this._closeBackup();
    this._selected = id;
    this._message = null;
    this._render();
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
    this._file = el("input", { type: "file", accept: ".ogwp", hidden: true,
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
    }, this._info.gateways.every((gateway) => gateway.available) ? WATCH_MS : RETRY_MS);
  }

  async _refresh() {
    try {
      const state = () => JSON.stringify(this._loaded.map((gateway) => [gateway.entry_id, gateway.available]));
      const before = this._info && state();
      this._info = await this._ws("info");
      if (this._message?.connection) this._message = null;
      this._watch();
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
    // An opened backup does not show the log. Rendering would close its list of gateways.
    if (news || !this._selected) this._render();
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
      el("div", { className: "tight" }, el("h3", {}, "Gateway"),
        el("p", { className: "muted" }, t("What the gateway knows about each device. You need it when a device was deleted there. A Home Assistant backup does not contain it."))),
      el("div", { className: "tight" }, el("h3", {}, t("Device deleted in the gateway?")),
        el("ol", { className: "muted" },
          el("li", {}, t("Learn it in again: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.")),
          el("li", {}, t("Open the backup here and set name, room, settings, buttons and repeater by hand. The page shows the saved values but does not write them.")),
          el("li", {}, t("Set heating calendars by hand as well. A thorough backup contains them, but the page does not show them."))),
        el("p", { className: "muted" }, t("If you deleted a host device, learn in each of its devices again."))),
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
    this._opened = content;
    this._password = password;
    this._render();
  }

  /** Whether the chosen gateway said which devices it has. */
  get _compared() {
    return this._opened.compared.includes(this._target);
  }

  _compareWith(entryId) {
    this._target = entryId;
    // Only the gateway that was chosen before has been asked.
    if (!this._compared) return this._compareAgain();
    // The answer about another one, still on its way, must not replace it.
    this._comparing = null;
    return this._render();
  }

  /** What was compared with a gateway that is gone must not look like another one's. */
  _checkTarget(changed) {
    if (!this._opened) return;
    const { source } = this._opened;
    const has = (gateways, entryId) => gateways.some((gateway) => gateway.entry_id === entryId);
    if (this._target && !has(this._info.gateways, this._target)) {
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
    if (!this._loaded.some((gateway) => gateway.entry_id === this._target)) this._target = source;
    this._request("_comparing", this._selected, this._password);
  }

  _missing() {
    return this._compared ? this._opened.devices.filter((d) => !d.present_on.includes(this._target)) : [];
  }

  _closeBackup() {
    this._selected = null;
    this._opened = null;
    this._password = null;
    this._opening = null;
    this._comparing = null;
    // The log belongs to its job, not to the backup.
    [...this._unfolded].filter((key) => !key.startsWith("log-")).forEach((key) => this._unfolded.delete(key));
    if (this._openField) {
      this._openField.value = "";
      this._search.value = "";
    }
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
    this._confirm(t("Delete the backup?"), [`${made(backup)}, ${firmware(backup, this._selected === backup.id && this._opened)}`,
      t("This cannot be undone.")], t("Delete"), () => this._run(async () => {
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

  // -- rendering ------------------------------------------------------------

  _render() {
    if (!this._main) return;
    const focused = this.shadowRoot.activeElement;
    const key = focused && this._main.contains(focused) ? focusKey(focused) : null;
    const backup = this._info && this._selected ? this._backup : null;
    this._menu.hidden = Boolean(this._selected);
    this._back.hidden = !this._selected;
    this._heading.textContent = backup ? t("Gateway backup") : TITLE;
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
    const log = this.shadowRoot.querySelector("pre");
    if (log && this._busy) log.scrollTop = log.scrollHeight;
    if (!focused || focused === this.shadowRoot.activeElement) return;
    // Everything else is new: go on with what does the same.
    if (focused.isConnected) focused.focus();
    else [...this._main.querySelectorAll(FOCUSABLE)].find((node) => focusKey(node) === key)?.focus({ preventScroll: true });
  }

  _home() {
    const { gateways, backups } = this._info;
    const last = backups.find((backup) => !backup.uploaded && !backup.partial)?.stored_at;
    return [this._status(last), this._homeJob(), gateways.length > 0 && this._gatewayCard(last), this._list()];
  }

  _status(last) {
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
    const title = last ? t("Gateway backups are stored") : t("Gateway not backed up yet");
    return el("div", { className: "head" },
      badge(last ? "mdi:shield-check" : "mdi:shield-alert", last ? "good" : "warn"),
      el("div", { className: "tight" }, el("h1", {}, title),
        ...gateways.map((g) => el("p", { className: "muted" }, el("span", { className: `dot${g.available ? "" : " off"}` }),
          t(g.available ? "{gateway} connected" : "{gateway} not connected", { gateway: g.title })))));
  }

  _last(date) {
    return el("p", { className: "muted" }, date ? t("Last backup {when}", { when: inText(when(date)) }) : t("Never backed up"));
  }

  _gatewayCard(last) {
    return el("section", { className: "card stack" },
      el("div", { className: "head" }, badge("mdi:router-wireless"),
        el("div", { className: "tight" }, el("h2", {}, "Gateway"), this._last(last))),
      el("p", {}, t("Name, room, settings, button links and keys of every device.")),
      el("p", { className: "muted" }, t("Encrypted with your password. Nothing is changed on the gateway.")),
      el("div", {}, this._button(t("Back up gateway"), () => this._gatewayDialog(),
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

  _item(backup) {
    return el("div", { className: "item", "data-key": backup.id },
      el("button", { type: "button", className: "open", onclick: () => this._go(backup.id) },
        badge("mdi:router-wireless", "", true),
        el("span", { className: "tight" }, el("span", {}, made(backup)),
          el("span", { className: "muted" }, `${firmware(backup)} · ${t("Encrypted")}`)),
        backup.partial && el("span", { className: "tag" }, t("incomplete"))),
      this._iconButton("mdi:download", t("Download"), () => this._download(backup.id)),
      this._iconButton("mdi:delete-outline", t("Delete"), () => this._delete(backup), this._busy));
  }

  // -- jobs -----------------------------------------------------------------

  _log(job) {
    if (!this._lines.length) return null;
    return this._fold(`log-${job.id}`, t("Log"), el("pre", { tabIndex: 0 }, this._lines.join("\n").trim()));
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
      return [this._jobHead(job, "", "mdi:progress-clock", (last || "").trim()), el("div", { className: "progress" }), this._log(job)];
    }
    if (job.state === "failed") return [this._jobHead(job, "bad", "mdi:alert-circle", job.error, ...actions), this._log(job)];
    return null;
  }

  _homeJob() {
    const job = this._job;
    if (!job || job.id === this._closedJob) return null;
    const close = this._iconButton("mdi:close", t("Hide"), () => { this._closedJob = job.id; this._render(); });
    let parts = this._jobState(job, close);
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
    parts = parts || [this._jobHead(job, "good", "mdi:check", null, close), this._log(job)];
    return el("section", { className: "card stack" }, ...parts);
  }

  // -- one backup -----------------------------------------------------------

  _detail(backup) {
    const head = el("div", { className: "head" },
      badge("mdi:router-wireless"),
      el("div", { className: "tight" }, el("h1", {}, made(backup)),
        el("p", { className: "muted" }, `${firmware(backup, this._opened)} · ${t("Encrypted")}`)),
      this._iconButton("mdi:download", t("Download"), () => this._download(backup.id)),
      this._iconButton("mdi:delete-outline", t("Delete"), () => this._delete(backup), this._busy));
    const partial = (backup.partial || this._opened?.partial)
      && this._note("warn", t("This backup is incomplete: the gateway stopped answering while it was made. Values that could not be read by radio are the ones the gateway had stored."));
    return [head, partial, ...this._content()];
  }

  _content() {
    if (!this._opened) {
      return [el("section", { className: "card stack" }, el("h2", {}, t("Open backup")),
        el("div", { className: "row" }, el("div", { className: "field" }, this._openField),
          this._button(t(this._opening ? "Opening …" : "Open"), () => this._open(), { primary: true, disabled: this._opening, name: "mdi:lock-open-variant" })))];
    }
    return this._devices();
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

  _devices() {
    const { devices, summary } = this._opened;
    const missing = this._missing();
    this._rows = [...missing, ...devices.filter((device) => !missing.includes(device))]
      .map((device) => this._device(device, missing.includes(device)));
    return [
      missing.length > 0 && el("section", { className: "card stack" },
        el("div", { className: "head" }, badge("mdi:access-point-plus", "warn"),
          el("div", { className: "tight" },
            el("h2", {}, missing.length === 1 ? t("{name} is missing on the gateway", { name: missing[0].name || missing[0].id })
              : t("{number} devices are missing on the gateway", { number: missing.length })),
            el("p", { className: "muted" }, t("Learn in again first: at the gateway in Home Assistant press “Start learn mode”, then press the learn button on the device.")),
            el("p", { className: "muted" }, t("Then set the saved values by hand. This page does not write to the gateway.")))),
        el("div", {}, this._button(t("Refresh"), () => this._compareAgain(),
          { disabled: this._busy, name: "mdi:refresh" }))),
      el("section", { className: "card stack" }, el("h2", {}, t("Saved devices")),
        !this._target && !this._comparing && this._note("warn",
          el("p", {}, t("No comparison: the gateway of this backup is not set up here, so the page cannot tell which devices are missing.")),
          this._loaded.length > 0 && el("p", {}, t("To compare with another gateway, choose it below."))),
        ...this._compareState(),
        this._gatewaySelect(this._target, (value) => this._compareWith(value), this._target !== this._opened.source),
        devices.length > 8 && this._search,
        el("div", { className: "list" }, ...this._rows),
        this._fold("summary", t("More about this backup"), el("ul", {}, ...summary.map((line) => el("li", {}, line))))),
    ];
  }

  _device(device, missing) {
    // Links are wireless buttons and sensors. The rocker on the device itself is
    // part of its settings, so "0" would only confuse.
    // Name and room as saved come first: they are what is set again by hand.
    const here = [device.ha_name !== device.name && device.ha_name, device.ha_area !== device.location && device.ha_area].filter(Boolean);
    const facts = [device.location, here.length > 0 && t("in Home Assistant: {name}", { name: here.join(", ") }),
      device.parameters > 0 && count(device.parameters, "setting", "settings"),
      device.links > 0 && count(device.links, "wireless button or sensor", "wireless buttons or sensors"), device.id];
    const row = el("div", { className: "device" },
      el("span", { className: "tight" }, el("span", {}, device.name || device.id),
        el("span", { className: "muted" }, facts.filter(Boolean).join(" · "))),
      missing && el("span", { className: "tag" }, t("missing")));
    const box = el("div", {}, row, ...device.notes.map((note) => el("p", { className: "muted" }, note)), this._values(device));
    box.dataset.text = [device.name, device.location, ...here, device.id].filter(Boolean).join(" ").toLowerCase();
    return box;
  }

  /** What was saved, for setting it by hand. */
  _values(device) {
    const { settings, inbound, outbound } = device.values;
    const lists = [[t("Settings"), settings], [t("Wireless buttons and sensors"), inbound], [t("Reports to"), outbound]]
      .filter(([, lines]) => lines.length);
    return lists.length > 0 && this._fold(`values-${device.id}`, t("Saved values"), ...lists.map(([title, lines]) =>
      el("div", { className: "tight" }, el("h3", {}, title), el("ul", {}, ...lines.map((line) => el("li", {}, line))))));
  }

  /** Apply the search without rendering. */
  _filter() {
    if (!this._opened || !this._rows) return;
    const text = this._search.value.trim().toLowerCase();
    for (const row of this._rows) row.hidden = !row.dataset.text.includes(text);
  }
}

if (!customElements.get("opus-backup-panel")) {
  customElements.define("opus-backup-panel", OpusBackupPanel);
}
