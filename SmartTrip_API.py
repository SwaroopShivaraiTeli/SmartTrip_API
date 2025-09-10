#!/usr/bin/env python3
# SmartTrip Planner – Car only (FREE toll estimates)
# v4.3 (strict city-only + reverse-geocode canonicalization)
# - Suggestions list: city/region ONLY (no geocode fallback)
# - Any picked POI/address/Plus Code -> canonicalized to its CITY via Reverse Geocoding
# - FindPlace + Geocode text fallback both enforced to city types
# - Robust Google Maps links; itinerary window stays visible

import os, sys, json, time, uuid, threading, math, requests, hashlib, re
import html as pyhtml
from urllib.parse import quote
from datetime import datetime, timedelta

from PyQt5.QtCore import Qt, QThread, pyqtSignal, QDateTime, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QLabel, QLineEdit, QPushButton,
    QListWidget, QComboBox, QMessageBox, QCheckBox, QHBoxLayout,
    QProgressDialog, QDoubleSpinBox, QListWidgetItem,
    QDialog, QDialogButtonBox, QFileDialog,
    QDateTimeEdit, QGridLayout, QScrollArea, QWidget as QtWidget, QTextBrowser
)

# -------------------- Config --------------------
API_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
COUNTRY = "in"  # bias to India
DM_CACHE_FILE = "distance_cache.json"
OSM_TOLL_CACHE_FILE = "toll_osm_cache.json"
OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.openstreetmap.ru/api/interpreter",
]

# ***** Accept ONLY real cities/regions *****
CITY_ONLY_TYPES = {
    "locality",
    "administrative_area_level_2",
    "administrative_area_level_1",
    "postal_town",
}
BLOCKED_TYPES = {
    "plus_code", "premise", "establishment", "point_of_interest", "street_address",
    "route", "neighborhood", "sublocality", "sublocality_level_1", "sublocality_level_2",
}

PLUS_CODE_RE = re.compile(r'^[23456789CFGHJMPQRVWX]{4,}\+\w+', re.I)

if not API_KEY:
    print("WARNING: GOOGLE_MAPS_API_KEY not set.", file=sys.stderr)

# ---------------- HTTP session ----------------
_tls = threading.local()
def http():
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": "SmartTrip-CarRealism/4.3"})
        _tls.session = s
    return s

# -------------- tiny JSON caches --------------
def _load_json(path):
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}
def _save_json(obj, path):
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f)
    except Exception:
        pass

def load_dm_cache(): return _load_json(DM_CACHE_FILE)
def save_dm_cache(c): _save_json(c, DM_CACHE_FILE)
def load_osm_toll_cache(): return _load_json(OSM_TOLL_CACHE_FILE)
def save_osm_toll_cache(c): _save_json(c, OSM_TOLL_CACHE_FILE)

def dm_key(o, d, mode, avoid, profile="typical"):
    return f"{o}__{d}__{mode}__{avoid or 'none'}__{profile}"

# ---------------- CITY utils ----------------
def _is_city_like(types_list):
    tset = set(types_list or [])
    if tset & BLOCKED_TYPES:
        return False
    return bool(tset & CITY_ONLY_TYPES)

# ---------------- Places / Geocoding ----------------
def places_autocomplete(query, country=COUNTRY, session_token=None, limit=8):
    """
    Suggestions strictly limited to cities/regions; we DO NOT fallback to generic geocode.
    """
    url = "https://maps.googleapis.com/maps/api/place/autocomplete/json"
    params = {
        "input": query,
        "key": API_KEY,
        "components": f"country:{country}",
        "types": "(cities)"
    }
    if session_token:
        params["sessiontoken"] = session_token

    r = http().get(url, params=params, timeout=(5, 20))
    data = r.json()
    if data.get("status") != "OK":
        return []
    preds = data.get("predictions", [])
    filtered = [p for p in preds if _is_city_like(p.get("types", []))]
    # No fallback here on purpose: keep the list clean.
    return [{"description": p.get("description",""), "place_id": p.get("place_id")}
            for p in filtered[:limit]]

def place_details(place_id):
    """
    Include geometry to allow reverse-geocode canonicalization.
    """
    url = "https://maps.googleapis.com/maps/api/place/details/json"
    params = {
        "place_id": place_id,
        "fields": "name,formatted_address,types,geometry",
        "key": API_KEY
    }
    r = http().get(url, params=params, timeout=(5, 20))
    data = r.json()
    if data.get("status") != "OK":
        return {"name": "", "formatted_address": "", "types": [], "geometry": {}}
    res = data["result"]
    return {
        "name": res.get("name", ""),
        "formatted_address": res.get("formatted_address", ""),
        "types": res.get("types", []),
        "geometry": res.get("geometry", {})
    }

def geocode_reverse(lat, lng):
    url = "https://maps.googleapis.com/maps/api/geocode/json"
    params = {
        "latlng": f"{lat},{lng}",
        "result_type": "locality|administrative_area_level_2|administrative_area_level_1",
        "key": API_KEY,
        "language": "en",
        "region": "in",
    }
    r = http().get(url, params=params, timeout=(5, 20))
    return r.json()

def geocode_address_city(text):
    """
    Geocode a free-text address/plus-code and canonicalize to city/admin area.
    """
    url = "https://maps.googleapis.com/maps/api/geocode/json"
    params = {
        "address": text,
        "components": f"country:{COUNTRY}",
        "key": API_KEY,
        "language": "en",
        "region": "in",
    }
    r = http().get(url, params=params, timeout=(5, 20))
    data = r.json()
    if data.get("status") != "OK":
        return None
    results = data.get("results", [])
    # Prefer locality -> admin2 -> admin1
    def pick(by):
        for res in results:
            t = set(res.get("types", []))
            if by in t:
                return res
        return None
    for typ in ("locality", "administrative_area_level_2", "administrative_area_level_1"):
        chosen = pick(typ)
        if chosen:
            nm = None
            for comp in chosen.get("address_components", []):
                if typ in comp.get("types", []):
                    nm = comp.get("long_name"); break
            if not nm:
                nm = chosen.get("formatted_address", text)
            return {"place_id": chosen.get("place_id"), "name": nm}
    return None

