# Changelog

Neueste Version oben. „SQL nnn“ = neues Skript für den Server (erst Integration, dann SQL).

## 0.1.67 – 2026-12-28 (nur Integration, kein neues SQL)

Neue Testfälle aus der Sammlung aller Projekte ergaben fünf Fehler. Alle sind behoben, jeder mit Test und Gegenprobe gegen 0.1.66.
Beim normalen Aufzeichnen ging durch keinen davon etwas verloren.

- **Einstellung gespeichert, während lzs lädt** (Neustart, Neuladen, ein db-server, der nicht antwortet): Sie stand im Dialog, galt aber nicht.
  Ein ausgeschlossener Sensor wurde bis zur nächsten Änderung weiter gespeichert. Jetzt gilt sie, sobald lzs geladen ist. Dasselbe gilt für
  eine geänderte Verbindung.
- **Eintrag gelöscht:** Seine Dateien blieben in `.storage` liegen. Wartende Werte waren ohne Hinweis verloren, auch wenn man den Eintrag neu
  anlegte. Jetzt räumt lzs auf, wenn nichts mehr wartet. Sonst bleiben die Werte liegen, Home Assistant sagt Bescheid, und ein neuer Eintrag
  mit derselben Datenbank liefert sie nach.
- **Reparatur-Meldung zum Schema** blieb nach dem Löschen des Eintrags bis zum nächsten Neustart stehen.
- **Sensor „Schreibfehler“:** `einheit_abweichend` und `nicht_registrierbar` nennen höchstens 50 Namen, dazu die Anzahl (`…_anzahl`). Ab gut 340 Namen
  wurden die Attribute zu groß, und Home Assistant zeichnete sie nicht mehr auf. Im Log steht weiterhin jede Entität.
- **Zwei Änderungen zugleich:** Antwortete die Datenbank langsam, während die allererste Fehler-Ausnahme gesetzt wurde, ging ein in diesem Moment
  gespeichertes Profil verloren.

Tests: `tests/test_sammlung_0167.py`, `tests/test_hinterlassen_0167.py`.

## 0.1.66 – 2026-12-28 (Integration und Board-Karte, kein neues SQL)

Unabhängige Nachprüfung von 0.1.65 mit sieben Befunden. Alle trafen zu und sind behoben, dazu vier verwandte Fälle, die beim Nachstellen
und in den Zufallstests auffielen. Jeder mit Test und Gegenprobe gegen 0.1.65. Einstellungen, Sicherungen und Pakete auf der Platte
bleiben, wie sie sind.

**Doppelte Werte nach einem Fehler der HA-Platte (W01, W02)**

- **Der db-server ist weg, und die Platte von Home Assistant meldet einen Fehler, als ein Paket gerade fertig geschrieben ist:** lzs hielt es
  für nicht geschrieben und legte dieselben Werte eine Minute später noch einmal ab, unter einer anderen Nummer. Nach dem Ausfall
  standen sie doppelt in der Datenbank. Jetzt gilt: Sobald es die Datei geben kann, behält das Paket seine Nummer, gleich was danach
  scheitert. Zurück in den Puffer kommen Werte nur, wenn es die Datei sicher nicht gibt.
- **Ließ sich der Ordner nicht festschreiben,** verschwand auch ein echter Fehler der Platte. Das Paket galt als sicher, nach einem Stromausfall
  hätte es gefehlt. Jetzt steht er im Log und am Sensor „Werte in Warteschlange“ (`nicht_festgeschrieben`, `platte_fehler`), und lzs
  versucht es noch bis zu fünfmal, mit derselben Nummer und wachsendem Abstand, danach mit jedem neuen Paket. Netzlaufwerke, die das gar nicht
  können, laufen weiter wie bisher, ohne Meldung.
- **Home Assistant startet ohne db-server, und die Platte ist gerade voll:** Die beim Beenden geretteten Werte gingen eine Minute später zusammen
  mit neuen in ein Paket mit neuer Nummer. Brach HA danach ab, kamen sie ein zweites Mal aus der Sicherung. Jetzt bleiben sie für
  sich, mit ihrer festen Nummer.
- **Home Assistant wird beendet, während ein Paket geschrieben wird:** Seine Werte konnten verloren gehen. Jetzt sieht lzs beim Beenden nach, ob
  die Datei da ist, und nimmt das Paket sonst in die Sicherung.
- **Die Warteschlange war voll, HA startete neu, und sie wurde wieder voll:** Beim Ausdünnen soll je Sensor und Minute der letzte Wert bleiben.
  Es konnte aber ein älterer stehen bleiben, die neueren derselben Minute fielen weg, und diese Zeit galt nicht als Lücke. Jetzt entscheidet
  die Zeit des Werts und nicht seine Stelle im Paket.
- **Ließ sich beim Start nur die Größe einer Paketdatei nicht abfragen,** galt sie als unlesbar und blieb liegen. Jetzt wird geliefert, was sich lesen lässt.

**Profile (P01, P02)**

- **`profil_setzen` rundete stillschweigend:** Aus einer Mindestdauer von 0.9 wurde 0, und das heißt: Dieses Profil lässt gar keinen Fehler
  durch. Aus `true` wurde 1, aus Prio 10.9 die 10. Jetzt wird abgelehnt, was keine ganze Zahl ist, mit Angabe des Werts, und die
  Einstellungen bleiben unverändert. 10, 10.0 und der Text „10“ gehen weiter. Eine leere Mindestdauer heißt jetzt „nicht angegeben“
  (vorher 0). Dieselbe Regel gilt für schon gespeicherte Profile.
- **Ein unbrauchbares Profil im Bestand** (nur nach einer Änderung an den Speicherdateien von Hand) verhinderte jede Änderung an den anderen. Jetzt
  steht es auf der Karte als ungültig da, mit dem Grund, und einmal im Log. Es lässt sich dort richtigstellen oder löschen, und die
  übrigen Profile lassen sich weiter ändern. Kein Eintrag geht dabei verloren.

Die Karte „Profile“ schickte schon immer ganze Zahlen. Wer Profile mit einem eigenen Skript angelegt hat, sieht einmal nach, ob dort eine
Mindestdauer von 0 steht, die nicht gewollt war.

**Karte „Ausfälle“ (B01, B02)**

- **„Keine Ausfälle in den letzten 30 Tagen“** stand auch neben „3 Ausfälle“, wenn die Rangliste fehlte oder kaputt war. Jetzt steht dort, was
  fehlt. Fehlende Zahlen zeigen „–“ statt 0, und ein kaputter Eintrag hält die anderen nicht mehr auf.
