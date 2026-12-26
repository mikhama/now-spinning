import atexit
import ipaddress
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time

from flask import Flask, Response, jsonify, request
from flask_sock import Sock

from api.mock_data import RECORDS, STYLI
from api.nfc_coordinator import NfcCoordinator, NfcShuttingDown
from api.playback_status import run_playback_status_publisher, verify_rpm_sensor_ready
from api.session_history import SessionHistoryTracker
from api.stylus_hours import StylusHoursTracker
from lib.nfc import initialize_backend as initialize_nfc_backend

app = Flask(__name__, static_folder="../ui", static_url_path="")
app.logger.setLevel(logging.INFO)
sock = Sock(app)

# Connected WebSocket clients for event broadcasting
connected_clients: set = set()
TEMPERATURE_PATH = "/sys/class/thermal/thermal_zone0/temp"
TEMPERATURE_PUBLISH_INTERVAL_SECONDS = 30
temperature_publisher_started = False
temperature_publisher_lock = threading.Lock()
playback_status_publisher_started = False
playback_status_publisher_lock = threading.Lock()
nfc_coordinator_started = False
nfc_coordinator_thread = None
nfc_coordinator_lock = threading.RLock()
NFC_SHUTDOWN_TIMEOUT_SECONDS = 5
shutdown_started = threading.Event()
shutdown_cleanup_lock = threading.Lock()
shutdown_result = False
shutdown_signal_in_progress = False
shutdown_hooks_installed = False
previous_signal_handlers = {}

# Runtime event state used to seed newly connected clients without fabricating
# a default record.
runtime_state = {
    "stylus_hours": {},
    "temperature_c": None,
    "current_record_id": None,
    "last_scan_data": None,
    "status": "idle",
    "status_time": None,
}


class SensorReadinessError(RuntimeError):
    pass


def update_runtime_state(message):
    event = message.get("event")
    data = message.get("data") or {}

    if event == "stylus_hours":
        stylus_id = data.get("stylus_id")
        hours = data.get("hours")
        if stylus_id is not None and hours is not None:
            runtime_state["stylus_hours"][str(stylus_id)] = hours
    elif event == "temperature_c":
        if "temp_c" in data:
            runtime_state["temperature_c"] = data.get("temp_c")
    elif event == "current_record":
        runtime_state["current_record_id"] = data.get("record_id")
        runtime_state["last_scan_data"] = None
    elif event == "scan":
        record_id = data.get("record_id")
        if record_id is not None:
            runtime_state["last_scan_data"] = data
            runtime_state["current_record_id"] = record_id
        elif runtime_state["last_scan_data"] is None and runtime_state["current_record_id"] is None:
            runtime_state["last_scan_data"] = data
    elif event == "status":
        status = data.get("status")
        if status is not None:
            runtime_state["status"] = status
            runtime_state["status_time"] = data.get("time") if status == "play" else None


def build_initial_events():
    events = []

    for stylus_id, hours in runtime_state["stylus_hours"].items():
        events.append({"event": "stylus_hours", "data": {"hours": hours, "stylus_id": stylus_id}})

    temperature_c = runtime_state.get("temperature_c")
    events.append({"event": "temperature_c", "data": {"temp_c": temperature_c}})

    if runtime_state["last_scan_data"] is not None:
        events.append({"event": "scan", "data": runtime_state["last_scan_data"]})
    elif runtime_state["current_record_id"] is not None:
        events.append({"event": "current_record", "data": {"record_id": runtime_state["current_record_id"]}})

    status = runtime_state.get("status")
    if status is not None:
        status_event = {"status": status}
        if runtime_state.get("status_time") is not None:
            status_event["time"] = runtime_state["status_time"]
        events.append({"event": "status", "data": status_event})

    return events


def is_boardless_mode():
    return os.environ.get("BOARDLESS_MODE", "").lower() == "true"


def is_kiosk_shutdown_enabled():
    return os.environ.get("KIOSK_SHUTDOWN_ENABLED", "").lower() == "true"


def verify_nfc_sensor_ready(initialize_backend=initialize_nfc_backend):
    initialize_backend()


def verify_required_sensors_ready(
    *,
    boardless_mode=is_boardless_mode,
    verify_nfc=verify_nfc_sensor_ready,
    verify_rpm=verify_rpm_sensor_ready,
):
    if boardless_mode():
        return False

    try:
        verify_nfc()
    except Exception as error:
        raise SensorReadinessError(f"NFC sensor readiness check failed: {error}") from error

    try:
        verify_rpm()
    except Exception as error:
        raise SensorReadinessError(f"RPM sensor readiness check failed: {error}") from error

    return True


