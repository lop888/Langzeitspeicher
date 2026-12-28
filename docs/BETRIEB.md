# Betrieb im Detail

Ergänzung zur [README](../README.md): wie der Server speichert, verdichtet und aufräumt,
wie Lieferungen abgesichert sind und was bei Fehlern passiert. Versionsangaben („ab 0.1.x“)
zeigen, seit wann ein Verhalten gilt.

## Speicher-Lebenszyklus

| Stufe | Chunk | Komprimiert nach | Gelöscht nach |
| --- | --- | --- | --- |
| `messung` (roh) | 1 Tag | 1 Tag | 10 Tage, frühestens nach Verdichtung |
| `stufe_15` | 7 Tage | 10 Tage | 30 Tage, frühestens nach Verdichtung |
| `stufe_60` | 3 Monate (Start) | 3 Monate | nie |
| `stufe_tag` | 1 Jahr | 1 Jahr | nie |
| `archiv_stunde` (Altdaten) | 1 Jahr | 30 Tage | nie |
| `zeitmittel_15` (ab 009) | 7 Tage | 10 Tage | 30 Tage, wie `stufe_15` |
| `zeitmittel_60` / `_tag` | 3 Monate / 1 Jahr | 3 Monate / 1 Jahr | nie |

Jede Stufe speichert Summe, Anzahl, letzten gültigen Wert und letzten Text.
Ausfälle (NULL) zählen weder als Wert noch als letzter Wert; ein Raster nur mit
Ausfällen hat Anzahl 0 und bleibt im Graph als Lücke sichtbar.

**Mittelwerte sind zeitgewichtet (ab 009).** Summe / Anzahl mittelt über die
gespeicherten Wertwechsel – ein lange gleicher Wert ist eine Zeile, eine unruhige
Phase hundert, sie zählt viel zu stark (Vergleich mit LTSS am 27.11.2026:
Haushaltsverbrauch 13–14 Uhr 2.501 W statt richtig 1.438 W). Darum rechnet der Job
`lzs_zeitmittel` (alle 15 min) je Raster `integral` (Wert × Sekunden) und `dauer`
(Sekunden mit gültigem Wert) in `zeitmittel_15/60/tag`:
- Jeder Wert gilt bis zum nächsten Eintrag; eine Lücken-Markierung oder ein Text
  beendet die Gültigkeit. Den Wert am Rasterbeginn liefert der Eintrag davor.
- Sind die Rohdaten davor schon gelöscht, liefert ihn die Stundenstufe. Ausfälle über
  eine Markierung hält der Server vor dem Löschen fest (ab SQL 018, Tabelle
  `ausfall_marke`): Beginnt ein Raster in einem solchen Ausfall, gilt kein Wert, und
  es zählt erst ab der Rückkehr des Sensors. Kommt später ein gültiger Eintrag mit
  früherem Zeitstempel nach, zieht der nächste Lauf von `lzs_aufraeumen` das
  festgehaltene Ende dorthin vor (ab 0.1.51).
- Eine Zeile gibt es nur für Raster mit mindestens einem Eintrag (wie bei den
  Stufen); sie deckt das ganze Raster ab.
- Nachlieferungen erkennt der Job am Lieferprotokoll und rechnet ab dort neu.
- Rohdaten werden erst gelöscht, wenn ihre Zeitmittel berechnet sind. Vor der
  Löschgrenze (`roh_geloescht_bis`) rechnet der Job nichts neu: dort sind die
  Rohdaten unvollständig, der gespeicherte Wert stammt aus vollständigen.
- `werte()` und `ltss_kompat` liefern für Art „mittel“ das Zeitmittel; für das
  jüngste, noch offene Raster bis zur Berechnung den Wechsel-Mittelwert.
- Grenze: Im Lücken-Modus „verwerfen“ kennt die DB keine Ausfälle – dort gilt ein
  Wert bis zum nächsten. Wo Ausfälle zählen sollen, Modus „markieren“ wählen.
- Nach einer Übernahme alter Rohdaten (800) `SELECT zeitmittel_neu_ab('<Beginn>');`
  aufrufen, damit der Job sie nachrechnet (sie laufen nicht über das Lieferprotokoll).
Zählerstände und Art „letzter“ sind davon nicht berührt.

