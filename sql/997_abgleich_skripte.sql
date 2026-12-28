-- Langzeitspeicher (lzs) – Abgleich: stimmen die Funktionen auf dem Server mit den Skripten überein?
--   sudo -u postgres psql -d homeassistant -v schema=lzs_test -f 997_abgleich_skripte.sql
--
-- NUR LESEN. Vergleicht den Text jeder Funktion/Prozedur (md5 von prosrc) mit der
-- jeweils letzten Fassung in 001–018 und den Board-Skripten 842–845. Sechs davon gibt es seit 0.1.65 auch in der Fassung aus
-- 861 (falsche Uhr) oder 862 (schneller lesen), beide freiwillig: Jede dieser Fassungen gilt als „gleich“. (Stand 0.1.57, 21.12.2026: archiv_importieren aus dem erneut
-- eingespielten 016 nimmt die Sperre von Anfang an – vorher steht es als "abweichend"; Stand 0.1.55b, 21.12.2026: lzs_archiv_tag aus dem erneut
-- eingespielten 016 komprimiert das Archiv – vorher steht es als "abweichend"; groessen_mb, groessen_mb_basis und archiv_groessen
-- aus 840/846 stehen nicht in der Liste und erscheinen als nur_server; Stand 0.1.54b, 20.12.2026: _luecken und werte aus dem
-- erneut eingespielten 018 (zweite Korrektur) – vorher stehen sie als "abweichend"; Stand 0.1.51, 19.12.2026: _marken_festschreiben,
-- _luecken und werte aus dem korrigierten 018 – wer 018 aus 0.1.50 eingespielt hat, sieht diese drei als
-- "abweichend", bis 018 erneut eingespielt ist; 0.1.50: lzs_aufraeumen,
-- _lzs_pruefen_und_grenze, _zeitmittel_rechnen, _luecken und werte aus 018, dazu _marken_festschreiben – nach einem erneuten
-- Einspielen älterer Skripte 017 und 018 als letzte noch einmal; 0.1.49: werte, _luecken und _zeitmittel_rechnen aus 017; 0.1.47: lzs_archiv_tag aus
-- 016 übernimmt die Merker vor dem Nachrechnen – 016 erneut einspielen; 0.1.45: Import-Funktionen aus 016 neu; 0.1.44: _luecken und lieferung_aufraeumen aus 015, dazu _luecken_festschreiben; 012 ohne
-- Funktionen; groessen_mb aus 840 steht nicht in der Liste und erscheint als nur_server).
--   gleich      = Server hat genau die Fassung aus dem Skript
--   abweichend  = Server hat eine andere Fassung (älter/neuer/von Hand geändert)
--   fehlt       = im Skript, nicht auf dem Server
--   nur_server  = auf dem Server, in keinem Skript
\set ON_ERROR_STOP on
\pset footer off
\pset pager off
\if :{?schema}
\else
\set schema lzs_test
\endif
SELECT set_config('lzs.ziel', :'schema', false) AS schema;

