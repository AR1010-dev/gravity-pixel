import asyncio
import contextlib
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
from collections.abc import Collection
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp import WSMsgType, web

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
DB_KEY = web.AppKey("database", sqlite3.Connection)
ROOMS_KEY = web.AppKey("rooms", dict)
ROOM_LIMITER_KEY = web.AppKey("room_limiter", object)
CONNECTIONS_KEY = web.AppKey("connections", object)
logger = logging.getLogger("gravity_pixel_chat")
_inserts_since_total_prune = 0
STATS: dict[str, int] = {"dropped": 0}
_pending_writes = 0
_last_commit_at = 0.0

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


def origin_allowed(request: web.Request) -> bool:
    """Accept loopback/configured hosts from same-origin browsers only.

    The request Host must be on the allowlist *and* match the Origin, so a
    DNS-rebound name cannot pass by matching itself. Requests without Origin
    (CLI tools, tests) are accepted once the Host is trusted.
    """
    hostname, port = split_host(request.host)
    if hostname is None or hostname not in ALLOWED_HOSTS:
        return False
    fetch_site = request.headers.get("Sec-Fetch-Site")
    if fetch_site not in (None, "same-origin", "none"):
        return False
    origin = request.headers.get("Origin")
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

    __slots__ = ("socket", "queue", "task", "room", "name", "alive")

    def __init__(self, socket: web.WebSocketResponse) -> None:
        self.socket = socket
        self.queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(
            maxsize=SEND_QUEUE_SIZE
        )
        self.task: asyncio.Task[None] | None = None
        self.room: str | None = None
        self.name = "OPERATOR"
        self.alive = True

    def send(self, payload: dict[str, Any]) -> bool:
        """Queue one frame. A peer that cannot keep up is dropped."""
        if not self.alive:
            return False
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            logger.warning("Dropping a peer whose send queue is full")
            STATS["dropped"] += 1
            self.alive = False
            return False
        return True


async def close_socket(socket: web.WebSocketResponse) -> None:
    try:
        await asyncio.wait_for(socket.close(), timeout=SEND_TIMEOUT_SECONDS)
    except (asyncio.TimeoutError, ConnectionResetError, RuntimeError):
        pass


async def write_frames(peer: Peer) -> None:
    """Drain one peer's queue; a peer that stops reading is disconnected."""
    try:
        while True:
            payload = await peer.queue.get()
            await asyncio.wait_for(
                peer.socket.send_json(payload), timeout=SEND_TIMEOUT_SECONDS
            )
    except asyncio.CancelledError:
        raise
    except (asyncio.TimeoutError, ConnectionResetError, RuntimeError):
        STATS["dropped"] += 1
        logger.warning("Dropping a WebSocket peer that stopped reading")
    finally:
        peer.alive = False
        task = asyncio.current_task()
        if task is not None and task.cancelling() == 0:
            await close_socket(peer.socket)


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


def schedule_commit(database: sqlite3.Connection) -> None:
    """Commit at most every COMMIT_INTERVAL_SECONDS, or every COMMIT_BATCH_SIZE writes."""
    global _pending_writes
    _pending_writes += 1
    if (
        _pending_writes >= COMMIT_BATCH_SIZE
        or time.monotonic() - _last_commit_at >= COMMIT_INTERVAL_SECONDS
    ):
        flush_commits(database)


def flush_commits(database: sqlite3.Connection) -> None:
    global _pending_writes, _last_commit_at
    _last_commit_at = time.monotonic()
    if _pending_writes == 0:
        return
    _pending_writes = 0
    try:
        database.commit()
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