def place_id_from_text(text):
    """
    Try Places FindPlace first (city-only), else Geocoding city canonicalization.
    """
    base = "https://maps.googleapis.com/maps/api/place/findplacefromtext/json"
    def _q(q):
        params = {
            "input": q,
            "inputtype": "textquery",
            "fields": "place_id,name,formatted_address,types",
            "key": API_KEY
        }
        return http().get(base, params=params, timeout=(5, 20)).json()

    # 1) FindPlace with stricter phrasing
    for q in (text, f"{text} city", f"{text}, India"):
        data = _q(q)
        if data.get("status") == "OK":
            cands = [c for c in data.get("candidates", []) if _is_city_like(c.get("types", []))]
            if cands:
                c = cands[0]
                return {"place_id": c["place_id"],
                        "name": c.get("name") or c.get("formatted_address", text)}

    # 2) Geocoding: convert any address/plus-code into its city
    geo = geocode_address_city(text)
    if geo:
        return geo
    return None

def canonicalize_to_city(place_id):
    """
    If place_id isn't a city, map it to the containing city/admin via Reverse Geocode.
    """
    det = place_details(place_id)
    if _is_city_like(det.get("types", [])):
        return {"place_id": place_id, "name": det.get("name") or det.get("formatted_address","")}
    # Reverse geocode using geometry if available
    loc = ((det.get("geometry") or {}).get("location") or {})
    lat, lng = loc.get("lat"), loc.get("lng")
    if lat is None or lng is None:
        return None
    data = geocode_reverse(lat, lng)
    if data.get("status") != "OK":
        return None
    results = data.get("results", [])
    # Choose locality > admin2 > admin1
    target = None
    for typ in ("locality", "administrative_area_level_2", "administrative_area_level_1"):
        for res in results:
            if typ in set(res.get("types", [])):
                target = (typ, res); break
        if target: break
    if not target:
        return None
    typ, res = target
    name = None
    for comp in res.get("address_components", []):
        if typ in comp.get("types", []):
            name = comp.get("long_name"); break
    if not name:
        name = det.get("formatted_address") or det.get("name") or "Unknown"
    return {"place_id": res.get("place_id"), "name": name}

# ------------- Distance Matrix + Directions -------------
def get_distance_matrix_tokens(tokens, mode="driving", avoid=None, progress_cb=None):
    n = len(tokens)
    dist_km = [[0.0]*n for _ in range(n)]
    dur_min = [[0.0]*n for _ in range(n)]
    cache = load_dm_cache()
    missing = []
    for i, o in enumerate(tokens):
        for j, d in enumerate(tokens):
            if i == j: continue
            key = dm_key(o, d, mode, avoid)
            if key in cache:
                dk, dm = cache[key]; dist_km[i][j] = dk; dur_min[i][j] = dm
            else:
                missing.append((i, j, o, d))
    if not missing: return dist_km, dur_min

    base = "https://maps.googleapis.com/maps/api/distancematrix/json"
    by_origin = {}
    for i, j, o, d in missing:
        by_origin.setdefault((i, o), []).append((j, d))
    items = list(by_origin.items())

    for idx, ((i, o), dests) in enumerate(items, start=1):
        for k in range(0, len(dests), 25):
            chunk = dests[k:k+25]
            dest_str = "|".join(d for (_, d) in chunk)
            params = {"origins": o, "destinations": dest_str, "mode": mode, "key": API_KEY, "units": "metric"}
            if avoid: params["avoid"] = avoid
            for attempt in range(4):
                try:
                    resp = http().get(base, params=params, timeout=(5, 25))
                    data = resp.json()
                except Exception:
                    time.sleep(0.6*(attempt+1)); continue
                status = data.get("status")
                if status == "OK":
                    els = data["rows"][0]["elements"]
                    for (j, d), el in zip(chunk, els):
                        if el.get("status") == "OK":
                            meters = el["distance"]["value"]; seconds = el["duration"]["value"]
                            dk = round(meters/1000.0, 3); dm = round(seconds/60.0, 1)
                            dist_km[i][j] = dk; dur_min[i][j] = dm
                            cache[dm_key(o, d, mode, avoid)] = (dk, dm)
                        else:
                            dist_km[i][j] = float("inf"); dur_min[i][j] = float("inf")
                    save_dm_cache(cache); break
                elif status in ("OVER_QUERY_LIMIT","RESOURCE_EXHAUSTED"):
                    time.sleep((1.4**attempt)+0.3)
                else:
                    time.sleep(0.6*(attempt+1))
            time.sleep(0.12)
        if progress_cb:
            progress_cb(min(95, int(60 + 35 * idx / max(1, len(items)))))
    return dist_km, dur_min

def directions_leg(a_token, b_token, mode="driving", avoid=None, depart_dt=None):
    base = "https://maps.googleapis.com/maps/api/directions/json"
    params = {"origin": a_token, "destination": b_token, "mode": mode, "key": API_KEY}
    if avoid: params["avoid"] = avoid
    if depart_dt and mode == "driving":
        params["departure_time"] = int(depart_dt.timestamp())
        params["traffic_model"] = "best_guess"
    r = http().get(base, params=params, timeout=(5, 25))
    data = r.json()
    if data.get("status") == "OK":
        route0 = data["routes"][0]
        leg0 = route0["legs"][0]
        km = leg0["distance"]["value"]/1000.0
        if depart_dt and "duration_in_traffic" in leg0:
            minutes = leg0["duration_in_traffic"]["value"]/60.0
        else:
            minutes = leg0["duration"]["value"]/60.0
        poly = route0.get("overview_polyline", {}).get("points")
        s = leg0.get("start_location", {}); e = leg0.get("end_location", {})
        return km, minutes, poly, data, s.get("lat"), s.get("lng"), e.get("lat"), e.get("lng")
    return float("nan"), float("nan"), None, None, None, None, None, None

# ------ Robust Google Maps link (path-style Directions) ------
def _maps_url_for_leg(a_token, b_token, o_lat, o_lng, d_lat, d_lng, avoid=None):
    if None not in (o_lat, o_lng, d_lat, d_lng):
        origin = f"{o_lat:.7f},{o_lng:.7f}"
        dest   = f"{d_lat:.7f},{d_lng:.7f}"
        return f"https://www.google.com/maps/dir/{quote(origin)}/{quote(dest)}/?dirflg=d&hl=en"
    base = "https://www.google.com/maps/dir/?api=1"
    params = [
        f"origin={quote(a_token, safe='')}",
        f"destination={quote(b_token, safe='')}",
        "travelmode=driving"
    ]
    return f"{base}&{'&'.join(params)}"

