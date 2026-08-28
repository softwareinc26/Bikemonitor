"""
Bike Live Stream + GPS Tracker
------------------------------
A mobile-friendly Streamlit app with two tabs:

1. Stream Tab (Bike Phone)  -> broadcasts the phone's rear camera via WebRTC
                                and continuously reports live GPS coordinates.
2. Watch Tab (Viewer)       -> shows the latest broadcast frame and plots the
                                live GPS position on an interactive map.

IMPORTANT ARCHITECTURE NOTE
----------------------------
Streamlit does not have a built-in way for one browser session to push a
live video stream directly into another browser session. To make this work
in a single `streamlit run app.py` process, this app keeps a small amount of
shared, in-memory state (the latest camera frame + latest GPS fix) in a
`st.cache_resource` singleton. Every session on the SAME server process can
read/write that singleton, so:

  - The phone open on the "Stream" tab keeps writing the newest frame + GPS
    fix into the shared object.
  - Any device open on the "Watch" tab keeps polling that shared object and
    redrawing the image + map.

This works great for a single Streamlit process (e.g. `streamlit run`, a
single Docker container, a single Streamlit Community Cloud app). It will
NOT work if you deploy behind a load balancer with multiple worker
processes/replicas, since each process has its own memory. See README.md
for notes on scaling this to a real multi-viewer broadcast (TURN server,
Redis-backed frame store, HLS/RTMP relay, etc).
"""

import time
from collections import deque

import av
import folium
import streamlit as st
from streamlit_autorefresh import st_autorefresh
from streamlit_folium import st_folium
from streamlit_js_eval import get_geolocation
from streamlit_webrtc import RTCConfiguration, WebRtcMode, webrtc_streamer

# --------------------------------------------------------------------------
# Page config -- must be the first Streamlit call
# --------------------------------------------------------------------------
st.set_page_config(
    page_title="Bike Live Stream",
    page_icon="🚴",
    layout="centered",
    initial_sidebar_state="collapsed",
)

# --------------------------------------------------------------------------
# Mobile-friendly styling
# --------------------------------------------------------------------------
MOBILE_CSS = """
<style>
    /* Hide default Streamlit chrome to save screen space on a mounted phone */
    #MainMenu, footer, header {visibility: hidden;}
    .block-container {
        padding-top: 0.8rem !important;
        padding-bottom: 1rem !important;
        padding-left: 0.7rem !important;
        padding-right: 0.7rem !important;
        max-width: 720px;
    }

    /* Big, thumb-friendly tabs */
    .stTabs [data-baseweb="tab-list"] {
        gap: 4px;
    }
    .stTabs [data-baseweb="tab"] {
        flex: 1;
        justify-content: center;
        font-size: 1.05rem;
        font-weight: 600;
        padding: 10px 6px;
    }

    /* Full-width video / image */
    video, img {
        border-radius: 12px;
    }

    /* Status pills */
    .status-pill {
        display: inline-block;
        padding: 4px 12px;
        border-radius: 999px;
        font-size: 0.85rem;
        font-weight: 600;
        margin-bottom: 6px;
    }
    .status-live { background:#e6f9ed; color:#0a8f3c; }
    .status-off  { background:#fdecea; color:#c0392b; }

    .gps-box {
        background: #f5f7fa;
        border-radius: 10px;
        padding: 10px 14px;
        font-size: 0.95rem;
        line-height: 1.5rem;
    }

    h1, h2, h3 {
        margin-top: 0.2rem !important;
    }
</style>
"""
st.markdown(MOBILE_CSS, unsafe_allow_html=True)

# --------------------------------------------------------------------------
# Shared in-memory state (single-process broadcast bus)
# --------------------------------------------------------------------------
class BroadcastState:
    """Thread-safe shared state holding the latest frame and GPS fix.

    A single instance is created per server process via st.cache_resource,
    so every Streamlit session (every open browser tab / device hitting
    this server) reads and writes the same object.
    """

    def __init__(self, trail_len: int = 200):
        import threading

        self.lock = threading.Lock()
        self.latest_frame = None          # np.ndarray, BGR
        self.frame_ts = 0.0                # time.time() of last frame
        self.latest_location = None        # dict: lat, lon, accuracy, speed, ts
        self.trail = deque(maxlen=trail_len)  # recent (lat, lon) points

    def push_frame(self, frame):
        with self.lock:
            self.latest_frame = frame
            self.frame_ts = time.time()

    def push_location(self, lat, lon, accuracy=None, speed=None):
        with self.lock:
            self.latest_location = {
                "lat": lat,
                "lon": lon,
                "accuracy": accuracy,
                "speed": speed,
                "ts": time.time(),
            }
            self.trail.append((lat, lon))

    def snapshot(self):
        with self.lock:
            return (
                self.latest_frame,
                self.frame_ts,
                dict(self.latest_location) if self.latest_location else None,
                list(self.trail),
            )


@st.cache_resource
def get_broadcast_state() -> BroadcastState:
    return BroadcastState()


shared = get_broadcast_state()

