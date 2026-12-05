import atexit
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from simple_websocket import Client
from werkzeug.serving import make_server

_TEST_DATA_DIR = tempfile.TemporaryDirectory()
os.environ["CHAT_DATA_DIR"] = _TEST_DATA_DIR.name
atexit.register(_TEST_DATA_DIR.cleanup)

import server


class RunningServer:
    def __init__(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "chat.sqlite"
        self.app = server.create_app(database_path=self.database_path)
        self.httpd = make_server("127.0.0.1", 0, self.app, threaded=True)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.origin = "http://127.0.0.1"
        self.websockets: list[Client] = []

    def connect(self) -> Client:
        socket = Client.connect(
            f"ws://127.0.0.1:{self.httpd.server_port}/chat",
            headers={"Origin": self.origin},
        )
        self.websockets.append(socket)
        return socket

    def close(self) -> None:
        for socket in self.websockets:
            try:
                socket.close()
            except (OSError, RuntimeError):
                pass
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.app.extensions[server.STATE_KEY].close()
        self.temp_dir.cleanup()


class ChatServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.running = RunningServer()

    def tearDown(self) -> None:
        self.running.close()

    def receive_json(self, socket: Client, timeout: float = 2.0) -> dict:
        value = socket.receive(timeout=timeout)
        self.assertIsInstance(value, str)
        return json.loads(value)

    def connect_and_join(self, room: str, name: str) -> Client:
        socket = self.running.connect()
        self.assertEqual(self.receive_json(socket)["type"], "hello")
        socket.send(json.dumps({"type": "join", "room": room, "name": name}))
        self.assertEqual(
            self.receive_json(socket), {"type": "joined", "room": str(int(room))}
        )
        history = self.receive_json(socket)
        self.assertEqual(history["type"], "history")
        self.last_join_history = history
        return socket

    def test_peer_serializes_websocket_send_and_close(self):
        send_started = threading.Event()
        allow_send_to_finish = threading.Event()
        close_finished = threading.Event()
        overlapping_close = threading.Event()

        class FakeSocket:
            sending = False

            def send(self, payload):
                self.sending = True
                send_started.set()
                allow_send_to_finish.wait(timeout=2)
                self.sending = False

            def close(self, reason=None, message=None):
                if self.sending:
                    overlapping_close.set()
                close_finished.set()

        peer = server.Peer(
            FakeSocket(), self.running.app.extensions[server.STATE_KEY]
        )
        sender = threading.Thread(target=peer.send_frame, args=("frame",))
        closer = threading.Thread(target=peer.close)
        sender.start()
        self.assertTrue(send_started.wait(timeout=1))
        closer.start()
        self.assertFalse(close_finished.wait(timeout=0.05))
        allow_send_to_finish.set()
        sender.join(timeout=1)
        closer.join(timeout=1)
        self.assertFalse(sender.is_alive())
        self.assertFalse(closer.is_alive())
        self.assertTrue(close_finished.is_set())
        self.assertFalse(overlapping_close.is_set())

    def test_http_routes_headers_origin_policy_and_room_creation(self):
        client = self.running.app.test_client()
        page = client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["X-Frame-Options"], "DENY")
        self.assertEqual(page.headers["X-Content-Type-Options"], "nosniff")
        page.close()

        servers = client.get("/servers")
        self.assertEqual(servers.json, {"servers": server.PUBLIC_SERVERS})
        self.assertEqual(servers.headers["Access-Control-Allow-Origin"], "*")
        self.assertEqual(servers.headers["Cache-Control"], "public, max-age=60")

        denied = client.post(
            "/rooms",
            headers={
                "Host": "127.0.0.1",
                "Origin": "http://evil.example",
            },
        )
        self.assertEqual(denied.status_code, 403)
        denied_socket = client.get(
            "/chat",
            headers={
                "Host": "127.0.0.1",
                "Origin": "http://evil.example",
            },
        )
        self.assertEqual(denied_socket.status_code, 403)

        created = client.post(
            "/rooms",
            headers={"Host": "127.0.0.1", "Origin": self.running.origin},
        )
        self.assertEqual(created.status_code, 201)
        self.assertRegex(created.json["room"], r"^\d{1,10}$")
        self.assertGreaterEqual(len(created.json["key"]), 8)

        database = sqlite3.connect(self.running.database_path)
        key_hash = database.execute(
            "SELECT key_hash FROM rooms WHERE room = ?", (created.json["room"],)
        ).fetchone()[0]
        database.close()
        self.assertEqual(key_hash, hashlib.sha256(created.json["key"].encode()).hexdigest())

    def test_explicit_pages_origin_can_create_rooms_from_cross_site(self):
        pages_origin = "https://ar1010-dev.github.io"
        chat_host = "gravity-pixel-ar1010-dev-chat.onrender.com"
        with (
            patch.object(
                server,
                "ALLOWED_HOSTS",
                server.ALLOWED_HOSTS | {chat_host},
            ),
            patch.object(
                server,
                "ALLOWED_ORIGINS",
                server.ALLOWED_ORIGINS | {pages_origin},
            ),
        ):
            client = self.running.app.test_client()
            created = client.post(
                "/rooms",
                headers={
                    "Host": chat_host,
                    "Origin": pages_origin,
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            self.assertEqual(created.status_code, 201)
            self.assertEqual(
                created.headers["Access-Control-Allow-Origin"], pages_origin
            )
            self.assertEqual(created.headers["Vary"], "Origin")

            cross_site_socket = Client.connect(
                f"ws://127.0.0.1:{self.running.httpd.server_port}/chat",
                headers={
                    "Origin": pages_origin,
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            self.running.websockets.append(cross_site_socket)
            self.assertEqual(self.receive_json(cross_site_socket)["type"], "hello")

            rejected = client.post(
                "/rooms",
                headers={
                    "Host": chat_host,
                    "Origin": "https://untrusted.example",
                    "Sec-Fetch-Site": "cross-site",
                },
            )
            self.assertEqual(rejected.status_code, 403)

    def test_websocket_connection_limit_is_enforced_before_upgrade(self):
        state = self.running.app.extensions[server.STATE_KEY]
        state.connections.max_total = 1
        first = self.running.connect()
        self.assertEqual(self.receive_json(first)["type"], "hello")
        blocked = self.running.app.test_client().get(
            "/chat",
            headers={"Host": "127.0.0.1", "Origin": self.running.origin},
        )
        self.assertEqual(blocked.status_code, 503)
        first.close()

    def test_websocket_protocol_room_isolation_persistence_and_rename(self):
        alice = self.connect_and_join("00042", "Alice")
        bob = self.connect_and_join("42", "Bob")
        eve = self.connect_and_join("43", "Eve")

        self.assertEqual(self.receive_json(alice)["type"], "system")
        alice.send(json.dumps({"type": "message", "text": "hello"}))
        alice_message = self.receive_json(alice)
        bob_message = self.receive_json(bob)
        self.assertEqual(alice_message["type"], "message")
        self.assertEqual(alice_message["name"], "Alice")
        self.assertEqual(alice_message["text"], "hello")
        self.assertEqual(bob_message, alice_message)
        self.assertIsNone(eve.receive(timeout=0.1))

        alice.send(json.dumps({"type": "rename", "name": "Ada"}))
        self.assertEqual(
            self.receive_json(alice), {"type": "renamed", "name": "Ada"}
        )
        self.assertEqual(self.receive_json(bob)["type"], "system")
        alice.send(json.dumps({"type": "message", "text": "saved"}))
        self.assertEqual(self.receive_json(alice)["name"], "Ada")
        self.assertEqual(self.receive_json(bob)["name"], "Ada")

        alice.close()
        rejoined = self.connect_and_join("42", "Reader")
        history = self.last_join_history["messages"]
        self.assertEqual([item["text"] for item in history], ["hello", "saved"])

    def test_duplicate_and_invalid_names_are_rejected(self):
        alice = self.connect_and_join("42", "Alice")
        duplicate = self.running.connect()
        self.assertEqual(self.receive_json(duplicate)["type"], "hello")
        duplicate.send(json.dumps({"type": "join", "room": "42", "name": "aLiCe"}))
        response = self.receive_json(duplicate)
        self.assertEqual(response["type"], "error")
        self.assertIn("already in use", response["message"])

        invalid = self.running.connect()
        self.assertEqual(self.receive_json(invalid)["type"], "hello")
        invalid.send(json.dumps({"type": "join", "room": "42", "name": "Bad\nName"}))
        response = self.receive_json(invalid)
        self.assertEqual(response["type"], "error")
        self.assertIn("visible characters", response["message"])

        alice.send(json.dumps({"type": "rename", "name": "Bad\u200bName"}))
        response = self.receive_json(alice)
        self.assertEqual(response["type"], "error")
        self.assertIn("visible characters", response["message"])

    def test_health_reports_state_and_batched_writes_flush(self):
        socket = self.connect_and_join("77", "Writer")
        socket.send(json.dumps({"type": "message", "text": "persist me"}))
        self.assertEqual(self.receive_json(socket)["type"], "message")
        time.sleep(server.COMMIT_INTERVAL_SECONDS + 0.05)

        response = self.running.app.test_client().get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        self.assertEqual(response.json["activeRooms"], 1)
        self.assertEqual(response.json["peers"], 1)
        self.assertEqual(response.json["storedMessages"], 1)

    def test_invalid_room_and_json_are_reported(self):
        socket = self.running.connect()
        self.assertEqual(self.receive_json(socket)["type"], "hello")
        socket.send(json.dumps({"type": "join", "room": "4294967296", "name": "Bad"}))
        self.assertEqual(self.receive_json(socket)["type"], "error")
        socket.send("{not json")
        self.assertEqual(
            self.receive_json(socket),
            {"type": "error", "message": "Invalid JSON"},
        )

    def test_legacy_database_schema_is_migrated(self):
        state = self.running.app.extensions[server.STATE_KEY]
        state.close()
        legacy = sqlite3.connect(self.running.database_path)
        legacy.executescript(
            "DROP TABLE rooms;"
            "CREATE TABLE rooms (room TEXT PRIMARY KEY, created_at TEXT NOT NULL);"
            "INSERT INTO rooms VALUES ('42', 'old');"
        )
        legacy.commit()
        legacy.close()
        replacement = server.create_app(self.running.database_path)
        try:
            database = replacement.extensions[server.STATE_KEY].database
            columns = {
                row[1]: row[3]
                for row in database.execute("PRAGMA table_info(rooms)")
            }
            self.assertEqual(columns["room"], 1)
            self.assertIn("key_hash", columns)
        finally:
            replacement.extensions[server.STATE_KEY].close()


if __name__ == "__main__":
    unittest.main()