Gelöscht wird nur, was die nächste Stufe nachweislich enthält: Der nächtliche Job
`lzs_aufraeumen` (04:45) vergleicht Tag für Tag die Anzahl der Werte und Raster von
Quelle und Stufe. Weicht etwas ab, löscht er nichts und meldet einen Fehler (Sensor
„DB-Jobs mit Fehler“). Die Meldung nennt den Tag und sagt, ob Nachrechnen sicher ist:

- „Die Quelle ist vollständig, Nachrechnen ist sicher“ – mit dem passenden
  `CALL refresh_continuous_aggregate(…)`.
- „ACHTUNG … NICHT nachrechnen“ – die Stufe enthält Werte, die in der Quelle fehlen
  (z. B. alte Daten in einen schon gelöschten Tag geschrieben). Nachrechnen würde
  diese Stufenwerte löschen, auch in stufe_60. Dann erst die Ursache klären.

Continuous Aggregates rechnen beim Nachrechnen den Zeitraum komplett aus der Quelle
neu. Fehlt in der Quelle etwas, fehlt es danach auch in der Stufe.

```sql
SELECT job_id, err_message FROM timescaledb_information.job_errors
WHERE proc_name = 'lzs_aufraeumen' ORDER BY finish_time DESC LIMIT 1;
```

## Lieferung (Handschlag)

1. Lieferung mit eindeutiger Nummer, Zeilenzahl und Summe anmelden.
2. Zeilen per `COPY` in eine temporäre Eingangstabelle.
3. Die DB zählt und summiert nach. Nur wenn beides stimmt: übernehmen, sonst
   kompletter Abbruch ohne eine geschriebene Zeile.
4. Erst nach dem Commit löscht die Integration ihren Puffer.

Geht die Bestätigung verloren, wird dieselbe Lieferung erneut gesendet und von
der DB als „bereits erhalten“ erkannt. Es entsteht nichts doppelt.

