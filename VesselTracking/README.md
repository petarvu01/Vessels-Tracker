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

## Things worth knowing

- **AISStream is live-only.** There is no historical data on the free tier, so
  routes exist from the moment you start collecting. Leave the app running to
  build longer routes. Data persists in `vessels.db` between sessions.
- **"Port" = the AIS Destination field**, free text typed by the ship's crew
  (e.g. `USNYC`, `ROTTERDAM`). Some vessels don't broadcast it, and it only
  arrives via occasional `ShipStaticData` messages, so it can take a few
  minutes to fill in.
- Positions are throttled to one stored point per vessel per 30 s
  (`WRITE_INTERVAL_S` in `app.py`) to keep the database small.
- The map auto-refreshes every 10 s while collecting (toggle in sidebar).
- To reset everything, stop the app and delete `vessels.db`.

## Note on Streamlit Community Cloud

This works best run locally (the collector is a long-lived background
thread). It can run on Community Cloud, but apps there sleep when idle, which
stops collection — fine for demos, not for 24/7 tracking.
