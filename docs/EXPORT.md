# Export: Stundenwerte aus lzs zurück in die HA-Langzeitstatistik

Ab 0.1.62 in jeder lzs. Die Beispiele zeigen die stabile Fassung (`lzs.…`), in der Beta heißen die Aktionen
`lzs_beta.…`. Von selbst läuft der Export nie: Er schreibt nur, wenn ihn jemand startet.

Der Export ist das Gegenstück zum Import: Der Import holt die Historie aus dem HA-Recorder nach lzs,
der Export schreibt Stundenwerte aus lzs in die **Langzeitstatistik** von Home Assistant. Gedacht ist
er für den Fall, dass die HA-Datenbank verloren ging oder Lücken hat – dann lassen sich
Energie-Dashboard und Statistik-Graphen aus lzs wieder füllen.

## Was er tut und was nicht

- **Nur Stundenwerte.** Die HA-Langzeitstatistik hat eine Zeile je Stunde. Der normale Verlauf
  (einzelne Zustände der letzten Tage) lässt sich in HA nicht sauber zurückschreiben und bleibt
  unberührt.
- **Kein neues SQL.** Gelesen wird über die vorhandene Funktion `werte()`; auf dem db-server muss
  mindestens `014_werte_luecken.sql` eingespielt sein.
- **Geschrieben wird nur über den offiziellen Weg des Recorders** (derselbe wie die HA-Aktion
  „Statistik importieren“), nie direkt in die HA-Datenbank.
- **Standard: nur fehlende Stunden.** Was in HA schon steht, bleibt unverändert – auch wenn lzs für
  die Stunde einen anderen Wert hat. Vor jedem Schreibblock wird nachgesehen, ob HA noch so aussieht
  wie beim Planen (siehe „Konflikte“).
- **Lücken bleiben Lücken.** Stunden mit Ausfall oder ohne Daten werden nicht geschrieben.
- **Die laufende und die vorige Stunde** bleiben HA überlassen.
- **Nach dem Schreiben wird nachgelesen.** Gezählt wird nur, was wirklich in der HA-Statistik steht.
  Steht dort etwas anderes, ist das ein Konflikt – er wird gemeldet, nicht überschrieben.

## Dienste

| Dienst | Wer | Zweck |
|---|---|---|
| `lzs.export_vorschau` | alle | Plant und zählt, schreibt nichts |
| `lzs.export_starten` | Administratoren | Schreibt im Hintergrund, Entität für Entität |
| `lzs.export_abbrechen` | Administratoren | Beendet den Lauf; Geschriebenes bleibt |

Es läuft immer nur ein Export je Eintrag: Ein zweiter Start wird abgelehnt, auch wenn der erste gerade
erst anläuft.

Der Stand steht im Sensor **„Export“** (bereit, laeuft, wartet, fertig, konflikte, abgebrochen, fehler)
mit Zählern und den letzten Protokoll-Einträgen als Attribute. **konflikte** heißt: durchgelaufen, aber
mindestens eine Entität wurde wegen eines Konflikts ausgelassen (siehe Protokoll). Nach einem
HA-Neustart läuft ein unterbrochener Export bei der unterbrochenen Entität weiter.

Ins Protokoll kommt nur, was zu beachten ist: Konflikte, Abweichungen, unsichere Zähler,
zurückgestellte Stunden, ungeprüft geschriebene Stunden und Hinweise zu angelegten Zählern.
Übersprungene Entitäten werden je Grund gezählt (`uebersprungen_gruende`, im Plan mit bis zu fünf
Beispielen je Grund).

### Angaben

| Feld | Vorgabe | Bedeutung |
|---|---|---|
| `quelle_entitaet`, `ziel_entitaet`, `uebergang` | – | Genau eine Entität, auch unter anderem Namen – siehe nächster Abschnitt |
| `zeitraum` | `alles` | `von_bis`, `bis`, `seit` oder `alles` – immer ganze, abgeschlossene Stunden. Ein `von` oder `bis`, das der gewählte Zeitraum nicht beachtet, wird abgelehnt – in der Oberfläche ist `alles` schon angehakt |
| `von`, `bis` | – | Beginn und Ende. Ohne `von` beginnt jede Entität bei ihrem ältesten Wert in lzs. Ortszeit ohne Offset wird abgelehnt, wenn es sie an der Zeitumstellung nicht oder zweimal gibt (dann z. B. `2026-10-25T02:00:00+01:00`) |
| `filter` | `regeln` | `regeln` (was lzs nach Regeln speichert, plus Auswahl), `alle` (alles im lzs-Register), `nur_auswahl` |
| `auswahl`, `ausschluss` | leer | Entitäten oder Muster mit `*` |
| `modus` | `fehlende` | `fehlende` oder `ueberschreiben` (ersetzt vorhandene Stunden, alte Werte werden gesichert) |
| `unveraendert` | aus | Auch Stunden schreiben, in denen kein neuer Wert kam |
| `minmax` | an | Minimum/Maximum und das genaue Stundenmittel aus den Rohdaten bestimmen, solange die noch da sind |
| `bei_abweichung` | `ueberspringen` | Zähler: `ueberspringen` (nur melden) oder `schreiben` |
| `neu_anlegen` | an | Auch Entitäten schreiben, für die HA noch keine Statistik führt – auch solche, die HA gar nicht kennt (siehe unten) |
| `art_unbekannt` | `ueberspringen` | Nur für Entitäten, deren Art weder HA noch das lzs-Logbuch kennt (oder deren Zählerart widersprüchlich ist): `ueberspringen`, `messwert` oder `zaehler`. Nur mit `filter: nur_auswahl` und einzeln genannten Entitäten, keine Muster mit `*` |

