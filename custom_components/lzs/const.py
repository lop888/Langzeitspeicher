"""Konstanten für den Langzeitspeicher."""

from __future__ import annotations

DOMAIN = "lzs"
NAME = "Langzeitspeicher"
# Wird vom Build-Skript für den Beta-Kanal auf True gesetzt
BETA = False

# Version der Integration und Tag, an dem sie erstellt wurde (seit 0.1.22, fürs Board)
VERSION = "0.1.67"
VERSION_ERSTELLT = "2026-12-28"

# Schema-Versionen (Nummer des zuletzt eingespielten SQL-Skripts), mit denen
# diese Version arbeiten kann. Ab 5 wird zusätzlich "ausfall_seit" gepflegt.
SCHEMA_VERSION_MIN = 4
SCHEMA_VERSION_MAX = 18
SCHEMA_VERSION_AUSFALL = 5
SCHEMA_VERSION_RUECKSTAND = 6
# Ab 13 (013_fehler_entitaeten.sql) behält der db-server die Fehler-Entitäten roh;
# vorher schreibt die Integration keine (sie würden sonst verdichtet).
SCHEMA_VERSION_FEHLER = 13
# Ab 16 (016_import.sql): Import aus dem HA-Recorder ins Archiv (Rohdaten gehen auch vorher)
SCHEMA_VERSION_IMPORT = 16
# Ab 14 (014_werte_luecken.sql) darf der Writer werte() aufrufen – daraus liest der Export.
SCHEMA_VERSION_WERTE = 14
# 17 (017_korrekturen.sql, 0.1.49): nur Korrekturen in drei Server-Funktionen (Zeitmittel, Lücken,
# werte) – für die Integration ändert sich nichts, sie muss die Nummer nur kennen.
# 18 (018_markierungen.sql, 0.1.50): der Server hält Ausfall-Markierungen fest, bevor er Rohdaten löscht,
# rechnet den Tag von start_neu aus Altdaten und neuen Daten zusammen und kommt mit zwei Werten in
# derselben Mikrosekunde zurecht – auch hier muss die Integration nur die Nummer kennen.
# 0.1.51: drei Korrekturen in 018 selbst (018 erneut einspielen, die Schema-Version bleibt 18) – die
# Integration ist bis auf die Versionsnummer unverändert.
# 0.1.52: nur Integration (Import-Vorschau), kein neues SQL.
# 0.1.53: nur Integration (Import und Mindestdauer der Fehler-Entitäten), kein neues SQL.

# Verbindung (Config Entry data)
CONF_HOST = "host"
CONF_PORT = "port"
CONF_DATABASE = "database"
CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_SCHEMA = "schema"
CONF_SSL = "ssl"
# 0.1.35: CA-Zertifikat (PEM-Datei) für die Modi mit Zertifikatsprüfung
CONF_SSL_CA = "ssl_ca"

DEFAULT_PORT = 5432
DEFAULT_DATABASE = "homeassistant"
DEFAULT_SCHEMA = "lzs_test" if BETA else "lzs"

# Filter (Optionen)
OPT_INC_ENTITIES = "inc_entities"
OPT_INC_LABELS = "inc_labels"
OPT_INC_DEVICES = "inc_devices"
OPT_INC_AREAS = "inc_areas"
OPT_INC_DOMAINS = "inc_domains"
OPT_INC_GLOBS = "inc_globs"
OPT_EXC_ENTITIES = "exc_entities"
OPT_EXC_LABELS = "exc_labels"
OPT_EXC_DEVICES = "exc_devices"
OPT_EXC_AREAS = "exc_areas"
OPT_EXC_DOMAINS = "exc_domains"
OPT_EXC_GLOBS = "exc_globs"
OPT_DEFAULT = "standard"  # "alles" | "nichts"

FILTER_KEYS = (
    OPT_INC_ENTITIES, OPT_INC_LABELS, OPT_INC_DEVICES, OPT_INC_AREAS, OPT_INC_DOMAINS, OPT_INC_GLOBS,
    OPT_EXC_ENTITIES, OPT_EXC_LABELS, OPT_EXC_DEVICES, OPT_EXC_AREAS, OPT_EXC_DOMAINS, OPT_EXC_GLOBS,
)

