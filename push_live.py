#!/usr/bin/env python3
"""Fetch live ADS-B snapshots for curated airports and publish as static JSON.

Runs every 5 minutes via cron, but only fetches when users are active
(on-demand): the frontend pings /api/aasmaan/heartbeat while open, and
this script skips the fetch if nobody has been active in the last 10 minutes.
The sandbox CAN reach adsb.lol (the Cloudflare Worker cannot —
adsb.fi/adsb.lol 403 Workers egress), so we fetch here and publish via
Pages Direct Upload (which doesn't consume the 500/mo build quota).

Output: ~/workspace/aasmaan/data/{ICAO}.json + index.json, deployed to the
`aasmaan-data` Pages project with `Access-Control-Allow-Origin: *` on JSON.
"""
from __future__ import annotations

import urllib.request as _urllib_request

WORKER_HEALTH_URL = "https://anubhavjindal.com/api/aasmaan/health"
IDLE_SKIP_MINUTES = 10


def anyone_active():
    """Check via Worker health endpoint if any user was active recently."""
    try:
        req = _urllib_request.Request(WORKER_HEALTH_URL, headers={
            "User-Agent": "Aasmaan/1.0 (snapshot-cron; anubhavjindal.com)",
        })
        with _urllib_request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8"))
        return bool(data.get("active"))
    except Exception as e:
        # If we can't check, assume active (better to fetch than go stale).
        print(f"health check failed ({e}); assuming active", flush=True)
        return True

import json
import os
import subprocess
import sys
import time
import urllib.request

# ICAO, lat, lon — major airports with dense ADS-B coverage.
AIRPORTS = [
    ("KSFO", 37.62, -122.38), ("KLAX", 33.94, -118.41),
    ("KJFK", 40.64, -73.78), ("KEWR", 40.69, -74.17),
    ("KLGA", 40.78, -73.87), ("KORD", 41.97, -87.91),
    ("KMDW", 41.79, -87.75), ("KATL", 33.64, -84.43),
    ("KDFW", 32.90, -97.04), ("KDEN", 39.86, -104.67),
    ("KSEA", 47.45, -122.31), ("KPDX", 45.59, -122.60),
    ("KMIA", 25.79, -80.29), ("KMCO", 28.43, -81.31),
    ("KTPA", 27.98, -82.53), ("KBOS", 42.36, -71.01),
    ("KDCA", 38.85, -77.04), ("KBWI", 39.18, -76.67),
    ("KPHL", 39.87, -75.24), ("KPHX", 33.44, -112.01),
    ("KLAS", 36.08, -115.15), ("KIAH", 29.98, -95.34),
    ("KHOU", 29.65, -95.28), ("KMSP", 44.88, -93.22),
    ("KDTW", 42.21, -83.35), ("KSLC", 40.79, -111.98),
    ("KSAN", 32.73, -117.19), ("KAUS", 30.19, -97.67),
    ("KRDU", 35.88, -78.79), ("KBNA", 36.13, -86.68),
    ("KSTL", 38.75, -90.37),
    ("EGLL", 51.47, -0.45), ("LFPG", 49.01, 2.55),
    ("EDDF", 50.03, 8.56), ("EHAM", 52.31, 4.76),
    ("OMDB", 25.25, 55.36), ("VHHH", 22.31, 113.91),
    ("RJTT", 35.55, 139.78), ("YSSY", -33.95, 151.18),
    ("CYYZ", 43.68, -79.63), ("VIDP", 28.57, 77.10),
    ("VOBL", 13.20, 77.71), ("VOMM", 12.99, 80.17),
]