def create_stylus_hours_tracker():
    from api.services.db.database import get_active_stylus_hours, increment_stylus_hours, init_db

    def get_active_stylus():
        init_db()
        return get_active_stylus_hours()

    def increment(stylus_id, delta_hours):
        init_db()
        return increment_stylus_hours(stylus_id, delta_hours)

    return StylusHoursTracker(
        get_active_stylus=get_active_stylus,
        increment_stylus_hours=increment,
    )


stylus_hours_tracker = create_stylus_hours_tracker()


def create_session_history_tracker():
    from api.services.db import database

    def record_exists(record_id):
        database.init_db()
        return database.record_exists(record_id)

    return SessionHistoryTracker(record_exists, database.save_playback_sessions)


session_history_tracker = create_session_history_tracker()


def read_pi_temperature_c():
    try:
        with open(TEMPERATURE_PATH, "r") as temp_file:
            millidegrees = int(temp_file.read().strip())
            return millidegrees / 1000
    except (FileNotFoundError, OSError, ValueError) as e:
        app.logger.error("Failed to read Pi temperature: %s", e)
        return None


def publish_temperature_once(read_temperature=read_pi_temperature_c, broadcast=None):
    temp_c = read_temperature()
    message = {"event": "temperature_c", "data": {"temp_c": temp_c}}
    if broadcast is None:
        broadcast = broadcast_message
    broadcast(message)
    return message


def run_temperature_publisher(interval_seconds=TEMPERATURE_PUBLISH_INTERVAL_SECONDS):
    while True:
        publish_temperature_once()
        time.sleep(interval_seconds)


def start_temperature_publisher():
    global temperature_publisher_started
    with temperature_publisher_lock:
        if temperature_publisher_started:
            return False
        temperature_publisher_started = True

    thread = threading.Thread(target=run_temperature_publisher, daemon=True)
    thread.start()
    return True


def start_playback_status_publisher():
    global playback_status_publisher_started
    with playback_status_publisher_lock:
        if playback_status_publisher_started:
            return False
        playback_status_publisher_started = True

    thread = threading.Thread(
        target=run_playback_status_publisher,
        kwargs={"broadcast": broadcast_message, "logger": app.logger},
        daemon=True,
    )
    thread.start()
    return True


def terminate_kiosk_runner():
    parent_pid = os.getppid()
    if parent_pid > 1:
        os.kill(parent_pid, signal.SIGTERM)


def render_index_html():
    index_path = os.path.join(app.static_folder, "index.html")
    with open(index_path, encoding="utf-8") as index_file:
        html = index_file.read()

    if is_boardless_mode():
        html = html.replace("<html ", '<html data-boardless-mode="true" ', 1)

    return html


def broadcast_message(message, *, exclude_client=None):
    # Status becomes authoritative under the same lock used by activation.
    # Keep socket I/O outside this lock.
    with stylus_hours_tracker.lock:
        messages = [message]
        update_runtime_state(message)
        if not shutdown_started.is_set():
            try:
                session_history_tracker.process_message(message, runtime_state["current_record_id"])
            except Exception:
                app.logger.exception("Failed to track playback history")
            try:
                messages.extend(stylus_hours_tracker.process_message(message, persist=False))
            except Exception:
                app.logger.exception("Failed to track stylus usage")
            try:
                data = message.get("data") or {}
                if message.get("event") == "status" and data.get("status") == "stop":
                    flush_pending_stylus_usage()
                elif stylus_hours_tracker.pending_seconds >= stylus_hours_tracker.flush_interval_seconds:
                    _save_playback_usage(periodic=True)
                elif session_history_tracker.checkpoint_due:
                    if not session_history_tracker.flush_pending():
                        raise RuntimeError("Pending playback history could not be persisted")
            except Exception:
                app.logger.exception("Failed to persist playback usage")
        for outbound_message in messages[1:]:
            update_runtime_state(outbound_message)

    for outbound_message in messages:
        payload = json.dumps(outbound_message)
        for client in list(connected_clients):
            if client is exclude_client:
                continue
            try:
                client.send(payload)
            except Exception:
                connected_clients.discard(client)


def persist_link_success(record_id):
    from api.services.db.database import init_db, mark_record_linked

    init_db()
    return mark_record_linked(record_id)


nfc_coordinator = NfcCoordinator(
    broadcast=broadcast_message,
    persist_link_success=persist_link_success,
    logger=app.logger,
)


