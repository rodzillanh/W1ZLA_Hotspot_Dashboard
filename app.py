"""Routes only — polling lives in monitor.py, persistence in storage.py."""
import threading
import hashlib
import inspect
import datetime
import math
import os
import re
import subprocess
import time
import uuid

import paramiko
import waitress
from flask import Flask, jsonify, render_template, request, redirect, Response, send_file

import config
import models
import storage as storage_mod
import monitor as monitor_mod
import qrz as qrz_mod
from monitor import FleetMonitor
from storage import load_hotspots, save_hotspots, load_settings, save_settings, \
                   load_favorites, save_favorites, load_asl_favorites, save_asl_favorites, \
                   load_bm_tg_favorites, save_bm_tg_favorites, \
                   load_ircddb_favorites, save_ircddb_favorites, \
                   load_cameras, save_cameras, load_qsos, save_qsos, settings_transaction, \
                   hotspots_transaction, load_hf_favorites, save_hf_favorites
from weather import WeatherClient
from qrz import QrzClient
from aprs import AprsClient
from brandmeister import BrandmeisterClient
from mqtt_publisher import MqttPublisher
from aprs_messaging import AprsMessenger
from aprs_inbox import AprsInbox
from host_stats import HostStats
import storage_activity
from update_check import UpdateChecker
from camera_stream import CameraStreamManager
from hf_conditions import HfConditionsClient
from license_quiz import LicenseQuizPool, DEFAULT_CLASS as LICENSE_QUIZ_DEFAULT_CLASS
from wspr_activity import WsprActivityClient, grid_to_latlon
from aurora import AuroraClient
from pota import PotaClient
from rigctl import RigctlClient
from rig_panel import RigPanelPoller
from wfweb_power import WfwebPowerClient
from wfweb_memory import WfwebMemoryClient
from wfweb_packet import WfwebPacketClient
from cw_copy import CwCopyService
from deck import DeckController
import deck as deck_module
import wfweb_station
from sstv_rx import SstvReceiver
from sstv_controller import SstvController
from sota import SotaClient
from psk_reporter import PskReporterClient
from repeaters import RepeaterDirectoryClient
from shortwave import ShortwaveClient
from adif import parse_adif
from digipi import DigipiMonitor
from openspot import OpenSpot4Manager
from asl_audio import AslAudioManager
from wsjtx import WsjtxListener, freq_to_band
from qrz_logbook import QrzLogbookClient
from wfweb_logbook import WfwebLogbookClient
from hamalert import HamAlertListener
from rbn import RbnListener
from dxcluster import DxClusterListener
from brandmeister_lastheard import BrandmeisterLastHeardListener
from satellites import SatelliteTracker
import health_history
import psk_reporter as psk_reporter_mod
from sat_alerts import SatPassAlerter, push_text as sat_push_text, in_quiet_hours as sat_in_quiet_hours, zone as tz_zone
from starlink_trains import StarlinkTrainClient
from flights import FlightsClient
from adsbdb import AdsbdbClient
from aslstats import AslStatsClient
from rockstar_bios import get_bio as get_codename_bio
import worked as worked_mod
from push_notifications import PushClient, generate_vapid_keys
from ircddbgateway import IrcddbGatewayClient

import host_stats as host_stats_mod

app        = Flask(__name__)
monitor    = FleetMonitor()
wx         = WeatherClient()
# Separate from monitor.py's own private BrandmeisterClient (read-only,
# used by the slow-check loop) -- this one handles the hotspot card
# drawer's link/unlink talkgroup actions, which need the write endpoints
# and a fresh post-write lookup() to hand back to monitor.apply_bm_static_tgs().
bm_write_client = BrandmeisterClient()
host_stats = HostStats()
host_stats.start()
update_checker = UpdateChecker()
hf_conditions   = HfConditionsClient()
camera_manager  = CameraStreamManager()
license_quiz    = LicenseQuizPool()
satellite_tracker = SatelliteTracker()
sat_alerter = SatPassAlerter()
starlink_train_client = StarlinkTrainClient()
wspr_activity   = WsprActivityClient()
flights_client  = FlightsClient()
adsbdb_client   = AdsbdbClient()
aurora_client   = AuroraClient()
# Separate from monitor.py's own private AslStatsClient (used internally
# for linked-node callsign resolution) -- this one backs the ASL Control
# sidebar's per-favorite Rx%/LCnt/status lookups, a different query shape
# (favorite_stats(), not linked_node_info()) with its own cache keys.
asl_stats_client = AslStatsClient()
pota_client     = PotaClient()
# Short-lived Hamlib rigctld client for the POTA card's tap-to-tune
# chips -- no persistent connection, no rebuild-on-settings-save (it
# reads host/port fresh from settings on every call). See rigctl.py.
rig_client      = RigctlClient()
# Persistent-socket rigctld poller for the Rig Panel card / Operating
# Timeline / PA-temp alert -- distinct from rig_client's connect-per-tune
# path. Its own background thread (started in main()); reconfigured from
# settings by _rebuild_rig_panel() below.
rig_panel_poller = RigPanelPoller()
# wfweb's own native WebSocket connection (Power On/Off + LAN Disconnect/
# Reconnect on the Rig Panel card) -- a completely separate connection/
# port/protocol from rig_panel_poller's rigctld socket above, even though
# both typically point at the same physical rig. See wfweb_power.py.
wfweb_power_client = WfwebPowerClient()
wfweb_packet_client = WfwebPacketClient()
cw_copy_service = CwCopyService()


def _sstv_tune(freq_hz, mode):
    """The one rig command the SSTV card ever sends: set frequency + mode
    through the same rigctld path as the POTA card's tap-to-tune (see
    rigctl.py). Deliberately does NOT honour `rig_send_mode` -- SSTV needs
    USB regardless of that tap-to-tune preference."""
    s = load_settings()
    if not s.get("rig_control_enabled") or not (s.get("rig_host") or "").strip():
        return False, "Rig control isn't set up (Settings → Integrations → Rig control)"
    return rig_client.tune(s.get("rig_host", ""), s.get("rig_port", 4532), freq_hz, mode or "")


# SSTV card: receive-only decoder fed by wfweb's own WebSocket audio stream
# (sstv_rx.py) plus the idle-detection/tune/yield logic that decides when
# it listens (sstv_controller.py). Both are reconfigured in place from
# settings by _rebuild_sstv() below; the controller's own loop thread is
# started in main().
sstv_receiver = SstvReceiver()
sstv_controller = SstvController(sstv_receiver, _sstv_tune, load_settings)
sota_client     = SotaClient()
psk_reporter    = PskReporterClient()
repeater_client = RepeaterDirectoryClient()
shortwave_client = ShortwaveClient()
digipi_monitor  = DigipiMonitor()
openspot_manager = OpenSpot4Manager(monitor)
openspot_manager.reconcile(load_hotspots())  # eager start at boot, mirrors mqtt_pub's startup rebuild
# Separate persistent-connection manager, same reconcile()/remove() shape
# as openspot_manager -- see asl_audio.py's module docstring for why this
# is its own subsystem rather than folded into monitor.py's poll loop.
audio_manager = AslAudioManager()
# Short-lived UDP client for a WPSD hotspot's own ircDDBGateway remote
# control (D-STAR reflector link/unlink) -- no persistent connection, no
# rebuild-on-settings-save, same "reads its target fresh from
# hotspots.json on every call" shape as rig_client above. See
# ircddbgateway.py's module docstring for the wire protocol.
ircddb_client = IrcddbGatewayClient()
audio_manager.reconcile(load_hotspots())
wsjtx_listener  = WsjtxListener(monitor)
qrz_logbook_client = QrzLogbookClient()
wfweb_logbook_client = WfwebLogbookClient()
hamalert_listener = HamAlertListener()
brandmeister_lh = BrandmeisterLastHeardListener()
rbn_listener = RbnListener()
dxcluster_listener = DxClusterListener()

# Gates the Settings "Host power control" buttons -- only true on a
# standalone install running directly on real Raspberry Pi hardware (see
# host_stats.is_pi_standalone). Computed once at startup, not per-request.
HOST_CAN_POWER_CONTROL = host_stats_mod.is_pi_standalone()

# Gates the Version tab's "Install update" button -- true for any
# standalone (non-Docker) install, Pi or otherwise (install.sh also
# supports plain Debian/Ubuntu, not just Pi hardware -- narrower than
# HOST_CAN_POWER_CONTROL on purpose). A container can't safely rebuild
# and replace itself from inside without Docker-socket access, so Docker/
# Unraid always falls back to showing the manual update command instead.
HOST_IS_STANDALONE = not host_stats_mod.is_docker()

START_TIME = time.time()  # for /api/activity's dashboard_uptime_seconds


def _qrz_credentials() -> tuple[str, str]:
    """Return (username, password) — settings.json takes precedence over env vars."""
    settings = load_settings()
    username = settings.get("qrz_username", "").strip() or config.QRZ_USERNAME
    password = settings.get("qrz_password", "").strip() or config.QRZ_PASSWORD
    return username, password


def _rebuild_qrz_client() -> None:
    """Rebuild the QRZ client from the current credentials and hot-swap it in."""
    username, password = _qrz_credentials()
    monitor.set_qrz_client(QrzClient(username, password, config.QRZ_AGENT))


def _rebuild_aprs_client() -> None:
    settings = load_settings()
    monitor.set_aprs_client(AprsClient(settings.get("aprs_api_key", "")))


mqtt_pub = MqttPublisher()

def _rebuild_mqtt_client() -> None:
    """Rebuild the MQTT publisher from current settings and re-announce
    every hotspot. Closes the old client cleanly first (if any) so we
    don't leak connections when the broker/credentials are changed."""
    global mqtt_pub
    settings = load_settings()
    mqtt_pub.close()
    mqtt_pub = MqttPublisher(
        settings.get("mqtt_host", ""),
        settings.get("mqtt_port", 1883),
        settings.get("mqtt_username", ""),
        settings.get("mqtt_password", ""),
    )
    if mqtt_pub.enabled:
        mqtt_pub.set_hotspots(load_hotspots())


# Apply saved credentials immediately at startup
_rebuild_qrz_client()
_rebuild_aprs_client()
monitor.set_radioid_enabled(load_settings().get("radioid_enabled", True))
_rebuild_mqtt_client()

aprs_msg = AprsMessenger()

def _rebuild_aprs_messenger() -> None:
    """Rebuild the APRS messenger from current settings. Cooldown state
    (last-sent times, currently-alerted keys) is intentionally reset on
    rebuild -- a settings change is a reasonable moment to allow an
    immediate re-alert rather than carrying old cooldown timers forward."""
    global aprs_msg
    settings = load_settings()
    aprs_msg = AprsMessenger(
        settings.get("aprs_msg_callsign", ""),
        settings.get("aprs_msg_to_callsign", ""),
        settings.get("aprs_msg_cooldown_min", 10),
    )

_rebuild_aprs_messenger()

aprs_inbox = AprsInbox()

def _rebuild_aprs_inbox() -> None:
    """configure() itself is a no-op unless the callsign or enabled state
    actually changed, so this is cheap to call on every settings save
    regardless of which fields changed."""
    settings = load_settings()
    aprs_inbox.configure(
        settings.get("aprs_msg_callsign", ""),
        settings.get("aprs_inbox_enabled", False),
    )
    aprs_inbox.configure_backfill(
        settings.get("aprs_inbox_backfill", True),
        settings.get("aprs_api_key", ""),
    )

_rebuild_aprs_inbox()

def _rebuild_wsjtx() -> None:
    """configure() itself is a no-op unless enabled state or port actually
    changed, so this is cheap to call on every settings save regardless of
    which fields changed -- same pattern as _rebuild_aprs_inbox above."""
    settings = load_settings()
    wsjtx_listener.configure(
        settings.get("wsjtx_enabled", False),
        settings.get("wsjtx_port", 2237),
    )

_rebuild_wsjtx()

def _rebuild_qrz_logbook() -> None:
    """configure() just stores enabled/key (no thread of its own -- the
    background _qrz_logbook_loop drives it), so this is cheap to call on
    every settings save regardless of which fields changed."""
    settings = load_settings()
    qrz_logbook_client.configure(
        settings.get("qrz_logbook_enabled", False),
        settings.get("qrz_logbook_api_key", ""),
    )

_rebuild_qrz_logbook()

def _rebuild_hamalert() -> None:
    """configure() itself is a no-op unless enabled/username/password
    actually changed, so this is cheap to call on every settings save
    regardless of which fields changed -- same pattern as
    _rebuild_aprs_inbox/_rebuild_wsjtx above."""
    settings = load_settings()
    hamalert_listener.configure(
        settings.get("hamalert_enabled", False),
        settings.get("hamalert_username", ""),
        settings.get("hamalert_password", ""),
    )

_rebuild_hamalert()

def _rebuild_rbn() -> None:
    """configure() itself is a no-op unless enabled/callsign actually
    changed -- same pattern as _rebuild_hamalert above."""
    settings = load_settings()
    rbn_listener.configure(
        settings.get("rbn_enabled", False),
        settings.get("rbn_callsign", ""),
    )

_rebuild_rbn()

def _rebuild_dxcluster() -> None:
    """configure() itself is a no-op unless enabled/host/callsign actually
    changed -- same pattern as _rebuild_rbn above."""
    settings = load_settings()
    dxcluster_listener.configure(
        settings.get("dxcluster_enabled", False),
        settings.get("dxcluster_host", ""),
        settings.get("dxcluster_callsign", ""),
    )

_rebuild_dxcluster()

def _rebuild_brandmeister_lh() -> None:
    """configure() itself is a no-op unless enabled state actually
    changed -- same pattern as _rebuild_aprs_inbox/_rebuild_hamalert
    above. No credentials involved (the feed is public), just on/off."""
    settings = load_settings()
    brandmeister_lh.configure(settings.get("brandmeister_alerts_enabled", False))

_rebuild_brandmeister_lh()


def _ensure_vapid_keys() -> None:
    """Generate the Web Push VAPID keypair once, on first run, and persist
    it to settings.json (Pocket Dash, PR 3). Idempotent -- a no-op once
    both keys are present. Wrapped in settings_transaction() so a
    concurrent /api/settings POST can't race the write."""
    settings = load_settings()
    if settings.get("push_vapid_public_key") and settings.get("push_vapid_private_key"):
        return
    try:
        pub, priv = generate_vapid_keys()
    except Exception as e:
        print(f"[push] could not generate VAPID keys: {e}")
        return
    with settings_transaction():
        s = load_settings()
        if not (s.get("push_vapid_public_key") and s.get("push_vapid_private_key")):
            s["push_vapid_public_key"] = pub
            s["push_vapid_private_key"] = priv
            save_settings(s)
            print("[push] generated a new VAPID keypair")


push_client = PushClient()

def _rebuild_push_client() -> None:
    """Rebuild the Web Push client from current settings -- same
    hot-swap-on-settings-change pattern as the other integration clients."""
    global push_client
    settings = load_settings()
    push_client = PushClient(
        settings.get("push_vapid_public_key", ""),
        settings.get("push_vapid_private_key", ""),
        settings.get("push_vapid_contact", "mailto:admin@example.com"),
    )

_ensure_vapid_keys()
_rebuild_push_client()


def _rebuild_rig_panel() -> None:
    """(Re)point the rigctld poller at the current settings -- runs only
    when rig control is on AND something consumes it (the Rig Panel card,
    the PA-temp alert, the QRZ Quick Log card -- which needs the same live
    freq/mode/power snapshot even if the Rig Panel card itself is hidden --
    or MQTT publishing to Home Assistant). Same hot-swap-on-settings-save
    pattern as the other integration clients; the poller's own generation
    counter handles an in-flight reconnect."""
    s = load_settings()
    rig_on = bool(s.get("rig_control_enabled"))
    want_mqtt = rig_on and mqtt_pub.enabled
    active = rig_on and (
        bool(s.get("show_rig_panel")) or bool(s.get("rig_pa_alert_enabled"))
        or bool(s.get("show_qrz_quick_log")) or want_mqtt
    )
    rig_panel_poller.configure(
        s.get("rig_host", ""), s.get("rig_port", 4532), active,
        bool(s.get("rig_pa_alert_enabled")), s.get("rig_pa_alert_pct", 60),
        s.get("rig_pa_temp_cal", ""),
    )
    mqtt_pub.set_rig_enabled(want_mqtt)

_rebuild_rig_panel()


def _rebuild_wfweb_power() -> None:
    """(Re)point the wfweb-native power/LAN WebSocket at the current
    settings -- same hot-swap-on-settings-save pattern as every other
    integration client here. Independent of _rebuild_rig_panel() above --
    a different connection/port/protocol to (typically) the same rig."""
    s = load_settings()
    wfweb_power_client.configure(
        s.get("wfweb_power_enabled"), s.get("wfweb_host", ""),
        s.get("wfweb_port", 8080), s.get("wfweb_use_ssl", True),
    )

_rebuild_wfweb_power()


def _rebuild_sstv() -> None:
    """(Re)point the SSTV receiver at wfweb's WebSocket. It reuses the
    wfweb_host/wfweb_port/wfweb_use_ssl settings but is gated by
    show_sstv, NOT wfweb_power_enabled -- the power controls and the SSTV
    card are independent features that just happen to share a server."""
    s = load_settings()
    sstv_receiver.configure(
        s.get("show_sstv"), s.get("wfweb_host", ""), s.get("wfweb_port", 8080),
        s.get("wfweb_use_ssl", True), keep=s.get("sstv_keep", 12),
        gate=s.get("sstv_quality_gate", True),
    )

_rebuild_sstv()


def _rebuild_wfweb_packet() -> None:
    """(Re)point the wfweb-native packet (AX.25/APRS) WebSocket at the
    current settings -- gated by show_wfweb_packet (the card's own
    toggle), not wfweb_power_enabled, same independence as SSTV above.
    See wfweb_packet.py for why this shares wfweb's ONE server-side
    demodulator with anyone else using that wfweb instance."""
    s = load_settings()
    wfweb_packet_client.configure(
        s.get("show_wfweb_packet"), s.get("wfweb_host", ""),
        s.get("wfweb_port", 8080), s.get("wfweb_use_ssl", True),
        s.get("wfweb_packet_mode", 300),
    )

_rebuild_wfweb_packet()


def _rebuild_cw_copy() -> None:
    """(Re)point the CW Copy decoder (cw_copy.py) at wfweb -- gated by the
    card's own show_cw_copy toggle; shares the wfweb host settings."""
    s = load_settings()
    cw_copy_service.configure(
        s.get("show_cw_copy"), s.get("wfweb_host", ""),
        s.get("wfweb_port", 8080), s.get("wfweb_use_ssl", True),
    )

_rebuild_cw_copy()


def _deck_get(path):
    try:
        r = app.test_client().get(path)
        return r.get_json(silent=True)
    except Exception:
        return None


def _deck_post(path, body):
    try:
        r = app.test_client().post(path, json=body)
        return r.get_json(silent=True)
    except Exception:
        return None


# Stream Deck through Companion (deck.py): reads and acts through the
# dashboard's own routes via the test client, so every key press goes
# through the same validation and control gate as the browser.
deck = DeckController(_deck_get, _deck_post)


def _rebuild_deck() -> None:
    s = load_settings()
    deck.configure(s.get("deck_enabled"), s.get("deck_companion_url", ""), s.get("deck_companion_page", 1))

_rebuild_deck()


def _rebuild_wfweb_logbook() -> None:
    """(Re)point the wfweb server-side-logbook sync at the current
    settings -- reuses wfweb_host (already used by wfweb power/LAN
    control and SSTV above) plus its own REST port, since wfweb's REST
    API is a genuinely different port from its WebSocket/web UI one.
    configure() has no thread of its own (the background
    _wfweb_logbook_loop drives it), so cheap to call on every save."""
    s = load_settings()
    wfweb_logbook_client.configure(
        s.get("wfweb_logbook_enabled", False), s.get("wfweb_host", ""),
        s.get("wfweb_logbook_rest_port", 8081),
    )

_rebuild_wfweb_logbook()

import radioid as radioid_mod
import aprs as aprs_mod
import brandmeister as brandmeister_mod
import mqtt_publisher as mqtt_publisher_mod
import aprs_messaging as aprs_messaging_mod

# Computed once at startup so the endpoint is always fast
_BUILD_MODULES = [config, models, storage_mod, monitor_mod, qrz_mod, host_stats_mod,
                   radioid_mod, aprs_mod, brandmeister_mod, mqtt_publisher_mod, aprs_messaging_mod]
_BUILD_TIME    = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

def _module_info(mod) -> dict:
    src  = inspect.getsourcefile(mod)
    md5  = hashlib.md5(open(src, "rb").read()).hexdigest()
    mtime = datetime.datetime.fromtimestamp(
        os.path.getmtime(src), datetime.timezone.utc
    ).strftime("%Y-%m-%d %H:%M:%S UTC")
    return {"file": os.path.basename(src), "md5": md5, "modified": mtime}

_MODULE_HASHES = [_module_info(m) for m in _BUILD_MODULES]


# --- data API ---

@app.route("/api/version")
def api_version():
    return jsonify({
        "container_start": _BUILD_TIME,
        "modules": _MODULE_HASHES,
        "app_version": config.APP_VERSION,
        "app_codename": config.APP_CODENAME,
    })

@app.route("/api/data")
def api_data():
    snap      = monitor.snapshot()
    hotspots  = load_hotspots()
    by_id     = {h["id"]: h for h in hotspots}
    for hotspot_id, entry in snap.items():
        hs = by_id.get(hotspot_id, {})
        entry["lat"]      = hs.get("lat")
        entry["lon"]      = hs.get("lon")
        entry["type"]     = hs.get("type", "wpsd")
        # Static config passthrough, same reason lat/lon/type are here --
        # renderCards() uses this to show the neutral "away" card instead
        # of the red offline one when a portable hotspot can't be reached.
        entry["portable"] = bool(hs.get("portable", False))
        # Second dashboard tab (v4.58) -- static config passthrough, same
        # reason portable/type/lat/lon are here. Default 1 so an existing
        # install (every hotspot missing this key) renders exactly as
        # before on the one and only "Dashboard" tab.
        entry["dashboard_page"] = hs.get("dashboard_page", 1)
        # Card title's link override -- static config, same reason type/
        # lat/lon are passed through here rather than being part of the
        # live-polled HotspotStatus. None when unset -- renderCards()'s
        # cardNameHref falls back to the bare IP in that case.
        entry["card_url"] = hs.get("card_url")
        # Static config passthrough for the Digital Voice Network Status
        # strip's DMR chip -- distinguishes "Brandmeister not configured at
        # all" (chip hidden) from "configured but no static TG right now"
        # (chip shown as "not linked"), same reason card_url/type are here
        # rather than part of the live-polled HotspotStatus. The live data
        # itself (bm_status_text/bm_static_tgs) was already on the
        # snapshot -- only this identifier was missing.
        entry["brandmeister_id"] = hs.get("brandmeister_id")
        # DVSwitch card -- dvswitch_enabled/dvswitch_ports come straight from
        # hotspots.json (static config, same reason type/lat/lon do); the
        # sparkline is the one piece not already on the live snapshot, since
        # it's a activity_log query rather than in-memory poll state.
        # Keyed by hotspot_id (not ip) -- see storage_activity.py.
        if hs.get("dvswitch_enabled"):
            entry["dvswitch_enabled"] = True
            entry["dvswitch_sparkline"] = storage_activity.dvswitch_sparkline(hotspot_id)
        # Live audio-level VU meter (see asl_audio.py) -- static config
        # passthrough, same reason type/lat/lon/card_url are here rather
        # than part of the live-polled HotspotStatus. The level itself is
        # NOT included here -- it changes far faster than this 3s poll,
        # so the frontend fetches it separately via /api/audio_level on
        # its own faster interval, only once it sees this flag.
        if hs.get("audio_meter_enabled"):
            entry["audio_meter_enabled"] = True
        # ircDDBGateway (D-STAR reflector link/unlink) -- static config
        # passthrough, same reason as card_url/audio_meter_enabled above.
        # The actual link state is NOT included here -- it's a live UDP
        # round-trip (see ircddbgateway.py), fetched lazily by the drawer
        # via /api/ircddb_status, not part of this 3s poll.
        if hs.get("ircddb_enabled"):
            entry["ircddb_enabled"] = True
        # YSF/P25/NXDN reflector status -- static config passthrough (which
        # of the three are turned on for this hotspot) so the drawer knows
        # whether to render each row at all. The actual reflector value
        # (ysf_reflector/p25_reflector/nxdn_reflector) is already part of
        # `entry` via monitor.snapshot()'s wholesale HotspotStatus
        # serialization above -- no separate passthrough needed for those.
        if hs.get("ysf_status_enabled"):
            entry["ysf_status_enabled"] = True
        if hs.get("p25_status_enabled"):
            entry["p25_status_enabled"] = True
        if hs.get("nxdn_status_enabled"):
            entry["nxdn_status_enabled"] = True
        if hs.get("m17_status_enabled"):
            entry["m17_status_enabled"] = True
    ordered_ids = [h["id"] for h in hotspots]
    # Return as an ARRAY so the browser preserves order — JS objects keyed by
    # id strings get silently re-sorted by some engines (especially for
    # keys that look numeric), so a dict is not reliable here.
    # Only ever return entries for ids currently in load_hotspots() -- never
    # fall back to "whatever is in the snapshot," since an in-flight poll
    # thread can resurrect a just-deleted hotspot's entry in monitor._data
    # (check_one -> _ensure_entry recreates it before the SSH call
    # finishes), which would otherwise make a deleted card reappear.
    ordered = [snap[key] for key in ordered_ids if key in snap]
    return jsonify(ordered)

@app.route("/api/audio_level")
def api_audio_level():
    """Cheap in-memory read of every audio_meter_enabled ASL3 node's
    receiver level and RX/TX (COS/PTT) state (see asl_audio.py) -- no SSH
    per request, just a lock-guarded dict read. Polled by the browser
    every ~250ms, decoupled from /api/data's 3s cycle."""
    return jsonify(audio_manager.snapshot())

@app.route("/api/map_data")
def api_map_data():
    return jsonify(monitor.map_data())

@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    return jsonify(load_settings())