# ---------------- Polyline + OSM tolls (unchanged) ----------------
def decode_polyline(polyline_str):
    coords, index, lat, lng = [], 0, 0, 0
    while index < len(polyline_str):
        for coord in (0, 1):
            result = shift = 0
            while True:
                b = ord(polyline_str[index]) - 63; index += 1
                result |= (b & 0x1f) << shift; shift += 5
                if b < 0x20: break
            delta = ~(result >> 1) if (result & 1) else (result >> 1)
            if coord == 0: lat += delta
            else: lng += delta
            if index >= len(polyline_str) and coord == 0: break
        coords.append((lat * 1e-5, lng * 1e-5))
    return coords

def _meters_per_deg(lat_deg):
    lat_m = 111320.0
    lon_m = 111320.0 * math.cos(math.radians(lat_deg))
    return lat_m, lon_m

def _point_segment_distance_m(lat, lon, a_lat, a_lon, b_lat, b_lon):
    lat0 = (a_lat + b_lat) / 2.0
    latm, lonm = _meters_per_deg(lat0)
    Ax, Ay = (a_lon)*lonm, (a_lat)*latm
    Bx, By = (b_lon)*lonm, (b_lat)*latm
    Px, Py = (lon)*lonm,  (lat)*latm
    ABx, ABy = Bx-Ax, By-Ay
    APx, APy = Px-Ax, Py-Ay
    denom = ABx*ABx + ABy*ABy
    if denom <= 1e-9:
        return math.hypot(Px-Ax, Py-Ay)
    t = max(0.0, min(1.0, (APx*ABx + APy*ABy) / denom))
    Cx, Cy = Ax + t*ABx, Ay + t*ABy
    return math.hypot(Px-Cx, Py-Cy)

def _min_distance_point_to_polyline_m(pt_lat, pt_lon, poly_coords):
    dmin = float("inf")
    for i in range(len(poly_coords)-1):
        a, b = poly_coords[i], poly_coords[i+1]
        d = _point_segment_distance_m(pt_lat, pt_lon, a[0], a[1], b[0], b[1])
        if d < dmin: dmin = d
    return dmin

def _bbox_of_coords(coords):
    lats = [c[0] for c in coords]; lons = [c[1] for c in coords]
    return (min(lats), min(lons), max(lats), max(lons))

def _overpass_query_toll_booths_bbox(bbox):
    s, w, n, e = bbox
    q = f"""
    [out:json][timeout:25];
    node["barrier"="toll_booth"]({s},{w},{n},{e});
    out center;
    """
    for url in OVERPASS_ENDPOINTS:
        try:
            r = http().post(url, data={"data": q}, timeout=(15, 45))
            if r.status_code == 429:
                time.sleep(1.2); continue
            data = r.json()
            elements = data.get("elements", [])
            pts = []
            for el in elements:
                lat = el.get("lat") or (el.get("center", {}) or {}).get("lat")
                lon = el.get("lon") or (el.get("center", {}) or {}).get("lon")
                if lat is not None and lon is not None:
                    pts.append((float(lat), float(lon)))
            return pts
        except Exception:
            time.sleep(0.8); continue
    return []

def _toll_cache_key(polyline_str, corridor_m):
    h = hashlib.sha1(polyline_str.encode("utf-8")).hexdigest()
    return f"{h}__{int(corridor_m)}"

def estimate_tolls_osm(polyline_str, corridor_m=300.0):
    if not polyline_str:
        return {"count": None}
    cache = load_osm_toll_cache()
    key = _toll_cache_key(polyline_str, corridor_m)
    if key in cache:
        return {"count": cache[key].get("count")}
    coords = decode_polyline(polyline_str)
    if len(coords) < 2:
        cache[key] = {"count": None}; save_osm_toll_cache(cache)
        return {"count": None}
    s, w, n, e = _bbox_of_coords(coords)
    pad = 0.02
    bbox_expanded = (s - pad, w - pad, n + pad, e + pad)
    booths = _overpass_query_toll_booths_bbox(bbox_expanded)
    if not booths:
        cache[key] = {"count": 0}; save_osm_toll_cache(cache)
        return {"count": 0}
    count = 0
    for (blat, blon) in booths:
        d = _min_distance_point_to_polyline_m(blat, blon, coords)
        if d <= corridor_m:
            count += 1
    cache[key] = {"count": int(count)}
    save_osm_toll_cache(cache)
    return {"count": int(count)}

# ---------------- TSP (NN + 2-Opt) ----------------
def nearest_neighbor(cost, start_idx=0):
    n = len(cost); unvisited = set(range(n))
    tour = [start_idx]; unvisited.remove(start_idx)
    while unvisited:
        last = tour[-1]
        nxt = min(unvisited, key=lambda j: cost[last][j])
        tour.append(nxt); unvisited.remove(nxt)
    return tour

def route_len(tour, cost, return_to_start=False):
    s = sum(cost[tour[i]][tour[i+1]] for i in range(len(tour)-1))
    if return_to_start: s += cost[tour[-1]][tour[0]]
    return s

def two_opt(route, cost, return_to_start=False, max_iter=200):
    best = route[:]; best_len = route_len(best, cost, return_to_start)
    n = len(best); improved = True; it = 0
    while improved and it < max_iter:
        improved = False; it += 1
        for i in range(1, n-2):
            for k in range(i+1, n-1):
                new = best[:i] + best[i:k+1][::-1] + best[k+1:]
                nl = route_len(new, cost, return_to_start)
                if nl + 1e-9 < best_len:
                    best, best_len = new, nl; improved = True
    return best, best_len

