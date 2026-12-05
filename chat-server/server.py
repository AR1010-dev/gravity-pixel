import atexit
import hashlib
import json
import logging
import os
import queue
import secrets
import sqlite3
import threading
import time
import unicodedata
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from flask import Flask, g, jsonify, make_response, request, send_file
from flask_sock import Sock
from simple_websocket.errors import ConnectionClosed
from wsproto.utilities import LocalProtocolError

MAX_MESSAGE_LENGTH = 500
MAX_NAME_LENGTH = 20
HISTORY_LIMIT = 50
MAX_STORED_MESSAGES = 500
MAX_TOTAL_MESSAGES = 20000
MAX_STORED_ROOMS = 1000
ROOM_TTL_SECONDS = 86400.0
MAX_CONNECTIONS = 256
MAX_CONNECTIONS_PER_ADDRESS = 16
TOTAL_PRUNE_INTERVAL = 50
HEARTBEAT_SECONDS = 30.0
SEND_TIMEOUT_SECONDS = 5.0
SEND_QUEUE_SIZE = 32
PROTOCOL_VERSION = 1
COMMIT_INTERVAL_SECONDS = 0.25
COMMIT_BATCH_SIZE = 32
DEFAULT_HOST = "0.0.0.0"
DEFAULT_ALLOWED_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})
MESSAGE_BURST = 10.0
MESSAGE_REFILL_PER_SECOND = 3.0
JOIN_BURST = 5.0
JOIN_REFILL_PER_SECOND = 0.5
ROOM_BURST = 5.0
ROOM_REFILL_PER_SECOND = 1.0 / 60.0
BASE_DIR = Path(__file__).resolve().parent
PAGE_PATH = BASE_DIR.parent / "index.html"
DATA_DIR = Path(os.environ.get("CHAT_DATA_DIR") or BASE_DIR / "data")
DATABASE_PATH = DATA_DIR / "chat.sqlite"
logger = logging.getLogger("gravity_pixel_chat")
STATE_KEY = "chat_state"

INSERT_MESSAGE = """
INSERT INTO messages (room, name, text, created_at)
VALUES (?, ?, ?, ?)
"""
PRUNE_ROOM = """
DELETE FROM messages
WHERE room = ?
  AND id <= (
      SELECT id FROM messages
      WHERE room = ?
      ORDER BY id DESC
      LIMIT 1 OFFSET ?
  )
"""
PRUNE_TOTAL = """
DELETE FROM messages
WHERE id <= (
    SELECT id FROM messages
    ORDER BY id DESC
    LIMIT 1 OFFSET ?
)
"""
CURRENT_HISTORY = """
SELECT id, name, text, created_at
FROM messages
WHERE room = ?
ORDER BY id DESC
LIMIT ?
"""
MESSAGES_SINCE = """
SELECT id, name, text, created_at
FROM messages
WHERE room = ? AND id > ?
ORDER BY id ASC
LIMIT ?
"""
ROOM_KEY_LOOKUP = "SELECT key_hash FROM rooms WHERE room = ?"


def _env_values(name: str) -> frozenset[str]:
    return frozenset(
        value.strip()
        for value in os.environ.get(name, "").split(",")
        if value.strip()
    )


ALLOWED_ORIGINS = frozenset(
    origin.rstrip("/") for origin in _env_values("CHAT_ALLOWED_ORIGINS")
)
ALLOWED_HOSTS = DEFAULT_ALLOWED_HOSTS | frozenset(
    host.lower() for host in _env_values("CHAT_ALLOWED_HOSTS")
)