@app.route("/api/settings", methods=["POST"])
def api_settings_post():
    data = request.json or {}
    # Held across the ENTIRE load-modify-save sequence below (through the
    # save_settings(settings) call further down), not just the individual
    # file read/write -- see storage.settings_transaction()'s docstring
    # for the real, reproduced race this prevents: setup.html's
    # saveCardOrder() fires several /api/settings POSTs in parallel (one
    # per changed field), and without a lock spanning the whole sequence,
    # two concurrent requests could each read the same stale snapshot and
    # then each write back their own full dict, silently discarding
    # whichever one wrote first. Manual __enter__/exit (via _settings_txn
    # below) rather than wrapping this ~150-line handler in a `with`
    # block, purely to avoid re-indenting all of it.
    _settings_txn = settings_transaction()
    _settings_txn.__enter__()
    settings = load_settings()
    if "dashboard_name" in data:
        settings["dashboard_name"] = data["dashboard_name"]
    if "dark_mode" in data:
        settings["dark_mode"] = bool(data["dark_mode"])
    if "links" in data:
        settings["links"] = data["links"]
    if "weather_location" in data:
        settings["weather_location"] = data["weather_location"]
    if "weather_unit" in data:
        settings["weather_unit"] = data["weather_unit"] if data["weather_unit"] in ("F", "C") else "F"
    if "show_host_stats" in data:
        settings["show_host_stats"] = bool(data["show_host_stats"])
    if "show_toolbar" in data:
        settings["show_toolbar"] = bool(data["show_toolbar"])
    if "beta_courtesy_tone" in data:
        settings["beta_courtesy_tone"] = bool(data["beta_courtesy_tone"])
    if "beta_spotlight_dimming" in data:
        settings["beta_spotlight_dimming"] = bool(data["beta_spotlight_dimming"])
    if "show_fleet_status" in data:
        settings["show_fleet_status"] = bool(data["show_fleet_status"])
    if "fleet_status_position" in data:
        try:
            settings["fleet_status_position"] = max(0, int(data["fleet_status_position"]))
        except (TypeError, ValueError):
            pass
    if "fleet_status_hidden" in data and isinstance(data["fleet_status_hidden"], list):
        settings["fleet_status_hidden"] = [str(x) for x in data["fleet_status_hidden"]]
    if "fleet_status_order" in data and isinstance(data["fleet_status_order"], list):
        settings["fleet_status_order"] = [str(x) for x in data["fleet_status_order"]]
    if "show_fleet_activity" in data:
        settings["show_fleet_activity"] = bool(data["show_fleet_activity"])
    if "fleet_activity_position" in data:
        try:
            settings["fleet_activity_position"] = max(0, int(data["fleet_activity_position"]))
        except (TypeError, ValueError):
            pass
    if "fleet_activity_hours" in data:
        try:
            hours = int(data["fleet_activity_hours"])
            if hours in config.FLEET_ACTIVITY_HOUR_OPTIONS:
                settings["fleet_activity_hours"] = hours
        except (TypeError, ValueError):
            pass
    if "show_asl_favorites" in data:
        settings["show_asl_favorites"] = bool(data["show_asl_favorites"])
    if "asl_favorites_position" in data:
        try:
            settings["asl_favorites_position"] = max(0, int(data["asl_favorites_position"]))
        except (TypeError, ValueError):
            pass
    if "qrz_username" in data:
        settings["qrz_username"] = data["qrz_username"].strip().upper()
    if "qrz_password" in data:
        settings["qrz_password"] = data["qrz_password"].strip()
    if "radioid_enabled" in data:
        settings["radioid_enabled"] = bool(data["radioid_enabled"])
    if "aprs_api_key" in data:
        settings["aprs_api_key"] = data["aprs_api_key"].strip()
    if "mqtt_host" in data:
        settings["mqtt_host"] = data["mqtt_host"].strip()
    if "mqtt_port" in data:
        try:
            settings["mqtt_port"] = int(data["mqtt_port"])
        except (TypeError, ValueError):
            pass
    if "mqtt_username" in data:
        settings["mqtt_username"] = data["mqtt_username"].strip()
    if "mqtt_password" in data:
        settings["mqtt_password"] = data["mqtt_password"]
    if "aprs_msg_callsign" in data:
        settings["aprs_msg_callsign"] = data["aprs_msg_callsign"].strip().upper()
    if "aprs_msg_to_callsign" in data:
        settings["aprs_msg_to_callsign"] = data["aprs_msg_to_callsign"].strip().upper()
    if "aprs_msg_cooldown_min" in data:
        try:
            settings["aprs_msg_cooldown_min"] = float(data["aprs_msg_cooldown_min"])
        except (TypeError, ValueError):
            pass
    if "update_check_enabled" in data:
        settings["update_check_enabled"] = bool(data["update_check_enabled"])
    if "update_check_repo" in data:
        settings["update_check_repo"] = data["update_check_repo"].strip()
    if "update_check_branch" in data:
        settings["update_check_branch"] = data["update_check_branch"].strip()
    if "show_cameras" in data:
        settings["show_cameras"] = bool(data["show_cameras"])
    if "show_dvswitch" in data:
        settings["show_dvswitch"] = bool(data["show_dvswitch"])
    if "aprs_inbox_enabled" in data:
        settings["aprs_inbox_enabled"] = bool(data["aprs_inbox_enabled"])
    if "aprs_inbox_backfill" in data:
        settings["aprs_inbox_backfill"] = bool(data["aprs_inbox_backfill"])
    if "aprs_sms_contacts" in data and isinstance(data["aprs_sms_contacts"], list):
        contacts = []
        for c in data["aprs_sms_contacts"][:20]:
            if not isinstance(c, dict):
                continue
            name = re.sub(r"[^ -~]", "", str(c.get("name", ""))).strip()[:20]
            number = re.sub(r"\D", "", str(c.get("number", "")))
            if name and 10 <= len(number) <= 12:
                contacts.append({"name": name, "number": number})
        settings["aprs_sms_contacts"] = contacts
    if "aprs_inbox_position" in data:
        try:
            settings["aprs_inbox_position"] = max(0, int(data["aprs_inbox_position"]))
        except (TypeError, ValueError):
            pass
    if "digipi_enabled" in data:
        settings["digipi_enabled"] = bool(data["digipi_enabled"])
    if "digipi_ip" in data:
        settings["digipi_ip"] = data["digipi_ip"].strip()
    if "digipi_user" in data:
        settings["digipi_user"] = data["digipi_user"].strip()
    if "digipi_pass" in data:
        settings["digipi_pass"] = data["digipi_pass"]
    if "digipi_position" in data:
        try:
            settings["digipi_position"] = max(0, int(data["digipi_position"]))
        except (TypeError, ValueError):
            pass
    if "show_hf_conditions" in data:
        settings["show_hf_conditions"] = bool(data["show_hf_conditions"])
    if "hf_conditions_position" in data:
        try:
            settings["hf_conditions_position"] = max(0, int(data["hf_conditions_position"]))
        except (TypeError, ValueError):
            pass
    if "show_band_plan" in data:
        settings["show_band_plan"] = bool(data["show_band_plan"])
    if "band_plan_position" in data:
        try:
            settings["band_plan_position"] = max(0, int(data["band_plan_position"]))
        except (TypeError, ValueError):
            pass
    if "show_license_quiz" in data:
        settings["show_license_quiz"] = bool(data["show_license_quiz"])
    if "license_quiz_position" in data:
        try:
            settings["license_quiz_position"] = max(0, int(data["license_quiz_position"]))
        except (TypeError, ValueError):
            pass
    if "show_wspr_activity" in data:
        settings["show_wspr_activity"] = bool(data["show_wspr_activity"])
    if "wspr_activity_position" in data:
        try:
            settings["wspr_activity_position"] = max(0, int(data["wspr_activity_position"]))
        except (TypeError, ValueError):
            pass
    if "station_grid" in data:
        settings["station_grid"] = data["station_grid"].strip().upper()
    if "show_big_clock" in data:
        settings["show_big_clock"] = bool(data["show_big_clock"])
    if "big_clock_position" in data:
        try:
            settings["big_clock_position"] = max(0, int(data["big_clock_position"]))
        except (TypeError, ValueError):
            pass
    if "show_satellites" in data:
        settings["show_satellites"] = bool(data["show_satellites"])
    # Satellite pass alerts (sat_alerts.py) -- a Notifications source.
    for key in ("sat_alerts_enabled", "sat_alert_quiet", "sat_alert_push"):
        if key in data:
            settings[key] = bool(data[key])
    for key, lo, hi in (("sat_alert_lead_min", 1, 120), ("sat_alert_min_el", 0, 90),
                        ("sat_alert_quiet_start", 0, 23), ("sat_alert_quiet_end", 0, 23)):
        if key in data:
            try:
                settings[key] = max(lo, min(hi, int(data[key])))
            except (TypeError, ValueError):
                pass
    # The browser's own IANA time zone, sent by the Settings page on save --
    # quiet hours are read in it (a Docker container's clock is usually UTC).
    if "station_tz" in data and tz_zone(str(data["station_tz"])) is not None:
        settings["station_tz"] = str(data["station_tz"])[:64]
    if "satellites_position" in data:
        try:
            settings["satellites_position"] = max(0, int(data["satellites_position"]))
        except (TypeError, ValueError):
            pass
    if "show_starlink_trains" in data:
        settings["show_starlink_trains"] = bool(data["show_starlink_trains"])
    if "show_flights_overhead" in data:
        settings["show_flights_overhead"] = bool(data["show_flights_overhead"])
    if "flights_overhead_position" in data:
        try:
            settings["flights_overhead_position"] = max(0, int(data["flights_overhead_position"]))
        except (TypeError, ValueError):
            pass
    if "tracked_satellites" in data:
        # norad_id gets interpolated into a CelesTrak URL (satellites.py) --
        # validated as an int here for the same reason asl_node is checked
        # with .isdigit() elsewhere, even though this is a read-only GET to
        # a public API. Malformed entries are dropped individually rather
        # than rejecting the whole list.
        cleaned = []
        for sat in data["tracked_satellites"] if isinstance(data["tracked_satellites"], list) else []:
            if not isinstance(sat, dict):
                continue
            try:
                norad_id = int(sat["norad_id"])
            except (KeyError, TypeError, ValueError):
                continue
            def _optional_float(v):
                try:
                    return float(v) if v not in (None, "") else None
                except (TypeError, ValueError):
                    return None
            cleaned.append({
                "norad_id": norad_id,
                "name": str(sat.get("name") or "").strip()[:40],
                "mode": str(sat.get("mode") or "").strip()[:20],
                "downlink_mhz": _optional_float(sat.get("downlink_mhz")),
                "uplink_mhz": _optional_float(sat.get("uplink_mhz")),
                # Satellite pass alerts: on unless explicitly turned off
                "alert": sat.get("alert", True) is not False,
            })
        settings["tracked_satellites"] = cleaned
    if "show_recent_contacts" in data:
        settings["show_recent_contacts"] = bool(data["show_recent_contacts"])
    if "recent_contacts_position" in data:
        try:
            settings["recent_contacts_position"] = max(0, int(data["recent_contacts_position"]))
        except (TypeError, ValueError):
            pass
    if "show_qso_stats" in data:
        settings["show_qso_stats"] = bool(data["show_qso_stats"])
    if "qso_stats_position" in data:
        try:
            settings["qso_stats_position"] = max(0, int(data["qso_stats_position"]))
        except (TypeError, ValueError):
            pass
    if "show_top_activity" in data:
        settings["show_top_activity"] = bool(data["show_top_activity"])
    if "top_activity_position" in data:
        try:
            settings["top_activity_position"] = max(0, int(data["top_activity_position"]))
        except (TypeError, ValueError):
            pass
    if "show_pota" in data:
        settings["show_pota"] = bool(data["show_pota"])
    if "pota_position" in data:
        try:
            settings["pota_position"] = max(0, int(data["pota_position"]))
        except (TypeError, ValueError):
            pass
    if "pota_callsign" in data:
        settings["pota_callsign"] = data["pota_callsign"].strip().upper()
    if "dvswitch_position" in data:
        try:
            settings["dvswitch_position"] = max(0, int(data["dvswitch_position"]))
        except (TypeError, ValueError):
            pass
    if "wsjtx_enabled" in data:
        settings["wsjtx_enabled"] = bool(data["wsjtx_enabled"])
    if "wsjtx_port" in data:
        try:
            settings["wsjtx_port"] = max(1, min(65535, int(data["wsjtx_port"])))
        except (TypeError, ValueError):
            pass
    if "psk_reporter_callsign" in data:
        settings["psk_reporter_callsign"] = data["psk_reporter_callsign"].strip().upper()
    if "rig_control_enabled" in data:
        settings["rig_control_enabled"] = bool(data["rig_control_enabled"])
    if "rig_host" in data:
        settings["rig_host"] = data["rig_host"].strip()
    if "rig_port" in data:
        try:
            settings["rig_port"] = max(1, min(65535, int(data["rig_port"])))
        except (TypeError, ValueError):
            pass
    if "rig_send_mode" in data:
        settings["rig_send_mode"] = bool(data["rig_send_mode"])
    if "wfweb_power_enabled" in data:
        settings["wfweb_power_enabled"] = bool(data["wfweb_power_enabled"])
    if "wfweb_host" in data:
        settings["wfweb_host"] = data["wfweb_host"].strip()
    if "wfweb_port" in data:
        try:
            settings["wfweb_port"] = max(1, min(65535, int(data["wfweb_port"])))
        except (TypeError, ValueError):
            pass
    if "wfweb_use_ssl" in data:
        settings["wfweb_use_ssl"] = bool(data["wfweb_use_ssl"])
    if "wfweb_logbook_enabled" in data:
        settings["wfweb_logbook_enabled"] = bool(data["wfweb_logbook_enabled"])
    if "wfweb_logbook_rest_port" in data:
        try:
            settings["wfweb_logbook_rest_port"] = max(1, min(65535, int(data["wfweb_logbook_rest_port"])))
        except (TypeError, ValueError):
            pass
    if "show_wfweb_packet" in data:
        settings["show_wfweb_packet"] = bool(data["show_wfweb_packet"])
    if "wfweb_packet_position" in data:
        try:
            settings["wfweb_packet_position"] = max(0, int(data["wfweb_packet_position"]))
        except (TypeError, ValueError):
            pass
    if "wfweb_packet_mode" in data:
        try:
            mode = int(data["wfweb_packet_mode"])
            if mode in (300, 1200, 9600):
                settings["wfweb_packet_mode"] = mode
        except (TypeError, ValueError):
            pass
    if "wfweb_station_sync_enabled" in data:
        settings["wfweb_station_sync_enabled"] = bool(data["wfweb_station_sync_enabled"])
    if "show_rig_panel" in data:
        settings["show_rig_panel"] = bool(data["show_rig_panel"])
    if "rig_panel_position" in data:
        try:
            settings["rig_panel_position"] = max(0, int(data["rig_panel_position"]))
        except (TypeError, ValueError):
            pass
    if "show_qrz_quick_log" in data:
        settings["show_qrz_quick_log"] = bool(data["show_qrz_quick_log"])
    if "show_worked_badges" in data:
        settings["show_worked_badges"] = bool(data["show_worked_badges"])
    if "qrz_quick_log_position" in data:
        try:
            settings["qrz_quick_log_position"] = max(0, int(data["qrz_quick_log_position"]))
        except (TypeError, ValueError):
            pass
    if "qrz_quick_log_callsign" in data:
        settings["qrz_quick_log_callsign"] = data["qrz_quick_log_callsign"].strip().upper()
    if "show_beacons" in data:
        settings["show_beacons"] = bool(data["show_beacons"])
    if "beacons_position" in data:
        try:
            settings["beacons_position"] = max(0, int(data["beacons_position"]))
        except (TypeError, ValueError):
            pass
    if "show_repeaters" in data:
        settings["show_repeaters"] = bool(data["show_repeaters"])
    if "show_cw_copy" in data:
        settings["show_cw_copy"] = bool(data["show_cw_copy"])
    if "cw_copy_position" in data:
        try:
            settings["cw_copy_position"] = max(0, int(data["cw_copy_position"]))
        except (TypeError, ValueError):
            pass
    if "show_shortwave" in data:
        settings["show_shortwave"] = bool(data["show_shortwave"])
    if "shortwave_position" in data:
        try:
            settings["shortwave_position"] = max(0, int(data["shortwave_position"]))
        except (TypeError, ValueError):
            pass
    if "show_my_signal" in data:
        settings["show_my_signal"] = bool(data["show_my_signal"])
    if "my_signal_position" in data:
        try:
            settings["my_signal_position"] = max(0, int(data["my_signal_position"]))
        except (TypeError, ValueError):
            pass
    if "show_hotspot_health" in data:
        settings["show_hotspot_health"] = bool(data["show_hotspot_health"])
    if "hotspot_health_position" in data:
        try:
            settings["hotspot_health_position"] = max(0, int(data["hotspot_health_position"]))
        except (TypeError, ValueError):
            pass
    if "health_warm_c" in data:
        try:
            settings["health_warm_c"] = max(40, min(95, int(data["health_warm_c"])))
        except (TypeError, ValueError):
            pass
    if "repeaters_position" in data:
        try:
            settings["repeaters_position"] = max(0, int(data["repeaters_position"]))
        except (TypeError, ValueError):
            pass
    if "repeaters_radius_mi" in data:
        try:
            settings["repeaters_radius_mi"] = max(1, min(500, int(data["repeaters_radius_mi"])))
        except (TypeError, ValueError):
            pass
    if "show_sstv" in data:
        settings["show_sstv"] = bool(data["show_sstv"])
    if "sstv_position" in data:
        try:
            settings["sstv_position"] = max(0, int(data["sstv_position"]))
        except (TypeError, ValueError):
            pass
    if "sstv_auto_enabled" in data:
        settings["sstv_auto_enabled"] = bool(data["sstv_auto_enabled"])
    if "sstv_restore" in data:
        settings["sstv_restore"] = bool(data["sstv_restore"])
    if "sstv_quality_gate" in data:
        settings["sstv_quality_gate"] = bool(data["sstv_quality_gate"])
    if "sstv_idle_minutes" in data:
        try:
            settings["sstv_idle_minutes"] = max(1, min(720, int(data["sstv_idle_minutes"])))
        except (TypeError, ValueError):
            pass
    if "sstv_keep" in data:
        try:
            settings["sstv_keep"] = max(1, min(60, int(data["sstv_keep"])))
        except (TypeError, ValueError):
            pass
    if "sstv_freq_hz" in data:
        try:
            hz = int(data["sstv_freq_hz"])
            if config.SSTV_FREQ_MIN_HZ <= hz <= config.SSTV_FREQ_MAX_HZ:   # HF amateur range only
                settings["sstv_freq_hz"] = hz
                settings["sstv_mode"] = config.sstv_mode_for(hz)   # the sideband always follows the frequency
        except (TypeError, ValueError):
            pass
    if "rig_pa_temp_cal" in data:
        settings["rig_pa_temp_cal"] = str(data["rig_pa_temp_cal"] or "").strip()
    if "rig_pa_alert_enabled" in data:
        settings["rig_pa_alert_enabled"] = bool(data["rig_pa_alert_enabled"])
    if "rig_pa_alert_pct" in data:
        try:
            settings["rig_pa_alert_pct"] = max(0, min(100, int(data["rig_pa_alert_pct"])))
        except (TypeError, ValueError):
            pass
    if "show_hf_favorites" in data:
        settings["show_hf_favorites"] = bool(data["show_hf_favorites"])
    if "hf_favorites_position" in data:
        try:
            settings["hf_favorites_position"] = max(0, int(data["hf_favorites_position"]))
        except (TypeError, ValueError):
            pass
    if "onboarding_tour_seen" in data:
        settings["onboarding_tour_seen"] = bool(data["onboarding_tour_seen"])
    if "card_order_tiebreak" in data:
        raw = data["card_order_tiebreak"]
        if isinstance(raw, list):
            settings["card_order_tiebreak"] = [str(x) for x in raw]
    # Second dashboard tab (v4.58) -- one *_page key per sentinel, plus
    # dvswitch_page and the editable tab label. See config.py's own
    # DEFAULT_SETTINGS comment for why these are grouped as one block
    # rather than interleaved next to each sibling *_position handler.
    for _page_key in (
        "fleet_status_page", "fleet_activity_page", "asl_favorites_page", "hf_conditions_page",
        "band_plan_page", "license_quiz_page", "wspr_activity_page",
        "digipi_page", "big_clock_page", "notifications_page",
        "satellites_page", "flights_overhead_page", "recent_contacts_page",
        "qso_stats_page", "top_activity_page", "pota_page",
        "hf_favorites_page", "rig_panel_page", "dvswitch_page", "qrz_quick_log_page",
        "beacons_page", "repeaters_page", "sstv_page", "hotspot_health_page", "my_signal_page",
        "shortwave_page", "cw_copy_page",
    ):
        if _page_key in data:
            try:
                page_val = int(data[_page_key])
                if page_val in (1, 2):
                    settings[_page_key] = page_val
            except (TypeError, ValueError):
                pass
    if "dashboard2_name" in data:
        settings["dashboard2_name"] = str(data["dashboard2_name"]).strip() or "Dashboard 2"
    if "hamalert_enabled" in data:
        settings["hamalert_enabled"] = bool(data["hamalert_enabled"])
    if "hamalert_username" in data:
        settings["hamalert_username"] = data["hamalert_username"].strip()
    if "hamalert_password" in data:
        settings["hamalert_password"] = data["hamalert_password"]
    if "hamalert_position" in data:
        try:
            settings["hamalert_position"] = max(0, int(data["hamalert_position"]))
        except (TypeError, ValueError):
            pass
    if "notifications_position" in data:
        try:
            settings["notifications_position"] = max(0, int(data["notifications_position"]))
        except (TypeError, ValueError):
            pass
    if "fleet_alerts_enabled" in data:
        settings["fleet_alerts_enabled"] = bool(data["fleet_alerts_enabled"])
    if "solar_alerts_enabled" in data:
        settings["solar_alerts_enabled"] = bool(data["solar_alerts_enabled"])
    if "brandmeister_alerts_enabled" in data:
        settings["brandmeister_alerts_enabled"] = bool(data["brandmeister_alerts_enabled"])
    if "brandmeister_api_key" in data:
        settings["brandmeister_api_key"] = data["brandmeister_api_key"]
    if "qrz_logbook_enabled" in data:
        settings["qrz_logbook_enabled"] = bool(data["qrz_logbook_enabled"])
    if "qrz_logbook_api_key" in data:
        settings["qrz_logbook_api_key"] = data["qrz_logbook_api_key"].strip()
    if "rbn_enabled" in data:
        settings["rbn_enabled"] = bool(data["rbn_enabled"])
    if "deck_enabled" in data:
        settings["deck_enabled"] = bool(data["deck_enabled"])
    if "deck_companion_url" in data:
        settings["deck_companion_url"] = str(data["deck_companion_url"]).strip()
    if "deck_companion_page" in data:
        try:
            settings["deck_companion_page"] = max(1, min(99, int(data["deck_companion_page"])))
        except (TypeError, ValueError):
            pass
    if "deck_w1aw_band" in data and str(data["deck_w1aw_band"]) in ("160", "80", "40", "20", "17", "15", "10"):
        settings["deck_w1aw_band"] = str(data["deck_w1aw_band"])
    if "rbn_callsign" in data:
        settings["rbn_callsign"] = data["rbn_callsign"].strip().upper()
    if "dxcluster_enabled" in data:
        settings["dxcluster_enabled"] = bool(data["dxcluster_enabled"])
    if "dxcluster_host" in data:
        settings["dxcluster_host"] = data["dxcluster_host"].strip()
    if "dxcluster_callsign" in data:
        settings["dxcluster_callsign"] = data["dxcluster_callsign"].strip().upper()
    # Big Ass Clock / Notifications: independent per-page visibility
    # (v4.70) -- deliberately NOT in config.DEFAULT_SETTINGS, see
    # _card_shown_on_page()'s docstring for why that absence matters.
    if "big_clock_show_p1" in data:
        settings["big_clock_show_p1"] = bool(data["big_clock_show_p1"])
    if "big_clock_show_p2" in data:
        settings["big_clock_show_p2"] = bool(data["big_clock_show_p2"])
    if "notifications_show_p1" in data:
        settings["notifications_show_p1"] = bool(data["notifications_show_p1"])
    if "notifications_show_p2" in data:
        settings["notifications_show_p2"] = bool(data["notifications_show_p2"])
    if "big_clock_position_p2" in data:
        try:
            settings["big_clock_position_p2"] = max(0, int(data["big_clock_position_p2"]))
        except (TypeError, ValueError):
            pass
    if "notifications_position_p2" in data:
        try:
            settings["notifications_position_p2"] = max(0, int(data["notifications_position_p2"]))
        except (TypeError, ValueError):
            pass
    if "push_vapid_contact" in data:
        contact = (data["push_vapid_contact"] or "").strip()
        if contact and not contact.lower().startswith(("mailto:", "http://", "https://")):
            contact = "mailto:" + contact
        settings["push_vapid_contact"] = contact or "mailto:admin@example.com"
    if "control_pin" in data:
        settings["control_pin"] = "".join(ch for ch in str(data["control_pin"]) if ch.isdigit())[:12]
    if "control_trusted_nets" in data:
        settings["control_trusted_nets"] = str(data["control_trusted_nets"]).strip()[:500]
    save_settings(settings)
    _settings_txn.__exit__(None, None, None)
    # Rebuilds below intentionally happen AFTER releasing the lock -- they
    # don't touch settings.json themselves, and some (MQTT reconnect, etc.)
    # can take a moment, which would otherwise hold up every OTHER
    # concurrent /api/settings request for no reason.
    # Rebuild QRZ client if credentials changed
    if "qrz_username" in data or "qrz_password" in data:
        _rebuild_qrz_client()
    if "radioid_enabled" in data:
        monitor.set_radioid_enabled(settings["radioid_enabled"])
    if "aprs_api_key" in data:
        _rebuild_aprs_client()
    if any(k in data for k in ("mqtt_host", "mqtt_port", "mqtt_username", "mqtt_password")):
        _rebuild_mqtt_client()
        _rebuild_rig_panel()  # MQTT on/off changes whether the rig poller needs to run
    if any(k in data for k in ("aprs_msg_callsign", "aprs_msg_to_callsign", "aprs_msg_cooldown_min")):
        _rebuild_aprs_messenger()
    if any(k in data for k in ("aprs_msg_callsign", "aprs_inbox_enabled", "aprs_inbox_backfill", "aprs_api_key")):
        _rebuild_aprs_inbox()
    if any(k in data for k in ("wsjtx_enabled", "wsjtx_port")):
        _rebuild_wsjtx()
    if any(k in data for k in ("hamalert_enabled", "hamalert_username", "hamalert_password")):
        _rebuild_hamalert()
    if "brandmeister_alerts_enabled" in data:
        _rebuild_brandmeister_lh()
    if any(k in data for k in ("qrz_logbook_enabled", "qrz_logbook_api_key")):
        _rebuild_qrz_logbook()
    if any(k in data for k in ("rbn_enabled", "rbn_callsign")):
        _rebuild_rbn()
    if any(k in data for k in ("deck_enabled", "deck_companion_url", "deck_companion_page")):
        _rebuild_deck()
    if any(k in data for k in ("dxcluster_enabled", "dxcluster_host", "dxcluster_callsign")):
        _rebuild_dxcluster()
    if "push_vapid_contact" in data:
        _rebuild_push_client()
    if any(k in data for k in ("rig_control_enabled", "rig_host", "rig_port",
                               "show_rig_panel", "rig_pa_alert_enabled",
                               "rig_pa_alert_pct", "rig_pa_temp_cal",
                               "show_qrz_quick_log")):
        _rebuild_rig_panel()
    if any(k in data for k in ("wfweb_power_enabled", "wfweb_host", "wfweb_port", "wfweb_use_ssl")):
        _rebuild_wfweb_power()
    if any(k in data for k in ("show_sstv", "wfweb_host", "wfweb_port", "wfweb_use_ssl",
                               "sstv_keep", "sstv_quality_gate")):
        _rebuild_sstv()
    if any(k in data for k in ("wfweb_logbook_enabled", "wfweb_host", "wfweb_logbook_rest_port")):
        _rebuild_wfweb_logbook()
    if any(k in data for k in ("show_wfweb_packet", "wfweb_host", "wfweb_port", "wfweb_use_ssl",
                               "wfweb_packet_mode")):
        _rebuild_wfweb_packet()
    if any(k in data for k in ("show_cw_copy", "wfweb_host", "wfweb_port", "wfweb_use_ssl")):
        _rebuild_cw_copy()
    if settings.get("wfweb_station_sync_enabled") and any(
        k in data for k in ("station_grid", "wfweb_station_sync_enabled", "wfweb_host", "wfweb_logbook_rest_port")
    ):
        # Best-effort, fire-and-forget -- a slow/unreachable wfweb must
        # never hold up this settings save. Reads the just-saved values
        # off the local `settings` dict directly (cheaper than a fresh
        # load_settings() call, and the transaction's already been
        # committed by this point, same as every other rebuild trigger
        # in this block).
        threading.Thread(
            target=wfweb_station.push_grid,
            args=(settings.get("wfweb_host", ""), settings.get("wfweb_logbook_rest_port", 8081),
                  settings.get("station_grid", "")),
            daemon=True,
        ).start()
    return jsonify({"ok": True})


# --- web push (Pocket Dash mobile app, PR 3) ---

@app.route("/api/push/config")
def api_push_config():
    """The browser needs the VAPID public key to build its subscription."""
    return jsonify({
        "public_key": push_client.public_key,
        "configured": push_client.configured,
    })

@app.route("/api/push/subscribe", methods=["POST"])
def api_push_subscribe():
    sub = request.json or {}
    if not sub.get("endpoint") or not isinstance(sub.get("keys"), dict):
        return jsonify({"ok": False, "error": "not a valid PushSubscription"}), 400
    storage_mod.add_push_subscription({
        "endpoint": sub["endpoint"],
        "keys": sub["keys"],
        "expirationTime": sub.get("expirationTime"),
    })
    return jsonify({"ok": True})

@app.route("/api/push/unsubscribe", methods=["POST"])
def api_push_unsubscribe():
    endpoint = (request.json or {}).get("endpoint", "")
    storage_mod.remove_push_subscription(endpoint)
    return jsonify({"ok": True})

@app.route("/api/push/test", methods=["POST"])
def api_push_test():
    """Send a test notification to every registered browser, pruning any
    that come back gone (404/410). The real state-transition triggers
    land in PR 4 -- this route just proves the round trip end to end."""
    if not push_client.configured:
        return jsonify({"ok": False, "error": "push not configured on the server"}), 503
    subs = storage_mod.load_push_subscriptions()
    if not subs:
        return jsonify({"ok": True, "sent": 0, "failed": 0, "pruned": 0,
                        "note": "no browsers are subscribed yet"})
    sent, failed, expired = push_client.send_all(subs, {
        "title": "Pocket Dash",
        "body": "Test notification — push is working.",
        "tag": "pocket-dash-test",
        "url": "/mobile",
    })
    for ep in expired:
        storage_mod.remove_push_subscription(ep)
    return jsonify({"ok": True, "sent": sent, "failed": failed, "pruned": len(expired)})

@app.route("/api/notification_prefs", methods=["GET"])
def api_notification_prefs_get():
    """Per-hotspot push prefs (PR 5). Returns only what's actually stored;
    the mobile screen fills in defaults (offline on, call-start off) for
    any hotspot not present here."""
    return jsonify(storage_mod.load_notification_prefs())