WITH soll(name, md5, skript) AS (VALUES
    ('_attribute_aufraeumen', 'b29831074eeed4664765624b579488d4', '010_roh_behalten.sql'),
    ('_fehler_entitaet_vorgaben', 'b420499a3845b0a57e08a0d20a4e70e1', '013_fehler_entitaeten.sql'),
    ('ausfaelle', '12845f046088e5d9eeb0dc382f336cc1', '842_fehler_ausnahmen.sql'),
    ('_ausfaelle_alle', '69d55db48680e2228a45d38f649352ec', '844_fehler_board_schnell.sql'),
    ('_fehler_ausgenommen', '7587595e12d97dc1c0008a5c967ce569', '842_fehler_ausnahmen.sql'),
    ('fehler_board', 'f8f78d21366db3148f3ca6f80da4bceb', '845_fehler_board_vorausrechnen.sql'),
    ('fehler_board_live', '10cc3c693c9fe285c76a156917ec605a', '844_fehler_board_schnell.sql'),
    ('fehler_board_rechnen', '55ad8e52c8a214bd470c822fe53c97e0', '845_fehler_board_vorausrechnen.sql'),
    ('fehler_ausnahmen_lesen', '60118387e8f0830d05967973f06b131b', '843_fehler_ausnahmen_ha.sql'),
    ('setze_fehler_ausnahmen', 'f111536cde17c5d6711db0b7f09c1884', '843_fehler_ausnahmen_ha.sql'),
    ('ausfall_rangliste', '19c7e93e7cb31b76b2d69e320be46ccf', '013_fehler_entitaeten.sql'),
    ('_lzs_pruefen_und_grenze', 'f16da3f93792c2805ab4d9838e44bc5d', '018_markierungen.sql'),
    ('_roh_behalten_begrenzen', '7a7271acbb9bd617f38d55e1b41d7d01', '011_kuerzen_utc.sql'),
    ('_roh_behalten_max_zeilen', 'a564745d6e19c1f0058340ffb6b97886', '010_roh_behalten.sql'),
    ('_roh_behalten_sichern', '98dca1e164ea841fe055b65780a0ec67', '010_roh_behalten.sql'),
    ('_stufe_tabelle', '503309b84580b984080368ac1d46c385', '006_aufraeumen_sicher.sql'),
    ('_zeitmittel_rechnen', '51ea4f9e3235be6399f6d4183026ddee', '018_markierungen.sql'),
    ('_zm_ende', '1d9619d47312d32cca53bcd86a96ce63', '009_zeitmittel.sql'),
    ('_zm_raster', '5461d100368c1b45ba14701922cccf12', '009_zeitmittel.sql'),
    ('entitaet_nummer', '171e9e5070db4f4ad898a7bcf6a20296', '003_abfrage.sql'),
    ('groessen', 'b45b2687f547aedf69e6a662338ad285', '003_abfrage.sql'),
    ('lieferung_aufraeumen', '44625b4bbbbb4b61e038265fa9465d2e', '015_luecken_schnell.sql'),
    ('_luecken_festschreiben', '3ae19af153a667992ec48e8a9746abe0', '015_luecken_schnell.sql'),
    ('_marken_festschreiben', '1ca4c02ff4daafe7498feae6abc1ed0b', '018_markierungen.sql'),
    ('import_grenzen', 'f705e95a992bf9f85837c19ef36bc208', '016_import.sql'),
    ('archiv_importieren', 'd8491cfa3309205c1b6f012b376c3bc4', '016_import.sql'),
    ('import_bestand', '4e1964afb1b1151f4d70247fcfbe9fe1', '016_import.sql'),
    ('lzs_archiv_tag', '071bb508e55a82aa05155f1e21058b14', '016_import.sql'),
    ('lzs_aufraeumen', 'eaa531053689728dc001805396348a7a', '018_markierungen.sql'),
    ('lzs_zeitmittel', '47d00c09f07e6f8f3c16077d1d13b580', '009_zeitmittel.sql'),
    ('register_attribut', '40d8f2108ba728d00f723cd569b41b0d', '010_roh_behalten.sql'),
    ('register_entitaet', '9aa9f60fcf7faa0b90db978c3ff19e0f', '001_grundschema.sql'),
    ('setze_art', 'a338fa10eaf274405ce3764d70189c6c', '001_grundschema.sql'),
    ('setze_roh_behalten', '4a326d8cd5501eae738ef8d60b2a2c2b', '010_roh_behalten.sql'),
    ('start_neu', 'b7684aba8197ab7225507f2bb74a8a67', '002_stufen.sql'),
    ('stufe_wasserstand', 'a1715f1e6caee70067a0ec2a54e95fca', '006_aufraeumen_sicher.sql'),
    ('tag_ende', '3efa76938006bf31f263050f4b13052b', '006_aufraeumen_sicher.sql'),
    ('werte', 'bdb799e455368199f48b58931035c3a4', '018_markierungen.sql'),
    ('_luecken', '8ea2822c3cb6af8ac0c73dde05915296', '018_markierungen.sql'),
    ('zeitmittel_neu_ab', '5dc9ec71bc9b94a2dc93d6b135cbeec9', '009_zeitmittel.sql')
), freiwillig(name, md5, skript) AS (VALUES
    ('lieferung_aufraeumen', '68a711c941558182e780c1013e3d875e', '861_uhr_absichern.sql'),
    ('lzs_aufraeumen', '86701b87b9c3dd1b1ae2ed7e1ac49e3d', '861_uhr_absichern.sql'),
    ('lzs_zeitmittel', 'c5e0945eae2b50e36e8820ac97bf923e', '861_uhr_absichern.sql'),
    ('_luecken', 'dc6a4056a5931e185d547d83cf179d07', '862_lesen_schnell.sql'),
    ('_luecken_festschreiben', '2b6eede55686c3121e38a0e38c1e05f6', '862_lesen_schnell.sql'),
    ('werte', '24c29f0951a74c72a061dda8fb190eab', '862_lesen_schnell.sql')
), ist AS (
    SELECT p.proname AS name, md5(p.prosrc) AS md5, count(*) OVER (PARTITION BY p.proname) AS anzahl
    FROM pg_proc p
    WHERE p.pronamespace = current_setting('lzs.ziel')::regnamespace
)
SELECT coalesce(s.name, i.name) AS funktion, coalesce(f.skript, s.skript) AS skript,
       CASE WHEN i.name IS NULL THEN 'fehlt'
            WHEN s.name IS NULL THEN 'nur_server'
            WHEN i.md5 IN (s.md5, f.md5) THEN 'gleich'
            ELSE 'abweichend' END AS ergebnis,
       i.anzahl AS fassungen_auf_server
FROM soll s FULL JOIN ist i USING (name) LEFT JOIN freiwillig f ON f.name = i.name AND f.md5 = i.md5
ORDER BY (CASE WHEN i.md5 IN (s.md5, f.md5) THEN 1 ELSE 0 END), 1;