def start_nfc_coordinator():
    global nfc_coordinator_started, nfc_coordinator_thread
    if is_boardless_mode():
        return False

    with nfc_coordinator_lock:
        if nfc_coordinator_started or shutdown_started.is_set() or nfc_coordinator.shutting_down:
            return False
        thread = threading.Thread(target=nfc_coordinator.run_forever, daemon=True, name="nfc-worker")
        nfc_coordinator_thread = thread
        try:
            thread.start()
        except Exception:
            nfc_coordinator_thread = None
            raise
        nfc_coordinator_started = True

    return True


@app.route("/")
def index():
    return Response(render_index_html(), mimetype="text/html")


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------

@app.get("/records")
def list_records():
    from api.services.db.database import get_all_records, init_db
    init_db()
    rows = get_all_records()
    records = []
    for row in rows:
        sides = json.loads(row["sides"]) if isinstance(row["sides"], str) else row["sides"]
        cover_name = row["release_id"] if row["part"] is None else f'{row["release_id"]}-{row["part"]}'
        records.append({
            "id": row["id"],
            "release_id": row["release_id"],
            "master_id": row["master_id"],
            "title": row["title"],
            "artist": row["artist"],
            "cover_image": "images/albums/" + cover_name + ".jpeg",
            "linked": bool(row["linked"]),
            "sides": sides,
        })
    return jsonify(records)


@app.get("/records/<id>")
def get_record(id):
    record = RECORDS.get(id)
    if record is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify(record.model_dump())


@app.post("/records/<id>/link")
def link_record(id):
    from api.services.db.database import init_db, mark_record_linked

    init_db()
    if not mark_record_linked(id):
        return jsonify({"error": "Not found"}), 404
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Styli
# ---------------------------------------------------------------------------

@app.get("/styli")
def list_styli():
    from api.services.db.database import get_all_styli, init_db

    init_db()
    styli = get_all_styli()
    if styli:
        return jsonify(styli)
    return jsonify([s.model_dump() for s in STYLI.values()])


@app.get("/styli/<id>")
def get_stylus(id):
    from api.services.db.database import get_all_styli, init_db

    init_db()
    styli = get_all_styli()
    for stylus in styli:
        if stylus["id"] == str(id):
            return jsonify(stylus)

    stylus = STYLI.get(id) if not styli else None
    if stylus is None:
        return jsonify({"error": "Not found"}), 404
    return jsonify(stylus.model_dump())


@app.post("/styli/<id>/reset")
def reset_stylus(id):
    from api.services.db.database import init_db, reset_stylus_hours

    with stylus_hours_tracker.lock:
        init_db()
        if not reset_stylus_hours(id):
            return jsonify({"error": "Not found"}), 404
        stylus_hours_tracker.reset_stylus(id)
        runtime_state["stylus_hours"][str(id)] = 0
    return jsonify({"success": True})


@app.post("/styli/<id>/activate")
def activate_stylus(id):
    from api.services.db import database

    with stylus_hours_tracker.lock:
        if runtime_state["status"] == "play":
            return jsonify({"error": "Stop playback before selecting a stylus"}), 409
        try:
            database.init_db()
            stylus = next((s for s in database.get_all_styli() if s["id"] == str(id)), None)
            if stylus is None:
                return jsonify({"error": "Not found"}), 404
            if not stylus["active"]:
                flush_pending_stylus_usage()
            stylus_hours_tracker.activate_stylus(stylus, database.activate_stylus)
        except LookupError:
            return jsonify({"error": "Not found"}), 404
        except Exception:
            app.logger.exception("Failed to activate stylus %s", id)
            return jsonify({"error": "Could not save stylus selection"}), 500
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------

REPO_URL = "git@github.com:mikhama/my-musical-journey.git"
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP_REPO_DIR = os.path.join(PROJECT_ROOT, "tmp", "my-musical-journey")
IMAGES_DEST = os.path.join(PROJECT_ROOT, "ui", "images", "albums")


@app.get("/sync/status")
def sync_status():
    from api.services.db.database import get_last_sync_date, init_db
    init_db()
    last = get_last_sync_date()
    return jsonify({"last_sync": last})


