"""Name the city of a coordinate from a local GeoNames list. Nothing leaves the machine."""

from __future__ import annotations

import json
import math
import os
from functools import lru_cache
from pathlib import Path

MAX_KM = 25.0
# A neighbourhood names its city, which can sit further away than the next town.
CITY_KM = 50.0


@lru_cache(maxsize=1)
def _load(directory: str) -> tuple[list[tuple], dict[str, str], dict[str, str]]:
    root = Path(directory)
    rows = []
    with (root / "cities500.txt").open(encoding="utf-8") as handle:
        for line in handle:
            f = line.rstrip("\n").split("\t")
            # name, lat, lon, neighbourhood?, country, admin1, admin2, population
            row = (f[1], float(f[4]), float(f[5]), f[7] in ("PPLX", "PPLH"), f[8], f[10], f[11])
            rows.append((*row, int(f[14] or 0)))
    states = {}
    with (root / "admin1CodesASCII.txt").open(encoding="utf-8") as handle:
        for line in handle:
            code, name, *_ = line.rstrip("\n").split("\t")
            states[code] = name
    countries = {}
    shapes = json.loads((root / "ne_10m_admin_0_countries.geojson").read_text(encoding="utf-8"))
    for feature in shapes["features"]:
        fields = feature["properties"]
        for key in ("ISO_A2_EH", "ISO_A2"):
            countries.setdefault(str(fields.get(key)), str(fields.get("NAME_LONG")))
    return rows, states, countries


def _km(lat: float, lon: float, row: tuple) -> float:
    a, b = math.radians(lat), math.radians(row[1])
    half = math.sin((b - a) / 2) ** 2
    half += math.cos(a) * math.cos(b) * math.sin(math.radians(row[2] - lon) / 2) ** 2
    return 12742 * math.asin(min(1.0, math.sqrt(half)))


def place_name(lat: float, lon: float, directory: str | None = None) -> str | None:
    """ "City, State, Country" for a coordinate, or None far from any town or without the list.

    Reports the city, never the neighbourhood: when the nearest entry is a neighbourhood,
    the answer is the city in the same district with the strongest pull, its population
    over its distance squared. The largest alone would put a beach across the island.
    """
    directory = directory or os.getenv("RECALL_PLACES_DIR", "")
    if not directory or not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == lon == 0):
        return None
    rows, states, countries = _load(directory)
    close = [(_km(lat, lon, row), row) for row in rows if abs(row[1] - lat) < 0.5]
    close = [pair for pair in close if pair[0] <= CITY_KM]
    if not close:
        return None
    distance, nearest = min(close)
    if distance > MAX_KM:
        return None
    if nearest[3]:
        cities = [pair for pair in close if not pair[1][3] and pair[1][4:7] == nearest[4:7]]
        if cities:
            nearest = max(cities, key=lambda pair: pair[1][7] / max(pair[0], 1.0) ** 2)[1]
        else:
            towns = [pair for pair in close if not pair[1][3] and pair[0] <= MAX_KM]
            if not towns:
                return None
            nearest = min(towns)[1]
    parts = [nearest[0], states.get(f"{nearest[4]}.{nearest[5]}"), countries.get(nearest[4])]
    return ", ".join(part for part in parts if part)
