"""Wind-Job gegen künstliche ICON-D2-Dateien (tests/synth.py): Umrechnung auf Höhen, Mittel, Zeit, Plätze, Dateiformat."""
from __future__ import annotations

import functools
import http.server
import os
import sys
import tempfile
import threading

import numpy as np

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from fcy_daten import format as F  # noqa: E402
from fcy_daten import netz  # noqa: E402
from fcy_daten import wind  # noqa: E402
from tests import synth  # noqa: E402

FT = 0.3048
KT = 1.943844


def server(wurzel):
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=wurzel)
    http.server.SimpleHTTPRequestHandler.log_message = lambda *a, **k: None
    s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), h)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s


def test_wind_ende_zu_ende():
    with tempfile.TemporaryDirectory() as tmp:
        wurzel = os.path.join(tmp, "dwd")
        synth.schreibe(wurzel)
        # neuerer Lauf, der beim DWD erst zum Teil liegt: darf nicht genommen werden
        for st in range(0, 20):
            synth.ablage(wurzel, "2026102415", "T_2M", st, synth.grib(np.full(synth.CLAT.size, 290.0)))
        csvp = os.path.join(tmp, "airports.csv")
        open(csvp, "w").write(synth.PLAETZE_CSV)
        s = server(wurzel)
        aus = os.path.join(tmp, "wind.bin")
        cache = os.path.join(tmp, "cache", "hhl.npz")
        def lauf(ziel):
            return wind.main(["--aus", ziel, "--quelle", f"http://127.0.0.1:{s.server_address[1]}", "--gebiet", *map(str, synth.GEBIET),
                              "--jetzt", "2026-10-24T17:10:00", "--plaetze", csvp, "--threads", "8", "--hhl-cache", cache])
        assert lauf(aus) == 0 and os.path.exists(cache)
        # zweiter Lauf mit den Flächenhöhen aus dem Zwischenspeicher (wie jeder Lauf nach dem ersten auf GitHub)
        aus2 = os.path.join(tmp, "wind2.bin")
        rc = lauf(aus2)
        # dritter Lauf: Zwischenspeicher von einem anderen Modellgitter → Flächenhöhen neu laden, gleiches Ergebnis
        z = dict(np.load(cache))
        np.savez_compressed(cache, ebenen=z["ebenen"], hhl=z["hhl"][:, ::-1] + 100, kennung="00" * 16)
        aus3 = os.path.join(tmp, "wind3.bin")
        assert lauf(aus3) == 0
        s.shutdown()
        assert rc == 0
        daten = open(aus, "rb").read()
        d2 = open(aus2, "rb").read()
        k1, k2 = F.kopf_lesen(daten, b"FCYW"), F.kopf_lesen(d2, b"FCYW")
        assert d2[F.KOPF_BYTES:] == daten[F.KOPF_BYTES:] and {x: k1[x] for x in k1 if x != "erzeugt"} == {x: k2[x] for x in k2 if x != "erzeugt"}, \
            "Lauf mit Zwischenspeicher weicht ab"
        assert open(aus3, "rb").read()[F.KOPF_BYTES:] == daten[F.KOPF_BYTES:], "Lauf nach Wechsel des Modellgitters weicht ab"
        K = F.kopf_lesen(daten, b"FCYW")
        assert K["lauf"] == "2026-10-24T12:00:00Z"
        g = K["gitter"]
        assert (g["lat0"], g["lon0"], g["nlat"], g["nlon"]) == (47.0, 9.0, 11, 16), g
        hs = synth.gelaende()
        fehler = []
        geprueft = 0
        for i in range(g["nlat"]):
            for j in range(g["nlon"]):
                p = F.lese_wind_punkt(daten, i, j)
                lat, lon = g["lat0"] + i * 0.1, g["lon0"] + j * 0.1
                drin = (np.abs(synth.CLAT - lat) < 0.05) & (np.abs(synth.CLON - lon) < 0.05)
                box = hs[drin]
                for si, st in enumerate(K["schritte_h"]):
                    for ai, hft in enumerate(K["hoehen_ft"]):
                        z = hft * FT
                        anteil = float((box <= z).mean())
                        u, v, t = (int(x) for x in p[si, ai])
                        if anteil < 0.4:           # Grenze 50 % der erwarteten Zellen; nahe der Grenze nicht geprüft
                            if (u, v, t) != (F.FEHLT_I8,) * 3:
                                fehler.append(("sollte fehlen", i, j, st, hft, u, v, t))
                            continue
                        soll = (np.clip(np.rint(synth.u_f(z, st) * KT), -127, 127),
                                np.clip(np.rint(synth.v_f(z, st) * KT), -127, 127),
                                np.rint(synth.t_f(z) - 273.15))
                        if anteil == 1.0:
                            geprueft += 1
                            # gerundet auf ganze kt/°C: höchstens 0,5 daneben, dazu 0,05 für die GRIB-Packung der Testdaten
                            exakt = (synth.u_f(z, st) * KT, synth.v_f(z, st) * KT, synth.t_f(z) - 273.15)
                            if any(abs(x - e) > 0.55 for x, e in zip((u, v, t), exakt)):
                                fehler.append(("Wert", i, j, st, hft, (u, v, t), soll))
        assert geprueft > 1000, geprueft
        assert not fehler, fehler[:10]
        # Plätze: EDTX (Berg, Modellhöhe am Gipfel), EDTY; EDTZ außerhalb; Hubschrauberplatz nicht
        assert K["plaetze"]["anzahl"] == 2
        a = F.lese_platz(daten, "EDTX")
        assert a is not None and F.lese_platz(daten, "EDTZ") is None
        k = int(np.argmin((synth.CLAT - 47.5) ** 2 + ((synth.CLON - 9.5) * np.cos(np.radians(47.5))) ** 2))
        korr = 0.0065 * (hs[k] - 1300 * FT)
        st = 7
        soll = [290 + 0.1 * st - 273.15 + korr, 280 - 273.15 + korr, (101500 + 10 * st) / 100, 2 * KT, 1 * KT, 8 * KT]
        assert np.allclose(a[st], soll, atol=0.051), (a[st], soll)
        assert np.isnan(a[0, 5])          # vmax_10m fehlt bei +0 h
        print(f"ok: {geprueft} Werte geprüft, Datei {len(daten)} Byte")


