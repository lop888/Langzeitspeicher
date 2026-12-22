"""0.1.54: Notfall-API, Seite – Achsenbeschriftung und Vorwahl der Quelle (JavaScript, läuft mit node).

Anlass (db-server 20.12.2026): Ein Einspeisezähler bewegte sich in einer Woche um 0,2 kWh; die Achse zeigte
dreimal „9.240,8“, weil große Zahlen fest auf eine Nachkommastelle gerundet wurden.
"""

from __future__ import annotations

import importlib.util
import json
import pathlib
import re
import shutil
import subprocess

import pytest

_PFAD = pathlib.Path(__file__).resolve().parent.parent / "server" / "notfall_api" / "lzs_notfall_api.py"
_spec = importlib.util.spec_from_file_location("lzs_notfall_api_seite", _PFAD)
napi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(napi)

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node fehlt")


def _js(ausdruck: str):
    """skala() und zahl() aus der ausgelieferten Seite herauslösen und in node auswerten."""
    js = napi.SKRIPT
    zahl = re.search(r"const zahl = .*?;\n", js, re.S).group(0)
    skala = re.search(r"function skala\(werte\) \{.*?\n\}\n", js, re.S).group(0)
    r = subprocess.run(["node", "-e", f"{zahl}\n{skala}\nconsole.log(JSON.stringify({ausdruck}));"],
                       capture_output=True, text=True, encoding="utf-8", timeout=30)   # 0.1.56: nicht die Kodierung des Systems (Windows: cp1252)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def _achse(werte: list[float]) -> tuple[list[str], dict]:
    d = _js(f"(() => {{ const s = skala({json.dumps(werte)}); "
            f"return {{s, texte: s.marken.map((w) => zahl(w, s.stellen))}}; }})()")
    return d["texte"], d["s"]


@pytest.mark.parametrize("werte", [
    [9240.71, 9240.74, 9240.80, 9240.87],        # der Fall vom db-server: 0,2 kWh in einer Woche
    [9240.7001, 9240.7003],                      # noch enger
    [1206.4, 1238.3, 1420.0],                    # Leistung in W
    [0.0, 0.004, 0.009],
    [-3.2, 4.1],
    [21.4, 21.9, 22.3],
    [5.0, 5.0, 5.0],                             # konstant
    [0.0],
    [123456.0, 987654.0],
    [],
])
def test_achse_jede_beschriftung_einmal_und_im_bereich(werte) -> None:
    texte, s = _achse(werte)
    assert 3 <= len(texte) <= 12, texte
    assert len(set(texte)) == len(texte), f"doppelte Beschriftung: {texte}"
    assert all(s["lo"] - 1e-9 <= m <= s["hi"] + s["schritt"] * 1e-6 for m in s["marken"])
    if werte:
        assert s["lo"] <= min(werte) and max(werte) <= s["hi"]


def test_achse_runde_werte_und_passende_stellen() -> None:
    texte, s = _achse([9240.71, 9240.87])
    assert s["stellen"] == 2 and texte[0].startswith("9.240,") and all(len(t.split(",")[1]) == 2 for t in texte)
    texte, s = _achse([1206.4, 1420.0])
    assert s["stellen"] == 0 and s["schritt"] == 50 and "1.250" in texte
    texte, s = _achse([21.4, 22.3])
    assert s["stellen"] == 1 and s["schritt"] == 0.2


def test_zahl_ohne_stellen_bis_drei_nachkommastellen() -> None:
    assert _js("[zahl(9240.8712), zahl(1234.5), zahl(8), zahl(null), zahl(9240.8712, 1)]") == [
        "9.240,871", "1.234,5", "8", "–", "9.240,9"]


def test_vorwahl_und_beschriftung_der_quellen() -> None:
    js = napi.SKRIPT
    # Vorwahl: frei vor erreichbar (gesperrt) vor „SQL 880 fehlt“
    wahl = re.search(r"const erste = (.*?);\n", js).group(1)
    r = subprocess.run(["node", "-e", f"""
const f = (liste) => {{ const erste = {wahl}; return erste && erste.kennung; }};
console.log(JSON.stringify([
  f([{{kennung: "stabil", frei: false, fehler: "SQL 880 fehlt"}}, {{kennung: "beta", frei: false, fehler: null}}]),
  f([{{kennung: "stabil", frei: false, fehler: null}}, {{kennung: "beta", frei: true, fehler: null}}]),
  f([{{kennung: "stabil", frei: false, fehler: "x"}}, {{kennung: "beta", frei: false, fehler: "y"}}]),
  f([]) || null]));"""], capture_output=True, text=True, encoding="utf-8", timeout=30)   # 0.1.56: nicht die Kodierung des Systems (Windows: cp1252)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["beta", "beta", "stabil", None]
    assert 'sql_fehlt: "SQL 880 fehlt"' in js and 'nicht_erreichbar: "nicht erreichbar"' in js


# ------------------------------------------------- 0.1.58: späte Antworten

