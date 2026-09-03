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
from streamlit_folium import st_folium
from streamlit_js_eval import get_geolocation
from streamlit_webrtc import RTCConfiguration, WebRtcMode, webrtc_streamer

# --------------------------------------------------------------------------
# Page config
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
    #MainMenu, footer, header {visibility: hidden;}
    .block-container {
        padding-top: 0.8rem !important;
        padding-bottom: 1rem !important;
        padding-left: 0.7rem !important;
        padding-right: 0.7rem !important;
        max-width: 720px;
    }
    .stTabs [data-baseweb="tab-list"] { gap: 4px; }
    .stTabs [data-baseweb="tab"] {
        flex: 1; justify-content: center; font-size: 1.05rem;
        font-weight: 600; padding: 10px 6px;
    }
    video, img { border-radius: 12px; }
    .status-pill {
        display: inline-block; padding: 4px 12px; border-radius: 999px;
        font-size: 0.85rem; font-weight: 600; margin-bottom: 6px;
    }
    .status-live { background:#e6f9ed; color:#0a8f3c; }
    .status-off  { background:#fdecea; color:#c0392b; }
    .gps-box {
        background: #f5f7fa; border-radius: 10px; padding: 10px 14px;
        font-size: 0.95rem; line-height: 1.5rem;
    }
</style>
"""
st.markdown(MOBILE_CSS, unsafe_allow_html=True)

# --------------------------------------------------------------------------
# Shared State
# --------------------------------------------------------------------------
class BroadcastState:
    def __init__(self, trail_len: int = 200):
        import threading
        self.lock = threading.Lock()
        self.latest_frame = None
        self.frame_ts = 0.0
        self.latest_location = None
        self.trail = deque(maxlen=trail_len)

    def push_frame(self, frame):
        with self.lock:
            self.latest_frame = frame
            self.frame_ts = time.time()

    def push_location(self, lat, lon, accuracy=None, speed=None):
        with self.lock:
            self.latest_location = {
                "lat": lat, "lon": lon, "accuracy": accuracy,
                "speed": speed, "ts": time.time(),
            }
            self.trail.append((lat, lon))

    def snapshot(self):
        with self.lock:
            return (
                self.latest_frame, self.frame_ts,
                dict(self.latest_location) if self.latest_location else None,
                list(self.trail),
            )

@st.cache_resource
def get_broadcast_state() -> BroadcastState:
    return BroadcastState()

shared = get_broadcast_state()

RTC_CONFIGURATION = RTCConfiguration(
    {"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]}
)

FRAME_STALE_AFTER_SEC = 5
GPS_STALE_AFTER_SEC = 15

def video_frame_callback(frame: av.VideoFrame) -> av.VideoFrame:
    img = frame.to_ndarray(format="bgr24")
    shared.push_frame(img)
    return frame

# --------------------------------------------------------------------------
# Fragments for Background Updating
# --------------------------------------------------------------------------
@st.fragment(run_every=3)
def stream_gps_fragment():
    location = get_geolocation(component_key="bike_geo")
    if location and "coords" in location:
        coords = location["coords"]
        lat, lon = coords.get("latitude"), coords.get("longitude")
        accuracy, speed = coords.get("accuracy"), coords.get("speed")
        shared.push_location(lat, lon, accuracy=accuracy, speed=speed)

        speed_kmh = f"{speed * 3.6:.1f} km/h" if speed else "—"
        st.markdown(
            f"""<div class="gps-box">
            <b>Lat:</b> {lat:.6f} &nbsp; <b>Lon:</b> {lon:.6f}<br/>
            <b>Accuracy:</b> {accuracy:.0f} m &nbsp; <b>Speed:</b> {speed_kmh}
            </div>""", unsafe_allow_html=True
        )
    else:
        st.warning("Waiting for GPS fix...")

@st.fragment(run_every=1)
def watch_feed_fragment():
    frame, frame_ts, location, trail = shared.snapshot()
    now = time.time()
    
    frame_live = frame is not None and (now - frame_ts) < FRAME_STALE_AFTER_SEC
    gps_live = location is not None and (now - location["ts"]) < GPS_STALE_AFTER_SEC

    st.markdown("#### 🎥 Live Feed")
    if frame_live:
        st.markdown('<span class="status-pill status-live">● LIVE</span>', unsafe_allow_html=True)
        st.image(frame, channels="BGR", use_container_width=True)
    else:
        st.markdown('<span class="status-pill status-off">○ OFFLINE</span>', unsafe_allow_html=True)
        st.warning("No active broadcast.")

    st.divider()
    st.markdown("#### 🗺️ Live Location")
    if gps_live:
        lat, lon = location["lat"], location["lon"]
        accuracy = location.get("accuracy")
        
        fmap = folium.Map(location=[lat, lon], zoom_start=16, control_scale=True)
        folium.Marker([lat, lon], tooltip="Bike (live)", icon=folium.Icon(color="green", icon="bicycle", prefix="fa")).add_to(fmap)
        
        if accuracy:
            folium.Circle([lat, lon], radius=accuracy, color="#3388ff", fill=True, fill_opacity=0.15).add_to(fmap)
        if len(trail) > 1:
            folium.PolyLine(trail, color="#e67e22", weight=4, opacity=0.8).add_to(fmap)

        st_folium(fmap, width=None, height=380, key="watch_map", returned_objects=[])
    else:
        st.warning("No recent GPS data.")

# --------------------------------------------------------------------------
# UI Layout
# --------------------------------------------------------------------------
st.markdown("### 🚴 Bike Live Stream")

tab_stream, tab_watch = st.tabs(["📡 Stream (Bike)", "👀 Watch (Viewer)"])

with tab_stream:
    webrtc_ctx = webrtc_streamer(
        key="bike-broadcast",
        mode=WebRtcMode.SENDONLY,
        rtc_configuration=RTC_CONFIGURATION,
        media_stream_constraints={
            "video": {"facingMode": {"ideal": "environment"}, "width": {"ideal": 1280}, "height": {"ideal": 720}, "frameRate": {"ideal": 24, "max": 30}},
            "audio": False,
        },
        video_frame_callback=video_frame_callback,
        async_processing=True,
    )
    st.divider()
    st.markdown("#### 📍 GPS")
    stream_gps_fragment() 

with tab_watch:
    watch_feed_fragment()