def test_mittler_lage_und_rand():
    """Felder „Breite“ und „Länge“ landen am richtigen Gitterpunkt; außerhalb des Modellgebiets fehlt der Wert."""
    m = wind.Mittler(synth.CLAT, synth.CLON, gebiet=(46.0, 49.0, 8.0, 12.0))
    x = m(np.stack([synth.CLAT, synth.CLON]))
    g = m.gitter
    assert (g["nlat"], g["nlon"]) == (31, 41), g
    la, lo = np.meshgrid(46.0 + np.arange(31) * 0.1, 8.0 + np.arange(41) * 0.1, indexing="ij")
    innen = (la > 46.95) & (la < 48.05) & (lo > 8.95) & (lo < 10.55)
    aussen = (la < 46.8) | (la > 48.2) | (lo < 8.8) | (lo > 10.7)
    assert np.isfinite(x[0][innen]).all() and np.isnan(x[:, aussen]).all()
    assert np.abs(x[0] - la)[innen].max() < 0.015 and np.abs(x[1] - lo)[innen].max() < 0.015
    print("ok: Lage und Rand des Ausgabegitters")


def test_ablage_weg():
    """Gibt es die Ablage beim DWD nicht mehr, steht das in der Meldung (so seit 03.12.2026 mit der alten Ablage)."""
    netz.time.sleep = lambda s: None
    with tempfile.TemporaryDirectory() as tmp:
        s = server(tmp)
        try:
            wind.main(["--aus", os.path.join(tmp, "x.bin"), "--quelle", f"http://127.0.0.1:{s.server_address[1]}/weg"])
            raise AssertionError("kein Fehler gemeldet")
        except RuntimeError as e:
            assert "Ablage geändert" in str(e), e
        finally:
            s.shutdown()
    print("ok: Meldung, wenn die Ablage fehlt")


if __name__ == "__main__":
    test_mittler_lage_und_rand()
    test_ablage_weg()
    test_wind_ende_zu_ende()