@app.post("/sync")
def sync():
    from api.services.db.database import (
        init_db,
        get_last_sync_date,
        update_sync_date,
        upsert_records,
        upsert_styli,
    )
    from api.services.sync.data_extractor import copy_images, extract_data
    from api.services.sync.git_sync import clone_or_pull

    def generate():
        try:
            init_db()
            last = get_last_sync_date()
            status_text = "Last updated " + (last if last else "never")
            yield "data: " + json.dumps({"status": status_text}) + "\n\n"

            yield "data: " + json.dumps({"status": "Downloading collection"}) + "\n\n"
            clone_or_pull(REPO_URL, TMP_REPO_DIR)

            yield "data: " + json.dumps({"status": "Updating database"}) + "\n\n"
            styli, records = extract_data(TMP_REPO_DIR)

            if not records:
                yield "data: " + json.dumps({"status": "Sync warning: 0 records found"}) + "\n\n"

            upsert_styli(styli)
            upsert_records(records)
            copy_images(TMP_REPO_DIR, IMAGES_DEST)
            update_sync_date()

            yield "data: " + json.dumps({"status": "Sync complete"}) + "\n\n"
        except Exception as e:
            app.logger.error("Sync error: %s", e, exc_info=True)
            yield "data: " + json.dumps({"status": "Sync error"}) + "\n\n"

    return Response(generate(), mimetype="text/event-stream")


# ---------------------------------------------------------------------------
# Server control
# ---------------------------------------------------------------------------

@app.post("/shutdown")
def shutdown():
    try:
        loopback = ipaddress.ip_address(request.remote_addr or "").is_loopback
    except ValueError:
        loopback = False
    if not is_kiosk_shutdown_enabled() or is_boardless_mode() or sys.platform != "linux" or not loopback:
        return jsonify({"error": "Shutdown is disabled; requires a local Linux kiosk outside boardless mode"}), 403

    try:
        flush_pending_stylus_usage()
    except Exception:
        app.logger.exception("Failed to persist playback usage before shutdown")
        return jsonify({"error": "Could not save playback history or stylus usage; shutdown aborted"}), 500

    try:
        subprocess.run(
            ["sudo", "-n", "/usr/bin/systemctl", "poweroff"],
            check=True,
            timeout=5,
            capture_output=True,
        )
    except (OSError, subprocess.SubprocessError):
        app.logger.exception("Failed to request system poweroff")
        return jsonify({"error": "Could not request poweroff; check the kiosk user's poweroff permission"}), 500
    return jsonify({"success": True})


@app.post("/kiosk/exit")
def kiosk_exit():
    if not is_kiosk_shutdown_enabled():
        return jsonify({"error": "Kiosk shutdown is disabled"}), 403
    if is_boardless_mode():
        return jsonify({"error": "Kiosk exit is disabled in boardless mode"}), 403

    try:
        flush_pending_stylus_usage()
        threading.Timer(0.1, terminate_kiosk_runner).start()
    except Exception:
        app.logger.exception("Failed to request kiosk exit")
        return jsonify({"error": "Could not save playback history or stylus usage, or request kiosk exit"}), 500
    return jsonify({"success": True})


def flush_pending_stylus_usage():
    """Save both usage trackers at an existing application checkpoint."""
    with stylus_hours_tracker.lock:
        _save_playback_usage()


def _save_playback_usage(*, periodic=False):
    # Called under the playback lock. Neither failure may skip the other save.
    errors = []
    saves = (
        ("playback history", session_history_tracker.flush_pending),
        ("stylus usage", stylus_hours_tracker.flush_periodic if periodic else stylus_hours_tracker.flush_pending),
    )
    for name, save in saves:
        try:
            if save() is False:
                raise RuntimeError(f"Pending {name} could not be persisted")
        except Exception as error:
            app.logger.exception("Failed to save %s", name)
            errors.append(error)
    if errors:
        raise RuntimeError("Playback usage could not be persisted") from errors[0]


def shutdown_application():
    global nfc_coordinator_thread, shutdown_result
    # A repeated signal or caller must not start another cleanup or wait.
    if not shutdown_cleanup_lock.acquire(blocking=False):
        return False
    try:
        if shutdown_started.is_set():
            # Retry pending writes after failed cleanup without rerunning NFC cleanup.
            if session_history_tracker.pending_seconds or stylus_hours_tracker.pending_seconds:
                try:
                    flush_pending_stylus_usage()
                    shutdown_result = nfc_coordinator.cleanup_succeeded is True
                except Exception:
                    app.logger.exception("Failed to persist playback usage during repeated cleanup")
                    shutdown_result = False
            return shutdown_result
        with stylus_hours_tracker.lock:
            shutdown_started.set()
        deadline = time.monotonic() + NFC_SHUTDOWN_TIMEOUT_SECONDS
        app.logger.info("Application shutdown started (NFC wait limit=%ss)", NFC_SHUTDOWN_TIMEOUT_SECONDS)
        nfc_clean = False
        try:
            with nfc_coordinator_lock:
                nfc_coordinator.stop()
                if nfc_coordinator_thread is None:
                    # A stopped worker closes an existing backend after startup failure.
                    nfc_coordinator_thread = threading.Thread(
                        target=nfc_coordinator.run_forever, daemon=True, name="nfc-cleanup",
                    )
                    nfc_coordinator_thread.start()
                thread = nfc_coordinator_thread
            thread.join(max(0, deadline - time.monotonic()))
            if thread.is_alive():
                app.logger.error("NFC shutdown incomplete after %ss; worker remains active; continue exit",
                                 NFC_SHUTDOWN_TIMEOUT_SECONDS)
            else:
                nfc_clean = nfc_coordinator.cleanup_succeeded is True
                app.logger.info("NFC shutdown finished (cleanup_succeeded=%s)", nfc_clean)
        except Exception:
            app.logger.exception("NFC shutdown incomplete; continue exit")

        persisted = False
        try:
            flush_pending_stylus_usage()
            persisted = True
        except Exception:
            app.logger.exception("Failed to persist playback usage during application cleanup")
        shutdown_result = nfc_clean and persisted
        app.logger.info("Application cleanup finished (nfc_clean=%s, usage_saved=%s)", nfc_clean, persisted)
        return shutdown_result
    finally:
        shutdown_cleanup_lock.release()


