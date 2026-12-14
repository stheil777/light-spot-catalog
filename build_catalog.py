#!/usr/bin/env python3
"""LIGHT Spot-Katalog.

Baut aus den OSM-Komplettdaten (Geofabrik, einmal die Woche) einen weltweiten
Katalog fotogener Orte (Aussichtspunkte, Gipfel, Felsen, Burgen, Leuchttuerme,
Straende) und legt ihn als 5-Grad-Kacheln ab. Die App laedt nur die Kacheln um
den Suchort, statt bei jeder Suche die ehrenamtlichen Overpass-Server zu fragen.

Bis 01.10.2026 kam der Katalog Zelle fuer Zelle aus Overpass. Die Server waren
so ausgelastet (504, Timeouts, 429), dass am Tag nur rund 40 von 1129
Landzellen durchkamen. Die Komplettdaten bringen die ganze Welt in einem Lauf.

Fuer Aussichtspunkte, Aussichtstuerme und Gipfel steht die Standpunkthoehe
gleich mit drin, aus Mapterhorn, und der Standpunkt sitzt auf dem hoechsten
Punkt im Umkreis von 100 m (die Karte setzt Aussichtspunkte gern an den Hang).
Das kostet einmal hier statt bei jedem Nutzer, und taeglich nur ein Budget:
die taeglichen Laeufe tragen fehlende Hoehen nach.

Aufrufe:
  build_catalog.py --site-relations spots.opl spots.geojsonseq
  build_catalog.py --split-osm spots.geojsonseq --out osm/europe
  build_catalog.py --assemble-osm osm --previous prev --out release
  build_catalog.py --band 0 --bands 6 --previous prev --out out
  build_catalog.py --assemble bands --previous prev --out release
  build_catalog.py --status release
  build_catalog.py --selftest

Kachelformat: JSON, roh-deflate-komprimiert (wbits=-15), damit iOS es mit
NSData.decompressed(using: .zlib) ohne Zusatzbibliothek oeffnet.
"""

import argparse
import datetime
import io
import json
import math
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

CELL_DEGREES = 5
LAT_MIN = -60
LAT_MAX = 80
ROWS = (LAT_MAX - LAT_MIN) // CELL_DEGREES
COLS = 360 // CELL_DEGREES
FORMAT_VERSION = 1
MAX_RELEASE_ASSETS = 1000
# Die Regionen von osm.yml. Jede traegt im Manifest ihren eigenen OSM-Stand
# ("osmRegions"): Seit 15.11.2026 liefert Geofabrik einigen Regionen nur noch
# unter 1 MB/s, und ein einziges Datum fuer alle liess das fuenf Wochen lang
# niemanden merken.
OSM_REGIONS = ["europe", "asia", "north-america", "africa", "south-america", "russia",
               "australia-oceania", "central-america", "antarctica"]
# Aelter als das, und der Status schlaegt Alarm (eigenes Issue, per Mail).
REGION_MAX_AGE_DAYS = 30

USER_AGENT = "LIGHT-SpotCatalog/1.0 (+https://github.com/stheil777/light-spot-catalog)"

# Mapterhorn als PMTiles-Archive, gelesen per Range-Request vom Spiegel auf
# Source Cooperative. Darum bittet Mapterhorn statt um Einzelabrufe am
# Kachel-Endpoint (github.com/mapterhorn/mapterhorn/issues/317). Zoom 0-12
# liegt in planet.pmtiles, Zoom 13 in 6-x-y.pmtiles, wo es hohe Aufloesung gibt.
MAPTERHORN_FILES = "https://download.mapterhorn.com/download_urls.json"
MAPTERHORN_MIRROR = "https://data.source.coop/mapterhorn/mapterhorn/"
MAPTERHORN_ZOOMS = (13, 12)
MAPTERHORN_TILE = 512
EDGE_RADIUS_METERS = 100.0
EDGE_STEP_METERS = 10.0
EDGE_MIN_GAIN_METERS = 10.0
# Liegt das Gelaende am Kartenpunkt mehr als ELE_TRIGGER unter der OSM-Hoehe
# (ele), steht der Punkt unterhalb der Kante (Eira do Serrado, Madeira: 892 m
# statt 1050 m). Dann gilt die Stelle im Umkreis, die bis auf ELE_MATCH passt.
# Nur nach oben: ein zu niedriges ele (Miradouro da Achada: 100 m, Gelaende
# 155 m) zoege den Punkt sonst in die Schlucht.
ELE_TRIGGER_METERS = 25.0
ELE_MATCH_METERS = 15.0

# Rheintal: wo die App benutzt wird, kommt zuerst dran.
HOME = (50.17, 7.70)

KEEP_TAGS = {
    "tourism", "man_made", "natural", "tower:type", "historic",
    "access", "name", "alt_name", "wikidata", "wikipedia", "direction",
    "addr:city", "is_in", "ele",
    "name:de", "name:en", "name:es", "name:fr", "name:it", "name:pt", "name:nl",
}
BLOCKED_ACCESS = {"private", "no", "customers"}



# Gleiche Auswahl wie in osm.yml (osmium tags-filter) und wie frueher die
# Overpass-Abfrage. osmium filtert grob, is_spot genau.
def is_spot(tags):
    natural = tags.get("natural")
    return (tags.get("tourism") == "viewpoint"
            or tags.get("man_made") == "lighthouse"
            or natural == "beach"
            or (tags.get("man_made") == "tower" and tags.get("tower:type") == "observation")
            or (natural in ("peak", "cliff", "rock") and "name" in tags)
            or (tags.get("historic") in ("castle", "ruins") and "name" in tags))


def log(*parts):
    print(*parts, flush=True)


# ---------------------------------------------------------------- Zellen

def cell_name(row, col):
    return f"c{row:02d}_{col:02d}"


def cell_bbox(row, col):
    south = LAT_MIN + row * CELL_DEGREES
    west = -180 + col * CELL_DEGREES
    return south, west, south + CELL_DEGREES, west + CELL_DEGREES


