# 🛰️ VesselWatch — live AIS vessel tracker (aisstream.io)

A MarineTraffic-style interactive map built in Python/Streamlit. A background
websocket collector records every AIS position report into a local SQLite
database (`vessels.db`), so you get full routes with a timestamp for every
recorded change — start, middle, latest, and the complete log.

## Setup (Windows / PowerShell)

```powershell
cd vessel-tracker
pip install -r requirements.txt
streamlit run app.py
```

Get a free API key at https://aisstream.io (sign in with GitHub → API Keys).

## Using the app

1. Paste your API key in the sidebar, pick a region, click **▶ Start**.
   - Tip: start with a region like *North Atlantic* or *Mediterranean*.
     🌍 Global works but is a firehose of data.
2. Vessels appear on the dark map within seconds (cyan dots). Trails draw
   automatically as positions accumulate.
3. **Search box**: type part of a vessel name (e.g. `MAERSK`) → pick a match →
   the map zooms in, the vessel turns amber, and you get:
   - Destination **port** + ETA (from the ship's broadcast `Destination` field)
   - 🟢 Start / 🟡 Middle / 🔴 Latest route cards, each with date & time
   - The full route log — every recorded position change, timestamped
4. **Export CSV**: one button for the selected vessel's route, one for the
   entire position history.

## Trip reconstruction (gap-filling)

AIS data is gappy — vessels drop off coverage, the app restarts, or you miss
captures. When **"Fill missing data"** is on (sidebar, default), the app rebuilds
a continuous trip for the selected vessel:

- Between two captures more than 10 minutes apart, it draws an estimated
  **great-circle path** (the real shortest route over the globe), shown as a
  **grey dashed line** vs the solid amber real track.
- A **Trip reconstruction** panel shows total distance (nm), how much is real
  vs estimated, duration, and average/max speed.
- A **gaps table** lists every missing-data stretch with its duration, distance,
  and implied speed. If the implied speed is impossible (>50 kn), it's flagged
  **⚠ Suspect** — meaning the straight-line estimate probably isn't the true
  path (could be an MMSI mix-up or a bad GPS fix).
- The **reconstructed trip CSV** includes the estimated points, flagged in an
  `estimated` column, so you can tell real captures from filled ones.

## Backup & restore

Collected data lives in `vessels.db`. The sidebar lets you:

- **Save a snapshot** — download the whole database as a `.db` file.
- **Restore** — upload a previous snapshot to replace current data (handy if the
  app restarts or you want to archive a voyage).

## Things worth knowing

- **AISStream is live-only.** There is no historical data on the free tier, so
  routes exist from the moment you start collecting. Leave the app running to
  build longer routes. Data persists in `vessels.db` between sessions.
  
- **Ports take time to load.** "Destination" comes from AIS `ShipStaticData`
  messages, which arrive roughly **once per hour per vessel** (when the ship
  decides to broadcast static info). The app shows a progress bar: "X% of
  tracked vessels have destination data". This is normal — keep the collector
  running and more ports will fill in automatically.
  - Some vessels may never broadcast a destination (it's optional).
  - Destination is free text typed by the ship's crew (e.g. `USNYC`, `ROTTERDAM`),
    not standardized.
  - It appears as "⏳ Still loading…" in the detail card until it arrives.
  
- Positions are throttled to one stored point per vessel per 30 s
  (`WRITE_INTERVAL_S` in `app.py`) to keep the database small.
- The map auto-refreshes every 10 s while collecting (toggle in sidebar).
- To reset everything, stop the app and delete `vessels.db`.

## Note on Streamlit Community Cloud

This works best run locally (the collector is a long-lived background
thread). It can run on Community Cloud, but apps there sleep when idle, which
stops collection — fine for demos, not for 24/7 tracking.