# Ungültige Werte
OPT_INVALID_STATES = "ungueltige_werte"
OPT_INVALID_MODE = "ungueltig_modus"
OPT_MARK_ENTITIES = "markieren_entitaeten"
OPT_MARK_LABELS = "markieren_labels"
OPT_NULL_ENTITIES = "null_entitaeten"
OPT_NULL_LABELS = "null_labels"
OPT_DROP_ENTITIES = "verwerfen_entitaeten"
OPT_DROP_LABELS = "verwerfen_labels"

MODE_DROP = "verwerfen"
MODE_NULL = "null"
MODE_MARK = "uebergang"
INVALID_MODES = (MODE_DROP, MODE_NULL, MODE_MARK)

# Allgemein
OPT_IGNORE_ATTR_ONLY = "nur_attribute_ignorieren"
OPT_STORE_ATTRIBUTES = "attribute_speichern"
# Attribute nur für diese Entitäten/Labels/Muster (ab 0.1.11; leer = für keine).
# Viele Sensoren tragen Messwerte in den Attributen (Byte-Zähler, Leistungen) und
# erzeugen bei jeder Meldung einen neuen Attributsatz (Härtetest: >100.000 am Tag).
OPT_ATTR_ENTITIES = "attribute_entitaeten"
OPT_ATTR_LABELS = "attribute_labels"
OPT_ATTR_GLOBS = "attribute_muster"
OPT_INTERVAL = "intervall"
OPT_BUFFER_MAX = "puffer_max"
OPT_STARTSPERRE = "startsperre"
# Warteschlange auf der HA-Platte bei DB-Ausfall (ab 0.1.31): Grenze in MB
OPT_WARTESCHLANGE_MB = "warteschlange_mb"

# Art (Mittelwert oder letzter Wert)
OPT_ART_LETZTER = "art_letzter"
OPT_ART_MITTEL = "art_mittel"
ART_MITTEL = "mittel"
ART_LETZTER = "letzter"

# Beta-Steuerung
OPT_BETA_ACTIVE = "beta_aktiv"
OPT_BETA_MODE = "beta_modus"
OPT_BETA_LABEL = "beta_label"
OPT_BETA_WINDOW_START = "beta_fenster_start"
OPT_BETA_WINDOW_LEN = "beta_fenster_laenge"
BETA_MODE_LABEL = "nur_label"
BETA_MODE_WINDOW = "zeitfenster"
BETA_MODE_ALWAYS = "durchgehend"
BETA_MODES = (BETA_MODE_LABEL, BETA_MODE_WINDOW, BETA_MODE_ALWAYS)

# Notfall-API (ab 0.1.54, SQL 880): Abfrage-Seite am db-server, die ohne Home Assistant liest.
# Gesperrt, bis sie hier ausdrücklich freigegeben wird. Die Integration spiegelt den Wert in die
# Tabelle notfall_sperre im Schema "<schema>_notfall"; fehlt dort die Zeile, gilt gesperrt.
OPT_NOTFALL_FREI = "notfall_api_frei"
NOTFALL_SCHEMA_ZUSATZ = "_notfall"
NOTFALL_WIEDERHOLEN_S = 60    # Setzen gescheitert (z. B. db-server kurz weg): so lange warten, dann erneut

# Index-Gedächtnis (Logbuch, ab 0.1.23): eigene DB, nie verdichtet (siehe logbuch.py)
OPT_LOGBUCH = "logbuch_aktiv"
OPT_LOGBUCH_DB = "logbuch_db"
DEFAULT_LOGBUCH_DB = "lzs_logbuch"
LOGBUCH_FELDER = ("einheit", "device_class", "state_class")
LOGBUCH_MAX_OFFEN = 10_000   # so viele Einträge höchstens sammeln, wenn die Logbuch-DB fehlt
LOGBUCH_TAKT_S = 60