async def index(request: web.Request) -> web.FileResponse:
    del request
    return web.FileResponse(
        PAGE_PATH,
        headers={
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


async def health(request: web.Request) -> web.Response:
    """Small JSON snapshot for uptime checks and eyeballing load."""
    database = request.app[DB_KEY]
    rooms: dict[str, set[Peer]] = request.app[ROOMS_KEY]
    try:
        stored_rooms = database.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        stored_messages = database.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    except sqlite3.Error:
        logger.exception("Health check could not read the database")
        raise web.HTTPServiceUnavailable(text="Database unavailable")
    return web.json_response(
        {
            "ok": True,
            "protocol": PROTOCOL_VERSION,
            "activeRooms": len(rooms),
            "peers": sum(len(members) for members in rooms.values()),
            "storedRooms": stored_rooms,
            "storedMessages": stored_messages,
            "droppedPeers": STATS["dropped"],
        }
    )


async def list_public_servers(request: web.Request) -> web.Response:
    del request
    return web.json_response(
        {"servers": PUBLIC_SERVERS},
        headers={
            "Access-Control-Allow-Origin": "*",
            "Cache-Control": "public, max-age=60",
        },
    )


async def create_room(request: web.Request) -> web.Response:
    if not origin_allowed(request):
        logger.warning(
            "Rejected room creation from origin %r for host %r",
            request.headers.get("Origin"),
            request.host,
        )
        raise web.HTTPForbidden(text="Origin not allowed")
    limiter: RateLimiter = request.app[ROOM_LIMITER_KEY]
    if not limiter.allow(request.remote or "unknown"):
        raise web.HTTPTooManyRequests(text="Too many rooms, try again later")

    database = request.app[DB_KEY]
    for _ in range(100):
        room = str(secrets.randbelow(0x100000000))
        key = secrets.token_urlsafe(9)
        try:
            database.execute(
                "INSERT INTO rooms (room, created_at, key_hash) VALUES (?, ?, ?)",
                (room, now_iso(), hashlib.sha256(key.encode()).hexdigest()),
            )
            database.commit()
        except sqlite3.IntegrityError:
            continue
        except sqlite3.Error:
            logger.exception("Could not create chat room")
            raise web.HTTPInternalServerError(text="Room could not be created")
        try:
            prune_rooms(database, request.app[ROOMS_KEY])
        except sqlite3.Error:
            logger.exception("Could not prune chat rooms")
        return web.json_response({"room": room, "key": key}, status=201)
    raise web.HTTPServiceUnavailable(text="Could not allocate a unique room number")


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
    if peer.room is not None:
        previous = rooms.get(peer.room)
        if previous is not None:
            previous.discard(peer)
            if not previous:
                del rooms[peer.room]
    peer.room = joined_room
    raw_name = request_data.get("name")
    name = raw_name.strip()[:MAX_NAME_LENGTH] if isinstance(raw_name, str) else ""
    peer.name = name or "OPERATOR"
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
) -> None:
    """Store one message and fan it out without awaiting any peer."""
    global _inserts_since_total_prune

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
        _inserts_since_total_prune += 1
        if _inserts_since_total_prune >= TOTAL_PRUNE_INTERVAL:
            _inserts_since_total_prune = 0
            database.execute(PRUNE_TOTAL, (MAX_TOTAL_MESSAGES,))
        schedule_commit(database)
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


async def chat(request: web.Request) -> web.WebSocketResponse:
    if not origin_allowed(request):
        logger.warning(
            "Rejected WebSocket upgrade from origin %r for host %r",
            request.headers.get("Origin"),
            request.host,
        )
        raise web.HTTPForbidden(text="Origin not allowed")

    address = request.remote or "unknown"
    connections: ConnectionLimiter = request.app[CONNECTIONS_KEY]
    if not connections.acquire(address):
        logger.warning("Rejected WebSocket from %s: connection limit", address)
        raise web.HTTPServiceUnavailable(text="Too many connections")
    socket = web.WebSocketResponse(max_msg_size=8192, heartbeat=HEARTBEAT_SECONDS)
    try:
        await socket.prepare(request)
    except BaseException:
        connections.release(address)
        raise
    database = request.app[DB_KEY]
    rooms: dict[str, set[Peer]] = request.app[ROOMS_KEY]
    peer = Peer(socket)
    peer.task = asyncio.create_task(write_frames(peer))
    peer.send(
        {
            "type": "hello",
            "protocol": PROTOCOL_VERSION,
            "features": ["roomkey", "presence", "since"],
        }
    )
    message_limiter = RateLimiter(MESSAGE_BURST, MESSAGE_REFILL_PER_SECOND)
    join_limiter = RateLimiter(JOIN_BURST, JOIN_REFILL_PER_SECOND)

    try:
        async for message in socket:
            if message.type == WSMsgType.ERROR:
                logger.warning("WebSocket error: %s", socket.exception())
                break
            if message.type != WSMsgType.TEXT:
                peer.send({"type": "error", "message": "Text frames only"})
                continue

            try:
                request_data = json.loads(message.data)
            except json.JSONDecodeError:
                peer.send({"type": "error", "message": "Invalid JSON"})
                continue
            if not isinstance(request_data, dict):
                peer.send({"type": "error", "message": "Invalid request"})
                continue

            kind = request_data.get("type")
            if kind == "join":
                join_room(database, rooms, peer, request_data, join_limiter)
            elif kind == "message":
                post_message(database, rooms, peer, request_data, message_limiter)
            elif kind == "who":
                send_roster(rooms, peer)
            elif kind == "since":
                send_since(database, peer, request_data)
            else:
                peer.send({"type": "error", "message": "Unknown request type"})

            # Give the per-peer writers a turn before the next frame. Without
            # this a client that sends a burst is handled without ever yielding,
            # so nobody's queue drains and healthy peers overflow and get cut.
            await asyncio.sleep(0)
    finally:
        peer.alive = False
        if peer.task is not None:
            peer.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await peer.task
        if peer.room is not None:
            remaining = rooms.get(peer.room)
            if remaining is not None:
                remaining.discard(peer)
                notify_room(
                    rooms,
                    peer.room,
                    {"type": "system", "text": f"{peer.name} left"},
                )
                if not remaining:
                    del rooms[peer.room]
        await close_socket(socket)
        connections.release(address)

    return socket


def create_app(database_path: Path = DATABASE_PATH) -> web.Application:
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_post("/rooms", create_room)
    app.router.add_get("/chat", chat)
    app.router.add_get("/healthz", health)
    app.router.add_get("/servers", list_public_servers)

    async def on_startup(application: web.Application) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        database = sqlite3.connect(database_path)
        try:
            database_path.chmod(0o600)
        except OSError:
            logger.warning("Could not restrict permissions on %s", database_path)
        prepare_schema(database)
        try:
            prune_rooms(database, ())
        except sqlite3.Error:
            logger.exception("Could not prune chat rooms at startup")
        application[DB_KEY] = database
        application[ROOMS_KEY] = {}
        application[ROOM_LIMITER_KEY] = RateLimiter(
            ROOM_BURST, ROOM_REFILL_PER_SECOND
        )
        application[CONNECTIONS_KEY] = ConnectionLimiter(
            MAX_CONNECTIONS, MAX_CONNECTIONS_PER_ADDRESS
        )

    async def on_shutdown(application: web.Application) -> None:
        flush_commits(application[DB_KEY])
        application[DB_KEY].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(
        create_app(),
        host=os.environ.get("CHAT_HOST", DEFAULT_HOST),
        port=int(os.environ.get("PORT", "3000")),
    )
