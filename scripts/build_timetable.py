"""Turn TransLink's GTFS timetable and an open map of coffee shops into one small file.

    pip install -r requirements-build.txt
    python scripts/build_timetable.py --out data/timetable.npz

The server loads that file (see timetable.py) and searches it in memory, so
planning a trip with transfers needs no paid routing API and no request per stop.
GitHub Actions runs this every week (.github/workflows/timetable.yml).

Two things keep the file small. Trips that visit the same stops in the same
order share one "pattern", and trips that also take the same time between stops
share one "profile", so a trip is only a start time plus three small numbers.

Sources
- TransLink GTFS static. Route and arrival data used in this product or service
  is provided by permission of TransLink.
- Overture Maps places (coffee shops), https://overturemaps.org
"""
from __future__ import annotations

import argparse
import io
import json
import logging
import sys
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pacsv
import pyarrow.dataset as ds
import pyarrow.fs as pafs

logger = logging.getLogger("build_timetable")

GTFS_URL = "https://gtfs-static.translink.ca/gtfs/google_transit.zip"
BBOX = (-123.33, 49.0, -122.4, 49.42)  # min lon, min lat, max lon, max lat
WINDOW_DAYS = 35
FORMAT_VERSION = 1

OVERTURE_BUCKET = "overturemaps-us-west-2"
SHOP_CATEGORIES = ["coffee_shop", "cafe"]
MIN_CONFIDENCE = 0.75


def read_table(zf: zipfile.ZipFile, name: str, columns: list[str]):
    """All columns as text: GTFS ids can look like numbers but are not."""
    raw = zf.read(f"{name}.txt")
    header = raw[:4096].decode("utf-8-sig").splitlines()[0].split(",")
    present = [c for c in columns if c in header]
    return pacsv.read_csv(
        io.BytesIO(raw),
        convert_options=pacsv.ConvertOptions(
            column_types={c: "string" for c in header}, include_columns=present,
            strings_can_be_null=False),
    )


def to_seconds(column) -> np.ndarray:
    """'HH:MM:SS' (hours may pass 24) to seconds after the service day starts."""
    parts = pc.split_pattern(pc.utf8_trim_whitespace(column).combine_chunks(), ":")
    flat = np.asarray(pc.cast(parts.flatten(), "int32")).reshape(-1, 3)
    return flat[:, 0] * 3600 + flat[:, 1] * 60 + flat[:, 2]


def service_days(zf: zipfile.ZipFile, first: date, days: int) -> tuple[dict[str, int], np.ndarray]:
    """Which services run on which day: service id -> row in a (service, day) table."""
    names = set(zf.namelist())
    active: dict[str, set[int]] = {}
    span = [first + timedelta(days=i) for i in range(days)]
    if "calendar.txt" in names:
        weekdays = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        for row in read_table(zf, "calendar", ["service_id", "start_date", "end_date", *weekdays]).to_pylist():
            active[row["service_id"]] = {
                i for i, day in enumerate(span)
                if row["start_date"] <= day.strftime("%Y%m%d") <= row["end_date"] and row[weekdays[day.weekday()]] == "1"
            }
    if "calendar_dates.txt" in names:
        index = {day.strftime("%Y%m%d"): i for i, day in enumerate(span)}
        for row in read_table(zf, "calendar_dates", ["service_id", "date", "exception_type"]).to_pylist():
            i = index.get(row["date"])
            if i is None:
                continue
            days_on = active.setdefault(row["service_id"], set())
            days_on.add(i) if row["exception_type"] == "1" else days_on.discard(i)
    running = sorted(s for s, on in active.items() if on)
    table = np.zeros((len(running), days), dtype=bool)
    for row, service in enumerate(running):
        table[row, sorted(active[service])] = True
    return {s: i for i, s in enumerate(running)}, table