# Fehler-Entitäten (ab 0.1.24): Neben einem Sensor, der ungültig wird (unknown,
# unavailable …), schreibt die Integration eine eigene Zeile unter "<entity_id>#f1g"
# mit einem Fehlercode; bei Rückkehr zu einem gültigen Wert eine 0. Der eigentliche
# Sensor bleibt sauber (Modus "verwerfen" gilt weiter). "#" kommt in HA-Entity-IDs
# nie vor, es gibt also keine Verwechslung mit echten Entitäten (z. B. *_error).
# SQL 013 behält die Rohzeilen dieser Einträge (roh_behalten, nie verdichtet).
# Codes: 1 unknown, 2 unavailable, 3 sonstiger ungültiger Wert, 0 wieder gültig
# (Kennung und Codes in logik.py, damit sie ohne HA testbar sind).
OPT_FEHLER_ENTITAETEN = "fehler_entitaeten"
# Ausnahmen für die Ausfall-Liste (ab 0.1.26): Muster wie "sensor.gw3000a_*". Ab 0.1.27
# werden für sie keine Fehler-Entitäten mehr geschrieben; schon gespeicherte blendet die
# DB in ausfaelle(), Rangliste und Board aus (SQL 842/843). HA ist führend: die Liste wird in die DB-Tabelle
# fehler_ausnahme gespiegelt. None = noch nie in HA gesetzt -> einmalig aus der DB übernehmen.
OPT_FEHLER_AUSNAHMEN = "fehler_ausnahmen"
FEHLER_AUSNAHMEN_WIEDERHOLEN_S = 600
# 0.1.64: Fällt die Sperre einer Entität durch eine geänderte Einstellung weg, zählt ihr laufender Ausfall erst nach so
# vielen Sekunden (siehe AusfallTeil._nach_aenderung)
SPERRE_KARENZ_S = 300
# 0.1.64: So lange nach dem Start enden offene Ausfälle von Entitäten, die es in HA nicht mehr gibt
VERSCHWUNDEN_S = 3600
# Geänderte Labels, Geräte und Bereiche: so lange warten, bis Ruhe ist – aber höchstens so lange
VORSCHAU_RUHE_S = 10
VORSCHAU_SPAETESTENS_S = 60
# Profile (ab 0.1.29, Aufbau und Auflösung in logik.py): Liste von Profilen mit Prio,
# Art (Sperre/Freigabe), Bereich (Werte/Attribute/Fehler), Zeitfenster, Mindestdauer, Zielen.
# Dazu zwei feste Listen über allen Profilen: "Immer senden" und "Nie senden".
OPT_PROFILE = "profile"
OPT_IMMER = "immer_senden"
OPT_NIE = "nie_senden"

DEFAULT_OPTIONS: dict = {
    OPT_INC_ENTITIES: [], OPT_INC_LABELS: [], OPT_INC_DEVICES: [], OPT_INC_AREAS: [],
    OPT_INC_DOMAINS: [], OPT_INC_GLOBS: [],
    OPT_EXC_ENTITIES: [], OPT_EXC_LABELS: [], OPT_EXC_DEVICES: [], OPT_EXC_AREAS: [],
    OPT_EXC_DOMAINS: [], OPT_EXC_GLOBS: [],
    OPT_DEFAULT: "alles",
    OPT_INVALID_STATES: ["unknown", "unavailable", "", "None"],
    OPT_INVALID_MODE: MODE_DROP,
    OPT_MARK_ENTITIES: [], OPT_MARK_LABELS: [],
    OPT_NULL_ENTITIES: [], OPT_NULL_LABELS: [],
    OPT_DROP_ENTITIES: [], OPT_DROP_LABELS: [],
    OPT_IGNORE_ATTR_ONLY: True,
    OPT_STORE_ATTRIBUTES: True,
    OPT_ATTR_ENTITIES: [], OPT_ATTR_LABELS: [], OPT_ATTR_GLOBS: [],
    OPT_INTERVAL: 5,
    OPT_BUFFER_MAX: 200_000,
    OPT_STARTSPERRE: 60,
    OPT_WARTESCHLANGE_MB: 100,
    OPT_ART_LETZTER: [], OPT_ART_MITTEL: [],
    OPT_BETA_ACTIVE: False,
    OPT_BETA_MODE: BETA_MODE_LABEL,
    OPT_BETA_LABEL: "ltss_test",
    OPT_BETA_WINDOW_START: 7,
    OPT_BETA_WINDOW_LEN: 5,
    OPT_LOGBUCH: BETA,   # vorerst nur im Beta-Kanal an
    OPT_LOGBUCH_DB: DEFAULT_LOGBUCH_DB,
    OPT_FEHLER_ENTITAETEN: BETA,   # vorerst nur im Beta-Kanal an
    OPT_FEHLER_AUSNAHMEN: None,
    OPT_PROFILE: [],
    OPT_IMMER: [],
    OPT_NIE: [],
    OPT_NOTFALL_FREI: False,   # 0.1.54: Notfall-API gesperrt, bis sie freigegeben wird
}