def configured_public_servers(raw: str | None = None) -> list[dict[str, str]]:
    raw = os.environ.get("CHAT_PUBLIC_SERVERS", "") if raw is None else raw
    if not raw.strip():
        return []
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("CHAT_PUBLIC_SERVERS must be a JSON array") from error
    if not isinstance(entries, list):
        raise ValueError("CHAT_PUBLIC_SERVERS must be a JSON array")
    if len(entries) > 100:
        raise ValueError("CHAT_PUBLIC_SERVERS supports at most 100 entries")

    servers = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each public server must be an object")
        name = entry.get("name")
        value = entry.get("url")
        if not isinstance(name, str):
            raise ValueError("Each public server needs a name of 1-40 characters")
        name = name.strip()
        if (
            not name
            or len(name) > 40
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise ValueError("Each public server needs a name of 1-40 characters")
        if not isinstance(value, str) or len(value) > 2048:
            raise ValueError("Each public server needs an HTTP(S) origin")
        try:
            parts = urlsplit(value.strip())
            hostname = parts.hostname
            parts.port
        except ValueError as error:
            raise ValueError("Invalid public server origin") from error
        if (
            parts.scheme.lower() not in {"http", "https"}
            or not hostname
            or parts.username
            or parts.password
            or parts.path not in {"", "/"}
            or parts.query
            or parts.fragment
        ):
            raise ValueError("Public server URLs must be HTTP(S) origins")
        servers.append(
            {"name": name, "url": f"{parts.scheme.lower()}://{parts.netloc}"}
        )
    return servers


PUBLIC_SERVERS = configured_public_servers()


def iso_at(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, tz=timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def now_iso() -> str:
    return iso_at(time.time())


def normalize_room(value: Any) -> str | None:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    if not 1 <= len(value) <= 10:
        return None
    number = int(value)
    if number > 0xFFFFFFFF:
        return None
    return str(number)


def normalize_display_name(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    name = value.strip()
    if (
        not name
        or len(name) > MAX_NAME_LENGTH
        or any(unicodedata.category(char) in {"Cc", "Cf", "Cs"} for char in name)
    ):
        return None
    return name


def split_host(host: str | None) -> tuple[str | None, int | None]:
    """Return the lowercased hostname and port of a Host header value."""
    if not host:
        return None, None
    try:
        parts = urlsplit(f"//{host}")
        hostname = (parts.hostname or "").lower()
        return (hostname or None), parts.port
    except ValueError:
        return None, None


def origin_allowed(request: Any) -> bool:
    """Accept trusted hosts from same-origin or explicitly trusted origins.
/
    The request Host must be on the allowlist *and* match the Origin, so a
    DNS-rebound name cannot pass by matching itself. Cross-site requests must
    use an explicitly configured origin. Requests without Origin (CLI tools,
    tests) are accepted once the Host is trusted.
    """
    hostname, port = split_host(request.host)
    if hostname is None or hostname not in ALLOWED_HOSTS:
        return False
    origin = request.headers.get("Origin")
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site not in (None, "same-origin", "none"):
        if (
            fetch_site != "cross-site"
            or origin is None
            or origin.rstrip("/") not in ALLOWED_ORIGINS
        ):
            return False
    if origin is None:
        return True
    if origin.rstrip("/") in ALLOWED_ORIGINS:
        return True
    try:
        parts = urlsplit(origin)
        origin_port = parts.port
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"}:
        return False
    return (parts.hostname or "").lower() == hostname and origin_port == port


class RateLimiter:
    """Token bucket, either per connection or keyed by client address."""

    def __init__(
        self,
        burst: float,
        refill_per_second: float,
        max_keys: int = 1024,
    ) -> None:
        self._burst = float(burst)
        self._refill = float(refill_per_second)
        self._max_keys = max_keys
        self._buckets: dict[str, tuple[float, float]] = {}

    def allow(self, key: str = "") -> bool:
        now = time.monotonic()
        tokens, updated = self._buckets.get(key, (self._burst, now))
        tokens = min(self._burst, tokens + (now - updated) * self._refill)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        if len(self._buckets) > self._max_keys:
            self._forget_full(now)
        return True

    def _forget_full(self, now: float) -> None:
        stale = [
            key
            for key, (tokens, updated) in self._buckets.items()
            if tokens >= self._burst or now - updated > 3600.0
        ]
        for key in stale:
            self._buckets.pop(key, None)


class ConnectionLimiter:
    """Bound concurrent sockets in total and per client address."""

    def __init__(self, max_total: int, max_per_address: int) -> None:
        self.max_total = max_total
        self.max_per_address = max_per_address
        self.total = 0
        self.by_address: dict[str, int] = {}

    def acquire(self, address: str) -> bool:
        if self.total >= self.max_total:
            return False
        if self.by_address.get(address, 0) >= self.max_per_address:
            return False
        self.total += 1
        self.by_address[address] = self.by_address.get(address, 0) + 1
        return True

    def release(self, address: str) -> None:
        self.total = max(0, self.total - 1)
        remaining = self.by_address.get(address, 0) - 1
        if remaining > 0:
            self.by_address[address] = remaining
        else:
            self.by_address.pop(address, None)


class Peer:
    """One connection: a bounded outbound queue plus a writer task."""

    __slots__ = (
        "socket",
        "queue",
        "task",
        "room",
        "name",
        "alive",
        "state",
        "socket_lock",
        "socket_closed",
    )

    def __init__(self, socket: Any, state: "ChatState") -> None:
        self.socket = socket
        self.state = state
        self.queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
            maxsize=SEND_QUEUE_SIZE
        )
        self.task: threading.Thread | None = None
        self.room: str | None = None
        self.name = "OPERATOR"
        self.alive = True
        self.socket_lock = threading.Lock()
        self.socket_closed = False

    def send_frame(self, payload: str) -> None:
        with self.socket_lock:
            self.socket.send(payload)

    def close(self, reason: int | None = None, message: str | None = None) -> None:
        with self.socket_lock:
            if self.socket_closed:
                return
            self.socket_closed = True
            try:
                self.socket.close(reason=reason, message=message)
            except (ConnectionClosed, LocalProtocolError, OSError, RuntimeError):
                logger.debug("Could not close WebSocket", exc_info=True)

    def send(self, payload: dict[str, Any]) -> bool:
        """Queue one frame. A peer that cannot keep up is dropped."""
        if not self.alive:
            return False
        try:
            self.queue.put_nowait(payload)
        except queue.Full:
            logger.warning("Dropping a peer whose send queue is full")
            self.alive = False
            with self.state.lock:
                self.state.dropped_peers += 1
            self.close(reason=1013, message="Slow consumer")
            return False
        return True


def write_frames(peer: Peer, state: "ChatState") -> None:
    """Drain one peer's queue; a peer that stops reading is disconnected."""
    try:
        while True:
            payload = peer.queue.get()
            if payload is None:
                break
            peer.send_frame(json.dumps(payload, separators=(",", ":")))
    except ConnectionClosed:
        pass
    except (LocalProtocolError, OSError, RuntimeError):
        with state.lock:
            if peer.alive:
                state.dropped_peers += 1
                logger.warning("Dropping a WebSocket peer that stopped reading")
    finally:
        peer.alive = False
        peer.close()


def notify_room(
    rooms: dict[str, set[Peer]],
    room: str,
    payload: dict[str, Any],
    exclude: Peer | None = None,
) -> None:
    """Queue a frame for every member; anyone who cannot keep up is removed."""
    for member in tuple(rooms.get(room, ())):
        if member is exclude:
            continue
        if not member.send(payload):
            current = rooms.get(room)
            if current is not None:
                current.discard(member)


def history_item(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "id": row[0],
        "name": row[1],
        "text": row[2],
        "createdAt": row[3],
    }


def send_roster(rooms: dict[str, set[Peer]], peer: Peer) -> None:
    if peer.room is None:
        peer.send({"type": "error", "message": "Join a room first"})
        return
    names = sorted({member.name for member in rooms.get(peer.room, ())})
    peer.send({"type": "roster", "room": peer.room, "members": names})


def rename_peer(
    rooms: dict[str, set[Peer]], peer: Peer, request_data: dict[str, Any]
) -> None:
    if peer.room is None:
        peer.send({"type": "error", "message": "Join a room first"})
        return
    name = normalize_display_name(request_data.get("name"))
    if name is None:
        peer.send(
            {
                "type": "error",
                "message": "Display name must be 1-20 visible characters",
            }
        )
        return
    if any(
        member is not peer and member.name.casefold() == name.casefold()
        for member in rooms.get(peer.room, ())
    ):
        peer.send(
            {
                "type": "error",
                "message": "Display name already in use in this room",
            }
        )
        return
    previous_name = peer.name
    peer.name = name
    peer.send({"type": "renamed", "name": name})
    notify_room(
        rooms,
        peer.room,
        {"type": "system", "text": f"{previous_name} is now {name}"},
        exclude=peer,
    )


def send_since(
    database: sqlite3.Connection, peer: Peer, request_data: dict[str, Any]
) -> None:
    """Replay everything after the client's newest message id."""
    if peer.room is None:
        peer.send({"type": "error", "message": "Join a room first"})
        return
    after = request_data.get("id")
    if not isinstance(after, int) or isinstance(after, bool) or after < 0:
        peer.send({"type": "error", "message": "Invalid message id"})
        return
    rows = database.execute(
        MESSAGES_SINCE, (peer.room, after, HISTORY_LIMIT)
    ).fetchall()
    peer.send(
        {
            "type": "history",
            "backfill": True,
            "messages": [history_item(row) for row in rows],
        }
    )


def schedule_commit(state: "ChatState") -> None:
    """Commit at most every COMMIT_INTERVAL_SECONDS, or every COMMIT_BATCH_SIZE writes."""
    state.pending_writes += 1
    if (
        state.pending_writes >= COMMIT_BATCH_SIZE
        or time.monotonic() - state.last_commit_at >= COMMIT_INTERVAL_SECONDS
    ):
        flush_commits(state)


def flush_commits(state: "ChatState") -> None:
    state.last_commit_at = time.monotonic()
    if state.pending_writes == 0:
        return
    state.pending_writes = 0
    try:
        state.database.commit()
    except sqlite3.Error:
        logger.exception("Could not commit chat writes")


def prune_rooms(database: sqlite3.Connection, active: Collection[str]) -> None:
    """Expire old empty rooms, then enforce the hard room cap."""
    cutoff = iso_at(time.time() - ROOM_TTL_SECONDS)
    expired = database.execute(
        """
        SELECT room FROM rooms
        WHERE created_at < ?
          AND NOT EXISTS (
              SELECT 1 FROM messages WHERE messages.room = rooms.room
          )
        LIMIT ?
        """,
        (cutoff, MAX_STORED_ROOMS),
    ).fetchall()
    for (room,) in expired:
        if room in active:
            continue
        database.execute("DELETE FROM rooms WHERE room = ?", (room,))
    total = database.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
    if total > MAX_STORED_ROOMS:
        evicted = database.execute(
            """
            SELECT room FROM rooms
            ORDER BY (
                SELECT COUNT(*) FROM messages
                WHERE messages.room = rooms.room
            ) > 0, created_at
            LIMIT ?
            """,
            (total - MAX_STORED_ROOMS,),
        ).fetchall()
        for (room,) in evicted:
            database.execute("DELETE FROM messages WHERE room = ?", (room,))
            database.execute("DELETE FROM rooms WHERE room = ?", (room,))
    database.commit()


def prepare_schema(database: sqlite3.Connection) -> None:
    database.executescript(
        """
        CREATE TABLE IF NOT EXISTS messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT NOT NULL,
            name TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS messages_room_id ON messages (room, id);
        CREATE TABLE IF NOT EXISTS rooms (
            room TEXT PRIMARY KEY NOT NULL,
            created_at TEXT NOT NULL,
            key_hash TEXT
        );
        """
    )
    columns = {row[1]: row[3] for row in database.execute("PRAGMA table_info(rooms)")}
    if columns.get("room"):
        if "key_hash" not in columns:
            database.execute("ALTER TABLE rooms ADD COLUMN key_hash TEXT")
        return
    database.executescript(
        """
        DROP TABLE IF EXISTS rooms_legacy;
        ALTER TABLE rooms RENAME TO rooms_legacy;
        CREATE TABLE rooms (
            room TEXT PRIMARY KEY NOT NULL,
            created_at TEXT NOT NULL,
            key_hash TEXT
        );
        INSERT OR IGNORE INTO rooms (room, created_at)
            SELECT room, created_at FROM rooms_legacy WHERE room IS NOT NULL;
        DROP TABLE rooms_legacy;
        """
    )

class ChatState:
    def __init__(self, database_path: Path) -> None:
        self.lock = threading.RLock()
        self.database_path = database_path
        database_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.database = sqlite3.connect(database_path, check_same_thread=False)
        try:
            database_path.chmod(0o600)
        except OSError:
            logger.warning("Could not restrict permissions on %s", database_path)
        prepare_schema(self.database)
        prune_rooms(self.database, ())
        self.rooms: dict[str, set[Peer]] = {}
        self.room_limiter = RateLimiter(ROOM_BURST, ROOM_REFILL_PER_SECOND)
        self.connections = ConnectionLimiter(
            MAX_CONNECTIONS, MAX_CONNECTIONS_PER_ADDRESS
        )
        self.dropped_peers = 0
        self.pending_writes = 0
        self.last_commit_at = time.monotonic()
        self.started_at = self.last_commit_at
        self.inserts_since_total_prune = 0
        self.stop_event = threading.Event()
        self.closed = False
        self.commit_thread = threading.Thread(
            target=self._commit_loop, name="chat-commit-flusher", daemon=True
        )
        self.commit_thread.start()

    def _commit_loop(self) -> None:
        while not self.stop_event.wait(COMMIT_INTERVAL_SECONDS):
            with self.lock:
                flush_commits(self)

    def close(self) -> None:
        if self.closed:
            return
        self.stop_event.set()
        self.commit_thread.join(timeout=SEND_TIMEOUT_SECONDS)
        with self.lock:
            flush_commits(self)
            self.database.close()
            self.closed = True


def join_room(
    database: sqlite3.Connection,
    rooms: dict[str, set[Peer]],
    peer: Peer,
    request_data: dict[str, Any],
    join_limiter: RateLimiter,
) -> None:
    """Register and enter the requested room, then replay its history."""
    if not join_limiter.allow():
        peer.send({"type": "error", "message": "Too many joins"})
        return
    joined_room = normalize_room(request_data.get("room"))
    if joined_room is None:
        peer.send({"type": "error", "message": "Invalid 32-bit room number"})
        return
    try:
        database.execute(
            "INSERT OR IGNORE INTO rooms (room, created_at, key_hash)"
            " VALUES (?, ?, NULL)",
            (joined_room, now_iso()),
        )
        database.commit()
    except sqlite3.Error:
        logger.exception("Could not register chat room")
        peer.send({"type": "error", "message": "Room could not be opened"})
        return
    key_row = database.execute(ROOM_KEY_LOOKUP, (joined_room,)).fetchone()
    if key_row is not None and key_row[0] is not None:
        supplied = request_data.get("key")
        if not isinstance(supplied, str) or not supplied:
            peer.send({"type": "error", "message": "Room key required"})
            return
        if hashlib.sha256(supplied.encode()).hexdigest() != key_row[0]:
            peer.send({"type": "error", "message": "Wrong room key"})
            return
    raw_name = request_data.get("name")
    if raw_name is None:
        name = f"GUEST-{secrets.randbelow(9000) + 1000}"
    else:
        name = normalize_display_name(raw_name)
    if name is None:
        peer.send(
            {
                "type": "error",
                "message": "Display name must be 1-20 visible characters",
            }
        )
        return
    if any(
        member is not peer and member.name.casefold() == name.casefold()
        for member in rooms.get(joined_room, ())
    ):
        peer.send(
            {
                "type": "error",
                "message": "Display name already in use in this room",
            }
        )
        return
    if peer.room is not None:
        previous = rooms.get(peer.room)
        if previous is not None:
            previous.discard(peer)
            if not previous:
                del rooms[peer.room]
    peer.room = joined_room
    peer.name = name
    rooms.setdefault(joined_room, set()).add(peer)
    messages = database.execute(
        CURRENT_HISTORY, (joined_room, HISTORY_LIMIT)
    ).fetchall()
    messages.reverse()
    try:
        prune_rooms(database, rooms)
    except sqlite3.Error:
        logger.exception("Could not prune chat rooms")
    peer.send({"type": "joined", "room": joined_room})
    peer.send(
        {"type": "history", "messages": [history_item(item) for item in messages]}
    )
    notify_room(
        rooms,
        joined_room,
        {"type": "system", "text": f"{peer.name} joined"},
        exclude=peer,
    )


def post_message(
    database: sqlite3.Connection,
    rooms: dict[str, set[Peer]],
    peer: Peer,
    request_data: dict[str, Any],
    message_limiter: RateLimiter,
    state: "ChatState",
) -> None:
    """Store one message and fan it out without awaiting any peer."""

    if peer.room is None:
        peer.send({"type": "error", "message": "Join a room first"})
        return
    raw_text = request_data.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        peer.send({"type": "error", "message": "Message cannot be empty"})
        return
    text = raw_text.strip()
    if len(text) > MAX_MESSAGE_LENGTH:
        peer.send(
            {
                "type": "error",
                "message": "Message is too long"
                f" ({MAX_MESSAGE_LENGTH} characters max)",
            }
        )
        return
    if not message_limiter.allow():
        peer.send({"type": "error", "message": "Slow down: too many messages"})
        return

    created_at = now_iso()
    try:
        cursor = database.execute(
            INSERT_MESSAGE, (peer.room, peer.name, text, created_at)
        )
        database.execute(PRUNE_ROOM, (peer.room, peer.room, MAX_STORED_MESSAGES))
        state.inserts_since_total_prune += 1
        if state.inserts_since_total_prune >= TOTAL_PRUNE_INTERVAL:
            state.inserts_since_total_prune = 0
            database.execute(PRUNE_TOTAL, (MAX_TOTAL_MESSAGES,))
        schedule_commit(state)
    except sqlite3.Error:
        logger.exception("Could not save chat message")
        peer.send({"type": "error", "message": "Message could not be saved"})
        return

    payload = {
        "type": "message",
        "id": cursor.lastrowid,
        "name": peer.name,
        "text": text,
        "createdAt": created_at,
    }
    notify_room(rooms, peer.room, payload)


def create_app(database_path: Path = DATABASE_PATH) -> Flask:
    app = Flask(__name__)
    app.config["SOCK_SERVER_OPTIONS"] = {
        "max_message_size": 8192,
        "ping_interval": HEARTBEAT_SECONDS,
    }
    state = ChatState(database_path)
    app.extensions[STATE_KEY] = state
    sock = Sock(app)

    @app.before_request
    def authorize_chat_connection() -> Any:
        if request.path != "/chat":
            return None
        if not origin_allowed(request):
            logger.warning(
                "Rejected WebSocket upgrade from origin %r for host %r",
                request.headers.get("Origin"),
                request.host,
            )
            return make_response("Origin not allowed", 403)
        address = request.remote_addr or "unknown"
        with state.lock:
            if not state.connections.acquire(address):
                logger.warning(
                    "Rejected WebSocket from %s: connection limit", address
                )
                return make_response("Too many connections", 503)
        g.chat_address = address
        g.chat_slot = True
        return None

    @app.teardown_request
    def release_unclaimed_connection(error: BaseException | None) -> None:
        del error
        if getattr(g, "chat_slot", False) and not getattr(g, "chat_released", False):
            with state.lock:
                state.connections.release(g.chat_address)
            g.chat_released = True

    @app.get("/")
    def index() -> Any:
        response = make_response(send_file(PAGE_PATH, mimetype="text/html"))
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/healthz")
    def health() -> Any:
        with state.lock:
            try:
                stored_rooms = state.database.execute(
                    "SELECT COUNT(*) FROM rooms"
                ).fetchone()[0]
                stored_messages = state.database.execute(
                    "SELECT COUNT(*) FROM messages"
                ).fetchone()[0]
            except sqlite3.Error:
                logger.exception("Health check could not read the database")
                return make_response("Database unavailable", 503)
            return jsonify(
                {
                    "ok": True,
                    "protocol": PROTOCOL_VERSION,
                    "uptimeSeconds": round(time.monotonic() - state.started_at, 1),
                    "activeRooms": len(state.rooms),
                    "peers": sum(len(members) for members in state.rooms.values()),
                    "storedRooms": stored_rooms,
                    "storedMessages": stored_messages,
                    "droppedPeers": state.dropped_peers,
                    "pendingWrites": state.pending_writes,
                }
            )

    @app.get("/servers")
    def list_public_servers() -> Any:
        response = jsonify({"servers": PUBLIC_SERVERS})
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Cache-Control"] = "public, max-age=60"
        return response

    @app.post("/rooms")
    def create_room() -> Any:
        if not origin_allowed(request):
            logger.warning(
                "Rejected room creation from origin %r for host %r",
                request.headers.get("Origin"),
                request.host,
            )
            return make_response("Origin not allowed", 403)

        def add_origin_header(response: Any) -> Any:
            origin = request.headers.get("Origin")
            if origin is not None and origin.rstrip("/") in ALLOWED_ORIGINS:
                response.headers["Access-Control-Allow-Origin"] = origin.rstrip("/")
                response.headers["Vary"] = "Origin"
            return response

        address = request.remote_addr or "unknown"
        with state.lock:
            if not state.room_limiter.allow(address):
                return add_origin_header(
                    make_response("Too many rooms, try again later", 429)
                )
            for _ in range(100):
                room = str(secrets.randbelow(0x100000000))
                key = secrets.token_urlsafe(9)
                try:
                    state.database.execute(
                        "INSERT INTO rooms (room, created_at, key_hash) VALUES (?, ?, ?)",
                        (room, now_iso(), hashlib.sha256(key.encode()).hexdigest()),
                    )
                    state.database.commit()
                except sqlite3.IntegrityError:
                    continue
                except sqlite3.Error:
                    logger.exception("Could not create chat room")
                    return add_origin_header(
                        make_response("Room could not be created", 500)
                    )
                try:
                    prune_rooms(state.database, state.rooms)
                except sqlite3.Error:
                    logger.exception("Could not prune chat rooms")
                return add_origin_header(
                    make_response(jsonify({"room": room, "key": key}), 201)
                )
        return add_origin_header(
            make_response("Could not allocate a unique room number", 503)
        )

    @sock.route("/chat")
    def chat(websocket: Any) -> None:
        address = getattr(g, "chat_address", request.remote_addr or "unknown")
        peer = Peer(websocket, state)
        peer.task = threading.Thread(
            target=write_frames,
            args=(peer, state),
            name="chat-peer-writer",
            daemon=True,
        )
        peer.task.start()
        peer.send(
            {
                "type": "hello",
                "protocol": PROTOCOL_VERSION,
                "features": ["roomkey", "presence", "since", "rename"],
            }
        )
        message_limiter = RateLimiter(MESSAGE_BURST, MESSAGE_REFILL_PER_SECOND)
        join_limiter = RateLimiter(JOIN_BURST, JOIN_REFILL_PER_SECOND)
        try:
            while peer.alive:
                data = websocket.receive()
                if data is None:
                    break
                if not isinstance(data, str):
                    peer.send({"type": "error", "message": "Text frames only"})
                    continue
                try:
                    request_data = json.loads(data)
                except json.JSONDecodeError:
                    peer.send({"type": "error", "message": "Invalid JSON"})
                    continue
                if not isinstance(request_data, dict):
                    peer.send({"type": "error", "message": "Invalid request"})
                    continue
                with state.lock:
                    kind = request_data.get("type")
                    if kind == "join":
                        join_room(
                            state.database,
                            state.rooms,
                            peer,
                            request_data,
                            join_limiter,
                        )
                    elif kind == "rename":
                        rename_peer(state.rooms, peer, request_data)
                    elif kind == "message":
                        post_message(
                            state.database,
                            state.rooms,
                            peer,
                            request_data,
                            message_limiter,
                            state,
                        )
                    elif kind == "who":
                        send_roster(state.rooms, peer)
                    elif kind == "since":
                        send_since(state.database, peer, request_data)
                    else:
                        peer.send({"type": "error", "message": "Unknown request type"})
        except (OSError, RuntimeError):
            logger.info("WebSocket connection ended for %s", address)
        finally:
            with state.lock:
                peer.alive = False
                if peer.room is not None:
                    remaining = state.rooms.get(peer.room)
                    if remaining is not None:
                        remaining.discard(peer)
                        notify_room(
                            state.rooms,
                            peer.room,
                            {"type": "system", "text": f"{peer.name} left"},
                        )
                        if not remaining:
                            del state.rooms[peer.room]
            try:
                peer.queue.put_nowait(None)
            except queue.Full:
                try:
                    peer.queue.get_nowait()
                except queue.Empty:
                    pass
                peer.queue.put_nowait(None)
            peer.close()
            if peer.task is not None:
                peer.task.join(timeout=SEND_TIMEOUT_SECONDS)
            with state.lock:
                state.connections.release(address)
            g.chat_released = True

    return app


app = create_app()
atexit.register(app.extensions[STATE_KEY].close)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    app.run(
        host=os.environ.get("CHAT_HOST", DEFAULT_HOST),
        port=int(os.environ.get("PORT", "3000")),
        threaded=True,
    )