def shutdown_signal_handler(signum, frame):
    global shutdown_signal_in_progress
    if shutdown_signal_in_progress or shutdown_cleanup_lock.locked():
        return
    shutdown_signal_in_progress = True
    app.logger.info("Termination signal received (signal=%s)", signum)
    shutdown_application()
    previous_handler = previous_signal_handlers.get(signum)
    if callable(previous_handler):
        previous_handler(signum, frame)
    elif signum == signal.SIGINT:
        raise KeyboardInterrupt
    else:
        raise SystemExit(0)


def install_shutdown_hooks():
    global shutdown_hooks_installed
    if shutdown_hooks_installed:
        return False

    atexit.register(shutdown_application)
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous_signal_handlers[signum] = signal.getsignal(signum)
        signal.signal(signum, shutdown_signal_handler)
    shutdown_hooks_installed = True
    return True


def start_api_server(
    *,
    install_hooks=install_shutdown_hooks,
    verify_sensors=verify_required_sensors_ready,
    start_temperature=start_temperature_publisher,
    start_playback=start_playback_status_publisher,
    start_nfc=start_nfc_coordinator,
    run_flask=None,
):
    if run_flask is None:
        run_flask = lambda: app.run(host="0.0.0.0", port=5000)

    try:
        install_hooks()
        verify_sensors()
        start_temperature()
        start_playback()
        start_nfc()
        return run_flask()
    finally:
        shutdown_application()


# ---------------------------------------------------------------------------
# Events (boardless mode event publishing)
# ---------------------------------------------------------------------------

@app.post("/events")
def post_event():
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    event = data.get("event")
    event_data = data.get("data") or {}

    if event == "link_success":
        record_id = event_data.get("record_id")
        if not record_id:
            return jsonify({"error": "Missing record_id"}), 400

        if not persist_link_success(record_id):
            return jsonify({"error": "Not found"}), 404

    broadcast_message(data)
    return jsonify({"success": True})


@app.post("/nfc/mode")
def post_nfc_mode():
    if shutdown_started.is_set() or nfc_coordinator.shutting_down:
        return jsonify({"error": "NFC is shutting down"}), 503
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    mode = data.get("mode")
    if not mode:
        return jsonify({"error": "Missing mode"}), 400

    try:
        nfc_coordinator.set_mode(mode)
    except NfcShuttingDown as error:
        return jsonify({"error": str(error)}), 503
    return jsonify({"success": True})


@app.post("/nfc/write")
def post_nfc_write():
    if shutdown_started.is_set() or nfc_coordinator.shutting_down:
        return jsonify({"error": "NFC is shutting down"}), 503
    data = request.get_json(silent=True)
    if data is None:
        return jsonify({"error": "Invalid JSON"}), 400

    record_id = data.get("record_id")
    if not record_id:
        return jsonify({"error": "Missing record_id"}), 400

    try:
        nfc_coordinator.request_write(record_id, mode=data.get("mode"))
    except NfcShuttingDown as error:
        return jsonify({"error": str(error)}), 503
    return jsonify({"success": True})


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

@sock.route("/ws")
def ws(ws):
    connected_clients.add(ws)
    try:
        events = build_initial_events()
        for event in events:
            ws.send(json.dumps(event))
        while True:
            raw = ws.receive()
            if raw is None:
                break
            try:
                msg = json.loads(raw)
                broadcast_message(msg, exclude_client=ws)
            except (json.JSONDecodeError, TypeError):
                pass
    finally:
        connected_clients.discard(ws)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    start_api_server()