Beispiel – Vorschau für den Gaszähler seit dem 1. Dezember:

```yaml
action: lzs.export_vorschau
data:
  zeitraum: seit
  von: "2026-12-01 00:00:00"
  filter: nur_auswahl
  auswahl:
    - sensor.gas_kumuliert
```

## Eine einzelne Entität, auch unter anderem Namen

In beide Richtungen und mit denselben Feldern:

| Richtung | Dienste | Quelle | Ziel |
|---|---|---|---|
| lzs → Home Assistant | `export_vorschau`, `export_starten` | Entität in lzs | Langzeitstatistik der Entität in HA |
| Home Assistant → lzs | `import_vorschau`, `import_starten` | Entität im HA-Recorder | Entität in lzs |

| Feld | Bedeutung |
|---|---|
| `quelle_entitaet` | Von hier kommen die Werte. Genau eine Entität, kein Muster mit `*`. Es muss sie in HA nicht mehr geben: Beim Export zählt, was in lzs steht, beim Import, was der Recorder noch hat |
| `ziel_entitaet` | Dorthin werden sie geschrieben. Weglassen: dieselbe Entität, also 1:1 |
| `uebergang` | Nur für Zähler mit anderem Ziel: `pruefen` (Vorgabe), `fortlaufend` oder `neuer_zaehler` |

`zeitraum`, `von` und `bis` gelten wie sonst. `filter`, `auswahl` und `ausschluss` entfallen: Es geht um genau diese eine
Entität.

**1:1** – den Gaszähler aus lzs zurück nach HA:

```yaml
action: lzs.export_starten
data:
  quelle_entitaet: sensor.gas_kumuliert
```

**Anderer Name, lzs → HA** – die Historie von `sensor.strom1` unter `sensor.strom_neu` in HA:

```yaml
action: lzs.export_vorschau
data:
  quelle_entitaet: sensor.strom1
  ziel_entitaet: sensor.strom_neu
  zeitraum: von_bis
  von: "2026-01-01 00:00:00"
  bis: "2026-12-20 00:00:00"
```

**Anderer Name, HA → lzs** – was HA von `sensor.strom1` hat, in lzs unter `sensor.strom_neu`:

```yaml
action: lzs.import_vorschau
data:
  quelle_entitaet: sensor.strom1
  ziel_entitaet: sensor.strom_neu
```

Danach dieselben Angaben mit `export_starten` oder `import_starten`.

### Was dabei gilt

- **Nichts wird gemischt.** Geschrieben wird nur, wo das Ziel keinen eigenen Wert hat. Nur der Export kann mit
  `modus: ueberschreiben` vorhandene Stunden ersetzen, dann mit Sicherung. In lzs wird nie etwas ersetzt. Minimum und Maximum
  des Ziels bleiben dabei nicht neben dem Mittel der Quelle stehen: Kennt lzs keine, sind sie danach leer.
- **Nichts wird umgerechnet oder geraten.** Einheit und Art (Messwert oder Zähler) müssen passen, sonst wird mit Grund
  abgelehnt. Bei einem Tippfehler stehen ähnliche Namen in der Meldung.
- **Geht es nicht, steht der Grund sofort in der Antwort** auf den Start, nicht erst im Protokoll.
- **Der alte Name bleibt, wie er ist.** Es wird kopiert, nicht umbenannt. Woher die Werte stammen, steht beim Export im
  Protokoll (Art `herkunft`), beim Import ins Archiv in der Spalte `quelle` (`ha_import sensor.strom1`).

### Zähler: der Übergang

Zwei Zähler haben selten denselben Stand. Am Übergang zwischen den übernommenen und den eigenen Werten des Ziels muss
deshalb klar sein, was der Sprung bedeutet:

| `uebergang` | Wann | Was am Übergang zählt |
|---|---|---|
| `pruefen` | Vorgabe | Schreibt nur, wenn der Unterschied zu dem passt, was die Quelle sonst in dieser Zeit verbraucht (höchstens das Doppelte ihres größten Verbrauchs in gleich langer Zeit). Liefen beide nebeneinander, müssen sie zur selben Stunde denselben Stand zeigen. Sonst wird nichts geschrieben, und die Meldung nennt beide Stände |
| `fortlaufend` | derselbe Zähler unter neuem Namen | Der Unterschied ist Verbrauch |
| `neuer_zaehler` | ein anderer Zähler, z. B. nach einem Tausch | Der Sprung ist kein Verbrauch |

- **In HA** trägt jede Stunde eine fortlaufende Summe. Der Export rechnet sie so, dass das Energie-Dashboard am Übergang
  keinen falschen Verbrauch zeigt. Lief die Quelle neben dem Ziel her, verbindet ihr eigener Verbrauch beide Reihen genau,
  auch bei zwei verschiedenen Zählern (die brauchen trotzdem `neuer_zaehler`).
- **Rundung stört nicht:** Zeigt eine Integration ganze Einheiten und die andere Nachkommastellen, gilt das als derselbe Stand
  (bis zu einer Einheit, höchstens 1 %).
- Vorschau und Antwort nennen unter `uebergang` jeden Übergang mit beiden Ständen und seiner Art: `fortlaufend`,
  `gleichzeitig` (beide liefen nebeneinander und zeigen dasselbe), `neuer_zaehler` oder `unklar`.
- **In lzs** steht nur der Stand. Mit `neuer_zaehler` springt er dort sichtbar, wie bei jedem Zählertausch. Ein Sprung nach
  oben sieht in Graphen, die den Verbrauch aus dem Stand rechnen, wie Verbrauch aus.
- Hat HA für einen neuen Zähler noch keine eigene Zeile, werden die Stunden zurückgestellt (`ohne_anschluss`): einige
  Minuten warten und noch einmal starten.

### Import in eine andere Entität

- **Lücken bleiben Lücken.** War die Quelle ausgefallen oder endet sie, bevor das Ziel eigene Werte hat, steht dort eine
  Lücke, keine gerade Linie. Am Ende des Zeitraums genauso. Ein Ausfall der Quelle kommt nicht in die Ausfall-Liste des Ziels.
- **Kurze Aussetzer des Ziels bleiben.** Eine Lücke zwischen zwei eigenen Werten wird erst ab einer Stunde gefüllt.
- **Welche Zeit geht:** wie beim übrigen Import die letzten sieben Tage (genaue Werte) und alles vor `start_neu`
  (Stundenwerte). Dazwischen nimmt lzs nichts mehr an (Zone `gesperrt` in der Vorschau).
- **In Etappen von hinten nach vorn** importieren, also erst Februar, dann Januar. Umgekehrt bliebe im Archiv nach jeder
  Etappe die erste Stunde der nächsten leer, denn dort steht dann schon die Lücke, und das Archiv ersetzt nichts.
- **Noch einmal starten schadet nicht.** Ein abgebrochener Import wird mit denselben Angaben vervollständigt.
- **Sensoren mit sehr vielen Werten:** Bei einem Wert je Sekunde dauert das Planen einige Sekunden und braucht in HA kurz rund
  400 MB Arbeitsspeicher (sieben Tage auf einmal). HA läuft dabei weiter. Mit einem kürzeren Zeitraum wird es weniger.
- **Zurücknehmen** geht nur auf dem db-server: Archivstunden erkennt man an `quelle = 'ha_import sensor.strom1'`. Rohdaten
  tragen keine Herkunft. Deshalb erst die Vorschau ansehen: `ziel_frei` nennt die Zeiten, `uebernehmen` die Mengen.

### Grenzen

- Der Export führt nur die Statistik in HA zusammen. In lzs bleiben beide Namen getrennt, Graphen direkt aus lzs zeigen
  weiter zwei Entitäten.
- Umgekehrt ist der HA-Verlauf der letzten Tage kein Ziel: Dorthin schreibt der Export nie (siehe oben).
- Erst importieren, dann gleich exportieren: Der db-server rechnet Stunden- und Tageswerte nach einem Import erst nach, das
  dauert ein bis zwei Stunden. So lange sieht der Export die neuen Stunden noch nicht (`luecken` in der Vorschau).
- Wurde eine Entität in HA nur umbenannt, hat HA ihre Historie schon mitgenommen. Dann reicht ein Import 1:1 unter dem
  neuen Namen.

## Welche Entitäten exportiert werden

Je Entität wird eine von zwei Arten geschrieben, sonst wird sie mit Grund übersprungen:

- **Messwert** (HA führt ein Mittel): Mittel der Stunde – aus den Rohdaten, solange die noch da sind, sonst das
  Zeitmittel aus lzs (siehe „Mittel bei Ausfällen“).
- **Zähler** (HA führt eine Summe): Stand am Ende der Stunde und die fortlaufende Summe.

Maßgeblich ist die vorhandene HA-Statistik; gibt es noch keine, entscheidet die `state_class` der
Entität (`measurement` → Messwert, `total`/`total_increasing` → Zähler). Kennt HA auch die Entität
nicht, kommt die `state_class` aus dem lzs-Logbuch (nächster Abschnitt). Übersprungen wird unter
anderem, wenn

- die **Einheit** in lzs von der HA-Statistik abweicht (nichts wird umgerechnet; eine andere Schreibweise derselben
  Einheit wie Mbps und Mbit/s oder m3 und m³ zählt als gleich),
- ein Zähler in lzs als Mittelwert geführt wird (dann fehlt der Stand je Stunde) oder ein Messwert
  nur als letzter Wert,
- HA für die Statistik ein Kreismittel führt (Winkel, z. B. Windrichtung),
- es weder eine HA-Statistik noch eine `state_class` gibt – auch nicht im lzs-Logbuch.

Die Metadaten einer vorhandenen Statistik (Einheit, Art) werden nie verändert.

**Nicht statistikfähig:** Eine Langzeitstatistik führt HA nur für Sensoren. Automationen, Schalter,
Binärsensoren, Personen usw. aus dem lzs-Register werden deshalb nur gezählt
(`nicht_statistikfaehig`) und stehen weder in der Liste der Übersprungenen noch im Protokoll – dort
steht nur, was wirklich fehlt. Das gilt unabhängig von `neu_anlegen`. Ausnahme:
Führt HA für eine solche Entität schon eine Statistik (etwa aus einem früheren Import), gilt diese.

## HA kennt die Entität nicht (frisches oder wiederhergestelltes HA)

Gerade dafür ist der Export da: Auf einem leeren HA kennt HA keine einzige Entität aus lzs.

Um eine Statistik anzulegen, muss der Export wissen, ob sie ein Mittel oder eine Summe führt, und
in welcher Einheit. Das steht nicht im lzs-Register der Messdaten, aber im **lzs-Logbuch**
(Index-Gedächtnis, Tabelle `index_stand`): Dort hält lzs je Entität die letzte bekannte Einheit,
`device_class` und `state_class` fest. Der Export liest diesen Stand, wenn HA die Entität nicht
kennt, und legt die Statistik danach an – mit denselben Metadaten, die HA selbst anlegen würde.

- **Voraussetzung:** Das Logbuch ist eingeschaltet und mit seiner Datenbank verbunden. Sonst steht
  in der Vorschau der Hinweis „lzs-Logbuch nicht geladen“, und diese Entitäten werden übersprungen.
  Ein Lauf wartet kurz nach dem HA-Start bis zu drei Minuten darauf, dass das Logbuch seinen Stand
  geladen hat (Zustand „wartet“); danach geht es ohne weiter, mit Hinweis. Geht es um eine einzelne Entität unter
  anderem Namen, wartet er nur, wenn es auf die Art eines Zählers ankommt, den HA nicht (mehr) kennt.
- **Geraten wird nie** – auch nicht nach der Einheit (kWh heißt nicht Zähler: ein Akku-Füllstand in
  kWh ist ein Messwert).
- **Kennt auch das Logbuch die `state_class` nicht** (Entität war vor dem Logbuch schon weg, oder sie
  hatte nie eine), bleibt sie übersprungen. Wer die Art sicher weiß, gibt sie von Hand vor:
  `art_unbekannt: messwert` oder `zaehler` (wie `total_increasing`). Das geht nur für eine
  ausdrückliche Auswahl (`filter: nur_auswahl` mit `auswahl`), nie pauschal. Eine falsche Vorgabe
  scheitert meist an der lzs-Art: Ein Zähler braucht den Stand je Stunde (lzs-Art „letzter“), ein
  Messwert das Stundenmittel (lzs-Art „mittel“).
- **Die Einheit** stammt ebenfalls aus dem Logbuch und muss zur Einheit in lzs passen; sonst wird
  übersprungen. Die `device_class` aus dem Logbuch geht in die Einheitenklasse ein – wie bei HA
  (ppm bei Kohlenmonoxid ist eine andere Klasse als ppm allgemein).
