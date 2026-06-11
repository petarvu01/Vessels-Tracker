"""
VesselWatch — live AIS vessel tracker built on aisstream.io
===========================================================
- Background websocket collector records every position report into SQLite
- Interactive dark map (pydeck) with vessel markers + full route trails
- Search any vessel by name, inspect its route: start / middle / latest,
  with a timestamped log of every recorded change
- One-click CSV export (all data, or the selected vessel only)

Run:  streamlit run app.py
"""

import asyncio
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone

import pandas as pd
import pydeck as pdk
import streamlit as st

DB_PATH = "vessels.db"
AIS_URL = "wss://stream.aisstream.io/v0/stream"

# Minimum seconds between stored positions per vessel (keeps DB sane)
WRITE_INTERVAL_S = 30

REGIONS = {
    "🌍 Global": [[-90, -180], [90, 180]],
    "North Atlantic": [[20, -80], [60, 0]],
    "US East Coast": [[24, -82], [45, -65]],
    "US West Coast": [[30, -130], [50, -115]],
    "Gulf of Mexico": [[18, -98], [31, -80]],
    "Great Lakes": [[41, -93], [49, -76]],
    "Mediterranean": [[30, -6], [46, 37]],
    "North Sea / Baltic": [[50, -5], [62, 31]],
    "East Asia": [[15, 105], [45, 145]],
    "Singapore Strait": [[0, 102], [3, 106]],
}

SHIP_TYPES = {
    range(60, 70): "Passenger",
    range(70, 80): "Cargo",
    range(80, 90): "Tanker",
    range(30, 31): "Fishing",
    range(31, 33): "Towing",
    range(36, 38): "Sailing/Pleasure",
    range(50, 56): "Special craft",
}


def ship_type_label(code):
    if code is None:
        return "Unknown"
    for rng, label in SHIP_TYPES.items():
        if code in rng:
            return label
    return f"Other ({code})"


# ----------------------------------------------------------------------------
# Trip reconstruction — fill gaps so a broken capture still gives a trace
# ----------------------------------------------------------------------------
import math

# A gap bigger than this (minutes) between two captures is treated as
# "missing data" and gets an interpolated great-circle fill.
GAP_THRESHOLD_MIN = 10
# Vessels rarely exceed this; segments implying more are flagged as suspect
# (e.g. AIS spoofing, MMSI reuse, or a teleport from a bad fix).
MAX_PLAUSIBLE_KN = 50


