# 🚴 Bike Live Stream + GPS Tracker

A mobile-friendly Streamlit app with two tabs:

- **📡 Stream (Bike Phone)** — broadcasts the phone's rear camera over WebRTC
  and continuously reports live GPS coordinates.
- **👀 Watch (Viewer)** — shows the latest broadcast frame and plots the live
  GPS position on an interactive Folium map.

## Run it

```bash
pip install -r requirements.txt
streamlit run app.py
```

Then open the app's URL on **two devices**:
1. The bike phone → **Stream** tab → tap **START** → allow camera + location.
2. Any viewing device → **Watch** tab.

## Critical requirements

- **HTTPS is mandatory.** Mobile browsers block `getUserMedia` (camera) and
  `navigator.geolocation` on plain HTTP for anything except `localhost`.
  Deploy behind HTTPS (Streamlit Community Cloud, a reverse proxy with a
  valid TLS cert, `ngrok`, etc.) — testing on your LAN over `http://` will
  fail silently on the permission prompts.
- **Single process.** The two tabs share state through an in-memory
  `st.cache_resource` singleton, so both devices must be talking to the
  *same* running Streamlit process. This works out of the box with
  `streamlit run`, one Docker container, or one Streamlit Community Cloud
  app. It will **not** share state across multiple worker processes or
  autoscaled replicas — see "Scaling notes" below.
- **Keep the Stream tab foregrounded** on the bike phone. Mobile browsers
  throttle/pause background tabs, which pauses the camera feed and the GPS
  polling.
- **Disable screen auto-lock** on the bike phone so the browser tab stays
  active during the ride.

## How the live hand-off works

Streamlit has no built-in mechanism for one browser session to push a video
stream or GPS fix into another session's UI. This app bridges the two tabs
with a small thread-safe object (`BroadcastState`) cached once per server
process:

- The Stream tab's WebRTC `video_frame_callback` writes each incoming camera
  frame into `BroadcastState`.
- The Stream tab also polls `streamlit-js-eval`'s `get_geolocation()` every
  3 seconds (via `streamlit-autorefresh`) and writes the fix into the same
  shared object, along with a rolling trail of recent points.
- The Watch tab polls that shared object roughly once a second (also via
  `streamlit-autorefresh`) and re-renders the latest frame (`st.image`) and
  the Folium map.

This is a **polling relay**, not a true peer-to-peer WebRTC video stream
between the two viewers — it's the simplest approach that works reliably
inside plain Streamlit and is usually indistinguishable in practice at
~1 fps map refresh / near-real-time video refresh.

## Scaling / production notes

If you need this to work across multiple viewers, multiple server
processes, or a horizontally-scaled deployment, consider:

- **Frame store:** replace `BroadcastState` with a Redis (or similar)
  backed store so any process can read the latest frame/GPS fix.
- **Real video relay:** for a true low-latency multi-viewer broadcast,
  route the WebRTC track through a proper SFU/media server (e.g. an
  `aiortc`-based relay, LiveKit, mediasoup) instead of re-encoding to JPEG
  frames through Streamlit reruns.
- **TURN server:** cellular networks and strict NATs often block plain
  STUN-only WebRTC. Add a TURN server (e.g. Twilio's or a self-hosted
  `coturn`) to `RTC_CONFIGURATION` in `app.py` for reliable connections on
  the road.
- **GPS cadence:** 3-second polling is a reasonable battery/accuracy
  trade-off; tune `interval` in the `st_autorefresh` calls if you need
  tighter tracking or better battery life.
