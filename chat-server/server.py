import json
import logging
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

MAX_MESSAGE_LENGTH = 500
MAX_NAME_LENGTH = 20
HISTORY_LIMIT = 50
BASE_DIR = Path(__file__).resolve().parent
PAGE_PATH = BASE_DIR.parent / "index.html"
DATABASE_PATH = BASE_DIR / "data" / "chat.sqlite"
DB_KEY = web.AppKey("database", sqlite3.Connection)
ROOMS_KEY = web.AppKey("rooms", dict[str, set[web.WebSocketResponse]])
logger = logging.getLogger("gravity_pixel_chat")


def normalize_room(value: Any) -> str | None:
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        return None
    if not 1 <= len(value) <= 10:
        return None
    number = int(value)
    if number > 0xFFFFFFFF:
        return None
    return str(number)


async def index(request: web.Request) -> web.FileResponse:
    del request
    return web.FileResponse(
        PAGE_PATH,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "no-referrer",
        },
    )


async def create_room(request: web.Request) -> web.Response:
    database = request.app[DB_KEY]
    for _ in range(100):
        room = str(secrets.randbelow(0x100000000))
        created_at = (
            datetime.now(timezone.utc)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z")
        )
        try:
            database.execute(
                "INSERT INTO rooms (room, created_at) VALUES (?, ?)",
                (room, created_at),
            )
            database.commit()
        except sqlite3.IntegrityError:
            continue
        except sqlite3.Error:
            logger.exception("Could not create chat room")
            raise web.HTTPInternalServerError(text="Room could not be created")
        return web.json_response({"room": room}, status=201)
    raise web.HTTPServiceUnavailable(text="Could not allocate a unique room number")


async def chat(request: web.Request) -> web.WebSocketResponse:
    socket = web.WebSocketResponse(max_msg_size=8192)
    await socket.prepare(request)
    database = request.app[DB_KEY]
    rooms = request.app[ROOMS_KEY]
    room: str | None = None
    name = "OPERATOR"

    try:
        async for message in socket:
            if message.type == WSMsgType.ERROR:
                logger.warning("WebSocket error: %s", socket.exception())
                break
            if message.type != WSMsgType.TEXT:
                await socket.send_json({"type": "error", "message": "Text frames only"})
                continue

            try:
                request_data = json.loads(message.data)
            except json.JSONDecodeError:
                await socket.send_json({"type": "error", "message": "Invalid JSON"})
                continue
            if not isinstance(request_data, dict):
                await socket.send_json({"type": "error", "message": "Invalid request"})
                continue

            if request_data.get("type") == "join":
                joined_room = normalize_room(request_data.get("room"))
                if joined_room is None:
                    await socket.send_json(
                        {"type": "error", "message": "Invalid 32-bit room number"}
                    )
                    continue
                try:
                    database.execute(
                        """
                        INSERT OR IGNORE INTO rooms (room, created_at)
                        VALUES (?, ?)
                        """,
                        (
                            room,
                            datetime.now(timezone.utc)
                            .isoformat(timespec="milliseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    database.commit()
                except sqlite3.Error:
                    logger.exception("Could not register chat room")
                    await socket.send_json(
                        {"type": "error", "message": "Room could not be opened"}
                    )
                    continue
                if room is not None:
                    rooms[room].discard(socket)
                    if not rooms[room]:
                        del rooms[room]
                room = joined_room
                raw_name = request_data.get("name")
                if isinstance(raw_name, str):
                    name = raw_name.strip()[:MAX_NAME_LENGTH] or "OPERATOR"
                else:
                    name = "OPERATOR"
                rooms.setdefault(room, set()).add(socket)
                messages = database.execute(
                    """
                    SELECT id, name, text, created_at
                    FROM messages
                    WHERE room = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (room, HISTORY_LIMIT),
                ).fetchall()
                messages.reverse()
                await socket.send_json({"type": "joined", "room": room})
                await socket.send_json(
                    {
                        "type": "history",
                        "messages": [
                            {
                                "id": item[0],
                                "name": item[1],
                                "text": item[2],
                                "createdAt": item[3],
                            }
                            for item in messages
                        ],
                    }
                )
                continue

            if request_data.get("type") == "message":
                if room is None:
                    await socket.send_json(
                        {"type": "error", "message": "Join a room first"}
                    )
                    continue
                raw_text = request_data.get("text")
                if not isinstance(raw_text, str) or not raw_text.strip():
                    await socket.send_json(
                        {"type": "error", "message": "Message cannot be empty"}
                    )
                    continue
                text = raw_text.strip()
                if len(text) > MAX_MESSAGE_LENGTH:
                    await socket.send_json(
                        {
                            "type": "error",
                            "message": "Message is too long (500 characters max)",
                        }
                    )
                    continue

                created_at = (
                    datetime.now(timezone.utc)
                    .isoformat(timespec="milliseconds")
                    .replace("+00:00", "Z")
                )
                try:
                    cursor = database.execute(
                        """
                        INSERT INTO messages (room, name, text, created_at)
                        VALUES (?, ?, ?, ?)
                        """,
                        (room, name, text, created_at),
                    )
                    database.commit()
                except sqlite3.Error:
                    logger.exception("Could not save chat message")
                    await socket.send_json(
                        {"type": "error", "message": "Message could not be saved"}
                    )
                    continue

                payload = {
                    "type": "message",
                    "id": cursor.lastrowid,
                    "name": name,
                    "text": text,
                    "createdAt": created_at,
                }
                for peer in tuple(rooms.get(room, ())):
                    if not peer.closed:
                        await peer.send_json(payload)
                continue

            await socket.send_json(
                {"type": "error", "message": "Unknown request type"}
            )
    finally:
        if room is not None:
            rooms[room].discard(socket)
            if not rooms[room]:
                del rooms[room]

    return socket


def create_app(database_path: Path = DATABASE_PATH) -> web.Application:
    app = web.Application()
    app.router.add_get("/", index)
    app.router.add_post("/rooms", create_room)
    app.router.add_get("/chat", chat)

    async def on_startup(application: web.Application) -> None:
        database_path.parent.mkdir(parents=True, exist_ok=True)
        database = sqlite3.connect(database_path)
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
                room TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            );
            """
        )
        application[DB_KEY] = database
        application[ROOMS_KEY] = {}

    async def on_shutdown(application: web.Application) -> None:
        application[DB_KEY].close()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    web.run_app(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "3000")),
    )