_BROWSER = r"""
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch(); const s = await b.newPage();
  const warten = {};                       // Pfad-Teil -> ms
  const liste = [{kennung: "a", name: "A", frei: true, seit: null, fehler: null, zustand: "frei"},
                 {kennung: "b", name: "B", frei: false, seit: null, fehler: null, zustand: "gesperrt"}];
  const teile = JSON.parse(process.argv[2]);
  await s.route("**/*", async (r) => {
    const u = new URL(r.request().url());
    if (u.pathname === "/") return r.fulfill({contentType: "text/html; charset=utf-8", body: teile.seite});
    if (u.pathname === "/app.js") return r.fulfill({contentType: "text/javascript; charset=utf-8", body: teile.skript});
    if (u.pathname === "/app.css") return r.fulfill({contentType: "text/css", body: teile.stil});
    const eid = u.searchParams.get("eid"), q = u.searchParams.get("q");
    const ms = u.pathname === "/api/verlauf" || eid === "sensor.langsam" || q === "lan" ? 600 : 10;
    await new Promise((f) => setTimeout(f, ms));
    let d = liste;
    if (u.pathname === "/api/suche") d = [{entity_id: q === "lan" ? "sensor.langsam" : "sensor.schnell", einheit: q === "lan" ? "kWh" : "W"}];
    if (u.pathname === "/api/wert") d = {entity_id: eid, einheit: null, zeit: "2026-12-21T10:00:00+00:00", wert: eid === "sensor.langsam" ? 1 : 2, text: null, ausfall_seit: null};
    if (u.pathname === "/api/verlauf") d = {entity_id: eid, von: "2026-12-21T09:00:00+00:00", bis: "2026-12-21T10:00:00+00:00", punkte: [["2026-12-21T09:30:00+00:00", 5, null, "wert"]]};
    return r.fulfill({contentType: "application/json", body: JSON.stringify(d)});
  });
  await s.goto("http://notfall.test/"); await s.waitForSelector(".quelle");
  const aus = {};
  const waehle = (e) => s.evaluate((x) => { waehlen({entity_id: x, einheit: "kWh"}); }, e);
  // 1. Der langsame Wert der vorigen Wahl kommt nach dem schnellen der neuen
  await waehle("sensor.langsam"); await waehle("sensor.schnell"); await s.waitForTimeout(900);
  aus.wert = [await s.textContent("#w_eid"), await s.textContent("#w_wert")];
  // 2. Verlauf lädt noch, dann wird eine andere Entität gewählt
  await s.click('button[data-z="stunde"]'); await waehle("sensor.schnell2"); await s.waitForTimeout(900);
  aus.graph_zu = await s.evaluate(() => document.getElementById("graphbox").hidden);
  aus.eid = await s.textContent("#w_eid");
  // 3. normaler Verlauf geht weiter
  await s.click('button[data-z="stunde"]'); await s.waitForTimeout(900);
  aus.graph_auf = await s.evaluate(() => !document.getElementById("graphbox").hidden);
  // 4. Suche: Antwort zu "lan" kommt nach der zu "schnell"
  await s.fill("#eingabe", "lan"); await s.waitForTimeout(450); await s.fill("#eingabe", "schnell"); await s.waitForTimeout(1200);
  aus.vorschlag = await s.textContent("#vorschlaege");
  // 5. Während ein Wert der freien Quelle lädt, wird die gesperrte gewählt: Der Hinweis bleibt stehen
  await waehle("sensor.langsam"); await s.click('.quelle[data-k="b"]'); await s.waitForTimeout(900);
  aus.sperre = await s.evaluate(() => !document.getElementById("sperre").hidden && document.getElementById("wertbox").hidden);
  console.log(JSON.stringify(aus)); await b.close();
})().catch((e) => { console.error(e); process.exit(1); });
"""


def _playwright_da() -> bool:
    if shutil.which("node") is None:
        return False
    return subprocess.run(["node", "-e", 'const p=require("playwright");if(!require("fs").existsSync(p.chromium.executablePath()))process.exit(1)'],
                          capture_output=True, text=True, encoding="utf-8", timeout=30).returncode == 0


def test_spaete_antwort_gehoert_nicht_zur_neuen_wahl(tmp_path) -> None:
    """Vorher zeigte die Seite Wert oder Verlauf der vorigen Entität unter dem Namen der neuen."""
    if not _playwright_da():
        pytest.skip("Playwright mit Chromium fehlt")
    datei = tmp_path / "seite.js"
    datei.write_text(_BROWSER, encoding="utf-8")
    teile = json.dumps({"seite": napi.SEITE, "skript": napi.SKRIPT, "stil": napi.STIL})
    r = subprocess.run(["node", str(datei), teile], capture_output=True, text=True, encoding="utf-8", timeout=90)
    assert r.returncode == 0, r.stderr
    d = json.loads(r.stdout)
    assert d["wert"] == ["sensor.schnell", "2"]
    assert d["eid"] == "sensor.schnell2" and d["graph_zu"] and d["graph_auf"]
    assert d["sperre"], "der Sperr-Hinweis der neuen Quelle bleibt"
    assert "sensor.schnell" in d["vorschlag"] and "sensor.langsam" not in d["vorschlag"]