- **Vorhandene Summen-Statistik, Entität fehlt:** Ob der Zähler fallen darf (`total`) oder bei einem
  starken Rückgang neu beginnt (`total_increasing`), steht nicht in der HA-Statistik. Das Logbuch gilt
  dafür nur, wenn seine Einheit zur Statistik passt. Widerspricht es (andere Einheit, oder kein
  Zähler), wird nicht entschieden: übersprungen mit Grund „Zählerart widersprüchlich“, von Hand
  lösbar mit `art_unbekannt: zaehler` (dann wie `total_increasing`). Kennt das Logbuch die Entität gar
  nicht, gilt wie bisher `total_increasing` (mit Hinweis).
- **Entität vorhanden, aber nicht verfügbar** (Integration eingerichtet, Gerät offline): HA zeigt
  dann keine `state_class`. Auch hier gilt der Stand aus dem Logbuch.
- **Winkel** (`measurement_angle`, Windrichtung) werden auch aus dem Logbuch nicht angelegt.

In der Vorschau steht unter `statistik_aus_logbuch` und `statistik_nach_vorgabe`, wie viele
Statistiken so entstünden; `uebersprungen_gruende` fasst die Gründe der Übersprungenen zusammen.

**Zähler, deren Entität später wiederkommt:** Ohne Entität beginnt die Summe bei 0, niemand führt sie
weiter. Legt HA die Entität später wieder an, zählt HA seine Summe selbst wieder ab 0 – an der Naht
fiele die Summe also zurück. Dann den Export für diese Entität einmal mit `modus: ueberschreiben`
wiederholen, und zwar über die **ganze** exportierte Reihe:

- `von` = Beginn der exportierten Reihe (oder ohne `von`, Modus `bis`),
- `bis` = genau HAs erste eigene Stunde (das Ende ist ausschließlich – diese Stunde selbst gehört nicht
  dazu und darf nicht ersetzt werden).

Dann hängt der Export die Historie rückwärts an HAs erste eigene Zeile, die Naht schließt ohne Sprung
(die frühen Summen werden dabei negativ – richtig so, es zählt nur die Differenz). Wird nur das Ende der
Reihe überschrieben, hält der unveränderte Anfang die Summe fest, und der Sprung bleibt. Liegt HAs eigene
Stunde im Zeitraum, fehlt der Anker danach, und alles wird zurückgestellt. Wer die Reihenfolge wählen
kann: erst die Integrationen in HA einrichten, dann exportieren.

**Anzeige in HA:** Für eine Statistik ohne Entität zeigt HA unter Einstellungen → Werkzeuge → Statistik (früher
Entwicklerwerkzeuge) den Hinweis, dass die Entität nicht mehr vorhanden ist, und bietet an, die Statistik zu löschen. Nicht
löschen – sonst ist der Export für diese Entität wieder weg.

## Stunden ohne neuen Wert (`unveraendert`)

Kommt in einer Stunde kein neuer Wert, führt lzs den letzten weiter. Ob der Sensor in dieser Zeit
wirklich verfügbar war, weiß lzs aber nur, wenn für ihn Fehler-Entitäten oder Ausfall-Markierungen
aktiv waren – für ältere Zeiträume und für Altdaten nicht. Deshalb werden diese Stunden in der
Vorgabe **nicht** geschrieben. Für Zähler ändert das nichts an Summe und Verbrauch; bei Messwerten
bleibt die Stunde leer. Mit `unveraendert: true` kommen sie dazu (dann mit Minimum = Maximum = Wert).
Für eine Entität, die es in HA nicht mehr gibt, endet der Export dabei mit der letzten Stunde, in der
wirklich ein Wert kam.

## Mittel bei Ausfällen

Fällt ein Sensor mitten in der Stunde aus, rechnet HA das Mittel nur über die Zeit, in der er da war. Der Export
rechnet genauso, und zwar wie HA selbst: aus den Rohdaten, je 5-Minuten-Abschnitt ein zeitgewichtetes Mittel,
daraus das Mittel der Stunde. Das Stundenmittel aus lzs führt dagegen den letzten Wert durch den Ausfall weiter
(Beispiel Gewächshaus: 6,20 statt 6,12 °C).

Lief lzs selbst eine Zeit lang nicht (Datenlücke), schreibt es danach nur Werte, die sich geändert haben. Der alte Wert
gilt deshalb weiter, außer die nächste Zeile kam in der Lücke oder bis 15 Minuten danach (HA lief gerade an) oder bringt
denselben Wert noch einmal (dann war der Sensor dazwischen weg): Dann zählt die Zeit bis dahin nicht mit.
Als Datenlücke gilt auch die Zeit, aus der lzs bei einem langen Ausfall des db-servers Werte verwerfen
musste, weil die Warteschlange voll war.

Drei Grenzen bleiben, alle nur für die Stunde, in der ein Sensor aus- oder wieder angeht. Zähler betrifft das nicht:

- **Rohdaten schon gelöscht** (älter als rund zehn Tage) oder `minmax` aus: Es gilt das Stundenmittel aus lzs.
- **Ausfälle, die lzs nicht aufzeichnet** (Ausnahme der Ausfall-Liste, Sperr-Profil für Fehler, z. B. Wechselrichter
  nachts): In lzs gilt der letzte Wert weiter, also auch hier. Bei einem Sensor, der nachts auf 0 stand, kann das
  Mittel weit daneben liegen (Netzfrequenz 4,3 statt 50 Hz, wenn er erst um 08:55 Uhr wiederkommt).
- **Neustart von HA:** Ungültige Zustände, solange HA herunterfährt (ab 0.1.64) oder startet, und in der Startsperre
  danach zeichnet lzs nicht auf (sonst wäre jeder Neustart ein Ausfall). Braucht ein Sensor einige Minuten, gilt so lange sein alter Wert; HA lässt
  die Zeit weg.

## Minimum und Maximum

lzs speichert je Stunde Mittel und letzten Wert, kein Minimum/Maximum. Geschrieben werden sie nur,
wo sie sich exakt bestimmen lassen: aus den Rohdaten, solange die noch vollständig da sind (rund
zehn Tage), einschließlich des Werts, der zu Stundenbeginn galt – so rechnet auch HA. War der Sensor
davor länger still, sucht der Export diesen Wert so weit zurück wie nötig. Für ältere Stunden bleiben Minimum und Maximum leer.

## Zähler: die fortlaufende Summe

Das Energie-Dashboard rechnet mit der Differenz der Summe von Stunde zu Stunde. Damit dort keine
Sprünge entstehen, hängt der Export die Summe an vorhandene HA-Zeilen an und verändert diese nie:

- **Lücke zwischen zwei HA-Zeilen:** Die Summe läuft von der Zeile davor vorwärts. Kommt sie nicht
  genau bei der Zeile danach an (Zählertausch, in lzs fehlende Werte), ist das eine **Abweichung**:
  Sie wird gemeldet und die Lücke nicht geschrieben (`bei_abweichung: schreiben` schreibt trotzdem,
  dann bleibt an der Nahtstelle ein Sprung).
- **Historie vor der ersten HA-Zeile** (HA-Datenbank neu aufgesetzt, HA zählt wieder ab 0): Die
  Stunden werden rückwärts an HAs erste Zeile gehängt. Die Summen davor sind dann negativ – das ist
  in Ordnung, es zählt nur die Differenz. Einen Schönheitsfehler gibt es: Vor der allerersten Zeile nimmt HA
  die Summe 0 an und zeigt deshalb im **ersten** Zeitabschnitt einmal die (negative) Anfangssumme als
  Verbrauch. Vorschau (`beginn_negativ`) und Protokoll (Art `beginn`) nennen die betroffenen Zähler.
  Wegbekommen: Einstellungen → Werkzeuge → Statistik (früher
  Entwicklerwerkzeuge) → Summe anpassen, bei der ersten Stunde der Reihe den richtigen Wert eintragen –
  HA verschiebt dann alle späteren Summen mit.
- **Stunden nach der letzten HA-Zeile:** Führt HA den Zähler selbst weiter, rechnet es seine Summe
  nur von seiner eigenen letzten Kurzzeit-Zeile aus weiter und beginnt ohne eine solche wieder bei 0.
  Solche Stunden werden deshalb **zurückgestellt** (`ohne_anschluss`), bis HA danach eine eigene
  Zeile geschrieben hat – das dauert nach dem Start von HA wenige Minuten. Dann den Export einfach
  noch einmal starten.
- **Entität gibt es in HA nicht mehr:** Niemand führt die Reihe weiter; sie hängt an der letzten
  HA-Zeile davor oder beginnt bei 0.

Rücksprünge des Zählers erkennt der Export wie HA (Stand fällt unter 90 % des vorigen → neuer Zyklus
ab 0).

### Rohdaten und Grenze des Verfahrens

**Solange die Rohdaten noch da sind** (rund zehn Tage), rechnet der Export den Zuwachs jeder Stunde aus
jedem einzelnen Wert – genau wie HA, mit derselben Rücksprung-Regel. Rücksprünge innerhalb der Stunde sind
damit kein Problem, auch nicht bei Zählern, die oft zurückspringen. Das gilt auch nach Stunden ohne neuen Wert
und am Übergang zu vorhandenen HA-Zeilen. Gelesen werden nur die Rohdaten, die für die zu schreibenden Stunden
nötig sind – ein Lauf, der wenig nachzutragen hat, ist deshalb schneller.

**Für ältere Stunden** kennt lzs je Stunde nur den letzten Stand:

- Springt der Zähler zurück und steigt in derselben Stunde wieder **über 90 % des vorigen Stands**, ist
  der Rücksprung in den Stundenständen nicht zu sehen (100 → 0 → 30 → 105 ergibt +5 statt +105).
  Das gilt auch für einen Rücksprung genau zur vollen Stunde. Ein Tageszähler um Mitternacht ist davon
  nicht betroffen (er steigt in der ersten Stunde nicht wieder auf 90 % des Vortags) – exakt ist die
  Summe aber nur, wenn das zutrifft. Zwischen zwei HA-Zeilen fällt ein verdeckter Rücksprung als
  Abweichung auf und wird nicht geschrieben; ohne HA-Zeile danach lässt er sich nicht erkennen.
- Zähler, die **oft** zurückspringen (mehr als einmal je zwölf Stunden, gezählt nur dort, wo die
  Rohdaten nicht mehr helfen), lassen sich so nicht sicher nachrechnen und werden übersprungen
  (`unsichere_zaehler`) – aber nur, wenn wirklich eine Stunde zu schreiben ist, die sich nicht genau
  rechnen lässt. Gemessen wird an der vergangenen Zeit: Ein Tageszähler,
  der nur tagsüber neue Werte hat (PV im Winter), springt einmal je 24 Stunden zurück und gilt als
  sicher.
- **Füllstände mit Zähler-Art:** Manche Geräte melden den Akku-Inhalt in Wh mit
  `state_class: total_increasing`, obwohl er beim Entladen sinkt. In den Stundenständen sieht ein starker
  Rückgang wie ein Neubeginn aus, die Summe würde viel zu groß. Bleibt nach einem Rückgang mehr als
  die Hälfte, aber weniger als 90 % stehen, ist das verdächtig; sind mehr als ein Viertel aller Rückgänge so
  flach, wird der Zähler übersprungen (`unsichere_zaehler`, Grund `fuellstand`). Kleine Rückgänge unter
  10 % allein stören nicht, die zieht der Export ab wie HA. Wo
  die Rohdaten noch da sind, wird er genau wie in HA gerechnet und geschrieben.
- **`state_class: total` mit `last_reset`** (z. B. die Kosten-Sensoren des Energie-Dashboards): HA beginnt
  bei jeder Rücksetzung neu, lzs kennt `last_reset` nicht. Sie werden übersprungen: mit
  eigenem Grund, wenn die Entität in HA vorhanden ist, sonst als unsicher (Grund `last_reset`), wenn der
  Zähler auf höchstens ein Zehntel springt oder HA zu seiner Statistik ein `last_reset` gespeichert hat.
  Ein `total` ohne Rücksetzungen (Bilanz, gespeicherte Energie) folgt weiter den Differenzen der Stände.
  Grenze: Kommt im gewählten Zeitraum keine Rücksetzung vor und kennt HA die Entität nicht, ist sie nicht
  zu erkennen – die Summe stimmt dann, solange auch wirklich keine war.
- Wer es besser weiß: `bei_abweichung: schreiben` schreibt auch unsichere Zähler – auf eigene Verantwortung.

## Überschreiben und Sicherung

Mit `modus: ueberschreiben` ersetzt der Export vorhandene Stunden, für die lzs einen Wert hat. Die
alten Werte stehen vorher in einer Datei im HA-Konfigurationsordner:
`lzs_export_sicherung/<domain>_<Lauf-ID>.jsonl` – eine Zeile je Stunde mit Statistik-ID, Stunde und
allen alten Werten. Stunden, die schon genauso in HA stehen, werden nicht angefasst. Felder, die der
Export nicht setzt (z. B. `last_reset`), bleiben erhalten.

Gesichert wird vor jedem Schreibblock. Steht eine Stunde dadurch mehrfach
in der Datei, gilt **die erste Zeile**: Sie hält den Wert vor dem ersten Schreiben.

## Konflikte

Ein **Konflikt** ist, wenn in HA etwas anderes steht, als der Export erwartet:

- **Vor dem Schreiben:** Vor jedem Block (bis 1.000 Stunden) liest der Export die betroffenen Stunden und
  die Metadaten erneut. Hat sich dort seit dem Planen etwas geändert (ein anderer Schreiber, etwa HA
  beim Nachholen nach einem Neustart oder ein zweiter Import), plant er die Entität neu – bis zu dreimal,
  dann gilt das als Konflikt. Ganz schließen lässt sich das Zeitfenster nur im Recorder
  selbst; während eines Exports sollte niemand sonst in dieselben Statistiken importieren.
- **Nach dem Schreiben:** Steht beim Nachlesen ein anderer Wert da als geschrieben (oder ein Minimum/
  Maximum, wo der Export ausdrücklich keines geschrieben hat), wird das nicht durch erneutes Planen
  „aufgelöst“, sondern gemeldet.