# Domains, deren Zustand on/off als 1/0 gespeichert wird
BOOL_DOMAINS = frozenset({
    "binary_sensor", "switch", "input_boolean", "light", "fan", "siren",
})

SIGNAL_STATS = f"{DOMAIN}_stats_{{}}"

# Lieferung mit Datenfehler: nach so vielen Versuchen in die Quarantäne
DATENFEHLER_VERSUCHE = 3
# Lieferung mit Datenfehler halbieren, bis nur die fehlerhaften Datensätze übrig sind:
# höchstens so viele DB-Aufrufe je Lieferung. Lehnt die DB alles ab (z. B. Schemafehler),
# bleibt die Lieferung ganz, statt in viele Einzelteile zu zerfallen.
HALBIEREN_MAX_AUFRUFE = 32
HALBIEREN_REST_AUFRUFE = 400    # 0.1.65: dazu so viele, wenn ein Teil durchging (wie beim Import)
# Merker Attributsatz-Hash -> DB-Nummer: höchstens so viele, dann leeren (sonst
# wächst er bis zum Neustart; Härtetest: >100.000 neue Sätze am Tag)
ATTR_CACHE_MAX = 20_000
# Merker der Attributsatz-Nummern spätestens nach so vielen Tagen leeren: 010 löscht
# Sätze erst nach 30 Tagen ohne Nachschlagen – die Integration darf nie eine Nummer
# benutzen, die sie länger nicht bestätigt hat (sonst zeigte eine Zeile ins Leere)
ATTR_CACHE_TAGE = 7
# Lieferungen mit Daten älter als das werden nicht mehr automatisch gesendet:
# die Verdichtung (Fenster 9 Tage) würde sie nicht mehr erfassen, und das
# Lieferprotokoll (Schutz vor Doppelschreiben) hält nur 30 Tage.
LIEFERUNG_MAX_ALTER_TAGE = 8
# Startbestand: Werte mit älterem last_updated werden mit dem Zeitpunkt der Beobachtung
# (Start) geschrieben, damit sie nie als "zu alt" in der Quarantäne landen (unter 8)
STARTBESTAND_MAX_ALTER_TAGE = 7
# Rohdaten werden auf dem db-server frühestens nach so vielen Tagen gelöscht, in
# ganzen UTC-Tagen (sql/006, lzs_aufraeumen: date_trunc('day', now() - 10 days)).
# Ab Mitternacht UTC dieses Tages sind die Rohdaten jedes Tages sicher noch
# vollständig. Davor darf nichts mehr in messung: Ein Nachrechnen der Stufen aus
# unvollständigen Rohdaten löscht Stufenwerte aller Entitäten (Audit Runde 5, Befund 1).
ROHDATEN_MIN_TAGE = 10
# Warteschlange (0.1.31): Bei DB-Ausfall den Puffer frühestens nach so vielen Sekunden
# (oder ab so vielen Zeilen) zu einem Paket versiegeln und auf die HA-Platte legen.
# Kürzere Ausfälle kommen nie auf die Platte.
VERSIEGELN_S = 60
VERSIEGELN_ZEILEN = 20_000
# 0.1.61: Ist der db-server nur nicht erreichbar, höchstens so lange bis zum nächsten Versuch (sonst 300 s, siehe
# logik.wartezeit). Vorher ging es nach einem längeren Ausfall erst bis zu 5 Minuten nach seiner Rückkehr weiter.
WARTEZEIT_VERBINDUNG_S = 60.0
# Nachsenden nach einem Ausfall: je Takt höchstens so viele Lieferungen / so lange
NACHSENDEN_MAX_LIEFERUNGEN = 25
NACHSENDEN_MAX_S = 3.0
# Lebenszeichen (0.1.35): mindestens so oft eine Zeile ohne Datensätze ins Lieferprotokoll
# (von = Ende des vorigen Lebenszeichens, bis = jetzt). Daran erkennt werte() (SQL 014),
# dass HA lief und ein unveränderter Sensor weiter gilt. Muss deutlich unter der
# Lückengrenze von 5 min in _luecken() liegen.
LEBENSZEICHEN_S = 60
# 0.1.61: Verworfene Zeitspannen (Puffer oder Warteschlange voll) mit höchstens so viel Abstand gelten als eine.
# Gleich der Lückengrenze in _luecken(): Sonst zerfiele eine lange Lücke in lauter kurze, die werte() nicht zeigt.
LUECKE_ABSTAND_S = 300
# 0.1.63: Ab so vielen Sekunden zurück gilt die Uhr als verstellt (kleiner stellt die Zeitsynchronisation laufend nach)
UHR_SPRUNG_S = 5
# 0.1.65: Ab so viel Unterschied zwischen der Uhr des db-servers und der von Home Assistant gibt es eine Meldung
UHR_ABWEICHUNG_S = 300
# 0.1.61: Meldung „Momentanwerte verworfen“ höchstens so oft (vorher bei voller Warteschlange jede Minute)
VERWORFEN_MELDEN_S = 900
# 0.1.63: so viele unlesbare Teile alter Sicherungen höchstens aufheben
UNLESBAR_MAX = 1000
# 0.1.61: Datei eines gelieferten Pakets nicht löschbar, Art nicht übernommen: so oft ein neuer Versuch
AUFRAEUMEN_S = 60
SICHERN_WIEDER_S = 60          # 0.1.63: gescheiterte Sicherung in .storage erneut versuchen, danach doppelt so lange warten …
SICHERN_WIEDER_MAX_S = 900      # … bis höchstens so lange
# 0.1.66: Paketdatei geschrieben, aber nicht sicher auf der Platte (Ordner nicht festzuschreiben): so oft nachholen, Abstände wie
# bei der Sicherung (gleich, dann 1, 2, 4 … Minuten)
FESTSCHREIBEN_VERSUCHE = 6
ART_WIEDERHOLEN_S = 600
# Letzter Lieferversuch beim Beenden: so lange höchstens warten
LETZTER_VERSUCH_SEKUNDEN = 15
# 0.1.63: So lange darf der db-server beim Einrichten brauchen, dann startet lzs ohne ihn und puffert. Home Assistant gibt
# allen Integrationen zusammen 300 s. Bleibt der db-server mitten in einer Antwort stehen, dauerte es vorher bis zu drei Minuten.
START_ZEITLIMIT_S = 30
LAUF_ENDE_S = 5           # so lange wartet das Entladen, bis ein laufender Im- oder Export abgebrochen ist
START_ZUSTAND_S = 5       # auf die Anzeigewerte wartet das Einrichten nur kurz, sie kommen sonst nach
SERVICE_QUARANTAENE = "quarantaene_wiederholen"
SERVICE_REGEL_AENDERN = "regel_aendern"
SERVICE_REGEL_SETZEN = "regel_setzen"
SERVICE_REGEL_ERKLAEREN = "regel_erklaeren"
SERVICE_PROFIL_SETZEN = "profil_setzen"
SERVICE_PROFIL_LOESCHEN = "profil_loeschen"
SERVICE_PROFIL_ZIEL = "profil_ziel"
SERVICE_PROFIL_PRUEFEN = "profil_pruefen"
SERVICE_IMPORT_VORSCHAU = "import_vorschau"
SERVICE_IMPORT_STARTEN = "import_starten"
SERVICE_IMPORT_ABBRECHEN = "import_abbrechen"