@app.route("/api/notification_prefs", methods=["POST"])
def api_notification_prefs_post():
    data = request.json or {}
    hid = (data.get("hotspot_id") or "").strip()
    if not hid:
        return jsonify({"ok": False, "error": "hotspot_id required"}), 400
    patch = {}
    if "offline" in data:
        patch["offline"] = bool(data["offline"])
    if "call_start" in data:
        patch["call_start"] = bool(data["call_start"])
    if "muted_until" in data:
        mu = data["muted_until"]
        try:
            patch["muted_until"] = float(mu) if mu else None
        except (TypeError, ValueError):
            patch["muted_until"] = None
    entry = storage_mod.set_notification_pref(hid, patch)
    return jsonify({"ok": True, "prefs": entry})


# --- pages ---

def _has_dashboard2_content(settings: dict, hotspots: list, cameras: list) -> bool:
    """Whether the "Dashboard 2" tab should even appear -- presence-
    derived (something is actually assigned to page 2), same "no
    separate on/off toggle" reasoning as show_dvswitch elsewhere in this
    app. Checked at every render rather than cached, since it's a handful
    of cheap dict lookups over lists this route already loads."""
    if any(h.get("dashboard_page", 1) == 2 for h in hotspots):
        return True
    for _data_ip, enabled_key, pos_key, *_ in _SENTINEL_DEFS:
        is_enabled = (any(settings.get(k, False) for k in enabled_key)
                      if isinstance(enabled_key, tuple) else settings.get(enabled_key, False))
        # _card_shown_on_page (not _card_primary_page) here specifically --
        # for a duplicatable card shown on BOTH pages, page 2 is a second,
        # additional element (see _PAGE_DUPLICATABLE), not the "primary"
        # _card_primary_page tracks, so this needs the direct per-page
        # check to notice that duplicate at all.
        if is_enabled and _card_shown_on_page(settings, pos_key, 2):
            return True
    if settings.get("show_cameras", False) and any(c.get("page", 1) == 2 for c in cameras):
        return True
    if (settings.get("show_dvswitch", True) and any(h.get("dvswitch_enabled") for h in hotspots)
            and settings.get("dvswitch_page", 1) == 2):
        return True
    return False


@app.route("/")
def dashboard():
    settings = load_settings()
    hotspots = load_hotspots()
    cameras  = load_cameras()
    big_clock_dup_on_p2 = (_card_shown_on_page(settings, "big_clock_position", 1)
                            and _card_shown_on_page(settings, "big_clock_position", 2))
    notifications_dup_on_p2 = (_card_shown_on_page(settings, "notifications_position", 1)
                                and _card_shown_on_page(settings, "notifications_position", 2))
    # Returning-user "what's new" digest (v5.1) -- see config.digest_since()
    # and CLAUDE.md's "first five minutes" entry. A blank last_seen_version
    # (fresh install OR an existing install's first visit after upgrading
    # to this version -- see that settings key's own DEFAULT_SETTINGS
    # comment) means "no known baseline", so nothing is shown; the
    # baseline is just recorded for next time instead. Only writes
    # settings.json when the value is actually changing, not on every
    # single page load once it's already current.
    last_seen_version = settings.get("last_seen_version", "")
    digest_highlights = config.digest_since(last_seen_version)[:5]
    if last_seen_version != config.APP_VERSION:
        with settings_transaction():
            txn_settings = load_settings()
            txn_settings["last_seen_version"] = config.APP_VERSION
            save_settings(txn_settings)
    return render_template("dashboard.html", settings=_with_effective_pages(settings),
                            big_clock_dup_on_p2=big_clock_dup_on_p2,
                            notifications_dup_on_p2=notifications_dup_on_p2,
                            has_dashboard2=_has_dashboard2_content(settings, hotspots, cameras),
                            digest_highlights=digest_highlights)

@app.route("/mobile")
def dashboard_mobile():
    """Lightweight single-column companion view for phones (see
    mobile-dashboard-handoff.md, PR 1). Purely a frontend template --
    it polls the existing /api/data and /api/qsos and owns no backend
    state of its own. The desktop dashboard at "/" is untouched."""
    return render_template("dashboard-mobile.html", settings=load_settings())

@app.route("/sw.js")
def mobile_service_worker():
    """Serve the mobile PWA's service worker from the site root (PR 2).
    A worker served from /static/ could only ever control /static/* --
    serving it here lets its scope cover /mobile. The file itself lives
    at static/sw.js; this route just relocates its URL and sets a
    no-cache header so shell updates are picked up promptly."""
    resp = app.send_static_file("sw.js")
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Cache-Control"] = "no-cache"
    return resp

@app.route("/beta")
def dashboard_beta_redirect():
    """The "instrument panel" reskin (formerly a side-by-side /beta
    alternate, evaluated long enough to be promoted to be THE dashboard
    -- see CLAUDE.md) is just dashboard.html now. Kept as a redirect
    rather than removed outright so any old bookmark/link to /beta still
    lands somewhere real instead of 404ing."""
    return redirect("/")

@app.route("/api/favorites", methods=["GET"])
def api_favorites_get():
    return jsonify(load_favorites())

@app.route("/api/favorites", methods=["POST"])
def api_favorites_post():
    """Accept full list of favorites and overwrite."""
    data = request.json or []
    # Normalise: uppercase callsigns, strip whitespace
    cleaned = [
        {"call": f["call"].upper().strip(), "label": f.get("label", "").strip()}
        for f in data if f.get("call", "").strip()
    ]
    save_favorites(cleaned)
    return jsonify({"ok": True})

@app.route("/api/asl_favorites", methods=["GET"])
def api_asl_favorites_get():
    return jsonify(load_asl_favorites())

@app.route("/api/asl_favorites", methods=["POST"])
def api_asl_favorites_post():
    """Accept full list of ASL favorite node numbers and overwrite --
    distinct from the callsign favorites above. Preserves pinned/pinned_at
    (see storage.load_asl_favorites()'s docstring) -- this route is the
    active, frequent write path (every pin toggle/add/remove from the
    redesigned card or drawer goes through it), so dropping those fields
    here would wipe a just-set pin the moment it's saved, not just leave
    it for the read-side migration to backfill later."""
    data = request.json or []
    cleaned = []
    for f in data:
        node = f.get("node", "").strip()
        if not node.isdigit():
            continue
        entry = {"node": node, "label": f.get("label", "").strip()}
        if "pinned" in f:
            entry["pinned"] = bool(f["pinned"])
        try:
            entry["pinned_at"] = float(f.get("pinned_at", 0))
        except (TypeError, ValueError):
            entry["pinned_at"] = 0
        cleaned.append(entry)
    save_asl_favorites(cleaned)
    return jsonify({"ok": True})

@app.route("/api/asl_favorite_stats")
def api_asl_favorite_stats():
    """Per-favorite live stats (Active status, Web-Transceiver flag, Rx%,
    LCnt, recently_active) from stats.allstarlink.org for the ASL Control
    sidebar -- accepts ?nodes=27339,29332,... and returns one
    AslStatsClient.favorite_stats() result per node, cached server-side
    (see that method's docstring for why it prefers this app's own
    SSH-sourced keyed status over the stats API's own unreliable one)."""
    nodes = [n.strip() for n in request.args.get("nodes", "").split(",") if n.strip().isdigit()]
    return jsonify({n: asl_stats_client.favorite_stats(n) for n in nodes})

@app.route("/api/bm_tg_favorites", methods=["GET"])
def api_bm_tg_favorites_get():
    return jsonify(load_bm_tg_favorites())

@app.route("/api/bm_tg_favorites", methods=["POST"])
def api_bm_tg_favorites_post():
    """Accept full list of Brandmeister talkgroup quick-link favorites and
    overwrite -- same shape/overwrite convention as ASL favorites above,
    distinct list entirely (tg+slot, not a node number)."""
    data = request.json or []
    cleaned = []
    for f in data:
        tg = str(f.get("tg", "")).strip()
        slot = str(f.get("slot", "")).strip()
        if tg.isdigit() and slot in ("1", "2"):
            cleaned.append({"tg": tg, "slot": slot, "label": f.get("label", "").strip()})
    save_bm_tg_favorites(cleaned)
    return jsonify({"ok": True})

def _ircddb_favorites_for_display():
    """Split each stored favorite's single 'reflector' string (e.g.
    "REF030 C") into name/module for setup.html's two-input Reflector
    Favorites rows -- see dashboard.html's buildDstarAddr()/splitDstarAddr()
    for why every D-STAR address entry point is two fields, not one
    free-text field (ircDDBGateway itself does zero reformatting of what
    it's sent, so getting the single space in exactly the right spot was
    previously entirely on whoever typed it). Storage/API shape stays the
    single combined string; this split is purely for this one template."""
    display = []
    for f in load_ircddb_favorites():
        reflector = f.get("reflector", "") or ""
        idx = reflector.rfind(" ")
        if idx >= 0:
            name, module = reflector[:idx].strip(), reflector[idx + 1:].strip()
        else:
            name, module = reflector, ""
        display.append({"name": name, "module": module, "label": f.get("label", "")})
    return display

@app.route("/api/ircddb_favorites", methods=["GET"])
def api_ircddb_favorites_get():
    return jsonify(load_ircddb_favorites())

@app.route("/api/ircddb_favorites", methods=["POST"])
def api_ircddb_favorites_post():
    """Accept full list of D-STAR reflector quick-link favorites and
    overwrite -- same shape/overwrite convention as the Brandmeister
    talkgroup favorites above."""
    data = request.json or []
    cleaned = []
    for f in data:
        reflector = str(f.get("reflector", "")).strip().upper()
        if reflector:
            cleaned.append({"reflector": reflector, "label": f.get("label", "").strip()})
    save_ircddb_favorites(cleaned)
    return jsonify({"ok": True})

# Canonical declaration order for every "extra card" sentinel -- must
# match dashboard.html's renderCards() sentinels.push() order exactly
# (cameras last in both places). Used only to compute overflow_sentinels
# below; the inline (interleaved-with-hotspots) rendering in setup.html
# still reads settings directly and isn't affected by this list.
_SENTINEL_DEFS = [
    ("__fleet_status__", "show_fleet_status", "fleet_status_position", "📋", "Hotspot Status", "one-line-per-hotspot status list"),
    ("__fleet_activity__", "show_fleet_activity", "fleet_activity_position", "📊", "Hotspot Activity", "metrics card"),
    ("__asl_favorites__", "show_asl_favorites", "asl_favorites_position", "📻", "ASL Favorites", "control card"),
    ("__hf_conditions__", "show_hf_conditions", "hf_conditions_position", "☀️", "HF Conditions", "propagation card"),
    ("__band_plan__", "show_band_plan", "band_plan_position", "📻", "Band Plan", "reference card"),
    ("__license_quiz__", "show_license_quiz", "license_quiz_position", "🎓", "License Quiz", "practice card"),
    ("__wspr_activity__", "show_wspr_activity", "wspr_activity_position", "📶", "Band Activity", "WSPR activity card"),
    ("__digipi__", "digipi_enabled", "digipi_position", "📡", "DigiPi", "APRS/Direwolf card"),
    ("__big_clock__", "show_big_clock", "big_clock_position", "🕐", "Big Ass Clock", "clock card"),
    ("__notifications__", ("aprs_inbox_enabled", "hamalert_enabled", "fleet_alerts_enabled", "solar_alerts_enabled", "brandmeister_alerts_enabled", "qrz_logbook_enabled", "rig_pa_alert_enabled", "sat_alerts_enabled"), "notifications_position", "🔔", "Notifications", "APRS + HamAlert inbox card"),
    ("__satellites__", "show_satellites", "satellites_position", "🛰️", "Satellites", "pass prediction card"),
    ("__flights_overhead__", "show_flights_overhead", "flights_overhead_position", "✈️", "Flights Overhead", "nearby aircraft card"),
    ("__recent_contacts__", "show_recent_contacts", "recent_contacts_position", "📻", "Recent Contacts", "logged QSO card"),
    ("__qso_stats__", "show_qso_stats", "qso_stats_position", "📈", "QSO Stats", "logbook summary card"),
    ("__top_activity__", "show_top_activity", "top_activity_position", "🏆", "Top 5 Activity", "fleet callsign activity ranking card"),
    ("__pota__", "show_pota", "pota_position", "🏕️", "POTA", "hunter + spots card"),
    ("__hf_favorites__", "show_hf_favorites", "hf_favorites_position", "📻", "HF Favorites", "tap-to-tune memory card"),
    ("__rig_panel__", "show_rig_panel", "rig_panel_position", "📻", "Rig Panel", "live rig front-panel card"),
    ("__qrz_quick_log__", "show_qrz_quick_log", "qrz_quick_log_position", "📝", "Quick Log", "rig-panel-driven QRZ logging card"),
    ("__beacons__", "show_beacons", "beacons_position", "📡", "Beacons", "NCDXF/IARU beacon ladder card"),
    ("__repeaters__", "show_repeaters", "repeaters_position", "🗼", "Repeaters", "nearby repeater directory card"),
    ("__shortwave__", "show_shortwave", "shortwave_position", "📻", "Shortwave", "broadcasts you're likely to hear card"),
    ("__my_signal__", "show_my_signal", "my_signal_position", "📶", "My Signal", "where your signal is heard card"),
    ("__hotspot_health__", "show_hotspot_health", "hotspot_health_position", "🩺", "Hotspot Health", "uptime, temperature and reboots card"),
    ("__sstv__", "show_sstv", "sstv_position", "🖼️", "SSTV", "last decoded SSTV image card"),
    ("__wfweb_packet__", "show_wfweb_packet", "wfweb_packet_position", "📦", "Packet Monitor", "wfweb AX.25/APRS decode card"),
    ("__cw_copy__", "show_cw_copy", "cw_copy_position", "🔤", "CW Copy", "Morse decoded from wfweb audio card"),
]

_CAMERA_TYPE_LABELS = {"rtsp": "RTSP", "wyze": "Wyze", "bambu_a1": "Bambu A1"}


def _sentinel_page_key(pos_key: str) -> str:
    """Derives a sentinel's *_page settings key from its existing
    *_position key (e.g. "fleet_activity_position" ->
    "fleet_activity_page") rather than adding a 7th field to every
    _SENTINEL_DEFS tuple -- every pos_key in that list ends in
    "_position" by construction, confirmed by inspection, so this is a
    safe, mechanical derivation, not a guess."""
    return pos_key[: -len("_position")] + "_page" if pos_key.endswith("_position") else pos_key + "_page"


# Two cards (Big Ass Clock, Notifications) can show on BOTH dashboard
# pages at once (v4.70) -- everything else still lives on exactly one
# page. Maps each duplicatable card's *_position key to its settings
# base name (used to build <base>_show_p1/<base>_show_p2).
_PAGE_DUPLICATABLE = {"big_clock_position": "big_clock", "notifications_position": "notifications"}


def _card_shown_on_page(settings: dict, pos_key: str, page: int) -> bool:
    """Whether a sentinel should render on the given page. For a
    duplicatable card, this checks its independent <base>_show_p1/_p2
    booleans -- but ONLY once the user has actually saved one of them at
    least once. Until then it falls back to the ORIGINAL single
    <base>_page value untouched, so an existing install's placement is
    preserved exactly, with zero migration step needed.

    This fallback relies on big_clock_show_p1/_p2 and
    notifications_show_p1/_p2 being deliberately ABSENT from
    config.DEFAULT_SETTINGS -- that absence is what makes "key in
    settings" a reliable one-time signal for "has this ever been
    explicitly saved", the same trick storage.load_settings() already
    uses (onboarding_tour_seen) to tell a fresh install apart from an
    upgrading one. Don't add these two keys to DEFAULT_SETTINGS without
    re-deriving this whole fallback.
    """
    base = _PAGE_DUPLICATABLE.get(pos_key)
    if base is None:
        return settings.get(_sentinel_page_key(pos_key), 1) == page
    p1_key, p2_key = f"{base}_show_p1", f"{base}_show_p2"
    if p1_key in settings or p2_key in settings:
        return settings.get(p1_key if page == 1 else p2_key, False)
    return settings.get(_sentinel_page_key(pos_key), 1) == page


def _card_primary_page(settings: dict, pos_key: str) -> "int | None":
    """Which page a sentinel's own EXISTING single position/order field
    applies to -- for a non-duplicatable card this is just its *_page
    value (unchanged). For a duplicatable card shown on both pages, page
    1 is always the "primary" (the second page's copy is a separate,
    additional element handled outside this function entirely -- see
    dashboard.html's *_DUP_ON_P2 consts) so the existing single position
    field keeps a single, unambiguous meaning. None means "shown on
    neither page" (both flags off)."""
    base = _PAGE_DUPLICATABLE.get(pos_key)
    if base is None:
        return settings.get(_sentinel_page_key(pos_key), 1)
    if _card_shown_on_page(settings, pos_key, 1):
        return 1
    if _card_shown_on_page(settings, pos_key, 2):
        return 2
    return None


def _with_effective_pages(settings: dict) -> dict:
    """A shallow copy of settings with big_clock_page/notifications_page
    overridden to their computed PRIMARY page (_card_primary_page)
    whenever the new independent per-page toggles are in play. Every
    OTHER template read of these two legacy keys (dashboard.html's
    BIG_CLOCK_PAGE/NOTIFICATIONS_PAGE consts, setup.html's interleaved-
    position placement inside the Cards drag board) stays correct
    without any of those call sites needing to know the new toggles
    exist at all -- they just keep reading the same key they always
    have. A card shown on neither page keeps its raw stored value here
    (harmless either way, since nothing renders it regardless)."""
    out = dict(settings)
    for pos_key, page_key in (("big_clock_position", "big_clock_page"),
                              ("notifications_position", "notifications_page")):
        primary = _card_primary_page(settings, pos_key)
        if primary is not None:
            out[page_key] = primary
    return out


def _card_has_p2_duplicate(settings: dict, pos_key: str) -> bool:
    """Whether a duplicatable card's SECOND, distinct row (its page-2
    copy) genuinely exists as its own separate entity -- true only when
    it's shown on page 2 AND the primary itself is NOT already on page 2
    (the ordinary single-page case already covers that with its own row,
    via _card_primary_page -- this must not add a second, redundant
    entry for the same card in that case)."""
    return (_card_shown_on_page(settings, pos_key, 2)
            and _card_primary_page(settings, pos_key) != 2)


def _overflow_sentinels(settings: dict, hotspots: list, cameras: list, page: int = 1) -> list:
    """Enabled cards/cameras whose saved position is at or past the end
    of THIS PAGE's hotspot list, sorted by that position value with an
    explicit tiebreak (settings.card_order_tiebreak, falling back to
    _SENTINEL_DEFS' own declared order for anything not in that list).

    Second dashboard tab (v4.58) -- every sentinel/camera has its own
    *_page (default 1), so `page` filters BOTH which hotspots count
    toward "the end of the list" (only same-page hotspots) AND which
    sentinels/cameras are even considered. The *_position value and the
    shared card_order_tiebreak list are reused UNCHANGED for whichever
    page a card is on -- a page-2 card's tiebreak entry is simply never
    compared against a page-1 card's, since this function only ever
    sorts items that already passed the same page filter. Page 1's
    behavior is byte-for-byte identical to before this feature existed
    for any install where nothing has been moved to page 2 (every
    *_page default is 1), by construction.

    A card's *_position field only ever records "how many hotspot rows
    precede this card" -- confirmed live that this is a genuine, deeper
    bug than it first looked: two or more cards dragged to sit on the
    SAME side of every hotspot (extremely common -- e.g. "all after the
    last hotspot" with only 1-2 real hotspots configured) compute the
    IDENTICAL saved position no matter what relative order they were
    actually dragged into, because "count of preceding hotspots" is
    genuinely all that number can represent. A first fix (sorting
    correctly by that position value instead of always using fixed
    template order) only helped when two cards' saved positions actually
    differed -- it did nothing for this same-boundary case, which is why
    "APRS Messages always renders first" persisted even after that fix:
    with only 1-2 hotspots, APRS Messages and several other enabled cards
    all save the exact same position, and the earliest-declared one
    (APRS Messages, per _SENTINEL_DEFS) always wins that tie regardless
    of how many times you drag-and-save. The real fix is
    card_order_tiebreak -- an explicit list of "__key__" ids in last-
    dragged order, populated by setup.html's saveCardOrder(), used here
    purely as a secondary sort key. Empty by default, which preserves
    today's exact _SENTINEL_DEFS-order fallback for anything the user
    hasn't explicitly reordered relative to a same-boundary sibling yet.
    """
    page_hotspots = [h for h in hotspots if h.get("dashboard_page", 1) == page]
    hotspot_count = len(page_hotspots)
    tiebreak = settings.get("card_order_tiebreak", []) or []
    items = []
    for data_ip, enabled_key, pos_key, icon, name, meta in _SENTINEL_DEFS:
        # enabled_key is a tuple for a card backed by more than one
        # independent integration (e.g. Notifications = APRS inbox OR
        # HamAlert) -- enabled if ANY of them is, not all.
        if isinstance(enabled_key, tuple):
            is_enabled = any(settings.get(k, False) for k in enabled_key)
        else:
            is_enabled = settings.get(enabled_key, False)
        if not is_enabled:
            continue
        if _card_primary_page(settings, pos_key) != page:
            continue
        pos = settings.get(pos_key, 0)
        if pos >= hotspot_count:
            items.append({"data_ip": data_ip, "icon": icon, "name": name, "meta": meta, "pos": pos})
    if settings.get("show_cameras", False):
        for cam in cameras:
            if cam.get("page", 1) != page:
                continue
            pos = cam.get("position", 0)
            if pos >= hotspot_count:
                type_label = _CAMERA_TYPE_LABELS.get(cam.get("type"), cam.get("type"))
                items.append({
                    "data_ip": f"__camera__{cam['id']}", "icon": "📷", "name": cam["name"],
                    "meta": f"camera · {type_label}", "pos": pos,
                })
    # DVSwitch card (v3.99) -- ONE consolidated card covering every
    # DVSwitch-enabled ASL3 hotspot via its own "Show:" node picker, not
    # one card per hotspot (that was the original v3.66 shape -- see
    # CLAUDE.md for why it was collapsed). Shown when ANY hotspot has
    # dvswitch_enabled AND the "Show DVSwitch card" toggle is on
    # (show_dvswitch, default True so existing installs with a DVSwitch
    # hotspot are unaffected). The single position lives in settings.json
    # like every other single-instance card above, not per-hotspot.
    if (settings.get("show_dvswitch", True) and any(hs.get("dvswitch_enabled") for hs in hotspots)
            and settings.get("dvswitch_page", 1) == page):
        pos = settings.get("dvswitch_position", 0)
        if pos >= hotspot_count:
            items.append({
                "data_ip": "__dvswitch__", "icon": "📻",
                "name": "DVSwitch", "meta": "DVSwitch card", "pos": pos,
            })

    # Big Ass Clock / Notifications page-2 DUPLICATE (v4.71) -- a second,
    # independently drag-orderable row, distinct from the card's own
    # normal row above. Only ever considered for page 2, and only when
    # that page's copy is genuinely a duplicate (i.e. the primary itself
    # lives on page 1) -- when the primary IS on page 2 already (the
    # ordinary single-page case, including every pre-v4.70 install),
    # its own row above already covers it and this must NOT add a
    # second, redundant entry for the same card.
    if page == 2:
        if settings.get("show_big_clock", False) and _card_has_p2_duplicate(settings, "big_clock_position"):
            pos = settings.get("big_clock_position_p2", 0)
            if pos >= hotspot_count:
                items.append({
                    "data_ip": "__big_clock_p2__", "icon": "🕐",
                    "name": "Big Ass Clock (2nd copy)", "meta": "clock card, page 2 duplicate", "pos": pos,
                })
        notif_enabled = any(settings.get(k, False) for k in (
            "aprs_inbox_enabled", "hamalert_enabled", "fleet_alerts_enabled",
            "solar_alerts_enabled", "brandmeister_alerts_enabled",
            "qrz_logbook_enabled", "rig_pa_alert_enabled", "sat_alerts_enabled"))
        if notif_enabled and _card_has_p2_duplicate(settings, "notifications_position"):
            pos = settings.get("notifications_position_p2", 0)
            if pos >= hotspot_count:
                items.append({
                    "data_ip": "__notifications_p2__", "icon": "🔔",
                    "name": "Notifications (2nd copy)", "meta": "notifications card, page 2 duplicate", "pos": pos,
                })

    def sort_key(it):
        tb_rank = tiebreak.index(it["data_ip"]) if it["data_ip"] in tiebreak else len(tiebreak)
        return (it["pos"], tb_rank)

    items.sort(key=sort_key)
    return items


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        ip   = request.form.get("ip", "").strip()
        # A blank name/ip previously saved a dead entry with no way to
        # delete it -- the delete button posts to /api/delete_hotspot/<ip>,
        # which 404s on an empty ip, permanently stranding the row.
        if not name or not ip:
            return redirect("/setup")
        hotspots    = load_hotspots()
        # Identity is the hotspot's own generated id, not ip (two hotspots
        # CAN share one ip -- two ASL3 radios/node numbers behind one SSH
        # login is a real, confirmed setup). Blank on add-new (no hidden
        # field value yet); the existing hotspot's id on edit. This is why
        # editing IP no longer needs the old orig_ip "match on the pre-edit
        # value" dance -- ip is just an ordinary field now.
        hotspot_id  = request.form.get("id", "").strip() or f"hs-{uuid.uuid4().hex[:10]}"
        new_hotspot = {
            "id":   hotspot_id,
            "name": name,
            "ip":   ip,
            "user": request.form.get("user"),
            "pass": request.form.get("pass"),
            # Checkboxes are only present in form data when checked -- absent
            # means unchecked, not "field not submitted", so this correctly
            # defaults to disabled if the checkbox was unticked.
            "enabled": "enabled" in request.form,
            # Generic across every hotspot type (not just openSPOT4) -- a
            # portable hotspot going offline gets the neutral "away" card
            # treatment instead of the red offline/error one, since not
            # being reachable is expected for something you take mobile,
            # not a problem. Same checkbox convention as "enabled" above.
            "portable": "portable" in request.form,
        }
        lat = request.form.get("lat", "").strip()
        lon = request.form.get("lon", "").strip()
        if lat and lon:
            try:
                new_hotspot["lat"] = float(lat)
                new_hotspot["lon"] = float(lon)
            except ValueError:
                pass
        bm_id = request.form.get("brandmeister_id", "").strip()
        if bm_id:
            new_hotspot["brandmeister_id"] = bm_id
        node_type = request.form.get("type", "wpsd").strip()
        if node_type == "asl3":
            new_hotspot["type"] = "asl3"
            asl_node = request.form.get("asl_node", "").strip()
            # Interpolated into a shell string over SSH (config.build_asl_status_cmd)
            # -- validate digits-only here too, since /setup has no auth.
            if asl_node.isdigit():
                new_hotspot["asl_node"] = asl_node
            # DVSwitch (Analog_Bridge) is an optional add-on many ASL3 nodes
            # don't run -- opt-in, same "absent means off" checkbox
            # convention as "enabled" above, not assumed from asl_node alone.
            new_hotspot["dvswitch_enabled"] = "dvswitch_enabled" in request.form
            # DVSwitch card only -- one or more Analog_Bridge instance ports
            # (multi-bridge is a real, confirmed setup, addressed by port via
            # /tmp/ABInfo_<port>.json -- see CLAUDE.md). Free-text, comma/
            # newline separated, same convention as openspot4_extra_pass
            # below; re-validated digits-only here since these are
            # interpolated into a shell string over SSH
            # (config.build_asl_status_cmd) and /setup has no auth.
            raw_ports = request.form.get("dvswitch_ports", "")
            ports = [p.strip() for p in re.split(r"[,\n]+", raw_ports) if p.strip().isdigit()]
            if ports:
                new_hotspot["dvswitch_ports"] = ",".join(ports)
            # Optional override for the card title's link -- defaults to the
            # bare IP (see renderCards()'s cardNameHref) when blank. Scheme
            # restricted to http(s) so a stray "javascript:" value can't
            # become a click-to-run XSS vector -- this app's own /setup has
            # no auth, so this is real defense-in-depth, not theoretical.
            card_url = request.form.get("card_url", "").strip()
            if card_url and re.match(r"^https?://", card_url, re.IGNORECASE):
                new_hotspot["card_url"] = card_url
            # Optional override for WHICH sa818-menu-saved config file this
            # hotspot's frequency/tone reading comes from -- see
            # config.build_sa818_conf_cmd()'s docstring for why (two
            # physical SA818 modules on one box, one SSH login, would
            # otherwise both read the same default /etc/sa818.conf and
            # report identical frequencies for two different radios).
            # Blank means the default path. Re-validated the same
            # shell-interpolated-over-SSH way as asl_node/dvswitch_ports
            # above; an invalid value is silently dropped rather than
            # saved, same posture as card_url's scheme check.
            sa818_conf_path = request.form.get("sa818_conf_path", "").strip()
            if sa818_conf_path and re.match(config.SA818_CONF_PATH_PATTERN, sa818_conf_path):
                new_hotspot["sa818_conf_path"] = sa818_conf_path
            # Receiver meter + RX/TX (see asl_audio.py) -- opt-in, same
            # "absent means off" checkbox convention as dvswitch_enabled
            # above. Nothing to provision on the node; a non-SimpleUSB
            # node just leaves the worker retrying with backoff.
            new_hotspot["audio_meter_enabled"] = "audio_meter_enabled" in request.form
        elif node_type == "openspot4":
            new_hotspot["type"] = "openspot4"
            # "pass" (already set unconditionally above) is the primary
            # password; "user" is stored but unused (no SSH/login-user
            # concept for openSPOT4). openspot4_extra_pass holds any other
            # config profiles' passwords (one per line) -- each openSPOT4
            # profile can have its own separate password, confirmed live,
            # so openspot.py tries all of these in order at login time.
            extra_pass = request.form.get("openspot4_extra_pass", "")
            if extra_pass.strip():
                new_hotspot["openspot4_extra_pass"] = extra_pass
        else:
            # ircDDBGateway remote control (D-STAR reflector link/unlink) --
            # WPSD-only, see ircddbgateway.py's module docstring for the
            # wire protocol. Opt-in, same "absent means off" checkbox
            # convention as dvswitch_enabled/audio_meter_enabled above.
            new_hotspot["ircddb_enabled"] = "ircddb_enabled" in request.form
            ircddb_port = request.form.get("ircddb_port", "").strip()
            if ircddb_port.isdigit():
                new_hotspot["ircddb_port"] = int(ircddb_port)
            ircddb_password = request.form.get("ircddb_password", "")
            if ircddb_password:
                new_hotspot["ircddb_password"] = ircddb_password
            # ircDDBGateway's own configured repeater callsign
            # (repeaterCall1 in /etc/ircddbgateway) -- 8-char D-STAR
            # format, often but not always the plain callsign, so this is
            # per-hotspot rather than assumed.
            ircddb_callsign = request.form.get("ircddb_callsign", "").strip().upper()
            if ircddb_callsign:
                new_hotspot["ircddb_callsign"] = ircddb_callsign
            # YSF/P25/NXDN "currently linked reflector" read-only display --
            # WPSD-only, see config.py's YSF_*/P25_NXDN_* constants for the
            # log-tail parsing this backs. Opt-in per mode (a hotspot might
            # run any subset of the three), same "absent means off"
            # checkbox convention as dvswitch_enabled/ircddb_enabled above.
            new_hotspot["ysf_status_enabled"]  = "ysf_status_enabled" in request.form
            new_hotspot["p25_status_enabled"]  = "p25_status_enabled" in request.form
            new_hotspot["nxdn_status_enabled"] = "nxdn_status_enabled" in request.form
            new_hotspot["m17_status_enabled"]  = "m17_status_enabled" in request.form
        # Replace in place at its EXISTING index when editing -- a plain
        # filter-out-then-append (the previous approach) always moved the
        # edited hotspot to the end of the list, which /api/data's own
        # ordering reads straight from, so editing any hotspot's settings
        # silently reordered it to last on the dashboard every time. Only
        # a genuinely NEW hotspot (no existing index) goes at the end.
        existing_idx = next((i for i, h in enumerate(hotspots) if h.get("id") == hotspot_id), None)
        if existing_idx is not None:
            # dashboard_page (v4.58) is only ever SET via the Cards tab's
            # drag board, never a field on this form -- carry it forward
            # from the existing stored entry so editing any OTHER field
            # through this full-form POST doesn't silently reset which
            # dashboard tab this hotspot is on. This is the same class of
            # gap CLAUDE.md already documents for dvswitch_position on
            # this exact route (a fresh rebuild drops anything not
            # explicitly carried forward) -- fixed here rather than
            # repeated, not left to accumulate a second instance of it.
            if "dashboard_page" in hotspots[existing_idx]:
                new_hotspot["dashboard_page"] = hotspots[existing_idx]["dashboard_page"]
            hotspots[existing_idx] = new_hotspot
        else:
            hotspots.append(new_hotspot)
        save_hotspots(hotspots)
        if mqtt_pub.enabled:
            mqtt_pub.set_hotspots(hotspots)
        openspot_manager.reconcile(hotspots)
        audio_manager.reconcile(hotspots)
        return redirect("/setup")
    setup_hotspots = load_hotspots()
    setup_settings = load_settings()
    setup_cameras  = load_cameras()
    return render_template("setup.html", hotspots=setup_hotspots,
                           control_nets_default=config.CONTROL_TRUSTED_NETS_DEFAULT,
                           settings=_with_effective_pages(setup_settings), favorites=load_favorites(),
                           big_clock_p1=_card_shown_on_page(setup_settings, "big_clock_position", 1),
                           big_clock_p2=_card_shown_on_page(setup_settings, "big_clock_position", 2),
                           notifications_p1=_card_shown_on_page(setup_settings, "notifications_position", 1),
                           notifications_p2=_card_shown_on_page(setup_settings, "notifications_position", 2),
                           big_clock_has_p2_dup=_card_has_p2_duplicate(setup_settings, "big_clock_position"),
                           notifications_has_p2_dup=_card_has_p2_duplicate(setup_settings, "notifications_position"),
                           cameras=setup_cameras, asl_favorites=load_asl_favorites(),
                           bm_tg_favorites=load_bm_tg_favorites(),
                           ircddb_favorites=_ircddb_favorites_for_display(),
                           can_power_control=HOST_CAN_POWER_CONTROL,
                           host_is_standalone=HOST_IS_STANDALONE,
                           overflow_sentinels=_overflow_sentinels(setup_settings, setup_hotspots, setup_cameras, page=1),
                           overflow_sentinels_page2=_overflow_sentinels(setup_settings, setup_hotspots, setup_cameras, page=2),
                           app_version=config.APP_VERSION, app_codename=config.APP_CODENAME)