def compile_gtfs(zf: zipfile.ZipFile, first: date, days: int) -> dict[str, np.ndarray]:
    services, service_table = service_days(zf, first, days)
    if not services:
        raise SystemExit(f"The timetable has no service between {first} and {first + timedelta(days=days)}.")

    routes = read_table(zf, "routes", ["route_id", "route_short_name", "route_long_name", "route_type"]).to_pylist()
    route_index = {r["route_id"]: i for i, r in enumerate(routes)}

    trips = [t for t in read_table(zf, "trips", ["trip_id", "route_id", "service_id", "trip_headsign"]).to_pylist()
             if t["service_id"] in services]
    trip_info = {t["trip_id"]: t for t in trips}

    stop_rows = read_table(zf, "stops", ["stop_id", "stop_name", "stop_lat", "stop_lon", "stop_code"]).to_pylist()
    stop_index = {s["stop_id"]: i for i, s in enumerate(stop_rows)}

    st = read_table(zf, "stop_times", ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence",
                                       "pickup_type", "drop_off_type"])
    st = st.filter(pc.is_in(st["trip_id"], value_set=as_strings(trip_info)))
    st = st.append_column("seq", pc.cast(st["stop_sequence"], "int32"))
    st = st.sort_by([("trip_id", "ascending"), ("seq", "ascending")])

    arr, dep = to_seconds(st["arrival_time"]), to_seconds(st["departure_time"])
    stops = np.array([stop_index[s] for s in st["stop_id"].to_pylist()], dtype=np.int32)

    def closed(column: str) -> np.ndarray:
        if column not in st.column_names:
            return np.zeros(len(stops), dtype=bool)
        return np.asarray(pc.equal(st[column], "1").combine_chunks().to_numpy(zero_copy_only=False))

    # bit 1: nobody may board here; bit 2: nobody may get off here.
    rules = (closed("pickup_type") * 1 + closed("drop_off_type") * 2).astype(np.int8)

    ids = np.asarray(st["trip_id"].to_pylist())
    starts = np.flatnonzero(np.r_[True, ids[1:] != ids[:-1]])
    ends = np.r_[starts[1:], len(ids)]

    patterns: dict[tuple, int] = {}
    profiles: dict[bytes, int] = {}
    headsigns: dict[str, int] = {}
    pat_stops, pat_rules, pat_route, pat_len = [], [], [], []
    prof_arr, prof_dep, prof_at, prof_next = [], [], [], 0
    rows = []
    for a, b in zip(starts, ends):
        if b - a < 2:
            continue
        info = trip_info[ids[a]]
        route = route_index[info["route_id"]]
        key = (route, stops[a:b].tobytes(), rules[a:b].tobytes())
        pattern = patterns.get(key)
        if pattern is None:
            pattern = patterns[key] = len(patterns)
            pat_stops.append(stops[a:b]); pat_rules.append(rules[a:b])
            pat_route.append(route); pat_len.append(b - a)
        start = int(dep[a])
        rel_arr, rel_dep = (arr[a:b] - start).astype(np.int32), (dep[a:b] - start).astype(np.int32)
        shape = rel_arr.tobytes() + rel_dep.tobytes()
        profile = profiles.get(shape)
        if profile is None:
            profile = profiles[shape] = len(profiles)
            prof_arr.append(rel_arr); prof_dep.append(rel_dep)
            prof_at.append(prof_next); prof_next += len(rel_arr)
        head = headsigns.setdefault(info.get("trip_headsign") or "", len(headsigns))
        rows.append((pattern, start, profile, services[info["service_id"]], head))

    order = sorted(range(len(rows)), key=rows.__getitem__)
    trip = np.array([rows[i] for i in order], dtype=np.int32)
    logger.info("%d trips, %d patterns, %d profiles", len(trip), len(patterns), len(profiles))
    return {
        "stop_id": np.array([s["stop_id"] for s in stop_rows]),
        "stop_name": np.array([s["stop_name"] for s in stop_rows]),
        "stop_lat": np.array([float(s["stop_lat"]) for s in stop_rows]),
        "stop_lon": np.array([float(s["stop_lon"]) for s in stop_rows]),
        "stop_code": np.array([s.get("stop_code") or "" for s in stop_rows]),
        "route_name": np.array([(r["route_short_name"] or r["route_long_name"]).strip() for r in routes]),
        "route_type": np.array([int(r["route_type"]) for r in routes], dtype=np.int32),
        "headsign": np.array(list(headsigns)),
        "pat_stops": np.concatenate(pat_stops), "pat_rules": np.concatenate(pat_rules),
        "pat_len": np.array(pat_len, dtype=np.int32), "pat_route": np.array(pat_route, dtype=np.int32),
        "prof_arr": np.concatenate(prof_arr), "prof_dep": np.concatenate(prof_dep),
        "prof_at": np.array(prof_at, dtype=np.int32),
        "trip_pattern": trip[:, 0], "trip_start": trip[:, 1], "trip_profile": trip[:, 2],
        "trip_service": trip[:, 3], "trip_headsign": trip[:, 4],
        "service_days": service_table,
    }


