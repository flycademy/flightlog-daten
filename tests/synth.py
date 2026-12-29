"""Künstliche ICON-D2-Dateien (GRIB2, Dreiecksgitter, CCSDS) im Verzeichnisaufbau von opendata.dwd.de — für Tests ohne Netz.

Die „Zellen“ sind unregelmäßig verteilte Punkte ohne Ordnung (wie beim echten Modellgitter); die Randzellen fehlen (Bitmap).

Felder sind bekannte Funktionen der Höhe, damit die Umrechnung auf feste Höhen exakt nachgeprüft werden kann:
  Gelände  hs(lat, lon) = 300 + 600 · max(0, 1 − d/0,25°)   (ein Berg um 47,5° N / 9,5° E, Gipfel 900 m)
  u(z, s)  = 5 + 0,004 · z + 0,1 · s     [m/s]   z = Höhe MSL in m, s = Vorhersagestunde
  v(z, s)  = −3 + 0,002 · z               [m/s]
  t(z)     = 288,15 − 0,0065 · z          [K]
  Boden:   t_2m = 290 + 0,1 · s, td_2m = 280, pmsl = 101500 + 10 · s Pa, u_10m = 2, v_10m = 1, vmax_10m = 8 m/s
"""
from __future__ import annotations

import os

import eccodes
import numpy as np

GEBIET = (47.0, 48.0, 9.0, 10.5)          # Ausgabegitter im Test: Süd, Nord, West, Ost
RAND, D = 0.1, 0.02                       # Zellen reichen 0,1° weiter; mittlerer Abstand 0,02°
KENNUNG = "c6b12daa91ad64045b26c1b6452a2a20"
FEHLT = 9999.0


def _zellen():
    r = np.random.default_rng(1)
    la = np.arange(GEBIET[0] - RAND, GEBIET[1] + RAND + D / 2, D)
    lo = np.arange(GEBIET[2] - RAND, GEBIET[3] + RAND + D / 2, D)
    LA, LO = (x.ravel() for x in np.meshgrid(la, lo, indexing="ij"))
    LA = LA + r.uniform(-0.006, 0.006, LA.size)
    LO = LO + r.uniform(-0.006, 0.006, LO.size)
    k = r.permutation(LA.size)
    return LA[k], LO[k]


CLAT, CLON = _zellen()
RANDZELLE = ((CLAT < GEBIET[0] - RAND + 0.03) | (CLAT > GEBIET[1] + RAND - 0.03)
             | (CLON < GEBIET[2] - RAND + 0.03) | (CLON > GEBIET[3] + RAND - 0.03))


def gitter():
    return CLAT, CLON


def gelaende():
    LA, LO = gitter()
    d = np.hypot(LA - 47.5, (LO - 9.5) * np.cos(np.radians(47.5)))
    return 300.0 + 600.0 * np.maximum(0.0, 1.0 - d / 0.25)


def hhl():
    """66 Halbflächen, 1 = oben, 66 = Boden (geländefolgend)."""
    dick = 20.0 * 1.07 ** np.arange(65)               # Schichtdicken von unten
    hagl = np.concatenate([[0.0], np.cumsum(dick)])   # 66 Werte, Boden zuerst
    hs = gelaende()
    return {k: hs + hagl[66 - k] for k in range(1, 67)}


def u_f(z, s): return 5.0 + 0.004 * z + 0.1 * s
def v_f(z, s): return -3.0 + 0.002 * z
def t_f(z): return 288.15 - 0.0065 * z


def grib(werte: np.ndarray, kennung: str = KENNUNG, rand: bool = True) -> bytes:
    """Aufbau wie beim DWD: Vorlage 3.101, Packung 5.42 (CCSDS), Randzellen über die Bitmap als fehlend."""
    h = eccodes.codes_grib_new_from_samples("GRIB2")
    try:
        w = np.asarray(werte, dtype=np.float64).copy()
        eccodes.codes_set(h, "gridDefinitionTemplateNumber", 101)
        eccodes.codes_set(h, "numberOfDataPoints", w.size)
        eccodes.codes_set(h, "uuidOfHGrid", kennung)
        if rand:
            w[RANDZELLE] = FEHLT
            eccodes.codes_set(h, "bitmapPresent", 1)
            eccodes.codes_set(h, "missingValue", FEHLT)
        eccodes.codes_set(h, "bitsPerValue", 24)
        eccodes.codes_set(h, "packingType", "grid_ccsds")
        eccodes.codes_set_values(h, w)
        return eccodes.codes_get_message(h)
    finally:
        eccodes.codes_release(h)


def ablage(wurzel: str, lauf: str, var: str, schritt: int, daten: bytes, ebene: int | None = None):
    teile = [wurzel, var] + (["lvt1", "150", "lv1", str(ebene)] if ebene is not None else [])
    d = os.path.join(*teile, "r", f"{lauf[:4]}-{lauf[4:6]}-{lauf[6:8]}T{lauf[8:]}:00", "s")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, f"PT{schritt:03d}H00M.grib2"), "wb") as f:
        f.write(daten)


def schreibe(wurzel: str, lauf: str = "2026102412", schritte_3d=range(0, 49), schritte_2d=range(0, 49), ebenen=None):
    H = hhl()
    ebenen = ebenen or list(range(20, 66))
    def ab(var, schritt, werte, ebene=None, **k):
        ablage(wurzel, lauf, var, schritt, grib(werte, **k), ebene)
    ab("CLAT", 0, CLAT, rand=False)
    ab("CLON", 0, CLON, rand=False)
    for k in range(1, 67):
        ab("HHL", 0, H[k], k)
    for s in schritte_3d:
        for k in ebenen:
            z = 0.5 * (H[k] + H[k + 1])
            ab("U", s, u_f(z, s), k)
            ab("V", s, v_f(z, s), k)
            ab("T", s, t_f(z), k)
    one = np.ones(CLAT.size)
    for s in schritte_2d:
        ab("T_2M", s, (290 + 0.1 * s) * one)
        ab("TD_2M", s, 280 * one)
        ab("PMSL", s, (101500 + 10 * s) * one)
        ab("U_10M", s, 2 * one)
        ab("V_10M", s, 1 * one)
        ab("VMAX_10M", s, 8 * one)


PLAETZE_CSV = """id,ident,type,name,latitude_deg,longitude_deg,elevation_ft,continent,iso_country,iso_region,municipality,scheduled_service,icao_code,iata_code,gps_code,local_code,home_link,wikipedia_link,keywords
1,EDTX,small_airport,Testplatz Berg,47.5,9.5,1300,EU,DE,DE-BW,,no,EDTX,,EDTX,,,,
2,EDTY,medium_airport,Testplatz Tal,47.8,10.2,1000,EU,DE,DE-BY,,no,EDTY,,EDTY,,,,
3,EDTZ,small_airport,Außerhalb,52.3,10.5,300,EU,DE,DE-NI,,no,EDTZ,,EDTZ,,,,
4,DE-0001,heliport,Heli,47.6,9.6,1500,EU,DE,DE-BW,,no,,,,,,,
"""