@app.route("/api/hotspot_config/<hotspot_id>")
def api_hotspot_config(hotspot_id):
    """Raw stored hotspot config (including SSH/admin credentials) for the
    card drawer's Settings block -- /api/data deliberately excludes
    credentials from the live-polled snapshot (a 3s poll every open
    browser tab reads from is the wrong place for plaintext SSH
    passwords), so the drawer fetches this separately, once, right when
    it opens, the same way setup.html's edit form already gets these
    values server-rendered into the page."""
    hotspot = next((h for h in load_hotspots() if h.get("id") == hotspot_id), None)
    if hotspot is None:
        return jsonify({"error": "not found"}), 404
    return jsonify(hotspot)

@app.route("/api/update_hotspot", methods=["POST"])
def api_update_hotspot():
    """JSON per-field upsert for the card drawer's instant-save Settings
    block -- same validation rules as /setup's form POST handler above
    (kept in sync manually -- if you touch one, check the other), but
    returns JSON instead of a redirect, and merges onto the EXISTING
    stored hotspot dict rather than rebuilding one from scratch. That
    merge matters: the drawer's per-field auto-save fires far more often
    than the full Settings form's one-shot Save, and rebuilding fresh each
    time would silently wipe any field the drawer doesn't expose every
    single time a user edits so much as their SSH password."""
    data = request.json or {}
    name = (data.get("name") or "").strip()
    ip   = (data.get("ip") or "").strip()
    if not name or not ip:
        return jsonify({"ok": False, "message": "Name and IP are required"}), 400

    hotspots   = load_hotspots()
    # Identity is the hotspot's id, not ip -- this route only ever edits an
    # EXISTING hotspot (the drawer's Settings block), so id always arrives
    # in the payload (currentHotspotConfig.id, client-side). A missing id
    # shouldn't happen in practice, but falls back to a fresh one (creates
    # a new entry) rather than a 400 -- same degrade-gracefully posture as
    # the rest of this route.
    hotspot_id = (data.get("id") or "").strip() or f"hs-{uuid.uuid4().hex[:10]}"
    existing   = next((h for h in hotspots if h.get("id") == hotspot_id), None)
    hotspot    = dict(existing) if existing else {}

    hotspot["id"]   = hotspot_id
    hotspot["name"] = name
    hotspot["ip"]   = ip
    hotspot["user"] = data.get("user", hotspot.get("user"))
    hotspot["pass"] = data.get("pass", hotspot.get("pass"))
    # Same "absent means unchecked" convention as /setup's form handler,
    # just expressed as an explicit JSON bool instead of form-field presence.
    hotspot["enabled"] = bool(data.get("enabled", hotspot.get("enabled", True)))
    hotspot["portable"] = bool(data.get("portable", hotspot.get("portable", False)))

    lat, lon = data.get("lat"), data.get("lon")
    if lat not in (None, "") and lon not in (None, ""):
        try:
            hotspot["lat"] = float(lat)
            hotspot["lon"] = float(lon)
        except (TypeError, ValueError):
            pass

    bm_id = (data.get("brandmeister_id") or "").strip()
    if bm_id:
        hotspot["brandmeister_id"] = bm_id
    else:
        hotspot.pop("brandmeister_id", None)

    # type isn't editable from this drawer (only full Settings can change
    # it) -- always forwarded from the already-loaded config, never reset.
    node_type = (data.get("type") or hotspot.get("type", "wpsd")).strip()
    hotspot["type"] = node_type
    if node_type == "asl3":
        asl_node = (data.get("asl_node") or "").strip()
        # Interpolated into a shell string over SSH (config.build_asl_status_cmd)
        # -- validate digits-only here too, same as /setup.
        if asl_node.isdigit():
            hotspot["asl_node"] = asl_node
        else:
            hotspot.pop("asl_node", None)
        hotspot["dvswitch_enabled"] = bool(data.get("dvswitch_enabled", hotspot.get("dvswitch_enabled", False)))
        raw_ports = data.get("dvswitch_ports", "") or ""
        ports = [p.strip() for p in re.split(r"[,\n]+", raw_ports) if p.strip().isdigit()]
        if ports:
            hotspot["dvswitch_ports"] = ",".join(ports)
        else:
            hotspot.pop("dvswitch_ports", None)
        card_url = (data.get("card_url") or "").strip()
        if card_url and re.match(r"^https?://", card_url, re.IGNORECASE):
            hotspot["card_url"] = card_url
        else:
            hotspot.pop("card_url", None)
        # Which sa818-menu-saved config file this hotspot's frequency
        # reading comes from -- see config.build_sa818_conf_cmd()'s
        # docstring. Same re-validation as /setup's form handler.
        sa818_conf_path = (data.get("sa818_conf_path") or "").strip()
        if sa818_conf_path and re.match(config.SA818_CONF_PATH_PATTERN, sa818_conf_path):
            hotspot["sa818_conf_path"] = sa818_conf_path
        else:
            hotspot.pop("sa818_conf_path", None)
        hotspot["audio_meter_enabled"] = bool(
            data.get("audio_meter_enabled", hotspot.get("audio_meter_enabled", False))
        )
    elif node_type == "openspot4":
        extra_pass = data.get("openspot4_extra_pass", "") or ""
        if extra_pass.strip():
            hotspot["openspot4_extra_pass"] = extra_pass
        else:
            hotspot.pop("openspot4_extra_pass", None)
    else:
        # ircDDBGateway remote control -- WPSD-only, same validation rules
        # as /setup's form handler above (kept in sync manually).
        hotspot["ircddb_enabled"] = bool(data.get("ircddb_enabled", hotspot.get("ircddb_enabled", False)))
        ircddb_port = str(data.get("ircddb_port", "")).strip()
        if ircddb_port.isdigit():
            hotspot["ircddb_port"] = int(ircddb_port)
        else:
            hotspot.pop("ircddb_port", None)
        ircddb_password = data.get("ircddb_password", "")
        if ircddb_password is not None and ircddb_password != "":
            hotspot["ircddb_password"] = ircddb_password
        else:
            hotspot.pop("ircddb_password", None)
        ircddb_callsign = (data.get("ircddb_callsign") or "").strip().upper()
        if ircddb_callsign:
            hotspot["ircddb_callsign"] = ircddb_callsign
        else:
            hotspot.pop("ircddb_callsign", None)
        # YSF/P25/NXDN reflector status -- WPSD-only, same validation rules
        # as /setup's form handler above (kept in sync manually).
        hotspot["ysf_status_enabled"] = bool(
            data.get("ysf_status_enabled", hotspot.get("ysf_status_enabled", False))
        )
        hotspot["p25_status_enabled"] = bool(
            data.get("p25_status_enabled", hotspot.get("p25_status_enabled", False))
        )
        hotspot["nxdn_status_enabled"] = bool(
            data.get("nxdn_status_enabled", hotspot.get("nxdn_status_enabled", False))
        )
        hotspot["m17_status_enabled"] = bool(
            data.get("m17_status_enabled", hotspot.get("m17_status_enabled", False))
        )

    # Replace in place at its EXISTING index -- this route only ever edits
    # an existing hotspot (see the docstring above), and every field
    # auto-saves on its own blur/toggle, so a filter-out-then-append here
    # would move the card to the end of the dashboard on nearly every
    # single edit. Same fix as /setup's POST handler above.
    existing_idx = next((i for i, h in enumerate(hotspots) if h.get("id") == hotspot_id), None)
    if existing_idx is not None:
        hotspots[existing_idx] = hotspot
    else:
        hotspots.append(hotspot)
    save_hotspots(hotspots)
    if mqtt_pub.enabled:
        mqtt_pub.set_hotspots(hotspots)
    openspot_manager.reconcile(hotspots)
    audio_manager.reconcile(hotspots)
    return jsonify({"ok": True, "hotspot": hotspot})

@app.route("/api/host_stats")
def api_host_stats():
    # dashboard_uptime_seconds also lives on /api/activity's response (used
    # by the Fleet Activity card, which is only fetched when that card is
    # enabled) -- also included here since THIS endpoint is polled
    # unconditionally regardless of settings, which the Quick Settings
    # drawer's own uptime row relies on to always have a value.
    data = host_stats.snapshot()
    data["dashboard_uptime_seconds"] = time.time() - START_TIME
    return jsonify(data)

def _run_power_command(cmd: list[str]) -> tuple[bool, str]:
    """Run a reboot/poweroff command, waiting briefly to catch an immediate
    failure (e.g. polkit denial) without blocking on a real reboot -- which
    takes several seconds and kills this process anyway, so a successful
    call never actually finishes communicate() within the timeout."""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            _, stderr = proc.communicate(timeout=2)
            if proc.returncode not in (0, None):
                return False, (stderr or "").strip() or f"{cmd[0]} exited with code {proc.returncode}"
        except subprocess.TimeoutExpired:
            pass  # still running after 2s -- the system is very likely actually going down
        return True, "OK"
    except Exception as e:
        return False, str(e)

@app.route("/api/host_reboot", methods=["POST"])
def host_reboot():
    """Reboot the machine running the dashboard itself -- only enabled on a
    standalone install on real Raspberry Pi hardware (HOST_CAN_POWER_CONTROL).
    Uses `systemctl reboot` (talks to systemd over D-Bus) rather than `sudo`,
    since the service runs with NoNewPrivileges=yes, which blocks sudo/setuid
    entirely regardless of sudoers config. Needs a polkit rule granting the
    service user the org.freedesktop.login1.reboot action (see install.sh/
    update.sh and README.md's "Host power control" section) -- a headless
    systemd service has no active session, so default polkit policy would
    otherwise deny it."""
    if not HOST_CAN_POWER_CONTROL:
        return jsonify({"success": False, "message": "Not available on this deployment"}), 403
    blocked = _control_gate()
    if blocked:
        return blocked
    ok, message = _run_power_command(["systemctl", "reboot"])
    return jsonify({"success": ok, "message": "Rebooting now" if ok else message})

@app.route("/api/host_poweroff", methods=["POST"])
def host_poweroff():
    """Power off the machine running the dashboard itself -- same mechanism
    and polkit requirement as host_reboot(). One-way: stays off until
    someone physically restores power."""
    if not HOST_CAN_POWER_CONTROL:
        return jsonify({"success": False, "message": "Not available on this deployment"}), 403
    blocked = _control_gate()
    if blocked:
        return blocked
    ok, message = _run_power_command(["systemctl", "poweroff"])
    return jsonify({"success": ok, "message": "Powering off now" if ok else message})

@app.route("/api/activity_patterns")
def api_activity_patterns():
    """Activity patterns heatmap data (Hotspot Activity card's drawer and
    Pocket Dash's Activity patterns screen) -- see
    storage_activity.hourly_patterns()."""
    return jsonify(storage_activity.hourly_patterns())

_ICS_TZ_RE = re.compile(r"^(UTC|[A-Za-z]+(?:/[A-Za-z0-9_+\-]+){1,2})$")

def _ics_escape(text: str) -> str:
    """RFC 5545 TEXT escaping: backslash, semicolon, comma, newline."""
    return (text.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
                .replace("\r", "").replace("\n", "\\n"))

@app.route("/api/net_reminder.ics")
def api_net_reminder_ics():
    """A weekly repeating calendar event for a regular net the Activity
    patterns heatmap found -- a standard .ics file any calendar app
    (phone or desktop) imports, with a 15-minute alert. The browser picks
    the date of the next occurrence and its own IANA time zone; the event
    is written in that zone (TZID) so it follows daylight-saving changes."""
    date = request.args.get("date", "")
    tz = request.args.get("tz", "UTC")
    try:
        hour = int(request.args.get("hour", ""))
        datetime.datetime.strptime(date, "%Y%m%d")
    except ValueError:
        return "Bad date or hour", 400
    if not (0 <= hour <= 23) or not _ICS_TZ_RE.match(tz):
        return "Bad hour or time zone", 400
    title = (request.args.get("title") or "Net").strip()[:120]
    desc = (request.args.get("desc") or "").strip()[:400]
    start = f"{date}T{hour:02d}0000"
    end_dt = datetime.datetime.strptime(start, "%Y%m%dT%H%M%S") + datetime.timedelta(hours=1)
    end = end_dt.strftime("%Y%m%dT%H%M%S")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if tz == "UTC":
        dtstart, dtend = f"DTSTART:{start}Z", f"DTEND:{end}Z"
    else:
        dtstart, dtend = f"DTSTART;TZID={tz}:{start}", f"DTEND;TZID={tz}:{end}"
    lines = [
        "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//W1ZLA Hotspot Dashboard//Net reminder//EN",
        "CALSCALE:GREGORIAN", "METHOD:PUBLISH", "BEGIN:VEVENT",
        f"UID:{uuid.uuid4()}@hotspot-dashboard", f"DTSTAMP:{stamp}", dtstart, dtend,
        "RRULE:FREQ=WEEKLY", f"SUMMARY:{_ics_escape(title)}",
    ]
    if desc:
        lines.append(f"DESCRIPTION:{_ics_escape(desc)}")
    lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{_ics_escape(title)}",
              "TRIGGER:-PT15M", "END:VALARM", "END:VEVENT", "END:VCALENDAR"]
    body = "\r\n".join(lines) + "\r\n"
    return Response(body, mimetype="text/calendar",
                    headers={"Content-Disposition": 'attachment; filename="net-reminder.ics"'})

@app.route("/api/activity")
def api_activity():
    default_hours    = load_settings().get("fleet_activity_hours", 12)
    default_interval = config.FLEET_ACTIVITY_HOUR_OPTIONS.get(default_hours, 15)
    hours            = request.args.get("hours", default=default_hours, type=int)
    interval_minutes = request.args.get("interval_minutes", default=default_interval, type=int)
    rank_by          = request.args.get("rank_by", default="count")
    result   = storage_activity.query_activity(hours=hours, interval_minutes=interval_minutes)
    hotspots = load_hotspots()
    snap     = monitor.snapshot()
    hotspots_online = sum(
        1 for h in hotspots if snap.get(h["id"], {}).get("status") != "Offline"
    )
    return jsonify({
        "buckets":                 result["buckets"],
        "mode_breakdown":          result["mode_breakdown"],
        "hotspots_online":         hotspots_online,
        "hotspots_total":          len(hotspots),
        "last_activity":           result["last_activity"],
        "dashboard_uptime_seconds": time.time() - START_TIME,
        "top_targets":             storage_activity.top_targets(hours=hours, limit=5, rank_by=rank_by),
    })

@app.route("/api/weather")
def api_weather():
    settings = load_settings()
    data = wx.get(settings.get("weather_location", ""),
                  settings.get("weather_unit", "F"))
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/hf_conditions")
def api_hf_conditions():
    data = hf_conditions.get()
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/wspr_activity")
def api_wspr_activity():
    """Live WSPR spot-count sparklines for the Band Activity card, within
    RADIUS_METERS of settings' station_grid -- see wspr_activity.py.
    503 covers both "no grid configured" and "fetch failed", same as
    every other integration's degrade-gracefully pattern."""
    station_grid = load_settings().get("station_grid", "")
    data = wspr_activity.get(station_grid)
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/flights")
def api_flights():
    """Live nearby-aircraft feed for the Flights Overhead card, within
    flights.py's own fixed RADIUS_KM of settings' station_grid -- see
    flights.py. 503 covers both "no grid configured" and "fetch failed",
    same degrade-gracefully pattern as every other integration."""
    station_grid = load_settings().get("station_grid", "")
    data = flights_client.get(station_grid)
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/flight_route")
def api_flight_route():
    """On-demand aircraft type/registration + flight route lookup for
    the Flights Overhead card's detail drawer -- see adsbdb.py.
    Deliberately fetched per-aircraft, on drawer open, not bundled into
    /api/flights' own list response -- most listed aircraft are never
    clicked into, so there's no reason to look up route data for all of
    them every poll. icao24 is required; callsign is optional but
    substantially improves route-match accuracy (adsbdb keys routes by
    callsign, not airframe)."""
    icao24 = request.args.get("icao24", "")
    callsign = request.args.get("callsign")
    data = adsbdb_client.lookup(icao24, callsign)
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/aurora")
def api_aurora():
    """Live NOAA OVATION aurora-oval overlay for the Live map's optional
    "Aurora oval" layer -- see aurora.py."""
    data = aurora_client.get()
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/pota_spots")
def api_pota_spots():
    """Live Parks on the Air activator spots for the Live map's optional
    "POTA spots" layer -- see pota.py. No per-user config needed, unlike
    most other overlays here."""
    data = pota_client.get()
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

_MI_PER_KM = 0.621371

def _haversine_bearing(lat1, lon1, lat2, lon2):
    """(distance in miles, initial bearing in degrees 0-360) from point 1
    to point 2. Plain great-circle math -- the POTA card only needs a
    rough '560 mi NW' per spot, not survey precision."""
    r1, r2 = math.radians(lat1), math.radians(lat2)
    dlon = math.radians(lon2 - lon1)
    dlat = r2 - r1
    a = math.sin(dlat / 2) ** 2 + math.cos(r1) * math.cos(r2) * math.sin(dlon / 2) ** 2
    dist_km = 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    y = math.sin(dlon) * math.cos(r2)
    x = math.cos(r1) * math.sin(r2) - math.sin(r1) * math.cos(r2) * math.cos(dlon)
    brg = (math.degrees(math.atan2(y, x)) + 360) % 360
    return dist_km * _MI_PER_KM, brg

@app.route("/api/pota")
def api_pota():
    """The POTA card: the same activator spot feed as /api/pota_spots,
    enriched with distance/bearing from the station grid and a
    `new_to_you` flag (a park not in your logged QSOs' POTA refs nor your
    recent POTA hunts), plus your POTA hunter profile for the card's
    drawer. `pota_callsign` (Settings -> Integrations) is a plain
    callsign, not a credential -- every api.pota.app endpoint used is
    public. Blank callsign still returns the spot list; it just can't
    fill the hunter block or flag new-to-you parks from recent hunts."""
    settings = load_settings()
    call = settings.get("pota_callsign", "").strip().upper()
    spots_data = pota_client.get()
    if spots_data is None:
        return jsonify({"error": "unavailable"}), 503

    hunter = pota_client.hunter(call) if call else None

    # "Parks you've already worked" = POTA refs on your logged QSOs +
    # every park in your recent POTA hunts from the profile.
    worked = set()
    for q in load_qsos():
        for ref in (q.get("pota_refs") or []):
            worked.add(str(ref).upper())
    if hunter:
        for h in hunter.get("recent_hunts", []):
            if h.get("reference"):
                worked.add(str(h["reference"]).upper())

    qth = grid_to_latlon(settings.get("station_grid", ""))
    out = []
    for s in spots_data.get("spots", []):
        row = dict(s)
        ref = (s.get("reference") or "").upper()
        row["new_to_you"] = bool(ref) and ref not in worked
        if qth is not None and s.get("lat") is not None and s.get("lon") is not None:
            dist_mi, brg = _haversine_bearing(qth[0], qth[1], s["lat"], s["lon"])
            row["dist_mi"] = round(dist_mi)
            row["bearing"] = round(brg)
        else:
            row["dist_mi"] = None
            row["bearing"] = None
        out.append(row)

    # Rig-control status for the card's tap-to-tune chips (see rigctl.py).
    # Cached ~20s inside the client, so most 20s POTA polls are a no-op.
    rig = _rig_status_block(settings)

    return jsonify({
        "spots": out,
        "fetched_at": spots_data.get("fetched_at"),
        "callsign": call or None,
        "has_callsign": bool(call),
        "worked_count": len(worked),
        "qth_lat": qth[0] if qth is not None else None,
        "qth_lon": qth[1] if qth is not None else None,
        "hunter": hunter,
        "rig": rig,
    })

def _rig_status_block(settings: dict):
    """The `rig` object served on /api/pota and /api/hf_favorites -- the
    rigctld reachability probe (cached ~20s in rig_client) plus the
    shared send-mode flag. None when rig control is turned off."""
    if not settings.get("rig_control_enabled"):
        return None
    rig = rig_client.status(settings.get("rig_host", ""), settings.get("rig_port", 4532))
    rig["send_mode"] = bool(settings.get("rig_send_mode", True))
    return rig

@app.route("/api/shortwave")
def api_shortwave():
    """Shortwave card: HFCC + EiBi broadcast schedules (see shortwave.py),
    what's on now / starting soon / pirates / time signals, each scored
    for how likely it is to be heard at settings.station_grid. The HF
    Conditions card's cached band ratings feed the score when available."""
    settings = load_settings()
    qth = grid_to_latlon(settings.get("station_grid", ""))
    report = shortwave_client.report(qth, hf_conditions.get())
    if report is None:
        return jsonify({"error": "Shortwave schedules are unavailable right now"}), 503
    report["qth_set"] = qth is not None
    report["rig"] = _rig_status_block(settings)
    return jsonify(report)

@app.route("/api/shortwave/rig")
def api_shortwave_rig():
    """The rig's current frequency, for the Shortwave card's "you're on
    this one" highlight -- polled every 2 s, so it has to be cheap and
    fresh. In order: wfweb's native reading (wfweb's rigctld answered 0 Hz
    on the IC-7300MK2 before wfweb 0.9.4, see /api/rig_panel), the Rig
    Panel poller's live snapshot when that's running (1 s cadence), then
    our own rigctld read cached for only 2 s -- rig_client.status()'s
    20 s cache made a hand-turned dial take up to ~25 s to show up."""
    settings = load_settings()
    if not settings.get("rig_control_enabled"):
        return jsonify({"freq_hz": None, "source": None})
    wp = wfweb_power_client.status()
    if wp.get("connected") and wp.get("freq_hz"):
        return jsonify({"freq_hz": wp["freq_hz"], "source": "wfweb"})
    snap = rig_panel_poller.snapshot()
    if snap.get("reachable") and snap.get("freq_hz"):
        return jsonify({"freq_hz": snap["freq_hz"], "source": "rig_panel"})
    now = time.time()
    cached = _SW_RIG_CACHE.get("v")
    if cached and now - cached[0] < 2:
        freq = cached[1]
    else:
        st = rig_client.status(settings.get("rig_host", ""), settings.get("rig_port", 4532), force=True)
        freq = (st.get("freq_hz") if st.get("reachable") else None) or None
        _SW_RIG_CACHE["v"] = (now, freq)
    return jsonify({"freq_hz": freq, "source": "rigctld" if freq else None})


_SW_RIG_CACHE = {}

@app.route("/api/shortwave/schedule")
def api_shortwave_schedule():
    """Every broadcast aimed at North America, for the Shortwave drawer's
    All stations tab."""
    rows = shortwave_client.schedule()
    if rows is None:
        return jsonify({"error": "Shortwave schedules are unavailable right now"}), 503
    return jsonify({"schedule": rows})

@app.route("/api/shortwave/heard", methods=["POST"])
def api_shortwave_heard():
    """Mark (or un-mark, undo=true) a broadcast as heard; heard stations
    score higher next time. Stored in shortwave_heard.json."""
    data = request.json or {}
    station = str(data.get("station") or "").strip()[:120]
    try:
        khz = float(data.get("khz"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "khz required"}), 400
    if not station:
        return jsonify({"ok": False, "message": "station required"}), 400
    count = shortwave_client.mark_heard(khz, station, undo=bool(data.get("undo")))
    if count is None:
        return jsonify({"ok": False, "message": "Couldn't save that"}), 500
    return jsonify({"ok": True, "count": count})