# Import aus dem HA-Recorder (0.1.45), siehe einlesen.py / einlesen_logik.py
IMPORT_ROH_TAGE = 7             # jünger: als Rohdaten (die Stufen holen 9 Tage selbst nach)
IMPORT_ROH_MAX_TAGE = 8         # Schutz beim Fortsetzen: ältere Rohfenster nie (= LIEFERUNG_MAX_ALTER_TAGE)
IMPORT_ROH_FENSTER_H = 2        # Rohzone: Zeitfenster je Recorder-Abfrage (Stunden)
IMPORT_ARCHIV_FENSTER_H = 6     # Archivzone aus Zuständen (ganze Stunden; Speicher: 50 Entitäten je Abfrage)
IMPORT_STATISTIK_FENSTER_TAGE = 31
IMPORT_GRUPPE = 50              # Entitäten je Recorder-Abfrage
IMPORT_LIEFERUNG_MAX = 5000     # Zeilen je Lieferung / Archiv-Aufruf
# 0.1.53: Import-Lieferung mit Datenfehlern einkreisen – höchstens so viele DB-Aufrufe je Lieferung. Das
# Limit des Betriebs (HALBIEREN_MAX_AUFRUFE = 32) reicht bei 5.000 Zeilen schon für zwei fehlerhafte nicht;
# dort wandert der Rest in die Quarantäne, der Import hat keine und verwarf ihn. 400 Aufrufe kreisen rund
# 15 verstreute fehlerhafte Zeilen vollständig ein. Lehnt die DB alles ab, ist danach Schluss.
IMPORT_HALBIEREN_MAX_AUFRUFE = 400
IMPORT_PAUSE_S = 0.05           # Pause nach jeder Gruppe (Betrieb hat Vorrang)
IMPORT_SPEICHERN_S = 30         # Stand höchstens so oft auf die Platte (beim Beenden immer)
# 0.1.57: Entität, die der db-server nicht registriert – ihre Zeilen warten im Speicher (und in der Sicherung
# beim Beenden), alles andere läuft weiter. So oft ein neuer Versuch, so viele Zeilen höchstens.
ZURUECK_VERSUCH_S = 600
ZURUECK_MAX_ZEILEN = 100_000
IMPORT_WARTEN_S = 30            # db-server weg / Schema gesperrt: so lange warten, dann erneut
IMPORT_QUELLE = "ha_import"
IMPORT_WERTE_FENSTER_TAGE = 92  # in eine andere Entität: Stundenwerte des Ziels je werte()-Aufruf