Ist die DB länger weg, legt die Integration die Werte auf der HA-Platte ab (siehe
[Warteschlange](#warteschlange-auf-der-platte-und-offline-start-ab-0131--0133)).

## Fehlerverhalten

- **DB nicht erreichbar**: Daten bleiben im Puffer, Wiederholung mit wachsender
  Wartezeit (5 s bis 1 min, vor 0.1.61 bis 5 min; bei anderen Fehlern bis 5 min). Nach einer Minute wandert
  der Puffer auf die HA-Platte. Ist auch dort kein Platz mehr, gehen zuerst Momentanwerte, Zähler
  und Ausfall-Markierungen zuletzt. Nach dem Ausfall steht im Log, für welche Zeit Werte fehlen.
- **HA-Platte voll oder nur noch lesbar** (ab 0.1.61): Geliefert wird weiter. Lässt sich die Datei eines
  schon gelieferten Pakets nicht löschen, versucht es die Integration jede Minute erneut; startet HA vorher
  neu, erkennt der db-server das Paket an seiner ID. Vorher ging dasselbe Paket immer wieder raus, und neue
  Werte kamen nicht mehr an. Was die Integration in `.storage` sichert (Quarantäne, beim Beenden den Rest), prüft sie ab
  0.1.63 wirklich: Home Assistant meldet einen Schreibfehler dort nicht zurück. Geht es nicht, bleibt die Datei des betroffenen
  Pakets liegen, und es wird mit wachsendem Abstand (1 bis 15 min) wiederholt. Geht beim Beenden etwas verloren, steht es im Log.
- **HA angehalten oder Uhr verstellt** (ab 0.1.63): Steht der Rechner über fünf Minuten still (Sicherung einer VM, Ruhezustand)
  oder springt die Uhr vor, erscheint diese Zeit als Lücke. Wird die Uhr zurückgestellt, laufen alle Wartezeiten von da an weiter.
- **DB antwortet nicht mehr** (die Verbindung steht, aber es kommt nichts zurück): Jeder
  Aufruf am db-server endet spätestens nach 300 s (ab 0.1.48) und zählt dann wie ein Ausfall –
  Wartezeit, Versiegeln auf die Platte, neuer Versuch. Bis dahin stehen neue Werte nur im Arbeitsspeicher:
  Stürzt HA genau in diesen Minuten ab, fehlen sie. Beim gewöhnlichen Beenden werden sie gesichert.
- **Start ohne db-server**: Die Integration startet trotzdem, puffert und liefert nach. In dieser
  Zeit schreibt sie keine Fehler-Entitäten (sie weiß noch nicht, ob der Server sie behält). Ist ein
  Sensor noch ungültig, wenn der db-server wieder da ist, wird sein laufender Ausfall nachgetragen
  (ab 0.1.48, war er zwischendurch gesperrt, frühestens ab dem Ende der Sperre); Ausfälle, die in dieser
  Zeit begannen und endeten, fehlen.
- **Eine Entität, die der db-server nicht annimmt** (ab 0.1.57): Scheitert schon das Registrieren einer
  Entität an ihren Daten (nicht an der Verbindung), werden nur ihre Werte zurückgestellt – alle anderen
  laufen weiter. Vorher hielt eine einzige solche Entität die ganze Lieferung an („Register nicht
  erreichbar“, endlos wiederholt). Der Sensor „Schreibfehler“ nennt sie im Attribut `nicht_registrierbar`,
  die Zahl der wartenden Zeilen steht in `zurueckgestellt`, die Meldung des db-servers im Log. Alle
  10 Minuten wird es erneut versucht; gelingt es, werden die zurückgestellten Werte geliefert. Sie
  bleiben im Speicher (höchstens 100.000 Zeilen, Momentanwerte gehen zuerst) und in der Sicherung beim
  Beenden; was älter als 8 Tage wird, wird verworfen und gemeldet. Einen Attributsatz, den der db-server
  nicht annimmt, lässt die Integration weg und liefert den Wert ohne Attribute.
  Einheit, `state_class` und `device_class` übernimmt sie nur noch als Text: Zahlen werden zu Text,
  Null-Zeichen und halbe Unicode-Zeichen entfernt bzw. durch „?“ ersetzt, Listen gelten als nicht angegeben.
- **Datenfehler** (die DB lehnt den Inhalt ab): nach drei Versuchen kommt die
  Lieferung in die Quarantäne (übersteht Neustarts), alles Weitere läuft normal.
  Danach wird sie halbiert, bis nur die fehlerhaften Datensätze übrig sind; alles
  andere geht sofort in die DB (lehnt sie auch nach 32 Aufrufen alles ab, bleibt die
  Lieferung ganz; geht etwas durch, folgen bis zu 400 weitere, ab 0.1.65). Was dann noch
  zusammen liegen bleibt, zeigt `werte()` als Lücke. Fällt HA oder der db-server mittendrin
  aus, geht es danach von selbst weiter, ohne etwas doppelt zu schreiben (ab 0.1.65). Der
  Dienst halbiert genauso und meldet `zeilen_mit_datenfehler`.
  Nachliefern mit dem Dienst `lzs.quarantaene_wiederholen` (ab 0.1.13 nur für Administratoren). Nichts
  wird automatisch gelöscht.
- **Einheit geändert** (z. B. W → kW): wird einmal je HA-Start gemeldet (Log, Sensor „Schreibfehler“, Attribut
  `einheit_abweichend`, ab 0.1.67 höchstens 50 Namen, die Anzahl steht in `einheit_abweichend_anzahl`), die Werte werden unverändert gespeichert. Eine andere Schreibweise derselben Einheit (Mbps und
  Mbit/s, VAr und var, m3 und m³) gilt ab 0.1.62 nicht als Änderung.
- **Zu alte Daten** (älter als 8 Tage, z. B. nach langer Abschaltung): werden nicht
  automatisch gesendet, sondern landen ebenfalls in der Quarantäne. Der Dienst sendet
  sie nur mit `auch_alte: true`, und auch dann **nur ab der Rohdatengrenze**
  (Mitternacht UTC vor 10 Tagen). Für diese Tage sind die Rohdaten sicher noch
  vollständig. Ältere Lieferungen bleiben gesperrt in der Quarantäne (Ergebnis
  `gesperrt`, Grund im Log). Sonst würde ein Nachrechnen der Stufen aus den dann
  unvollständigen Rohdaten die Werte aller anderen Entitäten des Tages löschen
  (auf dem Server nachgewiesen). Ein sicherer Weg für solche
  Daten (z. B. ins Archiv) ist noch offen.

  Nach dem Nachliefern meldet sich der Aufräum-Job, wenn die Stufen den Zeitraum noch
  nicht enthalten. Nachrechnen nur, wenn die Meldung es ausdrücklich als sicher
  bezeichnet, und genau mit dem Befehl aus der Meldung (`stufe_60` und `stufe_tag`
  ziehen über ihre Fenster von 29 bzw. 60 Tagen von selbst nach).

- **Beenden bei nicht erreichbarer DB**: höchstens 15 s letzter Versuch, der Rest wird
  gesichert und beim nächsten Start nachgeliefert (Attribut `wiederhergestellt`).
  Die gesicherten Daten bleiben gespeichert, bis jede Lieferung bestätigt ist – auch
  ein Absturz direkt nach dem Start verliert nichts.
- **Eintrag löschen** (ab 0.1.67): Wartet nichts mehr, verschwinden alle Dateien des Eintrags aus `.storage`.
  Warten noch Werte, weil der db-server gerade weg ist, bleiben sie liegen, und Home Assistant zeigt eine
  Benachrichtigung mit der Anzahl. Ein neuer Eintrag mit derselben Datenbank (Host, Port, Name, Schema)
  übernimmt sie und liefert sie nach, jede Lieferung unter ihrer alten Nummer. Vorher blieben die Dateien
  immer liegen, und die Werte kamen nie an.
- **Nachliefern an der Rohdatengrenze** (ab 0.1.15): `quarantaene_wiederholen` teilt jede
  Lieferung je Datensatz. Nur was vor der Grenze liegt, bleibt gesperrt (als eigener
  Eintrag); jüngere Datensätze derselben Lieferung werden nachgeliefert.
- **Zu alte Zeilen** (älter als 8 Tage) werden ab 0.1.14 beim Bilden einer Lieferung
  abgetrennt und allein in die Quarantäne gelegt; frische Zeilen gehen normal raus.
- **Startbestand mit altem Zeitstempel**: Ist ein Wert seit über 7 Tagen unverändert und
  nicht in der DB (z. B. Integration bei laufendem HA neu geladen), wird er ab 0.1.14
  mit dem Zeitpunkt des Starts geschrieben (Zähler `startbestand_beobachtet`). Der Wert
  ist zu diesem Zeitpunkt nachweislich gültig.
- **Nachliefern aus der Quarantäne** prüft jeden Datensatz einzeln: Was schon in der
  DB steht, wird nicht doppelt geschrieben, fehlt nur ein Teil, wird nur dieser
  geliefert (Ergebnis `davon_teilweise`).
- **Startbestand**: Nach dem HA-Start werden Werte nachgetragen, die sich während
  der Pause geändert haben.

## Warteschlange auf der Platte und Offline-Start (ab 0.1.31 / 0.1.33)

- Ist der Server länger als 60 s nicht erreichbar, wird der Puffer etwa jede Minute als
  Paket mit fester UUID atomar unter `.storage/lzs_<entry_id>_warteschlange/` abgelegt.
  Kurze Aussetzer landen nie auf der Platte.
- Eine Datei wird erst gelöscht, wenn die DB das Paket bestätigt hat. Liegt sie nach einem
  Absturz noch da, erkennt die DB die UUID – es wird nichts doppelt geschrieben.
- Mit Rückstand gehen bis zu 25 Lieferungen bzw. 3 s je Takt hinaus, älteste zuerst.
- Grenze in MB (Konfigurieren › Allgemein, Standard 100 MB): zuerst Momentanwerte der
  ältesten Pakete auf einen Wert je Entität und Minute ausdünnen (der Attributsatz wandert
  mit), dann Momentanwerte ganz verwerfen. Zählerstände, Ausfall-Markierungen und
  Fehler-Entitäten werden nie verworfen. Was verworfen wurde, zeigt `werte()` später als
  Lücke, und je Entität bleibt der letzte Stand aus dieser Zeit erhalten (ab 0.1.61).
- Grob gerechnet reichen 100 MB für etwa 800.000 Werte, bei 20 Werten je Sekunde gut elf
  Stunden. Danach hält das Ausdünnen noch einige Stunden durch, je nachdem, wie viele
  Entitäten sich öfter als einmal je Minute ändern (Probe mit 1.500 Entitäten: ausgedünnt ab
  12 Stunden, erste Lücke nach rund 17). Solange der Server weg ist, stehen die Zeilen auch im
  Arbeitsspeicher von HA und brauchen dort etwa das Doppelte. Wer längere Ausfälle ohne Lücken
  überstehen will, stellt mehr MB ein und plant diesen Speicher ein.
- Startet HA, während der Server weg ist, lädt die Integration „offline“: Schema-Status
  `offline`, Werte werden gepuffert und versiegelt, die Verbindung wird mit wachsendem
  Abstand versucht. Erst wenn Verbindung und Schema-Prüfung passen, wird das Register
  geladen und geliefert. Ist der Server erreichbar, das Schema aber falsch, lädt die
  Integration wie bisher nicht (Reparatur-Meldung).

## Schema-Prüfung (ab 0.1.30)

Geprüft werden nicht nur die Nummer in `schema_version`, sondern auch die Tabellen,
Funktionen und Spalten, die zu diesem Stand gehören. Beim Start und danach alle 10 Minuten.
Passt etwas nicht, wird nicht geschrieben; die Werte bleiben im Puffer bzw. in der
Warteschlange, eine Reparatur-Meldung erscheint, und der Sensor „Schema-Status“ zeigt
den Grund. Passt es wieder, läuft die Lieferung von selbst weiter. Ein nicht erreichbarer
Server zählt nicht als Schemafehler.

## Ausfälle (Fehler-Entitäten, ab 0.1.24 / SQL 013)

Wird ein Sensor `unknown`/`unavailable`, schreibt die Integration (Option „Fehler-Entitäten
schreiben“) in `<entity_id>#f1g` einen Code: 1 unknown, 2 unavailable, 3 sonstiger
ungültiger Wert, 0 wieder gültig – nur beim Wechsel. Der Server behält diese Rohdaten
dauerhaft; `ausfaelle()` und `ausfall_rangliste()` werten sie aus. Sensoren, deren Lücken
keine Geräteausfälle sind (Funk-Sendeintervall, Abfrageintervalle), kommen in die
Ausnahmen-Liste (Konfigurieren › Ungültige Werte › „Ausfall-Liste: ausblenden“); für sie
werden keine Fehler-Entitäten geschrieben, ihre Messwerte aber schon.

## Altdaten

Altdaten (Übernahme aus `ltss_60`, CSV, EHW+) gehören **nur** in
`archiv_stunde`, nie in `messung`. Continuous Aggregates dürfen nicht über
Zeiträume neu berechnet werden, deren Quelldaten schon gelöscht sind, sonst
löschen sie ihre eigenen Werte. Abfragen nehmen das Archiv vor `start_neu()`, die
Stufen ab `start_neu()`.

Der **Import aus dem HA-Recorder** (ab 0.1.45 / SQL 016) hält sich an dieselbe Regel: Stunden vor
`start_neu()` gehen über `archiv_importieren()` ins Archiv (Vorhandenes bleibt unverändert, die
Tageswerte rechnet der Job `lzs_archiv_tag` nach und komprimiert danach das Archiv, ab 0.1.55b), die letzten 7 Tage als Rohdaten über das normale
Lieferprotokoll, der Bereich dazwischen bleibt gesperrt. Bedienung: siehe README.

## Falsche Uhr am db-server (ab 0.1.65)

Geht sie nach, etwa nach einem Stromausfall mit leerer Batterie, kommt trotzdem jeder Wert
richtig an. Waren es mehr als 30 Tage, zeigt `werte()` diese Zeit später aber als Lücke. Ging sie um Tage vor, sind die nächsten
Läufe der Jobs erst für das falsche Datum geplant: Bis dahin wird nichts mehr verdichtet und nichts aufgeräumt.

Gehen die Uhren des db-servers und von Home Assistant um mehr als fünf Minuten auseinander, steht das im Log und als
`uhr_abweichung_s` am Sensor „DB-Jobs mit Fehler“. Stehen Jobs still, zeigt er „steht bis …“. Sobald die Uhr wieder stimmt,
`861_uhr_absichern.sql` ausführen: Es weckt die Jobs, und die Mittelwerte rechnen sich aus den Rohdaten neu. Einmal vorher
eingespielt, verhindert es auch die falsche Lücke und dass in so einer Nacht Rohdaten zu früh gelöscht werden.

## TimescaleDB oder PostgreSQL aktualisieren

Home Assistant kann dabei weiterlaufen: lzs puffert und liefert nach. Geprüft am 25.12.2026 mit laufendem HA: TimescaleDB 2.32.1 → 2.32.3
und PostgreSQL 17.12 → 18.7 (`pg_upgrade`), kein Wert fehlt, und alle Abfragen liefern dasselbe wie vorher.

1. Sichern (`pg_dump`), dann die Pakete aktualisieren.
2. **Gleich danach**, je Datenbank mit TimescaleDB, als erster Befehl einer neuen Sitzung (`-X`):
   `sudo -u postgres psql -X -P pager=off -d homeassistant -c "ALTER EXTENSION timescaledb UPDATE"`.
   Die Pakete von Timescale lassen die alten Fassungen liegen, bis dahin läuft alles mit der bisherigen weiter. Ein anderes Paket
   kann sie mitnehmen: Dann scheitert ohne diesen Schritt jede neue Verbindung („could not access file … timescaledb-2.32.1“), auch
   die von Grafana und der Sicherung. lzs hält so lange alles auf der HA-Platte fest.
3. PostgreSQL neu starten.

Für den Sprung auf eine neue Hauptversion von PostgreSQL brauchen beide dieselbe Fassung von TimescaleDB, und
`shared_preload_libraries = 'timescaledb'` muss schon vor `pg_upgrade` in der neuen Konfiguration stehen. Danach
`vacuumdb --all --analyze-in-stages`.

## Datenbank aus einer Sicherung zurückspielen

Ab 0.1.65 kann Home Assistant dabei weiterlaufen. lzs wartet, bis alles eingespielt ist, erkennt die ältere Datenbank, lädt die
Entitäten neu und liefert nach, was seit dem Ausfall anfiel. Was zwischen der Sicherung und dem Ausfall ankam, ist verloren und
bleibt als Lücke sichtbar. **Bis 0.1.64 die Integration vorher deaktivieren** und erst danach wieder aktivieren: Entitäten, die
jünger sind als die Sicherung, landeten sonst unter dem Namen anderer.

Beispiel für die Datenbank `lzs`. Die bisherige bleibt als `lzs_alt` liegen; ist sie schon weg, genügt `CREATE DATABASE lzs`:

```
sudo -u postgres psql -X -P pager=off -d postgres -c "ALTER DATABASE lzs ALLOW_CONNECTIONS false" -c "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'lzs'"
for i in 1 2 3 4 5 6 7 8 9; do sudo -u postgres psql -X -P pager=off -d postgres -c "ALTER DATABASE lzs RENAME TO lzs_alt" && break; done
sudo -u postgres psql -X -P pager=off -d postgres -c "CREATE DATABASE lzs"
sudo -u postgres psql -X -P pager=off -d lzs -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
sudo -u postgres pg_restore -d lzs /pfad/zur/sicherung.dump
sudo -u postgres psql -X -P pager=off -d lzs -c "SELECT timescaledb_post_restore()"
```

Meldet das Umbenennen „is being accessed by other users“, ist das normal: TimescaleDB startet dabei jedes Mal seinen eigenen
Hintergrunddienst neu, und der kommt sich manchmal selbst in die Quere. Der Befehl versucht es deshalb bis zu neunmal. Geht es gar
nicht weiter, macht `ALTER DATABASE lzs ALLOW_CONNECTIONS true` den ersten Schritt rückgängig, gelöscht ist bis dahin nichts.

`pg_restore` ohne `-j`: Parallel eingespielt fehlen TimescaleDB manchmal Angaben zu den Tagesblöcken. Der letzte Befehl ist wichtig,
ohne ihn wartet lzs weiter. Auf einem neuen Rechner müssen vorher die Rollen da sein (`pg_dumpall --globals-only`), eine Sicherung
mit `pg_dump` enthält sie nicht. War die Sicherung älter als das letzte SQL-Skript, dieses danach noch einmal einspielen.

## Rohdaten behalten (ab 0.1.19 / SQL 010)

Normalerweise löscht der Server Rohdaten nach 10 Tagen; danach gelten die Stufen. Für
einzelne Entitäten mit Belegwert (z. B. Zählerablesungen) lassen sie sich dauerhaft
behalten:

    SELECT setze_roh_behalten(ARRAY['sensor.gaszahler_original'], true);

Wirkt für alles, was beim Markieren noch roh vorliegt, und alles danach. Der Aufräumjob
kopiert vor dem Löschen; ein Fehler dabei verhindert das Löschen. Grenze 500 MB
(`roh_behalten_limit_mb`), Warnung ab 80 % (`roh_behalten_stand`), darüber werden die
ältesten Tage gekürzt und protokolliert (`roh_behalten_protokoll`). Zurücksetzen
(`false`) behält das schon Kopierte. Prüfung: `995_pruefung_roh_behalten.sql`.