@app.route("/api/repeaters")
def api_repeaters():
    """Nearby Repeaters card: hearham.com's cached worldwide directory
    (see repeaters.py), filtered to settings.repeaters_radius_mi around
    settings.station_grid -- same _haversine_bearing()/rig-status-block
    reuse as /api/pota above, not a second implementation of either."""
    settings = load_settings()
    qth = grid_to_latlon(settings.get("station_grid", ""))
    if qth is None:
        return jsonify({"error": "station_grid not set", "repeaters": []}), 503
    all_rows = repeater_client.get()
    if all_rows is None:
        return jsonify({"error": "unavailable"}), 503

    radius_mi = settings.get("repeaters_radius_mi", 50)
    out = []
    for r in all_rows:
        if not r.get("operational", True):
            continue
        lat, lon = r.get("latitude"), r.get("longitude")
        if lat is None or lon is None:
            continue
        dist_mi, brg = _haversine_bearing(qth[0], qth[1], lat, lon)
        if dist_mi > radius_mi:
            continue
        row = dict(r)
        row["dist_mi"] = round(dist_mi, 1)
        row["bearing"] = round(brg)
        out.append(row)
    out.sort(key=lambda r: r["dist_mi"])

    return jsonify({
        "repeaters": out,
        "radius_mi": radius_mi,
        "rig": _rig_status_block(settings),
    })



# ---- Pocket Dash "Nearby": relative to the PHONE's position, not the station -----------------
import nearby as _nearby
bm_directory = _nearby.BrandmeisterDirectory()
asl_directory = _nearby.AslDirectory()
NEARBY_MAX_RADIUS_MI = 250


def _nearby_point():
    """(lat, lon, label) from ?lat=&lon= (a phone's GPS or a typed location), else the
    station grid; (None, None, None) if neither is usable."""
    try:
        lat, lon = float(request.args["lat"]), float(request.args["lon"])
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon, "given"
    except (KeyError, TypeError, ValueError):
        pass
    qth = grid_to_latlon(load_settings().get("station_grid", ""))
    return (qth[0], qth[1], "station grid") if qth else (None, None, None)


def _nearby_radius():
    try:
        return max(1.0, min(float(request.args.get("radius", 25)), NEARBY_MAX_RADIUS_MI))
    except (TypeError, ValueError):
        return 25.0


@app.route("/api/nearby/repeaters")
def api_nearby_repeaters():
    """Repeaters around a point (?lat=&lon=&radius= miles, default the station grid / 25 mi),
    nearest first, from the same directory as the Nearby Repeaters card. ?mode=FM,DMR,...
    limits by mode; ?only=asl keeps only repeaters that advertise an AllStar node AND could be
    matched to a node number (see nearby.match_asl_node). Capped at 100 rows."""
    lat, lon, src = _nearby_point()
    if lat is None:
        return jsonify({"error": "no location", "repeaters": []}), 400
    rows = repeater_client.get()
    if rows is None:
        return jsonify({"error": "unavailable", "repeaters": []}), 503
    radius = _nearby_radius()
    modes = {m.strip().upper() for m in request.args.get("mode", "").split(",") if m.strip()}
    only_asl = request.args.get("only") == "asl"
    near = []
    for r in rows:
        if not r.get("operational", True) or r.get("latitude") is None or r.get("longitude") is None:
            continue
        if modes and (r.get("mode") or "").upper() not in modes:
            continue
        if only_asl and (r.get("group") or "").lower() != "allstar":
            continue
        d, b = _haversine_bearing(lat, lon, r["latitude"], r["longitude"])
        if d <= radius:
            near.append((d, b, r))
    near.sort(key=lambda t: t[0])
    asl_db = asl_directory.by_call() if any((r.get("group") or "").lower() == "allstar" for _, _, r in near[:400]) else None
    out, seen_nodes = [], set()
    for d, b, r in near[:400]:
        row = dict(r)
        row["dist_mi"], row["bearing"] = round(d, 1), round(b)
        if asl_db is not None and (r.get("group") or "").lower() == "allstar":
            hit = _nearby.match_asl_node(asl_db, r.get("callsign"), r.get("frequency_hz"))
            if hit:
                row["asl_node"], row["asl_location"] = hit[0], hit[2]
        if only_asl:
            if not row.get("asl_node") or row["asl_node"] in seen_nodes:
                continue                              # one row per node (a node can list several rows)
            seen_nodes.add(row["asl_node"])
        out.append(row)
        if len(out) >= 100:
            break
    return jsonify({"repeaters": out, "radius_mi": radius, "point": {"lat": lat, "lon": lon, "source": src},
                    "rig_control": bool(load_settings().get("rig_control_enabled"))})


@app.route("/api/nearby/dmr")
def api_nearby_dmr():
    """Brandmeister DMR repeaters around a point (see nearby.py), nearest first, capped at 60.
    Static talkgroups are fetched per repeater on demand via /api/nearby/dmr_talkgroups."""
    lat, lon, src = _nearby_point()
    if lat is None:
        return jsonify({"error": "no location", "repeaters": []}), 400
    rows = bm_directory.repeaters()
    if rows is None:
        return jsonify({"error": "unavailable", "repeaters": []}), 503
    radius = _nearby_radius()
    near = []
    for r in rows:
        d, b = _haversine_bearing(lat, lon, r["lat"], r["lng"])
        if d <= radius:
            near.append((d, b, r))
    near.sort(key=lambda t: t[0])
    out = []
    for d, b, r in near[:60]:
        row = dict(r)
        row["dist_mi"], row["bearing"] = round(d, 1), round(b)
        out.append(row)
    return jsonify({"repeaters": out, "radius_mi": radius, "point": {"lat": lat, "lon": lon, "source": src}})


@app.route("/api/nearby/dmr_talkgroups/<int:device_id>")
def api_nearby_dmr_talkgroups(device_id):
    tgs = bm_directory.talkgroups(device_id)
    if tgs is None:
        return jsonify({"error": "unavailable", "talkgroups": []}), 503
    return jsonify({"talkgroups": tgs})


_HF_BAND_LO, _HF_BAND_HI = 5_250_000, 5_450_000  # 60m -- channelized, not in wsjtx._BAND_EDGES

def _hf_band_of(hz: int) -> str:
    b = freq_to_band(int(hz))
    if b:
        return b
    return "60m" if _HF_BAND_LO <= hz <= _HF_BAND_HI else ""

def _hf_fav_out(favs: list) -> list:
    """Normalize stored favorites for the frontend -- adds `mhz` (string)
    and `band`, both derived, so the card never has to recompute them."""
    out = []
    for f in favs:
        try:
            hz = int(f["freq_hz"])
        except (KeyError, TypeError, ValueError):
            continue
        out.append({
            "id": f.get("id") or uuid.uuid4().hex[:10],
            "freq_hz": hz,
            "mhz": f"{hz / 1e6:.4f}".rstrip("0").rstrip("."),
            "label": str(f.get("label") or f"{hz / 1e6:.3f} MHz")[:60],
            "mode": f.get("mode") if f.get("mode") in config.HF_FAVORITE_MODES else "USB",
            "band": _hf_band_of(hz),
        })
    return out

@app.route("/api/hf_favorites")
def api_hf_favorites():
    """The HF Favorites card: the tap-to-tune memory list (seeded from
    config.HF_FAVORITE_DEFAULTS on first run, then user-editable) plus
    the same `rig` reachability block /api/pota carries. See rigctl.py /
    storage.load_hf_favorites()."""
    settings = load_settings()
    return jsonify({
        "favorites": _hf_fav_out(load_hf_favorites()),
        "rig": _rig_status_block(settings),
    })

@app.route("/api/hf_favorites", methods=["POST"])
def api_hf_favorites_post():
    """Full-list replace of the HF favorites (same shape as
    /api/asl_favorites). Every entry is validated: freq_hz must land in
    an amateur HF/6m band, mode must be one of config.HF_FAVORITE_MODES,
    label is trimmed to 60 chars. Bad entries are dropped, not rejected
    wholesale -- the card always sends its full current list."""
    data = request.json or {}
    if data.get("restore_defaults"):
        # Re-add any curated default the user has since deleted (matched
        # on freq+mode), keeping their own entries and order untouched.
        favs = load_hf_favorites()
        have = {(int(f["freq_hz"]), f.get("mode")) for f in favs if str(f.get("freq_hz", "")).lstrip("-").isdigit()}
        for hz, label, mode in config.HF_FAVORITE_DEFAULTS:
            if (hz, mode) not in have:
                favs.append({"id": uuid.uuid4().hex[:10], "freq_hz": hz, "label": label, "mode": mode})
        save_hf_favorites(favs)
        return jsonify({"ok": True, "favorites": _hf_fav_out(favs)})
    rows = data.get("favorites")
    if not isinstance(rows, list):
        return jsonify({"ok": False, "error": "expected a favorites list"}), 400
    cleaned = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        try:
            hz = int(r.get("freq_hz"))
        except (TypeError, ValueError):
            continue
        if not _hf_band_of(hz):
            continue
        mode = r.get("mode") if r.get("mode") in config.HF_FAVORITE_MODES else "USB"
        label = str(r.get("label") or "").strip()[:60] or f"{hz / 1e6:.3f} MHz"
        cleaned.append({
            "id": str(r.get("id") or "").strip() or uuid.uuid4().hex[:10],
            "freq_hz": hz, "label": label, "mode": mode,
        })
    save_hf_favorites(cleaned)
    return jsonify({"ok": True, "favorites": _hf_fav_out(cleaned)})

@app.route("/api/rig_tune", methods=["POST"])
def api_rig_tune():
    """Tap-to-tune from the POTA card: point a Hamlib rigctld server
    (WFView's built-in one, or a standalone rigctld) at the clicked
    spot's frequency, and optionally its mode. Short-lived connection --
    see rigctl.py."""
    blocked = _control_gate()
    if blocked:
        return blocked
    settings = load_settings()
    if not settings.get("rig_control_enabled"):
        return jsonify({"ok": False, "message": "Rig control is turned off"}), 400
    sstv_controller.note_activity("tune")   # someone is using the rig: SSTV yields / idle clock resets
    data = request.json or {}
    ok, message = rig_client.tune(
        settings.get("rig_host", ""),
        settings.get("rig_port", 4532),
        data.get("freq_hz"),
        (data.get("mode") or "") if settings.get("rig_send_mode", True) else "",
    )
    return jsonify({"ok": ok, "message": message})

@app.route("/api/test_rigctl", methods=["POST"])
def test_rigctl():
    """Test reachability of a Hamlib rigctld server for the Settings
    'Test connection' button -- see rigctl.py."""
    data = request.json or {}
    ok, message = rig_client.test(data.get("host", ""), data.get("port") or 4532)
    return jsonify({"success": ok, "message": message})

@app.route("/api/rig_panel")
def api_rig_panel():
    """Live rig state for the Rig Panel card + the Operating Timeline in
    its drawer -- the persistent rigctld poller's latest snapshot, temp
    history and band/mode segments. See rig_panel.py.

    When wfweb's own native WebSocket connection (see wfweb_power.py) is
    enabled and connected, its frequency/mode/VFO -- read directly from
    wfweb's own rig cache -- override rigctld's answer for those same
    three fields. Confirmed live (2026-09) against a real wfweb +
    IC-7300MK2 setup that this is a real fix, not a nice-to-have: wfweb's
    OWN rigctld compatibility bridge answered a flatly wrong literal
    "0.000000" for frequency and "UNKNOWN"/"None" for mode/VFO on this
    rig, while wfweb's own web UI (built on this same native protocol)
    showed the correct live frequency/mode the whole time. Only applied
    on top of an already-reachable rigctld snapshot -- this doesn't
    change how a fully unreachable rigctld server is handled."""
    snap = rig_panel_poller.snapshot()
    if snap.get("reachable"):
        wp = wfweb_power_client.status()
        if wp.get("connected"):
            if wp.get("freq_hz"):
                snap["freq_hz"] = wp["freq_hz"]
                snap["band"] = freq_to_band(wp["freq_hz"]) or snap.get("band")
            if wp.get("mode"):
                snap["mode"] = wp["mode"]
            if wp.get("vfo"):
                snap["vfo"] = "B" if wp["vfo"].upper().endswith("B") else "A"
    return jsonify(snap)

@app.route("/api/rig_pa_alerts")
def api_rig_pa_alerts():
    """PA-temperature threshold-crossing events for the Notifications
    card's 'rig_pa' source, plus whether the poller is currently
    connected (for the source pill's dot). See rig_panel.py."""
    return jsonify(rig_panel_poller.pa_alert_status())

@app.route("/api/wfweb_power")
def api_wfweb_power():
    """Live wfweb-native power/LAN status for the Rig Panel card's
    Power On/Off + LAN control -- a completely separate WebSocket
    connection from the rigctld poller above. See wfweb_power.py."""
    return jsonify(wfweb_power_client.status())

@app.route("/api/wfweb_power_action", methods=["POST"])
def api_wfweb_power_action():
    """Power on/off or LAN disconnect/reconnect via wfweb's own native
    WebSocket protocol -- see wfweb_power.py."""
    blocked = _control_gate()
    if blocked:
        return blocked
    settings = load_settings()
    if not settings.get("wfweb_power_enabled"):
        return jsonify({"ok": False, "message": "wfweb power control is turned off"}), 400
    sstv_controller.note_activity("other")
    data = request.json or {}
    actions = {
        "power_on": (lambda: wfweb_power_client.set_power(True), "Power-on sent"),
        "power_off": (lambda: wfweb_power_client.set_power(False), "Power-off sent"),
        "disconnect_lan": (lambda: wfweb_power_client.disconnect_lan(), "LAN disconnect sent"),
        "reconnect_lan": (lambda: wfweb_power_client.reconnect_lan(), "LAN reconnect sent"),
    }
    entry = actions.get(data.get("action"))
    if entry is None:
        return jsonify({"ok": False, "message": "Unknown action"}), 400
    fn, ok_message = entry
    ok, err = fn()
    return jsonify({"ok": ok, "message": ok_message if ok else err})

@app.route("/api/test_wfweb_power", methods=["POST"])
def test_wfweb_power():
    """Test reachability of wfweb's own native WebSocket for the
    Settings 'Test connection' button -- see wfweb_power.py."""
    data = request.json or {}
    ok, message = WfwebPowerClient.test_connection(
        data.get("host", ""), data.get("port") or 8080, data.get("use_ssl", True),
    )
    return jsonify({"success": ok, "message": message})

@app.route("/api/wfweb_memories")
def api_wfweb_memories():
    """List the rig's own memory channels for the HF Favorites drawer's
    "wfweb Memories" tab -- a live scan over wfweb's WebSocket, not a
    REST snapshot (wfweb's REST endpoint only returns whatever's already
    cached, which can be empty/stale if no client has scanned recently
    -- see wfweb_memory.py's own docstring). Read-only, no
    _control_gate() needed. `gated: true` (not an `error`) is the
    "wfweb isn't configured at all" case the drawer's own gate screen
    keys off -- distinct from a real connection failure, which comes
    back as a normal error string instead."""
    settings = load_settings()
    host = (settings.get("wfweb_host") or "").strip()
    if not host:
        return jsonify({"ok": False, "gated": True, "memories": [], "error": None})
    port = settings.get("wfweb_port", 8080)
    use_ssl = settings.get("wfweb_use_ssl", True)
    try:
        start = max(1, min(999, int(request.args.get("start", 1))))
        end = max(start, min(999, int(request.args.get("end", 99))))
    except (TypeError, ValueError):
        start, end = 1, 99
    memories, err = WfwebMemoryClient.list_memories(host, port, use_ssl, start=start, end=end)
    return jsonify({"ok": err is None, "memories": memories, "error": err})

@app.route("/api/wfweb_memory_action", methods=["POST"])
def api_wfweb_memory_action():
    """Write/rename/clear/recall one of the rig's own memory channels
    over wfweb's own WebSocket -- see wfweb_memory.py. Every action here
    reaches the real radio, so it goes through the same _control_gate()
    every other rig-affecting route in this app uses."""
    blocked = _control_gate()
    if blocked:
        return blocked
    settings = load_settings()
    host = (settings.get("wfweb_host") or "").strip()
    if not host:
        return jsonify({"ok": False, "message": "wfweb is not configured (Settings -> Integrations)"}), 400
    port = settings.get("wfweb_port", 8080)
    use_ssl = settings.get("wfweb_use_ssl", True)
    data = request.json or {}
    try:
        channel = int(data.get("channel"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "message": "Invalid channel number"}), 400
    try:
        group = int(data.get("group", 0))
    except (TypeError, ValueError):
        group = 0
    action = data.get("action")
    name = (data.get("name") or "").strip()[:16]  # rig's own MemFormat name field is 16 chars max
    if action == "write":
        mem, err = WfwebMemoryClient.write_memory(host, port, use_ssl, channel, name, group)
        return jsonify({"ok": err is None, "memory": mem, "message": err})
    if action == "rename":
        mem, err = WfwebMemoryClient.rename_memory(host, port, use_ssl, channel, name, group)
        return jsonify({"ok": err is None, "memory": mem, "message": err})
    if action == "clear":
        ok, err = WfwebMemoryClient.clear_memory(host, port, use_ssl, channel, group)
        return jsonify({"ok": ok, "message": err})
    if action == "recall":
        sstv_controller.note_activity("tune")   # recall changes what's on the VFO, same as any other tune action
        ok, err = WfwebMemoryClient.recall_memory(host, port, use_ssl, channel, group)
        return jsonify({"ok": ok, "message": err})
    return jsonify({"ok": False, "message": "Unknown action"}), 400

@app.route("/api/wfweb_packet")
def api_wfweb_packet():
    """Live status + recent decoded AX.25/APRS frames for the Packet
    Monitor card -- see wfweb_packet.py. Read-only (the persistent
    listener itself runs in the background via _rebuild_wfweb_packet())."""
    return jsonify(wfweb_packet_client.status())

@app.route("/api/wfweb_station")
def api_wfweb_station():
    """wfweb's own currently-stored station callsign/grid, for the
    Settings 'wfweb station sync' display -- read-only, see
    wfweb_station.py."""
    settings = load_settings()
    info = wfweb_station.get_station(
        settings.get("wfweb_host", ""), settings.get("wfweb_logbook_rest_port", 8081),
    )
    return jsonify({"ok": info is not None, "station": info})

@app.route("/api/wfweb_station_sync", methods=["POST"])
def api_wfweb_station_sync():
    """Settings 'Sync now' button -- pushes this app's own station_grid
    into wfweb right away instead of waiting for the next settings
    save. See wfweb_station.py -- grid only, callsign is never pushed."""
    settings = load_settings()
    ok, message = wfweb_station.push_grid(
        settings.get("wfweb_host", ""), settings.get("wfweb_logbook_rest_port", 8081),
        settings.get("station_grid", ""),
    )
    return jsonify({"ok": ok, "message": message})

@app.route("/api/sstv")
def api_sstv():
    """Everything the SSTV card and its drawer render: the receiver's
    status (connection, listening, in-progress image, last image, counts),
    the controller's status (standby/active, why, idle countdown) and the
    stored image list. See sstv_rx.py / sstv_controller.py."""
    s = load_settings()
    return jsonify({
        "rx": sstv_receiver.status(),
        "ctl": sstv_controller.status(),
        "images": sstv_receiver.images(),
        "config": {
            "host_set": bool((s.get("wfweb_host") or "").strip()),
            "rig_control": bool(s.get("rig_control_enabled") and (s.get("rig_host") or "").strip()),
            "auto": bool(s.get("sstv_auto_enabled")),
            "idle_minutes": s.get("sstv_idle_minutes", 25),
            "restore": bool(s.get("sstv_restore", True)),
            "quality_gate": bool(s.get("sstv_quality_gate", True)),
            "keep": s.get("sstv_keep", 12),
            "freq_hz": s.get("sstv_freq_hz", 14230000),
            "mode": s.get("sstv_mode", "USB"),
            "frequencies": [dict(f, mode=config.sstv_mode_for(f["freq_hz"])) for f in config.SSTV_FREQUENCIES],
        },
    })

@app.route("/api/sstv/image/<image_id>.png")
def api_sstv_image(image_id):
    """A stored decoded image. The id is validated (hex only) inside
    SstvReceiver.image_file() so it can never name a path outside the
    sstv data directory."""
    path = sstv_receiver.image_file(image_id)
    if not path:
        return jsonify({"error": "not found"}), 404
    return send_file(path, mimetype="image/png", max_age=86400)

@app.route("/api/sstv/preview.png")
def api_sstv_preview():
    """The partially-received image while a transmission is in progress."""
    data = sstv_receiver.preview_png()
    if not data:
        return jsonify({"error": "no preview"}), 404
    return Response(data, mimetype="image/png", headers={"Cache-Control": "no-store"})

@app.route("/api/sstv/rejected.png")
def api_sstv_rejected():
    """The partial picture from the last signal the decoder heard but
    dropped (too weak / noise / lost audio) -- so a rejection can be judged
    by eye instead of taken on faith. See SstvReceiver._count_reject()."""
    path = sstv_receiver.rejected_file()
    if not path:
        return jsonify({"error": "none"}), 404
    return send_file(path, mimetype="image/png", max_age=0)

@app.route("/api/sstv/last_signal.wav")
def api_sstv_last_signal_audio():
    """The audio of the most recent signal the receiver worked on, however it
    ended (picture kept, dropped, interrupted) -- independent of the 'hide
    noise' switch, which decides whether anything is 'rejected' at all."""
    path = sstv_receiver.signal_audio_file()
    if not path:
        return jsonify({"error": "none"}), 404
    return send_file(path, mimetype="audio/wav", as_attachment=True, download_name="sstv_last_signal.wav", max_age=0)

@app.route("/api/sstv/rejected.wav")
def api_sstv_rejected_audio():
    """The audio of the last dropped signal, as a download -- so a loud
    transmission that failed to decode can be replayed offline and the real
    cause found (dropped audio packets? wrong mode? mistuning?) instead of
    guessed at."""
    path = sstv_receiver.rejected_audio_file()
    if not path:
        return jsonify({"error": "none"}), 404
    return send_file(path, mimetype="audio/wav", as_attachment=True, download_name="sstv_rejected.wav", max_age=0)

@app.route("/api/sstv/control", methods=["POST"])
def api_sstv_control():
    """'Listen now' / 'Stop' (which restores the rig's previous frequency
    when that setting is on) / 'Clear' from the SSTV card and drawer."""
    blocked = _control_gate()
    if blocked:
        return blocked
    data = request.json or {}
    action = data.get("action")
    if action == "listen_now":
        ok, message = sstv_controller.listen_now()
    elif action == "stop":
        ok, message = sstv_controller.stop()
    elif action == "clear":
        sstv_receiver.clear_images()
        ok, message = True, "Cleared"
    else:
        return jsonify({"ok": False, "message": "Unknown action"}), 400
    return jsonify({"ok": ok, "message": message})

@app.route("/api/sstv/test_stream", methods=["POST"])
def api_sstv_test_stream():
    """The drawer's 'Test audio stream' button: a fresh one-off wfweb
    connection that reports what audio actually arrives, including the
    missing-first-frame fault described in sstv_rx.py."""
    s = load_settings()
    data = request.json or {}
    ok, message = SstvReceiver.test_stream(
        data.get("host") or s.get("wfweb_host", ""),
        data.get("port") or s.get("wfweb_port", 8080),
        data.get("use_ssl", s.get("wfweb_use_ssl", True)),
    )
    return jsonify({"success": ok, "message": message})

@app.route("/api/cw_copy")
def api_cw_copy():
    """CW Copy card: decoder state + the recent transcript (cw_copy.py)."""
    return jsonify(cw_copy_service.status())

@app.route("/api/cw_copy/clear", methods=["POST"])
def api_cw_copy_clear():
    """The card's Clear button -- empties the transcript for everyone."""
    cw_copy_service.clear()
    return jsonify({"ok": True})

@app.route("/api/wfweb_record.wav")
def api_wfweb_record():
    """TEMPORARY (CW decoder prototype, see cw_decoder.py): record N seconds
    (default 120, max 300) of wfweb's RX audio to a WAV download, over a
    one-off connection like the SSTV 'Test audio stream' button -- so real
    band audio can be run through both DeepCW decoders offline. The browser
    waits the full duration before the download starts."""
    import io
    import wave as _wave
    s = load_settings()
    try:
        seconds = max(5, min(300, int(request.args.get("seconds", 120))))
    except ValueError:
        seconds = 120
    ok, result = SstvReceiver.record_audio(
        s.get("wfweb_host", ""), s.get("wfweb_port", 8080),
        s.get("wfweb_use_ssl", True), seconds)
    if not ok:
        return jsonify({"error": result}), 503
    samples, rate, rig = result
    buf = io.BytesIO()
    with _wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(samples)
    freq = rig.get("freq_hz")
    name = "wfweb_%s_%s_%s.wav" % (
        time.strftime("%Y%m%d-%H%M%S"),
        f"{freq / 1e6:.4f}MHz" if freq else "unknown",
        re.sub(r"[^A-Za-z0-9]", "", rig.get("mode") or "") or "mode")
    buf.seek(0)
    return send_file(buf, mimetype="audio/wav", as_attachment=True,
                     download_name=name, max_age=0)

@app.route("/api/sota_spots")
def api_sota_spots():
    """Live Summits on the Air activator spots for the Live map's optional
    "SOTA spots" layer -- see sota.py. No per-user config needed, same as
    POTA above."""
    data = sota_client.get()
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

@app.route("/api/psk_reporter")
def api_psk_reporter():
    """Live PSK Reporter reception reports for settings.psk_reporter_callsign
    -- see psk_reporter.py. 503 covers both "no callsign configured" and
    "fetch failed", same degrade-gracefully pattern as every other
    integration's route here. Also resolves settings.station_grid to
    qth_lat/qth_lon server-side (reusing grid_to_latlon, same as the ADIF
    importer/wsjtx.py) so the frontend can draw a "heard from here" line
    without needing its own grid-square math."""
    settings = load_settings()
    callsign = settings.get("psk_reporter_callsign", "")
    data = psk_reporter.get(callsign)
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    qth = grid_to_latlon(settings.get("station_grid", ""))
    data = dict(data)
    # The client fetches 60 min for the My Signal card; the map overlay
    # keeps its original 30-minute window.
    cutoff = time.time() - psk_reporter_mod.MAP_WINDOW_SEC
    data["spots"] = [s for s in data.get("spots", []) if s.get("heard_at") is None or s["heard_at"] >= cutoff]
    data["qth_lat"], data["qth_lon"] = qth if qth is not None else (None, None)
    return jsonify(data)

@app.route("/api/my_signal")
def api_my_signal():
    """My Signal card: the last 60 minutes of PSK Reporter reports of
    settings.psk_reporter_callsign, each with distance/bearing from the
    station grid. The card filters to 15/30/60 min itself, so switching
    windows costs no extra request (PSK Reporter rate-limits hard -- the
    shared client caches 10 min)."""
    settings = load_settings()
    callsign = settings.get("psk_reporter_callsign", "").strip().upper()
    if not callsign:
        return jsonify({"configured": False, "spots": []})
    data = psk_reporter.get(callsign)
    qth = grid_to_latlon(settings.get("station_grid", ""))
    spots = []
    for s in (data or {}).get("spots", []):
        s = dict(s)
        if qth is not None and s.get("lat") is not None:
            mi, brg = _haversine_bearing(qth[0], qth[1], s["lat"], s["lon"])
            s["dist_mi"], s["bearing"] = round(mi), round(brg)
        spots.append(s)
    return jsonify({
        "configured": True, "callsign": callsign, "ok": data is not None,
        "fetched_at": (data or {}).get("fetched_at"),
        "qth_lat": qth[0] if qth else None, "qth_lon": qth[1] if qth else None,
        "spots": spots,
    })

@app.route("/api/qsos")
def api_qsos():
    return jsonify(load_qsos())

@app.route("/api/worked")
def api_worked():
    """Worked Before index (worked.py): one entry per base callsign with
    QSO count, bands, confirmed bands and the last few QSOs. Local file
    read only, cached until qsos.json changes."""
    idx = worked_mod.get_index()
    return jsonify({"calls": idx, "count": len(idx)})

def _adif_freq_to_hz(freq_mhz_str) -> "int | None":
    """ADIF's FREQ field is a plain string in MHz (e.g. "14.074000")."""
    if not freq_mhz_str:
        return None
    try:
        return round(float(freq_mhz_str) * 1_000_000)
    except (TypeError, ValueError):
        return None

_POTA_REF_RE = re.compile(r"[A-Z0-9]{1,4}-\d{3,6}", re.IGNORECASE)

def _adif_pota_refs(r: dict) -> "list | None":
    """POTA park reference(s) for one ADIF record, or None. Prefers
    POTA_REF (a real ADIF field, comma-separated for a multi-park hunt),
    falls back to SIG_INFO when SIG is POTA. Returned uppercased with the
    normal `US-1234` shape; anything not matching that shape is dropped."""
    raw = (r.get("POTA_REF") or "").strip()
    if not raw and (r.get("SIG") or "").strip().upper() == "POTA":
        raw = (r.get("SIG_INFO") or "").strip()
    if not raw:
        return None
    refs = [m.group(0).upper() for m in _POTA_REF_RE.finditer(raw)]
    return refs or None