DIST_NM = 100
ADSB_LOL = "https://api.adsb.lol/v2"
ADSB_FI = "https://opendata.adsb.fi/api/v2"
UA = "Aasmaan/1.0 (free flight tracker; anubhavjindal.com)"
# Below this many aircraft, also try adsb.fi and merge (dedupe by hex) —
# free feeder coverage is sparse in some regions (e.g. India).
# AirLabs (free 1000/mo, we budget 600) enriches non-US airports where
# ADS-B feeder coverage is thin. When the monthly budget is exhausted,
# snapshots carry "airlabs_limited": true so the UI can explain why.
def is_us_airport(icao):
    """US ICAO prefixes: K (continental), PA/PH (Alaska/Hawaii), TJ/TI (PR/VI), PG (Guam)."""
    icao = (icao or "").upper()
    return (icao.startswith("K") or icao.startswith("PA") or icao.startswith("PH")
            or icao.startswith("TJ") or icao.startswith("TI") or icao.startswith("PG"))


def airlabs_quota_exhausted():
    """True if the monthly AirLabs budget is spent."""
    month = time.strftime("%Y-%m")
    q = _load_quota()
    mq = q.get(month, {"used": 0})
    return mq.get("used", 0) >= AIRLABS_MONTHLY_BUDGET
SPARSE_THRESHOLD = 15

# AirLabs: gap filler for sparse regions (India). Free tier: 1000 req/month.
# Only queried when an airport is still sparse after adsb.lol+adsb.fi, at most
# once per 6h per airport, with a monthly quota guard. Key stays server-side
# via the custom.airlabs connector surrogate — never in frontend code.
AIRLABS_BBOX_DEG = 2.0  # ±2° around airport
AIRLABS_MIN_INTERVAL_H = 6
AIRLABS_MONTHLY_BUDGET = 600  # of 1000 free; keep headroom

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(os.path.dirname(HERE), "data")
QUOTA_FILE = os.path.join(HERE, "airlabs_quota.json")
AIRLABS_CACHE_FILE = os.path.join(HERE, "airlabs_cache.json")
AIRLABS_CACHE_MAX_AGE_H = 12  # reuse last AirLabs result up to 12h when guard blocks fresh fetch
PAGES_DEPLOY = os.path.join(HERE, "pages_deploy.py")
PROJECT = "aasmaan-data"

HEADERS_FILE = """/*.json
  Access-Control-Allow-Origin: *
  Cache-Control: public, max-age=240
"""


def fetch_airport(icao, lat, lon):
    """Fetch from adsb.lol; supplement with adsb.fi when sparse. Returns (ac_list, sources)."""
    url = f"{ADSB_LOL}/lat/{lat:.2f}/lon/{lon:.2f}/dist/{DIST_NM}"
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    ac = []
    sources = []
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data.get("ac"), list):
                    ac = data["ac"]
                    sources.append("adsb.lol")
    except Exception as e:
        print(f"{icao}: adsb.lol failed: {e}", flush=True)

    # Sparse region? Try adsb.fi too and merge (dedupe by hex).
    if len(ac) < SPARSE_THRESHOLD:
        time.sleep(1)
        url2 = f"{ADSB_FI}/lat/{lat:.2f}/lon/{lon:.2f}/dist/{DIST_NM}"
        req2 = urllib.request.Request(url2, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req2, timeout=25) as resp2:
                if resp2.status == 200:
                    data2 = json.loads(resp2.read().decode("utf-8"))
                    # adsb.lol uses "ac"; adsb.fi's v2 endpoint uses "aircraft".
                    # (2026-10-17: fallback silently yielded zero aircraft because
                    # only "ac" was checked, while adsb.lol was down.)
                    ac2 = data2.get("ac")
                    if not isinstance(ac2, list):
                        ac2 = data2.get("aircraft")
                    if not isinstance(ac2, list):
                        ac2 = []
                    if ac2:
                        seen = {str(a.get("hex", "")).lower() for a in ac if a.get("hex")}
                        for a in ac2:
                            hx = str(a.get("hex", "")).lower()
                            if hx and hx not in seen:
                                seen.add(hx)
                                ac.append(a)
                        sources.append("adsb.fi")
        except Exception as e:
            print(f"{icao}: adsb.fi failed: {e}", flush=True)

    # NOTE (2026-10-13): AirLabs moved to on-demand via Worker (/airlabs/live).
    # The cron no longer calls AirLabs — with low traffic, background fetching
    # wastes quota. Frontend enriches non-US airports live when viewed.
    return ac, sources