# WebRTC needs at least a public STUN server to establish peer connections
# across NAT. For flaky cellular networks (typical on a bike) a TURN server
# is strongly recommended in production -- see README.md.
RTC_CONFIGURATION = RTCConfiguration(
    {"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]}
)

FRAME_STALE_AFTER_SEC = 5   # watch tab shows "offline" if no frame this recent
GPS_STALE_AFTER_SEC = 15


def video_frame_callback(frame: av.VideoFrame) -> av.VideoFrame:
    """Runs in a background thread for every incoming camera frame."""
    img = frame.to_ndarray(format="bgr24")
    shared.push_frame(img)
    return frame


# --------------------------------------------------------------------------
# Header
# --------------------------------------------------------------------------
st.markdown("### 🚴 Bike Live Stream")

tab_stream, tab_watch = st.tabs(["📡 Stream (Bike)", "👀 Watch (Viewer)"])

# ==========================================================================
# TAB 1 -- STREAM (mounted on the bike)
# ==========================================================================
with tab_stream:
    st.caption("Mount this device on the bike. Keep this tab open and the "
               "screen on while riding.")

    webrtc_ctx = webrtc_streamer(
        key="bike-broadcast",
        mode=WebRtcMode.SENDONLY,
        rtc_configuration=RTC_CONFIGURATION,
        media_stream_constraints={
            "video": {
                "facingMode": {"ideal": "environment"},  # rear/main camera
                "width": {"ideal": 1280},
                "height": {"ideal": 720},
                "frameRate": {"ideal": 24, "max": 30},
            },
            "audio": False,
        },
        video_frame_callback=video_frame_callback,
        async_processing=True,
    )

    if webrtc_ctx.state.playing:
        st.markdown(
            '<span class="status-pill status-live">● BROADCASTING</span>',
            unsafe_allow_html=True,
        )
    else:
        st.markdown(
            '<span class="status-pill status-off">○ NOT BROADCASTING</span>',
            unsafe_allow_html=True,
        )
        st.info("Tap **START** above and allow camera access to begin "
                "broadcasting the rear camera.")

    st.divider()
    st.markdown("#### 📍 GPS")

    # Re-run this script periodically so we keep asking the browser for a
    # fresh GPS fix even while the rider isn't touching the screen.
    st_autorefresh(interval=3000, key="stream_geo_autorefresh")

    location = get_geolocation(component_key="bike_geo")

    if location and "coords" in location:
        coords = location["coords"]
        lat = coords.get("latitude")
        lon = coords.get("longitude")
        accuracy = coords.get("accuracy")
        speed = coords.get("speed")

        shared.push_location(lat, lon, accuracy=accuracy, speed=speed)

        speed_kmh = f"{speed * 3.6:.1f} km/h" if speed else "—"
        st.markdown(
            f"""
            <div class="gps-box">
            <b>Lat:</b> {lat:.6f} &nbsp; <b>Lon:</b> {lon:.6f}<br/>
            <b>Accuracy:</b> {accuracy:.0f} m &nbsp; <b>Speed:</b> {speed_kmh}
            </div>
            """,
            unsafe_allow_html=True,
        )
    else:
        st.warning("Waiting for GPS fix — please allow location access "
                    "when prompted by your browser.")

    with st.expander("Broadcast tips"):
        st.markdown(
            "- Requires **HTTPS** (or `localhost`) — phone browsers block "
            "camera/GPS access on plain HTTP.\n"
            "- Keep this tab in the foreground; mobile browsers pause "
            "camera/JS timers for backgrounded tabs.\n"
            "- Disable auto screen-lock on the bike phone.\n"
            "- On a poor cellular connection, consider adding a TURN "
            "server (see README.md)."
        )

# ==========================================================================
# TAB 2 -- WATCH (viewer)
# ==========================================================================
with tab_watch:
    st.caption("View the live feed and position being broadcast from the "
               "bike phone.")

    # Poll the shared state roughly once a second.
    st_autorefresh(interval=1000, key="watch_autorefresh")

    frame, frame_ts, location, trail = shared.snapshot()
    now = time.time()

    frame_live = frame is not None and (now - frame_ts) < FRAME_STALE_AFTER_SEC
    gps_live = location is not None and (now - location["ts"]) < GPS_STALE_AFTER_SEC

    st.markdown("#### 🎥 Live Feed")
    if frame_live:
        st.markdown(
            '<span class="status-pill status-live">● LIVE</span>',
            unsafe_allow_html=True,
        )
        st.image(frame, channels="BGR", use_container_width=True)
    else:
        st.markdown(
            '<span class="status-pill status-off">○ OFFLINE</span>',
            unsafe_allow_html=True,
        )
        st.warning("No active broadcast. Open the **Stream** tab on the "
                    "bike phone and tap START.")

    st.divider()
    st.markdown("#### 🗺️ Live Location")

    if gps_live:
        lat, lon = location["lat"], location["lon"]
        accuracy = location.get("accuracy")
        speed = location.get("speed")
        speed_kmh = f"{speed * 3.6:.1f} km/h" if speed else "—"

        st.markdown(
            f"""
            <div class="gps-box">
            <b>Lat:</b> {lat:.6f} &nbsp; <b>Lon:</b> {lon:.6f}<br/>
            <b>Accuracy:</b> {accuracy:.0f} m &nbsp; <b>Speed:</b> {speed_kmh}
            </div>
            """,
            unsafe_allow_html=True,
        )

        fmap = folium.Map(location=[lat, lon], zoom_start=16, control_scale=True)
        folium.Marker(
            [lat, lon],
            tooltip="Bike (live)",
            icon=folium.Icon(color="green", icon="bicycle", prefix="fa"),
        ).add_to(fmap)
        if accuracy:
            folium.Circle(
                [lat, lon],
                radius=accuracy,
                color="#3388ff",
                fill=True,
                fill_opacity=0.15,
            ).add_to(fmap)
        if len(trail) > 1:
            folium.PolyLine(trail, color="#e67e22", weight=4, opacity=0.8).add_to(fmap)

        st_folium(fmap, width=None, height=380, key="watch_map")
    else:
        st.warning("No recent GPS data. Waiting for the bike phone to "
                    "report a position.")