def _adif_datetime_to_epoch(qso_date: str, time_on) -> "float | None":
    """QSO_DATE is YYYYMMDD, TIME_ON is HHMM or HHMMSS -- both UTC per the
    ADIF spec. Returns None (not a guess) if either is missing/malformed,
    so a QSO without a usable timestamp just sorts after every QSO that
    has one, rather than getting a fabricated time."""
    if not qso_date or len(qso_date) != 8:
        return None
    time_on = (time_on or "").strip()
    if len(time_on) == 4:
        time_on += "00"
    elif len(time_on) != 6:
        return None
    try:
        dt = datetime.datetime(
            int(qso_date[0:4]), int(qso_date[4:6]), int(qso_date[6:8]),
            int(time_on[0:2]), int(time_on[2:4]), int(time_on[4:6]),
            tzinfo=datetime.timezone.utc,
        )
        return dt.timestamp()
    except ValueError:
        return None

@app.route("/api/import_adif", methods=["POST"])
def api_import_adif():
    """Parses an uploaded ADIF log and replaces the stored QSO list
    wholesale (no merge/dedupe -- a station worked many times is
    expected). Position resolution: GRIDSQUARE first (direct, no lookup
    needed), falling back to the same QRZ/RadioID/APRS composition every
    other card uses (monitor.lookup_caller_info) when absent. A QSO with
    neither is skipped -- nothing to plot it with. Name/city/state/
    country enrichment always runs this lookup regardless of whether
    GRIDSQUARE gave us a position -- see the comment at the call site.

    Each QSO also gets a "worked from" QTH position, so the map can draw a
    line back to the home station: MY_GRIDSQUARE on that specific record
    takes priority (handles a portable/rover log where the operating
    location changes between QSOs), falling back to settings' station_grid
    otherwise. A QSO with neither gets no qth_lat/qth_lon -- plotted as a
    bare pin, no line, same as before this feature existed."""
    data = request.json or {}
    text = data.get("text", "")
    filename = data.get("filename", "")
    records = parse_adif(text)
    default_qth = grid_to_latlon(load_settings().get("station_grid", ""))

    qsos = []
    for r in records:
        call = (r.get("CALL") or "").strip().upper()
        if not call:
            continue
        grid = (r.get("GRIDSQUARE") or "").strip()
        latlon = grid_to_latlon(grid) if grid else None
        # Always resolve name/city/state/country via QRZ/RadioID, not just
        # when GRIDSQUARE is absent -- ADIF has no city/state fields at
        # all, and in practice most real logs carry GRIDSQUARE but NOT
        # COUNTRY (many logging programs never populate it), so the old
        # "only look up when grid is missing" rule left country/flag
        # blank for nearly every imported QSO, a real reported gap, not a
        # hypothetical. Matches wsjtx.py's live path, which already always
        # enriches regardless of grid. QrzClient.lookup() caches per
        # callsign and short-circuits near-instantly when QRZ isn't
        # configured (QrzClient.enabled), so this stays cheap for a large
        # import when QRZ is off; when QRZ IS configured, repeated
        # callsigns in a real log (common) hit the cache after the first.
        info = monitor.lookup_caller_info(call)
        if latlon is not None:
            lat, lon = latlon
        else:
            lat, lon = info["lat"], info["lon"]
        qrz_name, location = info["name"], info["location"]
        city, state, qrz_country = info["city"], info["state"], info["country"]
        if lat is None or lon is None:
            continue  # can't plot without a position

        my_grid = (r.get("MY_GRIDSQUARE") or "").strip()
        qth = grid_to_latlon(my_grid) if my_grid else None
        if qth is None:
            qth = default_qth
        qth_lat, qth_lon = qth if qth is not None else (None, None)

        qso_date = (r.get("QSO_DATE") or "").strip()
        qsos.append({
            "call": call,
            "band": (r.get("BAND") or "").strip().lower(),
            "mode": (r.get("MODE") or "").strip().upper(),
            "date": qso_date,
            "grid": grid or None,
            "frequency_hz": _adif_freq_to_hz(r.get("FREQ")),
            "lat": lat, "lon": lon,
            "qth_lat": qth_lat, "qth_lon": qth_lon,
            # POTA park reference(s) hunted in this QSO, if the log carries
            # them -- POTA_REF (may be a comma list for a multi-park hunt)
            # or SIG_INFO when SIG=POTA. Used by /api/pota to flag which
            # currently-spotted parks are new to you. Absent for a normal
            # non-POTA QSO.
            "pota_refs": _adif_pota_refs(r),
            # ADIF's own NAME/COUNTRY fields (when the logging software
            # already captured them) take priority over QRZ's -- more
            # likely to reflect what was actually true at QSO time, and
            # doesn't cost an extra lookup for the common case where
            # GRIDSQUARE already gave us a position.
            "name": (r.get("NAME") or "").strip() or qrz_name, "location": location,
            "city": city, "state": state,
            "country": (r.get("COUNTRY") or "").strip() or qrz_country,
            "rst_sent": (r.get("RST_SENT") or "").strip() or None,
            "rst_rcvd": (r.get("RST_RCVD") or "").strip() or None,
            "logged_at": _adif_datetime_to_epoch(qso_date, r.get("TIME_ON")),
        })

    save_qsos(qsos)
    return jsonify({"ok": True, "count": len(qsos), "filename": filename, "qsos": qsos})

@app.route("/api/clear_qsos", methods=["POST"])
def api_clear_qsos():
    save_qsos([])
    return jsonify({"ok": True})

@app.route("/api/wsjtx_status")
def api_wsjtx_status():
    """Lets Settings show whether the WSJT-X UDP listener is actually
    receiving anything, not just whether the toggle is on -- proof of
    life independent of a QSO ever completing (a Heartbeat updates
    last_packet_at too, see wsjtx.py)."""
    return jsonify(wsjtx_listener.status())

@app.route("/api/quiz_question")
def api_quiz_question():
    """One random question from the bundled Technician/General/Extra pool
    (license_quiz.py, ?class=technician|general|extra, default extra for
    backward compat) -- picked server-side rather than shipping a whole
    ~400-600-question pool to the browser, matching every other card's
    small-payload-per-poll pattern. Per-section accuracy stats are tracked
    client-side in localStorage, not here -- this app has no user
    accounts. An unrecognized class value just yields an empty pool
    (license_quiz.random_question() returns None), same 503 as a missing
    pool file -- no separate validation needed."""
    license_class = request.args.get("class", LICENSE_QUIZ_DEFAULT_CLASS)
    q = license_quiz.random_question(license_class, request.args.get("section"))
    if q is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(q)

@app.route("/api/quiz_exam")
def api_quiz_exam():
    """A mock exam for ?class= (see license_quiz.random_exam): the question
    list plus the published pass mark. Answers are checked client-side, same
    as the single-question route."""
    license_class = request.args.get("class", LICENSE_QUIZ_DEFAULT_CLASS)
    exam = license_quiz.random_exam(license_class)
    if not exam:
        return jsonify({"error": "unavailable"}), 503
    return jsonify({"class": license_class, "questions": exam,
                    "pass": _license_exam_pass(license_class), "length": len(exam)})


def _license_exam_pass(license_class):
    import license_quiz as _lq
    return _lq.EXAM_PASS.get(license_class)


@app.route("/api/satellites")
def api_satellites():
    """Current positions (+ ground track, for the Live map overlay) and
    upcoming passes (for the Satellites card) -- see satellites.py.
    Observer position reuses settings.station_grid, same as
    wspr_activity.py/psk_reporter.py; passes are omitted (not a 503)
    when no station_grid is set, since positions/ground-track still work
    without an observer location -- only pass prediction needs one."""
    settings = load_settings()
    tracked = settings.get("tracked_satellites") or []
    positions = satellite_tracker.positions(tracked)
    qth = grid_to_latlon(settings.get("station_grid", ""))
    passes = satellite_tracker.passes(tracked, qth[0], qth[1]) if qth else []
    # Real-time az/el for the polar elevation scope -- a different
    # question than `passes` answers, see sky_snapshot()'s own docstring.
    sky = satellite_tracker.sky_snapshot(tracked, qth[0], qth[1], passes) if qth else None
    return jsonify({"positions": positions, "passes": passes, "has_observer": qth is not None, "sky": sky})

@app.route("/api/starlink_train")
def api_starlink_train():
    """Best-effort possible-Starlink-train sighting data -- see
    starlink_trains.py's own docstring for why this is more fragile
    than every other integration here (an HTML-scraped "current launch
    batch" lookup, no stable API). A separate route from /api/satellites
    on purpose -- this fetch is slower/less reliable, and shouldn't be
    able to slow down or break the regular ham-satellite pass list.
    503 covers "not enabled"/"no station grid"/"no current batch
    tracked"/"fetch failed" alike -- the frontend shows a quiet
    unavailable state for all of these, same degrade-gracefully
    contract as every other integration."""
    settings = load_settings()
    if not settings.get("show_starlink_trains", False):
        return jsonify({"error": "disabled"}), 503
    qth = grid_to_latlon(settings.get("station_grid", ""))
    if not qth:
        return jsonify({"error": "no_station_grid"}), 503
    data = starlink_train_client.visible_passes(qth[0], qth[1])
    if data is None:
        return jsonify({"error": "unavailable"}), 503
    return jsonify(data)

def _whats_available_groups(settings, hotspots):
    """Server-computed catalog for /whats-available (v5.1) -- the
    permanent, searchable "here's everything this app can do" reference
    the welcome card's "See everything" link points at (see CLAUDE.md's
    "first five minutes" entry). "on" is computed the same way as
    templates/setup.html's Integrations accordion status pills: whether
    the relevant setting/toggle is filled in, NOT whether the service was
    actually reached. A couple of items (ircDDBGateway, DVSwitch) are
    per-hotspot fields, not global settings, so they need `hotspots` too."""
    g = lambda k, default=False: settings.get(k, default)
    return [
        ("Ham radio integrations", [
            ("QRZ / RadioID lookup", "Show the caller's real name and location, not just a callsign",
             bool(g("qrz_username")) or g("radioid_enabled", True), "/setup#integrations"),
            ("Brandmeister talkgroups", "Link/unlink a static TG right from a WPSD hotspot's card",
             bool(g("brandmeister_api_key")), "/setup?item=brandmeister#integrations"),
            ("ircDDBGateway (D-STAR)", "Link/unlink a D-STAR reflector right from a WPSD hotspot's card",
             any(h.get("ircddb_enabled") for h in hotspots), "/setup#hotspots"),
            ("APRS + APRS messaging", "Live position lookups, plus alerts when a favorite comes on the air",
             bool(g("aprs_api_key")) or bool(g("aprs_msg_callsign")), "/setup#integrations"),
            ("PSK Reporter", "See where your own signal was actually heard",
             bool(g("psk_reporter_callsign")), "/setup?item=psk_reporter#integrations"),
            ("WSJT-X live logging", "Plot each FT8/FT4 QSO on the map the instant you log it",
             g("wsjtx_enabled"), "/setup?item=wsjtx#integrations"),
            ("HamAlert", "Alerts for your own DXCC/callsign/band triggers",
             g("hamalert_enabled"), "/setup?item=hamalert#integrations"),
            ("Stream Deck", "Four pages of live keys on a Stream Deck Neo, through Bitfocus Companion",
             g("deck_enabled"), "/setup?item=deck#integrations"),
            ("DigiPi", "APRS/Direwolf packet activity from a DigiPi hotspot",
             g("digipi_enabled"), "/setup?item=digipi#integrations"),
        ]),
        ("Spots & propagation", [
            ("Spots card", "POTA + SOTA, plus opt-in RBN and DX cluster firehoses, one merged list",
             g("show_pota"), "/setup?item=pota#cards"),
            ("Reverse Beacon Network", "A live CW/RTTY skimmer feed, feeds the Spots card's RBN filter",
             g("rbn_enabled"), "/setup?item=rbn#integrations"),
            ("DX Cluster", "A classic packet DX cluster, feeds the Spots card's DX filter",
             g("dxcluster_enabled"), "/setup?item=dxcluster#integrations"),
            ("Beacons", "The NCDXF/IARU international beacon ladder, live",
             g("show_beacons"), "/setup?item=beacons#cards"),
            ("Nearby Repeaters", "hearham.com's open worldwide repeater directory",
             g("show_repeaters"), "/setup?item=repeaters#cards"),
            ("Shortwave", "Broadcasts on the air now, ranked by how likely you are to hear them",
             g("show_shortwave"), "/setup?item=shortwave#cards"),
            ("HF Conditions", "Solar/band propagation data, no API key needed",
             g("show_hf_conditions"), "/setup?item=hf_conditions#cards"),
            ("Band Activity", "Live WSPR spot activity near your station",
             g("show_wspr_activity"), "/setup?item=band_activity#cards"),
        ]),
        ("Radio control", [
            ("Rig Panel", "Live SWR/ALC/power meters and VFO/mode via rigctld",
             g("show_rig_panel"), "/setup?item=rig_panel#cards"),
            ("HF Favorites", "A tap-to-tune memory bank of your favorite frequencies",
             g("show_hf_favorites"), "/setup?item=hf_favorites#cards"),
            ("QRZ Quick Log", "Hand-log a QSO that didn't come from a spot",
             g("show_qrz_quick_log"), "/setup?item=qrz_quick_log#cards"),
            ("wfweb power / LAN control", "A power icon and LAN row on the Rig Panel card",
             g("wfweb_power_enabled"), "/setup?item=wfweb#integrations"),
            ("ASL Favorites & Control", "Connect, disconnect, and monitor ASL3 links from the dashboard",
             g("show_asl_favorites"), "/setup?item=asl_favorites#cards"),
        ]),
        ("Fleet monitoring", [
            ("Hotspot Status", "One line per hotspot — status, activity, digital-voice mode",
             g("show_fleet_status"), "/setup?item=fleet_status#cards"),
            ("Hotspot Activity", "A chart of your fleet's call activity over time",
             g("show_fleet_activity"), "/setup?item=fleet_activity#cards"),
            ("DVSwitch", "Analog_Bridge live RX/TX state and vocoder health for AllStarLink",
             g("show_dvswitch"), "/setup?item=dvswitch#cards"),
        ]),
        ("Notifications", [
            ("Notifications card",
             "APRS messages, HamAlert, fleet events, solar alerts, Brandmeister favorites, "
             "QRZ confirmations, rig PA temperature, and satellite passes — one merged feed",
             any(g(k) for k in ("aprs_inbox_enabled", "hamalert_enabled", "fleet_alerts_enabled",
                                 "solar_alerts_enabled", "brandmeister_alerts_enabled",
                                 "qrz_logbook_enabled", "rig_pa_alert_enabled", "sat_alerts_enabled")),
             "/setup#integrations"),
        ]),
        ("Extras", [
            ("Big Ass Clock", "Digital, analog, or TIX-style clock with an optional second timezone",
             g("show_big_clock"), "/setup?item=big_clock#cards"),
            ("Band Plan", "General/Extra HF privileges reference, no API",
             g("show_band_plan"), "/setup?item=band_plan#cards"),
            ("License Quiz", "One random Technician/General/Extra practice question, rotating",
             g("show_license_quiz"), "/setup?item=license_quiz#cards"),
            ("Satellites", "Pass predictions plus a live ground-track overlay on the map",
             g("show_satellites"), "/setup?item=satellites#cards"),
            ("QSO Stats", "Band/mode breakdown and a 14-day activity sparkline from your own logbook",
             g("show_qso_stats"), "/setup?item=qso_stats#cards"),
            ("Recent Contacts", "Your most recently logged QSOs, newest first",
             g("show_recent_contacts"), "/setup?item=recent_contacts#cards"),
            ("My Signal", "Where your own signal is being heard right now, from PSK Reporter, on a mini map",
             g("show_my_signal"), "/setup?item=my_signal#cards"),
            ("Hotspot Health", "Uptime, temperature, CPU and reboots per hotspot over 30 days",
             g("show_hotspot_health"), "/setup?item=hotspot_health#cards"),
            ("Top 5 Activity", "The 5 busiest callsigns on your own fleet recently",
             g("show_top_activity"), "/setup?item=top_activity#cards"),
            ("Worked Before badges", "A small tag next to callsigns you've already logged, with a click-through QSO history",
             g("show_worked_badges", True), "/setup?item=worked_badges#cards"),
            ("Flights Overhead", "Aircraft currently passing near your station",
             g("show_flights_overhead"), "/setup?item=flights_overhead#cards"),
            ("SSTV", "Decode a slow-scan picture from a live transmission",
             g("show_sstv"), "/setup?item=sstv#cards"),
            ("CW Copy", "Morse decoded from the rig's audio while it's in CW, as a running transcript",
             g("show_cw_copy"), "/setup?item=cw_copy#cards"),
            ("Weather", "Current conditions and a 7-day forecast for your location",
             bool(g("weather_location")), "/setup#general"),
        ]),
        ("Cameras", [
            ("RTSP / Wyze / Bambu A1", "Live camera feeds alongside your hotspot cards",
             g("show_cameras"), "/setup#cameras"),
        ]),
        ("Mobile companion", [
            ("Pocket Dash", "A lightweight phone-first view of this whole dashboard",
             None, "/mobile"),
        ]),
    ]

@app.route("/whats-available")
def whats_available_page():
    settings = load_settings()
    hotspots = load_hotspots()
    groups = _whats_available_groups(settings, hotspots)
    # Precompute each group's "N of M on" count here rather than in Jinja --
    # `on` is None (not False) for something like Pocket Dash that isn't a
    # toggle at all (always available), so a naive count would misleadingly
    # read "0 of 1 on" for a group made up entirely of non-toggles. `total`
    # only counts items where `on` is actually True/False; a group with
    # nothing toggleable (total == 0) gets no count badge at all.
    group_counts = []
    for name, items in groups:
        total = sum(1 for _, _, on, _ in items if on is not None)
        on_count = sum(1 for _, _, on, _ in items if on)
        group_counts.append((name, items, on_count, total))
    return render_template("whats_available.html", settings=settings, groups=group_counts)

@app.route("/version")
def version_page():
    embed = request.args.get("embed") == "1"
    return render_template("version.html", settings=load_settings(), embed=embed,
                           app_version=config.APP_VERSION, app_codename=config.APP_CODENAME,
                           codename_bio=get_codename_bio(config.APP_CODENAME))

@app.route("/deck-guide")
def deck_guide_page():
    """What each Stream Deck key does -- rendered from deck.GUIDE, which sits
    next to the code that draws the keys, so the two change together."""
    settings = load_settings()
    band = settings.get("deck_w1aw_band") or "80"
    pages = [{"title": deck_module.PAGE_TITLES[p], "for": g["for"], "info": g["info"],
              "key_list": [(name, desc.format(w1aw_band=band)) for name, desc in g["keys"]]}
             for p, g in deck_module.GUIDE.items()]
    return render_template("deck_guide.html", settings=settings, pages=pages,
                           titles=[deck_module.PAGE_TITLES[p] for p in deck_module.PAGES],
                           hold_keys=deck_module.HOLD_KEYS, problems=deck_module.check_guide(),
                           enabled=bool(settings.get("deck_enabled")))

@app.route("/api/check_for_updates")
def api_check_for_updates():
    """Passive check (cached, ~5min TTL) on page load, or a forced refresh
    from the Version tab's "Check for updates" button (?force=1)."""
    settings = load_settings()
    if not settings.get("update_check_enabled", True):
        return jsonify({"enabled": False})
    result = update_checker.check(
        settings.get("update_check_repo", ""),
        settings.get("update_check_branch", "main"),
        force=request.args.get("force") == "1",
    )
    if result is None:
        return jsonify({"enabled": True, "error": "check_failed"})
    result["enabled"] = True
    result["host_is_standalone"] = HOST_IS_STANDALONE
    return jsonify(result)

@app.route("/api/install_update", methods=["POST"])
def api_install_update():
    """Triggers the standalone updater: writes a flag file that a systemd
    .path unit (installed by install.sh/update.sh) watches for, running
    `git pull` + update.sh as root -- see README.md "Self-update" and
    install.sh's updater-service section. The web app itself never runs
    the pull/restart directly: it's unprivileged (NoNewPrivileges=yes,
    ProtectSystem=strict) and can only write inside CONFIG_DIR, same
    privilege-separation pattern as Host power control's polkit rule."""
    if not HOST_IS_STANDALONE:
        return jsonify({"success": False, "message": "Not available on this deployment"}), 403
    try:
        trigger_path = os.path.join(config.CONFIG_DIR, "update_requested")
        with open(trigger_path, "w") as f:
            f.write(str(time.time()))
        return jsonify({"success": True,
                        "message": "Update started -- the dashboard will restart shortly"})
    except OSError as e:
        return jsonify({"success": False, "message": str(e)}), 500


@app.route("/readme")
def readme_page():
    readme_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "README.md")
    try:
        with open(readme_path, "r", encoding="utf-8") as f:
            readme_text = f.read()
    except FileNotFoundError:
        readme_text = ("README.md not found alongside the running app -- for a Docker/Unraid "
                        "deployment, check your image build; for a standalone Pi/Linux install, "
                        "re-run install.sh or update.sh to pick it up.")
    embed = request.args.get("embed") == "1"
    return render_template("readme.html", settings=load_settings(), readme_text=readme_text, embed=embed)


# --- hotspot management ---

@app.route("/api/test_ssh", methods=["POST"])
def test_ssh():
    data   = request.json
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            data["ip"], username=data["user"], password=data["pass"],
            timeout=config.SSH_TIMEOUT,
        )
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})
    finally:
        client.close()

@app.route("/api/test_asl_node", methods=["POST"])
def test_asl_node():
    """Test an ASL3 hotspot's SSH connectivity and node number for the
    Settings 'Test' button -- connects, runs the same `rpt xnode` command
    check_one will use, and reports what it found. Doubles as a live smoke
    test for the RPT_ALINKS parser."""
    data     = request.json or {}
    ip       = data.get("ip", "").strip()
    user     = data.get("user", "").strip()
    password = data.get("pass", "")
    node     = data.get("asl_node", "").strip()
    if not node.isdigit():
        return jsonify({"success": False, "message": "Node number must be digits only"})
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(ip, username=user, password=password, timeout=config.SSH_TIMEOUT)
        cmd = config.build_asl_status_cmd(node)
        _, stdout, stderr = client.exec_command(cmd, timeout=config.SSH_TIMEOUT)
        stdout_text = stdout.read().decode("utf-8", errors="ignore")
        # Previously discarded entirely -- a real, reported case (node
        # confirmed working when the user ran the exact same `rpt xnode`
        # command by hand over SSH) showed this test still failing with no
        # way to see WHY, since a permission/sudo error on the remote host
        # goes to stderr and this app was never even looking at it.
        stderr_text = stderr.read().decode("utf-8", errors="ignore").strip()
        output = stdout_text.splitlines()
        alinks_raw = None
        for line in output[3:]:
            m = re.match(config.ASL_ALINKS_LINE_PATTERN, line.strip())
            if m:
                alinks_raw = m.group(1)
                break
        if alinks_raw is None:
            detail_parts = []
            if stderr_text:
                detail_parts.append(f"stderr: {stderr_text[:300]}")
            if output:
                detail_parts.append(f"output: {' | '.join(output[:8])}"[:400])
            else:
                detail_parts.append("command produced no output at all")
            return jsonify({
                "success": False,
                "message": (
                    f"Connected, but node {node} didn't return link status — "
                    f"check the node number ({'; '.join(detail_parts)})"
                ),
            })
        count = len(alinks_raw.split(",")[1:])
        return jsonify({
            "success": True,
            "message": f"Connected — node {node} found, {count} linked node{'s' if count != 1 else ''}",
        })
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})
    finally:
        client.close()


@app.route("/api/test_openspot4", methods=["POST"])
def test_openspot4():
    """Test an openSPOT4 hotspot's admin password(s) for the Settings
    'Test' button -- login + checktok only, no persistent WebSocket
    opened. extra_pass is the raw multi-line textarea value (other
    config profiles' passwords, since each profile can have its own)."""
    data       = request.json or {}
    ip         = data.get("ip", "").strip()
    password   = data.get("pass", "")
    extra_pass = data.get("extra_pass", "")
    ok, message = openspot_manager.test_connection(ip, password, extra_pass)
    return jsonify({"success": ok, "message": message})


def _client_ip() -> str:
    """The address the request really came from (the TCP peer). Deliberately
    NOT X-Forwarded-For -- any client can send that header, so trusting it
    would let anyone claim to be on the LAN."""
    ip = request.remote_addr or ""
    return ip[7:] if ip.lower().startswith("::ffff:") else ip


def _trusted_networks():
    import ipaddress
    raw = (load_settings().get("control_trusted_nets") or "").strip() or config.CONTROL_TRUSTED_NETS_DEFAULT
    nets = []
    for part in raw.replace(",", " ").split():
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue                      # a typo'd entry must not disable the whole list
    return nets


def _network_info() -> dict:
    """What the dashboard sees for this request: address, a friendly network
    name, and whether control actions are allowed from it."""
    import ipaddress
    ip = _client_ip()
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return {"ip": ip, "network": "Unknown", "trusted": False}
    if addr.is_loopback:
        name = "This device"
    elif addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"):
        name = "Tailscale"
    elif addr.is_private or addr.is_link_local:
        name = "LAN"
    else:
        name = "Other network"
    return {"ip": ip, "network": name, "trusted": any(addr in n for n in _trusted_networks())}


def _hotspot_offline(hotspot_id) -> bool:
    if not hotspot_id:
        return False
    st = monitor.snapshot().get(hotspot_id)
    return bool(st) and st.get("status") == "Offline"


def _control_gate(hotspot_id=None):
    """Guard for every action that changes something (link/unlink, tune,
    power, reboot). Returns None to proceed, or a ready (response, status)
    to return. Order: network first (a refused network never learns whether
    a PIN exists), then the mobile PIN, then a hotspot that isn't
    reachable (an offline hotspot can only time out, slowly)."""
    info = _network_info()
    if not info["trusted"]:
        return jsonify({"success": False, "ok": False, "untrusted_network": True,
                        "message": f"Control actions aren't allowed from this network ({info['ip']})"}), 403
    if not _control_pin_ok():
        return _pin_refused()
    if _hotspot_offline(hotspot_id):
        return jsonify({"success": False, "ok": False, "offline": True,
                        "message": "That hotspot is offline right now"}), 409
    return None


@app.route("/api/deck/key/<int:n>/<phase>", methods=["POST", "GET"])
def api_deck_key(n, phase):
    """A Stream Deck key (0-7, row by row) went down or up -- sent by the
    Companion button's press/release HTTP actions. See deck.py."""
    blocked = _control_gate()
    if blocked:
        return blocked
    if phase not in ("down", "up") or not 0 <= n <= 7:
        return jsonify({"ok": False, "message": "Unknown key"}), 400
    deck.key(n, phase)
    return jsonify({"ok": True})


@app.route("/api/deck/page/<direction>", methods=["POST", "GET"])
def api_deck_page(direction):
    """The Neo's touch points: flip the deck's page (HF / ASL / DV / Station)."""
    blocked = _control_gate()
    if blocked:
        return blocked
    if direction not in ("next", "prev"):
        return jsonify({"ok": False, "message": "Use next or prev"}), 400
    return jsonify({"ok": True, "page": deck.step_page(1 if direction == "next" else -1)})


@app.route("/api/deck/status")
def api_deck_status():
    return jsonify(deck.status())


@app.route("/api/whoami")
def api_whoami():
    """How the dashboard sees the caller -- shown on the mobile More tab so
    the network check can be verified from a phone on Wi-Fi and on cellular."""
    return jsonify(_network_info())


def _control_pin_ok() -> bool:
    """True unless a control PIN is set AND this is a Pocket Dash mobile
    request (X-Pocket-Dash header) that didn't send a matching
    X-Control-Pin. Deliberately only gates the mobile app -- the desktop
    dashboard and any direct API caller are unaffected, since the threat
    this covers is a pocketed unlocked phone, not the network."""
    pin = load_settings().get("control_pin", "").strip()
    if not pin:
        return True
    if not request.headers.get("X-Pocket-Dash"):
        return True
    return request.headers.get("X-Control-Pin", "").strip() == pin


def _pin_refused():
    return jsonify({"success": False, "pin_required": True,
                    "message": "Control PIN required"}), 403


