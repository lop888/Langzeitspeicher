<h1>
  <a href="https://lop888.github.io/Langzeitspeicher/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/lop888/langzeitspeicher/main/images/titel-dunkel.svg">
      <img src="https://raw.githubusercontent.com/lop888/langzeitspeicher/main/images/titel-hell.svg" width="100%" alt="Langzeitspeicher (lzs) – Messwerte dauerhaft und platzsparend speichern">
    </picture>
  </a>
</h1>

Home-Assistant-Integration, die Zustände dauerhaft und platzsparend in
**PostgreSQL + TimescaleDB** auf einem eigenen Server speichert. Der Server verdichtet
und räumt selbst auf, die Integration filtert, puffert und liefert. Alles wird über die
HA-Oberfläche eingestellt.

> **Status: Vorabversion (0.1.x, aktuell 0.1.67).** Seit Ende 2026 im täglichen Einsatz mit rund
> 2.000 Entitäten und ~1,5 Mio. Zeilen am Tag. Schnittstellen und Skripte können sich
> noch ändern. Vor dem Einsatz bitte [Einrichtung](#einrichtung) ganz lesen.

*English summary: see [below](#english-summary).*

---

## Inhalt

- [Was es kann](#was-es-kann)
- [Grundsätze](#grundsätze)
- [Aufbau](#aufbau)
- [Voraussetzungen](#voraussetzungen)
- [Einrichtung](#einrichtung)
- [Bedienung](#bedienung)
- [Sensoren](#sensoren)
- [Dienste](#dienste)
- [Daten abfragen](#daten-abfragen)
- [Ausfallsicherheit](#ausfallsicherheit)
- [Diagnose und Logs](#diagnose-und-logs)
- [Werkzeuge für den Server](#werkzeuge-für-den-server)
- [Entwicklung und Tests](#entwicklung-und-tests)
- [Bekannte Grenzen](#bekannte-grenzen)
- [Entstehung](#entstehung)
- [English summary](#english-summary)
- [Lizenz](#lizenz)

Ausführliches zu Speicherstufen, Fehlerverhalten und Altdaten: [docs/BETRIEB.md](docs/BETRIEB.md).
Änderungen je Version: [CHANGELOG.md](CHANGELOG.md).

---

## Was es kann

**Speichern**
- Rohwerte 10 Tage, danach verdichtet in **15 min / 60 min / Tag** (Continuous Aggregates,
  Kompression nach Entität). Stunden- und Tageswerte bleiben unbegrenzt.
- **Zeitgewichtete Mittelwerte** (ein lange gleicher Wert zählt so lange, wie er galt) und
  für Zähler, Schalter, Windrichtung usw. automatisch der **letzte Wert** je Raster.
- **Lücken bleiben sichtbar:** Ausfälle werden markiert und nie interpoliert.
  `werte()` liefert je Raster einen Status `wert`, `unveraendert`, `ausfall` oder `keine_daten`.
- Attribute nur für ausgewählte Entitäten und nur bei Änderung (dedupliziert).
- Einzelne Entitäten können ihre **Rohdaten dauerhaft behalten** (z. B. Zählerablesungen).
- **Ausfall-Erfassung** je Sensor (Fehler-Entitäten `<entity_id>#f1g`) mit Rangliste,
  Ausnahmen und zeitabhängigen Profilen.
- Optional ein **Index-Gedächtnis** (eigene DB): wann sich Einheit, Art, Name einer Entität
  geändert hat.
- **Import aus dem HA-Recorder** (ab 0.1.45): holt nach, was der Recorder hat und der
  Langzeitspeicher nicht – die Zeit vor der Einrichtung, einen eigenen Ausfall oder Entitäten, die
  erst später in die Regeln kamen. Mit Vorschau, im Hintergrund, nichts doppelt.
- Optional eine **Notfall-API** (ab 0.1.54): kleine Webseite auf dem DB-Server, die Werte und Verläufe
  zeigt, wenn Home Assistant nicht läuft. Gesperrt, bis man sie in HA freigibt.

**Liefern**
- Gebündelt per `COPY` mit Lieferungs-UUID und fünf Kontrollsummen: Entweder kommt eine
  Lieferung ganz an oder gar nicht, und eine wiederholte Lieferung wird erkannt – **nichts
  doppelt, nichts halb**.
- **Puffer** bei Ausfall des Servers, ab 60 s **Warteschlange auf der HA-Platte**
  (übersteht Neustarts), Nachsenden gebündelt.
- **Startet auch ohne Server** (offline) und liefert alles nach, sobald er da ist.
- **Quarantäne** für Lieferungen, die die DB ablehnt – nichts wird stillschweigend gelöscht.
- **Feste IDs überall:** gerettete Reste, Pakete, Quarantäne-Teile und Logbuch-Einträge tragen feste
  IDs; eine Paketdatei oder Sicherung wird erst abgelöst, wenn alles darin geliefert oder dauerhaft
  gesichert ist. Lieferungen führen mit, was ihre Nummern bedeuten – nach einem Wechsel der DB werden
  sie über die Entitätsnamen neu zugeordnet statt unter einer fremden Entität zu landen.
- **TLS** wahlweise mit Prüfung des Servers gegen eine eigene CA (`pruefen_ca` / `pruefen_voll`),
  TLS-Ampel als Sensor; `server/pg_tls.sh` rollt die Serverzertifikate auf dem DB-Server automatisch.
- **Ein fehlerhafter Sensor hält die anderen nicht auf** (ab 0.1.57): Nimmt der Server eine einzelne
  Entität nicht an, werden nur ihre Werte zurückgestellt, alles andere läuft weiter.
- **Schema-Prüfung** beim Start und alle 10 Minuten: passt Integration und SQL-Stand nicht
  zusammen, wird nicht geschrieben (Werte bleiben im Puffer) und eine Reparatur-Meldung erscheint.

**Bedienen**
- Ein-/Ausschluss nach Entität, Label, Gerät, Bereich, Domain und Muster, mit Vorschau.
- **Export** in die HA-Langzeitstatistik und Import aus dem HA-Recorder, auch für eine einzelne
  Entität und unter anderem Namen.
- Regeln auch per Dienst (für eigene Dashboards), Erklärung „warum wird X (nicht) gespeichert?“.
- Diagnose-Sensoren (u. a. Schema-Status, TLS-Ampel, Index-Gedächtnis), Diagnose-Download,
  Reparatur-Meldungen.

## Grundsätze

1. **Zählerstände sind heilig** – sie werden nie verworfen, auch nicht bei vollem Puffer.
2. **Lücken bleiben sichtbar** – nie interpolieren, nie schönrechnen.
3. **Nichts stillschweigend verwerfen** – was nicht geschrieben werden kann, liegt in der
   Quarantäne oder wird gezählt und gemeldet.
4. **Datenintegrität vor Geschwindigkeit.**

## Aufbau

| Ort | Zuständig für |
| --- | --- |
| **Server** (SQL-Skripte) | Schema, Stufen, Kompression, Haltedauer, Jobs, Views, Rechte |
| **Integration** | Filtern, Wertprüfung, Puffern, Liefern, Register, Diagnose |

Der Writer-Benutzer der Integration kann keine Tabellen anlegen, ändern oder löschen.

```
custom_components/lzs/    die Integration
  schreiber.py            Event-Bus, Filter, Puffer, Lieferungen: Zustand, Optionen, Start und Ende
  schreiber_*.py          seine Teile nach Themen (Übersicht oben in schreiber.py)
  db.py                   asyncpg, Schema-Prüfung, Register, Lieferung
  logik.py                reine Entscheidungslogik (ohne HA, einzeln getestet)
  warteschlange.py        Pakete auf der HA-Platte bei Ausfall
  logbuch.py              Index-Gedächtnis (optional, eigene DB)
  einlesen.py             Import aus dem HA-Recorder (Ablauf, Abgleich, Fortsetzen)
  einlesen_logik.py       Import: Zonen, Filter und Nachbildung des Betriebs (ohne HA, einzeln getestet)
  ausgeben*.py            Export in die HA-Langzeitstatistik (docs/EXPORT.md)
  paar_logik.py           eine einzelne Entität im- oder exportieren, auch unter anderem Namen
  hinterlassen.py         was nach dem Löschen des Eintrags noch auf Lieferung wartet
  config_flow.py          Einrichtung und Optionen
  sensor.py               Diagnose-Sensoren
sql/                      Skripte für den Server (001–018 in Reihenfolge, Rest Werkzeuge)
tests/                    pytest (mit und ohne PostgreSQL)
tools/build_beta.py       baut einen parallelen Beta-Kanal (Domain lzs_beta) aus demselben Code
server/notfall_api/       Notfall-API (optional): Dienst, Einrichtung, Anleitung
docs/BETRIEB.md           Speicherstufen, Fehlerverhalten, Altdaten, Updates und Sicherung im Detail
docs/EXPORT.md            Export in die HA-Langzeitstatistik und einzelne Entität im Detail
```

## Voraussetzungen

- Home Assistant (getestet mit 2026.2 und 2026.12)
- PostgreSQL mit **TimescaleDB ≥ 2.13** (im Einsatz: PostgreSQL 17, TimescaleDB 2.32)
- Netzwerkzugang von HA zum Server auf Port 5432 – **direkt, nicht über PgBouncer**
  (die Lieferung nutzt eine temporäre Tabelle je Verbindung)
- Python-Paket `asyncpg` (installiert HA selbst)

## Einrichtung

### 1. Server

Alle Skripte nehmen das Ziel-Schema als Variable. Beispiel für Schema `lzs` in der DB
`homeassistant` (beliebige DB möglich):

```bash
cd sql
psql -d homeassistant -v schema=lzs -f 001_grundschema.sql
psql -d homeassistant -v schema=lzs -f 002_stufen.sql
psql -d homeassistant -v schema=lzs -f 003_abfrage.sql
psql -d homeassistant -v schema=lzs -v writer_pw='…' -v reader_pw='…' -f 004_rechte.sql
for n in 005 006 007 008 009 010 011 012 013 014 015 016 017 018; do
  psql -d homeassistant -v schema=lzs -v ON_ERROR_STOP=1 -f ${n}_*.sql || break
done
```

`004` legt die Rollen `<schema>_writer` (für HA) und `<schema>_reader` (für Abfragen,
z. B. SQL-Sensoren oder Grafana) an. In `pg_hba.conf` den Writer aus dem HA-Netz erlauben,
z. B.:

```
host  homeassistant  lzs_writer  192.168.1.0/24  scram-sha-256
```

**Wer von 0.1.51 oder älter kommt,** spielt nach der Integration `016` und `018` noch einmal ein (die
Schema-Version bleibt 18, Messdaten und festgehaltene Ausfälle bleiben erhalten). `018` macht `werte()` auf
großen Datenbanken deutlich schneller (gemessen: 0,3 s statt 21–46 s), `016` komprimiert das Archiv nach einem
Import und verhindert, dass sich Import und Job gegenseitig abbrechen. Die Ausgabe nennt
`2 von 2 Funktionen auf dem Stand 0.1.54b` (018) und `archiv_importieren auf dem Stand 0.1.57` (016).
Kontrolle danach mit `997_abgleich_skripte.sql`.

Optional (empfohlen): Ausfall-Liste und Board-Funktionen `842`–`845`, Job-Wächter `860`.
Ab 0.1.65 außerdem `861` (Schutz, falls die Uhr des Servers einmal falsch geht) und `862` (Verläufe drei- bis
neunmal so schnell lesen). Beide ändern keine Messdaten und keine Schema-Version. Wer `018` später noch einmal
einspielt, führt danach auch `861` und `862` wieder aus.
Notfall-API: `880` und `server/notfall_api` (siehe [Notfall-API](#notfall-api-ab-0154)).
Index-Gedächtnis (optional, eigene DB): `logbuch_001_einrichten.sql`, danach
`logbuch_002_ereignis_id.sql` (doppelsicheres Schreiben ab 0.1.40).
Verschlüsselte Verbindung mit eigener CA und rollenden Zertifikaten: siehe
[3. Verschlüsselung](#3-verschlüsselung-optional-empfohlen).

**Vorher testen** – die Skripte brauchen Funktionen neuerer TimescaleDB-Versionen. Der
Selbsttest spielt alles in ein Wegwerf-Schema `lzs_probe`, prüft und räumt wieder auf:

```bash
sudo -u postgres bash sql/980_selbsttest_probe.sh   # Ende: SELBSTTEST BESTANDEN
```

### 2. Home Assistant

**HACS:** *HACS → Integrationen → ⋮ → Benutzerdefinierte Repositories* →
`https://github.com/lop888/langzeitspeicher`, Kategorie *Integration*, installieren.
**Manuell:** Ordner `custom_components/lzs` nach `/config/custom_components/` kopieren.

HA neu starten, dann *Einstellungen → Geräte & Dienste → Integration hinzufügen →
Langzeitspeicher*:

| Feld | Bedeutung |
| --- | --- |
| Server, Port | Adresse des DB-Servers, Standard 5432 |
| Datenbank, Schema | wie oben eingespielt, z. B. `homeassistant` / `lzs` |
| Benutzer, Passwort | der Writer aus `004` (`lzs_writer`) |
| Verschlüsselung | `bevorzugt` (Standard), `erzwungen`, `pruefen_ca`, `pruefen_voll` („Prüfen (CA + Name)“) oder `aus` – nur die beiden Prüf-Modi stellen sicher, dass es wirklich der eigene Server ist |
| CA-Zertifikat | nur für die Prüf-Modi: PEM-Datei der CA, absolut oder relativ zum HA-Konfigurationsordner (z. B. `lzs_ca.pem`); leer = Stammzertifikate des Systems |

Die Verbindung und das Schema werden vor dem Anlegen geprüft. Danach schreibt die
Integration sofort mit der Standardregel – also zuerst unter **Konfigurieren** festlegen,
was gespeichert werden soll.

### 3. Verschlüsselung (optional, empfohlen)

Ohne weitere Schritte verschlüsselt die Integration, wenn der Server TLS anbietet (`bevorzugt`), prüft
aber nicht, ob es wirklich der eigene Server ist. Mit `server/pg_tls.sh` bekommt der Server eine eigene CA
und Zertifikate, die sich selbst erneuern; HA prüft dann gegen diese CA.

**Auf dem DB-Server** (Debian, PostgreSQL aus den Paketquellen):

```bash
sudo bash server/pg_tls.sh pruefen          # ändert nichts, zeigt, ob alles da ist
sudo PG_TLS_SAN="DNS:db-server,IP:192.168.1.10,IP:127.0.0.1" bash server/pg_tls.sh einrichten
sudo pg_tls.sh status
```

- `PG_TLS_SAN`: alle Namen und Adressen, unter denen HA den Server erreicht – genau so, wie der Server
  in HA eingetragen ist (Name **oder** IP). Die Angabe wird gemerkt und gilt für jede spätere Rotation.
- `einrichten` legt die CA in `/root/pg-ca` an (gilt rund 200 Jahre), dazu ein aktives Zertifikat und eine
  Reserve, stellt PostgreSQL um, installiert sich nach `/usr/local/sbin/pg_tls.sh`, richtet die tägliche
  Rotation ein (Cron 04:15, gewechselt wird alle 10 Tage) und einen Startschutz vor jedem PostgreSQL-Start.
- **CA-Schlüssel sichern:** `/root/pg-ca/ca.key` an einen sicheren Ort kopieren (verschlüsselt). Ohne ihn
  lassen sich keine neuen Zertifikate ausstellen; wer ihn hat, kann sich als dein Server ausgeben.
- Nur noch verschlüsselte Verbindungen annehmen: in `pg_hba.conf` für HA `hostssl` statt `host`, z. B.
  ```
  hostssl  homeassistant  lzs_writer  192.168.1.0/24  scram-sha-256
  ```
  danach `sudo systemctl reload postgresql`.

**In Home Assistant:**

1. Die CA-Datei vom Server nach HA kopieren, z. B. als `/config/lzs_ca.pem`:
   `sudo cat /root/pg-ca/ca.crt` und den Inhalt (mit `BEGIN`/`END`-Zeilen) in die Datei speichern. Nur
   einmal nötig – die rollenden Serverzertifikate stammen alle von dieser CA.
2. Integration → **Neu konfigurieren**: Verschlüsselung `pruefen_voll` („Prüfen (CA + Name)“),
   CA-Zertifikat `lzs_ca.pem`. Der eingetragene Server muss in `PG_TLS_SAN` stehen.
3. Der Sensor **TLS-Ampel** zeigt grün, wenn verschlüsselt, gegen die CA geprüft und das Zertifikat noch
   mindestens 30 Tage gültig ist. Nach einer Rotation zeigt sie das neue Zertifikat erst, wenn die
   Verbindung neu aufgebaut wurde (spätestens beim HA-Neustart) – die alte Verbindung bleibt gültig.

Kontrolle auf dem Server jederzeit mit `sudo pg_tls.sh status` (u. a. Servernamen von aktivem
Zertifikat, Reserve und künftigen Zertifikaten). Ein Update von `pg_tls.sh`:
`sudo install -m 755 server/pg_tls.sh /usr/local/sbin/pg_tls.sh`.

### Update

Neue Versionen nennen im [CHANGELOG](CHANGELOG.md), ob ein SQL-Skript dazukommt. Reihenfolge
dann: **erst die Integration**, danach das SQL – die Integration kennt die neue
Schema-Version schon, umgekehrt würde sie wegen der Schema-Prüfung das Schreiben anhalten.

Die Integration nimmt jeden Schema-Stand vom Grundaufbau (nach `004`) bis zur höchsten Version an,
die sie kennt (aktuell 18). Wer mehrere Versionen überspringt, spielt die fehlenden Skripte einfach
der Reihe nach ein: jeder Stand dazwischen ist gültig, es wird durchgehend weitergeschrieben. Passt
es doch einmal nicht – Server neuer als die Integration oder ein Skript nur halb eingespielt –, wird
nichts geschrieben, die Werte bleiben im Puffer, der Sensor **Schema-Status** und eine
Reparatur-Meldung nennen den Grund, und es läuft von selbst weiter, sobald es wieder passt.

## Bedienung

*Einstellungen → Geräte & Dienste → Langzeitspeicher → Konfigurieren*. Alles wirkt sofort,
ohne Neustart.

- **Einschließen / Ausschließen:** Entitäten, Labels (auch am Gerät), Geräte, Bereiche,
  Domains, Muster (`sensor.*_energie`), dazu Standard „alles“ oder „nichts“. Rangfolge:
  Entität → Label/Gerät/Bereich → Domain/Muster → Standard; Ausschluss gewinnt auf
  gleicher Ebene.
- **Ungültige Werte** (`unknown`, `unavailable` …): verwerfen, als NULL schreiben oder nur
  den Übergang markieren – global, je Entität oder Label. Dazu die
  **Ausfall-Liste: ausblenden** (Muster für Sensoren, deren Lücken keine Geräteausfälle sind,
  z. B. Funk-Wetterstationen).
- **Art der Verdichtung:** automatisch („letzter Wert“ für Zähler, Schalter, Winkel, Energie
  und Volumen; sonst Mittelwert), je Entität festlegbar.
- **Allgemein:** Lieferintervall (5–30 s), Puffergrenze, Warteschlange auf der Platte (MB,
  Standard 100, das reicht für rund 800.000 Werte), Startsperre nach dem HA-Start, Fehler-Entitäten, Attribute nur für
  ausgewählte Entitäten/Labels/Muster, Index-Gedächtnis.
- **Vorschau:** wie viele Entitäten mit den Regeln gespeichert werden.

**Im Dashboard:** Die Card [Energie-Atlas](https://github.com/lop888/energie-atlas) (ab 1.2.0) bringt
fertige Module mit: `lzs-filter`, `lzs-luecken`, `lzs-attribute`, `lzs-pruefen`, `lzs-logbuch`,
`lzs-profile`, `lzs-ausnahmen` und `lzs-ausfaelle`. Sie zeigen die Regeln und ändern sie über die
Dienste – ganz ohne die Optionsdialoge. Die Regel-Module finden den Sensor „Regeln“ selbst.

`lzs-ausfaelle` braucht zusätzlich SQL `842`–`845` und einen SQL-Sensor auf `fehler_board()`
(der Board-Stand wird auf dem Server alle 5 Minuten vorausgerechnet, Abfragen kosten ~1 ms):

```sql
-- einmalig auf dem Server, für den Benutzer des SQL-Sensors (hier der Reader aus 004)
GRANT EXECUTE ON FUNCTION lzs.fehler_board() TO lzs_reader;
```

```yaml
sql:
  - name: "LZS Ausfälle"
    db_url: !secret lzs_reader_db_url     # postgresql://lzs_reader:…@server/homeassistant
    query: "SELECT * FROM lzs.fehler_board();"
    column: ausfaelle_30d
    unit_of_measurement: "Ausfälle"
    icon: mdi:alert-octagon-outline
```

Zustand = Ausfälle in 30 Tagen; die übrigen Spalten (u. a. `rangliste`, `ausnahmen`,
`laufend`, `berechnet`) werden zu Attributen und von der Card gelesen.

**Profile** (Dienste `profil_*`) schalten Regeln zeitabhängig, z. B. „Ausfälle eines
Wechselrichters nachts nicht erfassen“ (Fenster nach Sonnenauf-/-untergang, Mindestdauer,
Priorität).

### Import aus dem HA-Recorder (ab 0.1.45)

Holt nach, was der HA-Recorder hat und der Langzeitspeicher nicht – z. B. die Zeit vor der
Einrichtung, nach einem eigenen Ausfall oder für Entitäten, die erst später in die Regeln kamen.
Die letzten 7 Tage gehen ohne weiteres Skript; für die Archivzone (siehe unten) braucht es SQL `016`.

1. `lzs.import_vorschau` aufrufen (*Entwicklerwerkzeuge → Aktionen*). Die Antwort zeigt Zeitraum,
   Zonen, Zahl der Entitäten und Zustände, was schon vorhanden ist, und warnt bei Sensoren, die der
   Recorder gar nicht aufzeichnet (für sie lässt sich nichts nachholen).
2. Mit denselben Angaben `lzs.import_starten`. Der Import läuft im Hintergrund;
   `lzs.import_abbrechen` beendet ihn.
3. Stand und Zähler stehen im Sensor **Import**.

| Angabe | Bedeutung |
| --- | --- |
| `zeitraum` | `von_bis`, `bis` (alles bis zu einem Zeitpunkt), `seit` (ab einem Zeitpunkt bis jetzt), `alles` |
| `filter` | `regeln` (was nach Regeln und Profilen gespeichert wird, plus `auswahl`), `alle` (alles im Recorder), `nur_auswahl` |
| `auswahl` / `ausschluss` | Entitäten oder Muster mit `*`, z. B. `sensor.gas*`; der Ausschluss gilt immer zuletzt |
| `quelle` | `auto` (Zustände, solange der Recorder sie hat, davor die Langzeitstatistik), `zustaende`, `statistik` |
| `attribute` / `fehler` | Attribute (nur bei Attributauswahl) bzw. Fehler-Entitäten mit nachtragen |
| `nie_beachten` | „Nie senden“ und sperrende Profile auch für ausgewählte Entitäten beachten (Standard: ja) |

Wohin die Daten gehen, entscheidet ihr Alter – damit nichts Bestehendes leidet:

- **Rohzone** (letzte 7 Tage): als Rohdaten über das normale Lieferprotokoll, je Zeitpunkt
  abgeglichen mit dem, was schon da ist oder noch geliefert wird. Stufen und Zeitmittel rechnen
  das selbst nach.
- **Archivzone** (ganze Stunden vor dem Start der eigenen Aufzeichnung, `start_neu`): als
  Stundenwerte ins Archiv. Vorhandene Stunden bleiben unverändert; die Tageswerte rechnet der Job
  `lzs_archiv_tag` stündlich nach (große Zeiträume in Etappen von 31 Tagen).
- **Gesperrte Zone** (dazwischen): wird nie importiert. Dort sind die Stufen schon aus eigenen
  Rohdaten gebildet; nachträgliche Rohdaten würden beim Nachrechnen die Stufenwerte anderer
  Entitäten gefährden.

Der Import verhält sich wie der Betrieb: Lücken-Modus, Profile zu ihrer jeweiligen Zeit,
Startsperre bei jedem früheren HA-Start, Mindestdauer und Ausnahmen der Fehler-Entitäten. Er läuft
in kleinen Häppchen (der Betrieb hat Vorrang), wartet bei einem Ausfall des Servers und setzt nach
einem HA-Neustart an seinem Stand fort.

### Export in die HA-Langzeitstatistik (ab 0.1.62)

Der Rückweg: Stundenwerte aus lzs kommen in die Langzeitstatistik von Home Assistant – etwa wenn die HA-Datenbank verloren
ging oder Lücken hat. Danach stimmen Energie-Dashboard und Statistik-Graphen wieder. Erst `export_vorschau`, dann mit
denselben Angaben `export_starten`; `export_abbrechen` beendet ihn. Stand: Sensor „Export“. Braucht SQL 014.

- **Nur Stundenwerte.** Der Verlauf der letzten Tage, Schalter, Binärsensoren und Texte lassen sich in HA nicht zurückschreiben.
- **In der Vorgabe nur fehlende Stunden.** Ersetzen geht mit `modus: ueberschreiben`, dann mit Sicherung der alten Werte.
- **Von selbst läuft er nie**, und geschrieben wird nur über den offiziellen Weg des Recorders.
- **Eine einzelne Entität** geht in beide Richtungen, auch unter anderem Namen: `quelle_entitaet` und `ziel_entitaet`.

Alle Angaben, Beispiele und Grenzen: [docs/EXPORT.md](docs/EXPORT.md).

### Notfall-API (ab 0.1.54)

Eine Seite auf dem DB-Server, die direkt aus dem Langzeitspeicher liest – für die Zeit, in der Home
Assistant nicht läuft: Entität suchen, aktueller Wert, auf Knopfdruck der Verlauf (Stunde bis Jahr oder
von–bis). Lücken bleiben Lücken.

- **Standard: gesperrt.** Freigeben unter *Konfigurieren → Notfall-API*. Die Sperre steht in der Datenbank
  und wird dort vor jeder Abfrage geprüft; fehlt sie, gilt gesperrt. Beim Beenden von HA bleibt sie, wie sie ist.
- Eigene Rolle ohne Passwort (nur lokaler Socket), nur lesend, ohne Zugriff auf das lzs-Schema. HTTPS mit
  der eigenen CA, erreichbar nur aus den Netzen unter `erlaubt`. Ohne Aufruf keine Last.
- Wer die Seite im erlaubten Netz öffnet, sieht nach der Freigabe alle gespeicherten Werte – eine Anmeldung
  gibt es nicht.
- Einrichten: SQL `880`, dann `server/notfall_api/einrichten.sh`. Anleitung:
  [server/notfall_api/LIESMICH.txt](server/notfall_api/LIESMICH.txt).

## Sensoren

Alle unter dem Gerät „Langzeitspeicher (<schema>)“:

| Sensor | Inhalt |
| --- | --- |
| Version | Integrationsversion, Schema-Stand (Skript, eingespielt) |
| Schema-Status | `ok`, `offline`, `zu_alt`, `zu_neu`, `unvollstaendig`, `fehlt`, `leer`; Attribute u. a. `liefern_angehalten`, `schema_version_server`, `fehlt` |
| TLS-Ampel | `gruen`, `gelb` oder `rot` mit Grund; grün nur verschlüsselt, gegen die CA geprüft und mit mindestens 30 Tagen Restlaufzeit |
| Letzte Lieferung | Zeitpunkt der letzten bestätigten Lieferung |
| Puffer | Zeilen im Speicher |
| Werte in Warteschlange | alles noch nicht Gelieferte; `davon_zaehler`, `auf_platte_mb`, `pakete`, `aeltester_wert`, `verworfen_momentanwerte` |
| Schreibfehler | Anzahl; Attribut `letzter_fehler` und die letzten Fehler; `einheit_abweichend` und `nicht_registrierbar` nennen höchstens 50 Namen, dazu die Anzahl (ab 0.1.67) |
| Geschriebene Zeilen | seit Start |
| Gespeicherte Entitäten | laut Regeln |
| Quarantäne | Zeilen in abgelehnten Lieferungen |
| DB-Jobs mit Fehler | Timescale-Jobs des Schemas mit Fehler oder mit „steht bis …“, wenn die Uhr des Servers falsch ging; `uhr_abweichung_s` |
| Zeilen 24 h (DB) | was der Server in 24 h bekommen hat |
| Regeln | aktuelle Regeln und Profile (für Dashboards) |
| Letzte Index-Änderung | nur mit Index-Gedächtnis |
| Import | Stand des Imports aus dem HA-Recorder (`bereit`, `laeuft`, `wartet`, `fertig`, `abgebrochen`, `fehler`); Attribute u. a. `fortschritt`, `bearbeitet_bis`, `roh_zeilen`, `archiv_stunden`, `schon_da` |
| Export | Stand des Exports in die Langzeitstatistik (`bereit`, `laeuft`, `wartet`, `fertig`, `konflikte`, `abgebrochen`, `fehler`) mit Zählern und Protokoll |

## Dienste

| Dienst | Zweck |
| --- | --- |
| `lzs.quarantaene_wiederholen` | Lieferungen aus der Quarantäne erneut senden (prüft je Datensatz, nichts doppelt; `auch_alte` nur bis zur Rohdatengrenze) |
| `lzs.regel_aendern` / `lzs.regel_setzen` | Einträge einer Regel-Liste hinzufügen/entfernen bzw. Einzelwert setzen |
| `lzs.regel_erklaeren` | warum eine Entität (nicht) gespeichert wird, welche Art, welcher Lücken-Modus |
| `lzs.profil_setzen` / `lzs.profil_loeschen` / `lzs.profil_ziel` / `lzs.profil_pruefen` | Profile verwalten und testen |
| `lzs.import_vorschau` / `lzs.import_starten` / `lzs.import_abbrechen` | Import aus dem HA-Recorder: erst ansehen, dann starten (siehe [Bedienung](#import-aus-dem-ha-recorder-ab-0145)) |
| `lzs.export_vorschau` / `lzs.export_starten` / `lzs.export_abbrechen` | Export in die HA-Langzeitstatistik (siehe [docs/EXPORT.md](docs/EXPORT.md)) |

Änderungsdienste sind nur für Administratoren.

## Daten abfragen

Mit dem Reader-Benutzer, z. B. in SQL-Sensoren, Grafana oder `psql`:

```sql
SET search_path TO lzs;

-- Werte mit automatischer Stufenwahl; max_punkte begrenzt die Anzahl
SELECT * FROM werte('sensor.netzbezug', now() - interval '7 days', now());
SELECT * FROM werte('sensor.netzbezug', now() - interval '1 year', now(), NULL, 500);
--  -> zeit, wert, text_wert, status (wert | unveraendert | ausfall | keine_daten)

SELECT * FROM aktuell WHERE entity_id LIKE 'sensor.wechselrichter%';   -- letzter Stand
SELECT * FROM system_zustand;                                         -- Jobs, Rückstand
SELECT * FROM groessen();                                             -- Größe je Stufe
SELECT * FROM ausfaelle(now() - interval '30 days', now());           -- Ausfälle (ab 013)
```

`ltss_kompat` liefert die Spalten von LTSS (`time, entity_id, state, attributes`) für den
Übergang bestehender Abfragen – für neue Abfragen besser `werte()` oder `aktuell` nehmen.

**Zähler:** Gespeichert wird der Zählerstand, so wie er kommt – in den Stufen der letzte Stand je
Raster. Der Langzeitspeicher rechnet selbst keinen Verbrauch und erkennt keinen Reset: Ein
Zählertausch oder ein Rücksprung auf 0 steht unverändert in den Daten, nichts wird geglättet oder
umgerechnet. Den Verbrauch bildet die Auswertung als Differenz zweier Stände; sie muss entscheiden,
wie sie einen Rücksprung behandelt – am ehrlichsten als Lücke statt als negativen Verbrauch.

## Ausfallsicherheit

| Fall | Verhalten |
| --- | --- |
| Server kurz weg (< 60 s) | Werte bleiben im Puffer, Wiederholung mit wachsendem Abstand (5 s … 1 min) |
| Server länger weg | ab 60 s jede Minute ein Paket mit fester UUID auf die HA-Platte (`.storage/lzs_<entry>_warteschlange/`); danach gebündelt nachgesendet, älteste zuerst |
| HA startet ohne Server | Integration startet **offline**, puffert und versiegelt wie oben; Register wird geladen und alles geliefert, sobald Verbindung **und** Schema passen |
| Warteschlange voll (Grenze MB) | erst Momentanwerte auf einen Wert je Minute ausdünnen, dann älteste Momentanwerte verwerfen; Zähler und Ausfälle nie; jedes Verwerfen wird gezählt. Die Zeit der verworfenen Werte erscheint als Lücke, der letzte Stand je Entität kommt trotzdem an (ab 0.1.61) |
| Bestätigung geht verloren | dieselbe Lieferung wird erneut gesendet, die DB erkennt sie an der UUID |
| DB lehnt Inhalt ab | nach drei Versuchen Quarantäne (übersteht Neustarts), wird halbiert bis nur die fehlerhaften Datensätze übrig sind |
| Schema passt nicht | nichts schreiben, Reparatur-Meldung, Werte bleiben im Puffer; läuft von selbst weiter, wenn es wieder passt |
| HA wird beendet | letzter Versuch (max. 15 s), Rest wird gesichert und beim Start unter fester ID geliefert; danach schließt das Index-Gedächtnis ab (auch Einträge aus dem letzten Lauf) |
| Sicherung auf der Platte scheitert | nichts wird abgelöst oder gelöscht, bevor die Sicherung gelingt; der Start bricht deshalb nicht ab, die Sicherung wird im nächsten Takt nachgeholt |
| HA-Platte voll oder nur noch lesbar | geliefert wird weiter; lässt sich die Datei eines schon gelieferten Pakets nicht löschen, wird es jede Minute erneut versucht (ab 0.1.61) |
| Eintrag gelöscht (ab 0.1.67) | wartet nichts mehr, räumt die Integration ihre Dateien weg; sonst bleiben die Werte liegen, HA zeigt eine Benachrichtigung, und ein neuer Eintrag mit derselben Datenbank liefert sie nach |
| DB aus einer Sicherung zurückgespielt (ab 0.1.65) | HA kann weiterlaufen: Die Integration wartet, bis alles eingespielt ist, erkennt den älteren Stand und lädt die Entitäten neu ([Anleitung](docs/BETRIEB.md#datenbank-aus-einer-sicherung-zurückspielen)) |
| HA-Rechner angehalten, Absturz, Stromausfall (ab 0.1.63/0.1.65) | die Zeit ohne Aufzeichnung erscheint als Lücke, nicht als gerade Linie |
| DB gewechselt (Reconfigure, Restore) | offene Lieferungen werden vor dem Senden gegen das aktuelle Register geprüft und über die Entitätsnamen neu zugeordnet (ab 0.1.42) |

Details: [docs/BETRIEB.md](docs/BETRIEB.md).

## Diagnose und Logs

- **Reparaturen** (*Einstellungen → System → Reparaturen*): Schema passt nicht (beim Start
  oder im Betrieb).
- **Diagnose-Download** (*Geräte & Dienste → Langzeitspeicher → ⋮ → Diagnose herunterladen*):
  Optionen, Zähler, letzte Fehler, Größen je Stufe. Host, Benutzer, Datenbank und Passwort
  sind geschwärzt.
- **Log** für die Fehlersuche:

  ```yaml
  logger:
    logs:
      custom_components.lzs: debug
  ```

  Wiederholte Verbindungsfehler werden gedrosselt (1., 2., 3., dann jeder 10.).
- **Auf dem Server:** `system_zustand`, `verdichtung_rueckstand` und

  ```sql
  SELECT job_id, proc_name, err_message FROM timescaledb_information.job_errors
  ORDER BY finish_time DESC LIMIT 5;
  ```

## Werkzeuge für den Server

| Skript | Zweck |
| --- | --- |
| `980_selbsttest_probe.sh` + `990`/`998`/`999`/`996`/`994`/`993` | alle Skripte in ein Wegwerf-Schema, automatische Prüfung, aufräumen (`978`) |
| `997_abgleich_skripte.sql` | stimmen die Funktionen auf dem Server mit den Skripten überein? (nur lesen) |
| `995_pruefung_roh_behalten.sql` | Nachweis, dass behaltene Rohdaten vollständig sind |
| `842`–`845` | Ausfall-Liste mit Ausnahmen, Board-Funktion `fehler_board()` (alle 5 min vorausgerechnet) |
| `846_archiv_groessen.sql` | Größen des Archivs einzeln in `groessen_mb()`. Setzt diese Board-Funktion (Skript 840) voraus, die hier nicht enthalten ist |
| `880_notfall_api.sql`, `server/notfall_api/` | Notfall-API: Sperre, Abfrage-Funktionen und Webseite für die Zeit ohne Home Assistant |
| `851_ausfall_schliessen.sql` | offene Ausfälle genannter Entitäten von Hand schließen, die es in HA nicht mehr gibt (ab 0.1.64 macht das die Integration selbst; fügt je Name höchstens eine Zeile hinzu) |
| `860_job_waechter.sql` | `job_waechter()`: fehlgeschlagene, überfällige, hängende Timescale-Jobs einer DB |
| `861_uhr_absichern.sql` | Schutz und Reparatur, wenn die Uhr des Servers falsch ging: weckt stehende Jobs, verhindert zu frühes Löschen |
| `862_lesen_schnell.sql` | `werte()`, Lücken und `ltss_kompat` schneller; vergleicht alt und neu an den eigenen Daten und bricht bei jedem Unterschied ab |
| `server/umstieg_stabil.sh` | hebt eine Datenbank vom Stand 0.1.22 (Schema 12) in einem Rutsch auf 18: prüfen, sichern, einspielen, kontrollieren |
| `870_restore_test.sh` | Backup-Probe: letzten `pg_dump` in eine Wegwerf-DB, Stichproben vergleichen, wöchentlich per Cron |
| `800` / `810` / `985` | Übernahme der LTSS-Daten (nur lesend aus LTSS) und Vergleich |
| `logbuch_001_einrichten.sql` | eigene DB für das Index-Gedächtnis |
| `logbuch_002_ereignis_id.sql` | Ereignis-ID im Index-Gedächtnis: kein Eintrag doppelt, auch nach Neustart mit älterer Sicherung |
| `server/pg_tls.sh` | eigene CA + rollende Serverzertifikate (aktiv + Reserve, Rotation alle 10 Tage, Startschutz, `status.json`) |

Jedes Skript beschreibt im Kopf Aufruf, Voraussetzungen und was es ändert.

## Entwicklung und Tests

```bash
pip install -r requirements_test.txt
python -m pytest -q                                   # ohne Datenbank: DB-Tests werden übersprungen
LZS_PG_HOST=127.0.0.1 python -m pytest -q             # mit Wegwerf-PostgreSQL (postgres ohne Passwort)
LZS_PG_LOKAL=1 python -m pytest -q                    # lokaler Wegwerf-Cluster über runuser -u postgres
```

Vor dem ersten Test prüft eine Schranke, dass der freigegebene Cluster nur Wegwerf-Datenbanken
(`lzs_test_*`) enthält – sonst bricht der Lauf ab. `tests/test_pg_tls_0141.py` prüft
`server/pg_tls.sh` mit echtem openssl in einem Wegwerf-Verzeichnis. Weitere Nachtests mit eigenen
Voraussetzungen (echter HA-Stopp, eigener PostgreSQL-Cluster) liegen in `tests_extern/`.

Die DB-Tests legen eigene Schemas an und löschen sie wieder – **nie gegen einen produktiven
Server laufen lassen**. TimescaleDB-Funktionen werden lokal nachgebildet; das Echte prüft
der Selbsttest `980` auf dem Server. Hat der Wegwerf-Cluster TimescaleDB, laufen zusätzlich die
Tests zu `016`, `017`, `018` und `800` sowie die Tempo-Tests (`test_tempo_pg.py`, 2,5 Mio. Rohzeilen) gegen das
Echte (sonst werden sie übersprungen).

Die Server-Funktionen selbst (Verdichten, Zeitmittel, Aufräumen, `werte()`, Ausfall-Liste, Archiv) prüft ein
Zufallstest in `tests_extern/zufall/`: Ein eigener Cluster läuft mit gestellter Uhr durch simulierte Wochen, und
eine zweite, unabhängige Rechnung vergleicht an Prüfpunkten alles, was der Server liefert – auch dann, wenn neue
Skripte mitten im Lauf auf ein Schema mit Daten eingespielt werden.

Arbeitsweise im Projekt: jede Änderung mit Test **und Gegenprobe** (die Änderung wird
testweise zurückgenommen, der Test muss dann fehlschlagen).

Beta-Kanal: `python tools/build_beta.py` baut `dist/custom_components/lzs_beta` – gleicher
Code, eigene Domain, Standard-Schema `lzs_test`, dazu Steuer-Entitäten. So laufen stabile
Version und Beta parallel in derselben HA-Instanz. Ist „Beta aktiv“ aus, zeichnet der Eintrag nichts auf und
lässt ab 0.1.58 auch alles in Ruhe, was für das ganze Schema gilt (Notfall-Sperre, Ausnahmen, offene Ausfälle,
Lebenszeichen, Index-Gedächtnis). So kann eine zweite HA-Instanz am selben Schema hängen, ohne zu stören.

## Bekannte Grenzen

- Stufen und Jobs sind nur auf echter TimescaleDB prüfbar (`980`).
- Bei einem harten Absturz von HA gehen die Werte der letzten Sekunden im Speicher verloren
  (beim normalen Beenden nicht), während eines Ausfalls des Servers höchstens gut eine Minute – ebenso zurückgestellte Werte einer Entität, die der Server nicht annimmt.
- Paketdateien der Warteschlange werden ab 0.1.57 streng gelesen: Hat eine Zeile nicht die Form, in der die
  Integration sie schreibt (z. B. nach einem Eingriff von Hand), bleibt die ganze Datei liegen und wird als
  unlesbar gemeldet. Gelöscht wird nichts.
- Eine Lücke wegen voller Warteschlange gilt für alle Entitäten, auch für Zähler, deren Stände vollständig da sind:
  Wo ein Zählerstand vorliegt, zeigt ihn `werte()`; bewegte sich der Zähler in dieser Zeit nicht, steht dort
  `keine_daten` statt `unveraendert`.
- „Letzter Wert“ über `ltss_kompat` ohne Zeitgrenze (`ORDER BY time DESC LIMIT 1`) liest alle nicht komprimierten
  Rohzeilen und ist langsam. Dafür `aktuell` nehmen oder eine Zeitgrenze mitgeben.
- Im Lücken-Modus „verwerfen“ kennt die DB keine Ausfälle; `werte()` meldet dann
  `unveraendert`, wo eigentlich ein Ausfall war. Wo Ausfälle zählen: Modus „NULL“ oder „markieren“.
- Während eines Offline-Starts entstehen keine Fehler-Entitäten (die Schema-Version ist noch unbekannt).
- Daten älter als die Rohdatengrenze (10 Tage) lassen sich nicht mehr gefahrlos nachliefern.
- Ausfall-Markierungen im Sensor selbst (Lücken-Modus „NULL“ oder „markieren“) hält der Server ab SQL 018 fest,
  bevor er die Rohdaten nach 10 Tagen löscht: `werte()` zeigt den Ausfall dauerhaft als `ausfall`, und das Zeitmittel
  zählt den Wert von vor dem Ausfall bei der Rückkehr nicht mit. Das gilt für Ausfälle, deren Rohdaten beim Einspielen
  von 018 noch da sind, und alle späteren. Ältere bleiben, wie sie waren: Lag in der Stunde der Markierung noch ein
  gültiger Wert, gilt der alte Wert dort bis zur Rückkehr weiter (`unveraendert`, im Zeitmittel mitgezählt).
  Festgehalten wird ein Ausfall mit dem nächsten gültigen Eintrag als Ende; kommt später ein gültiger Eintrag mit
  früherem Zeitstempel nach (Nachlieferung, Import), zieht der nächste Lauf von `lzs_aufraeumen` das Ende dorthin vor
  (ab 0.1.51). Stehen ein gültiger Eintrag und eine Markierung in derselben Mikrosekunde (kann Home Assistant nicht
  liefern, ein eigener Import schon), gilt überall der gültige Eintrag; meldet die Fehler-Entität zur selben Zeit
  einen Ausfall, gilt der Ausfall.
- Die Integration setzt die Fehler-Entität mit jedem gültigen Wert zurück. Liefert eine andere Quelle (ein eigener
  Import) einen gültigen Wert, während die Fehler-Entität weiter einen Ausfall meldet, endet der Ausfall in `werte()`
  an diesem Wert nur, solange dessen Rohzeile da ist (10 Tage); danach gilt wieder die Fehler-Entität bis zu ihrer
  nächsten Meldung (Raster ohne eigenen Eintrag zeigen dann `ausfall` statt `unveraendert`).
- **Zurück auf den Stand vor 018** geht, indem man `005` bis `016` (für den Stand 0.1.49: bis `017`) der Reihe nach
  noch einmal einspielt; Schema-Nummer 18 und die Tabelle `ausfall_marke` bleiben stehen. Die älteren Fassungen lesen
  `ausfall_marke` nicht: Schon festgehaltene Ausfälle erscheinen dann wieder wie vor 018 (`unveraendert` oder
  `keine_daten` statt `ausfall`), und das ältere `lzs_aufraeumen` hält nichts mehr fest – Markierungen, die in dieser
  Zeit aus den Rohdaten gelöscht werden, sind endgültig weg. Mit 018 sind die vorher festgehaltenen wieder sichtbar.
  Im Modus „verwerfen“ (Standard) gibt es keine Markierungen; dort hat der Rückweg keine dieser Folgen.
- `ltss_kompat` kennt keinen Status: Steht in einem Raster nur eine Ausfall-Markierung, war der Sensor zu Beginn des
  Rasters aber noch gültig, zeigt die Sicht das Zeitmittel dieses Anfangs; `werte()` meldet für dasselbe Raster
  `ausfall` ohne Wert.
- Rohdaten und die 15-Minuten-Stufe gibt es erst ab dem Start der eigenen Aufzeichnung (`start_neu`). Ohne Angabe
  wählt `werte()` für einen Zeitraum, der davor beginnt, die Stundenstufe; wer ausdrücklich `'15'` oder `'roh'`
  verlangt, bekommt dort keine Altdaten. Den Tag von `start_neu` rechnet `werte()` ab SQL 018 aus Altdaten-Stunden und
  neuen Daten zusammen; wer `stufe_tag` direkt liest, sieht für diesen einen Tag nur die neuen Daten.
- Zwei verschiedene Werte derselben Entität in derselben Mikrosekunde kann Home Assistant nicht liefern. Kämen sie
  doch (etwa durch einen eigenen Import): Bei Zahlen nimmt das Zeitmittel ab SQL 018 auch als Anfangswert des nächsten
  Rasters die größere, solange die Rohdaten da sind; in den Stufen steht als letzter Wert eine der beiden (welche, ist
  nicht festgelegt), und nach dem Löschen der Rohdaten kommt auch der Anfangswert von dort. Bei zwei Texten hält der
  Löschwächter in `lzs_aufraeumen` ab SQL 018 nicht mehr an; steht in der Stufe ein Text, den es in den Rohdaten nicht
  gibt, hält er weiter an.
- Entitäten, die abwechselnd Zahlen und Texte liefern (z. B. eine Restzeit, die am Ende „fertig“ meldet): In Rastern
  ohne eigenen Eintrag steht immer der letzte Eintrag. Ob daneben auch der ältere Eintrag der anderen Art steht (die
  letzte Zahl neben dem Text), hängt vom Beginn der Abfrage ab. Kamen Zahl und Text in derselben Stunde und danach über
  zehn Tage nichts mehr, weiß lzs nicht mehr, was davon zuletzt galt (die Rohdaten sind gelöscht): Das Zeitmittel, in das
  der nächste Wert fällt, rechnet dann bis dahin mit der Zahl.
- Nachgelieferte Werte (nach einem Ausfall, Import) stehen sofort in den Rohdaten, in den Stufen erst nach dem
  nächsten Lauf ihrer Jobs. Bis dahin zeigt `werte()` für diese Zeit den Stand von davor.
- Vor einem Rückweg von 0.1.67 oder 0.1.66 auf 0.1.65 oder älter sollte der Sensor „Werte in Warteschlange“ 0 zeigen.
- Import: Daten zwischen dem Start der eigenen Aufzeichnung (`start_neu`) und den letzten 7 Tagen
  (gesperrte Zone) lassen sich nicht importieren. Was für eine Zeit als Lücke festgehalten ist
  (`keine_daten`), bleibt eine Lücke – importierte Werte darin werden angezeigt, die Zeit zwischen
  ihnen aber nicht als „unverändert“. Was der Recorder nie aufgezeichnet hat, kann der Import nicht
  nachholen.
- Lieferungen, die noch mit einer Version vor 0.1.42 gesichert wurden, kennen die Bedeutung ihrer
  Nummern nicht: Nach einem DB-Wechsel kommen sie gesperrt in die Quarantäne (ab 0.1.43) und müssen
  von Hand geklärt werden – besser vor dem Wechsel alles ausliefern lassen.
- Die Doku ist deutsch. Die Oberfläche gibt es auf Deutsch, Englisch, Französisch, Spanisch, Italienisch,
  Niederländisch, Polnisch und Hebräisch (Latein liegt bei, Home Assistant bietet es aber nicht zur Auswahl an).

## Entstehung

Der Langzeitspeicher ist ein privates Projekt von [lop888](https://github.com/lop888) für
das eigene Smart Home. **Code, SQL-Skripte, Tests und Dokumentation wurden zusammen mit
[Claude](https://claude.ai) (KI-Assistent von Anthropic) geschrieben**; Anforderungen,
Entscheidungen, Tests im echten Betrieb und Abnahme kamen vom Autor. Jede Version wurde vor
dem Einsatz automatisch getestet und auf dem eigenen Server in einem Beta-Kanal parallel
zur stabilen Version erprobt (u. a. Server-Ausfälle, Neustarts ohne Server, falsches Schema).
Seit Dezember 2026 kommen mehrere unabhängige Prüfrunden durch andere KI-Modelle dazu; jeder
Befund wird zuerst als Test nachgestellt (muss gegen die alte Fassung fehlschlagen), dann behoben.

Trotzdem gilt: Nutzung auf eigene Verantwortung, vorher Backups anlegen und den Selbsttest
laufen lassen.

### Mitwirkende

- [lop888](https://github.com/lop888) – Idee, Anforderungen, Entscheidungen, Tests im echten Betrieb und Abnahme
- [Claude](https://claude.ai) (KI-Assistent von Anthropic) – Code, SQL, Tests und Dokumentation

## English summary

**Langzeitspeicher** ("long-term storage") is a Home Assistant custom integration that stores
entity states in **PostgreSQL + TimescaleDB** on a separate server.

- Raw values for 10 days, then 15-min / hourly / daily continuous aggregates (hourly and daily
  kept forever), time-weighted means, "last value" for counters/switches, compression per entity.
- Gaps stay visible: outages are marked, never interpolated; `werte()` returns a status per bucket.
- Batched delivery via `COPY` with a delivery UUID and checksums – no duplicates, no partial writes.
- Buffer on outage, on-disk queue on the HA host after 60 s (survives restarts), offline start
  when the server is down at boot, quarantine for rejected data, schema version check with
  repair issues.
- Include/exclude by entity, label, device, area, domain and pattern; time-based profiles;
  16 diagnostic sensors.
- Import from the HA recorder (since 0.1.45): backfills what the recorder has and lzs lacks, with a
  preview, in the background, without duplicates.
- Export into the Home Assistant long-term statistics (since 0.1.62), also for a single entity or under a
  different name; see [docs/EXPORT.md](docs/EXPORT.md) (German).
- Optional emergency web page on the database server (since 0.1.54): look up values and history while Home
  Assistant is down. Locked until you enable it in the integration options.

Setup: run `sql/001`–`018` with `-v schema=<name>` (see above), add `custom_components/lzs`
(HACS custom repository or manually), then add the integration *Langzeitspeicher* in the UI.
Upgrading from 0.1.51 or older: update the integration, then run `016` and `018` again.
The UI is available in English and seven other languages; documentation and SQL comments are German.

Written together with Claude (Anthropic's AI assistant); requirements, decisions and real-world
testing by the author. Use at your own risk and keep backups.

## Lizenz

[MIT](LICENSE)