# 0.1.62: Export in die HA-Langzeitstatistik, siehe ausgeben.py / ausgeben_logik.py
SERVICE_EXPORT_VORSCHAU = "export_vorschau"
SERVICE_EXPORT_STARTEN = "export_starten"
SERVICE_EXPORT_ABBRECHEN = "export_abbrechen"
EXPORT_ABSTAND_H = 1             # die laufende Stunde und so viele davor bleiben HA überlassen
EXPORT_FENSTER_TAGE = 92         # Stundenwerte je werte()-Aufruf
EXPORT_SUCHE_JAHRE_LEER = 2      # "alles": so viele leere Jahre in Folge, dann endet die Suche nach dem Beginn
EXPORT_SUCHE_JAHRE_MAX = 30      # ... und nie weiter zurück als so viele Jahre
EXPORT_ROH_FENSTER_H = 24        # Rohdaten für Minimum/Maximum: Zeitfenster je Abfrage
EXPORT_SCHREIB_MAX = 1000        # Statistik-Zeilen je Auftrag an den Recorder
EXPORT_SCHREIB_WARTEN_S = 300    # so lange höchstens auf den Recorder warten, bis ein Auftrag abgearbeitet ist
EXPORT_NACHLESEN_S = 1.0         # Nachlesen: Abstand der Versuche, solange eine geschriebene Stunde noch fehlt
EXPORT_NACHLESEN_VERSUCHE = 30   # ... und so oft, dann gilt das Schreiben als gescheitert
EXPORT_PAUSE_S = 0.05            # Pause zwischen den Abfragen (Betrieb hat Vorrang)
EXPORT_SPEICHERN_S = 5           # übersprungene Entitäten: Fortschritt höchstens so oft speichern
EXPORT_WARTEN_S = 30             # db-server oder Recorder nicht bereit: so lange warten, dann erneut
EXPORT_VERSUCHE = 5              # andere als Verbindungsfehler: so oft je Entität, dann wird sie ausgelassen
EXPORT_FEHLER_FOLGE = 3          # so viele Entitäten nacheinander gescheitert: Der Fehler liegt nicht an ihnen, Abbruch
EXPORT_VORSCHAU_MAX = 25         # Vorschau rechnet so viele Entitäten vollständig durch
EXPORT_VORSCHAU_S = 20           # ... und beginnt nach so vielen Sekunden keine weitere mehr
EXPORT_PROTOKOLL_MAX = 500       # so viele Einträge (übersprungen, Abweichungen) höchstens im Stand
EXPORT_SICHERUNG_ORDNER = "lzs_export_sicherung"
EXPORT_NEUPLANEN_MAX = 3         # ändert sich die HA-Statistik während des Exports: so oft neu planen, dann Konflikt
EXPORT_LOGBUCH_WARTEN_S = 180    # Lauf: so lange darauf warten, dass das lzs-Logbuch seinen Stand geladen hat
EXPORT_LOGBUCH_TAKT_S = 5        # ... in diesem Abstand nachsehen
EXPORT_LUECKEN_ALTER_MIN = 5     # Datenlücken und Rohdatengrenze (für alle Entitäten dieselben) so lange wiederverwenden
EXPORT_ROH_VORLAUF_H = 24        # Zähler: Rohdaten so weit vor der ersten Stunde lesen (Stand zu Stundenbeginn)
EXPORT_UEBERSPRUNGEN_BEISPIELE = 5   # je Grund so viele übersprungene Entitäten namentlich im Stand

