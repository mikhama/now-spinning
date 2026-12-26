import io
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
import tempfile
import unittest
from copy import deepcopy
from unittest.mock import mock_open, patch

import api.main as api_main
from api.main import app, build_initial_events, is_boardless_mode, runtime_state
from api.services.db import database
from api.services.sync.data_extractor import extract_data
from api.stylus_hours_cli import main as stylus_hours_command


class LinkingApiTestCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.original_db_path = database.DB_PATH
        self.original_runtime_state = deepcopy(runtime_state)
        self.original_temperature_publisher_started = api_main.temperature_publisher_started
        self.original_playback_status_publisher_started = api_main.playback_status_publisher_started
        self.original_nfc_coordinator_started = api_main.nfc_coordinator_started
        self.original_nfc_coordinator_thread = api_main.nfc_coordinator_thread
        self.original_stylus_hours_tracker = api_main.stylus_hours_tracker
        self.original_shutdown_hooks_installed = api_main.shutdown_hooks_installed
        self.original_previous_signal_handlers = dict(api_main.previous_signal_handlers)
        database.DB_PATH = os.path.join(self.tmpdir.name, "now-spinning.db")
        database.init_db()
        api_main.stylus_hours_tracker = api_main.create_stylus_hours_tracker()
        history_patch = patch.object(api_main, "session_history_tracker", api_main.create_session_history_tracker())
        history_patch.start()
        self.addCleanup(history_patch.stop)
        self.client = app.test_client()
        self.cleanup_patch = patch("api.main.shutdown_application")
        self.cleanup_patch.start()
        self.addCleanup(self.cleanup_patch.stop)

    def tearDown(self):
        database.DB_PATH = self.original_db_path
        runtime_state.clear()
        runtime_state.update(self.original_runtime_state)
        api_main.temperature_publisher_started = self.original_temperature_publisher_started
        api_main.playback_status_publisher_started = self.original_playback_status_publisher_started
        api_main.nfc_coordinator_started = self.original_nfc_coordinator_started
        api_main.nfc_coordinator_thread = self.original_nfc_coordinator_thread
        api_main.stylus_hours_tracker = self.original_stylus_hours_tracker
        api_main.shutdown_hooks_installed = self.original_shutdown_hooks_installed
        api_main.previous_signal_handlers = self.original_previous_signal_handlers
        self.tmpdir.cleanup()

    def insert_record(self, record_id="1", linked=0):
        conn = database._get_connection()
        try:
            conn.execute(
                "INSERT INTO record (id, release_id, master_id, title, artist, sides, linked) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (record_id, "release-" + record_id, "master-" + record_id, "Title", "Artist", json.dumps([]), linked),
            )
            conn.commit()
        finally:
            conn.close()

    def get_linked_value(self, record_id="1"):
        conn = database._get_connection()
        try:
            row = conn.execute("SELECT linked FROM record WHERE id = ?", (record_id,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def insert_stylus(self, stylus_id="1", distance_hours=89.6, active=1):
        conn = database._get_connection()
        try:
            conn.execute(
                """
                INSERT INTO stylus (id, name, distance_hours, capacity_min_hours, capacity_max_hours, active)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (stylus_id, "Stylus " + stylus_id, distance_hours, 500, 1000, active),
            )
            conn.commit()
        finally:
            conn.close()

    def get_stylus_hours(self, stylus_id="1"):
        conn = database._get_connection()
        try:
            row = conn.execute("SELECT distance_hours FROM stylus WHERE id = ?", (stylus_id,)).fetchone()
            return row[0] if row else None
        finally:
            conn.close()

    def test_mark_record_linked_reports_updated_rows(self):
        self.insert_record("1", linked=0)

        self.assertTrue(database.mark_record_linked("1"))
        self.assertEqual(self.get_linked_value("1"), 1)
        self.assertFalse(database.mark_record_linked("999"))

    def test_is_record_linked_requires_matching_linked_row(self):
        self.insert_record("1", linked=0)
        self.insert_record("2", linked=1)

        self.assertFalse(database.is_record_linked("1"))
        self.assertTrue(database.is_record_linked("2"))
        self.assertFalse(database.is_record_linked("999"))

    def test_active_stylus_lookup_returns_active_row_or_none(self):
        self.assertIsNone(database.get_active_stylus_hours())

        self.insert_stylus("1", distance_hours=10.0, active=0)
        self.insert_stylus("2", distance_hours=25.5, active=1)

        self.assertEqual(database.get_active_stylus_hours(), {"id": "2", "hours": 25.5})

    def test_increment_stylus_hours_updates_existing_rows_only(self):
        self.insert_stylus("1", distance_hours=100.0)

        self.assertTrue(database.increment_stylus_hours("1", 0.25))
        self.assertEqual(self.get_stylus_hours("1"), 100.25)
        self.assertFalse(database.increment_stylus_hours("999", 0.25))
        self.assertEqual(self.get_stylus_hours("1"), 100.25)

    def test_stylus_hour_connection_uses_wal_and_full_synchronous(self):
        conn = database._get_connection()
        try:
            journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            synchronous = conn.execute("PRAGMA synchronous").fetchone()[0]
        finally:
            conn.close()

        self.assertEqual(journal_mode.lower(), "wal")
        self.assertEqual(synchronous, 2)

    def test_committed_stylus_increment_is_visible_from_new_connection(self):
        self.insert_stylus("1", distance_hours=100.0)

        self.assertTrue(database.increment_stylus_hours("1", 0.25))

        conn = database._get_connection()
        try:
            row = conn.execute("SELECT distance_hours FROM stylus WHERE id = ?", ("1",)).fetchone()
        finally:
            conn.close()
        self.assertEqual(row[0], 100.25)

    def test_records_link_endpoint_persists_or_returns_404(self):
        self.insert_record("1", linked=0)

        response = self.client.post("/records/1/link")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        self.assertEqual(self.get_linked_value("1"), 1)

        missing_response = self.client.post("/records/999/link")
        self.assertEqual(missing_response.status_code, 404)

    def test_stylus_reset_endpoint_persists_zero_hours(self):
        self.insert_stylus("1", distance_hours=89.6)
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:00"}})
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "04:00"}})

        response = self.client.post("/styli/1/reset")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        self.assertEqual(self.get_stylus_hours("1"), 0)
        self.assertEqual(runtime_state["stylus_hours"]["1"], 0)
        self.assertEqual(api_main.stylus_hours_tracker.pending_seconds, 0)

    def test_styli_endpoint_reads_persisted_hours_after_reset(self):
        self.insert_stylus("1", distance_hours=89.6)

        self.client.post("/styli/1/reset")
        response = self.client.get("/styli")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()[0]["hours"], 0)

    def sync_local_collection(self, styli):
        repo = Path(self.tmpdir.name) / "collection-repo"
        albums = repo / "data" / "albums"
        albums.mkdir(parents=True, exist_ok=True)
        (repo / "data" / "styli.json").write_text(json.dumps(styli))
        (repo / "data" / "collection.json").write_text(json.dumps([
            {"id": "01", "release_id": "123", "master_id": "456"},
        ]))
        (albums / "123.json").write_text(json.dumps({
            "title": "Test album", "artist": "Test artist", "sides": [],
        }))
        with patch("api.main.TMP_REPO_DIR", str(repo)):
            with patch("api.main.IMAGES_DEST", str(Path(self.tmpdir.name) / "images")):
                with patch("api.services.sync.git_sync.clone_or_pull") as download:
                    response = self.client.post("/sync")
                    body = response.get_data(as_text=True)
                    download.assert_called_once_with(api_main.REPO_URL, str(repo))
        self.assertEqual(response.status_code, 200)
        self.assertIn('"status": "Sync complete"', body)
        self.assertNotIn("Sync error", body)

    def test_collection_sync_preserves_local_totals_and_ignores_remote_hours(self):
        self.insert_stylus("1", distance_hours=102.4)  # Existing legacy total.
        self.insert_stylus("2", distance_hours=25.5, active=0)
        self.insert_stylus("3", distance_hours=30, active=0)
        self.insert_stylus("4", distance_hours=40, active=0)
        database.increment_stylus_hours("2", 0.25)
        database.set_stylus_hours("3", 97.3)
        database.reset_stylus_hours("4")
        self.assertEqual(self.client.post("/styli/3/activate").status_code, 200)

        remote = [
            {"id": str(number), "name": "Remote stylus", "distance_hours": 999}
            for number in range(1, 6)
        ] + [{"id": "6", "name": "New stylus without hours"}]
        self.sync_local_collection(remote)
        expected = {"1": 102.4, "2": 25.75, "3": 97.3, "4": 0, "5": 0, "6": 0}
        self.assertEqual({s["id"]: s["hours"] for s in database.get_all_styli()}, expected)
        self.assertEqual([s["id"] for s in database.get_all_styli() if s["active"]], ["3"])

        for stylus in remote:
            stylus.pop("distance_hours", None)
        self.sync_local_collection(remote)
        self.assertEqual({s["id"]: s["hours"] for s in database.get_all_styli()}, expected)
        self.assertEqual([s["id"] for s in database.get_all_styli() if s["active"]], ["3"])

    def test_init_db_adds_part_column_without_losing_data(self):
        self.insert_record("1", linked=1)
        self.insert_stylus("1", distance_hours=12.5)
        database.save_playback_sessions([("1", "2026-01-01T00:00:00Z", 60)])
        conn = database._get_connection()
        try:
            conn.execute("ALTER TABLE record DROP COLUMN part")
            conn.commit()
        finally:
            conn.close()

        for _ in range(2):
            database.init_db()
            record, = database.get_all_records()
            self.assertIsNone(record["part"])
            self.assertEqual((record["id"], record["release_id"], record["linked"]), ("1", "release-1", 1))
            self.assertEqual(database.get_all_styli()[0]["hours"], 12.5)
            self.assertEqual(len(database.get_playback_sessions()), 1)

    def test_sync_supports_release_parts(self):
        repo = Path(self.tmpdir.name) / "parts-repo"
        images_dest = Path(self.tmpdir.name) / "images"
        (repo / "data" / "albums").mkdir(parents=True)
        (repo / "images").mkdir()
        (repo / "data" / "styli.json").write_text("[]")
        collection = [
            {"id": "54", "release_id": "123", "master_id": "1"},
            {"id": "55", "release_id": "456", "master_id": "2", "part": 0},
            {"id": "56", "release_id": "456", "master_id": "2", "part": 1},
        ]

        def add_album(name):
            (repo / "data" / "albums" / (name + ".json")).write_text(json.dumps({
                "title": "Album " + name, "artist": "Artist",
                "sides": [{"side_label": "A", "tracks": [{"title": "Song " + name, "time": "1:00"}]}],
            }))
            (repo / "images" / (name + ".jpeg")).write_bytes(b"cover")

        def sync():
            (repo / "data" / "collection.json").write_text(json.dumps(collection))
            with patch("api.main.TMP_REPO_DIR", str(repo)), patch("api.main.IMAGES_DEST", str(images_dest)), \
                    patch("api.services.sync.git_sync.clone_or_pull"):
                self.assertIn("Sync complete", self.client.post("/sync").get_data(as_text=True))
            return {r["id"]: r for r in self.client.get("/records").get_json()}

        for name in ("123", "456-0", "456-1"):
            add_album(name)
        records = sync()
        self.assertEqual(len(records), 3)
        for record_id, release_id, name in (("54", "123", "123"), ("55", "456", "456-0"), ("56", "456", "456-1")):
            record = records[record_id]
            self.assertEqual(record["release_id"], release_id)
            self.assertEqual(record["title"], "Album " + name)
            self.assertEqual(record["sides"][0]["tracks"][0]["title"], "Song " + name)
            self.assertEqual(record["cover_image"], "images/albums/" + name + ".jpeg")
            self.assertTrue((images_dest / (name + ".jpeg")).is_file())

        self.assertEqual(self.client.post("/records/55/link").status_code, 200)
        del collection[1]["part"]
        add_album("456")
        record = sync()["55"]
        self.assertEqual(record["cover_image"], "images/albums/456.jpeg")
        self.assertTrue(record["linked"])

        # A missing part must not silently use the whole-release file.
        (repo / "data" / "albums" / "456-1.json").unlink()
        with self.assertRaisesRegex(FileNotFoundError, r"456-1\.json"):
            extract_data(str(repo))

    def test_fresh_app_process_loads_offline_total_after_sync(self):
        self.insert_stylus("1", distance_hours=102.4)
        # The child imports the actual app and creates a fresh tracker against
        # this disposable database. No server, hardware, or credentials are used.
        restart_check = """
import json
import sys
from api.services.db import database
database.DB_PATH = sys.argv[1]
from api.main import app, create_stylus_hours_tracker
tracker = create_stylus_hours_tracker()
tracker.process_play('00:00')
print(json.dumps({
    'styli': app.test_client().get('/styli').get_json(),
    'tracker_hours': tracker.current_event()['data']['hours'],
}))
"""
        for arguments, expected in ((["set", "1", "97.3123456789"], 97.3123456789),
                                    (["reset", "1"], 0)):
            with self.subTest(arguments=arguments):
                with patch("sys.stdout", new=io.StringIO()):
                    self.assertEqual(stylus_hours_command(arguments), 0)
                self.sync_local_collection([
                    {"id": "1", "name": "Remote stylus", "distance_hours": 999},
                ])
                restarted = subprocess.run(
                    [sys.executable, "-c", restart_check, database.DB_PATH],
                    cwd=Path(__file__).resolve().parent.parent,
                    env={**os.environ, "BOARDLESS_MODE": "true"},
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                self.assertEqual(restarted.returncode, 0, restarted.stderr)
                saved = json.loads(restarted.stdout)
                self.assertEqual(saved["styli"][0]["hours"], expected)
                self.assertEqual(saved["tracker_hours"], expected)

    def test_initial_events_do_not_emit_default_stylus_hours(self):
        runtime_state["stylus_hours"] = {}

        events = build_initial_events()

        self.assertFalse(any(event["event"] == "stylus_hours" for event in events))

    def test_initial_events_emit_null_temperature_until_real_reading_exists(self):
        runtime_state["temperature_c"] = None

        events = build_initial_events()

        temperature_events = [event for event in events if event["event"] == "temperature_c"]
        self.assertEqual(temperature_events, [{"event": "temperature_c", "data": {"temp_c": None}}])
        self.assertNotEqual(temperature_events[0]["data"]["temp_c"], 59)

    def test_initial_events_emit_real_temperature_after_reading_exists(self):
        runtime_state["temperature_c"] = 59.2

        events = build_initial_events()

        self.assertIn({"event": "temperature_c", "data": {"temp_c": 59.2}}, events)

    def test_initial_events_keep_startup_nfc_error_until_first_successful_scan(self):
        runtime_state["last_scan_data"] = None
        runtime_state["current_record_id"] = None
        error = {"event": "scan", "data": {"record_id": None}}

        api_main.broadcast_message(error)
        api_main.broadcast_message(error)

        self.assertEqual([event for event in build_initial_events() if event["event"] == "scan"], [error])

        success = {"event": "scan", "data": {"record_id": "1"}}
        api_main.broadcast_message(success)

        self.assertEqual([event for event in build_initial_events() if event["event"] == "scan"], [success])

    def test_initial_events_keep_successful_scan_after_later_external_null_scan(self):
        runtime_state["last_scan_data"] = None
        runtime_state["current_record_id"] = None
        success = {"event": "scan", "data": {"record_id": "1"}}
        error = {"event": "scan", "data": {"record_id": None}}
        client = unittest.mock.Mock()

        with patch.object(api_main, "connected_clients", {client}):
            api_main.broadcast_message(success)
            api_main.broadcast_message(error)

        self.assertEqual(client.send.call_count, 2)
        self.assertEqual(json.loads(client.send.call_args.args[0]), error)
        self.assertEqual(runtime_state["current_record_id"], "1")
        self.assertEqual([event for event in build_initial_events() if event["event"] == "scan"], [success])

    def test_initial_events_keep_current_record_after_later_external_null_scan(self):
        runtime_state["last_scan_data"] = None
        runtime_state["current_record_id"] = None
        current_record = {"event": "current_record", "data": {"record_id": "1"}}

        api_main.broadcast_message(current_record)
        api_main.broadcast_message({"event": "scan", "data": {"record_id": None}})

        self.assertEqual(
            [event for event in build_initial_events() if event["event"] in ("scan", "current_record")],
            [current_record],
        )

    def test_initial_events_restore_playing_record_after_later_external_null_scan(self):
        runtime_state["last_scan_data"] = None
        runtime_state["current_record_id"] = None
        success = {"event": "scan", "data": {"record_id": "1"}}
        playing = {"event": "status", "data": {"status": "play", "time": "00:10"}}

        api_main.broadcast_message(success)
        api_main.broadcast_message(playing)
        api_main.broadcast_message({"event": "scan", "data": {"record_id": None}})

        self.assertEqual(
            [event for event in build_initial_events() if event["event"] in ("scan", "status")],
            [success, playing],
        )

    def test_temperature_endpoint_is_removed(self):
        response = self.client.get("/temperature")

        self.assertEqual(response.status_code, 404)

    def test_read_pi_temperature_returns_celsius_or_none(self):
        with patch("builtins.open", mock_open(read_data="59200\n")):
            self.assertEqual(api_main.read_pi_temperature_c(), 59.2)

        with patch("builtins.open", side_effect=FileNotFoundError("missing")):
            self.assertIsNone(api_main.read_pi_temperature_c())

    def test_temperature_publisher_broadcasts_successful_payload_without_waiting(self):
        sent_messages = []

        message = api_main.publish_temperature_once(
            read_temperature=lambda: 59.2,
            broadcast=sent_messages.append,
        )

        expected = {"event": "temperature_c", "data": {"temp_c": 59.2}}
        self.assertEqual(message, expected)
        self.assertEqual(sent_messages, [expected])

    def test_temperature_publisher_broadcasts_null_payload_without_waiting(self):
        sent_messages = []

        message = api_main.publish_temperature_once(
            read_temperature=lambda: None,
            broadcast=sent_messages.append,
        )

        expected = {"event": "temperature_c", "data": {"temp_c": None}}
        self.assertEqual(message, expected)
        self.assertEqual(sent_messages, [expected])

    def test_temperature_publisher_starts_once_per_process(self):
        api_main.temperature_publisher_started = False

        with patch("api.main.threading.Thread") as thread_class:
            self.assertTrue(api_main.start_temperature_publisher())
            self.assertFalse(api_main.start_temperature_publisher())

        thread_class.assert_called_once()
        thread_class.return_value.start.assert_called_once()

    def test_playback_status_publisher_starts_once_per_process(self):
        api_main.playback_status_publisher_started = False

        with patch("api.main.threading.Thread") as thread_class:
            self.assertTrue(api_main.start_playback_status_publisher())
            self.assertFalse(api_main.start_playback_status_publisher())

        thread_class.assert_called_once()
        _, kwargs = thread_class.call_args
        self.assertEqual(kwargs["target"], api_main.run_playback_status_publisher)
        self.assertEqual(kwargs["kwargs"]["broadcast"], api_main.broadcast_message)
        self.assertTrue(kwargs["daemon"])
        thread_class.return_value.start.assert_called_once()

    def test_frontend_does_not_fetch_temperature_endpoint(self):
        app_js = Path(__file__).resolve().parents[1] / "ui" / "app.js"
        source = app_js.read_text()

        self.assertNotIn('fetch("/temperature")', source)
        self.assertIn('case "temperature_c":', source)

    def test_frontend_reports_mode_and_requests_nfc_writes(self):
        app_js = Path(__file__).resolve().parents[1] / "ui" / "app.js"
        source = app_js.read_text()
        api_source = Path(__file__).resolve().parents[1].joinpath("api/main.py").read_text()

        self.assertIn('postJson("/nfc/mode", { mode: backendMode })', source)
        self.assertIn('postJson("/nfc/write", { record_id: recordId, mode: mode })', source)
        self.assertIn('requestNfcWrite(record.id, "link")', source)
        self.assertIn('requestNfcWrite(record.id, "re-link")', source)
        self.assertIn('@app.post("/events")', api_source)

    def test_frontend_null_scan_payload_uses_startup_nfc_error_state(self):
        app_js = Path(__file__).resolve().parents[1] / "ui" / "app.js"
        source = app_js.read_text()

        self.assertIn("if (msgData.record_id === null)", source)
        self.assertIn('if (!state.hasSeenRecordId && !state.hasShownStartupNfcError)', source)
        self.assertIn('state.standbyError = "nfc"', source)

    def test_frontend_unlinked_scan_payload_uses_not_found_state(self):
        app_js = Path(__file__).resolve().parents[1] / "ui" / "app.js"
        source = app_js.read_text()

        self.assertIn("if (scope.requireLinked && !record.linked)", source)
        self.assertIn("requireLinked: true", source)
        self.assertIn('clearActiveRecord("not-found")', source)

    def test_stylus_reset_endpoint_returns_404_without_changing_data(self):
        self.insert_stylus("1", distance_hours=89.6)

        response = self.client.post("/styli/999/reset")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json(), {"error": "Not found"})
        self.assertEqual(self.get_stylus_hours("1"), 89.6)

    def test_link_success_event_validates_persists_then_broadcasts(self):
        self.insert_record("1", linked=0)
        payload = {"event": "link_success", "data": {"record_id": "1"}}

        with patch("api.main.broadcast_message") as broadcast_message:
            response = self.client.post("/events", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        self.assertEqual(self.get_linked_value("1"), 1)
        broadcast_message.assert_called_once_with(payload)

    def test_link_success_event_rejects_missing_or_unknown_record_id(self):
        with patch("api.main.broadcast_message") as broadcast_message:
            missing_response = self.client.post("/events", json={"event": "link_success", "data": {}})
            unknown_response = self.client.post(
                "/events",
                json={"event": "link_success", "data": {"record_id": "999"}},
            )

        self.assertEqual(missing_response.status_code, 400)
        self.assertEqual(unknown_response.status_code, 404)
        broadcast_message.assert_not_called()

    def test_link_error_event_is_broadcast(self):
        payload = {"event": "link_error", "data": {"record_id": "1"}}

        with patch("api.main.broadcast_message") as broadcast_message:
            response = self.client.post("/events", json=payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        broadcast_message.assert_called_once_with(payload)

    def test_nfc_mode_endpoint_updates_coordinator(self):
        with patch.object(api_main.nfc_coordinator, "set_mode") as set_mode:
            response = self.client.post("/nfc/mode", json={"mode": "standby"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        set_mode.assert_called_once_with("standby")

    def test_nfc_write_endpoint_requests_record_write(self):
        with patch.object(api_main.nfc_coordinator, "request_write") as request_write:
            response = self.client.post("/nfc/write", json={"record_id": "abc-123", "mode": "re-link"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        request_write.assert_called_once_with("abc-123", mode="re-link")

    def test_nfc_endpoints_validate_payloads(self):
        missing_mode = self.client.post("/nfc/mode", json={})
        missing_record = self.client.post("/nfc/write", json={})

        self.assertEqual(missing_mode.status_code, 400)
        self.assertEqual(missing_record.status_code, 400)

    def test_start_nfc_coordinator_skips_boardless_and_starts_once(self):
        api_main.nfc_coordinator_started = False

        with patch.dict(os.environ, {"BOARDLESS_MODE": "true"}):
            with patch("api.main.threading.Thread") as thread_class:
                self.assertFalse(api_main.start_nfc_coordinator())
                thread_class.assert_not_called()

        with patch.dict(os.environ, {}, clear=True):
            with patch("api.main.threading.Thread") as thread_class:
                self.assertTrue(api_main.start_nfc_coordinator())
                self.assertFalse(api_main.start_nfc_coordinator())

        thread_class.assert_called_once()
        self.assertEqual(thread_class.call_args.kwargs["target"], api_main.nfc_coordinator.run_forever)
        self.assertTrue(thread_class.call_args.kwargs["daemon"])
        thread_class.return_value.start.assert_called_once_with()

    def test_hardware_startup_nfc_readiness_failure_prevents_workers_and_server(self):
        calls = []

        def verify_sensors():
            return api_main.verify_required_sensors_ready(
                boardless_mode=lambda: False,
                verify_nfc=lambda: (_ for _ in ()).throw(RuntimeError("no pn532")),
                verify_rpm=lambda: calls.append("rpm"),
            )

        with self.assertRaisesRegex(api_main.SensorReadinessError, "NFC sensor readiness check failed: no pn532"):
            api_main.start_api_server(
                install_hooks=lambda: calls.append("hooks"),
                verify_sensors=verify_sensors,
                start_temperature=lambda: calls.append("temperature"),
                start_playback=lambda: calls.append("playback"),
                start_nfc=lambda: calls.append("nfc"),
                run_flask=lambda: calls.append("flask"),
            )

        self.assertEqual(calls, ["hooks"])

    def test_hardware_startup_rpm_readiness_failure_prevents_workers_and_server(self):
        calls = []

        def verify_sensors():
            return api_main.verify_required_sensors_ready(
                boardless_mode=lambda: False,
                verify_nfc=lambda: calls.append("nfc-ready"),
                verify_rpm=lambda: (_ for _ in ()).throw(RuntimeError("no rpm")),
            )

        with self.assertRaisesRegex(api_main.SensorReadinessError, "RPM sensor readiness check failed: no rpm"):
            api_main.start_api_server(
                install_hooks=lambda: calls.append("hooks"),
                verify_sensors=verify_sensors,
                start_temperature=lambda: calls.append("temperature"),
                start_playback=lambda: calls.append("playback"),
                start_nfc=lambda: calls.append("nfc"),
                run_flask=lambda: calls.append("flask"),
            )

        self.assertEqual(calls, ["hooks", "nfc-ready"])

    def test_boardless_startup_skips_physical_sensor_readiness_and_can_start(self):
        calls = []

        def verify_sensors():
            calls.append("verify")
            return api_main.verify_required_sensors_ready(
                boardless_mode=lambda: True,
                verify_nfc=lambda: calls.append("nfc-ready"),
                verify_rpm=lambda: calls.append("rpm-ready"),
            )

        result = api_main.start_api_server(
            install_hooks=lambda: calls.append("hooks"),
            verify_sensors=verify_sensors,
            start_temperature=lambda: calls.append("temperature"),
            start_playback=lambda: calls.append("playback"),
            start_nfc=lambda: calls.append("nfc"),
            run_flask=lambda: calls.append("flask") or "started",
        )

        self.assertEqual(result, "started")
        self.assertEqual(calls, ["hooks", "verify", "temperature", "playback", "nfc", "flask"])

    def test_api_startup_checks_sensors_before_workers_and_flask(self):
        calls = []

        api_main.start_api_server(
            install_hooks=lambda: calls.append("hooks"),
            verify_sensors=lambda: calls.append("verify"),
            start_temperature=lambda: calls.append("temperature"),
            start_playback=lambda: calls.append("playback"),
            start_nfc=lambda: calls.append("nfc"),
            run_flask=lambda: calls.append("flask"),
        )

        self.assertEqual(calls, ["hooks", "verify", "temperature", "playback", "nfc", "flask"])

    def test_detected_status_messages_update_runtime_state(self):
        self.insert_stylus("1", distance_hours=100.0)
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:01"}})
        self.assertEqual(runtime_state["status"], "play")
        self.assertEqual(runtime_state["status_time"], "00:01")

        api_main.broadcast_message({"event": "status", "data": {"status": "stop"}})
        self.assertEqual(runtime_state["status"], "stop")
        self.assertIsNone(runtime_state["status_time"])

    def test_status_broadcast_emits_stylus_hours_runtime_state(self):
        self.insert_stylus("1", distance_hours=100.0)

        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:00"}})
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:01"}})

        self.assertAlmostEqual(runtime_state["stylus_hours"]["1"], 100.0002778)

    def test_initial_events_include_latest_runtime_stylus_hours(self):
        self.insert_stylus("1", distance_hours=100.0)
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:00"}})
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:01"}})

        events = build_initial_events()

        stylus_events = [event for event in events if event["event"] == "stylus_hours"]
        self.assertEqual(stylus_events[0]["data"]["stylus_id"], "1")
        self.assertAlmostEqual(stylus_events[0]["data"]["hours"], 100.0002778)

    def test_boardless_mode_helper_matches_true_case_insensitively(self):
        for value in ("true", "TRUE", "TrUe"):
            with patch.dict(os.environ, {"BOARDLESS_MODE": value}):
                self.assertTrue(is_boardless_mode())

        for value in ("", "false", "1", " true "):
            with patch.dict(os.environ, {"BOARDLESS_MODE": value}, clear=False):
                self.assertFalse(is_boardless_mode())

    def test_index_leaves_html_unmarked_without_boardless_mode(self):
        with patch.dict(os.environ, {}, clear=True):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<html lang="en">', html)
        self.assertNotIn("data-boardless-mode", html)

    def test_index_marks_html_in_boardless_mode(self):
        with patch.dict(os.environ, {"BOARDLESS_MODE": "TRUE"}):
            response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('<html data-boardless-mode="true" lang="en">', html)

    def test_kiosk_exit_rejects_when_shutdown_not_enabled(self):
        with patch.dict(os.environ, {}, clear=True):
            with patch("api.main.flush_pending_stylus_usage") as flush_pending:
                with patch("api.main.threading.Timer") as timer:
                    response = self.client.post("/kiosk/exit")

        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.get_json(), {"error": "Kiosk shutdown is disabled"})
        flush_pending.assert_not_called()
        timer.assert_not_called()

    def test_kiosk_exit_flushes_pending_usage_when_enabled(self):
        self.insert_stylus("1", distance_hours=100.0)
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:00"}})
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "04:00"}})

        with patch.dict(os.environ, {"KIOSK_SHUTDOWN_ENABLED": "TRUE"}):
            with patch("api.main.threading.Timer") as timer:
                response = self.client.post("/kiosk/exit")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        self.assertAlmostEqual(self.get_stylus_hours("1"), 100 + (240 / 3600))
        self.assertEqual(api_main.stylus_hours_tracker.pending_seconds, 0)
        timer.assert_called_once()

    def test_kiosk_exit_schedules_parent_termination_when_enabled(self):
        with patch.dict(os.environ, {"KIOSK_SHUTDOWN_ENABLED": "TRUE"}):
            with patch("api.main.threading.Timer") as timer:
                response = self.client.post("/kiosk/exit")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"success": True})
        timer.assert_called_once()
        delay, callback = timer.call_args.args
        self.assertEqual(delay, 0.1)
        self.assertEqual(callback.__name__, "terminate_kiosk_runner")
        timer.return_value.start.assert_called_once_with()

    def test_shutdown_cleanup_flushes_pending_stylus_usage(self):
        self.insert_stylus("1", distance_hours=100.0)
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "00:00"}})
        api_main.broadcast_message({"event": "status", "data": {"status": "play", "time": "04:00"}})

        api_main.flush_pending_stylus_usage()

        self.assertAlmostEqual(self.get_stylus_hours("1"), 100 + (240 / 3600))
        self.assertEqual(api_main.stylus_hours_tracker.pending_seconds, 0)

    def test_install_shutdown_hooks_registers_exit_and_signal_cleanup(self):
        api_main.shutdown_hooks_installed = False
        api_main.previous_signal_handlers = {}

        with patch("api.main.atexit.register") as register:
            with patch("api.main.signal.getsignal", return_value=signal.SIG_DFL) as getsignal:
                with patch("api.main.signal.signal") as signal_func:
                    self.assertTrue(api_main.install_shutdown_hooks())
                    self.assertFalse(api_main.install_shutdown_hooks())

        register.assert_called_once_with(api_main.shutdown_application)
        self.assertEqual(getsignal.call_count, 2)
        self.assertEqual(signal_func.call_count, 2)


if __name__ == "__main__":
    unittest.main()