Eine Entität mit Konflikt wird ausgelassen und im Protokoll gemeldet (`konflikte`); der Lauf endet im
Zustand **konflikte**. Fehlt nach dem Schreiben nur etwas (der Recorder war noch nicht so weit), wird
wie bisher wiederholt.

Das gilt auch für andere Fehler: Ein Sensor, an dem der Export fünfmal scheitert, wird ausgelassen (`entitaeten_fehler`),
und der Lauf geht weiter. Scheitern drei nacheinander oder alle, endet er mit **fehler**. Die Vorschau beginnt nach 20 Sekunden
keine weitere Entität mehr; unter `gerechnet` steht, wie viele durchgerechnet sind.

**Abbruch und Neustart:** Was der Recorder schon angenommen hat, wird geschrieben, auch wenn der Lauf
danach abbricht. Das zählt als `stunden_ungeprueft` (mit Protokoll-Eintrag); ein neuer Export sieht diese Stunden als vorhanden an.

## Zähler im Sensor „Export“

| Attribut | Bedeutung |
|---|---|
| `stunden_geschrieben` | neu geschriebene Stunden (nachgelesen) |
| `stunden_ueberschrieben` | ersetzte Stunden (nur Modus `ueberschreiben`) |
| `schon_da`, `gleich` | in HA schon vorhanden / stand schon genauso drin |
| `luecken` | Stunden ohne brauchbaren Wert in lzs |
| `unveraendert_ausgelassen` | Stunden ohne neuen Wert, nicht geschrieben |
| `mit_minmax`, `ohne_minmax` | Messwert-Stunden mit / ohne Minimum und Maximum |
| `abweichungen`, `nicht_geschrieben` | Zähler-Lücken, die nicht anschließen, und ihre Stunden |
| `ohne_anschluss` | Zähler-Stunden am Ende, zurückgestellt bis HA weitergerechnet hat |
| `unsichere_zaehler` | Zähler, deren Summe sich nicht sicher nachrechnen lässt (zu viele Rücksprünge, Füllstand, `last_reset`) – im Protokoll mit Grund |
| `entitaeten_uebersprungen` | Gründe mit Anzahl in `uebersprungen_gruende` |
| `konflikte` | Entitäten mit Konflikt, ausgelassen (siehe Protokoll) |
| `entitaeten_fehler` | Entitäten, die wegen eines Fehlers ausgelassen wurden (siehe Protokoll, Art `fehler`) |
| `stunden_ungeprueft` | geschrieben, aber nicht nachgelesen (Lauf abgebrochen oder neu gestartet) |
| `statistik_neu` | Statistiken, die HA noch nicht kannte |
| `statistik_aus_logbuch` | davon nach dem lzs-Logbuch angelegt (HA kannte die Entität nicht) |
| `statistik_nach_vorgabe` | davon nach `art_unbekannt` angelegt |
| `nicht_statistikfaehig` | Entitäten, für die HA nie eine Statistik führt (Automation, Schalter ...) |

## Export von einer zweiten HA-Instanz aus

Auf einer Test-HA geht das mit der Beta (`lzs_beta`), die auf das Schema der laufenden Beta zeigt. Der Schalter
**„Beta aktiv“ bleibt dort aus** (so ist er nach dem Einrichten). Dann zeichnet die Test-HA nichts auf und lässt alles in
Ruhe, was für das ganze Schema gilt: Sperre der Notfall-API, Ausnahmen der Ausfall-Liste, offene Ausfälle, Lebenszeichen,
Arten und das Index-Logbuch (nur lesen). Lesen und Exportieren gehen trotzdem.

- **Den Schalter dort nicht einschalten**, auch nicht mit „nur Label“ und einem Label, das es nicht gibt: Der Eintrag gilt
  dann als aufzeichnend und ist wieder für das Gemeinsame zuständig. Zeichnen zwei Instanzen in dasselbe Schema auf, steht
  jeder Wert doppelt darin.
- **Das Logbuch bleibt an:** Aus ihm kommt die `state_class` der Entitäten, die die Test-HA nicht kennt.
- Die stabile Fassung hat diesen Schalter nicht. Sie gehört nur auf die HA, die auch aufzeichnen soll.

## Was offen ist

- Geprüft gegen einen echten HA-Recorder (HA 2026.2.3 und 2026.12.3, auch gegen HAs eigene
  Statistik-Rechnung) und gegen das echte `werte()` (PostgreSQL 17 mit TimescaleDB 2.32.1, volles Schema
  001–018), dazu im Betrieb: Test-HA (HA 2026.12.3) gegen den db-server. Einzelheiten im Prüfbericht. Nicht geprüft
  ist ein Ausfall des echten db-servers mitten im Lauf (nur nachgestellt).
- Ein „Rückgängig“ gibt es nicht; die Sicherungsdatei enthält dafür alles Nötige.