@app.route("/api/asl_connect", methods=["POST"])
def api_asl_connect():
    """Connect, monitor (receive-only), local-monitor (receive-only, no
    relay to other links), disconnect one link, or disconnect_all
    (every link on the node at once) on an ASL3 hotspot -- the
    dashboard's "ASL Favorites & Control" card and ASL Control sidebar.
    Uses `rpt cmd <node> ilink <code> <remotenode>` (confirmed against a
    real node, and matches how AllScan
    -- https://github.com/davidgsd/AllScan -- does the same thing), NOT the
    DTMF-simulated `rpt fun <node> *3<remotenode>` form, which requires
    replicating app_rpt's digit-collection state machine and proved
    unreliable in practice."""
    data       = request.json or {}
    hotspot_id = data.get("id", "").strip()
    node       = data.get("node", "").strip()
    action     = data.get("action", "").strip()
    blocked = _control_gate(hotspot_id)
    if blocked:
        return blocked

    hotspot = next((h for h in load_hotspots() if h.get("id") == hotspot_id), None)
    if hotspot is None or hotspot.get("type") != "asl3":
        return jsonify({"success": False, "message": "Not an ASL3 hotspot"}), 400
    ip = hotspot["ip"]
    local_node = hotspot.get("asl_node", "")
    if not local_node.isdigit():
        return jsonify({"success": False, "message": "Invalid node number"}), 400
    ilink_code = {
        "connect":        config.ASL_ILINK_CONNECT,
        "monitor":        config.ASL_ILINK_MONITOR,
        "localmonitor":   config.ASL_ILINK_LOCAL_MONITOR,
        "disconnect":     config.ASL_ILINK_DISCONNECT,
        "disconnect_all": config.ASL_ILINK_DISCONNECT_ALL,
    }.get(action)
    if ilink_code is None:
        return jsonify({"success": False, "message": "Invalid action"}), 400

    # disconnect_all targets EVERY link on the node (AllScan's own
    # convention: remotenode "0" means "all"), never a caller-supplied
    # node -- hardcoded here rather than trusting whatever the client
    # sent, so a stray/wrong node value in the request can never turn
    # this into a targeted disconnect of the wrong link.
    if action == "disconnect_all":
        node = "0"
    elif not node.isdigit():
        return jsonify({"success": False, "message": "Invalid node number"}), 400

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(ip, username=hotspot["user"], password=hotspot["pass"], timeout=config.SSH_TIMEOUT)
        cmd = config.build_asl_ilink_cmd(local_node, ilink_code, node)
        _, stdout, _ = client.exec_command(cmd, timeout=config.SSH_TIMEOUT)
        output = stdout.read().decode("utf-8", errors="ignore").strip()
        default_message = "Disconnected all links" if action == "disconnect_all" else f"{action.capitalize()}ed {node}"
        return jsonify({"success": True, "message": output or default_message})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})
    finally:
        client.close()


@app.route("/api/brandmeister_talkgroup", methods=["POST"])
def api_brandmeister_talkgroup():
    """Link/unlink a static Brandmeister talkgroup for a hotspot's own
    Brandmeister/CCS7 device -- the hotspot card drawer's "Brandmeister
    Talkgroups" section. Uses the confirmed-live v2 write endpoints
    (see brandmeister.py's module docstring) rather than anything TGIF-
    related -- TGIF has no working API to build against at all (even the
    third-party WPSD-Dashboard project this was inspired by ships its own
    TGIF Manager as non-functional, "does not work until TGIF's API is
    made available")."""
    data       = request.json or {}
    hotspot_id = data.get("id", "").strip()
    blocked = _control_gate(hotspot_id)
    if blocked:
        return blocked
    action     = data.get("action", "").strip()

    hotspot = next((h for h in load_hotspots() if h.get("id") == hotspot_id), None)
    if hotspot is None:
        return jsonify({"success": False, "message": "Unknown hotspot"}), 400
    bm_id = (hotspot.get("brandmeister_id") or "").strip()
    if not bm_id:
        return jsonify({"success": False, "message": "No Brandmeister ID configured for this hotspot"}), 400

    api_key = (load_settings().get("brandmeister_api_key") or "").strip()
    if not api_key:
        return jsonify({"success": False, "message": "No Brandmeister API key configured (Settings → Integrations)"}), 400

    try:
        tg   = int(data.get("tg"))
        slot = int(data.get("slot"))
    except (TypeError, ValueError):
        return jsonify({"success": False, "message": "Invalid talkgroup number"}), 400

    if action == "link":
        # Our own Link form only ever offers TS1/TS2 (see the drawer's
        # <select>), so this is validating a malformed request, not
        # something Brandmeister itself would reject.
        if slot not in (1, 2):
            return jsonify({"success": False, "message": "Slot must be 1 or 2"}), 400
        ok, message = bm_write_client.set_static_talkgroup(bm_id, tg, slot, api_key)
    elif action == "unlink":
        # Deliberately NOT range-checked -- real, reported bug: Brandmeister
        # itself reports slot 0 for some static talkgroups (e.g. ones
        # configured through its own self-care portal rather than this
        # app's Link button, or Wide/USA Bridge-style TGs), and rejecting
        # that here made Unlink on those rows silently fail every time
        # (the frontend didn't surface the message either -- fixed
        # alongside this). Unlink must accept whatever slot value
        # Brandmeister is already showing us for the entry.
        ok, message = bm_write_client.remove_static_talkgroup(bm_id, tg, slot, api_key)
    else:
        return jsonify({"success": False, "message": "Invalid action"}), 400

    if ok:
        # Reflect the change immediately rather than waiting up to 30 min
        # for the next run_slow_checks_forever() cycle to re-fetch it --
        # invalidate() (called inside set_/remove_static_talkgroup on
        # success) guarantees this lookup() hits the network, not a stale
        # cached list.
        info = bm_write_client.lookup(bm_id)
        if info is not None:
            monitor.apply_bm_static_tgs(hotspot_id, info["static_talkgroups"])
    return jsonify({"success": ok, "message": message})


def _ircddb_hotspot(hotspot_id):
    hotspot = next((h for h in load_hotspots() if h.get("id") == hotspot_id), None)
    if hotspot is None or not hotspot.get("ircddb_enabled"):
        return None
    return hotspot


@app.route("/api/ircddb_status/<hotspot_id>")
def api_ircddb_status(hotspot_id):
    """Current D-STAR reflector link state for a WPSD hotspot's own
    ircDDBGateway -- fetched lazily (a live UDP round-trip, not part of
    the 3s-polled /api/data) when the hotspot card drawer's "D-STAR
    (ircDDBGateway)" section opens, same lazy-fetch-on-open pattern as
    /api/hotspot_config."""
    hotspot = _ircddb_hotspot(hotspot_id)
    if hotspot is None:
        return jsonify({"connected": False, "error": "ircDDBGateway not configured for this hotspot"}), 404
    info = ircddb_client.status(
        hotspot["ip"],
        hotspot.get("ircddb_port", config.IRCDDB_DEFAULT_PORT),
        hotspot.get("ircddb_password", ""),
        hotspot.get("ircddb_callsign", ""),
    )
    if info is None:
        return jsonify({"connected": False})
    info["connected"] = True
    return jsonify(info)


@app.route("/api/ircddb_link", methods=["POST"])
def api_ircddb_link():
    """Link a WPSD hotspot's own ircDDBGateway to a D-STAR reflector (the
    drawer's Link form) -- see ircddbgateway.py's module docstring for
    the wire protocol."""
    data       = request.json or {}
    hotspot_id = data.get("id", "").strip()
    blocked = _control_gate(hotspot_id)
    if blocked:
        return blocked
    hotspot    = _ircddb_hotspot(hotspot_id)
    if hotspot is None:
        return jsonify({"success": False, "message": "ircDDBGateway not configured for this hotspot"}), 400
    reflector = (data.get("reflector") or "").strip()
    if not reflector:
        return jsonify({"success": False, "message": "Reflector is required"}), 400
    try:
        reconnect = int(data.get("reconnect", 0))
    except (TypeError, ValueError):
        reconnect = 0
    ok, message = ircddb_client.link(
        hotspot["ip"],
        hotspot.get("ircddb_port", config.IRCDDB_DEFAULT_PORT),
        hotspot.get("ircddb_password", ""),
        hotspot.get("ircddb_callsign", ""),
        reflector, reconnect,
    )
    return jsonify({"success": ok, "message": message})


@app.route("/api/ircddb_unlink", methods=["POST"])
def api_ircddb_unlink():
    """Unlink a WPSD hotspot's own ircDDBGateway from a D-STAR reflector
    (one of the drawer's per-link Unlink buttons)."""
    data       = request.json or {}
    hotspot_id = data.get("id", "").strip()
    blocked = _control_gate(hotspot_id)
    if blocked:
        return blocked
    hotspot    = _ircddb_hotspot(hotspot_id)
    if hotspot is None:
        return jsonify({"success": False, "message": "ircDDBGateway not configured for this hotspot"}), 400
    reflector = (data.get("reflector") or "").strip()
    if not reflector:
        return jsonify({"success": False, "message": "Reflector is required"}), 400
    try:
        protocol = int(data.get("protocol", 0))
    except (TypeError, ValueError):
        protocol = 0
    ok, message = ircddb_client.unlink(
        hotspot["ip"],
        hotspot.get("ircddb_port", config.IRCDDB_DEFAULT_PORT),
        hotspot.get("ircddb_password", ""),
        hotspot.get("ircddb_callsign", ""),
        reflector, protocol,
    )
    return jsonify({"success": ok, "message": message})


@app.route("/api/test_ircddb", methods=["POST"])
def api_test_ircddb():
    """Settings 'Test connection' button -- login + one status read,
    using whatever's currently in the form (not necessarily saved yet),
    same shape as test_openspot4/test_asl_node above."""
    data     = request.json or {}
    ip       = data.get("ip", "").strip()
    port     = data.get("port") or config.IRCDDB_DEFAULT_PORT
    password = data.get("password", "")
    callsign = data.get("callsign", "").strip()
    try:
        port = int(port)
    except (TypeError, ValueError):
        port = config.IRCDDB_DEFAULT_PORT
    ok, message = ircddb_client.test(ip, port, password, callsign)
    return jsonify({"success": ok, "message": message})


@app.route("/api/test_qrz", methods=["POST"])
def test_qrz():
    """Test QRZ credentials by attempting a login and looking up the user's own callsign."""
    data = request.json or {}
    username = data.get("username", "").strip()
    password = data.get("password", "").strip()
    if not username or not password:
        return jsonify({"success": False, "message": "Username and password required"})
    try:
        client = QrzClient(username, password, config.QRZ_AGENT)
        # Look up the user's own callsign — always works with a valid login
        result = client.lookup(username.upper())
        if result:
            return jsonify({"success": True, "message": f"Connected — logged in as {username.upper()}"})
        else:
            return jsonify({"success": False, "message": "Login failed or subscription required for lookups"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)})


@app.route("/api/test_aprs", methods=["POST"])
def test_aprs():
    """Test an APRS.fi API key against the aprs.fi API (checks the key itself,
    not whether any particular station has data)."""
    data    = request.json or {}
    api_key = data.get("api_key", "").strip()
    if not api_key:
        return jsonify({"success": False, "message": "API key required"})
    client = AprsClient(api_key)
    ok, message = client.test_key()
    return jsonify({"success": ok, "message": message})


@app.route("/api/test_aprs_msg", methods=["POST"])
def test_aprs_msg():
    """Sends a real one-time test message via APRS-IS for the Settings 'Test' button."""
    data = request.json or {}
    my_callsign = data.get("my_callsign", "").strip()
    to_callsign = data.get("to_callsign", "").strip()
    if not my_callsign:
        return jsonify({"success": False, "message": "Callsign required"})
    ok, message = AprsMessenger.test_connection(my_callsign, to_callsign)
    return jsonify({"success": ok, "message": message})


@app.route("/api/aprs_inbox")
def api_aprs_inbox():
    """Recent APRS-IS messages addressed to your callsign, plus the
    listener connection's live status -- see aprs_inbox.py."""
    status = aprs_inbox.status()
    status["messages"] = aprs_inbox.messages()
    status["gaps"] = aprs_inbox.gaps()
    return jsonify(status)

# Addressees of the two APRS services the Notifications composer talks to --
# both read directly from each service's own docs (2026-09):
#   NA7Q's SMS gateway (aprs.wiki/howto): to "SMS", text "@<number> <message>";
#     the number must be opted in at aprs.wiki/SMS first (carrier rules).
#     (The older SMSGTE gateway is gone -- smsgte.org no longer serves it.)
#   KI6WJP's WXBOT: to "WXBOT", text "<where> [when] [what]".
APRS_SMS_GATEWAY = "SMS"
APRS_WX_BOT = "WXBOT"
_WX_WHEN = {"today", "tonight", "tomorrow", "tomorrow night", "monday", "tuesday", "wednesday",
            "thursday", "friday", "saturday", "sunday"}
_WX_WHAT = {"brief", "full", "current"}


@app.route("/api/aprs_send", methods=["POST"])
def api_aprs_send():
    """Send from the Notifications card's composer. mode: "message" (to any
    callsign), "sms" (a phone number through the SMS gateway) or "wx"
    (a WXBOT forecast request). Transmits under your callsign, so it goes
    through the same control check as every other action that sends."""
    gate = _control_gate()
    if gate:
        return gate
    data = request.get_json(silent=True) or {}
    mode = data.get("mode")
    if mode == "sms":
        number = re.sub(r"\D", "", str(data.get("number", "")))
        if not 10 <= len(number) <= 12:
            return jsonify({"ok": False, "message": "Enter a 10-digit phone number (11 for AU, 12 for UK)"}), 400
        text = f"@{number} " + AprsInbox.clean_text(data.get("text", ""))
        ok, res = aprs_inbox.send(APRS_SMS_GATEWAY, text, via="sms",
                                  contact=(str(data.get("contact") or "")[:20] or None))
    elif mode == "wx":
        where = re.sub(r"[^A-Za-z0-9,./\- ]", "", str(data.get("where", ""))).strip()[:30]
        if not where:
            where = (load_settings().get("station_grid") or "").strip()[:6]
        when = str(data.get("when", "")).lower().strip()
        what = str(data.get("what", "")).lower().strip()
        parts = [where] if where else []
        if when in _WX_WHEN and when != "today":
            parts.append(when)
        if what in _WX_WHAT and what != "brief":
            parts.append(what)
        # an empty message asks WXBOT for this callsign's last APRS position
        ok, res = aprs_inbox.send(APRS_WX_BOT, " ".join(parts) or "?", via="wx")
    elif mode == "message":
        to = re.sub(r"[^A-Za-z0-9-]", "", str(data.get("to", ""))).upper()[:9]
        if not to:
            return jsonify({"ok": False, "message": "Enter a callsign to send to"}), 400
        ok, res = aprs_inbox.send(to, data.get("text", ""))
    else:
        return jsonify({"ok": False, "message": "Unknown send mode"}), 400
    if not ok:
        return jsonify({"ok": False, "message": res}), 400
    return jsonify({"ok": True, "message": "Sent", "entry": res})


@app.route("/api/fleet_events")
def api_fleet_events():
    """Recent fleet online/offline transitions for the Notifications
    card -- monitor.py's own offline_since tracking, no new poll/
    connection, just an event log of when it already flips."""
    return jsonify({"events": monitor.fleet_events()})

@app.route("/api/hf_alerts")
def api_hf_alerts():
    """Recent geomagnetic-storm (Kp>=5) threshold-crossing events for the
    Notifications card -- hf_conditions.py's own hourly K-index fetch,
    no new poll/connection, just an event log of when it crosses."""
    return jsonify({"events": hf_conditions.alert_events()})

@app.route("/api/brandmeister_lh")
def api_brandmeister_lh():
    """Favorite-callsign activity anywhere on the Brandmeister network
    (not just this fleet's own hotspots) for the Notifications card --
    see brandmeister_lastheard.py."""
    status = brandmeister_lh.status()
    status["events"] = brandmeister_lh.events()
    return jsonify(status)

@app.route("/api/qrz_confirmations")
def api_qrz_confirmations():
    """"Confirmed contact" events for the Notifications card, plus the
    QRZ Logbook sync's own health (for the source pill's connection dot).
    The sync itself runs in _qrz_logbook_loop, not here -- see
    qrz_logbook.py."""
    return jsonify(qrz_logbook_client.status())

@app.route("/api/qrz_logbook_sync", methods=["POST"])
def api_qrz_logbook_sync():
    """Run a QRZ Logbook sync right now instead of waiting for the next
    background cycle -- for the Settings "Sync now" button. Fires in a
    daemon thread and returns immediately; poll /api/qrz_confirmations
    for the result (last_sync / last_error). A sync already in progress
    is a harmless no-op (qrz_logbook.py's own _sync_lock guard).

    force_confirm=True is the real fix for a reported bug: without it,
    this button's confirmation re-check was silently subject to the same
    due/confirmed_rose throttle as the background loop, so clicking
    "Sync now" while a confirm sweep wasn't yet due reported "newly
    confirmed 0" that read as "nothing new" when it actually meant "we
    didn't check" -- see qrz_logbook.py's sync() docstring."""
    if not qrz_logbook_client.enabled:
        return jsonify({"ok": False, "reason": "QRZ Logbook sync is off or has no API key"}), 400
    grid = load_settings().get("station_grid", "")
    threading.Thread(
        target=qrz_logbook_client.sync,
        args=(monitor.lookup_caller_info, grid),
        kwargs={"force_confirm": True},
        daemon=True,
    ).start()
    return jsonify({"ok": True, "started": True})


@app.route("/api/wfweb_logbook_status")
def api_wfweb_logbook_status():
    """Health/last-sync info for the Settings "wfweb Logbook sync"
    section -- the sync itself runs in _wfweb_logbook_loop, not here --
    see wfweb_logbook.py."""
    return jsonify(wfweb_logbook_client.status())


@app.route("/api/wfweb_logbook_sync", methods=["POST"])
def api_wfweb_logbook_sync():
    """Run a wfweb Logbook sync right now instead of waiting for the next
    background cycle -- for the Settings "Sync now" button. Fires in a
    daemon thread and returns immediately; poll /api/wfweb_logbook_status
    for the result. A sync already in progress is a harmless no-op
    (wfweb_logbook.py's own _sync_lock guard)."""
    if not wfweb_logbook_client.enabled:
        return jsonify({"ok": False, "reason": "wfweb Logbook sync is off or has no host configured"}), 400
    grid = load_settings().get("station_grid", "")
    threading.Thread(
        target=wfweb_logbook_client.sync,
        args=(qrz_logbook_client, monitor.lookup_caller_info, grid),
        daemon=True,
    ).start()
    return jsonify({"ok": True, "started": True})


@app.route("/api/test_wfweb_logbook", methods=["POST"])
def api_test_wfweb_logbook():
    """Settings "Test connection" button for the wfweb Logbook sync
    section -- a fresh, one-off probe against whatever host/port is in
    the request body (not necessarily saved yet), same shape as every
    other integration's Test button in this app."""
    data = request.json or {}
    settings = load_settings()
    ok, message = wfweb_logbook_client.test_connection(
        data.get("host") or settings.get("wfweb_host", ""),
        data.get("port") or settings.get("wfweb_logbook_rest_port", 8081),
    )
    return jsonify({"success": ok, "message": message})


@app.route("/api/qrz_quick_log", methods=["POST"])
def api_qrz_quick_log():
    """Submit one QSO from the QRZ Quick Log card -- builds an ADIF
    record from the rig-panel-driven freq/mode/power + the operator's
    typed callsign/RST/comment, sends it to QRZ via qrz_logbook.py's
    insert_qso() (ACTION=INSERT, unverified against a real account --
    see that module's own docstring), and on success ALSO appends it to
    qsos.json via storage.append_qso() -- the exact function wsjtx.py's
    live logging already uses -- so it shows up in Recent Contacts
    immediately, no separate code path. Position enrichment (lat/lon/
    name/city/state/country) reuses monitor.lookup_caller_info(), same
    as wsjtx.py's own _handle_qso() and the ADIF importer."""
    sstv_controller.note_activity("other")
    data = request.json or {}
    call = (data.get("call") or "").strip().upper()
    if not call:
        return jsonify({"success": False, "message": "Enter a callsign"}), 400

    band = (data.get("band") or "").strip().lower()
    mode = (data.get("mode") or "").strip().upper()
    freq_hz = data.get("freq_hz")
    try:
        freq_hz = int(freq_hz) if freq_hz else None
    except (TypeError, ValueError):
        freq_hz = None
    power_w = data.get("power_w")
    try:
        power_w = float(power_w) if power_w is not None else None
    except (TypeError, ValueError):
        power_w = None
    rst_sent = (data.get("rst_sent") or "").strip()
    rst_rcvd = (data.get("rst_rcvd") or "").strip()
    comment = (data.get("comment") or "").strip()

    settings = load_settings()
    station_callsign = (settings.get("qrz_quick_log_callsign") or "").strip().upper()

    now = datetime.datetime.now(datetime.timezone.utc)
    qso_date = now.strftime("%Y%m%d")
    time_on = now.strftime("%H%M%S")

    adif_fields = {
        "CALL": call,
        "QSO_DATE": qso_date,
        "TIME_ON": time_on,
        "BAND": band,
        "MODE": mode,
        "RST_SENT": rst_sent,
        "RST_RCVD": rst_rcvd,
        "FREQ": (freq_hz / 1_000_000) if freq_hz else None,
        "TX_PWR": power_w,
        "COMMENT": comment,
        "STATION_CALLSIGN": station_callsign,
    }
    try:
        result = qrz_logbook_client.insert_qso(adif_fields)
    except Exception as e:  # noqa: BLE001 -- surface QRZ's own message to the user
        return jsonify({"success": False, "message": f"{type(e).__name__}: {e}"}), 400

    info = monitor.lookup_caller_info(call)
    qth = grid_to_latlon(settings.get("station_grid", ""))
    qth_lat, qth_lon = qth if qth is not None else (None, None)
    storage_mod.append_qso({
        "call": call,
        "band": band,
        "mode": mode,
        "date": qso_date,
        "grid": None,
        "frequency_hz": freq_hz,
        "lat": info["lat"], "lon": info["lon"],
        "qth_lat": qth_lat, "qth_lon": qth_lon,
        "name": info["name"], "location": info["location"],
        "city": info["city"], "state": info["state"], "country": info["country"],
        "rst_sent": rst_sent or None,
        "rst_rcvd": rst_rcvd or None,
        "comment": comment or None,
        "source": "qrz_quick_log",
        "qrz_logid": result.get("logid"),
        "logged_at": time.time(),
    })
    return jsonify({"success": True, "logid": result.get("logid")})


@app.route("/api/test_hamalert", methods=["POST"])
def test_hamalert():
    """Test a HamAlert Telnet login for the Settings 'Test connection'
    button -- see HamAlertListener.test_connection()."""
    data = request.json or {}
    ok, message = HamAlertListener.test_connection(data.get("username", ""), data.get("password", ""))
    return jsonify({"success": ok, "message": message})


@app.route("/api/hamalert")
def api_hamalert():
    """Recent HamAlert trigger matches, plus the listener connection's
    live status -- see hamalert.py."""
    status = hamalert_listener.status()
    status["alerts"] = hamalert_listener.recent()
    return jsonify(status)


@app.route("/api/test_rbn", methods=["POST"])
def test_rbn():
    """Test an RBN Telnet login for the Settings 'Test connection' button
    -- see RbnListener.test_connection()."""
    data = request.json or {}
    ok, message = RbnListener.test_connection(data.get("callsign", ""))
    return jsonify({"success": ok, "message": message})


@app.route("/api/rbn_spots")
def api_rbn_spots():
    """Live Reverse Beacon Network CW/RTTY skimmer spots for the Spots
    card's RBN filter -- see rbn.py. Each spot gets `freq_hz` (freq_khz
    * 1000, for rigTune()) and `band` (via the same freq_to_band()/
    _hf_band_of() helper the POTA/HF Favorites cards already use) added
    server-side so the frontend never has to duplicate that mapping."""
    status = rbn_listener.status()
    spots = rbn_listener.recent()
    out = []
    for s in spots:
        row = dict(s)
        hz = int(round(s["freq_khz"] * 1000))
        row["freq_hz"] = hz
        row["band"] = _hf_band_of(hz)
        out.append(row)
    status["spots"] = out
    return jsonify(status)


@app.route("/api/test_dxcluster", methods=["POST"])
def test_dxcluster():
    """Test a DX cluster Telnet login for the Settings 'Test connection'
    button -- see DxClusterListener.test_connection()."""
    data = request.json or {}
    ok, message = DxClusterListener.test_connection(data.get("host", ""), data.get("callsign", ""))
    return jsonify({"success": ok, "message": message})


@app.route("/api/dxcluster_spots")
def api_dxcluster_spots():
    """Live classic packet DX cluster spots for the Spots card's "DX"
    filter -- see dxcluster.py. Same `freq_hz`/`band` enrichment as
    /api/rbn_spots, via the same _hf_band_of() helper."""
    status = dxcluster_listener.status()
    spots = dxcluster_listener.recent()
    out = []
    for s in spots:
        row = dict(s)
        hz = int(round(s["freq_khz"] * 1000))
        row["freq_hz"] = hz
        row["band"] = _hf_band_of(hz)
        out.append(row)
    status["spots"] = out
    return jsonify(status)


@app.route("/api/digipi")
def api_digipi():
    """DigiPi connection status + recent parsed Direwolf/APRS activity --
    see digipi.py."""
    status = digipi_monitor.status()
    status["packets"] = digipi_monitor.packets()
    return jsonify(status)


@app.route("/api/test_mqtt", methods=["POST"])
def test_mqtt():
    """Test MQTT broker connectivity for the Settings 'Test' button."""
    data = request.json or {}
    host = data.get("host", "").strip()
    if not host:
        return jsonify({"success": False, "message": "Broker host required"})
    try:
        port = int(data.get("port") or 1883)
    except (TypeError, ValueError):
        port = 1883
    ok, message = MqttPublisher.test_connection(
        host, port, data.get("username", ""), data.get("password", "")
    )
    return jsonify({"success": ok, "message": message})


@app.route("/api/test_brandmeister", methods=["POST"])
def test_brandmeister():
    """Test a Brandmeister repeater/hotspot ID against the v2 device API.
    Uses debug_lookup() so a bad ID, an HTTP error, or an unexpected response
    shape are distinguishable instead of all collapsing into "not found"."""
    data        = request.json or {}
    repeater_id = data.get("repeater_id", "").strip()
    if not repeater_id:
        return jsonify({"success": False, "message": "Repeater/hotspot ID required"})
    client = BrandmeisterClient()
    debug  = client.debug_lookup(repeater_id)
    if debug["result"] is None:
        return jsonify({"success": False, "message": debug["detail"]})
    r = debug["result"]
    tg_count = len(r["static_talkgroups"])
    return jsonify({
        "success": True,
        "message": f"Found {r['callsign']} — status: {r['status_text'] or 'unknown'}, "
                   f"{tg_count} static talkgroup{'s' if tg_count != 1 else ''}",
    })


@app.route("/api/reorder_hotspots", methods=["POST"])
def reorder_hotspots():
    """Accept an ordered list of hotspot ids and persist that order.

    Wrapped in hotspots_transaction() -- setup.html's saveCardOrder()
    fires this AND /api/set_hotspot_pages concurrently (one Promise.all),
    and without a lock spanning the whole load-modify-save sequence one
    of the two can silently clobber the other's write. See
    storage.hotspots_transaction()'s own docstring for the real, reported
    bug this fixes."""
    ordered_ids = request.json or []
    with hotspots_transaction():
        hotspots    = load_hotspots()
        by_id       = {h["id"]: h for h in hotspots}
        reordered   = [by_id[key] for key in ordered_ids if key in by_id]
        # Append any hotspots not mentioned in the payload (safety net)
        mentioned = set(ordered_ids)
        reordered += [h for h in hotspots if h["id"] not in mentioned]
        save_hotspots(reordered)
    return jsonify({"ok": True})

@app.route("/api/set_hotspot_pages", methods=["POST"])
def api_set_hotspot_pages():
    """Second dashboard tab (v4.58) -- bulk {hotspot_id: page} from the
    Cards tab's two-column drag board, a sibling to /api/reorder_hotspots
    (which only ever reorders the list, never touches which page a
    hotspot is on). `page` isn't otherwise validated beyond int() -- the
    frontend only ever sends 1 or 2 (the two columns that exist), and an
    unrecognized value just means that hotspot never matches either
    page's _overflow_sentinels()/renderCards() filter, degrading to
    "shown on neither page" rather than erroring.

    Wrapped in hotspots_transaction() -- see /api/reorder_hotspots above
    and storage.hotspots_transaction()'s docstring for why: this route
    fires CONCURRENTLY with that one from the same saveCardOrder() call,
    and an unprotected load-modify-save here was silently clobbering
    that route's reordered list."""
    pages = request.json or {}
    with hotspots_transaction():
        hotspots  = load_hotspots()
        changed   = False
        for hotspot in hotspots:
            if hotspot["id"] in pages:
                try:
                    hotspot["dashboard_page"] = int(pages[hotspot["id"]])
                    changed = True
                except (TypeError, ValueError):
                    pass
        if changed:
            save_hotspots(hotspots)
    return jsonify({"ok": True})

@app.route("/api/delete_hotspot/<hotspot_id>", methods=["POST"])
def delete_hotspot(hotspot_id):
    save_hotspots([h for h in load_hotspots() if h.get("id") != hotspot_id])
    monitor.remove(hotspot_id)
    openspot_manager.remove(hotspot_id)
    audio_manager.remove(hotspot_id)
    return redirect("/setup")