def as_strings(keys):
    return pa.array(list(keys), type=pa.string())


def latest_overture_release() -> str:
    url = f"https://{OVERTURE_BUCKET}.s3.us-west-2.amazonaws.com/?list-type=2&prefix=release/&delimiter=/"
    with urllib.request.urlopen(url, timeout=60) as res:
        root = ET.fromstring(res.read())
    ns = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
    return sorted(p.text for p in root.findall(".//s3:CommonPrefixes/s3:Prefix", ns))[-1]


def coffee_shops() -> dict[str, np.ndarray]:
    """Every open coffee shop in the region. Needs no key; reads only the matching rows."""
    release = latest_overture_release()
    places = ds.dataset(f"{OVERTURE_BUCKET}/{release}theme=places/type=place/", format="parquet",
                        filesystem=pafs.S3FileSystem(anonymous=True, region="us-west-2"))
    min_lon, min_lat, max_lon, max_lat = BBOX
    box = lambda f: pc.field("bbox", f)  # noqa: E731
    rows = places.to_table(
        columns=["names", "addresses", "bbox", "confidence", "operating_status"],
        filter=(box("xmin") > min_lon) & (box("xmax") < max_lon) & (box("ymin") > min_lat) & (box("ymax") < max_lat)
        & pc.field("basic_category").isin(SHOP_CATEGORIES) & (pc.field("confidence") >= MIN_CONFIDENCE),
    ).to_pylist()
    seen, shops = set(), []
    for r in rows:
        name = ((r["names"] or {}).get("primary") or "").strip()
        if not name or (r["operating_status"] or "open") != "open":
            continue
        lat, lon = r["bbox"]["ymin"], r["bbox"]["xmin"]
        key = (name.lower()[:9], round(lat, 3), round(lon, 3))
        if key in seen:
            continue
        seen.add(key)
        street = ((r["addresses"] or [{}])[0] or {}).get("freeform") or ""
        shops.append((name[:80], street[:120], lat, lon))
    if not shops:
        raise SystemExit("No coffee shops found: the places source may have changed.")
    logger.info("%d coffee shops from %s", len(shops), release)
    names, streets, lats, lons = zip(*shops)
    return {"shop_name": np.array(names), "shop_street": np.array(streets),
            "shop_lat": np.array(lats), "shop_lon": np.array(lons)}


def check(path: Path, day: date) -> None:
    """Load the file the way the server does. Better to fail here than to publish a broken one."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from timetable import Timetable

    tt = Timetable.load(path)
    trips = sum(len(line.trips) for line in tt.day(day)[0].lines)
    logger.info("Check: %d trips on %s, %d stops in use, %d shops", trips, day, sum(tt.served), len(tt.shop_name))
    if trips < 5000 or sum(tt.served) < 3000 or len(tt.shop_name) < 300:
        raise SystemExit("The timetable looks incomplete, so it was not accepted.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gtfs", default=GTFS_URL, help="URL or path of the GTFS zip")
    p.add_argument("--out", type=Path, default=Path("data/timetable.npz"))
    p.add_argument("--from-date", type=date.fromisoformat, default=None, help="first day to include (default: yesterday)")
    p.add_argument("--days", type=int, default=WINDOW_DAYS)
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(message)s")

    if args.gtfs.startswith("http"):
        logger.info("Downloading %s", args.gtfs)
        with urllib.request.urlopen(args.gtfs, timeout=300) as res:
            source = io.BytesIO(res.read())
    else:
        source = args.gtfs
    first = args.from_date or (datetime.now(timezone.utc).date() - timedelta(days=1))
    with zipfile.ZipFile(source) as zf:
        data = compile_gtfs(zf, first, args.days)
    data |= coffee_shops()
    data["meta"] = np.array(json.dumps({
        "version": FORMAT_VERSION, "first_day": first.isoformat(), "days": args.days,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    np.savez_compressed(args.out, **data)
    logger.info("Wrote %s (%.1f MB)", args.out, args.out.stat().st_size / 1e6)
    check(args.out, first + timedelta(days=2))


if __name__ == "__main__":
    main()
