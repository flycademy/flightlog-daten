#!/usr/bin/env bash
# Lufträume aus open flightmaps (Jobs Luftraum, Hindernisse und Karte) selbst rechnen — luftraum.bin liegt im
# Release nur noch verschlüsselt. Klappt das nicht (open flightmaps gerade ohne Datei für den laufenden Zyklus), die Fassung
# aus dem letzten erfolgreichen Lauf nehmen (Zwischenspeicher der Jobs, nicht öffentlich). In GitHub Actions steht danach in
# der Ausgabe des Schritts frisch=ja (neu gerechnet) oder frisch=nein (voriger Stand).
#   bash werkzeug/luftraum_umriss.sh AUS VORRAT
set -uo pipefail
aus="$1"; vorrat="$2"
mkdir -p "$(dirname "$aus")" "$(dirname "$vorrat")"
frisch(){ [ -n "${GITHUB_OUTPUT:-}" ] && echo "frisch=$1" >> "$GITHUB_OUTPUT"; return 0; }
if python -m fcy_daten.luftraum --aus "$aus"; then
  cp "$aus" "$vorrat"
  frisch ja
  exit 0
fi
if [ -s "$vorrat" ]; then
  cp "$vorrat" "$aus"
  echo "::warning title=Lufträume aus dem vorigen Lauf::open flightmaps gerade nicht verfügbar — Flugplätze, Meldepunkte und Umriss aus dem letzten erfolgreichen Lauf"
  frisch nein
  exit 0
fi
echo "Lufträume weder von open flightmaps noch aus einem vorigen Lauf" >&2
exit 1