# Vom Board aus bearbeitbare Listen (Dienst regel_aendern)
LISTEN_EDITIERBAR = (
    *FILTER_KEYS,
    OPT_MARK_ENTITIES, OPT_MARK_LABELS, OPT_NULL_ENTITIES, OPT_NULL_LABELS,
    OPT_DROP_ENTITIES, OPT_DROP_LABELS, OPT_INVALID_STATES,
    OPT_ATTR_ENTITIES, OPT_ATTR_LABELS, OPT_ATTR_GLOBS, OPT_FEHLER_AUSNAHMEN,
    OPT_IMMER, OPT_NIE,
)
# Wer in eine Liste kommt, verschwindet aus den Gegenstücken derselben Art
# (eine Entität ist entweder ein- oder ausgeschlossen, hat genau einen Lücken-Modus).
LISTEN_GEGENSTUECKE: tuple[tuple[str, ...], ...] = (
    *((f"inc_{k}", f"exc_{k}") for k in ("entities", "labels", "devices", "areas", "domains", "globs")),
    (OPT_MARK_ENTITIES, OPT_NULL_ENTITIES, OPT_DROP_ENTITIES),
    (OPT_MARK_LABELS, OPT_NULL_LABELS, OPT_DROP_LABELS),
    (OPT_IMMER, OPT_NIE),
)
# Einzelwerte (Dienst regel_setzen)
WERTE_SETZBAR = {
    OPT_DEFAULT: ("alles", "nichts"),
    OPT_INVALID_MODE: INVALID_MODES,
    OPT_STORE_ATTRIBUTES: (True, False),
}