def haversine_nm(lat1, lon1, lat2, lon2):
    """Great-circle distance in nautical miles."""
    r = 3440.065  # Earth radius in nautical miles
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = (math.sin(dphi / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2)
    return 2 * r * math.asin(min(1, math.sqrt(a)))


def slerp_point(lat1, lon1, lat2, lon2, f):
    """Point a fraction f (0..1) along the great circle between two coords."""
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    d = 2 * math.asin(math.sqrt(
        math.sin((p2 - p1) / 2) ** 2
        + math.cos(p1) * math.cos(p2) * math.sin((l2 - l1) / 2) ** 2))
    if d == 0:
        return lat1, lon1
    a = math.sin((1 - f) * d) / math.sin(d)
    b = math.sin(f * d) / math.sin(d)
    x = a * math.cos(p1) * math.cos(l1) + b * math.cos(p2) * math.cos(l2)
    y = a * math.cos(p1) * math.sin(l1) + b * math.cos(p2) * math.sin(l2)
    z = a * math.sin(p1) + b * math.sin(p2)
    return (math.degrees(math.atan2(z, math.sqrt(x * x + y * y))),
            math.degrees(math.atan2(y, x)))


def reconstruct_trip(route: pd.DataFrame):
    """
    Take a vessel's captured points (ts, lat, lon, sog, ...) and rebuild a
    continuous trip. Where consecutive captures are far apart in time, insert
    interpolated great-circle points so the trace never breaks.

    Returns (trace_df, stats) where trace_df has an `estimated` flag
    (False = real capture, True = filled gap) and stats summarises the trip.
    """
    if route.empty:
        return pd.DataFrame(), {}

    route = route.reset_index(drop=True).copy()
    route["t"] = pd.to_datetime(route["ts"], utc=True, errors="coerce")

    rows = []
    total_nm = est_nm = 0.0
    gaps = []  # list of dicts describing each missing-data stretch

    for i in range(len(route)):
        cur = route.iloc[i]
        if i == 0:
            rows.append({"lat": cur["lat"], "lon": cur["lon"], "ts": cur["ts"],
                         "sog": cur.get("sog"), "estimated": False})
            continue

        prev = route.iloc[i - 1]
        seg_nm = haversine_nm(prev["lat"], prev["lon"], cur["lat"], cur["lon"])
        total_nm += seg_nm

        dt_min = ((cur["t"] - prev["t"]).total_seconds() / 60
                  if pd.notna(cur["t"]) and pd.notna(prev["t"]) else 0)
        implied_kn = (seg_nm / (dt_min / 60)) if dt_min > 0 else 0

        if dt_min > GAP_THRESHOLD_MIN:
            # Missing data → fill the gap with great-circle points
            n_fill = min(40, max(2, int(dt_min // 5)))
            for k in range(1, n_fill):
                f = k / n_fill
                la, lo = slerp_point(prev["lat"], prev["lon"],
                                     cur["lat"], cur["lon"], f)
                gap_ts = (prev["t"] + (cur["t"] - prev["t"]) * f
                          if pd.notna(prev["t"]) else None)
                rows.append({
                    "lat": la, "lon": lo,
                    "ts": gap_ts.strftime("%Y-%m-%d %H:%M:%S") if gap_ts is not None else "",
                    "sog": None, "estimated": True})
            est_nm += seg_nm
            gaps.append({
                "from": prev["ts"], "to": cur["ts"],
                "gap_min": round(dt_min, 1), "distance_nm": round(seg_nm, 1),
                "implied_kn": round(implied_kn, 1),
                "suspect": implied_kn > MAX_PLAUSIBLE_KN})

        rows.append({"lat": cur["lat"], "lon": cur["lon"], "ts": cur["ts"],
                     "sog": cur.get("sog"), "estimated": False})

    trace = pd.DataFrame(rows)

    t0, t1 = route["t"].iloc[0], route["t"].iloc[-1]
    dur_h = ((t1 - t0).total_seconds() / 3600
             if pd.notna(t0) and pd.notna(t1) else 0)

    stats = {
        "captures": len(route),
        "filled_points": int(trace["estimated"].sum()),
        "total_nm": round(total_nm, 1),
        "estimated_nm": round(est_nm, 1),
        "real_nm": round(total_nm - est_nm, 1),
        "duration_h": round(dur_h, 1),
        "avg_kn": round(total_nm / dur_h, 1) if dur_h > 0 else 0,
        "max_kn": round(float(route["sog"].max())
                        if "sog" in route and route["sog"].notna().any() else 0, 1),
        "gaps": gaps,
        "n_gaps": len(gaps),
        "coverage": (round(100 * (total_nm - est_nm) / total_nm)
                     if total_nm > 0 else 100),
    }
    return trace, stats


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
def init_db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS positions (
               mmsi INTEGER, ship_name TEXT,
               lat REAL, lon REAL, sog REAL, cog REAL,
               ts TEXT
           )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_pos_mmsi ON positions(mmsi, ts)")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS static (
               mmsi INTEGER PRIMARY KEY, ship_name TEXT,
               destination TEXT, eta TEXT, ship_type INTEGER,
               updated TEXT
           )"""
    )
    conn.commit()
    conn.close()


def q(sql, params=()):
    conn = sqlite3.connect(DB_PATH)
    try:
        return pd.read_sql_query(sql, conn, params=params)
    finally:
        conn.close()


def vessels_missing_static():
    """Return MMSI list of vessels without port/destination data yet."""
    missing = q("""SELECT DISTINCT p.mmsi FROM positions p
                   LEFT JOIN static s ON s.mmsi = p.mmsi
                   WHERE s.mmsi IS NULL LIMIT 50""")
    return missing["mmsi"].tolist() if not missing.empty else []


# ----------------------------------------------------------------------------
# Background AIS collector (websocket -> SQLite)
# ----------------------------------------------------------------------------
@st.cache_resource
def collector_state():
    return {"thread": None, "run": False, "status": "stopped",
            "msgs": 0, "started": None, "error": ""}


def collector_loop(api_key: str, bbox, state: dict):
    import websockets  # imported here so the app still loads without it

    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    last_write: dict[int, float] = {}

    def handle(msg: dict):
        mtype = msg.get("MessageType")
        meta = msg.get("MetaData", {})
        mmsi = meta.get("MMSI")
        name = (meta.get("ShipName") or "").strip()
        ts = meta.get("time_utc", datetime.now(timezone.utc).isoformat())[:19]
        state["msgs"] += 1

        if mtype == "PositionReport":
            now = time.monotonic()
            if now - last_write.get(mmsi, 0) < WRITE_INTERVAL_S:
                return
            last_write[mmsi] = now
            body = msg["Message"]["PositionReport"]
            conn.execute(
                "INSERT INTO positions VALUES (?,?,?,?,?,?,?)",
                (mmsi, name, body.get("Latitude"), body.get("Longitude"),
                 body.get("Sog"), body.get("Cog"), ts),
            )
            conn.commit()

        elif mtype == "ShipStaticData":
            body = msg["Message"]["ShipStaticData"]
            eta = body.get("Eta") or {}
            eta_str = f"{eta.get('Month', 0):02d}-{eta.get('Day', 0):02d} {eta.get('Hour', 0):02d}:{eta.get('Minute', 0):02d}"
            conn.execute(
                """INSERT INTO static VALUES (?,?,?,?,?,?)
                   ON CONFLICT(mmsi) DO UPDATE SET
                     ship_name=excluded.ship_name,
                     destination=excluded.destination,
                     eta=excluded.eta,
                     ship_type=excluded.ship_type,
                     updated=excluded.updated""",
                (mmsi, name, (body.get("Destination") or "").strip(),
                 eta_str, body.get("Type"), ts),
            )
            conn.commit()

    async def main():
        sub = json.dumps({
            "APIKey": api_key,
            "BoundingBoxes": [bbox],
            "FilterMessageTypes": ["PositionReport", "ShipStaticData"],
        })
        while state["run"]:
            try:
                async with websockets.connect(AIS_URL, ping_interval=20) as ws:
                    await ws.send(sub)
                    state["status"] = "connected"
                    state["error"] = ""
                    async for raw in ws:
                        if not state["run"]:
                            return
                        try:
                            handle(json.loads(raw))
                        except Exception:
                            pass
            except Exception as e:  # auth error, network drop, etc.
                state["status"] = "reconnecting"
                state["error"] = str(e)[:200]
                await asyncio.sleep(5)

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(main())
    finally:
        conn.close()
        state["status"] = "stopped"


def start_collector(api_key, bbox):
    state = collector_state()
    if state["run"]:
        return
    state.update(run=True, status="connecting…", msgs=0,
                 started=datetime.now(timezone.utc), error="")
    t = threading.Thread(target=collector_loop, args=(api_key, bbox, state),
                         daemon=True)
    state["thread"] = t
    t.start()


def stop_collector():
    state = collector_state()
    state["run"] = False
    state["status"] = "stopping…"


# ----------------------------------------------------------------------------
# UI
# ----------------------------------------------------------------------------
st.set_page_config(page_title="VesselWatch", page_icon="🛰️", layout="wide")
init_db()

st.markdown("""
<style>
.block-container {padding-top: 1.2rem;}
h1 {letter-spacing: .04em;}
div[data-testid="stMetric"] {
    background: #101A2B; border: 1px solid #1E2A40;
    border-radius: 10px; padding: 12px 16px;
}
div[data-testid="stMetric"] label {color: #7C93B5 !important;}
.route-step {
    background:#101A2B;border:1px solid #1E2A40;border-radius:10px;
    padding:10px 14px;margin-bottom:6px;
}
.route-step b {color:#22D3EE;}
.route-step span {color:#7C93B5;font-size:0.85em;}
</style>
""", unsafe_allow_html=True)

st.markdown("# 🛰️ VesselWatch")
st.caption("Live AIS vessel tracking · powered by aisstream.io · routes and timestamps recorded while the collector runs")

# ---------------- Sidebar: connection ----------------
with st.sidebar:
    st.header("⚓ Data collector")
    api_key = st.text_input("AISStream API key", type="password",
                            help="Free key from aisstream.io")
    region = st.selectbox("Region to stream", list(REGIONS.keys()), index=0,
                          help="Smaller regions = less data volume, faster app")
    state = collector_state()

    c1, c2 = st.columns(2)
    if c1.button("▶ Start", use_container_width=True, type="primary",
                 disabled=state["run"] or not api_key):
        start_collector(api_key, REGIONS[region])
        st.rerun()
    if c2.button("⏹ Stop", use_container_width=True, disabled=not state["run"]):
        stop_collector()
        st.rerun()

    badge = {"connected": "🟢", "reconnecting": "🟡"}.get(state["status"], "⚪")
    st.write(f"{badge} **Status:** {state['status']}  ·  {state['msgs']:,} messages")
    if state["error"]:
        st.warning(state["error"])
    if not api_key:
        st.info("Paste your free API key to begin. Routes only build while the collector is running.")

    st.divider()
    auto = st.toggle("Auto-refresh map (10 s)", value=True)
    trail_n = st.slider("Vessels with route trails on map", 5, 100, 25,
                        help="Trails are drawn for the most-recently-seen vessels (and always for a searched vessel).")
    fill_gaps = st.toggle("Fill missing data (estimate trip)", value=True,
                          help="When captures are far apart, draw an estimated "
                               "great-circle path so the route trace stays continuous.")

    st.divider()
    st.header("💾 Backup & restore")
    st.caption("Save your collected data to a file, or load a previous backup. "
               "Useful if the app restarts or you want to keep a snapshot.")
    try:
        with open(DB_PATH, "rb") as f:
            st.download_button("⬇️ Save data snapshot (.db)", f.read(),
                               file_name=f"vesselwatch_{datetime.now():%Y%m%d_%H%M}.db",
                               use_container_width=True)
    except FileNotFoundError:
        st.caption("No data yet — start collecting first.")

    restore = st.file_uploader("⬆️ Restore from a snapshot", type=["db"],
                               help="Replaces current data with the uploaded backup.")
    if restore is not None:
        if st.button("Confirm restore (overwrites current)", type="primary",
                     use_container_width=True):
            stop_collector()
            with open(DB_PATH, "wb") as f:
                f.write(restore.getbuffer())
            st.success("Snapshot restored. Reloading…")
            st.rerun()


# ---------------- Main: search + map + details ----------------
@st.fragment(run_every="10s" if (auto and collector_state()["run"]) else None)
def dashboard():
    latest = q("""
        SELECT p.mmsi, p.ship_name, p.lat, p.lon, p.sog, p.cog, p.ts,
               COALESCE(s.destination, '') AS destination,
               COALESCE(s.eta, '') AS eta,
               s.ship_type
        FROM positions p
        JOIN (SELECT mmsi, MAX(ts) ts FROM positions GROUP BY mmsi) m
          ON p.mmsi = m.mmsi AND p.ts = m.ts
        LEFT JOIN static s ON s.mmsi = p.mmsi
    """)
    total_pos = q("SELECT COUNT(*) n FROM positions")["n"].iloc[0]

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Vessels tracked", f"{len(latest):,}")
    m2.metric("Positions recorded", f"{int(total_pos):,}")
    with_port = latest['destination'].fillna('').str.len().gt(0).sum()
    m3.metric("With destination (port)", f"{with_port:,}")
    started = collector_state()["started"]
    m4.metric("Collecting since", started.strftime("%H:%M UTC") if started else "—")

    # Show help text if many vessels are still missing port data
    missing_port_count = len(latest) - with_port
    if missing_port_count > 0 and len(latest) > 0:
        pct = 100 * with_port / len(latest)
        st.info(
            f"**Ports loading:** {pct:.0f}% of tracked vessels have destination data. "
            f"AIS static messages arrive slowly (~1/hr per ship). Keep collecting to fill in the rest. "
            f"({missing_port_count} still waiting for their first static message)"
        )

    # ---- Search box ----
    sc1, sc2 = st.columns([2, 1])
    query = sc1.text_input("🔍 Search vessel by name",
                           placeholder="e.g. MAERSK, EVER, QUEEN …")
    selected = None
    if query:
        matches = latest[latest["ship_name"].str.contains(query, case=False, na=False)]
        if matches.empty:
            sc2.warning("No match yet — keep collecting.")
        else:
            pick = sc2.selectbox("Matches", matches["ship_name"] + "  ·  " + matches["mmsi"].astype(str),
                                 label_visibility="visible")
            selected = int(pick.split("·")[-1].strip())

    # ---- Map layers ----
    layers, view = [], pdk.ViewState(latitude=25, longitude=-12, zoom=2.2)
    if not latest.empty:
        pts = latest.fillna({"ship_name": "?", "destination": "—", "sog": 0}).copy()
        pts["color"] = pts["mmsi"].apply(
            lambda m: [255, 176, 32] if m == selected else [34, 211, 238])
        pts["radius"] = pts["mmsi"].apply(lambda m: 9000 if m == selected else 4000)
        layers.append(pdk.Layer(
            "ScatterplotLayer", pts,
            get_position=["lon", "lat"], get_fill_color="color",
            get_radius="radius", radius_min_pixels=3, radius_max_pixels=14,
            pickable=True, opacity=0.85,
        ))

        # Route trails: searched vessel + most recently seen vessels
        trail_ids = list(latest.sort_values("ts", ascending=False)["mmsi"].head(trail_n))
        if selected and selected not in trail_ids:
            trail_ids.append(selected)
        hist = q(f"""SELECT mmsi, lat, lon, ts FROM positions
                     WHERE mmsi IN ({",".join("?"*len(trail_ids))})
                     ORDER BY mmsi, ts""", trail_ids)
        paths = []
        for mmsi, g in hist.groupby("mmsi"):
            if len(g) < 2:
                continue
            paths.append({
                "path": g[["lon", "lat"]].values.tolist(),
                "color": [255, 176, 32] if mmsi == selected else [34, 211, 238, 90],
                "width": 4 if mmsi == selected else 1.5,
            })
        if paths:
            layers.append(pdk.Layer(
                "PathLayer", paths, get_path="path", get_color="color",
                get_width="width", width_units="pixels",
            ))

        # Reconstructed trip overlay for the selected vessel:
        # real segments solid amber, estimated (gap-filled) segments dashed grey
        sel_trace = pd.DataFrame()
        sel_stats = {}
        if selected and fill_gaps:
            sel_route = q("SELECT ts, lat, lon, sog, cog FROM positions "
                          "WHERE mmsi=? ORDER BY ts", (selected,))
            sel_trace, sel_stats = reconstruct_trip(sel_route)
            if not sel_trace.empty:
                real_path, est_path = [], []
                for i in range(1, len(sel_trace)):
                    a, b = sel_trace.iloc[i - 1], sel_trace.iloc[i]
                    seg = [[a["lon"], a["lat"]], [b["lon"], b["lat"]]]
                    if b["estimated"] or a["estimated"]:
                        est_path.append({"path": seg})
                    else:
                        real_path.append({"path": seg})
                if est_path:
                    layers.append(pdk.Layer(
                        "PathLayer", est_path, get_path="path",
                        get_color=[150, 160, 180, 160], get_width=2.5,
                        width_units="pixels", get_dash_array=[6, 4],
                        dash_justified=True, extensions=[]))
                # estimated points as small hollow markers
                est_pts = sel_trace[sel_trace["estimated"]]
                if not est_pts.empty:
                    layers.append(pdk.Layer(
                        "ScatterplotLayer", est_pts,
                        get_position=["lon", "lat"],
                        get_fill_color=[150, 160, 180, 120],
                        get_radius=1500, radius_min_pixels=1.5,
                        radius_max_pixels=4))

        if selected:
            v = latest[latest["mmsi"] == selected].iloc[0]
            view = pdk.ViewState(latitude=v["lat"], longitude=v["lon"], zoom=6)

    st.pydeck_chart(pdk.Deck(
        layers=layers, initial_view_state=view,
        map_provider="carto", map_style="dark",
        tooltip={"html": "<b>{ship_name}</b><br/>MMSI {mmsi}<br/>"
                         "→ {destination}<br/>{sog} kn · {ts} UTC",
                 "style": {"backgroundColor": "#0B1220", "color": "#E2ECF7"}},
    ), height=520)

    # ---- Route detail for the selected vessel ----
    if selected:
        info = latest[latest["mmsi"] == selected].iloc[0]
        route = q("SELECT ts, lat, lon, sog, cog FROM positions WHERE mmsi=? ORDER BY ts",
                  (selected,))
        st.subheader(f"⛴️ {info['ship_name'] or 'Unnamed'} — MMSI {selected}")

        d1, d2, d3, d4 = st.columns(4)
        dest_label = info["destination"] if info["destination"] else "⏳ Still loading…"
        d1.metric("Destination (port)", dest_label)
        d2.metric("ETA (MM-DD HH:MM)", info["eta"] or "—")
        d3.metric("Type", ship_type_label(info["ship_type"]))
        d4.metric("Speed", f"{info['sog'] or 0:.1f} kn")

        if len(route) >= 1:
            start, mid, end = route.iloc[0], route.iloc[len(route)//2], route.iloc[-1]
            r1, r2, r3 = st.columns(3)
            for col, label, row in [(r1, "🟢 Start (first seen)", start),
                                    (r2, "🟡 Middle of route", mid),
                                    (r3, "🔴 Latest position", end)]:
                col.markdown(
                    f"<div class='route-step'><b>{label}</b><br/>"
                    f"{row['lat']:.4f}, {row['lon']:.4f}<br/>"
                    f"<span>{row['ts']} UTC</span></div>",
                    unsafe_allow_html=True)

            with st.expander(f"📋 Full route log — every recorded change with date & time ({len(route)} points)"):
                st.dataframe(route.rename(columns={
                    "ts": "Date / time (UTC)", "lat": "Latitude", "lon": "Longitude",
                    "sog": "Speed (kn)", "cog": "Course (°)"}),
                    use_container_width=True, hide_index=True)

        # ---- Trip reconstruction (gap-filling) ----
        trace, stats = reconstruct_trip(route)
        if stats:
            st.markdown("#### 🧭 Trip reconstruction")
            if stats["n_gaps"] == 0:
                st.success("No data gaps — this route is built entirely from real captures.")
            else:
                st.warning(
                    f"Found **{stats['n_gaps']} gap(s)** in the captures. "
                    f"Filled with **{stats['filled_points']} estimated points** "
                    f"(grey dashed line on the map) so the trace stays continuous.")

            g1, g2, g3, g4 = st.columns(4)
            g1.metric("Total distance", f"{stats['total_nm']:,} nm",
                      help="Sum of great-circle hops along the whole trip.")
            g2.metric("Real vs estimated",
                      f"{stats['coverage']:.0f}% real",
                      delta=f"{stats['estimated_nm']:,} nm filled",
                      delta_color="off")
            g3.metric("Duration", f"{stats['duration_h']:,} h")
            g4.metric("Avg / max speed",
                      f"{stats['avg_kn']} / {stats['max_kn']} kn")

            if stats["gaps"]:
                with st.expander(f"⚠️ Missing-data gaps ({stats['n_gaps']})"):
                    gdf = pd.DataFrame(stats["gaps"]).rename(columns={
                        "from": "Last seen (UTC)", "to": "Next seen (UTC)",
                        "gap_min": "Gap (min)", "distance_nm": "Distance (nm)",
                        "implied_kn": "Implied speed (kn)",
                        "suspect": "⚠ Suspect"})
                    st.dataframe(gdf, use_container_width=True, hide_index=True)
                    if gdf["⚠ Suspect"].any():
                        st.caption("⚠ Suspect = implied speed is unrealistically "
                                   "high (>50 kn), so the estimated path between "
                                   "those points may not reflect the true route.")

        c_exp1, c_exp2 = st.columns(2)
        c_exp1.download_button(
            "⬇️ Export captured route (CSV)",
            route.assign(mmsi=selected, ship_name=info["ship_name"]).to_csv(index=False),
            file_name=f"route_{info['ship_name'] or selected}_{datetime.now():%Y%m%d_%H%M}.csv",
            mime="text/csv", type="primary", use_container_width=True)
        if not trace.empty:
            c_exp2.download_button(
                "⬇️ Export reconstructed trip (CSV, with estimated points)",
                trace.assign(mmsi=selected, ship_name=info["ship_name"]).to_csv(index=False),
                file_name=f"trip_filled_{info['ship_name'] or selected}_{datetime.now():%Y%m%d_%H%M}.csv",
                mime="text/csv", use_container_width=True,
                help="Real captures + interpolated gap-fill points, flagged in the 'estimated' column.")

    # ---- Fleet table + global export ----
    st.subheader("📡 All tracked vessels")
    if latest.empty:
        st.info("No data yet. Start the collector in the sidebar and vessels will appear within seconds.")
    else:
        table = latest[["ship_name", "mmsi", "destination", "eta", "sog", "lat", "lon", "ts"]] \
            .rename(columns={"ship_name": "Vessel", "mmsi": "MMSI",
                             "destination": "Destination (port)", "eta": "ETA",
                             "sog": "Speed (kn)", "lat": "Lat", "lon": "Lon",
                             "ts": "Last update (UTC)"}) \
            .sort_values("Last update (UTC)", ascending=False)
        st.dataframe(table, use_container_width=True, hide_index=True, height=320)

        full = q("""SELECT p.mmsi, p.ship_name, p.lat, p.lon, p.sog, p.cog,
                           p.ts AS timestamp_utc, s.destination, s.eta
                    FROM positions p LEFT JOIN static s ON s.mmsi = p.mmsi
                    ORDER BY p.mmsi, p.ts""")
        st.download_button(
            "⬇️ Export ALL position history (CSV)",
            full.to_csv(index=False),
            file_name=f"vesselwatch_export_{datetime.now():%Y%m%d_%H%M}.csv",
            mime="text/csv")


dashboard()
if not auto and st.button("🔄 Refresh now"):
    st.rerun()