\echo
\echo 'Zusammenfassung:'
WITH soll(name, md5) AS (VALUES
('_attribute_aufraeumen','b29831074eeed4664765624b579488d4'),('_fehler_entitaet_vorgaben','b420499a3845b0a57e08a0d20a4e70e1'),('ausfaelle','12845f046088e5d9eeb0dc382f336cc1'),('_ausfaelle_alle','69d55db48680e2228a45d38f649352ec'),('_fehler_ausgenommen','7587595e12d97dc1c0008a5c967ce569'),('fehler_board','f8f78d21366db3148f3ca6f80da4bceb'),('fehler_board_live','10cc3c693c9fe285c76a156917ec605a'),('fehler_board_rechnen','55ad8e52c8a214bd470c822fe53c97e0'),('fehler_ausnahmen_lesen','60118387e8f0830d05967973f06b131b'),('setze_fehler_ausnahmen','f111536cde17c5d6711db0b7f09c1884'),('ausfall_rangliste','19c7e93e7cb31b76b2d69e320be46ccf'),('_lzs_pruefen_und_grenze','f16da3f93792c2805ab4d9838e44bc5d'),('_roh_behalten_begrenzen','7a7271acbb9bd617f38d55e1b41d7d01'),('_roh_behalten_max_zeilen','a564745d6e19c1f0058340ffb6b97886'),('_roh_behalten_sichern','98dca1e164ea841fe055b65780a0ec67'),('_stufe_tabelle','503309b84580b984080368ac1d46c385'),('_zeitmittel_rechnen','51ea4f9e3235be6399f6d4183026ddee'),('_zm_ende','1d9619d47312d32cca53bcd86a96ce63'),('_zm_raster','5461d100368c1b45ba14701922cccf12'),('entitaet_nummer','171e9e5070db4f4ad898a7bcf6a20296'),('groessen','b45b2687f547aedf69e6a662338ad285'),('lieferung_aufraeumen','44625b4bbbbb4b61e038265fa9465d2e'),('_luecken_festschreiben','3ae19af153a667992ec48e8a9746abe0'),('_marken_festschreiben','1ca4c02ff4daafe7498feae6abc1ed0b'),('import_grenzen','f705e95a992bf9f85837c19ef36bc208'),('archiv_importieren','d8491cfa3309205c1b6f012b376c3bc4'),('import_bestand','4e1964afb1b1151f4d70247fcfbe9fe1'),('lzs_archiv_tag','071bb508e55a82aa05155f1e21058b14'),('lzs_aufraeumen','eaa531053689728dc001805396348a7a'),('lzs_zeitmittel','47d00c09f07e6f8f3c16077d1d13b580'),('register_attribut','40d8f2108ba728d00f723cd569b41b0d'),('register_entitaet','9aa9f60fcf7faa0b90db978c3ff19e0f'),('setze_art','a338fa10eaf274405ce3764d70189c6c'),('setze_roh_behalten','4a326d8cd5501eae738ef8d60b2a2c2b'),('start_neu','b7684aba8197ab7225507f2bb74a8a67'),('stufe_wasserstand','a1715f1e6caee70067a0ec2a54e95fca'),('tag_ende','3efa76938006bf31f263050f4b13052b'),('werte','bdb799e455368199f48b58931035c3a4'),('_luecken','8ea2822c3cb6af8ac0c73dde05915296'),('zeitmittel_neu_ab','5dc9ec71bc9b94a2dc93d6b135cbeec9')
), freiwillig(name, md5) AS (VALUES
    ('lieferung_aufraeumen', '68a711c941558182e780c1013e3d875e'),
    ('lzs_aufraeumen', '86701b87b9c3dd1b1ae2ed7e1ac49e3d'),
    ('lzs_zeitmittel', 'c5e0945eae2b50e36e8820ac97bf923e'),
    ('_luecken', 'dc6a4056a5931e185d547d83cf179d07'),
    ('_luecken_festschreiben', '2b6eede55686c3121e38a0e38c1e05f6'),
    ('werte', '24c29f0951a74c72a061dda8fb190eab')
), ist AS (
    SELECT p.proname AS name, md5(p.prosrc) AS md5 FROM pg_proc p
    WHERE p.pronamespace = current_setting('lzs.ziel')::regnamespace
)
SELECT count(*) FILTER (WHERE coalesce(f.md5, s.md5) = i.md5) AS gleich,
       count(*) FILTER (WHERE coalesce(f.md5, s.md5) <> i.md5) AS abweichend,
       count(*) FILTER (WHERE i.name IS NULL) AS fehlt,
       count(*) FILTER (WHERE s.name IS NULL) AS nur_server
FROM soll s FULL JOIN ist i USING (name) LEFT JOIN freiwillig f ON f.name = i.name AND f.md5 = i.md5;