# ---------------- Worker ----------------
class OptimizeWorker(QThread):
    finished_ok = pyqtSignal(dict)
    failed = pyqtSignal(str)
    progress = pyqtSignal(int)

    def __init__(self, start_place, dests, mode, return_to_origin, implied_return, avoid):
        super().__init__()
        self.start_place = start_place
        self.dests = dests
        self.mode = mode
        self.return_to_origin = return_to_origin
        self.implied_return = implied_return
        self.avoid = avoid

    def run(self):
        try:
            if not API_KEY: raise RuntimeError("Missing GOOGLE_MAPS_API_KEY")
            pid_start = self.start_place["place_id"]
            dests_clean = [d for d in self.dests if d["place_id"] != pid_start]
            seen, locs = set(), []
            for p in [self.start_place] + dests_clean:
                if p["place_id"] not in seen:
                    locs.append(p); seen.add(p["place_id"])
            names  = [p["name"] for p in locs]
            tokens = [f"place_id:{p['place_id']}" for p in locs]
            name_map = {tok: nm for tok, nm in zip(tokens, names)}

            self.progress.emit(5)
            dist, dur = get_distance_matrix_tokens(tokens, mode=self.mode, avoid=self.avoid,
                                                   progress_cb=lambda v: self.progress.emit(v))
            rtn_flag = self.return_to_origin or self.implied_return
            route = nearest_neighbor(dur, start_idx=0)
            route2, _ = two_opt(route, dur, return_to_start=rtn_flag, max_iter=250)
            self.progress.emit(80)

            idx_pairs = list(zip(route2, route2[1:]))
            if rtn_flag:
                idx_pairs.append((route2[-1], route2[0]))

            segments = []
            tot_km = 0.0; tot_min = 0.0
            for (a_i, b_i) in idx_pairs:
                A = tokens[a_i]; B = tokens[b_i]
                dk, dm, poly, data, o_lat, o_lng, d_lat, d_lng = directions_leg(A, B, mode=self.mode, avoid=self.avoid, depart_dt=None)
                maps_url = _maps_url_for_leg(A, B, o_lat, o_lng, d_lat, d_lng, avoid=self.avoid)
                segments.append({
                    "type": "travel",
                    "a_token": A, "b_token": B,
                    "a_label": name_map[A], "b_label": name_map[B],
                    "km": dk, "min": dm,
                    "poly": poly,
                    "o_lat": o_lat, "o_lng": o_lng, "d_lat": d_lat, "d_lng": d_lng,
                    "maps_url": maps_url,
                })
                tot_km += dk; tot_min += dm

            self.progress.emit(100)
            self.finished_ok.emit({
                "ordered_stops": [names[i] for i in route2],
                "segments": segments,
                "total_km": round(tot_km, 2),
                "total_hours": round(tot_min/60.0, 2),
                "mode": self.mode,
                "roundtrip": rtn_flag
            })
        except Exception as e:
            self.failed.emit(str(e))

# ---------------- Departures dialog (unchanged UI) ----------------
class DeparturesDialog(QDialog):
    def __init__(self, parent, places, existing_map):
        super().__init__(parent)
        self.setWindowTitle("Set departure times (optional)")
        self.resize(580, 540)
        self._rows = {}
        v = QVBoxLayout(self)
        info = QLabel("Tick any cities you want to schedule, then pick date & time.")
        info.setWordWrap(True); v.addWidget(info)
        scroll = QScrollArea(); scroll.setWidgetResizable(True); v.addWidget(scroll)
        container = QtWidget(); grid = QGridLayout(container)
        grid.addWidget(QLabel("Set"), 0, 0)
        grid.addWidget(QLabel("City"), 0, 1)
        grid.addWidget(QLabel("Departure (yyyy-MM-dd HH:mm)"), 0, 2)
        for row, (name, pid) in enumerate(places, start=1):
            chk = QCheckBox()
            dt = QDateTimeEdit(); dt.setCalendarPopup(True); dt.setDisplayFormat("yyyy-MM-dd HH:mm")
            if pid in existing_map:
                chk.setChecked(True); dt.setDateTime(QDateTime(existing_map[pid])); dt.setEnabled(True)
            else:
                dt.setDateTime(QDateTime.currentDateTime()); dt.setEnabled(False)
            chk.stateChanged.connect(lambda s, dtref=dt: dtref.setEnabled(s == Qt.Checked))
            grid.addWidget(chk, row, 0); grid.addWidget(QLabel(name), row, 1); grid.addWidget(dt, row, 2)
            self._rows[pid] = (chk, dt)
        scroll.setWidget(container)
        btns = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel); v.addWidget(btns)
        btns.accepted.connect(self.accept); btns.rejected.connect(self.reject)
    def values(self):
        out = {}
        for pid, (chk, dt) in self._rows.items():
            if chk.isChecked(): out[pid] = dt.dateTime().toPyDateTime()
        return out