def cell_of(lat, lon):
    # % COLS: Laenge 180 gehoert zur Zelle bei -180.
    return int((lat - LAT_MIN) // CELL_DEGREES), int((lon + 180) // CELL_DEGREES) % COLS


def all_cells():
    return [cell_name(row, col) for row in range(ROWS) for col in range(COLS)]


def distance_km(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(a))


def home_distance(name):
    south, west, north, east = cell_bbox(int(name[1:3]), int(name[4:6]))
    return distance_km(HOME[0], HOME[1], (south + north) / 2, (west + east) / 2)


# ---------------------------------------------------------------- OSM

def osm_object(feature_id):
    """osmium-ID -> (typ, id). Flaechen heissen a<2*weg> bzw. a<2*relation+1>."""
    kind, number = feature_id[0], int(feature_id[1:])
    if kind == "a":
        return ("way" if number % 2 == 0 else "relation"), number // 2
    return {"n": "node", "w": "way", "r": "relation"}[kind], number


def bbox_centre(geometry):
    """Mitte des Rahmens, wie Overpass mit `out center`.

    ponytail: Flaechen ueber die Datumsgrenze landen falsch (Mitte bei 0 Grad);
    betrifft eine Handvoll Inseln im Pazifik.
    """
    lats, lons = [], []
    stack = [geometry["coordinates"]]
    while stack:
        item = stack.pop()
        if isinstance(item[0], (int, float)):
            lons.append(item[0])
            lats.append(item[1])
        else:
            stack.extend(item)
    return (min(lats) + max(lats)) / 2, (min(lons) + max(lons)) / 2


def compact(kind, number, lat, lon, tags):
    tags = {k: v for k, v in tags.items() if k in KEEP_TAGS and isinstance(v, str)}
    if tags.get("access") in BLOCKED_ACCESS:
        return None
    return {"t": kind, "i": number, "a": round(lat, 6), "o": round(lon, 6), "g": tags}


def split_osm(path, out_dir):
    """osmium-Export einer Region -> je Zelle eine JSON-Liste von Spots."""
    cells = {}
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip().lstrip("\x1e")
            if not line:
                continue
            feature = json.loads(line)
            tags = feature.get("properties") or {}
            if not is_spot(tags) or not feature.get("geometry"):
                continue
            lat, lon = bbox_centre(feature["geometry"])
            if not (LAT_MIN <= lat < LAT_MAX):
                continue
            spot = compact(*osm_object(feature["id"]), lat, lon, tags)
            if spot is None:
                continue
            # Ein geschlossener Weg kommt als Linie und als Flaeche: einmal behalten.
            cells.setdefault(cell_name(*cell_of(lat, lon)), {})[spot_key(spot)] = spot
    os.makedirs(out_dir, exist_ok=True)
    for name, spots in cells.items():
        with open(os.path.join(out_dir, f"{name}.json"), "w", encoding="utf-8") as handle:
            json.dump(list(spots.values()), handle, ensure_ascii=False, separators=(",", ":"))
    log(f"{path}: {sum(len(s) for s in cells.values())} Spots in {len(cells)} Zellen")


def opl_fields(line):
    kind, *fields = line.rstrip("\n").split(" ")
    return kind[0], int(kind[1:]), {field[0]: field[1:] for field in fields if field}


def opl_unescape(text):
    return re.sub(r"%([0-9a-fA-F]+)%", lambda m: chr(int(m.group(1), 16)), text)


def site_relations(opl_path, geo_path):
    """Relationen, die keine Flaeche sind (Burgen als type=site), als Punkte
    an den Export anhaengen.

    osmium export kennt Relationen nur als Multipolygon. Am Rheintal fehlten
    so am 01.10.2026 Schloss Buerresheim und Feste Kaiser Franz. Mitte des
    Rahmens aus den Mitgliedern, wie Overpass mit `out center`. Erwartet OPL
    aus `osmium add-locations-to-ways -n`.
    """
    wanted = {}
    with open(opl_path, encoding="utf-8") as handle:
        for line in handle:
            if not line.startswith("r"):
                continue
            _, number, fields = opl_fields(line)
            tags = dict(opl_unescape(pair).split("=", 1) for pair in fields.get("T", "").split(",")
                        if "=" in pair)
            if tags.get("type") == "multipolygon" or not is_spot(tags):
                continue
            members = [m.split("@")[0] for m in fields.get("M", "").split(",") if m[:1] in ("n", "w")]
            wanted[number] = (tags, set(members))
    needed = set().union(*(members for _, members in wanted.values())) if wanted else set()
    points = {}
    with open(opl_path, encoding="utf-8") as handle:
        for line in handle:
            if line[:1] not in ("n", "w"):
                continue
            kind, number, fields = opl_fields(line)
            if f"{kind}{number}" not in needed:
                continue
            raw = [fields] if kind == "n" else [
                {"x": node.split("x")[1].split("y")[0], "y": node.split("y")[1]}
                for node in fields.get("N", "").split(",") if "x" in node and "y" in node]
            points[f"{kind}{number}"] = [[float(p["x"]), float(p["y"])] for p in raw
                                         if p.get("x") and p.get("y")]
    added = 0
    with open(geo_path, "a", encoding="utf-8") as out:
        for number, (tags, members) in wanted.items():
            coordinates = [c for m in members for c in points.get(m, [])]
            if coordinates:
                out.write(json.dumps({"type": "Feature", "id": f"r{number}", "properties": tags,
                                      "geometry": {"type": "MultiPoint", "coordinates": coordinates}},
                                     ensure_ascii=False) + "\n")
                added += 1
    log(f"{opl_path}: {added} von {len(wanted)} Relationen ohne Flaeche als Punkt")


def same_place(a, b):
    return abs(a["a"] - b["a"]) < 1e-4 and abs(a["o"] - b["o"]) < 1e-4


def assemble_osm(osm_dir, previous_dir, out_dir, partial=False):
    """Alle Regionen zu einem Katalog. Jede Zelle der Welt bekommt einen Stand.

    partial: nur einige Regionen geholt (z. B. erst Europa). Dann behalten alle
    anderen Zellen den letzten Stand, und Randzellen behalten die Spots aus dem
    Nachbarland, die die Region nicht enthaelt.
    """
    parts = {}
    for root, _, files in os.walk(osm_dir):
        for file in files:
            if file.endswith(".json"):
                parts.setdefault(file[:-5], []).append(os.path.join(root, file))
    if not parts:
        sys.exit("Keine OSM-Daten")
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    # Fehlt eine Region (Download gescheitert), wird trotzdem veroeffentlicht:
    # ihre Zellen behalten den letzten Stand, statt dass alle anderen
    # Regionen mit ihr warten.
    fetched = {d for d in os.listdir(osm_dir)
               if d in OSM_REGIONS and os.path.isdir(os.path.join(osm_dir, d))}
    if fetched and not fetched.issuperset(OSM_REGIONS):
        partial = True
    regions = region_dates(previous_manifest(previous_dir))
    regions.update(dict.fromkeys(fetched, today))
    os.makedirs(out_dir, exist_ok=True)
    if partial:
        counts = dict(previous_manifest(previous_dir)["cells"])
        for name, count in list(counts.items()):
            if name in parts or not count:
                continue
            source = os.path.join(previous_dir, f"{name}.bin")
            if os.path.exists(source):
                shutil.copyfile(source, os.path.join(out_dir, f"{name}.bin"))
            else:
                del counts[name]
    else:
        counts = dict.fromkeys(all_cells(), 0)
    reused = 0
    for name, paths in sorted(parts.items()):
        spots = {}
        for path in paths:
            with open(path, encoding="utf-8") as handle:
                for spot in json.load(handle):
                    spots[spot_key(spot)] = spot  # Regionen ueberlappen am Rand
        # Hoehen aus dem letzten Katalog, solange der Ort nicht gewandert ist.
        former = {spot_key(s): s for s in (previous_spots(previous_dir, name) or {}).get("spots", [])}
        for key, spot in spots.items():
            old = former.get(key)
            if old and "h" in old and same_place(old, spot) and not stale_standpoint(old):
                spot["h"] = old["h"]
                for field in ("s", "e"):
                    if field in old:
                        spot[field] = old[field]
                reused += 1
        if partial:
            for key, old in former.items():
                spots.setdefault(key, old)
        write_cell_file(os.path.join(out_dir, f"{name}.bin"),
                        {"v": FORMAT_VERSION, "cell": name, "spots": list(spots.values())})
        counts[name] = len(spots)
    log(f"Hoehen uebernommen: {reused}")
    write_manifest(out_dir, counts, f"{today} (teilweise)" if partial else today, regions)


def region_dates(manifest):
    """OSM-Stand je Region. Kataloge von vor dem 14.12.2026 kennen nur ein
    Datum fuer alle, das gilt dann fuer jede Region."""
    regions = dict(manifest.get("osmRegions") or {})
    fallback = (manifest.get("osm") or "")[:10]
    for region in OSM_REGIONS:
        if not regions.get(region) and fallback:
            regions[region] = fallback
    return {r: regions[r] for r in OSM_REGIONS if regions.get(r)}


def stale_regions(manifest, now=None):
    now = now or datetime.datetime.now(datetime.timezone.utc).date()
    stale = []
    for region, date in region_dates(manifest).items():
        try:
            age = (now - datetime.date.fromisoformat(date[:10])).days
        except ValueError:
            continue
        if age > REGION_MAX_AGE_DAYS:
            stale.append(f"{region} ({date[:10]})")
    return stale


def region_order(manifest_path, requested=""):
    """Reihenfolge fuer osm.yml: der aelteste Stand zuerst. Geofabrik bremst
    offenbar, wer schon viel geladen hat; so kommt jede Woche eine andere
    Region frisch an die Reihe."""
    try:
        with open(manifest_path) as handle:
            manifest = json.load(handle)
    except (OSError, ValueError):
        manifest = {}
    regions = json.loads(requested) if requested.strip() else OSM_REGIONS
    dates = region_dates(manifest)
    return sorted(regions, key=lambda r: dates.get(r, ""))


def write_manifest(out_dir, counts, osm_date, regions=None):
    # Ein Release traegt hoechstens 1000 Dateien. Darueber fallen die Zellen
    # mit den wenigsten Spots aus dem Manifest; dort fragt die App Overpass.
    with_spots = sorted((n for n, c in counts.items() if c), key=lambda n: -counts[n])
    for name in with_spots[MAX_RELEASE_ASSETS - 1:]:
        log(f"  {name}: {counts[name]} Spots, kein Platz im Release")
        del counts[name]
        os.remove(os.path.join(out_dir, f"{name}.bin"))
    manifest = {
        "version": FORMAT_VERSION,
        "built": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cellDegrees": CELL_DEGREES,
        "latMin": LAT_MIN,
        "latMax": LAT_MAX,
        "osm": osm_date,
        "osmRegions": regions or {},
        "cells": dict(sorted(counts.items())),
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as handle:
        json.dump(manifest, handle, separators=(",", ":"))
    log(f"Katalog: {len(counts)} Zellen, {sum(1 for c in counts.values() if c)} mit Spots, "
        f"{sum(counts.values())} Spots gesamt")


# ---------------------------------------------------------------- Mapterhorn

class Throttled(Exception):
    """Der Server sagt "zu viel" (403/429/503): fuer heute Schluss."""


def http_range(url, offset, length):
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT, "Range": f"bytes={offset}-{offset + length - 1}"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code in (403, 429, 503):
                raise Throttled(f"HTTP {error.code}")
            if attempt == 3:
                raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt == 3:
                raise
        time.sleep(5 * (attempt + 1))


class MapterhornArchive:
    """Kacheln aus Mapterhorns PMTiles. Kopf und Verzeichnisse bleiben im
    Speicher, je Kachel geht dann meist genau ein Range-Request raus."""

    def __init__(self, files_url=MAPTERHORN_FILES, mirror=MAPTERHORN_MIRROR):
        from pmtiles.reader import Reader  # nur hier noetig
        from pmtiles.tile import deserialize_header
        self.reader_class, self.deserialize_header = Reader, deserialize_header
        with urllib.request.urlopen(urllib.request.Request(
                files_url, headers={"User-Agent": USER_AGENT}), timeout=60) as response:
            self.names = {item["name"] for item in json.load(response)["items"]}
        self.mirror = mirror
        self.readers = {}

    def _reader(self, name):
        if name not in self.readers:
            url = self.mirror + name
            header = self.deserialize_header(http_range(url, 0, 127))
            directories = {}

            def get_bytes(offset, length):
                if offset >= header["tile_data_offset"]:
                    return http_range(url, offset, length)
                if (offset, length) not in directories:
                    directories[(offset, length)] = http_range(url, offset, length)
                return directories[(offset, length)]

            self.readers[name] = self.reader_class(get_bytes)
        return self.readers[name]

    def __call__(self, z, x, y):
        """webp-Bytes oder None, wenn es die Kachel nicht gibt."""
        if z > 12:
            name = f"6-{x >> (z - 6)}-{y >> (z - 6)}.pmtiles"
            if name not in self.names:
                return None
        else:
            name = "planet.pmtiles"
        return self._reader(name).get(z, x, y)


class Terrain:
    """Hoehen aus Kacheln im Terrarium-Format, mit Plattencache und Budget."""

    def __init__(self, cache_dir, budget, fetch, tile_size=MAPTERHORN_TILE,
                 zooms=MAPTERHORN_ZOOMS, suffix="webp"):
        from PIL import Image  # nur hier noetig
        self.image = Image
        self.cache_dir = cache_dir
        self.budget = budget
        self.fetch = fetch
        self.tile_size = tile_size
        self.zooms = zooms
        self.suffix = suffix
        self.downloads = 0
        self.memory = {}
        self.missing = set()
        os.makedirs(cache_dir, exist_ok=True)

    @property
    def exhausted(self):
        return self.downloads >= self.budget

    def _tile(self, z, x, y):
        key = (z, x, y)
        if key in self.memory:
            return self.memory[key]
        if key in self.missing:
            return None
        path = os.path.join(self.cache_dir, f"{self.suffix}_{z}_{x}_{y}")
        data = None
        if os.path.exists(path):
            with open(path, "rb") as handle:
                data = handle.read()
        else:
            if self.exhausted:
                return None
            self.downloads += 1
            try:
                data = self.fetch(z, x, y)
            except Throttled as error:
                # Nicht weiter anklopfen: fuer heute Schluss.
                log(f"    {self.suffix}-Kacheln: {error}, Pause bis morgen")
                self.downloads = self.budget
                return None
            except (urllib.error.URLError, TimeoutError, OSError):
                return None
            if data is None:
                self.missing.add(key)
                return None
            with open(path, "wb") as handle:
                handle.write(data)
        try:
            image = self.image.open(io.BytesIO(data)).convert("RGB")
        except Exception:
            return None
        if len(self.memory) > 256:
            self.memory.clear()
        self.memory[key] = image
        return image

    def _position(self, lat, lon, z):
        n = 2 ** z
        xf = (lon + 180) / 360 * n
        lat_r = math.radians(max(min(lat, 85.0), -85.0))
        yf = (1 - math.asinh(math.tan(lat_r)) / math.pi) / 2 * n
        x, y = int(xf), int(yf)
        px = min(int((xf - x) * self.tile_size), self.tile_size - 1)
        py = min(int((yf - y) * self.tile_size), self.tile_size - 1)
        return x, y, px, py

    def _height(self, image, px, py):
        r, g, b = image.getpixel((px, py))
        return r * 256 + g + b / 256 - 32768

    def prefetch(self, points, workers=8):
        """Kacheln fuer viele Punkte gleichzeitig auf die Platte holen.

        Einzeln dauert ein Range-Request am Spiegel ~0,1-1 s; nacheinander
        waeren das fuer die Welt Tage. Nur die Kachel unter dem Punkt selbst,
        Nachbarn am Kachelrand holt _tile wie bisher einzeln.
        """
        from concurrent.futures import ThreadPoolExecutor

        def path_of(key):
            return os.path.join(self.cache_dir, f"{self.suffix}_{key[0]}_{key[1]}_{key[2]}")

        def load(key):
            path = path_of(key)
            if os.path.exists(path) or self.exhausted:
                return
            try:
                data = self.fetch(*key)
            except Throttled:
                return  # _tile meldet es und zieht die Notbremse
            except (urllib.error.URLError, TimeoutError, OSError):
                return
            self.downloads += 1
            if data is not None:
                with open(path + ".tmp", "wb") as handle:
                    handle.write(data)
                os.replace(path + ".tmp", path)

        # Feinste Zoomstufe zuerst; die groebere nur, wo es die feine nicht gibt.
        for z in self.zooms:
            keys = set()
            for lat, lon in points:
                finer = [self._position(lat, lon, f)[:2] for f in self.zooms if f > z]
                if any(os.path.exists(path_of((f, *xy))) for f, xy in zip(self.zooms, finer)):
                    continue
                keys.add((z, *self._position(lat, lon, z)[:2]))
            with ThreadPoolExecutor(workers) as pool:
                list(pool.map(load, keys))

    def zoom_for(self, lat, lon):
        for z in self.zooms:
            x, y, _, _ = self._position(lat, lon, z)
            if self._tile(z, x, y) is not None:
                return z
        return None

    def height(self, lat, lon, z):
        x, y, px, py = self._position(lat, lon, z)
        image = self._tile(z, x, y)
        return None if image is None else self._height(image, px, py)

    def relief(self, lat, lon):
        """(hoehe am punkt, hoehenunterschied im 100-m-kreis) oder None."""
        z = self.zoom_for(lat, lon)
        if z is None:
            return None
        centre = self.height(lat, lon, z)
        if centre is None:
            return None
        m_lat = 111_320.0
        m_lon = max(m_lat * math.cos(math.radians(lat)), 1.0)
        low = high = centre
        for bearing in range(0, 360, 30):
            for distance in (35.0, 70.0, EDGE_RADIUS_METERS):
                c_lat = lat + distance * math.cos(math.radians(bearing)) / m_lat
                c_lon = lon + distance * math.sin(math.radians(bearing)) / m_lon
                h = self.height(c_lat, c_lon, z)
                if h is not None:
                    low, high = min(low, h), max(high, h)
        return centre, high - low

    def standpoint(self, lat, lon, snap_to_edge, ele=None):
        """(lat, lon, hoehe) oder None, wenn keine Daten erreichbar sind."""
        z = self.zoom_for(lat, lon)
        if z is None:
            return None
        centre = self.height(lat, lon, z)
        if centre is None:
            return None
        best = (lat, lon, centre)
        if ele is not None and not snap_to_edge and ele - centre > ELE_TRIGGER_METERS:
            m_lat = 111_320.0
            m_lon = max(m_lat * math.cos(math.radians(lat)), 1.0)
            steps = int(EDGE_RADIUS_METERS // EDGE_STEP_METERS)
            score = None
            for i in range(-steps, steps + 1):
                for j in range(-steps, steps + 1):
                    north, east = i * EDGE_STEP_METERS, j * EDGE_STEP_METERS
                    if north * north + east * east > EDGE_RADIUS_METERS ** 2:
                        continue
                    c_lat, c_lon = lat + north / m_lat, lon + east / m_lon
                    h = self.height(c_lat, c_lon, z)
                    if h is None or abs(h - ele) > ELE_MATCH_METERS:
                        continue
                    # Passende Hoehe zuerst, bei Gleichstand der naehere Punkt.
                    candidate = abs(h - ele) + math.hypot(north, east) / 20
                    if score is None or candidate < score:
                        score, best = candidate, (c_lat, c_lon, h)
        if snap_to_edge:
            m_lat = 111_320.0
            m_lon = max(m_lat * math.cos(math.radians(lat)), 1.0)
            steps = int(EDGE_RADIUS_METERS // EDGE_STEP_METERS)
            for i in range(-steps, steps + 1):
                for j in range(-steps, steps + 1):
                    north, east = i * EDGE_STEP_METERS, j * EDGE_STEP_METERS
                    if north * north + east * east > EDGE_RADIUS_METERS ** 2:
                        continue
                    c_lat, c_lon = lat + north / m_lat, lon + east / m_lon
                    h = self.height(c_lat, c_lon, z)
                    if h is not None and h > best[2]:
                        best = (c_lat, c_lon, h)
            if best[2] - centre < EDGE_MIN_GAIN_METERS:
                best = (lat, lon, centre)
        return best


# ---------------------------------------------------------------- Spots

def needs_height(tags):
    return (tags.get("tourism") == "viewpoint"
            or tags.get("tower:type") == "observation"
            or tags.get("natural") in ("peak", "cliff", "rock"))


def snaps_to_edge(tags):
    # Deckungsgleich mit EdgeStandpointPolicy in der App: nur MOUNTAIN.
    # Aussichtspunkte nicht: an der Steilkueste liegt der hoechste Punkt im
    # Umkreis landeinwaerts (Partilha, Madeira: 95 m ins Feld).
    return tags.get("natural") == "peak"


def ele_of(tags):
    """OSM-Hoehe in Metern oder None ("1050", "1050 m"; Fuss und Murks: None)."""
    raw = str(tags.get("ele", "")).strip().removesuffix("m").strip()
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if -500 < value < 9000 else None


def stale_standpoint(spot):
    """Hoehe neu rechnen: Standpunkt nach alter Regel verschoben (Aussichtspunkt
    auf den hoechsten Punkt im Umkreis) oder ele-Regel noch nicht angewendet."""
    if snaps_to_edge(spot["g"]) or "e" in spot:
        return False
    if "s" in spot:
        return True
    ele = ele_of(spot["g"])
    return "h" in spot and ele is not None and ele - spot["h"] > ELE_TRIGGER_METERS


def spot_key(spot):
    return f"{spot['t']}/{spot['i']}"


def read_cell_file(path):
    with open(path, "rb") as handle:
        return json.loads(zlib.decompress(handle.read(), -15))


def write_cell_file(path, payload):
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    with open(path, "wb") as handle:
        handle.write(compressor.compress(raw) + compressor.flush())


def resolve_height(spot, terrain, totals):
    """Traegt Hoehe (und ggf. Standpunkt an der Kante) in einen Spot ein."""
    if terrain.exhausted:
        return
    ele = ele_of(spot["g"])
    snap = snaps_to_edge(spot["g"])
    stand = terrain.standpoint(spot["a"], spot["o"], snap, ele)
    if stand is None:
        return
    s_lat, s_lon, h = stand
    spot["h"] = round(h, 1)
    if ele is not None and not snap:
        spot["e"] = 1  # ele-Regel angewendet, nicht jeden Tag neu
    if (s_lat, s_lon) != (spot["a"], spot["o"]):
        spot["s"] = [round(s_lat, 6), round(s_lon, 6)]
    totals["heights_new"] += 1


def previous_spots(previous_dir, name):
    path = os.path.join(previous_dir or "", f"{name}.bin")
    if not previous_dir or not os.path.exists(path):
        return None
    try:
        return read_cell_file(path)
    except Exception:
        return None


def previous_manifest(previous_dir):
    path = os.path.join(previous_dir or "", "manifest.json")
    if not previous_dir or not os.path.exists(path):
        return {"cells": {}}
    with open(path) as handle:
        return json.load(handle)


def build_band(band, bands, previous_dir, out_dir, height_budget, time_budget_minutes=290,
               fetch=None):
    """Ein Band traegt fehlende Standpunkthoehen nach, Rheintal zuerst.

    `height_budget` Kacheln je Band als Notbremse. Geaendert wird nur, was eine
    Hoehe bekommt; der Rest kommt beim Zusammenbauen aus dem letzten Katalog.
    """
    os.makedirs(out_dir, exist_ok=True)
    cache = os.path.join(out_dir, "..", ".terrain-cache")
    terrain = Terrain(cache, height_budget, fetch or MapterhornArchive())
    old = previous_manifest(previous_dir)
    names = sorted((n for n, c in old["cells"].items() if c), key=home_distance)[band::bands]
    started = time.time()
    deadline = started + time_budget_minutes * 60
    cells_out = {}
    totals = {"heights_new": 0, "heights_missing": 0}

    for name in names:
        if time.time() > deadline or terrain.exhausted:
            log(f"  Zeit oder Budget um bei {name}: Rest morgen")
            break
        payload = previous_spots(previous_dir, name)
        if payload is None:
            continue
        before = totals["heights_new"]
        stale = 0
        for spot in payload.get("spots", []):
            if stale_standpoint(spot):
                spot.pop("s", None)
                spot.pop("h", None)
                stale += 1
        terrain.prefetch([(s["a"], s["o"]) for s in payload.get("spots", [])
                          if needs_height(s["g"]) and "h" not in s])
        for spot in payload.get("spots", []):
            if needs_height(spot["g"]) and "h" not in spot and time.time() <= deadline:
                resolve_height(spot, terrain, totals)
                if "h" not in spot:
                    totals["heights_missing"] += 1
        if totals["heights_new"] > before or stale:
            write_cell_file(os.path.join(out_dir, f"{name}.bin"), payload)
            cells_out[name] = len(payload["spots"])
            # Nach jeder Zelle sichern: wird das Band abgebrochen, laedt der
            # Workflow den Zwischenstand trotzdem hoch.
            save_band_manifest(out_dir, band, cells_out)

    save_band_manifest(out_dir, band, cells_out)
    log(f"Band {band}: {len(cells_out)} Zellen geaendert, {totals} · Mapterhorn "
        f"{terrain.downloads} Kacheln · {int(time.time() - started)} s")


def save_band_manifest(out_dir, band, cells):
    path = os.path.join(out_dir, f"manifest-band{band}.json")
    with open(path + ".tmp", "w") as handle:
        json.dump({"cells": cells}, handle)
    os.replace(path + ".tmp", path)


def assemble(bands_dir, previous_dir, out_dir):
    """Hoehen-Lauf: geaenderte Zellen aus den Baendern, der Rest wie gehabt."""
    old = previous_manifest(previous_dir)
    if not old["cells"]:
        sys.exit("Kein Katalog zum Ergaenzen; erst osm.yml laufen lassen")
    os.makedirs(out_dir, exist_ok=True)
    counts = dict(old["cells"])
    for entry in os.listdir(bands_dir):
        if entry.startswith("manifest-band") and entry.endswith(".json"):
            with open(os.path.join(bands_dir, entry)) as handle:
                counts.update(json.load(handle)["cells"])
    for name, count in list(counts.items()):
        if not count:
            continue
        for source in (os.path.join(bands_dir, f"{name}.bin"),
                       os.path.join(previous_dir, f"{name}.bin")):
            if os.path.exists(source):
                shutil.copyfile(source, os.path.join(out_dir, f"{name}.bin"))
                break
        else:
            # Ohne Datei raus aus dem Manifest: die App fragt dort Overpass.
            del counts[name]
    write_manifest(out_dir, counts, old.get("osm", ""), region_dates(old))


def status(release_dir, failed_bands=""):
    """Kurzer Stand fuer das Issue 'Katalog-Status', in Markdown."""
    with open(os.path.join(release_dir, "manifest.json")) as handle:
        manifest = json.load(handle)
    cells = manifest["cells"]
    with_spots = [n for n, c in cells.items() if c]
    need = have = 0
    home = cell_name(*cell_of(*HOME))
    for name in with_spots:
        spots = read_cell_file(os.path.join(release_dir, f"{name}.bin"))["spots"]
        for spot in spots:
            if needs_height(spot["g"]):
                need += 1
                have += "h" in spot
    missing = [n for n in all_cells() if n not in cells]

    lines = [
        f"**{manifest['built'][:10]}** · OSM-Stand {manifest.get('osm') or 'alt (Overpass)'} · "
        f"{len(with_spots)} Kacheln mit Spots · {sum(cells.values())} Spots",
        f"- Standpunkthoehen: {have} von {need} ({round(100 * have / max(need, 1))} %)",
        f"- Rheintal ({home}): "
        + (f"{cells[home]} Spots" if cells.get(home) else "nicht drin"),
    ]
    if missing:
        lines.append(f"- Nicht im Katalog (App fragt dort Overpass): {len(missing)} Zellen")
    if failed_bands:
        lines.append(f"- Ausgefallen: {failed_bands} (behalten den letzten Stand)")
    # "- ALARM:" liest publish.sh und oeffnet dafuer ein eigenes Issue.
    stale = stale_regions(manifest)
    if stale:
        lines.append(f"- ALARM: OSM-Daten aelter als {REGION_MAX_AGE_DAYS} Tage: {', '.join(stale)}")
    print("\n".join(lines))


def selftest():
    """Kleiner Durchlauf ohne Netz: Auswahl, IDs, Zusammenbau, Hoehen, Grenze."""
    global MAX_RELEASE_ASSETS
    features = [
        {"id": "n1", "geometry": {"type": "Point", "coordinates": [7.73, 50.14]},
         "properties": {"tourism": "viewpoint", "name": "Loreley"}},
        {"id": "n2", "geometry": {"type": "Point", "coordinates": [7.5, 50.1]},
         "properties": {"natural": "peak"}},  # ohne Namen: raus
        {"id": "n3", "geometry": {"type": "Point", "coordinates": [7.6, 50.2]},
         "properties": {"tourism": "viewpoint", "access": "private"}},  # privat: raus
        {"id": "w2", "geometry": {"type": "LineString", "coordinates": [[7.0, 50.0], [7.2, 50.4]]},
         "properties": {"natural": "beach"}},
        {"id": "a4", "geometry": {"type": "MultiPolygon", "coordinates": [[[[7.0, 50.0], [7.2, 50.4], [7.0, 50.4], [7.0, 50.0]]]]},
         "properties": {"natural": "beach"}},  # derselbe Weg 2 als Flaeche
        {"id": "a7", "geometry": {"type": "MultiPolygon", "coordinates": [[[[-16.9, 32.6], [-16.8, 32.7], [-16.9, 32.7], [-16.9, 32.6]]]]},
         "properties": {"historic": "castle", "name": "Fortaleza"}},
        {"id": "n4", "geometry": {"type": "Point", "coordinates": [180.0, 10.0]},
         "properties": {"man_made": "lighthouse"}},
    ]
    with tempfile.TemporaryDirectory() as tmp:
        geo = os.path.join(tmp, "x.geojsonseq")
        with open(geo, "w") as handle:
            handle.write("".join("\x1e" + json.dumps(f) + "\n" for f in features))
        opl = os.path.join(tmp, "x.opl")
        with open(opl, "w") as handle:
            handle.write("n9 v1 dV c0 t i0 u T x7.6 y50.3\n"
                         "w8 v1 dV c0 t i0 u Tbuilding=yes Nn10x7.5y50.25,n11x7.7y50.35\n"
                         "r5 v1 dV c0 t i0 u Thistoric=castle,name=Feste%20%Franz,type=site Mw8@,n9@label,r6@\n"
                         "r6 v1 dV c0 t i0 u Thistoric=castle,name=X,type=multipolygon Mw8@outer\n")
        site_relations(opl, geo)
        split_osm(geo, os.path.join(tmp, "osm", "a"))
        split_osm(geo, os.path.join(tmp, "osm", "b"))  # Ueberlappung
        prev = os.path.join(tmp, "prev")
        os.makedirs(prev)
        write_cell_file(os.path.join(prev, "c22_37.bin"), {"spots": [
            {"t": "node", "i": 1, "a": 50.14001, "o": 7.73, "g": {"tourism": "viewpoint"}, "h": 192.0}]})
        assemble_osm(os.path.join(tmp, "osm"), prev, os.path.join(tmp, "rel"))
        with open(os.path.join(tmp, "rel", "manifest.json")) as handle:
            manifest = json.load(handle)
        assert len(manifest["cells"]) == ROWS * COLS
        assert manifest["cells"]["c22_37"] == 3, manifest["cells"]["c22_37"]  # Loreley, Strand, Feste
        spots = {spot_key(s): s for s in read_cell_file(os.path.join(tmp, "rel", "c22_37.bin"))["spots"]}
        assert set(spots) == {"node/1", "way/2", "relation/5"}, set(spots)
        assert spots["relation/5"]["g"]["name"] == "Feste Franz"
        assert (spots["relation/5"]["a"], spots["relation/5"]["o"]) == (50.3, 7.6)
        assert spots["node/1"]["h"] == 192.0 and "s" not in spots["node/1"]
        # Nach alter Regel verschobener Aussichtspunkt: Hoehe neu rechnen, Gipfel behalten.
        assert stale_standpoint({"s": [0, 0], "g": {"tourism": "viewpoint"}})
        assert not stale_standpoint({"s": [0, 0], "g": {"natural": "peak"}})
        assert spots["way/2"]["a"] == 50.2 and spots["way/2"]["o"] == 7.1
        assert manifest["cells"][cell_name(*cell_of(32.65, -16.85))] == 1
        assert "relation/3" in {spot_key(s) for s in read_cell_file(
            os.path.join(tmp, "rel", cell_name(*cell_of(32.65, -16.85)) + ".bin"))["spots"]}
        assert manifest["cells"][cell_name(*cell_of(10.0, -180.0))] == 1  # Datumsgrenze

        # Hoehen-Lauf ohne Baender: alles bleibt, wie es war.
        os.makedirs(os.path.join(tmp, "bands"))
        assemble(os.path.join(tmp, "bands"), os.path.join(tmp, "rel"), os.path.join(tmp, "rel2"))
        with open(os.path.join(tmp, "rel2", "manifest.json")) as handle:
            assert json.load(handle)["cells"] == manifest["cells"]

        # Teil-Lauf: nur Region "a" neu, Madeira (nicht drin) bleibt, fremde Spots am Rand bleiben.
        os.makedirs(os.path.join(tmp, "osm2", "a"))
        with open(os.path.join(tmp, "osm2", "a", "c22_37.json"), "w") as handle:
            json.dump([{"t": "node", "i": 99, "a": 50.5, "o": 7.5, "g": {"tourism": "viewpoint"}}], handle)
        assemble_osm(os.path.join(tmp, "osm2"), os.path.join(tmp, "rel"), os.path.join(tmp, "rel4"), partial=True)
        with open(os.path.join(tmp, "rel4", "manifest.json")) as handle:
            part = json.load(handle)
        assert part["cells"]["c22_37"] == 4 and part["osm"].endswith("(teilweise)")

        # Eine bekannte Region fehlt: automatisch Teil-Lauf, jede Region mit eigenem Stand.
        os.makedirs(os.path.join(tmp, "osm3", "europe"))
        with open(os.path.join(tmp, "osm3", "europe", "c22_37.json"), "w") as handle:
            json.dump([{"t": "node", "i": 98, "a": 50.6, "o": 7.6, "g": {"tourism": "viewpoint"}}], handle)
        with open(os.path.join(tmp, "rel", "manifest.json")) as handle:
            old = json.load(handle)
        old["osm"], old["osmRegions"] = "2026-11-08", {}
        os.makedirs(os.path.join(tmp, "rel5"))
        for name in os.listdir(os.path.join(tmp, "rel")):
            shutil.copyfile(os.path.join(tmp, "rel", name), os.path.join(tmp, "rel5", name))
        with open(os.path.join(tmp, "rel5", "manifest.json"), "w") as handle:
            json.dump(old, handle)
        assemble_osm(os.path.join(tmp, "osm3"), os.path.join(tmp, "rel5"), os.path.join(tmp, "rel6"))
        with open(os.path.join(tmp, "rel6", "manifest.json")) as handle:
            mixed = json.load(handle)
        assert mixed["osm"].endswith("(teilweise)")
        assert mixed["osmRegions"]["asia"] == "2026-11-08" and mixed["osmRegions"]["europe"] != "2026-11-08"
        assert mixed["cells"][cell_name(*cell_of(32.65, -16.85))] == 1  # nicht geholte Zelle bleibt
        assert stale_regions(mixed, datetime.date(2026, 12, 14))[0] == "asia (2026-11-08)"
        assert "europe" not in " ".join(stale_regions(mixed, datetime.date(2026, 12, 14)))
        assert not stale_regions({"osm": "2026-12-01"}, datetime.date(2026, 12, 14))
        with open(os.path.join(tmp, "order.json"), "w") as handle:
            json.dump(mixed, handle)
        order = region_order(os.path.join(tmp, "order.json"))
        assert order[-1] == "europe" and len(order) == len(OSM_REGIONS)
        assert region_order(os.path.join(tmp, "fehlt.json"), '["europe"]') == ["europe"]
        assert part["cells"][cell_name(*cell_of(32.65, -16.85))] == 1
        assert os.path.exists(os.path.join(tmp, "rel4", cell_name(*cell_of(32.65, -16.85)) + ".bin"))

        # Zu viele Zellen fuers Release: die kleinsten fliegen raus.
        MAX_RELEASE_ASSETS = 3
        assemble(os.path.join(tmp, "bands"), os.path.join(tmp, "rel"), os.path.join(tmp, "rel3"))
        with open(os.path.join(tmp, "rel3", "manifest.json")) as handle:
            cells = json.load(handle)["cells"]
        assert sum(1 for c in cells.values() if c) == 2 and cells["c22_37"] == 3
        assert len([f for f in os.listdir(os.path.join(tmp, "rel3")) if f.endswith(".bin")]) == 2

    # ele-Regel: Kartenpunkt 892 m, Kante mit 1050 m liegt 90 m noerdlich.
    class Slope:
        def zoom_for(self, lat, lon):
            return 13

        def height(self, lat, lon, z):
            return 1050.0 if lat >= 32.7 + 85 / 111_320 else 892.0
    lat, lon, h = Terrain.standpoint(Slope(), 32.7, -16.96, False, 1050.0)
    assert h == 1050.0 and lat > 32.7, (lat, h)
    assert Terrain.standpoint(Slope(), 32.7, -16.96, False, None) == (32.7, -16.96, 892.0)
    assert Terrain.standpoint(Slope(), 32.7, -16.96, False, 1500.0) == (32.7, -16.96, 892.0)
    assert ele_of({"ele": "1050 m"}) == 1050.0 and ele_of({"ele": "3000 ft"}) is None
    view = {"g": {"tourism": "viewpoint", "ele": "1050"}, "h": 892.0}
    assert stale_standpoint(view) and not stale_standpoint({**view, "e": 1})
    assert not stale_standpoint({**view, "h": 1040.0}) and not stale_standpoint({**view, "h": 1200.0})
    assert Terrain.standpoint(Slope(), 32.7, -16.96, False, 800.0) == (32.7, -16.96, 892.0)
    log("Selbsttest ok")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--band", type=int)
    parser.add_argument("--bands", type=int, default=6)
    parser.add_argument("--previous")
    parser.add_argument("--out")
    parser.add_argument("--assemble")
    parser.add_argument("--split-osm", help="osmium-Export (geojsonseq) einer Region")
    parser.add_argument("--assemble-osm", help="Ordner mit allen Regionen")
    parser.add_argument("--partial", action="store_true",
                        help="nur einige Regionen: Rest bleibt wie im letzten Katalog")
    parser.add_argument("--site-relations", nargs=2, metavar=("OPL", "GEOJSONSEQ"),
                        help="Relationen ohne Flaeche an den Export anhaengen")
    parser.add_argument("--status", help="Release-Ordner: Stand als Markdown ausgeben")
    parser.add_argument("--failed-bands", default="")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--region-order", nargs="+", metavar=("MANIFEST", "REGIONEN"),
                        help="Regionen fuer osm.yml als JSON, aeltester OSM-Stand zuerst")
    parser.add_argument("--height-budget", type=int, default=1_000_000,
                        help="Mapterhorn-Kacheln je Band und Lauf (Notbremse)")
    parser.add_argument("--time-budget", type=int, default=290,
                        help="Minuten; danach nur noch speichern")
    args = parser.parse_args()

    if args.selftest:
        selftest()
    elif args.site_relations:
        site_relations(*args.site_relations)
    elif args.split_osm:
        split_osm(args.split_osm, args.out)
    elif args.assemble_osm:
        assemble_osm(args.assemble_osm, args.previous, args.out, args.partial)
    elif args.region_order:
        print(json.dumps(region_order(*args.region_order)))
    elif args.status:
        status(args.status, args.failed_bands)
    elif args.assemble:
        assemble(args.assemble, args.previous, args.out)
    else:
        build_band(args.band, args.bands, args.previous, args.out, args.height_budget,
                   time_budget_minutes=args.time_budget)


if __name__ == "__main__":
    main()
