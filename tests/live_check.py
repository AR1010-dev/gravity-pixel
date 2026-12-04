"""End-to-end check against a real aiohttp server and real WebSockets.

Needs aiohttp installed (the same version the service runs):

    python3 -m pip install -r chat-server/requirements.txt
    python3 tests/live_check.py

Starts a throwaway server on a loopback port with a temporary database, then
exercises the page, /healthz, POST /rooms and the chat protocol.
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

try:
    from aiohttp import ClientSession, web
except ImportError:  # pragma: no cover - reported as a skip
    print("SKIP live_check: aiohttp is not installed")
    sys.exit(0)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "chat-server"))

import server  # noqa: E402

RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))


async def receive(socket, kind, timeout=2.0):
    """Read frames until one of `kind` arrives; returns it or None."""
    while True:
        try:
            raw = await asyncio.wait_for(socket.receive(), timeout)
        except asyncio.TimeoutError:
            return None
        if raw.type.name != "TEXT":
            return None
        payload = json.loads(raw.data)
        if payload.get("type") == kind:
            return payload


async def main():
    with tempfile.TemporaryDirectory() as tmp:
        app = server.create_app(Path(tmp) / "chat.sqlite")
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # noqa: SLF001
        base = "http://127.0.0.1:%d" % port
        origin = {"Origin": base}
        try:
            async with ClientSession() as session:
                response = await session.get(base + "/")
                page = await response.text()
                check("serves the canvas page", response.status == 200
                      and "<canvas" in page, str(response.status))

                response = await session.get(base + "/servers")
                directory = await response.json()
                check("public server directory is served over HTTP",
                      response.status == 200
                      and directory == {"servers": server.PUBLIC_SERVERS},
                      str(directory))
                check("directory permits public cross-origin reads",
                      response.headers.get("Access-Control-Allow-Origin") == "*",
                      str(response.headers))

                response = await session.get(base + "/healthz")
                health = await response.json()
                check("healthz answers ok", response.status == 200
                      and health.get("ok") is True, str(health))
                check("healthz reports the protocol",
                      health.get("protocol") == server.PROTOCOL_VERSION, str(health))
                check("healthz has room and peer counters",
                      {"activeRooms", "peers", "storedMessages"} <= set(health),
                      str(sorted(health)))

                response = await session.post(base + "/rooms", headers=origin)
                created = await response.json()
                check("POST /rooms creates a keyed room",
                      response.status == 201 and created.get("room")
                      and created.get("key"), "%s %s" % (response.status, created))
                room, key = created["room"], created["key"]

                evil = await session.post(base + "/rooms",
                                          headers={"Origin": "http://evil.example"})
                check("POST /rooms refuses a foreign origin", evil.status == 403,
                      str(evil.status))

                first = await session.ws_connect(
                    base.replace("http", "ws") + "/chat", headers=origin)
                hello = await receive(first, "hello")
                check("socket opens with the protocol hello",
                      hello and hello.get("protocol") == server.PROTOCOL_VERSION,
                      str(hello))
                check("hello lists the features",
                      hello and {"roomkey", "presence", "since"} <= set(hello["features"]),
                      str(hello))

                await first.send_json({"type": "join", "room": room, "name": "Alice"})
                missing = await receive(first, "error")
                check("keyed room refuses a join without a key",
                      missing and "key required" in missing["message"].lower(),
                      str(missing))

                await first.send_json({"type": "join", "room": room, "name": "Alice",
                                       "key": "wrong"})
                wrong = await receive(first, "error")
                check("keyed room refuses a wrong key",
                      wrong and "wrong room key" in wrong["message"].lower(), str(wrong))

                await first.send_json({"type": "join", "room": room, "name": "Alice",
                                       "key": key})
                joined = await receive(first, "joined")
                check("right key joins the room", joined and joined["room"] == room,
                      str(joined))

                second = await session.ws_connect(
                    base.replace("http", "ws") + "/chat", headers=origin)
                await receive(second, "hello")
                await second.send_json({"type": "join", "room": room, "name": "Bob",
                                        "key": key})
                await receive(second, "joined")
                notice = await receive(first, "system")
                check("the room is told who joined",
                      notice and "Bob joined" in notice["text"], str(notice))

                await second.send_json({"type": "message", "text": "hello live"})
                delivered = await receive(first, "message")
                check("messages fan out over a real socket",
                      delivered and delivered["text"] == "hello live"
                      and delivered["name"] == "Bob" and delivered.get("createdAt"),
                      str(delivered))

                await first.send_json({"type": "who"})
                roster = await receive(first, "roster")
                check("who lists the room",
                      roster and sorted(roster["members"]) == ["Alice", "Bob"], str(roster))

                await first.send_json({"type": "since", "id": delivered["id"]})
                backfill = await receive(first, "history")
                check("since returns only newer messages",
                      backfill and backfill.get("backfill") is True
                      and backfill["messages"] == [], str(backfill))

                await second.close()
                left = await receive(first, "system")
                check("the room is told who left",
                      left and "Bob left" in left["text"], str(left))
                await first.close()
        finally:
            await runner.cleanup()

    failed = [item for item in RESULTS if not item[1]]
    for name, ok, detail in RESULTS:
        print(("ok   " if ok else "FAIL ") + name + ("" if ok else " -> " + detail))
    print("%d/%d live checks passed" % (len(RESULTS) - len(failed), len(RESULTS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