# ---------------- UI ----------------
class TripPlanner(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("SmartTrip Planner – Car (City-only inputs)")
        self.setMinimumWidth(780)
        self.sess_token = str(uuid.uuid4())
        self.departure_map = {}
        self._workers = []
        self._progress_dlg = None

        L = QVBoxLayout(self)
        L.addWidget(QLabel("Select starting city:"))
        self.start_input = QLineEdit(); self.start_input.setPlaceholderText("Start typing… e.g., Belagavi")
        L.addWidget(self.start_input)
        self.start_suggest = QListWidget(); self.start_suggest.hide(); L.addWidget(self.start_suggest)

        L.addWidget(QLabel("Type destination cities (press Enter or click a suggestion):"))
        self.dest_input = QLineEdit(); self.dest_input.setPlaceholderText("e.g., Mysuru, Dharwad, Kolhapur")
        L.addWidget(self.dest_input)
        self.dest_suggest = QListWidget(); self.dest_suggest.hide(); L.addWidget(self.dest_suggest)

        L.addWidget(QLabel("Selected destinations:"))
        self.dest_list = QListWidget(); L.addWidget(self.dest_list)

        ctr = QHBoxLayout()
        self.remove_button = QPushButton("Remove selected"); self.remove_button.clicked.connect(self.remove_selected); ctr.addWidget(self.remove_button)
        self.clear_button = QPushButton("Clear all"); self.clear_button.clicked.connect(self.clear_all); ctr.addWidget(self.clear_button)
        L.addLayout(ctr)

        L.addWidget(QLabel("Number of travel days (for grouping only):"))
        self.days_combo = QComboBox(); self.days_combo.addItems([str(i) for i in range(1,31)]); self.days_combo.setCurrentText("4"); L.addWidget(self.days_combo)
        L.addWidget(QLabel("Max driving hours per day (grouping only):"))
        self.maxhrs_spin = QDoubleSpinBox(); self.maxhrs_spin.setRange(4.0,16.0); self.maxhrs_spin.setSingleStep(0.5); self.maxhrs_spin.setValue(9.0); L.addWidget(self.maxhrs_spin)

        L.addWidget(QLabel("Transport mode:"))
        self.mode_combo = QComboBox(); self.mode_combo.addItems(["Car"]); L.addWidget(self.mode_combo)

        self.return_checkbox = QCheckBox("Return to origin (round trip)"); self.return_checkbox.setChecked(False); L.addWidget(self.return_checkbox)
        self.loop_label = QLabel(""); L.addWidget(self.loop_label)

        L.addWidget(QLabel("Route preferences (optional):"))
        avoid_row = QHBoxLayout()
        self.avoid_tolls = QCheckBox("Avoid tolls (routing)")
        self.avoid_highways = QCheckBox("Avoid highways")
        self.avoid_ferries = QCheckBox("Avoid ferries")
        avoid_row.addWidget(self.avoid_tolls); avoid_row.addWidget(self.avoid_highways); avoid_row.addWidget(self.avoid_ferries); avoid_row.addStretch(1)
        L.addLayout(avoid_row)

        L.addWidget(QLabel("Origin departure (optional):"))
        row = QHBoxLayout()
        self.origin_dt_edit = QDateTimeEdit(); self.origin_dt_edit.setCalendarPopup(True)
        self.origin_dt_edit.setDisplayFormat("yyyy-MM-dd HH:mm")
        self.origin_dt_edit.setDateTime(QDateTime.currentDateTime())
        self.origin_use_chk = QCheckBox("Use this time")
        row.addWidget(self.origin_dt_edit); row.addWidget(self.origin_use_chk); row.addStretch(1)
        L.addLayout(row)

        dep_row = QHBoxLayout()
        self.dept_btn = QPushButton("Set departure times (optional)…")
        self.dept_btn.clicked.connect(self.open_departures_dialog)
        self.clear_times_btn = QPushButton("Clear all departure times")
        self.clear_times_btn.clicked.connect(self.clear_departures)
        dep_row.addWidget(self.dept_btn); dep_row.addWidget(self.clear_times_btn); dep_row.addStretch(1)
        L.addLayout(dep_row)

        # Car realism block (unchanged behaviour)
        L.addWidget(QLabel("Car parameters:"))
        car_row1 = QHBoxLayout(); car_row2 = QHBoxLayout(); flags_row = QHBoxLayout()
        car_row1.addWidget(QLabel("Fuel efficiency (km/L):"))
        self.kmpl_spin = QDoubleSpinBox(); self.kmpl_spin.setRange(3.0, 40.0); self.kmpl_spin.setValue(15.0); self.kmpl_spin.setDecimals(1); car_row1.addWidget(self.kmpl_spin)
        car_row1.addWidget(QLabel("Fuel price (₹/L):"))
        self.price_spin = QDoubleSpinBox(); self.price_spin.setRange(40.0, 300.0); self.price_spin.setValue(105.0); self.price_spin.setDecimals(1); car_row1.addWidget(self.price_spin)
        car_row2.addWidget(QLabel("Usable range (km):"))
        self.range_spin = QDoubleSpinBox(); self.range_spin.setRange(100.0, 1500.0); self.range_spin.setValue(600.0); self.range_spin.setDecimals(0); car_row2.addWidget(self.range_spin)
        car_row2.addWidget(QLabel("Long-leg alert (hours):"))
        self.longleg_spin = QDoubleSpinBox(); self.longleg_spin.setRange(1.0, 8.0); self.longleg_spin.setValue(2.5); self.longleg_spin.setDecimals(1); car_row2.addWidget(self.longleg_spin)
        self.show_fuel_chk = QCheckBox("Show fuel estimate"); self.show_fuel_chk.setChecked(False)
        self.tolls_chk = QCheckBox("Estimate tolls from free OSM"); self.tolls_chk.setChecked(True)
        self.avg_toll_spin = QDoubleSpinBox(); self.avg_toll_spin.setRange(0.0, 2000.0); self.avg_toll_spin.setValue(120.0); self.avg_toll_spin.setDecimals(0)
        flags_row.addWidget(self.show_fuel_chk); flags_row.addWidget(self.tolls_chk); flags_row.addWidget(QLabel("Avg ₹/toll:")); flags_row.addWidget(self.avg_toll_spin); flags_row.addStretch(1)
        L.addLayout(car_row1); L.addLayout(car_row2); L.addLayout(flags_row)

        self.optimize_button = QPushButton("Optimize Route"); self.optimize_button.clicked.connect(self.optimize_route); L.addWidget(self.optimize_button)
        self.plan_button = QPushButton("Generate Trip Plan (Current Order)"); self.plan_button.clicked.connect(self.generate_current_order); L.addWidget(self.plan_button)
        self.export_btn = QPushButton("Export CSV…"); self.export_btn.clicked.connect(self.export_csv); L.addWidget(self.export_btn)

        self.start_input.textChanged.connect(self._update_start_suggestions)
        self.dest_input.textChanged.connect(self._update_dest_suggestions)
        self.start_input.returnPressed.connect(self._accept_start_first_or_text)
        self.dest_input.returnPressed.connect(self._accept_dest_first_or_text)
        self.start_suggest.itemClicked.connect(self._pick_start_item)
        self.dest_suggest.itemClicked.connect(self._pick_dest_item)
        self.return_checkbox.stateChanged.connect(self._update_loop_label)

        self._prefill_start("Bengaluru, India")
        self._last_segments = []

    # ----- helpers -----
    def _mode_to_google(self): return "driving"
    def _avoid_param(self):
        parts = []
        if self.avoid_tolls.isChecked(): parts.append("tolls")
        if self.avoid_highways.isChecked(): parts.append("highways")
        if self.avoid_ferries.isChecked(): parts.append("ferries")
        return "|".join(parts) if parts else None

    def _contains_start_in_dests(self):
        pid_start = self.start_input.property("place_id")
        if not pid_start: return False
        return any(self.dest_list.item(i).data(Qt.UserRole) == pid_start for i in range(self.dest_list.count()))

    def _update_start_suggestions(self, text): self._suggest_common(self.start_suggest, text)
    def _update_dest_suggestions(self, text): self._suggest_common(self.dest_suggest, text)

    def _suggest_common(self, widget, text):
        t = text.strip()
        if not t:
            widget.hide(); widget.clear(); return
        preds = places_autocomplete(t, session_token=self.sess_token)
        widget.clear()
        for p in preds:
            it = QListWidgetItem(p["description"]); it.setData(Qt.UserRole, p["place_id"]); widget.addItem(it)
        widget.setVisible(bool(preds))

    # ---- Enter behaviour: suggestion OR city-only text resolve (with geocode canonicalization) ----
    def _accept_start_first_or_text(self):
        if self.start_suggest.count():
            self._pick_start_item(self.start_suggest.item(0))
        else:
            self._pick_start_from_text()

    def _accept_dest_first_or_text(self):
        if self.dest_suggest.count():
            self._pick_dest_item(self.dest_suggest.item(0))
        else:
            self._pick_dest_from_text()

    # ---- city-only selection enforcement + canonicalization ----
    def _pick_start_item(self, item):
        pid = item.data(Qt.UserRole)
        city = canonicalize_to_city(pid)
        if not city:
            QMessageBox.warning(self, "Select a city", "That didn't resolve to a city. Please pick a city line.")
            return
        self.start_input.setText(city["name"])
        self.start_input.setProperty("place_id", city["place_id"])
        self.start_suggest.hide()
        self._update_loop_label()

    def _pick_start_from_text(self):
        text = self.start_input.text().strip()
        if not text: return
        # If user typed a Plus Code or address, we'll still map to city
        cand = place_id_from_text(text)
        if not cand:
            QMessageBox.warning(self, "Not a city",
                "I couldn't find a city/region for that text. Try 'Dharwad, Karnataka'.")
            return
        self.start_input.setText(cand["name"])
        self.start_input.setProperty("place_id", cand["place_id"])
        self._update_loop_label()

    def _prefill_start(self, text):
        cand = place_id_from_text(text)
        if cand:
            self.start_input.setText(cand["name"])
            self.start_input.setProperty("place_id", cand["place_id"])
        self._update_loop_label()

    def _update_loop_label(self):
        start_name = self.start_input.text().strip() or "start"
        if self.return_checkbox.isChecked() or self._contains_start_in_dests():
            self.loop_label.setText(f"Trip will start and end at: {start_name}")
        else:
            self.loop_label.setText("Trip ends at your last destination")

    def _pick_dest_item(self, item):
        pid = item.data(Qt.UserRole)
        city = canonicalize_to_city(pid)
        if not city:
            QMessageBox.warning(self, "Select a city",
                "That looked like an address/business. Pick the city line (e.g., 'Belagavi, Karnataka, India').")
            return
        it = QListWidgetItem(city["name"]); it.setData(Qt.UserRole, city["place_id"])
        existing = [self.dest_list.item(i).data(Qt.UserRole) for i in range(self.dest_list.count())]
        if city["place_id"] not in existing:
            self.dest_list.addItem(it)
        self.dest_input.clear(); self.dest_suggest.hide()
        self._update_loop_label()

    def _pick_dest_from_text(self):
        text = self.dest_input.text().strip()
        if not text: return
        cand = place_id_from_text(text)
        if not cand:
            QMessageBox.warning(self, "Not a city",
                "I couldn't find a city/region for that text. Try 'Belagavi, Karnataka'.")
            return
        it = QListWidgetItem(cand["name"]); it.setData(Qt.UserRole, cand["place_id"])
        existing = [self.dest_list.item(i).data(Qt.UserRole) for i in range(self.dest_list.count())]
        if cand["place_id"] not in existing:
            self.dest_list.addItem(it)
        self.dest_input.clear()
        self._update_loop_label()

    def remove_selected(self):
        for it in self.dest_list.selectedItems():
            self.dest_list.takeItem(self.dest_list.row(it))
        self._update_loop_label()

    def clear_all(self):
        self.dest_list.clear()
        self._update_loop_label()

    def clear_departures(self):
        self.departure_map = {}
        self.origin_use_chk.setChecked(False)
        QMessageBox.information(self, "Cleared", "All departure times cleared.")

    def _collect(self):
        pid_start = self.start_input.property("place_id")
        if not pid_start:
            raise RuntimeError("Select a valid start city from suggestions or press Enter to resolve the text.")
        start = {"name": self.start_input.text().strip(), "place_id": pid_start}
        dests = []
        for i in range(self.dest_list.count()):
            it = self.dest_list.item(i)
            dests.append({"name": it.text(), "place_id": it.data(Qt.UserRole)})
        mode = self._mode_to_google()
        rtn = self.return_checkbox.isChecked()
        implied = self._contains_start_in_dests()
        days = int(self.days_combo.currentText())
        maxh = float(self.maxhrs_spin.value())
        avoid = self._avoid_param()

        dep_map = dict(self.departure_map)
        if self.origin_use_chk.isChecked():
            dep_map[pid_start] = self.origin_dt_edit.dateTime().toPyDateTime()

        car = {
            "kmpl": float(self.kmpl_spin.value()),
            "price": float(self.price_spin.value()),
            "range_km": float(self.range_spin.value()),
            "long_leg_h": float(self.longleg_spin.value()),
            "avg_toll_inr": float(self.avg_toll_spin.value())
        }
        return start, dests, mode, rtn, implied, days, maxh, avoid, dep_map, car

    def open_departures_dialog(self):
        pid_start = self.start_input.property("place_id")
        if not pid_start:
            QMessageBox.warning(self, "Start city", "Pick a valid start city first."); return
        places = [(self.start_input.text().strip(), pid_start)]
        for i in range(self.dest_list.count()):
            it = self.dest_list.item(i)
            places.append((it.text(), it.data(Qt.UserRole)))
        dlg = DeparturesDialog(self, places, self.departure_map)
        if dlg.exec_() == QDialog.Accepted:
            self.departure_map = dlg.values()
            QMessageBox.information(self, "Saved", "Departure times stored. Only those legs will show traffic-aware timestamps.")

    # ----- grouping/validation -----
    def _group_by_cap(self, segments, days, cap_hours):
        out, day_min = [[]], 0.0
        for seg in segments:
            dur_min = seg["min"]
            if out[-1] and (day_min/60.0 + dur_min/60.0 > cap_hours) and (len(out) < days):
                out.append([]); day_min = 0.0
            out[-1].append(seg)
            day_min += dur_min
        return out

    def _validate_departure_conflicts(self, segments, dep_map_tokens):
        conflicts, earliest_arrival = [], {}
        for seg in segments:
            a_tok, b_tok, dur = seg["a_token"], seg["b_token"], seg["min"]
            if a_tok in dep_map_tokens:
                depart = dep_map_tokens[a_tok]
                if a_tok in earliest_arrival and depart < earliest_arrival[a_tok]:
                    conflicts.append(
                        f"Departure from {seg['a_label']} at {depart.strftime('%Y-%m-%d %H:%M')} "
                        f"is before possible arrival ({earliest_arrival[a_tok].strftime('%Y-%m-%d %H:%M')})."
                    )
                arrive = depart + timedelta(minutes=dur)
                if (b_tok not in earliest_arrival) or (arrive > earliest_arrival[b_tok]):
                    earliest_arrival[b_tok] = arrive
        return conflicts

    def _recompute_timed_durations(self, segments, dep_map_tokens, avoid):
        for seg in segments:
            a_tok, b_tok = seg["a_token"], seg["b_token"]
            if a_tok in dep_map_tokens:
                depart = dep_map_tokens[a_tok]
                km, minutes, poly, data, o_lat, o_lng, d_lat, d_lng = directions_leg(a_tok, b_tok, mode="driving", avoid=avoid, depart_dt=depart)
                if not (km != km): seg["km"] = km
                if not (minutes != minutes): seg["min"] = minutes
                if poly: seg["poly"] = poly
                seg["depart_dt"] = depart
                seg["arrive_dt"] = depart + timedelta(minutes=seg["min"])
                if None not in (o_lat, o_lng, d_lat, d_lng):
                    seg["o_lat"], seg["o_lng"], seg["d_lat"], seg["d_lng"] = o_lat, o_lng, d_lat, d_lng
                    seg["maps_url"] = _maps_url_for_leg(a_tok, b_tok, o_lat, o_lng, d_lat, d_lng, avoid=avoid)

    @staticmethod
    def _fmt(dt: datetime) -> str:
        return dt.strftime("%Y-%m-%d %H:%M")

    def _warns_for_seg(self, seg, car):
        warns = []
        if seg["min"] > car["long_leg_h"] * 60.0:
            warns.append(f"⚠ long leg {seg['min']/60.0:.1f}h > {car['long_leg_h']:.1f}h")
        if seg["km"] > car["range_km"]:
            warns.append(f"⚠ exceeds car range ({seg['km']:.0f} km > {car['range_km']:.0f} km)")
        if "arrive_dt" in seg:
            hr = seg["arrive_dt"].hour
            if hr >= 22 or hr < 5:
                warns.append("⚠ night arrival")
        return warns

    def _fuel_for_seg(self, seg, car):
        if not self.show_fuel_chk.isChecked(): return (0.0, 0.0)
        if car["kmpl"] <= 0: return (0.0, 0.0)
        liters = seg["km"] / car["kmpl"]
        cost = liters * car["price"]
        return liters, cost

    def _tolls_for_seg(self, seg, car):
        if not self.tolls_chk.isChecked(): return (None, None)
        poly = seg.get("poly")
        info = estimate_tolls_osm(poly, corridor_m=300.0)
        count = info.get("count")
        if isinstance(count, int):
            return count, count * car["avg_toll_inr"]
        return (None, None)

    def _h(self, s): return pyhtml.escape(str(s), quote=True)

    def _render_html(self, header, segments, days, cap_hours, car, timing_conflicts=None):
        groups = self._group_by_cap(segments, days, cap_hours)
        html = []
        html.append("<html><body style='font-family: Segoe UI, Arial, sans-serif; font-size: 13px;'>")
        html.append("<div>")
        for line in header.split("\n"):
            html.append(f"<div><b>{self._h(line)}</b></div>")
        html.append("</div><br/>")

        if timing_conflicts:
            html.append("<div style='color:#b45309'><b>⚠ Timing conflicts detected:</b></div><ul>")
            for e in timing_conflicts:
                html.append(f"<li>{self._h(e)}</li>")
            html.append("</ul><div>Fix times (or Clear all departure times) and re-run.</div><br/>")

        total_km = sum(s["km"] for s in segments)
        total_min = sum(s["min"] for s in segments)
        total_l = total_fuel_cost = 0.0
        total_toll_cost = total_toll_count = 0

        for di, block in enumerate(groups, 1):
            html.append(f"<h3 style='margin:8px 0'>Day {di}:</h3>")
            dk = dm = 0.0
            last_city = None
            for seg in block:
                liters, fuel_cost = self._fuel_for_seg(seg, car)
                toll_count, toll_cost = self._tolls_for_seg(seg, car)
                if liters: total_l += liters
                if fuel_cost: total_fuel_cost += fuel_cost
                if isinstance(toll_count, int): total_toll_count += toll_count
                if isinstance(toll_cost, (int, float)): total_toll_cost += toll_cost
                dk += seg["km"]; dm += seg["min"]

                base = f"{seg['km']:.1f} km (~{seg['min']:.0f} min)"
                if "depart_dt" in seg and "arrive_dt" in seg and not timing_conflicts:
                    left = f"[{self._fmt(seg['depart_dt'])}] {self._h(seg['a_label'])} → [{self._fmt(seg['arrive_dt'])}] {self._h(seg['b_label'])}: {base}"
                else:
                    left = f"{self._h(seg['a_label'])} → {self._h(seg['b_label'])}: {base}"

                parts = []
                if toll_count is not None:
                    parts.append(f"tolls {toll_count} (₹{toll_cost:.0f})")
                if self.show_fuel_chk.isChecked():
                    parts.append(f"fuel ~{liters:.1f} L (₹{fuel_cost:.0f})")

                line = left
                if parts:
                    line += "  |  " + "  ".join(parts)

                warns = self._warns_for_seg(seg, car)
                if warns:
                    line += "  " + "  ".join(self._h(w) for w in warns)

                html.append(f"<div style='margin:4px 0'>  {line}</div>")
                url = self._h(seg.get('maps_url', 'https://www.google.com/maps'))
                html.append(f"<div style='margin:2px 0 8px 18px'><a href='{url}'>Open in Google Maps</a></div>")
                last_city = seg["b_label"]

            html.append(f"<div><i>— Day total: {dk:.1f} km, {dm/60.0:.1f} h</i></div>")
            if di < len(groups) and last_city:
                html.append(f"<div><i>— Suggested overnight: {self._h(last_city)}</i></div>")
            html.append("<br/>")

        avg = (total_min/60.0)/len(groups) if groups else (total_min/60.0)
        html.append(f"<div><b>Total distance:</b> {total_km:.2f} km</div>")
        html.append(f"<div><b>Estimated driving time:</b> {total_min/60.0:.2f} hours (avg {avg:.1f} h/day)</div>")
        if self.show_fuel_chk.isChecked():
            html.append(f"<div><b>Fuel estimate:</b> ~{total_l:.1f} L  |  ~₹{total_fuel_cost:.0f}</div>")
        html.append(f"<div><b>Tolls total (free OSM est.):</b> ₹{total_toll_cost:.0f}  |  plazas: {total_toll_count}</div>")
        html.append("<br/><div><b>Notes:</b></div><ul>")
        html.append("<li>Inputs are city-only. Addresses/Plus Codes are auto-mapped to their city.</li>")
        html.append("<li>Toll counts come from OpenStreetMap (free). Treat as estimate.</li>")
        html.append("</ul></body></html>")
        return "".join(html)

    # ---------- HTML dialog ----------
    def show_html_dialog(self, title, html_content):
        dlg = QDialog(self); dlg.setWindowTitle(title); dlg.resize(900, 920)
        v = QVBoxLayout(dlg)
        browser = QTextBrowser()
        browser.setHtml(html_content)
        browser.setOpenExternalLinks(False)
        browser.setOpenLinks(False)
        browser.anchorClicked.connect(
            lambda url: QDesktopServices.openUrl(QUrl.fromUserInput(url.toString()))
        )
        v.addWidget(browser)

        btns = QDialogButtonBox()
        copy_btn = btns.addButton("Copy (plain text)", QDialogButtonBox.ActionRole)
        save_btn = btns.addButton("Save…", QDialogButtonBox.ActionRole)
        close_btn = btns.addButton(QDialogButtonBox.Close)
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(browser.toPlainText()))
        def do_save():
            path, _ = QFileDialog.getSaveFileName(self, "Save Itinerary", "itinerary.html",
                                                  "HTML (*.html);;Text (*.txt)")
            if not path: return
            if path.lower().endswith(".txt"):
                with open(path, "w", encoding="utf-8") as f: f.write(browser.toPlainText())
            else:
                with open(path, "w", encoding="utf-8") as f: f.write(html_content)
        save_btn.clicked.connect(do_save)
        close_btn.clicked.connect(dlg.accept)
        v.addWidget(btns)
        dlg.exec_()

    # ---------- worker lifecycle ----------
    def _register_worker(self, worker, dlg):
        self._workers.append(worker); self._progress_dlg = dlg
        dlg.canceled.connect(lambda: self._cancel_worker(worker))
        self.optimize_button.setEnabled(False); self.plan_button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.WaitCursor)

    def _finish_worker(self, worker):
        try:
            if self._progress_dlg: self._progress_dlg.close(); self._progress_dlg = None
            if worker in self._workers: self._workers.remove(worker)
            worker.wait(3000); worker.deleteLater()
        except Exception:
            pass
        finally:
            self.optimize_button.setEnabled(True); self.plan_button.setEnabled(True)
            QApplication.restoreOverrideCursor()

    def _cancel_worker(self, worker):
        try:
            if worker.isRunning():
                worker.requestInterruption(); worker.terminate(); worker.wait(2000)
        except Exception:
            pass
        finally:
            self._finish_worker(worker)

    # ----- actions -----
    def optimize_route(self):
        try:
            start, dests, mode, rtn, implied, days, maxh, avoid, dep_map, car = self._collect()
        except Exception as e:
            QMessageBox.warning(self, "Error", str(e)); return
        if not dests:
            QMessageBox.warning(self, "Error", "Add at least one destination."); return

        dlg = QProgressDialog("Optimizing route…", "Cancel", 0, 100, self)
        dlg.setWindowModality(Qt.WindowModal); dlg.setMinimumDuration(0); dlg.setValue(0)

        worker = OptimizeWorker(start, dests, mode, rtn, implied, avoid)
        worker.progress.connect(dlg.setValue)

        def ok(res, w=worker):
            self._finish_worker(w)
            segments = res["segments"]
            dep_map_tokens = {f"place_id:{pid}": dt for pid, dt in dep_map.items()}
            self._recompute_timed_durations(segments, dep_map_tokens, avoid)
            conflicts = self._validate_departure_conflicts(segments, dep_map_tokens)
            header = (f"Mode: Car | Days: {days} | Max {maxh:.1f}h/day | Round trip: {'Yes' if res.get('roundtrip') else 'No'}\n"
                      f"Optimized Order: {', '.join(res['ordered_stops'])}")
            html = self._render_html(header, segments, days, maxh, car, timing_conflicts=conflicts if conflicts else None)
            self.show_html_dialog("Optimized Trip Plan", html)

        def fail(err, w=worker):
            self._finish_worker(w)
            QMessageBox.critical(self, "Optimization Failed", f"Reason: {err}")

        worker.finished_ok.connect(ok); worker.failed.connect(fail)
        worker.start()
        self._register_worker(worker, dlg)

    def generate_current_order(self):
        try:
            start, dests, mode, rtn, implied, days, maxh, avoid, dep_map, car = self._collect()
        except Exception as e:
            QMessageBox.warning(self, "Error", str(e)); return

        start_tok = f"place_id:{start['place_id']}"
        core = [p for p in dests if p["place_id"] != start["place_id"]]
        tokens = [start_tok] + [f"place_id:{p['place_id']}" for p in core]
        if rtn or implied:
            tokens.append(start_tok)

        name_map = {tokens[0]: start["name"]}
        for i, p in enumerate(core, start=1):
            name_map[tokens[i]] = p["name"]

        segments = []
        for i in range(len(tokens)-1):
            A, B = tokens[i], tokens[i+1]
            km, minutes, poly, data, o_lat, o_lng, d_lat, d_lng = directions_leg(A, B, mode="driving", avoid=avoid, depart_dt=None)
            maps_url = _maps_url_for_leg(A, B, o_lat, o_lng, d_lat, d_lng, avoid=avoid)
            segments.append({"type":"travel","a_token":A,"b_token":B,
                             "a_label":name_map.get(A,""),"b_label":name_map.get(B,""),
                             "km":km,"min":minutes,"poly":poly,
                             "o_lat":o_lat,"o_lng":o_lng,"d_lat":d_lat,"d_lng":d_lng,
                             "maps_url":maps_url})

        dep_map_tokens = {f"place_id:{pid}": dt for pid, dt in dep_map.items()}
        self._recompute_timed_durations(segments, dep_map_tokens, avoid)
        conflicts = self._validate_departure_conflicts(segments, dep_map_tokens)

        header = (f"Mode: Car | Days: {days} | Round trip: {'Yes' if (rtn or implied) else 'No'}")
        html = self._render_html(header, segments, days, maxh, car, timing_conflicts=conflicts if conflicts else None)
        self.show_html_dialog("Your Trip Plan (Current Order)", html)

    def export_csv(self):
        QMessageBox.information(self, "Export CSV", "CSV export unchanged. (Use Save… → HTML if you want clickable links.)")

# ---------------- main ----------------
if __name__ == "__main__":
    app = QApplication(sys.argv)
    w = TripPlanner(); w.show()
    sys.exit(app.exec_())
