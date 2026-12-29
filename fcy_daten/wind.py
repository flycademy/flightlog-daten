"""Höhenwind und Bodenwerte aus DWD ICON-D2 für den FlyCademy Flight Log.

Ablauf (GitHub Actions, stündlich geplant, neue Läufe alle 3 Stunden):
  1. Höhen der Modellflächen (HHL, zeitunabhängig) laden und die Flächen für 0–14 000 ft auswählen
  2. neuesten vollständigen Lauf auf opendata.dwd.de suchen
  3. je Vorhersageschritt (0–48 h, stündlich) u, v, t dieser Flächen laden, je Modellzelle auf feste Höhen in ft MSL
     umrechnen (linear in der Höhe) und auf ein 0,1°-Gitter mitteln
  4. Bodenwerte (t_2m, td_2m, pmsl, u_10m, v_10m, vmax_10m) stündlich 0–48 h an jedem Flugplatz im Gebiet
     (nächste Modellzelle; Temperatur mit 0,65 °C/100 m auf die Platzhöhe umgerechnet)
  5. wind.bin schreiben (Format: format.py)

Ablage des DWD (seit dem 03.12.2026 nur noch diese; vorher /weather/nwp/icon-d2/grib, regelmäßiges Gitter, bz2):
  <Quelle>/<VAR>/r/<JJJJ-MM-TTThh:00>/s/PT<hhh>H00M.grib2                      Bodenwerte, CLAT, CLON
  <Quelle>/<VAR>/lvt1/150/lv1/<Fläche>/r/<JJJJ-MM-TTThh:00>/s/PT<hhh>H00M.grib2   Modellflächen (150), HHL
  GRIB2 ungepackt, Dreiecksgitter des Modells (542 040 Zellen), Mittelpunkte in CLAT/CLON (Grad), Randzellen fehlen (Bitmap).

Aufruf: python -m fcy_daten.wind --aus out/wind.bin [--lauf 2026102412] [--quelle URL] [--plaetze datei.csv]
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.parse

import eccodes
import numpy as np

from . import format as F
from . import netz

QUELLE = "https://opendata.dwd.de/weather/nwp/v1/m/icon-d2/p"
PLAETZE_URL = "https://davidmegginson.github.io/ourairports-data/airports.csv"
HOEHEN_FT = [1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 10000, 12000, 14000]
SCHRITTE_H = list(range(0, 49))          # stündlich 0–48 h (Georgi 25.10.2026; vorher alle 3 h)
BODEN_SCHRITTE_H = list(range(0, 49))
BODEN_VARS = ["t_2m", "td_2m", "pmsl", "u_10m", "v_10m", "vmax_10m"]
GITTER_D = 0.1                 # Ausgabegitter in Grad
GEBIET = (43.2, 58.0, -3.9, 20.3)   # Ausgabegitter: Süd, Nord, West, Ost (unverändert seit Build 25b)
MODELLFLAECHE = 150            # typeOfFirstFixedSurface der Modellflächen
PLATZ_MAX_KM = 3.0             # Plätze weiter weg von der nächsten Modellzelle liegen außerhalb des Modellgebiets
KT = 1.943844                  # m/s → kt
FT = 0.3048

_SCHRITT = re.compile(r"PT(\d{3})H00M\.grib2$")


def grib_feld(daten: bytes):
    """GRIB2-Nachricht auf dem Dreiecksgitter → (Werte [zelle], Kennung des Gitters). Fehlende Zellen: NaN."""
    h = eccodes.codes_new_from_message(daten)
    if h is None:
        raise RuntimeError("keine GRIB-Nachricht")
    try:
        art = eccodes.codes_get(h, "gridType")
        if art != "unstructured_grid":
            raise RuntimeError(f"unerwartetes Gitter {art} (erwartet: Dreiecksgitter)")
        kennung = str(eccodes.codes_get(h, "uuidOfHGrid"))
        miss = eccodes.codes_get(h, "missingValue")
        bitmap = eccodes.codes_get(h, "bitmapPresent")
        v = eccodes.codes_get_values(h)
    finally:
        eccodes.codes_release(h)
    if bitmap:
        v = np.where(v == miss, np.nan, v)
    return v.astype(np.float32), kennung


class Quelle:
    def __init__(self, basis: str):
        self.basis = basis.rstrip("/")

    def ordner(self, var: str, ebene: int | None = None) -> str:
        return f"{self.basis}/{var.upper()}/" + (f"lvt1/{MODELLFLAECHE}/lv1/{ebene}/" if ebene is not None else "") + "r/"

    @staticmethod
    def _lauf(lauf: str) -> str:
        return urllib.parse.quote(f"{lauf[:4]}-{lauf[4:6]}-{lauf[6:8]}T{lauf[8:]}:00", safe="")

    def url(self, var: str, lauf: str, schritt: int, ebene: int | None = None) -> str:
        return f"{self.ordner(var, ebene)}{self._lauf(lauf)}/s/PT{schritt:03d}H00M.grib2"

    def schritte(self, var: str, lauf: str, ebene: int | None = None) -> set[int]:
        """Vorhandene volle Stunden; leer, wenn es den Lauf (noch) nicht gibt."""
        namen = netz.verzeichnis(f"{self.ordner(var, ebene)}{self._lauf(lauf)}/s/", ok404=True)
        return {int(m.group(1)) for m in (_SCHRITT.match(n) for n in namen) if m}

    def laeufe(self, var: str, ebene: int | None = None) -> list[str]:
        """Vorhandene Läufe (JJJJMMTThh), neuester zuerst."""
        out = []
        for n in netz.verzeichnis(self.ordner(var, ebene), ok404=True):
            m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):00/$", urllib.parse.unquote(n))
            if m:
                out.append("".join(m.groups()))
        return sorted(out, reverse=True)

    def feld(self, var: str, lauf: str, schritt: int, ebene: int | None = None):
        return grib_feld(netz.hole(self.url(var, lauf, schritt, ebene)))


def lauf_finden(q: Quelle, jetzt: dt.datetime, ebenen: list[int]) -> str | None:
    """Neuester Lauf, für den u/v/t aller gewählten Flächen und alle Bodenwerte vollständig vorliegen."""
    def voll(lauf, var, ebene=None):
        soll = SCHRITTE_H if ebene is not None else [s for s in BODEN_SCHRITTE_H if not (var == "vmax_10m" and s == 0)]
        return set(soll) <= q.schritte(var, lauf, ebene)
    basis = jetzt.replace(minute=0, second=0, microsecond=0)
    basis -= dt.timedelta(hours=basis.hour % 3)
    for k in range(0, 9):
        lauf = (basis - dt.timedelta(hours=3 * k)).strftime("%Y%m%d%H")
        if not all(voll(lauf, var) for var in BODEN_VARS):
            continue
        if all(netz.parallel(lambda x: voll(lauf, *x), [(v, e) for v in ("u", "v", "t") for e in ebenen])):
            return lauf
    return None


def hhl_laden(q: Quelle, cache: str | None = None, neu: bool = False):
    """Höhen der Halbflächen (zeitunabhängig). Mit cache: einmal laden, danach aus der Datei (GitHub-Actions-Cache).
    Rückgabe: Ebenen, hhl [ebene, zelle], Kennung des Gitters."""
    if cache and os.path.exists(cache) and not neu:
        z = np.load(cache, allow_pickle=False)
        return [int(e) for e in z["ebenen"]], z["hhl"], str(z["kennung"])   # int, nicht numpy.int64 (JSON-Kopf)
    e, h, g = _hhl_holen(q)
    if cache:
        os.makedirs(os.path.dirname(cache) or ".", exist_ok=True)
        np.savez_compressed(cache, ebenen=np.array(e), hhl=h, kennung=g)
    return e, h, g


def _hhl_holen(q: Quelle):
    ordner = netz.verzeichnis(f"{q.basis}/HHL/lvt1/{MODELLFLAECHE}/lv1/", ok404=True)
    ebenen = sorted(int(n[:-1]) for n in ordner if re.fullmatch(r"\d+/", n))
    if not ebenen:
        raise RuntimeError(f"HHL (Höhen der Modellflächen) nicht gefunden — hat der DWD die Ablage geändert? {q.basis}")
    for lauf in q.laeufe("hhl", ebenen[-1]):
        if all(netz.parallel(lambda e: 0 in q.schritte("hhl", lauf, e), ebenen)):
            felder = netz.parallel(lambda e: q.feld("hhl", lauf, 0, e), ebenen)
            if len({f[1] for f in felder}) != 1:
                raise RuntimeError("HHL: Flächen auf verschiedenen Gittern")
            return ebenen, np.stack([f[0] for f in felder]), felder[0][1]
    raise RuntimeError("HHL (Höhen der Modellflächen): kein vollständiger Lauf")


def ebenen_waehlen(hhl_ebenen, hhl):
    """Modellflächen (Vollflächen k zwischen Halbflächen k und k+1) für 0–14 000 ft auswählen.
    Rückgabe: Liste k (oben → unten), z_voll [len, zelle], Gelände [zelle]."""
    idx = {e: i for i, e in enumerate(hhl_ebenen)}
    unten = max(hhl_ebenen)                       # unterste Halbfläche = Erdoberfläche
    gelaende = hhl[idx[unten]]
    kand = [k for k in hhl_ebenen if k + 1 in idx]
    z = {k: 0.5 * (hhl[idx[k]] + hhl[idx[k + 1]]) for k in kand}
    ztop = HOEHEN_FT[-1] * FT + 200.0
    oben = [k for k in kand if np.nanmin(z[k]) >= ztop]
    k_top = max(oben) if oben else min(kand)
    folge = sorted(k for k in kand if k >= k_top)  # oben → unten (k wächst nach unten)
    # Abstand der gewählten Flächen: unter 1500 m höchstens 200 m, darüber höchstens 400 m (mittlere Höhe)
    gew = [folge[0]]
    for k in folge[1:]:
        zl, zk = float(np.nanmean(z[gew[-1]])), float(np.nanmean(z[k]))
        nxt = folge[folge.index(k) + 1] if folge.index(k) + 1 < len(folge) else None
        grenze = 200.0 if zk < 1500 else 400.0
        if nxt is None or zl - float(np.nanmean(z[nxt])) > grenze:
            gew.append(k)
    if folge[-1] not in gew:
        gew.append(folge[-1])
    return gew, np.stack([z[k] for k in gew]), gelaende


def interpol_gewichte(zv, gelaende):
    """Für jede Zielhöhe: oberer Index j, Gewicht w (Wert = w·f[j] + (1−w)·f[j+1]), Maske unter Gelände."""
    n = zv.shape[0]
    out = []
    for hft in HOEHEN_FT:
        A = hft * FT
        cnt = (zv >= A).sum(axis=0)                     # Flächen über der Zielhöhe (zv fällt mit dem Index)
        j = np.clip(cnt - 1, 0, n - 2)
        za = np.take_along_axis(zv, j[None], 0)[0]
        zb = np.take_along_axis(zv, (j + 1)[None], 0)[0]
        w = np.where(za > zb, (A - zb) / np.where(za > zb, za - zb, 1), 1.0)
        w = np.clip(w, 0.0, 1.0)
        unter_unterster = cnt >= n                     # Ziel unter der untersten Fläche, aber evtl. über Grund
        w = np.where(unter_unterster, 0.0, w)
        j = np.where(unter_unterster, n - 2, j)
        unter_grund = A < gelaende
        oben_raus = cnt == 0                          # über der obersten Fläche (sollte nicht vorkommen)
        out.append((j, w.astype(np.float32), unter_grund | oben_raus))
    return out


class Mittler:
    """Mittel der Modellzellen, deren Mittelpunkt in ±d/2 um den Gitterpunkt liegt (Ausgabegitter, Vielfache von d)."""

    def __init__(self, clat, clon, gebiet=GEBIET, d=GITTER_D, min_anteil=0.5):
        s, n, w, o = gebiet
        nlat, nlon = int(round((n - s) / d)) + 1, int(round((o - w) / d)) + 1
        self.gitter = {"lat0": round(s, 4), "lon0": round(w, 4), "d": d, "nlat": nlat, "nlon": nlon}
        i = np.rint((np.asarray(clat, float) - s) / d).astype(int)
        j = np.rint((np.asarray(clon, float) - w) / d).astype(int)
        self.drin = np.flatnonzero((i >= 0) & (i < nlat) & (j >= 0) & (j < nlon))
        self.box = (i * nlon + j)[self.drin]
        self.n = nlat * nlon
        zahl = np.bincount(self.box, minlength=self.n).reshape(nlat, nlon)
        if not zahl.any():
            raise RuntimeError("keine Modellzelle im Ausgabegebiet (Koordinaten in Grad?)")
        # erwartete Zellen je Feld (am Rand des Modellgebiets liegen weniger darin): übliche Dichte · cos(Breite)
        cosb = np.cos(np.radians(s + np.arange(nlat) * d))[:, None]
        dichte = float(np.median((zahl / cosb)[zahl > 0]))
        self.noetig = min_anteil * np.maximum(zahl, dichte * cosb)

    def __call__(self, a):
        """a [hoehe, zelle] → [hoehe, nlat, nlon]; NaN, wo weniger als min_anteil der Zellen einen Wert haben."""
        out = []
        for x in a:
            x = x[self.drin]
            da = np.isfinite(x)
            c = np.bincount(self.box[da], minlength=self.n).reshape(self.noetig.shape)
            t = np.bincount(self.box[da], weights=x[da], minlength=self.n).reshape(self.noetig.shape)
            out.append(np.where((c > 0) & (c >= self.noetig), t / np.maximum(c, 1), np.nan))
        return np.stack(out).astype(np.float32)


def naechste_zelle(clat, clon, la, lo):
    """Nächste Modellzelle zu einem Punkt → (Index, Abstand in km)."""
    q = (clat - la) ** 2 + ((clon - lo) * np.cos(np.radians(la))) ** 2
    k = int(np.argmin(q))
    return k, float(np.sqrt(q[k])) * 111.2


def plaetze_laden(text: str, clat, clon):
    """Plätze im Modellgebiet: {ICAO: (lat, lon, Höhe m, Rang)}."""
    la0, la1, lo0, lo1 = float(clat.min()), float(clat.max()), float(clon.min()), float(clon.max())
    out = {}
    for r in csv.DictReader(io.StringIO(text)):
        if r.get("type") not in ("small_airport", "medium_airport", "large_airport"):
            continue
        code = ""
        for k in ("icao_code", "gps_code", "ident"):
            c = (r.get(k) or "").strip().upper()
            if re.fullmatch(r"[A-Z]{4}", c):
                code = c
                break
        if not code:
            continue
        try:
            la, lo = float(r["latitude_deg"]), float(r["longitude_deg"])
        except (TypeError, ValueError):
            continue
        if not (la0 <= la <= la1 and lo0 <= lo <= lo1):
            continue
        try:
            elev = float(r.get("elevation_ft") or "nan") * FT
        except ValueError:
            elev = float("nan")
        # bei doppelten Codes den größeren Platz behalten
        rang = {"large_airport": 3, "medium_airport": 2, "small_airport": 1}[r["type"]]
        if code not in out or rang > out[code][3]:
            out[code] = (la, lo, elev, rang)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--aus", required=True)
    ap.add_argument("--quelle", default=QUELLE)
    ap.add_argument("--gebiet", type=float, nargs=4, default=GEBIET, help="Süd Nord West Ost (für Tests)")
    ap.add_argument("--lauf", help="YYYYMMDDHH (sonst neuester vollständiger)")
    ap.add_argument("--jetzt", help="UTC-Zeit für die Laufsuche, ISO (für Tests)")
    ap.add_argument("--plaetze", help="airports.csv lokal (sonst OurAirports)")
    ap.add_argument("--threads", type=int, default=16)
    ap.add_argument("--hhl-cache", help="Datei für die zeitunabhängigen Flächenhöhen (npz)")
    a = ap.parse_args(argv)

    q = Quelle(a.quelle)
    jetzt = dt.datetime.fromisoformat(a.jetzt) if a.jetzt else dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    hhl_e, hhl, kennung = hhl_laden(q, a.hhl_cache)
    ebenen, zv, gelaende = ebenen_waehlen(hhl_e, hhl)
    lauf = a.lauf or lauf_finden(q, jetzt, ebenen)
    if not lauf:
        da = q.laeufe("t_2m")
        print("Kein vollständiger ICON-D2-Lauf gefunden — nichts geschrieben. " + (f"Läufe beim DWD: {', '.join(da[:4])}" if da else
              f"Unter {q.basis} liegt kein Lauf — hat der DWD die Ablage geändert?"), file=sys.stderr)
        return 2
    print(f"Lauf {lauf}", flush=True)
    (clat, k1), (clon, k2) = q.feld("clat", lauf, 0), q.feld("clon", lauf, 0)
    if k1 != k2:
        raise RuntimeError("CLAT und CLON auf verschiedenen Gittern")
    if k1 != kennung:                              # neues Modellgitter: Zwischenspeicher gilt nicht mehr
        print("Modellgitter hat sich geändert — Flächenhöhen neu laden", flush=True)
        hhl_e, hhl, kennung = hhl_laden(q, a.hhl_cache, neu=True)
        ebenen, zv, gelaende = ebenen_waehlen(hhl_e, hhl)
        if k1 != kennung:
            raise RuntimeError("Flächenhöhen und Koordinaten auf verschiedenen Gittern")
    del hhl
    print(f"Modellflächen: {ebenen} (Höhe Mittel {float(np.nanmean(zv[0])):.0f} … {float(np.nanmean(zv[-1])):.0f} m)", flush=True)
    gew = interpol_gewichte(zv, gelaende)
    mittel = Mittler(clat, clon, tuple(a.gebiet))
    gout = mittel.gitter

    def lade_feld(var, st, ebene=None):
        x, k = q.feld(var, lauf, st, ebene)
        if k != kennung or x.shape != clat.shape:
            raise RuntimeError(f"{var} +{st} h: anderes Gitter als die Koordinaten")
        return x

    U = V = T = None
    for si, st in enumerate(SCHRITTE_H):
        jobs = [(v, e) for v in ("u", "v", "t") for e in ebenen]
        felder = netz.parallel(lambda job: lade_feld(job[0], st, job[1]), jobs, threads=a.threads)
        f = {"u": np.stack(felder[0:len(ebenen)]), "v": np.stack(felder[len(ebenen):2 * len(ebenen)]),
             "t": np.stack(felder[2 * len(ebenen):])}
        res = {}
        for var in ("u", "v", "t"):
            lst = []
            for (j, w, maske) in gew:
                fa = np.take_along_axis(f[var], j[None], 0)[0]
                fb = np.take_along_axis(f[var], (j + 1)[None], 0)[0]
                x = w * fa + (1 - w) * fb
                x[maske] = np.nan
                lst.append(x)
            res[var] = np.stack(lst)              # hoehe, zelle
        um, vm, tm = mittel(res["u"]), mittel(res["v"]), mittel(res["t"])
        if U is None:
            shp = (len(SCHRITTE_H),) + um.shape
            U, V, T = (np.full(shp, np.nan, np.float32) for _ in range(3))
        U[si], V[si], T[si] = um * KT, vm * KT, tm - 273.15
        print(f"  Schritt +{st:02d} h", flush=True)

    # Bodenwerte an den Plätzen
    txt = open(a.plaetze, encoding="utf-8").read() if a.plaetze else netz.hole(PLAETZE_URL).decode("utf-8")
    pl = plaetze_laden(txt, clat, clon)
    zellen = {c: naechste_zelle(clat, clon, pl[c][0], pl[c][1]) for c in pl}
    codes = sorted(c for c in pl if zellen[c][1] <= PLATZ_MAX_KM and np.isfinite(gelaende[zellen[c][0]]))
    kk = np.array([zellen[c][0] for c in codes], dtype=int)
    hmod = gelaende[kk] if len(codes) else np.array([])
    helev = np.array([pl[c][2] for c in codes], dtype=float)
    korr = np.where(np.isfinite(helev), 0.0065 * (hmod - helev), 0.0)
    B = np.full((len(codes), len(BODEN_SCHRITTE_H), 6), np.nan, np.float32)
    for vi, var in enumerate(BODEN_VARS):
        def lade_b(st):
            if var == "vmax_10m" and st == 0:      # Böenmaximum der vergangenen Stunde: bei +0 h ohne Bedeutung
                return None
            return lade_feld(var, st)
        felder = netz.parallel(lade_b, BODEN_SCHRITTE_H, threads=a.threads)
        for si, fe in enumerate(felder):
            if fe is None or not len(codes):
                continue
            x = fe[kk].astype(float)
            if var in ("t_2m", "td_2m"):
                x = x - 273.15 + korr
            elif var == "pmsl":
                x = x / 100.0
            else:
                x = x * KT
            B[:, si, vi] = x
    plaetze = [(c, B[n]) for n, c in enumerate(codes)]

    lauf_iso = f"{lauf[:4]}-{lauf[4:6]}-{lauf[6:8]}T{lauf[8:]}:00:00Z"
    kopf = {"modell": "ICON-D2", "lauf": lauf_iso,
            "erzeugt": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "quelle": "Deutscher Wetterdienst (DWD), ICON-D2", "hoehen_ft": HOEHEN_FT, "hoehe": "MSL",
            "schritte_h": SCHRITTE_H, "boden_schritte_h": BODEN_SCHRITTE_H, "gitter": gout,
            "modellflaechen": ebenen, "natives_gitter": {"art": "ICON-Dreiecksgitter", "zellen": int(clat.size), "kennung": kennung}}
    k = F.schreibe_wind(a.aus, kopf, U, V, T, plaetze)
    print(f"geschrieben: {a.aus} · {os.path.getsize(a.aus) / 1e6:.1f} MB · {len(SCHRITTE_H)} Zeitschritte · "
          f"Gitter {gout['nlat']}×{gout['nlon']} · {len(plaetze)} Plätze", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