@app.route("/api/toggle_hotspot/<hotspot_id>", methods=["POST"])
def toggle_hotspot(hotspot_id):
    """Quick on/off from the Settings hotspot list -- config/credentials
    stay in hotspots.json either way, only the enabled flag flips. Same
    mutate-save-reconcile shape as /setup's POST handler. Matched by id
    (not ip) so toggling one of two same-ip hotspots (e.g. two ASL3
    radios on one box) doesn't flip the other one too."""
    hotspots = load_hotspots()
    for h in hotspots:
        if h.get("id") == hotspot_id:
            h["enabled"] = not h.get("enabled", True)
    save_hotspots(hotspots)
    if mqtt_pub.enabled:
        mqtt_pub.set_hotspots(hotspots)
    openspot_manager.reconcile(hotspots)
    audio_manager.reconcile(hotspots)
    # If just disabled, drop it from the live snapshot immediately rather
    # than waiting for the next poll tick's prune_stale to catch up.
    updated = next((h for h in hotspots if h.get("id") == hotspot_id), None)
    if updated is not None and not updated.get("enabled", True):
        monitor.remove(hotspot_id)
    return redirect("/setup")


# --- cameras (RTSP / Wyze RTSP firmware / Bambu Labs A1) ---
# "wyze" is a cosmetic alias for "rtsp" -- same rtsp_url field, same
# ffmpeg-based _RtspWorker in camera_stream.py (its dispatch already
# treats anything other than "bambu_a1" as RTSP). Wyze cameras with
# Wyze's own official RTSP firmware installed just speak plain RTSP;
# this only exists so the Settings dropdown/badge says "Wyze" instead
# of a generic "RTSP" for people who don't know their camera can do
# this at all.
# One card per camera on the dashboard, same as hotspot cards -- positioned
# via the same Card order drag list, using the sentinel-position scheme
# (camera.position = "after the Nth hotspot card") rather than hotspots.json's
# own plain list-order scheme, since cameras need to interleave freely among
# hotspot cards rather than only reordering relative to each other.

@app.route("/api/cameras", methods=["GET"])
def api_cameras_get():
    return jsonify(load_cameras())

@app.route("/api/cameras", methods=["POST"])
def api_cameras_post():
    """Add or update one camera. An existing camera (matched by id) has its
    stream worker torn down after saving, so a config change (e.g. a
    corrected RTSP URL or access code) takes effect on the next view
    instead of the worker silently continuing to use stale settings."""
    data     = request.json or {}
    name     = data.get("name", "").strip()
    cam_type = data.get("type", "").strip()
    if not name or cam_type not in ("rtsp", "wyze", "bambu_a1"):
        return jsonify({"ok": False, "message": "Name and a valid camera type are required"}), 400

    cameras   = load_cameras()
    camera_id = data.get("id", "").strip()
    existing  = next((c for c in cameras if c["id"] == camera_id), None) if camera_id else None

    camera = dict(existing) if existing else {
        "id": camera_id or f"cam-{uuid.uuid4().hex[:10]}",
        "position": len(cameras),
    }
    camera["name"] = name
    camera["type"] = cam_type
    if cam_type in ("rtsp", "wyze"):
        camera["rtsp_url"] = data.get("rtsp_url", "").strip()
        camera.pop("ip", None)
        camera.pop("serial", None)
        camera.pop("access_code", None)
    else:
        camera["ip"]          = data.get("ip", "").strip()
        camera["serial"]      = data.get("serial", "").strip()
        camera["access_code"] = data.get("access_code", "").strip()
        camera.pop("rtsp_url", None)

    cameras = [c for c in cameras if c["id"] != camera["id"]]
    cameras.append(camera)
    save_cameras(cameras)
    camera_manager.remove(camera["id"])
    return jsonify({"ok": True, "camera": camera})

@app.route("/api/delete_camera/<camera_id>", methods=["POST"])
def api_delete_camera(camera_id):
    save_cameras([c for c in load_cameras() if c["id"] != camera_id])
    camera_manager.remove(camera_id)
    return jsonify({"ok": True})

@app.route("/api/reorder_cameras", methods=["POST"])
def api_reorder_cameras():
    """Accepts {camera_id: position, ...} -- a numeric position among the
    hotspot cards for each camera (see module note above), not an ordered
    list of ids the way /api/reorder_hotspots works."""
    positions = request.json or {}
    cameras = load_cameras()
    for camera in cameras:
        if camera["id"] in positions:
            try:
                camera["position"] = max(0, int(positions[camera["id"]]))
            except (TypeError, ValueError):
                pass
    save_cameras(cameras)
    return jsonify({"ok": True})

@app.route("/api/set_camera_pages", methods=["POST"])
def api_set_camera_pages():
    """Second dashboard tab (v4.58) -- bulk {camera_id: page}, a sibling
    to /api/reorder_cameras above (position only, never page)."""
    pages   = request.json or {}
    cameras = load_cameras()
    changed = False
    for camera in cameras:
        if camera["id"] in pages:
            try:
                camera["page"] = int(pages[camera["id"]])
                changed = True
            except (TypeError, ValueError):
                pass
    if changed:
        save_cameras(cameras)
    return jsonify({"ok": True})

@app.route("/api/test_camera", methods=["POST"])
def api_test_camera():
    """Grabs one real frame with a hard timeout for the Settings 'Test
    connection' button -- doubles as a smoke test for both the RTSP/ffmpeg
    and Bambu/bambulabs_api paths, reusing the exact same worker code the
    live dashboard card uses rather than a separate, possibly-divergent
    test-only implementation."""
    data     = request.json or {}
    cam_type = data.get("type", "").strip()
    test_id  = f"__test__{uuid.uuid4().hex[:8]}"
    camera   = {**data, "id": test_id, "type": cam_type}

    result = {"success": False, "message": "Unknown camera type"}
    done   = threading.Event()

    def worker():
        nonlocal result
        try:
            gen = camera_manager.stream(camera)
            for _chunk in gen:
                result = {"success": True, "message": "Connected — frame received"}
                gen.close()
                break
            else:
                status = camera_manager.status(camera)
                result = {"success": False, "message": status.get("detail") or "No frame received"}
        except Exception as e:
            result = {"success": False, "message": str(e)}
        finally:
            done.set()

    threading.Thread(target=worker, daemon=True).start()
    done.wait(config.CAMERA_TEST_TIMEOUT)
    if not done.is_set():
        result = {"success": False, "message": "Timed out waiting for a frame"}
    camera_manager.remove(test_id)
    return jsonify(result)

@app.route("/api/camera_feed/<camera_id>")
def api_camera_feed(camera_id):
    camera = next((c for c in load_cameras() if c["id"] == camera_id), None)
    if camera is None:
        return jsonify({"error": "not found"}), 404
    return Response(camera_manager.stream(camera),
                    mimetype="multipart/x-mixed-replace; boundary=frame")

@app.route("/api/camera_status")
def api_camera_status():
    return jsonify({c["id"]: camera_manager.status(c) for c in load_cameras()})


# --- backup / restore ---
# One combined export covering every config category (hotspots, favorites,
# asl_favorites, cameras, settings) instead of five separate downloads --
# this is a thin bundling/merging layer over storage.py's existing load_*/
# save_* functions, no new storage format. Import supports "merge" (add new,
# update existing by the same identity field each list already uses --
# hotspot ip, favorite call, asl_favorite node, camera id -- leave everything
# else untouched) or "replace" (each checked category becomes exactly what's
# in the file). Settings has no real "identity" to merge by -- merge there
# just means "overwrite the keys present in the file, leave the rest," which
# load_settings() already does implicitly on every read via its own merge
# onto DEFAULT_SETTINGS.
@app.route("/api/export_backup")
def api_export_backup():
    requested = set(
        c.strip() for c in
        (request.args.get("categories") or "hotspots,favorites,asl_favorites,bm_tg_favorites,ircddb_favorites,cameras,settings").split(",")
        if c.strip()
    )
    backup = {
        "exported_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
    }
    if "hotspots" in requested:
        backup["hotspots"] = load_hotspots()
    if "favorites" in requested:
        backup["favorites"] = load_favorites()
    if "asl_favorites" in requested:
        backup["asl_favorites"] = load_asl_favorites()
    if "bm_tg_favorites" in requested:
        backup["bm_tg_favorites"] = load_bm_tg_favorites()
    if "ircddb_favorites" in requested:
        backup["ircddb_favorites"] = load_ircddb_favorites()
    if "cameras" in requested:
        backup["cameras"] = load_cameras()
    if "settings" in requested:
        backup["settings"] = load_settings()

    filename = f"dashboard-backup-{datetime.date.today().isoformat()}.json"
    resp = jsonify(backup)
    resp.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
    return resp


@app.route("/api/import_backup", methods=["POST"])
def api_import_backup():
    data = request.json or {}
    mode = data.get("mode", "merge")
    if mode not in ("merge", "replace"):
        return jsonify({"ok": False, "message": "Invalid mode"}), 400

    result = {}

    if isinstance(data.get("hotspots"), list):
        imported = []
        for h in data["hotspots"]:
            if not isinstance(h, dict) or not h.get("name") or not h.get("ip"):
                continue
            h = dict(h)
            # Interpolated into a shell string over SSH (config.build_asl_status_cmd)
            # -- validate digits-only here too, same requirement /setup already
            # enforces, since an imported file is exactly as untrusted as a form
            # submission would be (no auth on this endpoint either).
            asl_node = str(h.get("asl_node", "")).strip()
            if asl_node and not asl_node.isdigit():
                h.pop("asl_node", None)
            # Same re-validation for DVSwitch card ports -- also
            # shell-interpolated over SSH (config.build_asl_status_cmd).
            raw_ports = str(h.get("dvswitch_ports", "")).strip()
            if raw_ports:
                ports = [p.strip() for p in re.split(r"[,\n]+", raw_ports) if p.strip().isdigit()]
                if ports:
                    h["dvswitch_ports"] = ",".join(ports)
                else:
                    h.pop("dvswitch_ports", None)
            # Re-validated the same way as /setup and /api/update_hotspot --
            # not shell-interpolated like the fields above, but rendered
            # into an href attribute client-side, so a "javascript:" value
            # from an untrusted import file needs to be screened out here too.
            card_url = str(h.get("card_url", "")).strip()
            if card_url and not re.match(r"^https?://", card_url, re.IGNORECASE):
                h.pop("card_url", None)
            # Same re-validation for the sa818-menu config path override --
            # shell-interpolated over SSH (config.build_sa818_conf_cmd).
            sa818_conf_path = str(h.get("sa818_conf_path", "")).strip()
            if sa818_conf_path and not re.match(config.SA818_CONF_PATH_PATTERN, sa818_conf_path):
                h.pop("sa818_conf_path", None)
            h["audio_meter_enabled"] = bool(h.get("audio_meter_enabled", False))
            # Generic across every hotspot type -- see /setup's own comment.
            h["portable"] = bool(h.get("portable", False))
            imported.append(h)
        if mode == "replace":
            # A replace-mode import still needs every hotspot to have an id
            # -- load_hotspots() would backfill it on the NEXT load, but
            # this list is used immediately below (mqtt_pub.set_hotspots,
            # openspot_manager.reconcile, audio_manager.reconcile all read
            # hotspot["id"]), so backfill inline instead of waiting.
            existing_by_ip = {h["ip"]: h for h in load_hotspots()}
            for h in imported:
                if not h.get("id"):
                    h["id"] = (existing_by_ip.get(h["ip"], {}).get("id")
                               or f"hs-{uuid.uuid4().hex[:10]}")
            hotspots = imported
        else:
            # Merge by id -- ip is no longer a unique identity (two
            # hotspots can share one, e.g. two ASL3 radios on one box).
            # An imported entry with its own id merges onto the matching
            # existing entry; one without an id (an older, pre-migration
            # backup file) falls back to matching by ip so a restore from
            # an old export still updates in place rather than duplicating.
            current = load_hotspots()
            by_id   = {h["id"]: h for h in current}
            by_ip   = {h["ip"]: h["id"] for h in current}
            for h in imported:
                key = h.get("id") or by_ip.get(h["ip"]) or f"hs-{uuid.uuid4().hex[:10]}"
                h["id"] = key
                by_id[key] = h
            hotspots = list(by_id.values())
        save_hotspots(hotspots)
        result["hotspots"] = len(hotspots)
        if mqtt_pub.enabled:
            mqtt_pub.set_hotspots(hotspots)
        openspot_manager.reconcile(hotspots)
        audio_manager.reconcile(hotspots)

    if isinstance(data.get("favorites"), list):
        imported = [
            {"call": f["call"].upper().strip(), "label": f.get("label", "").strip()}
            for f in data["favorites"] if isinstance(f, dict) and f.get("call", "").strip()
        ]
        if mode == "replace":
            favorites = imported
        else:
            by_call = {f["call"]: f for f in load_favorites()}
            for f in imported:
                by_call[f["call"]] = f
            favorites = list(by_call.values())
        save_favorites(favorites)
        result["favorites"] = len(favorites)

    if isinstance(data.get("asl_favorites"), list):
        imported = [
            {"node": f["node"].strip(), "label": f.get("label", "").strip()}
            for f in data["asl_favorites"] if isinstance(f, dict) and f.get("node", "").strip().isdigit()
        ]
        if mode == "replace":
            asl_favorites = imported
        else:
            by_node = {f["node"]: f for f in load_asl_favorites()}
            for f in imported:
                by_node[f["node"]] = f
            asl_favorites = list(by_node.values())
        save_asl_favorites(asl_favorites)
        result["asl_favorites"] = len(asl_favorites)

    if isinstance(data.get("bm_tg_favorites"), list):
        imported = [
            {"tg": str(f.get("tg", "")).strip(), "slot": str(f.get("slot", "")).strip(), "label": f.get("label", "").strip()}
            for f in data["bm_tg_favorites"]
            if isinstance(f, dict) and str(f.get("tg", "")).strip().isdigit() and str(f.get("slot", "")).strip() in ("1", "2")
        ]
        if mode == "replace":
            bm_tg_favorites = imported
        else:
            # Keyed by (tg, slot) together -- the same TG can legitimately
            # be a separate favorite on TS1 and TS2, unlike ASL favorites'
            # plain node-number key above.
            by_key = {(f["tg"], f["slot"]): f for f in load_bm_tg_favorites()}
            for f in imported:
                by_key[(f["tg"], f["slot"])] = f
            bm_tg_favorites = list(by_key.values())
        save_bm_tg_favorites(bm_tg_favorites)
        result["bm_tg_favorites"] = len(bm_tg_favorites)

    if isinstance(data.get("ircddb_favorites"), list):
        imported = [
            {"reflector": str(f.get("reflector", "")).strip().upper(), "label": f.get("label", "").strip()}
            for f in data["ircddb_favorites"]
            if isinstance(f, dict) and str(f.get("reflector", "")).strip()
        ]
        if mode == "replace":
            ircddb_favorites = imported
        else:
            by_reflector = {f["reflector"]: f for f in load_ircddb_favorites()}
            for f in imported:
                by_reflector[f["reflector"]] = f
            ircddb_favorites = list(by_reflector.values())
        save_ircddb_favorites(ircddb_favorites)
        result["ircddb_favorites"] = len(ircddb_favorites)

    if isinstance(data.get("cameras"), list):
        imported = [
            c for c in data["cameras"]
            if isinstance(c, dict) and c.get("id") and c.get("name") and c.get("type") in ("rtsp", "wyze", "bambu_a1")
        ]
        if mode == "replace":
            cameras = imported
        else:
            by_id = {c["id"]: c for c in load_cameras()}
            for c in imported:
                by_id[c["id"]] = c
            cameras = list(by_id.values())
        save_cameras(cameras)
        result["cameras"] = len(cameras)
        for c in imported:
            camera_manager.remove(c["id"])  # drop any live worker so it reconnects with the (possibly new) config

    if isinstance(data.get("settings"), dict):
        if mode == "replace":
            new_settings = data["settings"]
        else:
            new_settings = load_settings()
            new_settings.update(data["settings"])
        save_settings(new_settings)
        result["settings"] = True
        # Rebuild every settings-dependent client, same as /api/settings does
        # on every save -- an imported settings block can change any of these.
        _rebuild_qrz_client()
        monitor.set_radioid_enabled(new_settings.get("radioid_enabled", True))
        _rebuild_aprs_client()
        _rebuild_mqtt_client()
        _rebuild_aprs_messenger()
        _rebuild_aprs_inbox()
        _rebuild_wsjtx()
        _rebuild_hamalert()
        _rebuild_brandmeister_lh()
        _rebuild_qrz_logbook()
        _rebuild_rbn()
        _rebuild_dxcluster()
        _rebuild_deck()

    return jsonify({"ok": True, "result": result})


def _mqtt_publish_loop():
    """Publishes current hotspot state to MQTT on the same cadence as the
    main poll loop. Decoupled from FleetMonitor itself -- just reads its
    snapshot() the same way /api/data does. Also publishes the Rig Panel's
    live state here (publish_rig_state() no-ops internally when rig MQTT
    publishing isn't enabled) rather than a second loop/thread."""
    while True:
        if mqtt_pub.enabled:
            for entry in monitor.snapshot().values():
                mqtt_pub.publish_state(entry)
            mqtt_pub.publish_rig_state(rig_panel_poller.snapshot())
        time.sleep(config.MQTT_PUBLISH_INTERVAL)


def _aprs_alert_loop():
    """Checks every hotspot's snapshot each poll cycle and lets AprsMessenger
    decide whether a favorite-active alert should fire (rising edge +
    cooldown, handled inside check_and_send)."""
    while True:
        if aprs_msg.enabled:
            for entry in monitor.snapshot().values():
                aprs_msg.check_and_send(entry)
        time.sleep(config.POLL_INTERVAL)


_push_prev = {}       # hotspot_id -> {"status", "is_active", "active_call"}
_push_cooldown = {}   # (hotspot_id, kind) -> last-sent epoch


def _push_dispatch(title: str, body: str, tag: str, url: str = "/mobile") -> None:
    """Send one notification to every registered browser, pruning any that
    come back gone. Never raises (PushClient.send_all already swallows).
    `url` is where a tap lands -- the mobile view deep-links a specific
    hotspot's glanceable view via /mobile?focus=<id> (PR 6)."""
    subs = storage_mod.load_push_subscriptions()
    if not subs:
        return
    _, _, expired = push_client.send_all(subs, {
        "title": title, "body": body, "tag": tag, "url": url,
    })
    for ep in expired:
        storage_mod.remove_push_subscription(ep)


def _push_maybe(hotspot_id: str, kind: str, now: float, title: str, body: str) -> None:
    """Fire a push for (hotspot, kind) unless the per-hotspot prefs
    (PR 5) opt it out or mute it, or one went out within the cooldown."""
    pref = storage_mod.notification_pref_for(hotspot_id)
    muted_until = pref.get("muted_until")
    if muted_until and now < muted_until:
        return
    if kind in ("offline", "online", "warm") and not pref.get("offline", True):
        return
    if kind == "call" and not pref.get("call_start", False):
        return
    if now - _push_cooldown.get((hotspot_id, kind), 0) < config.PUSH_ALERT_COOLDOWN_SEC:
        return
    _push_cooldown[(hotspot_id, kind)] = now
    _push_dispatch(title, body, f"pocket-dash-{kind}-{hotspot_id}",
                   url=f"/mobile?focus={hotspot_id}")


def _push_alert_tick() -> None:
    """One pass: diff the current snapshot against _push_prev and fire a
    push for each transition. A hotspot not yet in _push_prev is only
    seeded (no alert) -- so a restart never blasts an alert for something
    already offline / mid-call."""
    if not (push_client.configured and storage_mod.load_push_subscriptions()):
        return
    snap = monitor.snapshot()
    now = time.time()
    for hid, entry in snap.items():
        name = entry.get("name") or hid
        status = entry.get("status")
        is_active = bool(entry.get("is_active"))
        call = entry.get("active_call")
        prev = _push_prev.get(hid)

        if prev is not None:
            if prev["status"] != "Offline" and status == "Offline":
                _push_maybe(hid, "offline", now,
                            f"\U0001F534 {name} offline", "Stopped responding")
            elif prev["status"] == "Offline" and status not in ("Offline", None):
                _push_maybe(hid, "online", now,
                            f"\U0001F7E2 {name} back online", "")
            if (status != "Offline" and not prev["is_active"]
                    and is_active and call):
                tg = entry.get("talkgroup")
                _push_maybe(hid, "call", now,
                            f"\U0001F4FB {call} active",
                            name + (f" · TG {tg}" if tg else ""))

        _push_prev[hid] = {"status": status, "is_active": is_active,
                           "active_call": call}
    for gone in [k for k in _push_prev if k not in snap]:
        _push_prev.pop(gone, None)


_warm_watcher = health_history.WarmWatcher()


def _health_loop():
    """Hotspot health history (health_history.py): every SAMPLE_SEC, one
    sample per hotspot from monitor.snapshot() -- no extra SSH -- plus the
    "running warm" / "cooled down" hotspot events."""
    # Pick up where a restart left off, so a hotspot that's still warm
    # doesn't re-announce itself.
    for ev in reversed(monitor.fleet_events()):
        if ev.get("kind") in ("warm", "cool") and ev.get("id"):
            _warm_watcher.seed(ev["id"], ev["kind"] == "warm")
    time.sleep(60)
    while True:
        try:
            settings = load_settings()
            samples = health_history.sample_from_snapshot(load_hotspots(), monitor.snapshot())
            health_history.record(samples)
            warm_c = float(settings.get("health_warm_c", 70))
            names = {h["id"]: h.get("name", h["id"]) for h in load_hotspots()}
            for hid, kind, temp in _warm_watcher.update(samples, warm_c):
                monitor.record_health_event(hid, kind, temp)
                if kind == "warm" and push_client.configured:
                    _push_maybe(hid, "warm", time.time(),
                                f"\U0001F321 {names.get(hid, hid)} running warm", f"{temp:.0f}°C")
        except Exception as e:  # never let this loop die
            print(f"[health] loop error: {type(e).__name__}: {e}", flush=True)
        time.sleep(health_history.SAMPLE_SEC)


@app.route("/api/hotspot_health")
def api_hotspot_health():
    """Hotspot Health card (all enabled hotspots, `days` default 7) or one
    hotspot's full detail for the Health drawer (`id=`, with events and
    chart series)."""
    settings = load_settings()
    days = request.args.get("days", default=7, type=int)
    hid = request.args.get("id")
    hotspots = [h for h in load_hotspots() if h.get("enabled", True)]
    ids = [hid] if hid else [h["id"] for h in hotspots]
    out = health_history.summary(ids, days=days, warm_c=float(settings.get("health_warm_c", 70)), detail=bool(hid))
    out["names"] = {h["id"]: h.get("name", h["id"]) for h in hotspots}
    out["portable"] = [h["id"] for h in hotspots if h.get("portable")]
    out["types"] = {h["id"]: h.get("type", "wpsd") for h in hotspots}
    return jsonify(out)


def _sat_alert_loop():
    """Satellite pass alerts (sat_alerts.py): once a minute, raise an alert
    for any qualifying pass inside the lead time, and push it to Pocket Dash
    phones when asked. Quiet hours are enforced inside tick() itself, so they
    cover the card and the phone alike."""
    time.sleep(20)
    while True:
        try:
            settings = load_settings()
            qth = grid_to_latlon(settings.get("station_grid", ""))
            new = sat_alerter.tick(settings, satellite_tracker, qth)
            if new and settings.get("sat_alert_push", True) and push_client.configured:
                now = time.time()
                for ev in new:
                    title, body = sat_push_text(ev, now)
                    _push_dispatch(title, body, f"sat-{ev.get('norad_id')}-{int(ev['aos_epoch'])}")
        except Exception as e:  # never let this loop die
            print(f"[sat_alerts] loop error: {type(e).__name__}: {e}", flush=True)
        time.sleep(60)


@app.route("/api/sat_alerts")
def api_sat_alerts():
    settings = load_settings()
    has_loc = grid_to_latlon(settings.get("station_grid", "")) is not None
    return jsonify(sat_alerter.status(settings, has_loc))


def _push_alert_loop():
    """Fires a web-push notification on the same online<->offline and
    idle->active transitions mqtt_publisher.py / the fleet-event log
    already track -- detected from monitor.snapshot() here, NOT threaded
    through monitor.py (same decoupled-background-loop pattern as
    _aprs_alert_loop / _mqtt_publish_loop).

    PR 4: notify on every hotspot, no per-hotspot filtering yet (that's
    notification_prefs.json in PR 5); a per-(hotspot, kind) cooldown
    covers a flapping node or a busy repeater."""
    while True:
        try:
            _push_alert_tick()
        except Exception as e:  # never let this loop die
            print(f"[push] alert loop error: {type(e).__name__}: {e}", flush=True)
        time.sleep(config.POLL_INTERVAL)


def _qrz_logbook_loop():
    """Pulls newly-logged QSOs from QRZ Logbook into qsos.json on a slow
    cadence, and (less often) re-checks unconfirmed ones for a
    confirmation flip -- both handled inside QrzLogbookClient.sync(),
    which never raises. Separate background thread, decoupled from the
    poll loop, same pattern as _aprs_alert_loop / _mqtt_publish_loop."""
    time.sleep(15)  # let startup settle before the first network round-trip
    while True:
        try:
            if qrz_logbook_client.enabled:
                qrz_logbook_client.sync(
                    monitor.lookup_caller_info,
                    load_settings().get("station_grid", ""),
                )
        except Exception as e:  # noqa: BLE001 -- sync() already swallows its own; belt and braces
            print(f"[qrz_logbook] loop error: {type(e).__name__}: {e}", flush=True)
        time.sleep(config.QRZ_LOGBOOK_SYNC_INTERVAL)


def _wfweb_logbook_loop():
    """Pulls new QSOs from wfweb's own server-side ADIF logbook into
    qsos.json on a fast (local-LAN, no rate limit) cadence, forwarding
    genuinely new ones to QRZ Logbook -- both handled inside
    WfwebLogbookClient.sync(), which never raises. Same decoupled
    background-thread pattern as _qrz_logbook_loop above.

    qrz_logbook_client is always passed through, regardless of its own
    separate qrz_logbook_enabled (read-sync) toggle -- same reasoning
    QRZ Quick Log already uses: a QRZ API key being configured is what
    gates a push, not whether historical QRZ sync happens to be on.
    insert_qso() itself raises cleanly if no key is set, which sync()
    already catches as a best-effort QRZ push, so this is safe either
    way."""
    time.sleep(15)  # let startup settle before the first network round-trip
    while True:
        try:
            if wfweb_logbook_client.enabled:
                wfweb_logbook_client.sync(
                    qrz_logbook_client,
                    monitor.lookup_caller_info,
                    load_settings().get("station_grid", ""),
                )
        except Exception as e:  # noqa: BLE001 -- sync() already swallows its own; belt and braces
            print(f"[wfweb_logbook] loop error: {type(e).__name__}: {e}", flush=True)
        time.sleep(config.WFWEB_LOGBOOK_SYNC_INTERVAL)


def _sstv_controller_loop():
    """Drives the SSTV idle/tune/yield state machine every couple of
    seconds. tick() never raises. Separate thread, same pattern as
    _qrz_logbook_loop / _aprs_alert_loop -- reads the receiver's own
    live rig state, so it needs nothing threaded through monitor.py."""
    time.sleep(10)  # let the WebSocket connect before the first decision
    while True:
        sstv_controller.tick()
        time.sleep(2)


def main():
    threading.Thread(target=_sstv_controller_loop, daemon=True).start()
    deck.start()
    threading.Thread(target=monitor.run_forever, daemon=True).start()
    threading.Thread(target=monitor.run_slow_checks_forever, daemon=True).start()
    threading.Thread(target=_mqtt_publish_loop, daemon=True).start()
    threading.Thread(target=_aprs_alert_loop, daemon=True).start()
    threading.Thread(target=_push_alert_loop, daemon=True).start()
    threading.Thread(target=_sat_alert_loop, daemon=True).start()
    threading.Thread(target=_health_loop, daemon=True).start()
    threading.Thread(target=_qrz_logbook_loop, daemon=True).start()
    threading.Thread(target=_wfweb_logbook_loop, daemon=True).start()
    threading.Thread(target=digipi_monitor.run_forever, daemon=True).start()
    threading.Thread(target=openspot_manager.run_forever, daemon=True).start()
    threading.Thread(target=audio_manager.run_forever, daemon=True).start()
    threading.Thread(target=rig_panel_poller.run_forever, daemon=True).start()
    # waitress, not Flask's own dev server -- see CLAUDE.md gotcha on why
    # this must stay a single process (no --workers-style forking): the
    # FleetMonitor/camera/APRS-inbox background threads started above are
    # all in-process singletons, and a second process would duplicate every
    # SSH poll, ffmpeg camera worker, and APRS-IS login.
    waitress.serve(app, host=config.HOST, port=config.PORT, threads=config.WAITRESS_THREADS)


if __name__ == "__main__":
    main()