- **Umbenannte Sensoren** erscheinen gleich unter ihrem neuen Namen, auch in der Karte „Index-Gedächtnis“.
- Die Karten stecken in [Energie-Atlas](https://github.com/lop888/energie-atlas), dort ab 1.5.1.

**Unterlagen und Tests (D01)**

- Ein Test prüft jetzt, ob es die Dateien gibt, die in den Anleitungen stehen.
- Die Zusatztests der Nachprüfung sind übernommen (`tests/test_review_lzs_0165.py`). Neu dazu: jeder einzelne Schritt
  beim Schreiben eines Pakets scheitert (`tests/test_paket_identitaet_0166.py`), Fehler der Platte und gleich danach Stromausfall
  (`tests/test_stromausfall_0165.py`), dasselbe gegen eine echte TimescaleDB und auf einer echten ext4-Platte
  (`tests_extern/e2e/test_e2e_paket_identitaet.py`).
- Die Testreihe läuft wieder ohne Zutun mit dem HA-Testpaket ab 2026.11 (neuer Name) und mit dem alten.

## 0.1.65 – 2026-12-26 (Integration; SQL 861 und 862 freiwillig)

Neue Prüfverfahren, nur gegen eigene Wegwerf-Datenbanken: echter Stromausfall (`tests/test_stromausfall_0165.py`), falsche Uhr am
db-server (`tests_extern/uhr`), Update von TimescaleDB und PostgreSQL bei laufendem HA, alle 132.540 kurzen Abläufe statt zufälliger
(`tests/test_kurze_folgen_0165.py`), derselbe Ablauf zu anderer Uhrzeit (`tests/test_andere_uhrzeit_0165.py`), ein kleiner Fehler in
jeder Zeile, auch im SQL (`tests_extern/mutation`), Tempo in echter Größe (`tests_extern/tempo`), Umstieg an jeder Stelle abgebrochen
(`tests_extern/umstieg`), Datenbank aus einer Sicherung zurückgespielt und volle Platte am db-server (`tests_extern/e2e`). Jeder Befund mit
Test und Gegenprobe.

**Gerade Linie statt Lücke**

- **HA stürzte ab oder der Strom fiel aus, und HA blieb länger als fünf Minuten weg:** Im feinen Verlauf (bis zwei Tage) ging von jedem Sensor,
  der sich in der letzten Minute davor noch gemeldet hatte, eine gerade Linie über die ganze Zeit ohne HA. Die Lücke begann beim letzten
  Lebenszeichen, und das ist bis zu einer Minute alt; die Werte danach lagen hinter ihrem Beginn. Jetzt fragt lzs beim Start, bis wann der
  abgebrochene Lauf noch geliefert hat, und die Lücke beginnt genau dort.
- Dasselbe, nur seltener: HA beendet, kurz nachdem der db-server weg war (beide fahren herunter); HA angehalten (Sicherung der virtuellen
  Maschine), für Sensoren, die sich in den Sekunden davor meldeten; Absturz nach einem Stillstand, während der db-server weg war.
- **Absturz, während der Rückstand eines Ausfalls ankommt:** Die Zeit der schon gelieferten Werte stand danach als Lücke da.

Für die Zeit vor dem Update bleibt es, wie es ist: Lücken von früheren Abstürzen beginnen weiter bis zu einer Minute zu früh.

**Schneller lesen (SQL 862)**

Gemessen an nachgebauten Datenbanken in echter Größe (2.250 Entitäten, 17,5 Mio. Rohzeilen) und mit fünf Jahren Bestand. Was die Abfragen
liefern, bleibt gleich: Das Skript vergleicht alt und neu an den eigenen Daten und bricht ab, wenn sich etwas unterscheidet.

- **`ltss_kompat` über mehr als zehn Tage** las die Werte aller Entitäten, auch wenn nur eine gefragt war: 30 Tage 1 s, bei fünf Jahren
  Bestand ein Jahr 39 s und 12 GB Zwischendateien. Jetzt unter 0,1 s.
- **`werte()`** (Verläufe auf den Boards) ist drei- bis neunmal so schnell, ein Board mit zwölf Verläufen über sieben Tage braucht 0,17 statt
  1,1 s. Und sie wird nicht mehr mit jedem Jahr langsamer.
- **Festgehaltene Lücken, die keine waren** (ein Lebenszeichen kam erst nach dem nächtlichen Lauf an, die Uhr von Home Assistant ging vor),
  blieben für immer stehen. Der nächtliche Job berichtigt sie jetzt.

**Datenbank aus einer Sicherung zurückgespielt, während Home Assistant läuft**

- lzs merkte davon nichts und benutzte die alten Nummern weiter. Entitäten, die jünger sind als die Sicherung, gibt es dort nicht mehr:
  Ihre Werte landeten zuerst in der Quarantäne und, sobald die nächste neue Entität ihre Nummer bekam, unter deren Namen. Ebenso
  bei Attributen. Jetzt prüft lzs bei jeder Lieferung, ob die Datenbank die vorige noch kennt, und lädt sonst alles neu. Auch der heutige Stand
  ruhiger Sensoren, laufende Ausfälle, die Ausnahmen und die Sperre der Notfall-API werden abgeglichen. Nach einem HA-Neustart
  stimmte es schon immer.
- **Während des Einspielens** schrieb lzs in die halb fertige Datenbank. Jetzt wartet es bis `timescaledb_post_restore()`.
- **Eine Entität in der Datenbank gelöscht, während HA läuft:** Jeder weitere Wert von ihr ging in die Quarantäne. Jetzt legt lzs sie wieder
  an.
- Die Anleitung dazu steht in [docs/BETRIEB.md](docs/BETRIEB.md#datenbank-aus-einer-sicherung-zurückspielen).

**Falsche Uhr in Home Assistant**

- **Die Uhr ging beim Start vor und wurde dann berichtigt** (typisch: Die Rechneruhr läuft in Ortszeit): Bis die berichtigte Uhr die falsche
  Zeit wieder erreichte, sendete lzs kein Lebenszeichen. Alle Werte kamen an, die Zeit stand aber für immer als Lücke da. Jetzt zählt
  es ab der Berichtigung.
- **Die Uhr wurde berichtigt, während der db-server weg war, oder ging nach einem Neustart im Ausfall nach:** Die Zeit davor stand als Lücke
  da, obwohl alle Werte ankamen.

**Umstieg der stabilen Datenbank**

- **Skript 016 genau zwischen zwei Anweisungen abgebrochen** (Bruchteile einer Sekunde): Der Job für die Tageswerte des Archivs fehlte dann, und ein
  zweiter Aufruf holte ihn nicht nach. Jetzt entsteht er mit, und `umstieg_stabil.sh` prüft am Ende, ob alle Jobs da sind.

**Stromausfall**

- **HA-Rechner:** Was lzs für gesichert hielt, lag bis zu 30 Sekunden nur im Arbeitsspeicher. Bei einem Stromausfall während eines
  db-server-Ausfalls fehlte dadurch bis zu eine halbe Minute mehr als nötig, und auf manchen Dateisystemen wäre die Sicherung der
  Quarantäne leer gewesen. Jetzt wird beides sofort festgeschrieben.
- Geprüft mit 0.1.64 und 0.1.65 an echtem HA und echtem PostgreSQL: Es fehlt nur, was in den Sekunden vor dem Stromausfall im
  Arbeitsspeicher stand. Nichts ist doppelt oder falsch, und jede Lücke ist zu sehen.

**Unbrauchbare Zeilen**

- **HA oder der db-server fällt aus, während lzs eine Lieferung mit einer unbrauchbaren Zeile teilt:** Alle brauchbaren Zeilen daraus
  blieben in der Quarantäne, bis jemand den Dienst aufrief, und ihre Zeit galt als lückenlos. Jetzt geht es danach von selbst
  weiter; was schon ankam, wird Zeile für Zeile erkannt.
- **Mehrere unbrauchbare Zeilen in einer großen Lieferung:** Nach 32 Aufrufen blieb der ganze Rest liegen, auch Hunderte brauchbare.
  Jetzt werden sie einzeln gefunden, auch vom Dienst `quarantaene_wiederholen`. Was trotzdem zusammen liegen bleibt, zeigt
  `werte()` als Lücke.

**Doppelte Zeilen**

- **HA wird beendet, während noch eine Lieferung aus einem Ausfall aussteht,** und genau vor der letzten Sicherung ist die Platte voll oder HA
  bricht ab: Die Werte der letzten Sekunden kamen beim nächsten Start ein zweites Mal. Jetzt stehen sie mit ihrer festen Nummer auf der
  Platte, bevor sie hinausgehen (`tests/test_platte_jede_stelle_0163.py`, Beenden im Rückstand an jeder Stelle).

**Ausfall über acht Tage**

- Was älter ist als acht Tage, kommt nicht mehr von selbst in die Datenbank, sondern in die Quarantäne. Startete HA dabei neu, konnte dort bis zu eine
  Minute an Werten fehlen, auch Zählerstände. Jetzt kommen sie als eigener Eintrag dazu.

**Falsche Uhr am db-server**

- lzs vergleicht sie mit der von Home Assistant und meldet einen Unterschied ab fünf Minuten (Log, `uhr_abweichung_s` am Sensor
  „DB-Jobs mit Fehler“).
- Ging sie um Tage vor, standen danach alle Jobs bis zu diesem Datum still, ohne dass es jemand meldete. Jetzt zeigt der Sensor
  „steht bis …“.
- **SQL 861** (freiwillig, ohne neue Schema-Version) weckt die Jobs und verhindert, dass in so einer Zeit Rohdaten zu früh gelöscht
  werden oder eine Lücke entsteht, wo keine war. Der Umstieg der stabilen Fassung (`umstieg_stabil.sh`) spielt es mit ein.

**An der Grenze eines Zeitfensters**

- **Import:** Wechselte ein laufender Ausfall in einem Sperrfenster von „unbekannt“ zu „nicht verfügbar“, fehlte das danach. Der
  Betrieb schreibt es zum Fensterende, der Import jetzt auch.
- **lzs lädt neu, während ein Sperrfenster endet:** Der aktuelle Wert kam mit einem Zeitpunkt aus der Sperre in die Datenbank.

**Kleinigkeiten**

- **Kaputter Eintrag in der Liste der Profile** (nur nach einer Änderung an den Speicherdateien von Home Assistant von Hand): lzs startete
  damit gar nicht. Jetzt wird er übergangen wie jedes andere ungültige Profil.
- **Sensor „Letzte Index-Änderung“:** Begann HA, bevor der db-server da war, fehlten dort die Einträge aus dieser Zeit. Und die Zeit neuer
  Einträge stand ohne Zeitzone da, also scheinbar eine oder zwei Stunden zu früh.
- **Entität umbenannt, solange die Logbuch-Datenbank nicht erreichbar war:** Hatte sich gleichzeitig ihre Einheit geändert, fehlte das im
  Index-Logbuch.
- **HA-Neustart nach einem langen Ausfall des db-servers:** Die geladene Warteschlange brauchte bis zu 100 MB mehr Arbeitsspeicher als
  nötig (gemessen mit 828.000 Zeilen: 276 statt 170 MB).
- **Update der Datenbank:** Der geprüfte Weg steht jetzt in [docs/BETRIEB.md](docs/BETRIEB.md#timescaledb-oder-postgresql-aktualisieren).

## 0.1.64 – 2026-12-25 (nur Integration – kein neues SQL)

Anlass: Nach einem HA-Neustart standen gesperrte Entitäten als „läuft“ in der Ausfall-Liste. Dazu Zufallstests gegen ein eigenes
Modell (`tests/test_fehler_zufall_0164.py`, mit Labels und Beta-Betrieb `tests/test_label_zufall_0164.py`) und der Vergleich
„Import rechnet dasselbe aus wie der Betrieb“ (`tests/test_import_wie_betrieb_0164.py`). Jeder Befund mit Test und Gegenprobe.

**Gesperrte Ausfälle bleiben draußen**

- **HA fährt herunter:** Dabei trennen sich die Integrationen von ihren Geräten. Das zählte als Ausfall, bei jedem Neustart. Jetzt
  nicht mehr – ebenso im Import, für frühere Neustarts.
- **Sperre auf einen laufenden Ausfall:** Wer einen toten Sensor sperrte, sah ihn weiter als laufend. Jetzt endet der Ausfall
  sofort, bei Sperr-Profil und Ausnahme genauso wie bisher schon bei Ausschluss und „Nie senden“. Was bis 0.1.63 so stehen blieb,
  schließt der erste Start mit 0.1.64. Das gilt auch beim Ausschluss über ein Label und wenn die Ausfall-Erfassung ganz
  abgeschaltet wird.
- **Sperre von einem Profil in ein anderes verschoben:** Der Minutentakt trug den Ausfall dazwischen ein. Jetzt zählt ein laufender
  Ausfall erst, wenn seine Sperre fünf Minuten weg ist. Endet nur ein Zeitfenster, zählt er wie bisher ab dem Fensterende.
- **Mindestdauer:** Beim Beenden von HA wurde jeder Ausfall geschrieben, der seine Mindestdauer noch nicht erreicht hatte, auch
  einer von einer Sekunde. Besteht er nach dem Start noch, wird er dann erfasst.
- **Zeitfenster endet kurz nach dem HA-Start:** Was sich noch nicht gemeldet hatte, galt trotz Startsperre als Ausfall.
- **HA startet vor dem db-server, ein Gerät fehlt und ist gerade gesperrt** (Stromausfall in der Nacht): War die Sperre vorbei, bis der
  db-server kam, trug lzs den Ausfall ab dem HA-Start ein, also mitten in der Sperre. Jetzt zählt er frühestens ab ihrem Ende, auch
  wenn die Einstellungen inzwischen geändert wurden.
- **Beta auf „Nur Entitäten mit Test-Label“ umgestellt** (oder ein Test-Label entfernt): Laufende Ausfälle von Entitäten, die in
  „Immer senden“ oder einem Freigabe-Profil stehen, blieben offen, obwohl die Beta sie nicht mehr aufzeichnet. Auch Im- und Export
  „nach Regeln“ nahmen sie mit. Jetzt geht das Test-Label überall vor, wie schon immer beim Schreiben.

**Ausfall-Liste und Werte stimmen auch in Sonderfällen**

- **Wieder aufgenommene Entität** (Ausschluss, Sperre oder Ausnahme entfernt, Label vergeben): Bis zur nächsten Änderung galt der Wert
  von vor dem Ausschluss, bei einem Gaszähler womöglich stundenlang. Jetzt steht der aktuelle Wert binnen einer Minute da. Ein
  noch laufender Ausfall zählt nach fünf Minuten; bisher fehlte er bis zur nächsten Änderung oder bis zum HA-Neustart.
- **HA-Neustart mitten in einem Sperrfenster:** Was seinen Zustand schon vor lzs hatte und ihn nicht mehr änderte, fehlte auch
  nach dem Fensterende. War ein Sensor beim Start wieder da, blieb sein Ausfall bis zur nächsten Änderung offen.
- **Freigabe-Profil mit Zeitfenster** für eine sonst ausgeschlossene, gesperrte oder ausgenommene Entität: Zu Beginn des Fensters
  fehlte der aktuelle Wert bis zur nächsten Änderung, ein laufender Ausfall ganz. Jetzt steht beides zum Beginn da, wie im Import.
- **Entität gibt es in HA nicht mehr** (z. B. aus einer YAML-Datei gelöscht, während HA aus war): Ihr offener Ausfall lief für immer
  weiter. Jetzt endet er eine Stunde nach dem Start; `851_ausfall_schliessen.sql` braucht es dafür nicht mehr.
- **db-server über eine Woche weg:** Begann oder endete ein Ausfall in dem Teil, der danach nur in der Quarantäne liegt, blieb die
  Liste für immer falsch.
- **„Unbekannt“ und „nicht verfügbar“:** Fiel die Mindestdauer weg, während ein Ausfall auf sie wartete, kam er zweimal, mit
  vertauschten Codes. Wechselte der Code im Sperrfenster, fehlte der Wechsel. Der Import gab einem Ausfall mit Mindestdauer
  durchgehend den letzten Code.
- **Import:** Zwei HA-Neustarts kurz nacheinander ergaben einen Ausfall, den es nicht gab. Ebenso ein Zeitfenster, das endete,
  während HA neu startete. Begann eines dabei, fehlte ein Ausfall, der nach dem Fenster noch lief.
- **Lücken-Modus „null“:** War ein Sensor am Ende eines Zeitfensters noch weg, stand dort der Ausfall, bei den Werten aber keine
  Markierung.
- **Zeitfenster am Tag der Umstellung auf Sommerzeit:** Ein Fenster, das zwischen 2 und 3 Uhr beginnt und weniger als eine Stunde
  später endet, war danach einen ganzen Tag lang aktiv (nächstes Mal am 28.03.2027). Andere, die in dieser Stunde beginnen oder
  enden, und Sonnenzeiten mit großem Versatz lagen an dem Tag bis zu eine Stunde daneben.
- **HA startet vor dem db-server:** Wurde eine beim Start ausgeschlossene Entität wieder aufgenommen, bevor er da war, kam ihr Wert
  aus der Zeit davor mit.
- **Attribute bei vollem Puffer:** Eine Zeile konnte einen veralteten Attributsatz bekommen, wenn der neuere schon in der
  Warteschlange lag.

**Sonstiges**

- Zeitfenster mit Uhrzeiten kosten je Wert etwa halb so viel Rechenzeit. Ändert sich etwas an einem Gerät, beurteilt lzs nur noch
  dessen Entitäten neu statt alle.
- Logbuch: Sprang die Uhr vor (Rechner angehalten, Zeitabgleich nach dem Start), während es sich verband, begann ein zweiter Versuch,
  und eine Verbindung blieb bis zu fünf Minuten ungenutzt offen.
- Ein Leerzeichen vor dem Punkt am Ende des Servernamens („db-server .“) blieb stehen, und die Verbindung scheiterte.
- Im- und Export sind jetzt auch mit MariaDB und PostgreSQL als Datenbank des HA-Recorders geprüft.

## 0.1.63 – 2026-12-25 (nur Integration – kein neues SQL)

Befunde aus einer Nacht mit neuen Prüfverfahren: jede Handlung an Platte und Datenbank einmal scheitern lassen oder HA genau dort
abstürzen lassen, alle Störungen zugleich in zufälliger Reihenfolge, verdorbene Speicherdateien, ein db-server, der nur noch
schweigt, Wochen im Zeitraffer, Zufallseingaben in alle Aktionen und Dialoge. Fast alles steckte schon in 0.1.22 bis 0.1.61.
Jeder Befund mit Test und Gegenprobe (`tests/test_*_0163.py`, `tests_extern/e2e/test_e2e_jede_stelle.py`,
`…_start_stoerung.py`, `…_neustart_im_ausfall.py`, `…_logbuch_zufall.py`).

**Werte und Lücken**

- **Neustart während eines Ausfalls.** Startete HA neu, während der db-server weg war, zeigte `werte()` die ganze Zeit vom Beginn
  des Ausfalls bis zum Neustart als Lücke, obwohl später jeder Wert ankam. Jetzt merkt sich die Integration beim Beenden, bis wann
  sie lief; nach einem Absturz belegen es die Pakete auf der Platte. War HA wirklich aus, bleibt genau das eine Lücke.
- **Angehaltener Rechner** (Sicherung einer VM, Ruhezustand, vorgestellte Uhr): Die Zeit galt als „lückenlos da“, `werte()` zeigte
  eine gerade Linie. Jetzt erscheint sie als Lücke.
- **Uhr zurückgestellt:** lzs wartete mit allem, bis die alte Uhrzeit wieder erreicht war. Jetzt wandern die Termine mit.
- **Start ohne db-server:** Der erste Wert einer Entität nach dem HA-Start fehlte.
- **Volle Warteschlange:** Die Lücke beginnt jetzt am Anfang der betroffenen Minute statt an deren letztem Wert.
- **Quarantäne:** Bleibt eine Lieferung ganz darin (z. B. bei voller Platte), erscheint ihre Zeit als Lücke statt als „lückenlos da“.
- **Text wie „2026_12“** stand als Zahl 202612 in der Datenbank, weil Python Unterstriche in Zahlen erlaubt. Jetzt bleibt er Text
  (ebenso in `800_uebernahme_ltss.sql`, falls jemand die LTSS-Übernahme noch vor sich hat).
- **Ein nicht umwandelbares Attribut** kostete den ganzen Wert. Jetzt fehlt nur dieses Attribut.

**Volle oder nur noch lesbare Platte**

- **Gescheiterte Sicherungen fielen nie auf.** Home Assistant fängt einen Schreibfehler in `.storage` selbst ab und schreibt ihn nur
  ins Log. Für lzs galt deshalb jede Sicherung als gelungen: Es löschte danach Paketdateien, deren unbrauchbarer oder zu alter Teil
  nur noch im Speicher stand, und meldete beim Beenden „gesichert für den nächsten Start“, obwohl die Zeilen verloren waren.
  Jetzt erkennt lzs den Fehler (`ablage.py`), behält die Dateien, bis es geklappt hat, und wiederholt es mit wachsendem Abstand.
- **Verdorbene Speicherdatei** (von Hand geändert, zwei Stände gemischt): Die Integration startete nicht mehr. Jetzt wird jeder Teil
  einzeln geprüft; Unlesbares liegt danach in `.storage/lzs_<id>_unlesbar`, der Rest gilt. Ebenso bei den Plänen von Im- und Export.
- **Eine unbrauchbare Lieferung** hielt alle anderen auf, wenn sie schon vor dem Senden scheiterte.
- **Absturz beim stückweisen Senden.** Eine Lieferung mit einem unbrauchbaren Wert geht in immer kleineren Teilen raus. Stürzte HA
  mittendrin ab, konnten schon angekommene Teile nach dem Start ein zweites Mal in der Datenbank stehen. Jetzt haben die Teile feste
  Kennungen, und der db-server erkennt sie wieder.

**Starten und Beenden**

- **db-server schweigt genau beim Beenden von HA** (z. B. startet der gemeinsame Host neu): HA wartete über eine Minute und brach dann
  ab, bevor lzs sichern konnte; in der Nachstellung gingen 53 von 1.648 Werten verloren. Jetzt ist lzs nach spätestens einer halben
  Minute fertig, und nichts fehlt.
- **db-server bleibt beim Start stehen:** Das Einrichten dauerte bis zu drei Minuten, jetzt höchstens 31 Sekunden, dann geht es ohne
  Verbindung weiter. Bricht HA das Einrichten ab, bleiben keine Verbindungen und kein zweiter Schreiber mehr zurück.

**Logbuch**

- „Entfernt“ fehlte, wenn der Stand noch nicht geladen war. Meldete sich ein Sensor zuerst als `unavailable` mit neuer Einheit, blieb
  die Änderung bis zum nächsten HA-Start unbemerkt.
- Nach einem Verbindungsabriss an einer bestimmten Stelle war der Schutz vor doppelten Einträgen aus, bis HA neu startete.
- Verbindet sich nach einem Ausfall nach einer statt nach zehn Minuten wieder.

**Sonstiges**

- `profil_setzen` mit falsch geformten Zielen gibt eine verständliche Absage statt eines internen Fehlers.
- `server/umstieg_stabil.sh` meldete etwa jedes 300. Mal fälschlich „NICHT IN ORDNUNG“, obwohl alles stimmte.
- Rund ein Drittel weniger Rechenzeit je Zustandsänderung.

## 0.1.62 – 2026-12-24 (nur Integration – kein neues SQL)

**Neu: Export in die HA-Langzeitstatistik.** Der Rückweg zum Import: Stundenwerte aus lzs kommen in die Langzeitstatistik von
Home Assistant, z. B. wenn die HA-Datenbank verloren ging oder Lücken hat. Anleitung: `docs/EXPORT.md`.

- **Aktionen** `export_vorschau`, `export_starten`, `export_abbrechen`, dazu der Sensor „Export“. Er läuft nur, wenn ihn jemand
  startet, und schreibt über den offiziellen Weg des Recorders. In der Vorgabe ergänzt er nur fehlende Stunden; Ersetzen geht mit
  `modus: ueberschreiben`, dann mit Sicherung der alten Werte.
- **Zähler:** Die fortlaufende Summe schließt an vorhandene Zeilen an, damit das Energie-Dashboard keinen falschen Verbrauch zeigt.
- **HA kennt die Entität nicht** (frisch aufgesetzt): Die Art kommt aus dem lzs-Logbuch, wenn es eingeschaltet ist.
- Braucht auf dem db-server mindestens SQL 014.

**Neu: Eine einzelne Entität im- und exportieren, auch unter anderem Namen.** In beide Richtungen mit denselben Feldern.

- `quelle_entitaet` nennt sie, dazu der übliche Zeitraum. Ohne weitere Angabe 1:1.
- Mit `ziel_entitaet` kommen die Werte der einen Entität in eine andere, z. B. nach einem Gerätetausch oder wenn eine neu
  eingerichtete Integration andere Namen vergibt. Geschrieben wird nur, wo das Ziel keinen eigenen Wert hat. Einheit und Art müssen
  passen.
- **Zähler:** Passt der Übergang nicht zum üblichen Verbrauch, wird nichts geschrieben, bis `uebergang` sagt, ob es derselbe
  Zähler ist (`fortlaufend`) oder ein anderer (`neuer_zaehler`).
- Geht ein Start nicht, steht der Grund gleich in der Antwort, bei Tippfehlern mit ähnlichen Namen.

**Behoben**

- **Import: Ein Datum, das der gewählte Zeitraum nicht beachtet, wird abgelehnt.** In der Oberfläche von HA 2026.12 ist „Zeitraum:
  alles“ schon angehakt. Wer nur „Von“ ausfüllte, dessen Datum galt nicht, und ohne Hinweis lief der ganze Bestand. Die Meldung
  nennt jetzt den Zeitraum, der passt.
- **Andere Schreibweise ist keine andere Einheit.** Nach einem Update meldet eine Integration „Mbit/s“ statt „Mbps“ oder „var“
  statt „VAr“. lzs meldete das bei jedem HA-Start für jeden Sensor als geänderte Einheit. Jetzt gelten solche Schreibweisen als gleich
  (auch m3 und m³, die beiden Mikrozeichen, l und L). Ein echter Wechsel wie W → kW wird weiter gemeldet, umgerechnet wird nie.
- **Log:** Statt `<UnitOfDataRate.MEGABITS_PER_SECOND: 'Mbit/s'>` steht dort „Mbit/s“.
- **„Neu konfigurieren“** lädt den Eintrag jetzt so neu, wie Home Assistant es verlangt. Bisher stand danach im Log „Detected that
  custom integration 'lzs' has an update listener and should use it for scheduling a reload. Please create a bug report“.

**Umstieg der stabilen Fassung von 0.1.22:** `server/umstieg_stabil.sh` sichert die Datenbank `lzs`, spielt SQL 013 bis 018 samt
Zusatz-Skripten ein und prüft das Ergebnis. Aufruf und Ablauf stehen am Anfang des Skripts.

Tests: `tests/test_ausgeben_*.py`, `tests/test_paar_*.py`, `tests/test_einheiten_0162.py`,
`tests/test_neu_konfigurieren_0162.py`; Störungen mitten im Lauf in
`tests/test_paar_stoerung_pg.py`, viele Werte in `tests/test_paar_tempo_pg.py`.

## 0.1.61 – 2026-12-23 (nur Integration – kein neues SQL; Notfall-API-Dienst wahlweise neu kopieren)

Befunde aus einer gründlichen Prüfung von 0.1.60: gesamter Code gelesen, Dauerlast, Abstürze, volle Platte, alle
Dialoge im Browser. Jeder Befund mit Test und Gegenprobe (`tests/test_ausfall_lang_0161.py`,
`tests/test_pruefung_0161.py`, `tests_extern/e2e/test_e2e_lange_ausfaelle.py`). Alle Fehler steckten schon in 0.1.59.

**Lange Ausfälle des db-servers**

- **Verworfene Werte erscheinen als Lücke.** War die Warteschlange (oder ohne Platte der Puffer) voll, wurden die ältesten
  Momentanwerte verworfen – danach meldete das Lebenszeichen die ganze Ausfallzeit trotzdem als „lückenlos da“. `werte()`
  zeigte dort eine gerade Linie mit dem Wert von davor (`unveraendert`). Jetzt lässt das Lebenszeichen genau die Zeit aus,
  aus der etwas verworfen wurde. Dasselbe gilt für Werte, die als zu alt (über 8 Tage) in der Quarantäne liegen.
- **Der letzte Stand geht nicht mehr verloren.** Änderte sich ein Sensor nur in der verworfenen Zeit, galt danach sein alter
  Wert weiter, bis er sich wieder änderte – bei einem Sollwert oder Schalter womöglich tagelang. Jetzt bleibt je Entität
  die letzte verworfene Zeile übrig und wird nachgeliefert.
- **Nach dem Ausfall geht es spätestens nach einer Minute weiter.** Die Wartezeit bis zum nächsten Versuch wuchs auf bis zu
  5 Minuten, auch wenn der db-server nur nicht erreichbar war. Jetzt höchstens 60 s; bei anderen Fehlern wie bisher.
- **Volle Warteschlange belastet HA nicht mehr.** Jede Minute ging jede Zeile aller Pakete durch die Hauptschleife (bei
  100 MB rund 800.000, zusammen bis über eine Sekunde). Schon gekürzte Pakete werden jetzt übersprungen.
- **Log:** „Momentanwerte verworfen“ kommt höchstens alle 15 Minuten statt jede Minute. Nach dem Ausfall steht einmal da,
  für welche Zeit Werte fehlen.

**Platte und unerwartete Fehler**

- **Paketdatei nicht löschbar:** Ließ sich die Datei eines gelieferten Pakets nicht löschen (Platte nur noch lesbar, Rechte),
  ging dasselbe Paket in jedem Takt wieder raus, und neue Werte kamen nicht mehr in die Datenbank. Genauso, wenn eine noch
  ausstehende Sicherung an der vollen Platte scheiterte. Jetzt gilt ein geliefertes Paket als erledigt; die Datei wird
  jede Minute erneut zu löschen versucht.
- **Unerwartete Ausnahme beim Liefern:** Sie brach den Takt alle 5 s ab – ohne Wartezeit, ohne den Sensor „Schreibfehler“ und
  ohne die Werte auf die Platte zu legen. Jetzt zählt sie wie jeder andere Fehler.
- **Neu laden bei voller Platte:** Scheiterte das Sichern, galt das Entladen als gescheitert, und HA lud den Eintrag bis zu
  seinem Neustart nicht wieder. So lange wurde nichts aufgezeichnet. Jetzt steht im Log, wie viele Zeilen verloren gehen, und
  es geht weiter.
- **Absturz von HA während eines Ausfalls:** Kam der db-server zwischendurch kurz wieder, lagen Werte bis zu zwei Minuten nur
  im Speicher statt einer. Jetzt zählt ihr Alter, nicht der Beginn des letzten Ausfalls.

**Verbindung**

- **Bestätigt heißt gesichert:** Ist am db-server `synchronous_commit` ausgeschaltet, meldete er eine Lieferung als fertig, bevor
  sie auf seiner Platte stand. Stürzte er in dieser halben Sekunde ab, fehlte sie, und in HA war sie schon gelöscht. lzs
  schaltet es jetzt für die eigenen Verbindungen ein (je Lieferung ein Schreibvorgang, das fällt nicht ins Gewicht).
- **asyncpg 0.32** (kommt mit einem HA-Update von selbst) hält eine Verbindung dauernd offen. Bei einem Ausfall versuchte es
  das neben lzs her alle paar Sekunden und schrieb jedes Mal eine Warnung samt Traceback ins Log. Abgestellt.
- **Art (Endwert/Mittel) während eines Ausfalls geändert:** Die Datenbank erfuhr es erst nach dem nächsten HA-Neustart.
  Jetzt wird es nachgeholt.

**Oberfläche**

- **„Fehler-Entitäten schreiben“** zeigte in allen Sprachen „Translation error: UNCLOSED_TAG“ statt der Erklärung.
- **Vorschau** rechnet jetzt mit „Immer senden“, „Nie senden“ und Profilen, vorher nur mit den Filterregeln.
- **„Neu konfigurieren“** behält nach einem Fehler die Eingaben (vorher standen wieder die alten Werte da).
- **„Gespeicherte Entitäten“** zählt alle 5 Minuten neu. Vorher fehlten Entitäten ohne Registry-Eintrag, die nach lzs
  gestartet waren, bis sich irgendwo eine Entität änderte.
- **Warteschlange:** Unter dem Feld steht jetzt, wie weit die MB reichen und was sie an Arbeitsspeicher kosten.
- **Übersicht der Profile** (alle 5 Minuten in der Hauptschleife): gleiches Ergebnis in rund einem Siebtel der Zeit.
- `manifest.json`: `after_dependencies: recorder` (der Import liest aus dem Recorder).

**Notfall-API (server/notfall_api, wahlweise neu kopieren)**

- Mehr als fünf Abrufe gleichzeitig warten kurz, statt „Datenbank nicht erreichbar“ zu melden.
- Unsinnige Angaben (zu viele Felder, Jahr 1) bekommen eine klare Antwort statt einer abgerissenen Verbindung.

## 0.1.60 – 2026-12-23 (nur Integration – kein neues SQL)

Kein neues Verhalten, nur Ordnung im Code.

- **`schreiber.py` nach Themen aufgeteilt.** In der einen Datei steckte alles vom Ereignis bis zur Quarantäne, rund
  2.700 Zeilen. Jetzt sind es zwölf Dateien (`schreiber.py` und `schreiber_*.py`), die größte hat rund 540 Zeilen.
  Eine Übersicht steht oben in `schreiber.py`. Es ist eine reine Verschiebung: Jede Methode ist wortgleich übernommen.
  Entitäten, Einstellungen, Sicherungsdateien und der Name der Log-Meldungen bleiben, wie sie waren.
  Tests: `tests/test_schreiber_aufbau.py` hält den Aufbau zusammen (jeder benutzte Name ist da, keine Methode doppelt,
  alle Felder an einer Stelle, keine Datei über 700 Zeilen).

## 0.1.59 – 2026-12-22 (nur Integration – kein neues SQL)

- **Das letzte Label einer Liste lässt sich wieder entfernen (Optionen).** Home Assistant schickt eine geleerte
  Label-Liste nicht mit, und das Formular setzte dafür still die alte wieder ein – bei Einschließen, Ausschließen,
  Ungültige Werte und Attribute. Ein Label von „markieren“ nach „null“ zu verschieben, scheiterte aus demselben Grund mit
  „steht in zwei Listen“.
- **CA-Datei lässt sich wieder entfernen (Verbindungsdialog).** Dieselbe Ursache bei geleerten Textfeldern.
  Tests: `tests/test_dialoge_0159.py`.

## 0.1.58 – 2026-12-22 (nur Integration – kein neues SQL; Notfall-API-Dienst wahlweise neu kopieren)

Befunde aus einer gründlichen Prüfung des gesamten Codes, während eine zweite HA-Instanz (Testinstanz, Beta-Kanal, „Beta aktiv“ aus)
am selben Schema hing. Jeder mit Test und Gegenprobe (`tests/test_passiv_0158.py`, dazu Ergänzungen in
`tests/test_profile_logik.py` und `tests/test_notfall_seite.py`).

- **Ein Eintrag ohne Aufzeichnung („Beta aktiv“ aus) fasst nichts Gemeinsames mehr an (schreiber, logbuch).** So ein
  Eintrag schreibt keine Messwerte, änderte im geteilten Schema aber trotzdem:
  - die Sperre der **Notfall-API**: jeder Start setzte sie auf den eigenen Wert (Standard gesperrt) und hob damit die
    Freigabe des anderen Eintrags auf,
  - die **Ausnahmen der Ausfall-Liste**: ebenso bei jedem Start,
  - **offene Ausfälle**: Er lud alle aus der DB und schloss sie mit 0 – alle zusammen bei jeder Änderung seiner
    Einstellungen, einzelne, sobald eine gleichnamige Entität auf seiner HA einen gültigen Wert meldete oder verschwand,
  - **Lebenszeichen**: jede Minute eines; ein Ausfall des anderen war dann nicht als Lücke zu sehen,
  - das **Index-Logbuch**: Entfernen, Umbenennen und Merkmale seiner Entitäten kamen in den gemeinsamen Stand,
  - die **Arten** (Mittel/Endwert) aus seinen Einstellungen.
  Jetzt geht von ihm nur noch in die DB, was der Nutzer in ihm ausdrücklich ändert oder startet (Freigabe umschalten,
  Ausnahme eintragen, Import). Die Sensor-Attribute sagen „nicht gesetzt (dieser Eintrag zeichnet nicht auf)“, das
  Logbuch „nur lesen“. Die stabile Fassung hat den Schalter nicht und ist nie betroffen.
- **„Beta aktiv“ einschalten wirkt wie ein HA-Start (schreiber):** Der heutige Stand wird abgeglichen, offene Ausfälle
  wieder gültiger Sensoren werden geschlossen, laufende ab jetzt erfasst. Vorher fehlte beides bis zur nächsten
  Änderung des Sensors, und das erste Lebenszeichen konnte die Zeit davor als lückenlos melden.
- **Import: doppelte Zeile im ungünstigen Moment (einlesen, schreiber).** Der Abgleich fragte erst die DB und dann, was
  noch aussteht. Wurde eine Lieferung genau dazwischen bestätigt, stand ihre Zeile in keinem von beiden und kam ein
  zweites Mal in die DB. Jetzt umgekehrt; dazu zählen Zeilen mit, aus denen gerade eine Lieferung gebildet wird.
- **Import: Ortszeit an der Zeitumstellung (einlesen).** Eine Zeit ohne Offset, die es zweimal oder gar nicht gibt
  (25.10. 02:30, 29.3. 02:30), wird abgelehnt statt still als die erste genommen.
- **Zeitfenster von Profilen in der doppelten Stunde (logik):** „22:00 bis 02:30“ lief am Ende der Sommerzeit nach dem
  ersten 02:30 noch einmal eine halbe Stunde. Verglichen wird jetzt in UTC.
- **Muster und Namen mit Zeilenumbruch am Ende (logik)** galten als gültig, trafen aber nie. Jetzt abgelehnt.
- **Notfall-Seite (server/notfall_api):** Wer schnell nacheinander zwei Entitäten wählte, sah Wert oder Verlauf der
  ersten unter dem Namen der zweiten, wenn deren Antwort später kam. Späte Antworten werden jetzt verworfen.
- **Log:** Das Warten des Index-Logbuchs nach jedem HA-Start ist keine Warnung mehr.
- **Grenze:** Ein Eintrag mit eingeschaltetem „Beta aktiv“ gilt als aufzeichnend, auch wenn sein Test-Label auf keine
  Entität passt. Auf einer zweiten HA am selben Schema den Schalter also ganz aus lassen.

## 0.1.57 – 2026-12-21 (Integration + SQL 016 ERNEUT EINSPIELEN, danach 997; Schema-Version bleibt 18)

Drei Befunde aus der eigenen Prüfung von 0.1.56. In keinem der
Prüfläufe ging ein Messwert verloren oder kam falsch an; alle drei sind Fälle, in denen die Lieferung stehen
bleibt oder ein Lauf abbricht. Jeder mit Test und Gegenprobe (`tests/test_pruefung_0157.py`,
`tests/test_016_sperren_pg.py`, `tests_extern/e2e/test_e2e_ungewoehnlich.py`).

- **Ein einzelner Sensor konnte die ganze Lieferung anhalten (schreiber, logik, logbuch, db).** Home Assistant
  prüft Attribute nicht. Eine Einheit, die kein Text ist (`unit_of_measurement: 5`, `2.5`, `true`), ein
  Null-Zeichen oder ein halbes Unicode-Zeichen in Einheit oder Zustand reichten: Das Registrieren der Entität
  scheiterte bei jedem Takt, alle anderen Werte warteten dahinter, auch über einen Neustart hinweg. Eine Liste
  als Einheit brach nur das eine Ereignis ab.
  - Bereinigen an der Quelle: Einheit, `state_class` und `device_class` werden zu Text (Zahlen als Text, Null-
    und halbe Zeichen entfernt bzw. als „?“, alles andere gilt als nicht angegeben), Textzustände ebenso. Das
    Index-Logbuch nimmt die Merkmale auf demselben Weg.
  - Zweite Sicherung: Lehnt der db-server das Registrieren trotzdem ab (Datenfehler an genau dieser Entität),
    werden nur ihre Werte zurückgestellt; alles andere läuft weiter. Alle 10 Minuten ein neuer Versuch. Gemeldet
    einmal je Entität und Grund, dazu `nicht_registrierbar` und `zurueckgestellt` am Sensor „Schreibfehler“.
    Zurückgestellte Werte stehen in jeder Sicherung beim Beenden. Obergrenze 100.000 Zeilen (Momentanwerte
    zuerst), älter als die Liefergrenze wird verworfen – beides mit Meldung. Ein Attributsatz, den der db-server
    nicht annimmt, wird weggelassen, der Messwert kommt an.
  - Fällt beim Eingrenzen die Verbindung aus, bleibt alles, wie es war (wie bei jedem Ausfall).
- **Import und neu packender Job brachen sich gegenseitig ab (SQL 016, seit 0.1.55b).** Schrieb ein Import in
  das Archiv, während `lzs_archiv_tag` gerade einen Block öffnete und neu packte, meldete PostgreSQL „deadlock
  detected“ und brach einen von beiden ab: meist den Lauf des Jobs (Job-Fehler am Board, neuer Versuch eine
  Stunde später), seltener das Paket des Imports (die Integration wiederholt das Fenster). Daten gingen dabei
  nicht verloren. `archiv_importieren` nimmt die Sperre für das Einfügen jetzt von Anfang an und wartet, bis der
  Block gepackt ist. `lzs_archiv_tag` ist unverändert.
  016 meldet beim Einspielen jetzt „archiv_importieren auf dem Stand 0.1.57“ (nach „lzs_archiv_tag auf dem
  Stand 0.1.55b“). Der Wortlaut zum Archiv ist genauer: „… komprimiert, es wird aber noch nachgerechnet – der
  Job lzs_archiv_tag packt danach von selbst neu“, wenn noch ein Nachrechnen ansteht (vorher „nichts offen“).
  **997 neu einspielen** (neuer Fingerabdruck von `archiv_importieren`).
- **Von Hand veränderte Paketdatei hielt die Lieferung an (schreiber, warteschlange).** Gültiges JSON mit
  falschem Inhalt in einer Zeile (Liste als Messwert, Zahl als Name, `inf`, unbekannte Art, Zeit im Jahr 9999)
  wurde geladen; je nach Fall scheiterte dann jeder Lieferversuch an derselben Zeile oder der unbrauchbare Wert
  landete in der Datenbank. Die Integration schreibt solche Dateien nie selbst. Jetzt wird jede Zeile beim
  Laden geprüft; ein Paket mit einer solchen Zeile bleibt liegen, wird nicht geliefert und steht unter
  „unlesbare Dateien“. Gelöscht wird nichts.
  Was eine ältere Version selbst in ein Paket oder eine Sicherung schreiben konnte (Zahl als Einheit, halbes
  Zeichen in Einheit oder Textwert – genau die Zeilen, an denen die Lieferung dort stand), wird beim Laden
  bereinigt und geliefert, nicht abgelehnt.
- **Grenzen:** Zurückgestellte Werte liegen bis zum Beenden nur im Speicher (wie der Puffer); nach einem harten
  Absturz fehlen sie für diese eine Entität. Die Sicherung in `.storage` wird nicht streng geprüft (nur
  bereinigt). Beides steht im README unter „Bekannte Grenzen“.
- **Tests:** `tests_extern/zufall/sim.py --stabil` (Umstieg einer Datenbank im Stand der stabilen Version 12 → 18
  mit Daten), `tests_extern/gleichzeitig/` (Import, Job und Leser gleichzeitig), `tests_extern/umstieg/`
  (Umstieg einer großen Datenbank mit Zeiten und Prüfsummen), `psycopg2-binary` in der Liste der Testpakete
  (ohne lief `tests/test_notfall_api_pg.py` nie mit).

## 0.1.56 – 2026-12-21 (nur Integration – kein neues SQL, auf dem db-server ist nichts zu tun)

Acht Punkte aus einer Fremdprüfung von 0.1.55b. Alle hier nachgestellt (gleiche Ausgabe wie im Bericht), jeder
mit Test und Gegenprobe (`tests/test_pruefung_0156.py`: mit dem Code von 0.1.55 scheitern 57 der 80 Tests, zu
jedem Punkt mindestens einer).

- **Zeitfenster von Profilen (logik):** Fällt der Beginn durch den Versatz auf den Vortag (Sonnenaufgang − 8 h =
  22 Uhr am Abend davor), war das Fenster bis Mitternacht nicht aktiv; lag er auf dem Folgetag (Sonnenuntergang
  + 12 h), fehlte der Morgen danach. Außerdem konnte ein Fenster über sein erstes Ende hinaus offen bleiben
  (Beginn 22 Uhr am Vortag, Ende 23:30: offen bis 23:30 des Folgetags). Jetzt zählen die Beginne von vorgestern
  bis morgen, jeweils mit dem ersten Ende danach. Fenster ohne solchen Versatz (Untergang − 30 min bis Aufgang
  + 60 min, feste Uhrzeiten) verhalten sich wie bisher – ein Jahr lang im 10-Minuten-Raster verglichen.
- **Versatz nur in ganzen Minuten (logik):** 1,9 wurde angenommen und beim Rechnen auf 1 gekürzt, die Karte
  rundet auf 2. Jetzt Eingabefehler.
- **`wann` in falscher Form (logik):** `wann: immer` als Text brach den Dienst `profil_setzen` mit einem internen
  Fehler ab. Jetzt die Meldung „Wann: als Angabe mit typ, z. B. {typ: immer}“.
- **Warteschlange, kopierte oder umbenannte Paketdatei:** Sie wurde geladen und geliefert, gelöscht wurde aber
  über den Namen, der sich aus dem Inhalt ergibt – die Datei blieb liegen und kam bei jedem Start wieder. Jetzt
  bleibt sie liegen, wird nicht geliefert und wie eine unlesbare Datei gemeldet (zurückbenannt wird sie normal
  geliefert).
- **Warteschlange, Zeit ohne Zeitzone:** Ein von Hand geändertes oder beschädigtes Paket galt als lesbar und
  brach später beim Vergleichen ab. Jetzt bleibt es liegen und wird gemeldet; eine Zeitzone wird nicht geraten.
- **Warteschlange begrenzen (schreiber):** Bei jedem Paket wurde über alle Pakete summiert (800 Pakete:
  1,28 Mio. Lesezugriffe, 5.000 Pakete: über 1 s in der Hauptschleife). Jetzt einmal summiert und nach jedem
  Kürzen fortgeschrieben. Gleiches Ergebnis wie vorher (echte Dateien, sechs Zufallsfälle).
- **Import, Abgleich in der Rohzone (einlesen):** Ein einzelner Nachtrag (Beginn eines Ausfalls mit
  Mindestdauer, bis zu 7 Tage vor dem Fenster) weitete die Abfrage der vorhandenen Zeilen für alle 50 Entitäten
  der Gruppe auf seine ganze Spanne aus. Jetzt wird der Nachtrag nur für seine eigene Entität nachgesehen.
  Gleiches Ergebnis wie vorher (40 Zufallsfälle).
- **Tests:** `tests/test_notfall_seite.py` liest die Ausgabe von node als UTF-8 statt in der Kodierung des
  Systems (scheiterte unter Windows mit cp1252). `tests/test_tempo_pg.py`: Ein Grenztest rechnete seine Zeitgrenzen
  in jeder Abfrage neu aus `now()` und scheiterte gelegentlich ohne Fehler im Code – Grenzen jetzt einmal festgehalten.
- Nicht geändert: Der Wortlaut „nichts offen“ beim Einspielen von 016 (wird beim nächsten Anfassen von 016
  genauer) und der eine Tag Überlappung zwischen den Etappen des Nachrechnens (Absicht).
- Die Karte im Board ist unverändert (sie rundet den Versatz schon vor dem Senden).

## 0.1.55b – 2026-12-21 (nur SQL: 016 ERNEUT EINSPIELEN + neues Board-Skript SQL 846; Integration und Beta-Zip bleiben 0.1.55)

**Das Archiv wurde nicht komprimiert.** Nach dem Import der HA-Statistik vom 20.12. (2,36 Mio. Stundenwerte) zeigte
das Board 880 MB statt rund 600 MB. `archiv_stunde` hat Blöcke von einem Jahr und wurde nur nach der Regel
„30 Tage nach dem Ende des Blocks“ komprimiert – der Block des laufenden Jahres also erst im April 2027 (286 MB
statt 25 MB). `archiv_tag` hatte gar keine Regel.

- **SQL 016 erneut einspielen** (Schema-Version bleibt 16): Der Job `lzs_archiv_tag` komprimiert jetzt das Archiv,
  sobald nichts mehr nachzurechnen ist – nach jedem Import, ohne Zutun. Vor dem Nachrechnen öffnet er die
  komprimierten Tageswerte im Zeitraum; danach packt er jeden Block von `archiv_stunde` und `archiv_tag`, der
  nicht (ganz) komprimiert ist. Ein komprimierter Block, in den ein späterer Import geschrieben hat, wird ganz
  geöffnet und neu gepackt (bloßes Nachpacken lässt die Indizes der neuen Zeilen in voller Größe liegen).
  Läuft noch ein Nachrechnen, wartet die Kompression. Ein Lauf ohne Arbeit fasst nichts an. An den Werten
  ändert sich nichts. Die Regel „30 Tage“ aus 002 bleibt daneben bestehen.
  016 komprimiert beim Einspielen gleich und zeigt die Blöcke; es meldet „Archiv: n von n Blöcken komprimiert –
  nichts offen“ und „lzs_archiv_tag auf dem Stand 0.1.55b“. `archiv_importieren` ist unverändert.
- **SQL 846 `846_archiv_groessen.sql`** (Board-Skript, kein Schema-Stand, setzt 840 voraus): `groessen_mb()` liefert
  vier Spalten mehr – `intern_mb` (alles außer dem Archiv), `archiv_stunde_mb`, `archiv_tag_mb`, `archiv_offen_mb`
  (was vom Archiv nicht komprimiert auf der Platte liegt; normal 0,0). Der YAML-Sensor „LZS (Beta) Größe“ bekommt
  sie von selbst als Attribute. Die bisherigen Spalten bleiben; die Funktion aus 840 heißt danach
  `groessen_mb_basis()`. Wird 840 später noch einmal eingespielt, danach 846 noch einmal.
- 997 kennt die neue Fassung von `lzs_archiv_tag`.
- Reihenfolge: 016, 846, 997. Integration: unverändert.
- Tests: `tests/test_016_kompression_pg.py` (5, gegen echtes TimescaleDB), `tests/test_846_pg.py` (6),
  `groessen_mb` im Tempo-Test; `tests/840_nachbau.sql` als Ersatz für das Original von 840 (nur für Tests).
  Gegenproben: mit dem 016 aus 0.1.55 scheitern alle fünf Kompressions-Tests; jede der fünf Regeln des Jobs
  einzeln entfernt lässt mindestens zwei scheitern.

## 0.1.55 – 2026-12-20 (nur Integration: Übersetzungen – kein neues SQL, auf dem db-server ist nichts zu tun)

- **Neue Sprachen:** Französisch (fr), Spanisch (es), Italienisch (it), Niederländisch (nl), Polnisch (pl), Hebräisch (he,
  Anzeige von rechts nach links) und Latein (la) – Einrichtung, Optionen, Dienste, Auswahllisten und Reparatur-Hinweise. Feste Werte, die man in
  Dienstaufrufe tippt (`hinzufuegen`, `von_bis`, `regeln` …), bleiben unübersetzt. Latein bietet Home Assistant
  in der Sprachauswahl derzeit nicht an; die Datei liegt dann ungenutzt bei und stört nicht.
- Tests: `tests/test_uebersetzungen_0155.py` – jede Sprachdatei hat genau die Schlüssel von en.json und dieselben
  Platzhalter (`{schema}`, `**…**`, Zeilenumbrüche); strings.json bleibt gleich de.json.
- Integration: nur `translations/*.json`, Versionsnummer.

## 0.1.54 – 2026-12-20 (Integration + SQL 018 ERNEUT EINSPIELEN + neues Zusatz-Skript SQL 880 + Dienst am db-server)

**0.1.54b (am selben Tag): Tempo-Tests mit großer Datenmenge – und was ihr erster Lauf fand. SQL 018 NOCH
EINMAL einspielen (nur SQL, Integration und Beta-Zip unverändert).**
Neu ist `tests/test_tempo_pg.py`: eine Datenbank wie der db-server im Kleinen (2,5 Mio. Rohzeilen von gut
300 Sensoren, alte Tage komprimiert, Stufen, Lieferprotokoll, `roh_behalten` mit 540.000 Zeilen, Board-Skripte,
Notfall-API). Jede Lese-Funktion wird für die ungünstigen Fälle aufgerufen; gezählt wird, wie viele Zeilen
die Datenbank dafür anfasst (Grenze 100.000), dazu eine Zeitgrenze. Der Test läuft mit jeder Testrunde mit
Datenbank mit. Sein erster Lauf fand drei Stellen:
- **`_luecken()`, Suche im Zeitraum:** Die erste Korrektur (LATERAL) löste die Datenbank wieder in einen Join
  auf und las je Aufruf alle noch nicht komprimierten Rohzeilen aller Entitäten. Jetzt mit `OFFSET 0`.
- **`_luecken()`, Zustand davor in `roh_behalten`:** lief rückwärts durch die ganze Tabelle, wenn die Entität
  dort keinen Eintrag hat (auch bei Entitäten ganz ohne Fehler-Entität). Jetzt eine Zeile über den Index.
- **`werte()`, Automatik mit `max_punkte`:** zählte alle Rohzeilen der Entität im Zeitraum, um zu erfahren, dass
  es zu viele sind. Jetzt nur bis `max_punkte + 1`.
Alle drei ändern kein Ergebnis. Im Test: `werte()` für eine Stunde 4.700 statt 2 Mio. angefasste
Zeilen; mit dem am db-server eingespielten Stand scheitern 192 von 252 Lese-Aufrufen am Wächter.
- **018 erneut einspielen** (Schema-Version bleibt 18): vorletzte Zeile der Ausgabe
  „2 von 2 Funktionen auf dem Stand 0.1.54b“. 997 kennt die neuen Fassungen.
- **Bekannte Grenze, nicht geändert:** „letzter Wert“ über die Sicht `ltss_kompat` ohne Zeitgrenze
  (`ORDER BY time DESC LIMIT 1`) liest alle nicht komprimierten Rohzeilen. Dafür `aktuell` nehmen oder eine
  Zeitgrenze mitgeben. Der Test führt die drei Aufrufe als erwartetes Scheitern.
- Tests: 269 im Tempo-Test (252 Lese-Aufrufe, Vergleich neu gegen die Fassungen aus 0.1.53 und 0.1.54 für 320
  Kombinationen, Grenztest der Automatik, Gegenproben), frühere Fassungen in `tests/018_luecken_0153.sql` und
  `tests/018_luecken_0154.sql`.

**`werte()` war am db-server langsam – 21 s für einen Tag, 46 s für eine Stunde (`_luecken()` in 018).**
Für den letzten Zustand vor dem Zeitraum suchte `_luecken()` den jüngsten Eintrag der Fehler-Entität über
einen Join. Die Datenbank las dafür alle Rohzeilen aller Entitäten der letzten 10 Tage (am db-server
16,3 Mio.), sortierte sie auf der Platte und fand nichts, wenn der Sensor nie ausgefallen war – 31 s je
Aufruf, unabhängig von der Länge des Zeitraums. Dasselbe galt im Kleinen für die Ereignisse im Zeitraum.
Jetzt je Fehler-Entität über den Index (LATERAL). Ergebnis unverändert. Gefunden beim ersten Test der
Notfall-API (Zeitlimit 15 s). Betrifft alles, was `werte()` aufruft.
- 018 erneut einspielen (Schema-Version bleibt 18) – die Ausgabe dazu steht jetzt oben bei 0.1.54b.
- Tests: `tests/test_luecken_tempo_pg.py` (2,3 Mio. Zeilen komprimiert: alt rund 1 s, neu rund 35 ms;
  20 Vergleiche alt/neu gleich), alte Fassung zum Vergleich in `tests/018_luecken_0153.sql`.


**Notfall-API:** eine Seite am db-server, die Werte direkt aus dem Langzeitspeicher liest – für die Zeit,
in der Home Assistant nicht läuft. Entität suchen, aktueller Wert, auf Knopfdruck Verlauf (Stunde, Tag,
Woche, Monat, Jahr, von–bis) als Graph; Lücken bleiben Lücken. Standard: **gesperrt**.

- **Integration:** neuer Punkt Konfigurieren › **Notfall-API** mit „Notfall-API freigeben“ (Standard aus).
  Die Integration spiegelt den Wert in ihre eigene Datenbank – nach dem Verbinden, bei jeder Änderung und
  sobald SQL 880 auftaucht; HA ist führend. Beim Beenden von HA bleibt der Wert stehen. Fehlt SQL 880, ist
  die API gesperrt; gemeldet wird das nur, wenn sie freigegeben werden soll. Stand im Sensor „Zeilen“
  (Attribut `notfall_api`). Setzen gescheitert: nach 60 s erneut. Kein neuer Schema-Stand.
- **SQL 880 (`880_notfall_api.sql`):** eigenes Schema `<schema>_notfall` mit Tabelle `notfall_sperre`
  (fehlt die Zeile: gesperrt), `notfall_sperre_setzen()` nur für den Writer, und vier Funktionen für die
  API (`notfall_status`, `notfall_suche`, `notfall_wert`, `notfall_verlauf`), die zuerst die Sperre prüfen
  und sonst mit „Abfrage gesperrt“ (Fehlercode LZ001) abbrechen. Rolle `lzs_notfall_api` ohne Passwort,
  nur lesend, ohne Zugriff auf das lzs-Schema. `notfall_verlauf` liefert höchstens 400 Punkte; über lange
  Zeiträume werden Tageswerte zusammengefasst, teilweise leere Blöcke heißen „teilweise“.
- **Dienst (`server/notfall_api`):** Python 3.11+ mit psycopg2, systemd-Dienst `lzs-notfall-api`,
  `einrichten.sh` (Benutzer, Programm, HTTPS-Zertifikat aus /root/pg-ca, Dienst, Prüfung). Je Abruf eine
  kurze Verbindung über den lokalen Socket; ohne Aufruf keine Last. Nur aus den Netzen unter „erlaubt“.
- Nebenbei gefunden: `werte()` (5 Parameter, aus 014) ist für PUBLIC ausführbar. Deshalb liegen die
  Notfall-Funktionen in einem eigenen Schema, die API-Rolle sieht das lzs-Schema gar nicht. An `werte()`
  selbst ist nichts geändert.
- Seite nach dem ersten Lauf am db-server: Achse mit runden Marken und Nachkommastellen nach der Spanne
  (vorher dreimal „9.240,8“ bei einem Zähler mit 0,2 kWh in der Woche), Vorwahl einer erreichbaren Quelle,
  „SQL 880 fehlt“ statt „nicht erreichbar“.
- Tests: `tests/test_notfall_0154.py` (9), `tests/test_880_pg.py` (17), `tests/test_notfall_api_pg.py` (11),
  `tests/test_notfall_seite.py` (13, mit node);
  `test_pruefung_0148` prüft auch das Zeitlimit von `notfall_setzen`.

## 0.1.53 – 2026-12-19 (nur Integration – kein neues SQL, auf dem db-server ist nichts zu tun)

**Sieben Korrekturen aus einer Fremdprüfung von 0.1.52** (Befunde F01–F07; von Claude am 19.12.2026 einzeln
nachgestellt, alle sieben bestätigt). Sechs betreffen den Import aus dem Recorder, eine den laufenden Betrieb
(Mindestdauer der Fehler-Entitäten). Was schon in der Datenbank steht, wird nicht angefasst.

- **Import verwarf gültige Zeilen neben fehlerhaften (F01, `einlesen.py`):** Lehnt der db-server eine
  Lieferung wegen eines Datenfehlers ab, wird sie halbiert, bis die fehlerhaften Zeilen feststehen. Der Import
  nutzte dafür die Halbierung des Betriebs mit höchstens 32 Aufrufen. Im Betrieb wandert der Rest in die Quarantäne;
  der Import hat keine und zählte ihn als „Datenfehler“. Bei 5.000 Zeilen und zwei fehlerhaften (Position 0 und
  2500) fehlten 2.499 gültige Zeilen. Jetzt kreist der Import mit bis zu 400 Aufrufen je Lieferung ein (im Beispiel
  reichen rund 50) und unterscheidet einzeln abgelehnte von ungeprüften Zeilen. Bleibt beim Limit etwas ungeprüft
  (etwa wenn der Server alles ablehnt), steht ein Hinweis im Import-Stand; ein erneuter Import holt die gültigen
  Zeilen nach. Die Quelldaten im Recorder waren nie betroffen.
- **Zwei Starts gleichzeitig (F02, `einlesen.py`):** „Es läuft schon ein Import“ galt erst, wenn der Lauf angelegt
  war. Davor wartet der Start auf das Planen und Speichern – ein zweiter Aufruf in dieser Zeit kam durch, ersetzte
  den Plan des ersten, und beide Läufe arbeiteten mit demselben Plan. Jetzt ist schon die Startphase belegt; der
  zweite Aufruf wird abgelehnt. Ein Beenden oder Abbrechen während der Startphase legt keinen Lauf mehr an.
- **Ausfall-Beginn doppelt nach erneutem Import (F03, `einlesen.py`):** Bei einer Mindestdauer steht der Beginn
  eines Ausfalls erst fest, wenn der Sensor zurück ist. Lag dazwischen eine Fenstergrenze des Imports (alle zwei
  Stunden), wurde der Beginn im nächsten Fenster nachgetragen – der Abgleich „schon vorhanden?“ sah aber nur in
  dieses Fenster. Ein zweiter Import über denselben Zeitraum (oder ein Beginn, den der Betrieb schon geschrieben
  hatte) ergab dieselbe Zeile zweimal. Jetzt reicht der Abgleich so weit zurück wie die Zeilen selbst.
- **Ausfall trotz erreichter Mindestdauer verworfen (F04, Betrieb, `schreiber.py`):** Wartende Ausfälle schreibt
  der Takt (Standard alle 5 s). Kam der Sensor nach Ablauf der Mindestdauer, aber vor dem nächsten Takt zurück,
  fiel der Ausfall als „zu kurz“ weg. Jetzt wird er in dem Fall mit seinem Beginn geschrieben und gleich
  geschlossen, wie es der Import schon tat. Kürzere fallen weiter weg, ebenso Ausfälle, die enden, während die
  Entität nicht geschrieben wird.
- **Vorgeschichte eines unterbrochenen Imports (F05, `einlesen.py`):** Nach einem Neustart steht die Vorgeschichte
  (letzter Zustand, wartende Ausfälle, Sperren) zunächst nur im geladenen Plan; der Lauf übernimmt sie erst, wenn
  HA und der Recorder bereit sind. Wurde davor noch einmal beendet, schrieb die Sicherung eine leere darüber.
  Jetzt bleibt sie bis zur Übernahme unverändert erhalten.
- **Zähler nach Art (F06, `einlesen.py`):** Abgelehnte Zeilen wurden pauschal von den Messwerten abgezogen.
  Scheiterten Zeilen einer Fehler-Entität, stimmte nur die Summe (Beispiel: 85/10 statt 90/5). Jetzt wird nach
  den Zeilen gezählt, die wirklich nicht ankamen.
- **Zeitabgleich genau ±1 ms (F07, `einlesen_logik.py`):** Der Abgleich verglich Millisekunden-Fächer samt
  Nachbarn; bis zu 1,999 ms Abstand galten als derselbe Zeitpunkt. Jetzt zählt der tatsächliche Abstand.
- **Nicht umgesetzt:** die drei Vorschläge zur Beschleunigung (O01–O03: doppelte Zählung in der Vorschau,
  Einzelabfragen beim Abschließen offener Ausfälle, Kopie des Plans beim Sichern) – keine Fehler, ohne Messung
  kein Anlass.

## 0.1.52 – 2026-12-19 (nur Integration – kein neues SQL, auf dem db-server ist nichts zu tun)

**Eine Korrektur in der Import-Vorschau und ein fest gemachter Test, beides aus einer Fremdprüfung von 0.1.51**
(von Claude am 19.12.2026 nachgestellt). Gespeicherte Daten sind nicht betroffen: Der Fehler stand nur in der
Vorschau, der Import selbst lief richtig.

- **Falsche Warnung „zeichnet der Recorder nicht auf“ (Integration, `einlesen.py`):** Die Vorschau meldete jede
  Entität, für die lzs im Zeitraum Werte hat, der Recorder aber keine Zeile. Der Recorder schreibt jedoch nur
  Änderungen: Ein Sensor, der seit vor dem Zeitraum unverändert steht (Zählerstand über Nacht, Schalter, Sollwert),
  hat dort keine Zeile, obwohl er ganz normal aufgezeichnet wird – lzs hat für ihn trotzdem Werte, etwa den
  Startbestand nach einem HA-Neustart. Solche Sensoren standen in der Liste und zählten bei „ohne Recorder“ mit.
  Jetzt zählt, ob der Recorder bis zum Ende des Zeitraums überhaupt einen Zustand der Entität hat.
- **Vorsichtigerer Text:** „zeichnet der Recorder nicht auf“ steht nur noch da, wenn alle genannten Entitäten im
  Ausschluss-Filter des Recorders stehen. Sonst heißt es „ohne Zustand im Recorder (dort ausgeschlossen oder nie
  aufgezeichnet)“.
- **Test `test_vorschau_warnt_ohne_recorder` fest gemacht:** Er hing davon ab, dass der Recorder einen frisch
  gesetzten Zustand noch nicht geschrieben hatte (auf einem anderen Rechner schlug er deshalb fehl, auch mit
  0.1.50). Jetzt werden die Zustände nach dem Schreiben aus dem Recorder entfernt, und das wird nachgeprüft.
- **Geprüft und unverändert gelassen** : „wartender Ausfall bleibt in einer Sperre
  stehen“, „doppeltes raise im Zeitlimit“, „`_fehler_verpasst` wird nie zurückgesetzt“ – alle drei treffen nicht zu
  (`tests/test_pruefung_0152.py`, `tests/test_pruefung_0148.py`); die längere Laufzeit von `_marken_festschreiben`
  bei vielen Ausfällen (296 statt 134 ms in einem Fremdtest) bleibt ohne zusätzlichen Index.

## 0.1.51 – 2026-12-19 (SQL 018 erneut einspielen, Schema-Version bleibt 18; Integration bis auf die Versionsnummer unverändert)

**Drei Korrekturen in `018_markierungen.sql` aus einer Gegenprüfung von 0.1.50** (zweite Meinung einer anderen KI;
von Claude am 19.12.2026 nachgestellt und behoben). Alle drei brauchen Ausfall-Markierungen im Sensor (Lücken-Modus
„NULL“ oder „markieren“) – im Modus „verwerfen“ (Standard) ändert sich nichts. Wer 018 schon eingespielt hat, spielt
es noch einmal ein; die letzte Zeile der Ausgabe lautet dann `3 von 3 Funktionen auf dem Stand 0.1.51`. Die
Schema-Version bleibt 18, vorhandene Daten und festgehaltene Ausfälle bleiben, wie sie sind. Die Reihenfolge zur
Integration ist egal.

- **Verspäteter Wert vor einem festgehaltenen Ausfall-Ende (SQL, `_marken_festschreiben`):** Ein Ausfall wird mit dem
  nächsten gültigen Eintrag als Ende festgehalten. Kam danach ein gültiger Eintrag mit früherem Zeitstempel an
  (Nachlieferung, Import aus dem Recorder – der liefert Rohdaten bis 7 Tage zurück), blieb das Ende stehen. Solange
  die Rohzeile des Nachzüglers da war, stimmte die Anzeige; nach ihrem Löschen zeigte `werte()` die Raster ohne
  eigenen Eintrag bis zum alten Ende als `ausfall` statt als `unveraendert`. Gezielter Fall: 17 Stunden „ausfall“
  statt „unverändert 300“. Werte und Zeitmittel selbst waren richtig. Jetzt zieht jeder Lauf von `lzs_aufraeumen`
  (vor dem Löschen) auch ein schon festgehaltenes Ende auf den ersten gültigen Rohwert nach dem Beginn vor.
- **Doppelte Ausfallzeile bei „Rohdaten behalten“ (SQL, `werte`):** Die Markierung einer solchen Entität steht nach
  dem Löschen der Rohdaten in `roh_behalten` und – seit 0.1.50 – als festgehaltener Ausfall in `ausfall_marke`.
  `werte(…, 'roh')` gab sie zweimal aus (die behaltene Zeile und noch einmal den Beginn des Ausfalls), und die
  Zählung für `max_punkte` zählte sie doppelt. Im Graph unsichtbar. Jetzt gilt eine behaltene Markierung wie eine
  Markierung in den Rohdaten als „steht schon da“.
- **Gültiger Wert und Markierung in derselben Mikrosekunde (SQL, `_luecken`):** Kann Home Assistant nicht liefern,
  ein eigener Import schon. Zeitmittel, letzter Wert und das Festhalten werteten den gültigen Eintrag, nur `_luecken`
  meldete einen Ausfall bis zum nächsten gültigen Wert – und der verschwand, sobald die Rohdaten gelöscht waren
  (gezielter Fall: zwei Stunden erst „ausfall“, nach 10 Tagen „unverändert 480“). Jetzt gilt überall der gültige
  Eintrag. Meldet die Fehler-Entität zur selben Zeit einen Ausfall, gewinnt weiterhin der Ausfall.

**Doku:** Der Rückweg auf den Stand vor 018 steht jetzt mit seinen Folgen in der README (festgehaltene Ausfälle
werden von den älteren Fassungen nicht gelesen, das ältere `lzs_aufraeumen` hält keine Markierungen fest). Zu den
Testzahlen: Das Projekt-Paket und der Stand auf GitHub haben je eine Testdatei, die der andere nicht hat
(`test_831_pg.py` nur im Projekt, `test_pg_tls_0144.py` nur auf GitHub) – daher nennen Prüfbericht und
Release-Notiz verschiedene Zahlen (0.1.50: 624 und 623).

**Warum der Zufallstest das nicht gefunden hatte – und was er jetzt kann:** Er lieferte nie einen Eintrag vor einen
schon gelieferten späteren derselben Entität, schaltete nie „Rohdaten behalten“ ein und erzeugte nie gültigen Wert
und Markierung im selben Zeitpunkt. Neu in `tests_extern/zufall`: `--nachzuegler` (einzelne Einträge kommen Stunden
bis 6,5 Tage später an, gezielt auch die Rückkehr aus einem langen Ausfall), `--roh-behalten` (die Rohansicht dieser
Entitäten wird über die ganze Laufzeit geprüft), `--gleichstand` erzeugt zusätzlich Wert und Markierung in derselben
Mikrosekunde, `--sql-aus ORDNER` (Gegenprobe gegen einen älteren Stand der Skripte; mit `--umstieg` wird mitten im
Lauf das 018 des Projekts erneut eingespielt – der Weg von 0.1.50 auf 0.1.51). Die Gegenrechnung kennt die Regel
„gültiger Eintrag vor Markierung“ und vergleicht an jedem Prüfpunkt auch die Tabelle `ausfall_marke` mit der
Wahrheit (jeder Ausfall genau einmal, mit dem richtigen Ende – die Zufallsabfragen allein treffen einen falschen
Eintrag zu selten). Drei neue gezielte Fälle (`nachzuegler`, `behalten_doppelt`, `marke_gleichstand`).

**Zufallstest, zwei volle Runden:** Zweite Runde auf dem Endstand: **37 Läufe, 1.542 simulierte Tage,
11.977.576 Rohzeilen, 420 Prüfpunkte, 12.267.920 Einzelvergleiche, 52.458 Abfragen – keine Abweichung**,
darunter 12 Läufe mit Nachzüglern (212 verspätete Einträge), 8 mit „Rohdaten behalten“ und
5 mit Umstieg mitten im Lauf (davon 2 vom 018 aus 0.1.50 auf das korrigierte). Erste Runde:
37 Läufe, 1.542 simulierte Tage, 12.574.563 Einzelvergleiche, eine Abweichung in einem Lauf – Ursache im neuen Erzeuger, nicht am Server: Er hatte einen gültigen Wert mitten in einen Ausfall gelegt, den die Fehler-Entität weiter meldet; die Integration liefert so etwas nicht (jetzt unter „Bekannte Grenzen“ in der README). Erzeuger korrigiert, die vier betroffenen Läufe wiederholt: sauber. Gegenprobe gegen
das 018 aus 0.1.50: Die gezielten Fälle laufen 13 von 13 richtig, gegen das alte 018 10 von 13 (genau die drei neuen
schlagen fehl). Von 12 Zufallsläufen erwischen 3 den alten Stand – jeder der drei Fehler in je einem Lauf;
so schmale Fälle treffen Zufallsläufe selten, verlässlich prüfen sie die gezielten Fälle und der Selbsttest. 54.670 der Vergleiche in der zweiten Runde
sind wie in 0.1.50 gezählt statt streng verglichen (Zahlen-Gleichstand, dessen Rohzeilen gelöscht sind – siehe
README, „Bekannte Grenzen“). Außerhalb der Auslegung (db-server 9,5 bis 12 Tage weg, ein Lauf):
`lzs_aufraeumen` hält wie vorgesehen an und löscht nichts.

- **Tests:** `sql/993_selbsttest_018.sql` mit den Tests 65–67 (in 980; mit dem 018 aus 0.1.50 schlagen genau diese drei
  fehl, an fünf Stellen). `tests/test_018_pg.py`: zwei neue Tests – Gegenprobe mit den drei Funktionen im Stand 0.1.50
  (`tests/018_fassungen_0150.sql`, nur für Tests) und der Weg von 0.1.50 auf 0.1.51 (018 erneut: „3 von 3“, alle
  Fassungen wie frisch, 993 besteht). `997` kennt die drei neuen Fassungen und zeigt das 018 aus 0.1.50 als
  „abweichend“.
  Suite: 625 bestanden, 5 übersprungen (PostgreSQL 16, TimescaleDB 2.32.1) unter Home Assistant 2026.2 / Python 3.13 und
  2026.10 / Python 3.14; ohne PostgreSQL 405 bestanden, 225 übersprungen. Selbsttest 980: sechsmal „BESTANDEN“.

## 0.1.50 – 2026-12-19 (SQL 018, Schema-Version 18; Integration kennt die neue Nummer, sonst unverändert)

**Die drei Punkte, die der Zufallstest in 0.1.49 gefunden und offen gelassen hatte, sind jetzt geändert** (Claude,
19.12.2026). Alles steht in `018_markierungen.sql`. 017 und 018 gehören zusammen: erst die Integration 0.1.50, dann
017, dann 018. Vorhandene Daten fasst 018 nicht an.

- **Ausfall-Markierungen überleben die Rohdaten (SQL):** Im Lücken-Modus „NULL“ oder „markieren“ steht ein Ausfall als
  leere Zeile in den Rohdaten. Nach 10 Tagen war sie mit den Rohdaten gelöscht. Lag in der Stunde der Markierung noch
  ein gültiger Wert, galt dieser alte Wert danach als „unveraendert“ weiter, und kam der Sensor zurück, zählte das
  Zeitmittel ihn im Raster der Rückkehr bis zur Rückkehr mit. Neu: Tabelle `ausfall_marke` (je Ausfall Beginn und
  Ende). `lzs_aufraeumen` ruft vor dem Löschen `_marken_festschreiben` auf; `_luecken` und damit `werte()` lesen die
  festgehaltenen Ausfälle, `_zeitmittel_rechnen` nimmt für ein Raster, das in einem solchen Ausfall beginnt, keinen
  Anfangswert. Beispiel aus `tests/test_018_pg.py` (echtes `lzs_aufraeumen`, Ausfall 12 Tage alt): vorher Status
  „unveraendert“ und in der Stunde der Rückkehr 3600 s mit Mittel 7,80 (12 Minuten lang die alte 7, dann 8); jetzt
  „ausfall“ und 2880 s mit Mittel 8,00. Gilt für Ausfälle, deren Rohdaten beim Einspielen von 018 noch da sind – ältere
  bleiben, wie sie waren. Im Modus „verwerfen“ (Standard) gibt es keine Markierungen; dort ändert sich nichts.
- **Tag von `start_neu` (SQL):** Der Tageswert dieses einen Tages kam nur aus den neuen Daten; die Altdaten-Stunden
  des Tages vor `start_neu` zählten in keinem Tageswert. Jetzt rechnet `werte(…, 'tag')` beides zusammen – das Mittel
  zeitgewichtet (jede Altdaten-Stunde zählt eine Stunde mit ihrem Stundenmittel, der neue Teil mit seinem Zeitmittel),
  Zähler und Texte mit dem letzten Stand. Gezielter Fall: vorher 102,93, jetzt 95,17; ein Zähler ohne neue Werte an
  diesem Tag zeigt seinen Stand als „wert“ statt „unveraendert“.
- **Zwei Werte in derselben Mikrosekunde (SQL):** Kann Home Assistant nicht liefern, ein eigener Import schon. Beim
  Zeitmittel galt als Anfangswert des nächsten Fensters eine beliebige der beiden Zeilen (gezielter Fall: Stundenmittel
  vorher 3,5, jetzt 5,5) – jetzt dieselbe Regel wie innerhalb des Fensters: gültiger Wert vor Markierung, dann der
  größere. Das gilt, solange die Rohzeilen da sind; nach 10 Tagen kommt der Anfangswert wie bisher aus `stufe_60`, und
  dort steht als letzter Wert eine der beiden Zeilen (welche, legt die Stufe nicht fest).
  Bei zwei verschiedenen **Texten** brach `lzs_aufraeumen` für den Tag jeden Tag ab („letzter Text weicht ab“), und
  Nachrechnen half nicht. Jetzt gilt jeder Text, der zum jüngsten Text-Zeitpunkt des Rasters in den Rohdaten steht, als
  richtiger letzter Text. Anzahl und Vollständigkeit prüft der Löschwächter unverändert; ein Text in der Stufe, den es
  in den Rohdaten nicht gibt, hält ihn weiter an.

**Zufallstest** (`tests_extern/zufall`), jetzt mit strenger Gegenrechnung (was in 0.1.49 als bekannte Grenze nur gezählt wurde,
muss stimmen), wiederholten Markierungen im Ausfall und dem **Umstieg mitten im Lauf**: Das Schema läuft mit dem alten
Stand an und bekommt 017 und 018 eingespielt, wenn schon Daten, Stufen, komprimierte Blöcke und gelöschte Rohdaten da
sind. Zwei volle Runden. Zweite Runde auf dem Endstand: **65 Läufe, 2.739 simulierte Tage, 19.665.720 Rohzeilen,
752 Prüfpunkte, 23.239.858 Einzelvergleiche, 93.755 Abfragen – keine Abweichung**, darunter 12 Läufe mit Umstieg
(von Schema 16 und von 17). Dieselben 14 Zufallsfolgen gegen den Stand davor (Schema 17): Abweichungen in 14 von 14
Läufen. Gezielte Fälle: 10 von 10, gegen Schema 17 3 von 10 (die drei, die schon 017 behoben hat). Die erste Runde
(50 Läufe) hat an 018 nichts geändert, aber zwei Dinge gezeigt: einen Fehler der Gegenrechnung bei `ltss_kompat`
(korrigiert) und eine Grenze der Stufen bei gleicher Mikrosekunde (siehe README, „Bekannte Grenzen“): In den Stufen
steht als letzter Wert eine der Zahlen, und nach dem Löschen der Rohdaten kommt der Anfangswert des Zeitmittels von
dort (99.718 der Vergleiche in der zweiten Runde sind deshalb gezählt statt streng verglichen). Außerhalb der
Auslegung (db-server 9,5 bis 12 Tage weg, 3 Läufe): `lzs_aufraeumen` hält wie vorgesehen an und löscht nichts.

Beobachtet, nicht geändert (steht unter „Bekannte Grenzen“): `ltss_kompat` kennt keinen Status. Steht in einem Raster
nur eine Ausfall-Markierung, war der Sensor zu Beginn des Rasters aber noch gültig, zeigt die Sicht das Zeitmittel
dieses Anfangs; `werte()` meldet für dasselbe Raster „ausfall“ ohne Wert. Weiter offen: Entitäten, die abwechselnd
Zahlen und Texte liefern (vom Zufallstest nicht erzeugt), und wer ausdrücklich `'15'` oder `'roh'` verlangt, bekommt vor
`start_neu` keine Altdaten.

Sonst:

- **Integration:** `SCHEMA_VERSION_MAX = 18`. Kein anderer Code geändert. Enthält alles aus 0.1.48 und 0.1.49.
- **SQL:** `018_markierungen.sql` (neue Tabelle `ausfall_marke`, neue Funktion `_marken_festschreiben`, fünf Funktionen
  ersetzt: `lzs_aufraeumen`, `_lzs_pruefen_und_grenze`, `_zeitmittel_rechnen`, `_luecken`, `werte`; läuft in einer
  Transaktion, mehrfach einspielbar, festgehaltene Ausfälle bleiben dabei erhalten; bricht ohne 017 ab, ohne etwas zu
  ändern). `993_selbsttest_018.sql` (Tests 60–64, schlagen ohne 018 alle fehl), `980` spielt beides mit, `997` kennt die
  sechs Fassungen. Werden ältere Skripte später noch einmal eingespielt (immer der Reihe nach), danach 017 und 018 als
  letzte noch einmal (997 zeigt es).
- **Tests:** `tests/test_018_pg.py` (7, darunter der ganze Weg mit dem echten `lzs_aufraeumen`, die Gegenprobe mit den
  Fassungen von vor 018 und 018 auf einem Schema, das schon Daten hat); `test_017_pg.py`, `test_016_pg.py` und
  `test_014_luecken_0140.py` an die Liste in `997` angepasst. `tests_extern/zufall`: Gegenrechnung streng (gezählt
  statt verglichen werden nur noch die 15-Minuten-Stufe vor `start_neu` und ein Gleichstand, dessen Rohzeilen schon
  gelöscht sind), wiederholte Markierungen im Ausfall, Umstieg mitten im Lauf (`--umstieg`), Welt ohne Markierungen
  (`--ohne-marker`), `gezielt.py` mit zehn Fällen.
  Suite: 623 bestanden, 5 übersprungen (PostgreSQL 16, TimescaleDB 2.32.1) unter Home Assistant 2026.2 / Python 3.13 und
  2026.10 / Python 3.14; ohne PostgreSQL 405 bestanden, 223 übersprungen. Selbsttest 980: sechsmal „BESTANDEN“.

## 0.1.49 – 2026-12-19 (SQL 017, Schema-Version 17; Integration kennt die neue Nummer, sonst unverändert)

**Zufallstest der Server-Funktionen** (Claude, 19.12.2026, Stand 0.1.48 / Schema 16). Neu: `tests_extern/zufall` – ein
eigener PostgreSQL-16-Cluster mit TimescaleDB 2.32.1 läuft mit **gestellter Uhr** (libfaketime); eine Simulation geht
Schritt für Schritt durch simulierte Wochen: Zufallsdaten (Messwerte, Zähler, Texte, Ausfälle über Fehler-Entität und
über Markierung, Zeiten ohne Home Assistant, Zeiten ohne db-server mit Nachlieferung in komprimierte Chunks, Altdaten-Importe),
alle Jobs zu ihren Zeiten (Verdichten 15/60/Tag, `lzs_zeitmittel`, `lzs_aufraeumen`, `lzs_archiv_tag`, `lieferung_aufraeumen`,
Kompression). An Prüfpunkten wird alles, was der Server liefert, mit einer **zweiten, unabhängigen Rechnung** verglichen:
Stufen, Zeitmittel, `werte()` in allen Stufen und ohne Stufe, `ausfaelle()`, `ausfall_rangliste()`, `ltss_kompat`,
Archiv und seine Tageswerte, und dass nichts zu früh gelöscht wird.
Schlussrunde auf dem Endstand: **44 Läufe, 1.874 simulierte Tage, 10.954.789 Rohzeilen, 542 Prüfpunkte,
15.372.470 Einzelvergleiche, 68.535 Abfragen – keine Abweichung.** Dieselben 12 Zufallsfolgen gegen den Stand davor
(Schema 16): Abweichungen in 12 von 12 Läufen. Dabei: Zeitumstellung im März und im Oktober, Jahreswechsel, Schritt 15 und 60
Minuten, Start auf und neben dem Raster, Datenbank in Europe/Berlin und in UTC, Läufe über 70 Tage. Außerhalb der Auslegung
(db-server 9,5 bis 12 Tage weg, 3 Läufe): `lzs_aufraeumen` hält wie vorgesehen an, löscht nichts und nennt den Befehl zum
Nachrechnen.

Gefunden und behoben (alles in `017_korrekturen.sql`, je mit gezieltem Fall in `tests_extern/zufall/gezielt.py` und
Test in `994_selbsttest_017.sql`; keine der Stellen hat Daten verloren oder verfälscht gespeichert):

- **Zeitmittel 15 min, erster Wert nach langer Ruhe (SQL):** Hat eine Entität keine Rohzeile vor dem Raster – sie ist neu,
  oder ihr letzter Wert ist älter als 10 Tage und damit aus den Rohdaten gelöscht –, holte `_zeitmittel_rechnen` den
  Anfangswert aus der **laufenden** Stunde von `stufe_60`. Die enthält aber schon die Werte des Rasters selbst: der spätere
  Wert galt rückwirkend ab Rasterbeginn. Beispiel: 12 Tage 20,0, um 06:50 auf 21,0, um 06:58 auf 23,0 – das Raster 06:45
  zeigte 21,93 statt 20,93; bei einer neuen Entität deckte es 15 statt 10 Minuten ab. Betroffen war nur dieses eine
  15-Minuten-Raster je Ereignis; Stunde und Tag waren richtig. Jetzt zählen nur Stunden, die vor dem Raster zu Ende sind.
- **Lückenzeile doppelt (SQL):** Endete ein Zeitraum mitten in einer schon festgehaltenen Lücke (HA war aus), lieferte
  `_luecken` sie zweimal – einmal offen, einmal mit ihrem Ende – und `werte(..., 'roh')` gab die Lückenzeile doppelt aus.
  Die Stufen 15/60/Tag waren nicht betroffen.
- **Automatische Stufe vor `start_neu` (SQL):** Rohdaten und die 15-Minuten-Stufe gibt es erst ab `start_neu`. In den
  ersten 10 bzw. 30 Tagen nach dem Start wählte `werte()` sie trotzdem für Zeiträume, die davor beginnen – der Teil vor
  `start_neu` blieb leer bzw. zeigte den Stand von vor dem Zeitraum als „unveraendert“, obwohl das Archiv Stundenwerte
  hat. Jetzt nimmt die Automatik dort die Stundenstufe.

Gefunden und **nicht** geändert (stehen jetzt unter „Bekannte Grenzen“ im README):

- Ausfall-Markierungen im Sensor selbst (Lücken-Modus „NULL“ oder „markieren“) sind mit dem Löschen der Rohdaten nach
  10 Tagen vergessen. Dauert ein Ausfall länger und lag in der Stunde der Markierung noch ein gültiger Wert, zählt das
  Zeitmittel im Raster der Rückkehr (15 min, Stunde, Tag) diesen alten Wert bis zur Rückkehr mit – wie im Modus
  „verwerfen“ bei jedem Ausfall. Ohne Fehler-Entität zeigt `werte()` die Zeit nach der Markierung dann als
  „keine_daten“ oder mit dem alten Wert als „unveraendert“ – je nachdem, ob die Abfrage vor oder nach der Markierung
  beginnt. Eine Lösung bräuchte eine neue Tabelle (Markierungen festhalten wie die Lücken in 015); das ist ein eigener
  Schritt, kein Nachbessern. Ein Versuch, wenigstens den Beginn der Abfrage gleichzuziehen, hat die Tagesstufe
  uneinheitlicher gemacht (sie rechnet in Tagen, der Erstwert in Stunden) und ist wieder herausgenommen.
- Zwei verschiedene Werte derselben Entität in derselben Mikrosekunde (kann Home Assistant nicht liefern): Das
  Zeitmittel nimmt als Anfangswert des nächsten Fensters eine beliebige der beiden Zeilen; bei zwei verschiedenen
  **Texten** bricht `lzs_aufraeumen` für den Tag ab. Der Löschwächter bleibt, wie er ist.
- Tag von `start_neu`: seine Altdaten-Stunden zählen in keinem Tageswert.

Sonst:

- **Integration:** `SCHEMA_VERSION_MAX = 17`. Kein anderer Code geändert. Enthält alles aus 0.1.48.
- **SQL:** `017_korrekturen.sql` (ersetzt drei Funktionen, ändert keine Daten, mehrfach einspielbar), `994_selbsttest_017.sql`
  (Tests 50–52, schlagen ohne 017 alle fehl), `980` spielt beides mit, `997` kennt die neuen Fassungen. Werden ältere
  Skripte später noch einmal eingespielt (immer der Reihe nach), danach 017 als letztes noch einmal (997 zeigt es).
- **Tests:** `tests/test_017_pg.py` (4), `tests/test_016_pg.py::test_997_alle_skripte` angepasst.
  Suite: 616 bestanden, 5 übersprungen (PostgreSQL 16, TimescaleDB 2.32.1) unter Home Assistant 2026.2 / Python 3.13 und
  2026.10 / Python 3.14; ohne PostgreSQL 405 bestanden, 216 übersprungen. Selbsttest 980: fünfmal „BESTANDEN“.
- Schon berechnete Zeitmittel bleiben, wie sie sind. Die letzten Tage lassen sich neu rechnen:
  `SELECT zeitmittel_neu_ab(now() - INTERVAL '9 days');` (nicht nötig – die Abweichung betrifft einzelne 15-Minuten-Raster).

## 0.1.48 – 2026-12-19 (nur Integration, kein neues SQL; Schema-Version bleibt 16)

Prüfung 18./19.12.2026 (Claude, Stand 0.1.47), zwei volle Runden. Neu in dieser Prüfung: ein **Ende-zu-Ende-Dauerlauf**
(echtes Home Assistant, echte Integration, echtes PostgreSQL 16 mit TimescaleDB 2.32.1 und dem vollen Schema; zufällige
Zustände, Netzstörungen über ein Zwischenstück – Port zu, Verbindung hart beendet, Verbindung hängt –, Neuladen,
Zeitsprünge; am Ende muss jeder Wert genau einmal in der DB stehen) und die Testsuite zusätzlich unter
**Home Assistant 2026.10 mit Python 3.14**. Beides hat Fehler gezeigt, die das Lesen des Codes nicht gefunden hatte.

- **Beenden bei hängendem db-server verlor Werte (Integration):** Für eine Lieferung nimmt lzs die Zeilen aus dem Puffer
  und lässt den db-server neue Entitäten und Attributsätze nummerieren. Antwortete der in diesem Moment nicht mehr
  (Verbindung hängt, ohne abzureißen) und wurde HA beendet oder die Integration neu geladen, wartete das Beenden 15 s
  und sicherte dann Puffer und offene Lieferung – die Zeilen dieses einen Takts standen in keinem von beiden und waren
  weg (alles seit dem letzten Versiegeln, also bis zu etwa einer Minute an Werten). Im Dauerlauf: 47 fehlende Werte in
  5 von 80 Läufen. Jetzt gehören diese Zeilen zur Sicherung; meldet sich der db-server nach der Sicherung doch noch, sendet der
  alte Takt nicht mehr (sonst kämen sie nach dem Neustart ein zweites Mal).
- **Laufender Ausfall nach einem Start ohne db-server fehlte (Integration):** Startet HA, während der db-server nicht
  erreichbar ist, weiß lzs noch nicht, ob er Fehler-Entitäten behält (SQL 013), und schreibt in dieser Zeit keine (seit
  0.1.33 so dokumentiert). Blieb ein Sensor danach aber ungültig, kam kein neues Event mehr: Die Fehler-Entität stand
  weiter auf 0 bzw. auf ihrem alten Code, und Ausfall-Liste, Rangliste und Board zeigten den **laufenden** Ausfall
  nicht – bis sich der Sensor wieder änderte oder HA neu startete. Jetzt wird einmal nachgeprüft, sobald der db-server
  erreichbar, der Stand aus der DB bekannt und die Startsperre vorbei ist; Zeitpunkt = seit wann der Sensor so steht,
  frühestens das Ende der Startsperre. Dasselbe, wenn SQL 013 erst bei laufendem HA eingespielt wird. Ausfälle, die
  in der Zeit ohne db-server begannen **und** endeten, fehlen weiterhin. Neuer Zähler `fehler_nachgetragen` am
  Diagnose-Sensor.
- **Lieferlauf konnte ohne Ende hängen (Integration):** asyncpg begrenzt Verbindungsaufbau, Befehle und deren Abbruch,
  nicht aber das Schließen abgelaufener vorbereiteter Anweisungen (rund alle 5 Minuten; dort steht ausdrücklich „kein
  Zeitlimit“). Antwortete der db-server genau in diesem Augenblick nicht mehr, ohne die Verbindung zu beenden, hielt
  der Lieferlauf seine Sperre: keine Lieferung, kein Versiegeln auf die Platte, alle 10 Minuten eine weitere wartende
  Schema-Prüfung – bis die Verbindung von selbst abriss oder HA neu gestartet wurde. Selten (das Zeitfenster ist
  Millisekunden breit), aber dann dauerhaft. Jetzt hat jeder Aufruf am db-server eine Obergrenze von 300 s und endet
  danach wie jeder andere Ausfall (Wartezeit, Versiegeln, neuer Versuch).
- **Fortgesetzter Import wartete falsch auf den Start von HA (Integration):** Die Funktion, die den wartenden Import
  nach dem Start von HA weckt, lief in einem Arbeits-Thread statt in der Ereignisschleife. Es ging meist gut. Im
  asyncio-Debugmodus (HA mit `debug: true`) brach es mit „Non-thread-safe operation“ ab: Der Import blieb auf „wartet:
  Home Assistant startet noch“ stehen und ließ sich nicht mehr abbrechen – Entladen und Beenden warteten auf ihn.
  Gefunden unter HA 2026.10 (dort hing der vorhandene Test). Jetzt als `@callback`; wird der wartende Import
  abgebrochen, meldet er sich wieder ab.
- **Ende der Startsperre ohne Wartezeit direkt (Integration):** Ist keine Startsperre eingestellt (oder sie ist beim
  Start schon vorbei), läuft die Prüfung „wer ist noch ungültig“ jetzt sofort nach dem Startbestand statt über einen
  Timer mit 0 s. Der lief je nach HA-Version erst einen Schleifendurchlauf später; unter HA 2026.10 schlugen deshalb
  wechselnde Tests fehl (ein Sensor, der in diesem Augenblick ausfiel, bekam im Modus „null“ eine zweite Markierung).
- **Tests:** `tests/test_pruefung_0148.py` (13, gegen 0.1.47: 11 rot), zwei neue in `tests/test_einlesen_ha.py` (gegen
  0.1.47: 2 rot); `test_offener_ausfall_am_importende` wartet jetzt auf das Ende der Startsperre (unter HA 2026.10 lief
  es einen Schleifendurchlauf später, der Test räumte zu früh auf – kein Fehler der Integration). Neu
  `tests_extern/e2e/` (Dauerlauf, eigener Cluster nötig, siehe `tests_extern/LIESMICH.txt`).
- Nicht geändert, nur festgehalten: Fällt die Verbindung in den Sekunden zwischen Start und Startbestand aus, kann ein
  Fehlercode zweimal hintereinander in der Fehler-Entität stehen. Die Auswertung auf dem Server fasst das zu einem
  Ausfall zusammen (Spalte `meldungen` zählt eins mehr).

## 0.1.47 – 2026-12-17 (Integration + SQL 016 erneut einspielen; Schema-Version bleibt 16)

Prüfung 17.12.2026 (Claude, Stand 0.1.46). Erstmals gegen PostgreSQL 16 mit **TimescaleDB 2.32.1** geprüft (wie
auf dem db-server; bisher 2.17): alle Tests und der Selbsttest 980 bestehen dort unverändert.

- **Offene Ausfälle bleiben nicht mehr hängen (Integration):** Die Regel „eine 0 geht immer durch“ hatte drei
  Löcher – die Fehler-Entität blieb auf ihrem Code stehen, und Ausfall-Liste, Rangliste und Board zeigten einen
  Ausfall, der endlos weiterlief:
  - Entität **entfernt oder umbenannt**, während sie ausgefallen war (unter dem alten Namen für immer; kam sie
    ohne Neustart gültig zurück, bis zum nächsten HA-Neustart). Jetzt wird der Ausfall beim Entfernen geschlossen.
  - Entität wird gerade **nicht gespeichert** (Sperr-Profil für Werte im Zeitfenster, Ausschluss, „Nie senden“)
    und meldet sich in dieser Zeit wieder gültig: die 0 kam erst mit dem nächsten Wert nach der Pause, bei einem
    Ausschluss nie. Jetzt zur Rückkehr. Ein Ausfall in der Mindestdauer, der in der Pause endet, fällt weg, statt
    danach noch (ohne Ende) geschrieben zu werden.
  - Entität wird **über die Regeln ausgeschlossen**, während sie ausgefallen ist (der übliche Fall: toter
    Sensor): blieb offen, auch über Neustarts. Jetzt wie bei den Ausnahmen (0.1.27) einmal mit 0 geschlossen;
    ein Ausfall, der noch in der Mindestdauer wartet, fällt weg. Nur gerade durch ein Zeitfenster gesperrte
    Entitäten bleiben offen.
  Der Import verhält sich genauso (Rückkehr während einer Wertesperre schließt den Ausfall).
- **Import mit Sperr-Profilen blockierte HA (Integration):** Das Ende einer Sperre wurde bei jedem Zustand
  wieder ab ihrem Beginn Minute für Minute gesucht. Gemessen: ein Sensor mit einem Wert alle 10 s, 7 Tage,
  nächtliche Sperre – 7,1 Mio. Prüfungen statt 65.000 (110-mal so viele), bei einer dauerhaften Sperre noch
  weit mehr, alles in der HA-Hauptschleife. Jetzt je Minute eine Prüfung; Ergebnis unverändert (300
  Zufallsfolgen alt gegen neu verglichen).
- **Import-Zähler nach einem Absturz (Integration):** Der Stand wird zeitversetzt gesichert, meist mitten in
  einem Fenster – in der Datei standen dann die Teilzahlen dieses einen Versuchs statt der Summen.
- **SQL 016 – Job `lzs_archiv_tag` verlor Tageswerte:** Der Job las die Merker, rechnete nach und löschte sie,
  „wenn ihr Text gleich blieb“. Ein Import in denselben Zeitraum ändert den Text nicht: Kamen seine Stunden
  während des Nachrechnens an, waren die Merker weg und `archiv_tag` blieb dort dauerhaft unvollständig; wuchs
  nur das Ende, blieb ein einzelner Merker liegen, den kein Lauf mehr anfasste. Nachgestellt auf TimescaleDB
  2.32.1 (`tests/test_016_nachrechnen_pg.py`: 2 von 3 bzw. 1 von 2 Stunden). Jetzt übernimmt der Job die Merker
  vor dem Rechnen (`archiv_tag_offen_*` → `archiv_tag_arbeit_*`); ein abgebrochener Lauf wird fortgesetzt.
  Selbsttest 996 mit neuem Test 41d, 997 mit neuer Prüfsumme. **016 erneut einspielen**, danach 997.
- **Neu `sql/851_ausfall_schliessen.sql`:** schließt von Hand die offenen Ausfälle genannter Entitäten, die es in HA
  nicht mehr gibt (Altfälle von vor 0.1.47). Fügt je Name höchstens eine 0 hinzu, ändert und löscht nichts.
- Tests: `tests/test_pruefung_0147.py` (15, gegen 0.1.46: 12 rot), `tests/test_016_nachrechnen_pg.py` (3, gegen
  das alte 016: 3 rot). Gesamt 597 bestanden, 5 übersprungen (brauchen den Code von 0.1.38).
- **README:** Import aus dem HA-Recorder (Bedienung, Dienste, Sensor „Import“, Grenzen), TLS-Ampel in der
  Sensor-Tabelle, 016 in der Einrichtung, 851 bei den Werkzeugen; `docs/BETRIEB.md` nennt den Import bei den Altdaten.
  Nachtrag: gültige Schema-Stände beim Update über mehrere Versionen, Zählerstände bei Reset oder Zählertausch.

## 0.1.46 – 2026-12-17 (nur Integration)

- **Import-Vorschau warnt bei Sensoren ohne Recorder:** Speichert lzs Entitäten, die der HA-Recorder nicht
  aufzeichnet (dort ausgeschlossen, oder für die Rohzone kein einziger Zustand), nennt die Vorschau sie
  (`ohne_recorder`, `ohne_recorder_liste`, Hinweis) – für sie kann der Import nichts nachholen. Aufgefallen im
  Praxistest (3 Stunden ausgeschnitten, 143.964 Zeilen identisch zurück; 11.508 Zeilen von 22 Sensoren hatte der
  Recorder nie).
- **Text der gesperrten Zone korrigiert:** Er behauptete „Rohdaten gelöscht“, auch wo sie noch da sind; gesperrt
  ist dort wegen der 7-Tage-Grenze.

## 0.1.45 – 2026-12-16 (Integration + SQL 016; erst Integration, dann SQL)

- **Import aus dem HA-Recorder (Integration, neu):** Dienste `import_vorschau`, `import_starten`,
  `import_abbrechen` und Sensor „Import“ (Stand, Fortschritt, Zähler). Zeitraum `von_bis` / `bis` / `seit` /
  `alles`, Filter `regeln` / `alle` / `nur_auswahl` mit Auswahl und Ausschluss (Muster mit `*`), Quelle Zustände
  oder Langzeitstatistik, Attribute und Fehler-Entitäten wahlweise, „Nie senden“ beachten. Zonen nach Alter
  (Rohdaten / Archiv / gesperrt, siehe README). Verhält sich wie der Betrieb: Lücken-Modus, nur Attribute,
  Profile zu ihrer Zeit samt Nachholen am Fensterende, Startsperre früherer HA-Starts, Mindestdauer und
  Ausnahmen. Abgleich je Zeitpunkt mit DB, Puffer, Warteschlange und Quarantäne (nichts doppelt). Häppchenweise
  im Hintergrund (Zeit außen, damit der Zeitmittel-Job nicht immer wieder von vorn rechnet), Fortsetzen nach
  Neustart (erst nach dem HA-Start und dem Startbestand), Warten bei DB-Ausfall, Wiederholung eines Fensters
  mit dem Stand von vorher, Lieferungs-ID aus dem Inhalt (eine Wiederholung nach einer Teillieferung verliert
  nichts), offene Ausfälle am Importende werden geschlossen oder an den Betrieb übergeben. Attribute liest der
  Import nur, wo sie gebraucht werden. Importstand in der Diagnose.
- **SQL 016 – Archiv-Import:** `import_grenzen()`, `archiv_importieren()` (nur ganze Stunden vor `start_neu`,
  bekannte Entitäten, Vorhandenes bleibt), `import_bestand()` für die Vorschau, Job `lzs_archiv_tag`
  (Tageswerte des Archivs nachrechnen, je Lauf höchstens 31 Tage). Selbsttest `996_selbsttest_016.sql`
  (läuft in `980_selbsttest_probe.sh`), `997_abgleich_skripte.sql` auf 016.
- **TimescaleDB verwirft still neue Zeilen (016, 800):** `INSERT … ON CONFLICT DO NOTHING` in einen
  komprimierten Chunk verwarf (nachgestellt mit TimescaleDB 2.17) auch die neuen Zeilen derselben Anweisung,
  sobald eine davon mit komprimierten Daten kollidierte – ohne Fehler. Vorhandenes wird jetzt vorher
  aussortiert. Betraf auch einen erneuten Lauf von `800_uebernahme_ltss.sql` nach mehr als 30 Tagen
  (neue Entitäten wurden nicht übernommen); Test `tests/test_800_timescale_pg.py`.
- **Selbsttest 015 (999) korrigiert:** Test 30 lag vor `start_neu` und scheiterte auf echter TimescaleDB.
- **Tests:** `997` wird gegen alle Skripte 001–016 geprüft (der 014-Test war seit 0.1.44 veraltet);
  Dienste/Übersetzungen werden abgeglichen.

## 0.1.44 – 2026-12-16 (Integration + SQL 015; erst Integration, dann SQL; server/pg_tls.sh neu installieren)

Prüfung 16.12.2026 (Claude, Stand 0.1.43). Messung auf dem db-server: `werte()` über 30 Tage für
`sensor.gw3000a_outdoor_temperature` 1.792 ms, davon `_luecken` 1.466 ms mit ~46 MB Temp-Dateien.

- **Ausfall ab Neustart wird erfasst (Integration):** Wurde ein Sensor in der Startsperre ungültig und blieb
  es, kam danach kein Event mehr – kein Eintrag in der Fehler-Entität, keine Ausfall-Markierung, kein
  `ausfall_seit`, und `werte()` zeigte tagelang den alten Wert als „unveraendert“. Am Ende der Startsperre
  wird jetzt jeder noch ungültige, gespeicherte Sensor behandelt wie ein Event in diesem Moment (Lücken-Modus,
  Profile, Mindestdauer und Ausnahmen gelten). Ohne Startsperre gleich nach dem HA-Start. Ein offener
  Ausfall aus der DB wird nicht doppelt geschrieben. Zähler `ausfall_nach_startsperre` (Sensor
  „Geschriebene Zeilen“).
- **Lebenszeichen erst, wenn bis „jetzt“ nichts mehr im Puffer liegt (Integration):** Nach einem DB-Ausfall
  mit mindestens zwei Paketen endete die Lieferschleife nach dem letzten Paket; der Puffer ging erst im
  nächsten Takt raus, das Lebenszeichen meldete aber schon „bis hier ist alles da“. Ein Absturz in diesen
  Sekunden hätte Daten ohne sichtbare Lücke verloren.
- **Datenfehler-Pfad abgesichert (Integration):** Scheiterte das Sichern der Quarantäne (Platte voll), brach
  jeder Takt mit einer Ausnahme ab (ohne Versiegeln und Sensor-Update). Jetzt wie beim Zu-alt-Pfad: erst
  sichern, dann austragen; sonst Wartezeit und neuer Versuch.
- **Lieferung ohne TRUNCATE (Integration):** `lzs_eingang` ist durch `ON COMMIT DELETE ROWS` bzw. Rollback
  immer leer; das TRUNCATE legte alle 5 s eine neue Datei an und änderte `pg_class`.
- **Takte stauen sich nicht mehr (Integration):** Läuft noch ein Lieferlauf (DB hängt bis zum Zeitlimit), wird
  der Takt übersprungen statt eingereiht.
- **Kleinere Optimierungen (Integration):** Kennzahlen der Warteschlange (ältester Wert, Zählerstände) je Paket
  zwischengespeichert statt bei jeder Sensor-Meldung über alle Zeilen; „eigene Entität“ zwischengespeichert
  statt je Event eine Registry-Abfrage.
- **SQL 015 – Lücken schnell und dauerhaft:** `_luecken()` wertet „keine_daten“ nur noch über die Lebenszeichen
  aus (Teilindex, ohne Sortierung). In der Simulation mit ~560.000 Protokollzeilen 738 ms → 27 ms, ohne
  Temp-Dateien. Eine einzelne Lieferung mit weiter Spanne (alter Startbestand) überdeckt keine echte Lücke
  mehr. Neue Tabelle `luecke`: `lieferung_aufraeumen` hält jede Lücke fest, bevor es das Protokoll nach
  30 Tagen löscht – vorher wurde eine HA-Auszeit nach 30 Tagen zu „unveraendert“. Selbsttest
  `999_selbsttest_015.sql` (läuft in `980_selbsttest_probe.sh`), Simulation `tools/sim015/sim.py`
  (18 Szenarien, gegen 014: 3 rot), `997_abgleich_skripte.sql` auf 015 aktualisiert.
- **server/pg_tls.sh merkt sich die Servernamen:** `PG_TLS_SAN` galt nur in dem Lauf, in dem es gesetzt war.
  Die tägliche Rotation per Cron erzeugte neue Reserven mit den Standardnamen (`db-server`, `127.0.0.1`).
  Mit „Prüfen (CA + Name)“ und der Server-IP in HA rückte ab der zweiten Rotation ein Zertifikat ohne diese
  IP nach, und HA lehnte den Server ab. Jetzt merkt sich `einrichten` die Namen; Anlagen von vor 0.1.44
  übernehmen sie aus dem aktiven Zertifikat. `status` zeigt die Namen von aktivem Zertifikat, Reserve und
  künftigen Zertifikaten. Neu installieren: `sudo install -m 755 server/pg_tls.sh /usr/local/sbin/pg_tls.sh`;
  eine schon falsch erzeugte Reserve danach mit `sudo rm -rf /root/pg-ca/reserve && sudo pg_tls.sh rotieren`
  neu erzeugen lassen (rotiert nur, wenn fällig). Test: `tests/test_pg_tls_0144.py` (gegen 0.1.43: 2 rot).
- **README:** eigener Abschnitt zur Verschlüsselung Schritt für Schritt (CA nach HA, `hostssl`, CA-Schlüssel
  sichern), 015 in der Einrichtungsschleife.
- Tests: `tests/test_pruefung_0144.py` (11, gegen 0.1.43: 9 rot, einer hängt – genau der Stau aus Punkt D),
  `tests/test_db_pg.py::test_eingang_ohne_truncate_immer_leer`.

## 0.1.43 – 2026-12-15 (nur Integration, kein SQL)

Nachprüfung 15.12.2026 (unabhängige KI-Prüfung, Stand 0.1.42): ein mittlerer Befund zur Integration.

- **Altlieferungen ohne Entitätsnamen nach einem DB-Wechsel gesperrt:** Lieferungen, die noch vor 0.1.42
  gesichert wurden, kennen die Bedeutung ihrer Nummern nicht und wurden nach einem Wechsel der DB ungeprüft
  gesendet (ein alter Gaswert landete unter Wasser). Die Sicherung merkt sich jetzt das Ziel
  (Server:Port/DB/Schema, ohne Zugangsdaten). Ist es beim nächsten Start ein anderes, kommen solche
  Lieferungen gesperrt in die Quarantäne – mit Hinweis im Log und am Quarantäne-Eintrag; auch
  `quarantaene_wiederholen` sendet sie nicht. Gleiches Ziel: unverändert. Test:
  `tests/test_zielwechsel_nachtest_0141.py` (gegen 0.1.42: rot).

## 0.1.42 – 2026-12-15 (Integration; server/pg_tls.sh neu installieren; kein SQL)

Punkt 5 der Reihenfolge vom 14.12.: Registeridentität und pg_tls-Feinschliff.

- **Nach einem DB-Wechsel landen Werte nicht mehr unter der falschen Entität (Integration):** Eine
  offene Lieferung trägt DB-Nummern. Nach Reconfigure auf eine andere DB, in der dieselbe Nummer etwas
  anderes bedeutet, kam ein offener Gaswert 123,4 als Wasser an. Jede Lieferung führt jetzt mit, was ihre
  Nummern bedeuten (entity_id, Einheit, Art; Attributsätze mit Hash und Inhalt). Vor jedem Senden – auch
  beim manuellen Quarantäne-Wiederholen – werden die Nummern im aktuellen Register nachgeschlagen, fehlende
  dort angelegt und nur bei Abweichung umgeschrieben (Warnung im Log, Zähler `zielwechsel_umgeschrieben`).
  Lieferungen, die noch vor 0.1.42 gesichert wurden, haben diese Angaben nicht: Für die gilt weiter
  **nicht mit Rückstand auf eine andere DB umstellen**. Test: `tests/test_zielwechsel_nachtest_0141.py`
  (Nachtest der Prüfung auf Sollverhalten umgestellt, gegen 0.1.41: 2/2 rot).
- **server/pg_tls.sh:** Rotation nur, wenn das aktive Paar gesichert ist (sonst `fehler_sicherung`, nichts
  geändert – vorher wurde ein Fehler beim Sichern verschluckt). Der Rückweg nach gescheiterter Rotation wird
  geprüft wie der Hinweg (`fehler_rueckweg`, Sicherung bleibt liegen). Der Startschutz prüft erst unter der
  Sperre (vorher davor: ein inzwischen repariertes Paar wurde trotzdem durch die Reserve ersetzt). Fehlende
  Reserve hat eigene Zustände (`ok_ohne_reserve`, `startschutz_ohne_reserve`). Das Skript lässt sich für
  Tests laden (`source`), ohne etwas auszuführen. Test: `tests/test_pg_tls_0141.py` mit echtem openssl
  (7 Fälle, gegen 0.1.41: 4 rot). Installieren:
  `sudo install -m 755 server/pg_tls.sh /usr/local/sbin/pg_tls.sh`

## 0.1.41 – 2026-12-15 (nur Integration, kein SQL)

Puffer/Pakete grundsätzlich (Punkt 4 der Reihenfolge vom 14.12.): Nichts wird gelöscht oder abgelöst,
bevor jede Teilmenge dauerhaft gesichert oder von der DB bestätigt ist. Nachtest der Prüfung
(`tests/test_queue_nachtest_0141.py`, übernommen aus qaqueue): 19/19 grün, gegen 0.1.40: 14 rot. Die vier
echten 0.1.38-Übergänge laufen nur mit dem 0.1.38-Code daneben und werden sonst übersprungen.

- **Paketdatei erst nach gesicherter Quarantäne löschen:** Scheiterte die Sicherung des zu alten Teils
  eines Pakets, galt er beim nächsten Takt als gesichert (er stand ja im Speicher) und die Datei wurde
  gelöscht – der alte Teil war nach einem Neustart weg. Jetzt bleibt das Paket liegen, bis die
  Quarantäne auf der Platte steht.
- **Geretteter Rest behält seine feste ID:** Konnte der Rest beim Offline-Start nicht versiegelt werden,
  ging er mit neuen Zeilen unter neuer ID raus und kam nach einem Neustart aus der alten Sicherung ein
  zweites Mal (51, 52, 51). Er wird jetzt als eigene Lieferung mit seiner ID geliefert, sein zu alter
  Teil kommt unter einer daraus abgeleiteten ID in die Quarantäne (Paket- und Online-Weg gleich).
- **Rest nur im Speicher gehört in jede Sicherung:** Die Quarantäne-Sicherung beim Start oder die
  Sicherung nach einer bestätigten Nachlieferung ersetzte den einzigen vollständigen Stand – der frische
  Teil (72) bzw. ein wegen Registerausfall noch loser Wert (62) war nach einem Neustart weg.
- **Start scheitert nicht mehr an einer Sicherung:** Lag das Paket schon auf der Platte und scheiterte nur
  das Umschreiben der Sicherung, brach 0.1.39/0.1.40 den Start ab (Regression 0.1.39). Jetzt startet die
  Integration offline weiter und holt die Sicherung nach.
- **Gescheiterte Sicherung wird immer nachgeholt** (z. B. nach dem Dienst quarantaene_wiederholen) –
  vorher blieb auf der Platte der alte Stand, nach Neustart lagen schon gelieferte Werte wieder in der
  Quarantäne. Eine zu alte Nachlieferung kommt bei Wiederholungen nur einmal in die Quarantäne (vorher
  drei Einträge derselben ID).
- **Leere Wiederverbindung:** Nach dem Offline-Start setzt die gelungene Verbindung die Fehlerfolge
  zurück – vorher blieben Startbestand und Lebenszeichen gesperrt, bis die erste echte Lieferung kam.
- **Rest-ID enthält die Quelle (Eintrag):** Zwei unabhängige Schreiber mit zufällig gleichem Rest sind
  zwei Lieferungen. Ein Paket aus 0.1.39 mit der alten ID wird erkannt und weiterverwendet.

Offen: Register-Identität bei Reconfigure (bis dahin nie mit Rückstand auf eine andere DB umstellen),
pg_tls-Feinschliff.

## 0.1.40 – 2026-12-15 (Integration; 014 erneut einspielen, danach 997; neu: logbuch_002)

Nachprüfung 14.12.2026 (zwei unabhängige KI-Prüfungen). Jeder Befund zuerst als Test reproduziert (schlägt gegen 0.1.39
fehl), dann behoben, Gegenprobe gelaufen.

- **SQL 014 `_luecken` – Ausfallanzeige je nach Fensterbeginn verschieden (SQL, Regression 0.1.39):**
  Meldeten zwei Fehlernamen derselben Basis-ID zur selben Zeit 0 und 2, wählte `LIMIT 1` zufällig –
  dieselben zwei Stunden kamen je nach Fensterbeginn als „ausfall“ oder „unveraendert“. Jetzt gilt fest
  „Ausfall vor wieder gültig“, im Zustand vor dem Zeitraum genauso wie im Zeitraum. Dazu werden die
  Fehler-Entitäten **aller** Namen der Basis-ID gesucht (kanonisch, jeder Alias, übergebener Name; auch
  ein Fehlername, der nur noch als Alias existiert) – eine Fehlerreihe unter einem früheren Namen
  fehlte vorher über den neuen Namen. Test: `tests/test_014_luecken_0140.py` (gegen 0.1.39: 4 von 5 rot).
- **997 kannte die neue `_luecken`-Fassung nicht** (erwartete noch den md5 von 0.1.38): Beide
  Sollwertlisten aktualisiert; Test vergleicht jetzt mit dem tatsächlich eingespielten Funktionstext.
- **Index-Logbuch beim normalen HA-Stopp (Integration):** Nur das Entladen schloss das Logbuch ab; beim
  normalen Stopp gingen offene Einträge verloren (online wie offline), ebenso ein Eintrag, den erst der
  letzte Lieferlauf erzeugt (Neuaufnahme). Jetzt schließt der Schreiber das Logbuch nach seinem letzten
  Lieferlauf ab (im `finally`, auch bei Fehler/Zeitlimit); beim Entladen dieselbe Reihenfolge. Mehrfacher
  Abschluss wartet auf denselben Lauf. Offline wird jede neue Änderung im nächsten Takt gesichert, nicht
  erst beim fälligen Verbindungsversuch. Abnahme: Lebenszyklus-Test `--strict` 10/10 (0.1.39: 4 Verluste).
- **Index-Logbuch: Überlauf, Doppeleinträge, Gesamtzahl (Integration + `logbuch_002`):** Jeder Eintrag
  hat eine feste Ereignis-ID (wandert mit in die Sicherung; alte Sicherungen bekommen eine aus dem
  Inhalt abgeleitete). Bestätigt wird nach ID statt nach Anzahl, und während des Schreibens wird nicht
  gekürzt (vorher ging bei 10.000 + 1 der neue Eintrag verloren). Ein Fehler erst bei der Rückgabe der
  Verbindung nach dem Commit gilt als geschrieben. Mit `logbuch_002` schreibt die Integration
  doppelsicher (`ON CONFLICT (ereignis) DO NOTHING`) – auch nach Neustart mit älterer Sicherung. Ohne
  002 läuft alles wie bisher, nur ohne diesen Doppelschutz. Scheitert das Zählen, wird es im nächsten
  Takt wiederholt (Attribut `gesamt_veraltet`). Tests: `tests/test_logbuch_0140.py` (gegen 0.1.39: 5/5
  rot), echter PostgreSQL `tests_extern/test_logbuch_qapg.py` 14/14 (0.1.39: 6 rot).

Bewusst nicht in dieser Runde (eigene Runde, Reihenfolge 14.12.): Puffer/Pakete grundsätzlich
(Paketdatei/Snapshot erst nach dauerhafter Sicherung aller Teilmengen ablösen – Nachtest
`test_queue_review116.py` reproduziert: 15 von 20 Fällen rot, unverändert gegenüber 0.1.39),
Register-Identität bei Reconfigure (bis dahin: **nie mit Rückstand auf eine andere DB umstellen**),
pg_tls-Feinschliff.

## 0.1.39 – 2026-12-14 (Integration; 014 erneut einspielen; server/pg_tls.sh)

Prüfrunde 7 (14.12.2026, abends, zwei unabhängige KI-Prüfungen). Jeder Befund mit einem Test, der
gegen 0.1.38 fehlschlägt (Gegenprobe jeweils gelaufen).

- **Messwert verloren bei Quarantäne-Fehler (Integration):** Lag im Puffer eine zu alte Zeile
  neben einer frischen und scheiterte die Sicherung der Quarantäne, war die frische Zeile weg
  (weder Puffer noch offene Lieferung). Jetzt wird die frische Lieferung zuerst übernommen, die
  alte Zeile bleibt in der Quarantäne im Speicher, die Sicherung wird im nächsten Takt nachgeholt.
- **Doppelte Lieferung nach Offline-Start (Integration):** Beim Beenden gerettete lose Zeilen
  wurden nach der Wiederverbindung geliefert, blieben aber lose in der Sicherung; ein zweiter Start
  ohne geordnetes Beenden lieferte sie unter neuer ID erneut. Jetzt werden sie beim Offline-Start
  sofort mit fester, aus dem Inhalt abgeleiteter ID versiegelt; auch der Online-Start nutzt diese
  ID. Die DB erkennt eine Wiederholung dadurch sicher als schon erhalten – auch wenn der Absturz
  genau zwischen Versiegeln und Sichern kommt.
- **Sicherung „vorgemerkt“ ≠ „gesichert“ (Integration):** Scheiterte beim Versiegeln die Sicherung
  der offenen Lieferung, galt sie trotzdem als vorgemerkt und wurde nie erneut gesichert. Jetzt
  bleibt ein Merker gesetzt, bis eine Sicherung gelingt; jeder Takt versucht es erneut.
- **SQL 014 – Ausfälle über Alias (SQL):** Über einen Alias kamen Ausfall-Raster als
  „unveraendert“, weil die Fehler-Entität unter dem übergebenen statt dem kanonischen Namen gesucht
  wurde. `_luecken()` sucht jetzt über den kanonischen Namen (und weiter über den übergebenen).
  014 einfach erneut einspielen (Schema-Version bleibt 14).
- **Index-Logbuch doppelt (Integration):** Scheiterte nur das Zählen nach dem bestätigten
  Schreiben, blieb der Eintrag offen und wurde ein zweites Mal geschrieben. Jetzt wird nach dem
  Commit sofort entfernt; das Zählen ist nur noch Anzeige.
- **TLS-Ampel (Integration):** Grün nur mit vollständigen Angaben. Fehlende Restlaufzeit,
  fehlende TLS-Version oder ein Lesefehler beim Zertifikat sind gelb (vorher grün).
- **server/pg_tls.sh:** Startschutz löscht die Reserve nur, wenn sie nachweislich eingesetzt ist
  (vorher auch bei Fehlschlag); Schreibfehler beim Erzeugen eines Paares werden erkannt; eine
  gescheiterte Einrichtung stellt auch die bisherigen Zertifikatsdateien wieder her; Sperre per
  `flock` gegen parallele Läufe (Test mit der alten Fassung: zwei gleichzeitige Rotationen
  scheiterten beide). Alle vier gegen PostgreSQL 16 nachgestellt, alt/neu verglichen.
- **Tests/Pakete:** `test_pufferfaelle_0139.py` (4), `test_logbuch_0139.py`, Alias-Test in
  `test_014_pg.py`, Ampel-Fälle ergänzt; `board/test_lzs_ausfaelle.js` lädt
  `lzs-ausfaelle-modul.js` (vorher fehlende `neu_modul.js`); Zip mit Ausführungsrechten für
  Skripte und ohne Caches. Lauf: 327 bestanden mit PostgreSQL 16 (`LZS_PG_LOKAL=1`), Board-Tests
  alle OK.
- **Offen (bewusst nicht in diesem Rutsch):** Speicherbedarf der Warteschlange beim Start (alle
  Pakete im Speicher, bekannt seit 0.1.37) – eigene Entscheidung.


## 0.1.38 – 2026-12-14 (Integration; Server-Skript server/pg_tls.sh)

TLS-Ampel und rollende Zertifikate für die Verbindung zum db-server.

- **TLS-Ampel (Integration):** neuer Sensor „TLS-Ampel“ (`gruen`/`gelb`/`rot`, Enum), alle
  10 min mit dem DB-Zustand geprüft. Grün nur bei geprüftem Zertifikat (`pruefen_ca`/
  `pruefen_voll`), TLS 1.3 und mehr als 30 Tagen Restlaufzeit; gelb bei „bevorzugt“/
  „erzwungen“, TLS 1.2, Restlaufzeit < 30 Tage oder nicht abfragbarem Stand; rot ohne
  Verbindung oder unverschlüsselt. Attribute: Grund, Modus, TLS-Version, Cipher,
  Zertifikat-Nr. (aus `OU=Zertifikat N`), CN, Aussteller, gültig bis, Resttage, Fingerprint.
  Version/Cipher meldet der Server (`pg_stat_ssl`), das Zertifikat liest die Integration aus
  ihrer eigenen TLS-Sitzung. Nach einer Rotation zeigt die Ampel das neue Zertifikat, sobald
  der Pool die Verbindung erneuert (spätestens beim HA-Neustart).
- **Robust:** Die TLS-Abfrage läuft komplett im Schutzblock; ein Fehler setzt nur die Ampel
  auf gelb, nie die Einrichtung oder Lieferung (erster Entwurf brach mit einer DB-Attrappe ohne
  `verbunden` die Einrichtung ab – von den Tests gefunden).
- **Diagnose:** `tls_stand` in den Diagnosedaten.
- **server/pg_tls.sh (neu):** rollende Serverzertifikate für PostgreSQL – eigene CA (200 Jahre),
  aktives Zertifikat (60 Tage) + Reserve (120 Tage), Rotation alle 10 Tage per Cron (04:15) mit
  Selbsttest (`openssl s_client -starttls postgres` gegen die CA) und Rückfall aufs alte
  Zertifikat, Startschutz als `ExecStartPre` (setzt bei defektem Zertifikat die Reserve ein,
  blockiert den Start nie). Befehle: `pruefen`, `einrichten`, `rotieren [--jetzt]`,
  `startcheck`, `status`. Auf dem db-server eingerichtet am 14.12.2026.
- **Tests:** `tests/test_tls_ampel_0138.py` (11 Prüfungen; Gegenprobe: Schwelle `<=` statt `<`
  wird erkannt), Sensoranzahl in `test_integration.py` 13 → 14.

## 0.1.37 – 2026-12-13 (nur Integration)

Prüfrunde 6 (13.12.2026, abends).

- **Warteschlange beim Start (Speicher):** Die Paketdateien wurden erst alle eingelesen und dann
  geparst – bei großem Rückstand lagen alle JSON-Texte neben den Paketen im Speicher. Jetzt Datei
  für Datei (Probe: 12 Dateien, 96.000 Zeilen, 9,4 MB: Spitze 40,8 → 32,2 MB). Bleibt: Die
  Warteschlange hält alle Zeilen im Arbeitsspeicher, etwa das Dreifache der Dateigröße.
- **Tests:** PG-Schranke erkennt `lzs_test_*` per regulärem Ausdruck statt LIKE mit Escape;
  `test_beenden.py` ohne RuntimeWarnings (echte Coroutine-Attrappe).

## 0.1.36 – 2026-12-13 (Integration; 014 erneut einspielen; Board v1.3)

Befunde der Prüfrunden 4 und 5 (13.12.2026), am Code nachvollzogen und je mit einem Test, der
gegen 0.1.35 fehlschlägt. 014 einfach erneut einspielen (Schema-Version bleibt 14), danach zeigt
997 `werte` und `_luecken` „gleich“.

- **PG-Tests ohne Freigabe (Tests):** Acht `*_pg.py`-Dateien liefen ohne `LZS_PG_HOST` los und
  legten/löschten über `runuser -u postgres psql` Datenbanken und Rollen am lokalen Cluster an.
  Jetzt nur mit `LZS_PG_LOKAL=1`. Neu: Schranke vor dem ersten Test – ein freigegebener Cluster
  mit fremden Datenbanken (z. B. `homeassistant`) bricht den Lauf ab, bevor etwas geändert wird.
- **TLS-Tests hinterließen `ssl = off` (Tests):** Der vorherige ALTER-SYSTEM-Stand wird nach den
  Tests wiederhergestellt (oder zurückgesetzt).
- **Warteschlange kürzen bei Schreibfehler (Integration):** `ersetzen()` änderte das Paket im
  Speicher, bevor die gekürzte Datei geschrieben war; bei voller Platte wurde später das gekürzte
  Paket ausgeliefert und die vollständige Datei gelöscht – ungezählt. Jetzt erst schreiben.
- **Unlesbare Dateien zählen zur Größe (Integration):** gegen die MB-Grenze, in der Diagnose
  (`unlesbar_bytes`) und in der Meldung „Warteschlange über … MB“.
- **max_punkte (014):** Im Rohpfad zählen die zusätzlichen Lückenzeilen mit – vorher konnte
  `werte()` mehr Zeilen liefern als `max_punkte`.
- **Leere `schema_version` (008–011, 013, 014, 800):** `max(version)` ist dann NULL, die Prüfung
  „Vorgänger eingespielt?“ griff nicht. Jetzt `coalesce(…, 0)`.
- **Board v1.3 (`energie-atlas-lzs`):** Eine Regeländerung während des Tippens blieb unsichtbar,
  bis sich die Regeln erneut änderten – jetzt beim nächsten HA-Update. „Abbrechen“ während des
  Speicherns eines Profils warf intern einen Fehler (Profil war gespeichert).

## 0.1.35 – 2026-12-13 (Integration + 014 erneut einspielen)

Befunde aus der Prüfung vom 13.12.2026. Reihenfolge zur Integration egal; 014 einfach
erneut einspielen (Schema-Version bleibt 14), danach zeigt 997 `_luecken` wieder „gleich“.

- **Falsche Datenlücken bei ruhigen Sensoren (014, Integration):** `_luecken()` wertete
  jede Pause über 5 min im Lieferprotokoll als `keine_daten`. Die Integration liefert aber
  nur bei Zustandsänderungen: Ein unveränderter Sensor erschien nach einer einzigen
  Lieferung als `wert, keine_daten, keine_daten, …`, obwohl der letzte Wert galt.
  - Integration: **Lebenszeichen** – mindestens jede Minute eine Zeile ohne Datensätze im
    Lieferprotokoll (`zeilen_soll = 0`, `von` = Ende der vorigen, `bis` = jetzt). Erst nach
    der Startsperre, nur ohne ausstehende Nachlieferungen/Warteschlange, beim Beenden ein
    letztes. Ein Fehler beim Lebenszeichen zählt nicht als Lieferfehler. Nach einem
    DB-Ausfall deckt das erste Lebenszeichen die ganze Zeit ab (solange HA lief).
  - 014: Lücke im Protokoll zählt nur, wenn direkt davor (≤ 10 min) ein Lebenszeichen
    steht. Ohne Lebenszeichen (Altdaten, ältere Integration) gilt die Zeit als
    `unveraendert`. Echte Ausfälle und belegte Lücken bleiben. `lieferung_24h` zählt
    Lebenszeichen nicht; neuer Teilindex `lieferung_lebenszeichen`.
- **Performance `_luecken()`:** las für Ausfall-Markierungen alle Rohdaten der Entität bis
  `p_bis` (ohne Untergrenze). Jetzt je Quelle nur der jüngste Zustand vor `p_von` plus die
  Ereignisse im Zeitraum. Lokal (PostgreSQL 16, 600.000 Rohzeilen, Fenster 2 h):
  269 ms → 29 ms je Aufruf; Ausfall-Ergebnis in 60 Zufallsfenstern identisch zur alten Fassung.
- **TLS prüft die Serveridentität (Integration):** neue Modi „Prüfen (CA)“ (`verify-ca`) und
  „Prüfen (CA + Name)“ (`verify-full`) mit optionaler CA-Datei (PEM, relativ zum
  HA-Konfigurationsordner oder absolut; leer = Systemzertifikate). Kein Rückfall auf
  unverschlüsselt. „Bevorzugt“/„Erzwungen“ unverändert (verschlüsselt, Server nicht
  geprüft) – bestehende Einträge behalten ihr Verhalten. Einrichtungsdialog mit eigenen
  Fehlern „CA-Datei …“ und „Serverzertifikat abgelehnt“; Diagnose: `ssl_modus`,
  `ssl_ca_gesetzt`, `zertifikat_geprueft`, `servername_geprueft` (vorher immer false).
- **Warteschlange:** `json.dumps()` der Pakete läuft im Executor statt in der HA-Hauptschleife.
- **Doku:** README-Einrichtung auf 001–014 mit Versionstabelle, SSL-Abschnitt, Lebenszeichen;
  Hinweistexte im Einrichtungsdialog nennen 001–014 statt 001–004.
- Tests: `test_lebenszeichen_0135.py` (6), `test_ssl_0135.py` (7), `test_014_pg.py` (+5,
  Hilfsfunktion schreibt jetzt Lebenszeichen), `test_db_pg.py` (+4 echte TLS-Handshakes,
  braucht `LZS_PG_SSL_CA`/`LZS_PG_SSL_NAME`), `test_warteschlange_0135.py`.

## 0.1.34 – 2026-12-13 (nur Integration)

- Einrichten scheitert **nach** erfolgreichem Start des Schreibers (z. B. Plattform-Setup):
  jetzt wie beim Entladen gestoppt (letzter Lieferversuch + Sicherung). Vorher nur
  abgemeldet – Werte aus diesem Zeitfenster lagen nur im Speicher und gingen verloren.
- Warteschlange: eine unlesbare Datei bricht das Laden nicht mehr ab (steht in der Diagnose
  unter `warteschlange.unlesbar`); Schreibfehler hinterlässt keine halbe `.tmp`-Datei;
  nach einem Schreibfehler 60 s Pause statt neuer Versuch bei jedem Takt.
- Diagnose: Host/Benutzer/DB/Logbuch-DB auch in Fehlertexten geschwärzt; neu
  `warteschlange`, `offline`, `zertifikat_geprueft`; Download auch für nicht geladene Einträge.

## 0.1.33 (HA-Start ohne db-server; kein neues SQL)

- Einrichtung: keine feste IP-Adresse mehr als Vorgabe im Feld „Server“.
- SQL 842 legt keine Beispiel-Ausnahmen mehr an (die Liste wird in HA gepflegt).
- Ist der db-server beim Start nicht erreichbar, startet die Integration "offline"
  statt nicht zu laden: sie puffert, versiegelt nach 60 s auf die Platte (wie 0.1.31)
  und versucht die Verbindung mit wachsendem Abstand. Erst wenn Verbindung UND
  Schema-Prüfung passen, wird das Register geladen und alles genau einmal nachgeliefert.
- Beim letzten Beenden gesicherter Puffer bleibt auch bei Offline-Start erhalten.
- Erreichbar, aber Schema passt nicht: wie bisher nicht laden (Reparatur-Meldung).
  Passt das Schema erst beim Nachholen nicht, bleibt die Lieferung gesperrt (zu_neu usw.).
- Schema-Status: neuer Zustand "offline"; Attribut schema_version_server (die auf dem
  Server gelesene Version, auch wenn sie nicht passt); liefern_angehalten auch offline.
- Offline keine Fehler-Entitäten (#f1g): die Schema-Version ist da noch unbekannt.
Tests: 414 bestanden (inkl. PostgreSQL), neu test_offline_0133.py (6); 7 Gegenproben greifen.
Geändert: 2 alte Tests erwarteten beim Start ohne Register SETUP_RETRY, jetzt Offline-Start.

## 0.1.32 + SQL 014 (werte() mit max_punkte und sichtbaren Lücken)

- Integration: kennt Schema-Version 14 (sonst keine Änderung). REIHENFOLGE: erst 0.1.32,
  dann 014 einspielen – andersherum würde die Integration (Grenze 13) nicht mehr schreiben.
- 014: werte(entity, von, bis, stufe DEFAULT NULL, max_punkte DEFAULT NULL)
  -> zeit, wert, text_wert, status. Alte Aufrufe (3/4 Parameter) laufen unverändert.
  max_punkte: feinste Stufe, die höchstens so viele Punkte liefert (roh, 15, 60, Tag).
  Stufen liefern jedes Raster bis jetzt, mit Status:
    wert / unveraendert (kein Wechsel: der letzte Wert gilt weiter, keine Interpolation) /
    ausfall (Fehler-Entität, Ausfall-Markierung oder Raster nur mit Ausfällen; Wert NULL) /
    keine_daten (Lücke im Lieferprotokoll, 30 Tage; oder noch kein Wert bekannt; Wert NULL).
  Rohdaten: dazu je Lücke eine NULL-Zeile an ihrem Beginn. Index lieferung(von) neu.
- 980 spielt nach 990 jetzt 012–014 ein und führt den neuen Selbsttest 998 aus.
  990 unverändert. 997 kennt werte()/_luecken aus 014.
Tests: lokal gegen PostgreSQL (Stufen als Views nachgebildet) 12 neue Tests für 014,
11 Gegenproben; Integration: Schema 14 wird angenommen (Gegenprobe: Grenze 13 -> Fehler).

Server-Skripte vom 10.12.2026 (unabhängig von der Integration):
- 844: _ausfaelle_alle() liest je Sensor erst ab der letzten Rückmeldung vor Fensterbeginn,
  fehler_board() rechnet einmal statt dreimal; vergleicht alt/neu in der Transaktion.
- 845: fehler_board() alle 5 min vorausgerechnet (Job fehler_board_rechnen), Lesen ~1 ms,
  älter als 15 min -> live. Neue Spalte berechnet.
- 860: public.job_waechter() – fehlgeschlagene/überfällige/hängende Timescale-Jobs einer DB,
  pausierte zählen nicht (z. B. als SQL-Sensor in HA).
- 870: Restore-Test – letzten lzs-Dump in eine Wegwerf-DB einspielen (seriell), 11 Stichproben
  gegen die laufende DB, Ergebnis in public.restore_test, Wegwerf-DB löschen. Gegenprobe: GEGENPROBE=1.

## 0.1.31 (Warteschlange auf der HA-Platte bei DB-Ausfall; kein neues SQL)

- Ist der db-server nicht erreichbar (oder das Schema gesperrt), wird der Puffer nach 60 s
  und danach etwa jede Minute (oder ab 20.000 Zeilen) zu einem Paket mit fester UUID
  versiegelt und als eigene Datei unter .storage/<domain>_<eintrag>_warteschlange/
  abgelegt (atomar, fsync). Kurze Ausfälle (< 60 s) kommen nie auf die Platte.
- Geliefert wird jedes Paket unter seiner UUID; die Datei wird erst nach Bestätigung
  gelöscht. Liegt sie nach Absturz noch, erkennt die DB die UUID: keine Doppelten.
  Pakete überleben einen HA-Neustart. Ein zu alter Teil (> 8 Tage) geht unter einer
  festen, abgeleiteten ID einmal in die Quarantäne.
- Nachsenden: mit Rückstand bis zu 25 Lieferungen bzw. 3 s je Takt (sonst 2).
- Grenze in MB (Konfigurieren > Allgemein, Vorgabe 100 MB): zuerst Momentanwerte der
  ältesten Pakete ausdünnen (je Entität und Minute der letzte Wert, Attributsatz wandert
  mit), dann Momentanwerte ganz verwerfen. Zählerstände, Ausfall-Markierungen und
  Fehler-Entitäten werden nie verworfen. Jedes Verwerfen wird gezählt und gemeldet.
- Neuer Sensor "Werte in Warteschlange" (alles noch nicht Gelieferte): Attribute
  davon_zaehler, auf_platte_zeilen, auf_platte_mb, pakete, grenze_mb, aeltester_wert,
  verworfen_momentanwerte, unlesbare_dateien.
- Bekannte Grenze: Startet HA neu, während der db-server weg ist,
  lädt die Integration nicht (wie bisher) und puffert bis zur Rückkehr nichts.
  -> behoben in 0.1.33.
Tests: 380 bestanden (inkl. PostgreSQL). Gegenproben: 12 neue, 13 aus 0.1.30 weiter gültig.

## 0.1.30 (Schema-Versionsprüfung; kein neues SQL)

- Geprüft wird nicht nur die Nummer in schema_version, sondern auch, ob die Tabellen,
  Funktionen und Spalten da sind, ohne die nicht geschrieben werden darf (gestaffelt nach
  Version, z. B. letzter_wert.ausfall_seit ab 5, roh_behalten/ausfaelle() ab 13). Gesucht
  wird genau im eingestellten Schema (eine gleichnamige Funktion in public zählt nicht).
- Beim Start wie bisher: passt es nicht, lädt die Integration nicht. Neu: Reparatur-Meldung
  in HA (Einstellungen > Reparaturen) mit Grund; zu alt / zu neu / unvollständig getrennt.
- Neu im Betrieb: Prüfung alle 10 min. Passt es nicht mehr, wird nichts mehr geliefert
  (auch nicht beim Beenden, auch nicht der Quarantäne-Dienst); Werte bleiben im Puffer,
  beim Beenden gesichert. Passt es wieder, läuft die Lieferung von selbst weiter und die
  Meldung verschwindet. db-server nicht erreichbar zählt nicht als Schemafehler.
- SQL 843 (Board, ohne Schema-Stand) wird erkannt: fehlt es, kein Abgleich der Ausfall-
  Ausnahmen (statt alle 10 min gegen die fehlende Funktion zu laufen), Hinweis im Sensor.
- Neuer Sensor "Schema-Status" (Diagnose): ok | zu_alt | zu_neu | unvollstaendig | fehlt |
  leer; Attribute liefern_angehalten, schema_version, fehlt, meldung, hinweis, sql_843.
Tests: 368 bestanden (inkl. PostgreSQL; die PostgreSQL-Grundtests aus dem Prüfpaket 0.1.19
wieder aufgenommen). Gegenproben: 13, jede Korrektur einzeln entfernt -> Test schlägt fehl.

## 0.1.29

Profile (kein neues SQL). Ein Profil hat Prio (1 = höchste, jede nur einmal), Art
(Sperre/Freigabe), Bereich (Werte/Attribute/Fehler), Wann (immer oder Zeitfenster mit Beginn/Ende
je Uhrzeit oder Sonnenauf-/-untergang ± Minuten, über Mitternacht möglich), Mindestdauer (nur
Sperre + Fehler: Ausfall erst ab x s, dann mit dem ursprünglichen Zeitpunkt, kürzere fallen weg)
und Ziele (entity_ids und Muster, nur *). Darüber zwei feste Listen „Immer senden“ / „Nie senden“.
Auflösung je Sensor und Bereich: Nie > Immer > gerade aktives Profil mit kleinster Prio > bisherige
Regeln. „Wieder gültig“ (0) geht immer durch. Zum Fensterende werden im Fenster gesperrte Fehler
(Sensor noch ungültig) und Werte (aktueller Wert) mit dem Zeitpunkt des Fensterendes nachgeholt.
Beim Beenden werden Fehler in der Wartezeit geschrieben (lieber einer zu viel als ein echter zu wenig).
Dienste: profil_setzen, profil_loeschen, profil_ziel, profil_pruefen (Antwort: Treffer, Doppeltes,
andere Profile, freie Prios); regel_aendern kennt immer_senden/nie_senden und speichert eine
Überschneidung der beiden über Muster nicht. Regel-Sensor: Attribute profile, profil_listen,
profil_konflikte, profil_stand. Board energie-atlas-lzs v1.1: Modul lzs-profile.
Die alte Liste „Ausfall-Liste: ausblenden“ (fehler_ausnahmen) gilt weiter für Sensoren ohne Profil.
Tests: 175 (ohne PostgreSQL) + Board-Test test_lzs_profile.js bestanden, Gegenproben je Änderung.
Testumgebung: Quelle custom_components/lzs, Beta per tools/build_beta.py (bit-genau geprüft).

## 0.1.28 (Prüfrunde 2)

services.yaml kennt fehler_ausnahmen; regel_aendern prüft Muster und
übernimmt vor der ersten Änderung den DB-Stand; regel_erklaeren nennt eine Fehler-Entität nur,
wo sie wirklich geschrieben wird; 997 kennt 843; Texte/Kommentare auf 842 und 0.1.27 angepasst;
013 meldet beim erneuten Einspielen, dass 842 danach nochmal nötig ist. Kein neues SQL auf dem
Server nötig. Tests: 336 bestanden.

## 0.1.27

Für ausgenommene Sensoren werden keine Fehler-Entitäten mehr geschrieben. Ein beim
Ausnehmen noch offener Ausfall wird einmal mit 0 geschlossen; schon gespeicherte Zeilen bleiben
(in der Ausfall-Liste ausgeblendet). Wird eine Ausnahme entfernt, zählt es ab dann wieder.
Kein neues SQL. Tests: 332 bestanden.

## 0.1.26

Ausnahmen der Ausfall-Liste in HA einstellbar (Konfigurieren > Ungültige Werte >
"Ausfall-Liste: ausblenden" oder Board-Karte lzs-ausnahmen). HA ist führend und spiegelt die
Liste per SQL 843 in die Tabelle fehler_ausnahme; beim ersten Mal übernimmt HA den DB-Stand.
Reihenfolge: 843 einspielen, dann HA neu starten. Tests: 329 bestanden.
board/energie-atlas-lzs-v1.0j.js = HA-Paket energie-atlas-lzs (inkl. lzs-ausfaelle, lzs-ausnahmen).

## 0.1.25

Befunde aus der Prüfung vom 06.12.2026 behoben (nur Integration, kein neues SQL):
- Logbuch: zweiter Schreibversuch nach Verbindungsfehler stürzt nicht mehr ab
- Logbuch: nach dem Beenden wird keine neue Verbindung mehr angehängt (Pool-Leck)
- Logbuch: Tabellenprüfung genau im Schema statt über den Suchpfad
- Startbestand: schließende 0 nie älter als 7 Tage (sonst Quarantäne, Ausfall bliebe offen)
- regel_erklaeren: Art berücksichtigt Einheit und Geräteklasse wie beim Schreiben
- Art-Änderung über die Oberfläche kommt ins Index-Logbuch (nur echte Wechsel)
- Erste Optionsänderung startet das Logbuch nicht mehr unnötig neu
- Art-Listen als Mengen (schneller je Event)
- 997_abgleich_skripte.sql kennt die drei Funktionen aus 013
Offen gelassen: IP-Vorgabe im Einrichtungsdialog (vor GitHub-Freigabe entfernen).

Tests: 309 bestanden (inkl. PostgreSQL). Gegenproben: jede Korrektur einmal entfernt,
jedes Mal schlägt ein Test fehl.

Board-Funktionen (06.12.2026): 842_fehler_ausnahmen.sql – Ausnahmen-Tabelle fehler_ausnahme
blendet Lücken-Sensoren in ausfaelle(), Rangliste und fehler_board() aus; gespeichert wird
weiter alles. 997 kennt die Funktionen aus 842.

## 0.1.24

Fehler-Entitäten "<entity_id>#f1g" (1 unknown, 2 unavailable, 3 sonstiger
ungültiger Wert, 0 wieder gültig), nur bei Wechsel, Startsperre zählt nicht, offener
Ausfall wird beim Start geschlossen, nicht im Index-Logbuch. SQL 013: roh behalten,
ausfaelle(), ausfall_rangliste(). Schalter: Konfigurieren > Allgemein.

## 0.1.20 – 0.1.23

Zusammengefasst: SQL 011 (Kürzen der Rohdaten an UTC-Tagesgrenzen), SQL 012 (Erstellt-Datum
der Skripte in `schema_version`, Anzeige im Sensor „Version“), Index-Gedächtnis (Logbuch,
eigene Datenbank), Diagnose-Download schwärzt zusätzlich Host, Benutzer und Datenbank,
Aufräumen von Schreiber und Verbindung, wenn das Einrichten auf halbem Weg scheitert.

## 0.1.19 – 2026-11-29 (Integration + SQL 010)

**Nachtrag 29.11.2026 (nur 980, keine Versionsänderung):** `980_selbsttest_probe.sh` hält
beim Aufräumen alle Probe-Jobs an, auch CAgg-Refresh-Jobs (`hypertable_schema` ist dort
`_timescaledb_internal`). Es wartet, bis keiner mehr läuft, und löscht erst dann. Anlass:
Das alte Aufräumen riss laufende Refresh-Jobs per DROP CASCADE weg, und der
TimescaleDB-Scheduler beendete sich (siehe `VORFALL-2026-11-29.md`). Ein Selbsttestlauf
mit dieser Fassung steht noch aus.

Rohdaten dauerhaft behalten für ausgewählte Entitäten, Attributsätze aufräumen.
Reihenfolge: zuerst die Integration 0.1.19 (Schema-Version 10), dann `010_roh_behalten.sql`.

- **Rohdaten behalten (SQL 010):** Spalte `entitaet.roh_behalten`, Tabelle `roh_behalten`.
  `lzs_aufraeumen` kopiert die Rohzeilen markierter Entitäten vor dem Löschen in derselben
  Transaktion; scheitert das Kopieren, wird in dieser Nacht nichts gelöscht. Ein Merker
  (`roh_behalten_bis`) verhindert doppeltes Kopieren, auch wenn ein Block liegen bleibt.
  Markieren: `SELECT setze_roh_behalten(ARRAY['sensor.x'], true);` (auch Aliase),
  protokolliert. `werte()` liefert in Stufe „roh“ die behaltenen Zeilen mit, ohne
  Doppelung; die automatische Stufe nimmt „roh“, wenn die behaltenen Daten weit genug
  zurückreichen. `ltss_kompat` unverändert.
- **Grenze:** `roh_behalten_limit_mb` (500), gezählt mit 100 Byte je Zeile (≈ 5,2 Mio.
  Zeilen). Warnung ab 80 % in `roh_behalten_stand`. Darüber werden die ältesten ganzen
  Tage gekürzt bis 90 % – nie mehr als nötig, jede Kürzung in `roh_behalten_protokoll`.
  Fehler beim Kürzen werden protokolliert und halten das Löschen nicht auf.
- **Attributsätze aufräumen:** neue Spalte `attribut_satz.zuletzt`, gesetzt von
  `register_attribut` (höchstens einmal am Tag). Gelöscht wird nur ein Satz, der 30 Tage
  nicht nachgeschlagen wurde und auf den keine Zeile in `messung` oder `roh_behalten`
  zeigt. Bestehende Sätze beginnen mit „jetzt“: 30 Tage lang wird nichts gelöscht.
- **Integration:** leert den Merker der Attributsatz-Nummern spätestens nach 7 Tagen
  (`ATTR_CACHE_TAGE`) und schlägt neu nach. So benutzt sie nie eine Nummer, die der
  Server nach 30 Tagen hätte löschen dürfen (sonst zeigte eine neue Zeile ins Leere).
- **995_pruefung_roh_behalten.sql** (nur lesen): Stand, Protokoll, behaltene Zeilen je
  15-Minuten-Raster gegen `stufe_15.anzahl`, Attributsätze.

- **Fehler aus 009 behoben (29.11.2026, kritisch):** `lzs_aufraeumen` löschte Rohdaten
  jünger als 10 Tage. Liefert die Verdichtungsprüfung NULL (noch kein Tag alt genug),
  ergab `least(NULL, Zeitmittel − 1 Tag)` das Zeitmittel – gelöscht wurde bis vorgestern,
  danach rechneten die Stufen das Leere nach. In `lzs_test` fehlen dadurch 23.–26.11.
  (Rohdaten und Stufen; LTSS vollständig). Jetzt: Prüfung NULL = nichts löschen. Die
  Tests hatten die Prüfung durch eine Attrappe ersetzt, die nie NULL liefert; neue Tests
  nutzen die echte Prüfung aus 008. 990 Test 16 an 009 angepasst, neuer Test 19.
- **Prüfungen auf dem Server (29.11.):** 997 Abgleich Server gegen Skripte 23/23 gleich;
  996 Befund 6 (Einzelabgleich) 10.000 Datensätze komprimiert 1,3 s, unkomprimiert
  0,5 s – unkritisch, Befund 6 geschlossen; 980/990 im Wegwerf-Schema: Tests 1–15 ok,
  16 veraltet (vor 009 geschrieben), Aufräumen vollständig.

Tests: 273 (neu: 14 für 010, 2 mit der echten Prüfung als Ganzes über psql mit echtem Löschen in der Attrappe,
1 für den Merker in der Integration). Gegenproben: 21 Rücknahmen, jede wird erkannt
(drei erst nach zusätzlichen Tests: Kopieren ohne Merker, Kürzen um einen Tag zu viel,
Doppelung bei liegengebliebenem Block). Ein Filter in `werte()` war unerreichbar und ist
entfallen. Beim Schreiben gefunden: Kürzen ging zuerst bis ans Tagesende und löschte
zu viel; Funktionen in Views laufen mit den Rechten des Aufrufers (Reader).

## 0.1.18 – 2026-11-27 (nur Integration, kein SQL)

Art „letzter“ (nur Endwerte) wie bei LTSS auch für Zähler ohne state_class.

- **Automatische Art erweitert:** Energie/Volumen ohne state_class (kWh, Wh, MWh,
  J, varh, m³, L, gal … oder device_class energy/gas/water), Windrichtung und Winkel
  (`measurement_angle`, `wind_direction`, `°` mit „wind“ im Namen) → „letzter“.
  `measurement` und `energy_storage`/`volume_storage` bleiben „mittel“.
- **Vorhandene Entitäten hochstufen:** Bisher galt die Regel nur bei der ersten
  Registrierung. Jetzt wird eine registrierte Entität mit „mittel“, die nach der Regel
  „letzter“ ist, bei der nächsten Meldung über `setze_art` umgestellt – gesammelt, ein
  Aufruf pro Takt, nur wenn die DB erreichbar ist, bei Fehler im nächsten Takt erneut.
  Ausgenommen: in der UI oder DB festgelegte Arten (`art_fest`). Nie zurück auf „mittel“.
  `setze_art` setzt dabei `art_fest`.
- **Alias:** `setze_art` kennt nur den eigentlichen Namen; umbenannte Entitäten
  (Alias) werden jetzt übersetzt – auch beim Festlegen über die UI (vorher wirkte dort
  ein Alias nicht).

- **800_uebernahme_ltss.sql (nur für den Umstieg, jetzt nicht einspielen):** stößt am
  Ende das Zeitmittel für die übernommenen Rohdaten an (`zeitmittel_neu_ab(start_neu())`).
  Schreibt HA schon ins Zielschema, stand der Job bereits bei „jetzt“ und hätte die
  übernommenen Tage übersprungen, denn 800 schreibt kein Lieferprotokoll. Ohne 009 oder
  ohne Rohdaten tut der Block nichts. Das Archiv (älter als 10 Tage) braucht kein
  Zeitmittel: Dort gilt der von LTSS gerechnete Mittelwert.

- **800 – mehrfacher Start ist sicher:**
  - Sperre für die ganze psql-Sitzung: Ein zweiter Lauf zur selben Zeit bricht mit
    „Übernahme läuft bereits“ ab (vorher konnten beide denselben Tag schreiben).
  - `start_neu` wandert nie nach vorn. Vorher setzte ein späterer Lauf die Grenze neu
    auf den ältesten LTSS-Rohwert, den LTSS inzwischen gelöscht hatte; Stunden aus
    eigenen Rohdaten wären wieder aus dem LTSS-Archiv gekommen.
  - Schreibt HA schon ins Zielschema, endet die Rohdaten-Übernahme, wo die erste
    Lieferung ankam (`uebernahme_live_ab` = erstes `lieferung.empfangen`, wird nur früher,
    nie später). Nicht der älteste Zeitstempel: Der Startbestand trägt den Zeitpunkt der
    letzten Änderung, bis zu 7 Tage zurück – die Grenze läge sonst Tage zu früh, und
    diese Tage fehlten still. Was schon gleich in `messung` steht (Startbestand, Puffer
    der ersten Lieferung), wird nicht doppelt geschrieben. Vorher lagen diese Zeiten
    doppelt vor.
  - Ohne Live-Daten keine feste Grenze: Nach einem Abbruch holt ein späterer Lauf
    die fehlenden Tage nach.
  - `-v pause=…` wirkt jetzt (vorher überschrieb das Skript den Wert).
  - Register: Schalter, Licht usw. wie in der Integration „letzter“ (vorher nur
    binary_sensor und die Liste `ltss_last`).
- **800 – Werte lesen wie die Integration (`_ltss_wert`):** `nan`, `inf`, `-inf`
  werden Text statt verworfen (Audit 0.1.15, Befund 2). Dazu gefunden beim Vergleich mit
  Python: `1e400` und `1e-400` brachen die Übernahme mit „out of range“ ab (jetzt Text
  bzw. 0 wie in der Integration), `1_000` war Text statt 1000. Geprüft gegen den
  Python-Code der Integration: feste Grenzfälle einschließlich der genauen
  Rundungsgrenzen von double und 23.000 Zufallszeichenketten, bitgenau. Bekannter Rest:
  Ziffern anderer Schriften und Steuerzeichen als Leerraum liest Python als Zahl, 800
  als Text. Schneller als vorher (3,3 statt 5,1 s je Million Zeilen).
- **810 an das neue 800 angeglichen:**
  - 3a (Zeilen pro Tag): `nan`/`inf` zählen als gültig, Lücken getrennt (`luecken`),
    verglichen nur bis zum Beginn der Live-Daten, Live-Zeilen danach als `live`;
    Summenzeile mit Tagen mit Differenz.
  - 3b/3c lesen Werte mit `_ltss_wert` wie 800; 3c nur im übernommenen Zeitraum
    (im Live-Teil speichert LTSS auch reine Attributänderungen als Zeile, die
    Integration nicht – das wären falsche Abweichungen).
  - 1b: holt das Zeitmittel sofort nach (`lzs_zeitmittel` so oft wie nötig), statt eine
    Stunde auf den Job zu warten; zeigt danach `verdichtung_rueckstand`.
- **800 – Lücken wie die Integration:** neuer Pflicht-Parameter
  `-v luecken=verwerfen|uebergang|null`, dieselben Modi wie „Ungültige Werte“ (global;
  Listen pro Entität kennt 800 nicht). `uebergang` schreibt nur den ersten ungültigen
  Zustand nach einem gültigen als Lücke; der Vorzustand ist der letzte LTSS-Eintrag davor,
  auch über Mitternacht und nach langer Stille. Ohne Vorzustand keine Lücke. Ein späterer
  Lauf mit anderem Modus bricht ab. Geprüft gegen den `AusfallVerfolger` der Integration.
  Bekannter Unterschied: HA-Neustarts erscheinen in LTSS als `unavailable`; die
  Integration verwirft sie in der Startsperre, 800 kennt keine Neustarts und markiert sie
  im Modus `uebergang`/`null` als (kurze) Lücke.

Tests: 256 (neu: 4 und erweiterte Regeltests, 3 für den Zeitmittel-Block, 14 für 800 als
Ganzes über psql, 2 für 810 Abschnitt 3a, 3 für `_ltss_wert`). Gegenproben: 10 Rücknahmen
in der Integration, 5 im Zeitmittel-Block, 14 in Sperre, Grenze und Doppel-Schutz von 800,
10 in `_ltss_wert` (darunter die alte Fassung), 8 bei den Lücken, 5 in 810 – jede wird
erkannt (drei erst nach zusätzlichen Tests: zweiter Start während des ersten, Grenze nach
Abbruch, Tag beginnt im Ausfall). 810 ganz nur gegen Attrappen der TimescaleDB-Funktionen
(Ablauf und Syntax); die Stufen-Vergleiche 3b/3c zeigt erst der Probelauf auf dem Server.

## 0.1.17 – 2026-11-27 (009 erneut einspielen)

Gesamtprüfung nach 0.1.16. Zwei Befunde in 009, ein offener Punkt der Audit-Liste.

- **009 – Verdichtungsprüfung lief nicht, solange Zeitmittel fehlten.** Die neue
  Löschsperre stand vor der Prüfung „Rohdaten vollständig verdichtet?“; ohne
  Zeitmittel (Erstinstallation, Übernahme 800) wurde eine Verdichtungslücke nicht
  gemeldet (990, Test 16, wäre gescheitert). Jetzt läuft die Prüfung immer; das
  Zeitmittel begrenzt nur, bis wohin gelöscht wird.
- **009 – Tageswert nach Nachlieferung aus unvollständigen Rohdaten.** Gelöscht wird
  nach UTC-Tagen, ein Berliner Tag beginnt 1–2 Stunden früher. Eine Nachlieferung in
  den ältesten erlaubten Tag ließ den Job den Tageswert neu rechnen, obwohl dessen
  erste Stunde schon gelöscht war (Test: 10,83 → 10,0). `lzs_aufraeumen` merkt sich
  jetzt `roh_geloescht_bis`; davor rechnet `lzs_zeitmittel` nichts neu. Beginnen die
  Daten nur einfach später (nichts gelöscht), wird weiter neu gerechnet.
- **Integration – Quarantäne-Dienst:** Ergebnis je Eintrag unter „Titel (entry_id)“
  statt nur „Titel“ (zwei Einträge mit gleichem Titel überschrieben sich; Audit-Liste
  Punkt 1).
- **990_selbsttest.sql:** neuer Test 18 für Zeitmittel (ab Schema-Version 9).
- Geprüft, bewusst so gelassen: Der Job rechnet wegen 10 min Überlappung beim
  Lieferprotokoll gelegentlich die letzte Stunde ein zweites Mal (unter 1 s).
  Ersatzwert aus `stufe_60` (nur ohne Rohdaten davor) kennt keine Lücken-Markierung.

Tests: 230 (neu: 7). Gegenproben: 18 Rücknahmen im SQL plus der Ergebnis-Schlüssel,
jedes Mal scheitert der passende Test; eine Gegenprobe erst mit zusätzlichem Test
(Lieferung weit vor der Löschgrenze).

## 0.1.16 – 2026-11-27 (mit SQL 009)

Zeitgewichtete Mittelwerte. Anlass: Direktvergleich mit LTSS (992/993) am 27.11.2026 –
Rohdaten und Zählerstände identisch (1,13 Mio. Wertwechsel, 2.036 Zählerstunden, 0
Abweichungen), aber die Stufen bildeten den Mittelwert über die Wertwechsel. Der
Haushaltsverbrauch 13–14 Uhr: Wechsel-Mittel 2.501 W, LTSS 1.462 W, zeitgewichtet aus
den lzs-Rohdaten 1.437,9 W.

- **SQL 009_zeitmittel.sql:** Tabellen `zeitmittel_15/60/tag` (integral, dauer), Job
  `lzs_zeitmittel` (15 min, Neuberechnung ab `lieferung.von` bei Nachlieferungen, je Lauf
  und Stufe höchstens drei Tage, Sperre gegen Doppellauf), `zeitmittel_neu_ab()` für
  Übernahmen, Löschsperre in `lzs_aufraeumen` (Rohdaten erst nach dem Zeitmittel),
  `werte()` und `ltss_kompat` mit Zeitmittel für Art „mittel“, `verdichtung_rueckstand`
  mit drei Zeilen `zeitmittel_*`. Schema-Version 9.
- **Integration:** kennt Schema-Version 9 (sonst unverändert). Der Sensor „DB-Jobs“
  zeigt im Attribut `verdichtung_rueckstand_h` zusätzlich `zeitmittel_15/60/tag`.
- **994_pruefung_zeitmittel.sql:** Prüfung auf dem Server gegen eine unabhängige
  Rechnung (ohne Zerlegen in Stücke), nur lesen.

Tests: 223 (neu: 34, `tests/test_zeitmittel_pg.py` – Handrechnungen, Zufallsdaten gegen
eine Python-Rechnung je Stufe, 25-Stunden-Tag und ein Wert über die Zeitumstellung
hinweg, Job mit Etappen, Nachlieferung, Sperre, Abfragen). Gegenproben: zwölf
Rücknahmen im SQL, jedes Mal scheitert der passende Test; zwei Tests dabei
nachgeschärft (Zeitumstellung über mehrere Tage, Etappen). 994 erkennt ein
absichtlich falsches Zeitmittel.

## 0.1.15 – 2026-11-26

Audit Runde 6 (ChatGPT, Paket 0.1.14): zwei Befunde, beide bestätigt. Kein SQL.

- **Befund 1 – Quarantäne je Datensatz an der Rohdatengrenze teilen.** Lag der älteste
  Datensatz einer Quarantäne-Lieferung vor der Rohdatengrenze, war die ganze Lieferung
  gesperrt, auch ihre jüngeren Datensätze. Betrifft Lieferungen über mehrere Tage (nach
  einem DB-Ausfall mit Datenfehler, aus älteren Versionen, abgetrennte alte Zeilen, die
  liegen bleiben). Jetzt bleibt nur der Teil vor der Grenze gesperrt (eigener Eintrag);
  der jüngere Teil behält die Lieferungs-ID (Lieferprotokoll erkennt ihn weiter), wird
  einzeln abgeglichen und nachgeliefert. Die Altersprüfung („auch_alte“) gilt nun für
  diesen jüngeren Teil. Gespeicherte Einträge werden nicht umgeschrieben, geteilt wird
  erst beim Nachliefern.
  Ersetzt das Verhalten aus 0.1.7 (`test_teilweise_vor_grenze_bleibt_ganz` heißt jetzt
  `…_wird_geteilt`): Ganz zu sperren war die einfachste sichere Lösung, nötig ist es
  nicht – der Server löscht nur ganze UTC-Tage vor der Grenze, und der jüngere Teil wird
  behandelt wie jede Nachlieferung mit `auch_alte` (Stufen ggf. nachrechnen, die
  Meldung von `lzs_aufraeumen` sagt dann „Nachrechnen ist sicher“).
- **Befund 2 – „nan“/„inf“ in 800 anders als in der Integration:** bestätigt, nicht
  geändert. Kommt mit der Überarbeitung von 800/810 (Sperre gegen zweiten Lauf, Lücken
  markieren) vor dem Umstieg: nicht endliche Werte als Text übernehmen wie die
  Integration, 810 zählt genauso.

Tests: 189 (neu: 6, `tests/test_pruefung_0115.py`). Gegenproben: ohne Teilung, Alter
am Ganzen geprüft, bei Fehler Ganzes zurückgelegt, neue ID für den jüngeren Teil –
jedes Mal scheitert der passende Test.

## 0.1.14 – 2026-11-26

Zweite Code-Prüfung (Integration und SQL 001–008, 800–900). Kein SQL.

- **Attributsatz mindestens einmal pro Tag.** Ein Satz ging nur bei Änderung mit und
  stand dann an genau einer Rohzeile. Nach dem Löschen der Rohdaten (10 Tage) war ein
  lange unveränderter Satz (z. B. Sollwert) nicht mehr in der DB. Jetzt geht er an der
  ersten Zeile jedes UTC-Tages erneut mit (gleicher Satz, gleiche Nummer).
- **Zu alte Zeilen getrennt.** Eine Lieferung galt nach ihrer ältesten Zeile als „zu
  alt“; eine einzige alte Zeile schickte alle frischen Zeilen mit in die Quarantäne
  (ab 10 Tagen dort dauerhaft gesperrt). Jetzt werden Zeilen älter als 8 Tage beim
  Bilden einer Lieferung abgetrennt und allein in die Quarantäne gelegt (Zähler
  `zu_alt_abgetrennt`).
- **Startbestand mit Beobachtungszeit.** Werte, die seit über 7 Tagen unverändert und
  nicht in der DB sind, schreibt der Startbestand mit dem Zeitpunkt des Starts statt
  mit dem alten last_updated (Zähler `startbestand_beobachtet`, Warnung im Log). Tritt
  nur auf, wenn die Integration bei laufendem HA neu geladen wird.

SQL geprüft, keine Änderung nötig: Fenster der Stufen (9/29/60 Tage) liegen unter der
Haltedauer ihrer Quellen (10/30 Tage/dauerhaft), Kompression erst danach, Löschen nur
nach Rastervergleich, `ltss_kompat` und `werte()` greifen nie in gelöschte Bereiche,
Rechte und Suchpfade passen. Für später notiert: Aufräumen verwaister Attributsätze nur
für unreferenzierte Sätze älter als ~30 Tage (keine Fremdschlüssel, Nummern liegen in
HA und in der Quarantäne); 800 behandelt „nan“/„inf“ anders als die Integration.

Tests: 183 (neu: 9, `tests/test_pruefung_0114.py`). Gegenproben: sieben Rücknahmen,
jedes Mal scheitert der passende Test.

## 0.1.13 – 2026-11-26

Code-Prüfung von 0.1.12, acht Befunde. Kein SQL.

- **Attributänderung bei ausgewählten Entitäten wird gespeichert.** Bisher verwarf
  „Nur-Attribut-Änderungen ignorieren“ auch bei Entitäten mit Attributauswahl jede
  Meldung mit gleichem Zustand: Beim Thermostat (Zustand bleibt „heat“) kam von
  20 → 22 → 18 °C nur der erste Sollwert an. Jetzt wird geschrieben, wenn der
  Attributsatz wirklich neu ist (gleicher Wert, neuer Satz). Ohne Auswahl, mit
  Hauptschalter aus und bei ungültigem Zustand bleibt es beim Ignorieren.
- **Voller Puffer flutet das Log nicht mehr und bremst HA nicht.** Bisher eine
  Warnung je neuer Zeile (bei 1,5 Mio. Zeilen am Tag rund 17 pro Sekunde) und ein
  Neuaufbau der ganzen Liste (~9 ms je Meldung bei 200.000 Zeilen). Jetzt höchstens
  eine Meldung pro Minute mit der Zahl der seitdem verworfenen Zeilen und der Summe
  seit Start; Kürzen in der Liste selbst (< 2 ms). Verworfen wird genau dasselbe wie
  vorher (Test vergleicht mit der alten Fassung über 3.000 Zufallsfälle).
- **`quarantaene_wiederholen` nur für Administratoren** (vorher jeder Benutzer, auch
  mit `auch_alte`).
- **Merker Attributsatz → DB-Nummer begrenzt** (20.000, dann geleert). Er wuchs bis
  zum Neustart. Der db-server erkennt jeden Satz am Hash: Nach dem Leeren wird nur
  nachgeschlagen, nie doppelt angelegt.
- **Board: leerer Wert `""` bei den ungültigen Werten** lässt sich entfernen und
  wieder hinzufügen (wurde beim Bereinigen verworfen). Andere Listen bleiben bereinigt.
- **`regel_setzen`**: verständliche Meldung bei falschem Ja/Nein-Wert.
- **Arten nur bei Änderung an die DB**: Jede Board-Änderung schickte bisher alle
  Art-Listen an den db-server.
- **Labels am Gerät gelten für dessen Entitäten** (Filter, Lücken-Modus, Attribute,
  Beta-Label). Im aktuellen Beta-Betrieb steht kein in einer Regel genutztes
  Label an einem Gerät, der Speicherumfang ändert sich also nicht.

Tests: 174 (neu: 15, `tests/test_pruefung_0113.py`). Gegenproben: Jede der neun
Korrekturen einzeln zurückgenommen, jedes Mal scheitert der passende Test.

## 0.1.12 – 2026-11-26

Board zum Ansehen und Bearbeiten der Regeln. Kein SQL.

- Neuer Sensor „Regeln“ (Diagnose): Zustand = Entitäten nach den Filterregeln,
  Attribute = alle Regel-Listen, Standards, Zähler, entry_id. Die Attribute stehen
  nicht im Recorder.
- Neue Dienste:
  - `regel_aendern` (nur Administratoren): Werte zu einer Liste hinzufügen oder
    entfernen. Hinzufügen entfernt die Werte aus den Gegenstücken derselben Art
    (ein-/ausschließen; Lücken markieren/NULL/verwerfen). Wirkt sofort, ohne Neustart.
  - `regel_setzen` (nur Administratoren): Standard alles/nichts, Lücken-Standard,
    Attribute-Hauptschalter.
  - `regel_erklaeren`: je Entität, ob sie gespeichert wird und welche Regel greift,
    dazu Lücken-Modus, Attribute, Verdichtungsart, Labels, Bereich, Gerät.
- Regel-Logik liefert die Begründung mit (`entscheide_grund`); die Entscheidung ist
  unverändert (Test vergleicht mit der alten Fassung über 24.576 Kombinationen).
- `frontend/energie-atlas-lzs.js`: Modul-Paket für custom:energie-atlas mit den
  Modulen lzs-filter, lzs-luecken, lzs-attribute, lzs-pruefen.
- Beta-Build ersetzt den Domain-Namen auch in `services.yaml`.

Tests: 159 (neu: 11). Gegenproben: ohne Gegenstück-Logik, ohne Admin-Schutz, mit
Regeln im Recorder, mit vertauschter Regel-Ebene scheitert jeweils der passende Test.
Das Modul-Paket ist im Browser mit nachgebautem HA geprüft (20 Klickwege, Handy-Breite).

## 0.1.11 – 2026-11-26

Nach dem Härtetest mit allen Entitäten (2.207, ab 25.11. 20:20). Kein SQL.

- Attribute nur noch für ausgewählte Entitäten (neue Optionen unter „Allgemein“:
  Entitäten, Labels, Muster). Ohne Auswahl werden keine Attribute gespeichert, die
  Werte selbst wie bisher. Der Schalter „Attribute speichern“ bleibt als
  Hauptschalter. Bestehende Einträge brauchen keine Umstellung: Die Listen sind
  leer, also ab dem Update ohne Attribute.
- Anlass: Im Härtetest entstanden in 21 Stunden 117.757 Attributsätze (56 MB),
  hochgerechnet rund 20 GB im Jahr. Über 80.000 davon stammten von den
  Bandbreiten-Sensoren der TP-Link-Switches (Byte-Zähler und Mbps in den
  Attributen), dazu Sammel-Sensoren wie `ecotracker_api` und
  `db_server_rohdaten_hka`. Attribute gibt es nur an den Rohdaten (etwa 10 Tage),
  in Auswertungen wurden sie nicht genutzt.

Tests: 148 (neu: 3). Acht bestehende Attribut-Tests wählen jetzt ausdrücklich alle
Entitäten aus (`attribute_muster=["*"]`) und prüfen damit die Attribut-Logik wie
bisher. Gegenprobe: mit dem alten Verhalten scheitern 2 der 3 neuen Tests.

## 0.1.10 – 2026-11-25

Audit Runde 5, Befund 4, 5 und 7. SQL 008 (Schema-Version 8).
**Reihenfolge: erst 0.1.10 in HA, dann 008 einspielen.**

- Befund 4 (SQL 008): `lzs_aufraeumen` vergleicht je Raster und Entität auch den
  letzten Text. Eine nachträgliche Textzeile in einem schon verdichteten Raster fiel
  vorher nicht auf, und die Rohzeile wurde trotzdem gelöscht. Text in der Stufe, aber
  nicht in der Quelle, gilt als unvollständige Quelle („NICHT nachrechnen“).
- Befund 7 (SQL 008): `ltss_kompat`-Grenzen 10 und 30 Tage auf volle Stunden;
  vorher überlappten an jeder Grenze ein Raster und feinere Werte. Die View hat jetzt
  offiziell die vierte Spalte `attributes` (Attributsatz der Rohzeile), die auf dem
  db-server in `lzs_test` schon nachträglich ergänzt war, aber in keinem Skript stand.
  Die erste Fassung von 008 scheiterte dort mit „cannot drop columns from view“.
- Befund 5: Lieferung mit Datenfehler wird nach dem Sichern in der Quarantäne
  halbiert, bis nur fehlerhafte Datensätze übrig sind (höchstens 32 Aufrufe; lehnt
  die DB alles ab, bleibt sie ganz). Der Dienst halbiert genauso, neues Ergebnisfeld
  `zeilen_mit_datenfehler`.
- Befund 6 (Laufzeit des Einzelabgleichs) bleibt offen: erst messen. Einfaches
  Aufteilen würde den Abgleich mehrfach gleicher Datensätze brechen.

Tests: 145 (neu: 4 Halbieren, 5 Textvergleich, 5 ltss_kompat).
Gegenproben: Prüffunktion aus 007 → 3 Text-Tests scheitern; View aus 003 → beide
Grenz-Tests scheitern; ohne Halbieren beim Senden, ohne Zusammenlassen, ohne
Aufrufgrenze → jeweils ein Test scheitert.

## 0.1.9 – 2026-11-25

Audit Runde 5, Befund 3. Kein SQL, Schema bleibt 7.

- `ausfall_seit`: Eine Lieferung mit älteren Daten (z. B. aus der Quarantäne), die nach
  einer neueren ankommt, beendete einen laufenden Ausfall. Jetzt beendet ein gültiger
  Wert den Ausfall nur, wenn er nach dessen Beginn liegt. Betraf nur die Anzeige
  (`aktuell`) und den Startbestand-Vergleich, keine Messdaten.
- Testattrappe `FalscheDB` verhält sich gleich.

Tests: 131 (neu: 3 PostgreSQL-Tests in `test_ausfall_reihenfolge_pg.py`).
Gegenprobe gegen 0.1.8: 2 der 3 neuen Tests scheitern (der dritte prüft, dass ein
neuerer Wert den Ausfall weiterhin beendet).

## 0.1.8 – 2026-11-25

Audit Runde 5, Befund 2 (Details: `AUDIT-0.1.8.md`). Kein SQL, Schema bleibt 7.

- Beenden über `FINAL_WRITE` (HA-Stopp): Timer und Listener liefen weiter, weil HA
  den Eintrag beim Stopp nicht entlädt. Ein Takt nach dem letzten Versuch konnte
  (a) den schon gesicherten Puffer mit neuer ID liefern, sodass er beim nächsten
  Start doppelt kam, oder (b) beim Bestätigen einer Nachlieferung die Sicherung
  ohne Puffer überschreiben, sodass Werte verloren gingen. Jetzt: abmelden; ab dem
  letzten Versuch liefert kein Takt mehr, auch nicht einer, der den Lock schon hält
  (Hinweis ChatGPT); jede Sicherung danach ist voll; am Ende wird immer gesichert,
  damit eine ältere Sicherung nicht stehen bleibt.

Tests: 128 (27 Logik, 63 HA-Integration, 6 Beenden, 27 PostgreSQL, 5 Prüffunktion).
Gegenproben: jeder der vier Teile einzeln entfernt → mindestens ein Test scheitert;
gegen 0.1.7 scheitern 4 der 6 Beenden-Tests.

## 0.1.7 – 2026-11-25

Nach Audit Runde 5 (Claude, Details: `AUDIT-0.1.6-claude.md`, Antwort: `AUDIT-0.1.7.md`).
Nur Befund 1; Befund 2 und 3 folgen einzeln.

- Quarantäne mit `auch_alte`: Lieferungen mit Daten vor der Rohdatengrenze
  (Mitternacht UTC vor 10 Tagen) werden nicht mehr in `messung` geschrieben, sondern
  bleiben gesperrt in der Quarantäne (Ergebnis `gesperrt`). Vorher konnte das
  empfohlene Nachrechnen danach die Stufenwerte aller Entitäten des Tages löschen,
  bis in stufe_60 – auf dem db-server nachgewiesen (`991_pruefung_runde5.sql`).
- SQL 007 (neu, Schema-Version 7): `lzs_aufraeumen` empfiehlt Nachrechnen nur noch,
  wenn die Quelle den Tag vollständig enthält. Enthält die Stufe Werte, die in der
  Quelle fehlen, sagt die Meldung „NICHT nachrechnen“.
- README: Abschnitt „Zu alte Daten“ und Aufräum-Meldung korrigiert.
- Integration akzeptiert Schema-Version 4 bis 7. **Reihenfolge: erst 0.1.7 in HA,
  dann 007 einspielen** (0.1.6 lehnt Version 7 ab).

Tests: 122 (27 Logik, 63 HA-Integration, 27 PostgreSQL, 5 Prüffunktion auf
PostgreSQL), Gegenproben: Sperre entfernt → 3 HA-Tests scheitern; Prüffunktion aus
006 statt 007 → 3 PostgreSQL-Tests scheitern.

## 0.1.6 – 2026-11-24

Nach dem vierten Audit (Details: `AUDIT-0.1.6.md`).

- Attribut-Rettung bei vollem Puffer: Wurden mehrere Attributsätze einer Entität
  verworfen (A → B → C), bekam die verbleibende Zeile A statt C. Jetzt gilt der
  jeweils zuletzt gültige Satz.
- Quarantäne-Abgleich vergleicht auch den Attributsatz.
- SQL 006 erneuert (nochmals einspielen): `lzs_aufraeumen` vergleicht jedes Raster
  jeder Entität statt Tagessummen; ein fehlendes Raster bei A kann kein
  überzähliges bei B mehr ausgleichen. Die Fehlermeldung nennt Entität und Raster.

Tests: 114, alle bestanden, mit Gegenproben. Selbsttest 990 um Prüfung 17
(Ausgleich zwischen Entitäten) erweitert.

## 0.1.5 – 2026-11-24

Nach dem dritten Audit (Details: `AUDIT-0.1.5.md`).

- Wiederhergestellte Daten wurden beim Start sofort aus dem Speicher gelöscht; ein
  Absturz vor der ersten Lieferung verlor sie. Jetzt werden sie beim Start zu
  Lieferungen mit fester ID und bleiben gespeichert, bis jede bestätigt ist.
  Startbestand erst danach.
- Quarantäne: Erkennung schon vorhandener Daten prüft jeden Datensatz (Entität, Zeit,
  Wert, Text, Anzahl) statt nur der ersten Zeile; fehlt ein Teil, wird nur dieser
  geliefert.
- SQL 006 erneuert (nochmals einspielen): `lzs_aufraeumen` löscht nur Tage, deren
  Werte- und Rasteranzahl die nächste Stufe vollständig enthält; der Wasserstand
  allein konnte ältere, nie verdichtete Bereiche verdecken. Abweichung → nichts
  gelöscht, Job meldet Fehler mit Befehl zum Nachrechnen.
- `system_zustand` ohne internen TimescaleDB-Katalog (nur öffentliche Views).
- SSL „bevorzugt“ fällt nur noch bei ausdrücklicher Ablehnung durch den Server auf
  unverschlüsselt zurück, nicht bei Störungen im TLS-Aufbau.

Tests: 112, alle bestanden; jede Korrektur mit Gegenprobe. Selbsttest 990 um
Prüfung 16 (Lücke unter dem Wasserstand) erweitert.

## 0.1.4 – 2026-11-24

Nach dem zweiten Audit (Details: `AUDIT-0.1.4.md`).

Fehler behoben:
- Puffer ging verloren, wenn HA bei nicht erreichbarer DB beendet oder die
  Integration entladen wurde. Jetzt: begrenzter letzter Versuch, Rest gesichert und
  beim Start nachgeliefert; offene Lieferung behält ihre ID.
- Abbruch mitten in der Registrierung (Zeitlimit beim Beenden) verlor die Zeilen.
- Startbestand beendete einen laufenden Ausfall nicht, wenn derselbe Wert zurückkam.
- Startbestand wurde bei DB-Ausfall nicht wiederholt.
- Erster Zustand einer Entität als Ausfall erschien nicht in `aktuell`.
- Zu alte Lieferungen (Daten älter als 8 Tage) wurden blind gesendet. Jetzt
  Quarantäne; der Dienst erkennt schon vorhandene Daten auch ohne Lieferprotokoll,
  sendet alte nur mit `auch_alte: true`.
- Blockierender Aufruf beim Verbindungsaufbau (SSL-Kontext jetzt vorab gebaut).
  Neue Einstellung „Verschlüsselung (SSL)“: bevorzugt (Standard), erzwungen, aus.

SQL `006_aufraeumen_sicher.sql` (Schema-Version 6, optional aber empfohlen):
- Löschen erst nach Verdichtung statt starr nach Alter; Fenster 9/29/60 Tage.
- Kompression `stufe_15` nach 10 statt 7 Tagen (Fenster darf nicht in Komprimiertes).
- Tagesgrenzen in Berliner Zeit (`tag_ende`), auch in 810.
- Fester Suchpfad mit `pg_temp` für SECURITY-DEFINER-Funktionen.
- `werte()` lehnt unbekannte Stufe ab.
- `system_zustand` nur noch mit Jobs dieses Schemas.
- Neue View `verdichtung_rueckstand`, in HA als Attribut sichtbar.
- 005/006 brechen ab, wenn das Schema nicht mit 001–004 eingerichtet ist (sonst
  landeten Funktionen in `public`).
- `system_zustand` mit fest eingesetztem Schemanamen; Verdichtungs-Jobs werden
  über `mat_hypertable_id` zugeordnet (2.32 zeigt sie unter dem Stufennamen).

Selbsttest auf dem db-server (TimescaleDB 2.32.1): OK 1–15.

Tests: 105, alle bestanden; jede Korrektur mit Gegenprobe.

## 0.1.3 – 2026-11-23

Wartungsversion nach den Code-Audits (Details: `AUDIT-0.1.3.md`).

Fehler behoben:
- Eine Lieferung mit Datenfehler (z. B. Null-Zeichen in einem Zustand) blockierte
  alle weiteren Daten. Jetzt: Null-Zeichen werden entfernt, Datenfehler gehen nach
  drei Versuchen in eine dauerhafte Quarantäne, neue Daten laufen weiter. Dienst
  `quarantaene_wiederholen` liefert nach, Sensor „Quarantäne“ zeigt den Stand.
- Attributsätze konnten bei vollem Puffer verloren gehen.
- Bei vollem Puffer galten alle „letzter Wert“-Entitäten (z. B. Schalter) als Zähler.
  Jetzt zählt nur die `state_class`; Ausfall-Markierungen haben ebenfalls Vorrang.
- Eigene Diagnose-Entitäten konnten im Beta-Label-Modus mitgeschrieben werden.
- Unbekannter Beta-Modus schrieb alles statt nichts.
- „Gespeicherte Entitäten“ zeigte die Filterregeln statt der tatsächlich
  geschriebenen Entitäten.
- Nach einer Aufzeichnungspause konnten verspätete Lücken markiert werden.
- Fehler beim Start ließen die DB-Verbindung offen und HA versuchte es nicht erneut.
- Reconfigure aktualisierte die eindeutige ID nicht; gleiche Verbindung in anderer
  Schreibweise konnte doppelt angelegt werden.
- Schema-Version wurde über den Suchpfad gelesen (konnte von `public` verdeckt werden).
- UI-Art (Mittel/letzter) galt nicht für Entitäten, die erst danach registriert wurden.
- Mengen in Attributen erzeugten bei jedem Neustart einen neuen Attributsatz.

Neu:
- Startsperre nach HA-Start (Standard 60 s, einstellbar): ungültige Werte beim
  Hochfahren werden still verworfen, gültige immer geschrieben.
- Startbestand: Werte, die sich während einer HA-Pause geändert haben, werden mit
  echtem Zeitstempel nachgetragen.
- Wartezeit nach Fehlern (5 s bis 5 min), kein Log-Fluten.
- Zusätzliche Lieferkontrolle von Entitätszuordnung und Zeitstempeln.
- Neue Entitäten und Attributsätze werden gesammelt in einem DB-Aufruf registriert.
- Optionales SQL-Skript `005_ausfall.sql`: `letzter_wert.ausfall_seit` zeigt laufende
  Ausfälle. Ohne 005 läuft die Integration mit Schema 4 weiter.
- Debug-Log nennt die Entität bei verworfenen und markierten Werten.
- Warnung bei Einheitenwechsel einer Entität.
- Vollständige englische Übersetzung, Manifest-URLs, `asyncpg>=0.31.0`.

Tests: 88 ausgeführt und bestanden, davon 18 gegen ein echtes PostgreSQL.

## 0.1.2 – 2026-11-23

- Beta-Modus wird in der Oberfläche lesbar angezeigt statt als technischer Wert.
- `ltss_kompat` liefert exakt die Spalten der bisherigen `ltss_alle`
  (`time, entity_id, state`), damit sie beim Umschalten 1:1 ersetzt werden kann.
- Neu: `800_uebernahme_ltss.sql` und `810_vergleich_ltss.sql`. Probelauf auf dem
  db-server: 17 Mio. Rohzeilen, Archiv seit 2019, 295 Zähler ohne Abweichung;
  11 GB in LTSS entsprechen 461 MB in lzs.
- Lasttest mit allen Entitäten: ca. 1.000 Zeilen/min in 12–17 Lieferungen pro
  Minute, keine Abweichung, kein echter Wertwechsel verloren (LTSS schreibt
  zusätzlich reine Attributänderungen).

## 0.1.1 – 2026-11-23

Ergebnisse der Phase 0 auf dem db-server (TimescaleDB 2.32.1):
- Alle Skripte laufen durch, Stufen rechnen exakt, Ausfälle zählen nicht mit.
- Fix: Grenze Archiv/Stufen in `werte()` und `ltss_kompat` verglich den
  Raster-Anfang; die erste Stunde und der erste Tag nach `start_neu` fielen
  heraus. Jetzt zählt ein Stufen-Raster, sobald sein Ende nach `start_neu`
  liegt, ein Archiv-Raster nur, wenn es vorher endet. `start_neu` wird auf die
  volle Stunde gesetzt.
- Fix: Kompression der Stufen und von `archiv_tag` ausdrücklich nach Entität
  segmentiert (2.32 wählt sonst keine Segmentierung).
- Fix: Integration verbindet mit `search_path = <schema>, public`, damit die
  Timescale-Funktionen erreichbar sind.
- Neu: `990_selbsttest.sql` für Wegwerf-Schemas.

## 0.1.0 – 2026-11-23 (ungetestet)

Erste Fassung nach dem Konzept.

- SQL: Register mit Nummern, Rohtabelle mit Tages-Chunks und Kompression nach
  1 Tag, Stufen 15 min / 60 min / Tag als Continuous Aggregates (Summe, Anzahl,
  letzter Wert), Archiv für Altdaten, Lieferprotokoll, Abfragefunktion
  `werte()`, Kompatibilitäts-View, getrennte Writer-/Reader-User.
- Integration: Filter-UI (Entität, Label, Gerät, Bereich, Domain, Muster) mit
  fester Rangfolge und Wirkung ohne Neustart, drei Modi für ungültige Werte,
  Art pro Entität, gebündelte Lieferung mit Anzahl- und Summenkontrolle und
  Schutz vor Doppelschreiben, Puffergrenze mit Vorrang für Zähler,
  Diagnose-Sensoren und Diagnose-Download.
- Beta: Build-Skript, eigene Domain und eigenes Schema, Steuerentitäten.

Eigene Diagnose- und Steuerentitäten werden nie gespeichert (keine Rückkopplung).

Getestet: 20 Logik-Tests plus 19 Integrationstests in einer echten
HA-Testinstanz (2026.2.3) mit nachgebildetem db-server – Filter und Rangfolge,
Labels ohne Neustart, alle drei Ausfallmodi, Attribute nur bei Änderung,
DB-Ausfall mit Nachlieferung, verlorene Bestätigung ohne Doppelschreiben,
Summen-/Zählerabweichung ohne Commit, Puffergrenze mit Zählervorrang,
Config- und Options-Flow. Beta-Build mit Steuerentitäten separat geprüft.

Nicht getestet: SQL-Skripte gegen eine echte TimescaleDB (Phase 0 auf dem
db-server).