def _load_quota():
    try:
        with open(QUOTA_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _load_airlabs_cache():
    try:
        with open(AIRLABS_CACHE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_airlabs_cache(c):
    try:
        with open(AIRLABS_CACHE_FILE, "w") as f:
            json.dump(c, f)
    except Exception as e:
        print(f"airlabs cache save failed: {e}", flush=True)


def _save_quota(q):
    try:
        with open(QUOTA_FILE, "w") as f:
            json.dump(q, f)
    except Exception as e:
        print(f"quota save failed: {e}", flush=True)


def fetch_airlabs(icao, lat, lon):
    """Quota-guarded AirLabs bbox fetch. Returns normalized ac list or []."""
    now = time.time()
    month = time.strftime("%Y-%m")
    q = _load_quota()
    mq = q.get(month, {"used": 0, "airports": {}})
    if mq["used"] >= AIRLABS_MONTHLY_BUDGET:
        print(f"{icao}: airlabs quota exhausted ({mq['used']}/{AIRLABS_MONTHLY_BUDGET})", flush=True)
        return []
    last = mq["airports"].get(icao, 0)
    if now - last < AIRLABS_MIN_INTERVAL_H * 3600:
        # Guard blocks fresh fetch — reuse cached result if fresh enough.
        cache = _load_airlabs_cache()
        entry = cache.get(icao)
        if entry and now - entry.get("fetched_at", 0) < AIRLABS_CACHE_MAX_AGE_H * 3600:
            return entry.get("ac", [])
        return []
    # Build bbox and fetch via surrogate credential.
    d = AIRLABS_BBOX_DEG
    bbox = f"{lat-d:.2f},{lon-d:.2f},{lat+d:.2f},{lon+d:.2f}"
    try:
        sys.path.insert(0, "/opt/hatch/skills/skill-creator/bin")
        from dynamic_credentials import url_with_surrogate_query_param, read_json_response
        base = f"https://airlabs.co/api/v9/flights?bbox={bbox}"
        url = url_with_surrogate_query_param(
            base, "custom.airlabs", allowed_hosts=("airlabs.co",))
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = read_json_response(resp)
        flights = data.get("response", []) or []
    except Exception as e:
        print(f"{icao}: airlabs failed: {e}", flush=True)
        return []
    # Record usage.
    mq["used"] += 1
    mq["airports"][icao] = now
    q[month] = mq
    _save_quota(q)
    # Normalize AirLabs fields to adsb.lol-ish shape.
    out = []
    for f in flights:
        try:
            out.append({
                "hex": (f.get("hex") or "").strip().lower(),
                "flight": (f.get("flight_icao") or f.get("flight_iata") or "").strip().upper(),
                "lat": f.get("lat"), "lon": f.get("lng"),
                "alt_baro": f.get("alt"), "gs": f.get("speed"),
                "track": f.get("dir"), "baro_rate": f.get("v_speed"),
                "r": f.get("reg_number"), "t": f.get("type"),
                "dep_iata": f.get("dep_iata"), "arr_iata": f.get("arr_iata"),
                "src": "airlabs",
            })
        except Exception:
            continue
    # Drop entries without position.
    out = [a for a in out if isinstance(a.get("lat"), (int, float))
           and isinstance(a.get("lon"), (int, float))]
    # Cache the result for reuse between quota-guarded fetches.
    if out:
        cache = _load_airlabs_cache()
        cache[icao] = {"fetched_at": now, "ac": out}
        _save_airlabs_cache(cache)
    return out


def write_file_retry(path, text, what, max_wait_s=90):
    """Write text to path atomically, retrying transient sandbox EPERM flakes.

    The exec/cron sandbox intermittently raises PermissionError EPERM on file
    writes (first seen 2026-10-18) even as root on a writable dir. Retry with
    backoff; raise the last OSError if the flake outlasts max_wait_s.
    """
    start = time.time()
    delay = 2
    attempt = 0
    while True:
        attempt += 1
        try:
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                f.write(text)
            os.replace(tmp, path)
            return
        except OSError as e:
            if time.time() - start + delay > max_wait_s:
                print(f"{what}: write failed after {attempt} attempts ({e}); giving up", flush=True)
                raise
            print(f"{what}: write attempt {attempt} failed ({e}); retrying in {delay}s", flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 20)


def main():
    # On-demand: skip the fetch if nobody's using the app.
    if not anyone_active():
        print(f"skipped: no active users in last {IDLE_SKIP_MINUTES} min", flush=True)
        return 0

    os.makedirs(DATA_DIR, exist_ok=True)
    # _headers is static; only rewrite when it drifted, and tolerate
    # transient sandbox write flakes via write_file_retry.
    headers_path = os.path.join(DATA_DIR, "_headers")
    try:
        with open(headers_path) as f:
            headers_ok = (f.read() == HEADERS_FILE)
    except OSError:
        headers_ok = False
    if not headers_ok:
        write_file_retry(headers_path, HEADERS_FILE, "_headers", max_wait_s=120)

    now_ms = int(time.time() * 1000)
    index = {"updated_at": now_ms, "airports": {}, "callsigns": {}}
    ok_count = 0
    write_fail_streak = 0  # abort the run if the sandbox EPERM flake is persistent

    for icao, lat, lon in AIRPORTS:
        try:
            ac, sources = fetch_airport(icao, lat, lon)
        except Exception as e:
            print(f"{icao}: fetch failed: {e}", flush=True)
            continue
        if not sources:
            print(f"{icao}: all sources failed", flush=True)
            continue
        snap = {
            "icao": icao,
            "lat": lat,
            "lon": lon,
            "dist_nm": DIST_NM,
            "fetched_at": now_ms,
            "total": len(ac),
            "sources": sources,
            "sparse": len(ac) < SPARSE_THRESHOLD,
            "ac": ac,
        }
        # Flag non-US snapshots when the free AirLabs budget is spent, so the
        # UI can explain the thinner coverage honestly.
        if not is_us_airport(icao) and "airlabs" not in sources and airlabs_quota_exhausted():
            snap["airlabs_limited"] = True
        try:
            write_file_retry(os.path.join(DATA_DIR, f"{icao}.json"),
                             json.dumps(snap, separators=(",", ":")),
                             f"{icao}.json", max_wait_s=60)
        except OSError:
            print(f"{icao}: snapshot write failed; skipping airport this run", flush=True)
            write_fail_streak += 1
            if write_fail_streak >= 3:
                print("write failures on 3 consecutive airports: sandbox flake is "
                      "persistent; aborting run so the next slot can retry", flush=True)
                return 1
            continue
        write_fail_streak = 0
        index["airports"][icao] = {
            "lat": lat, "lon": lon, "count": len(ac), "fetched_at": now_ms,
            "sparse": len(ac) < SPARSE_THRESHOLD, "sources": sources,
        }
        for a in ac:
            cs = (a.get("flight") or "").strip().upper()
            if cs:
                # First airport wins; callsigns are globally unique anyway.
                index["callsigns"].setdefault(cs, icao)
        ok_count += 1
        print(f"{icao}: {len(ac)} aircraft ({'+'.join(sources)})"
              f"{' [SPARSE]' if len(ac) < SPARSE_THRESHOLD else ''}", flush=True)
        time.sleep(1)  # be polite to the sources

    write_file_retry(os.path.join(DATA_DIR, "index.json"),
                     json.dumps(index, separators=(",", ":")),
                     "index.json", max_wait_s=120)

    print(f"done: {ok_count}/{len(AIRPORTS)} airports", flush=True)
    if ok_count == 0:
        print("all fetches failed; skipping deploy", flush=True)
        return 1

    r = subprocess.run(
        [sys.executable, PAGES_DEPLOY, "--directory", DATA_DIR,
         "--project", PROJECT, "--commit-message", "aasmaan live snapshot"],
        capture_output=True, text=True, timeout=600,
    )
    print(r.stdout[-2000:], flush=True)
    if r.returncode != 0:
        print(r.stderr[-2000:], flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
