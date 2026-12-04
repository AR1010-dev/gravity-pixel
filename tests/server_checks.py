"""Exercise the fixed server.py through a fake aiohttp layer."""

import asyncio
import json
import sqlite3
import stat
import sys
import tempfile
import time
import types
from pathlib import Path

# ---------------------------------------------------------------- fake aiohttp


class HTTPError(Exception):
    def __init__(self, status=None, text=""):
        super().__init__(text)
        self.status = status
        self.text = text


class FakeWS:
    def __init__(self, stall=False):
        self.inbox = asyncio.Queue()
        self.sent = []
        self.stall = stall
        self._closed = False

    def push(self, item):
        self.inbox.put_nowait(item)

    @property
    def closed(self):
        return self._closed

    async def prepare(self, request):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.inbox.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def send_json(self, payload):
        if self.stall:
            await asyncio.Event().wait()
        self.sent.append(payload)

    async def close(self):
        if not self._closed:
            self._closed = True
            self.inbox.put_nowait(None)

    def exception(self):
        return None


PENDING_SOCKETS = []


def _dummy(name):
    return type(name, (), {"__init__": lambda self, *self_args, **kw: None})


web = types.ModuleType("aiohttp.web")
web.__getattr__ = _dummy
web.AppKey = lambda name, app_type=None: ("key", name)
web.WebSocketResponse = lambda **kw: PENDING_SOCKETS.pop(0)
web.HTTPForbidden = lambda **kw: HTTPError(status=403, **kw)
web.HTTPTooManyRequests = lambda **kw: HTTPError(status=429, **kw)
web.HTTPInternalServerError = lambda **kw: HTTPError(status=500, **kw)
web.HTTPServiceUnavailable = lambda **kw: HTTPError(status=503, **kw)
web.json_response = lambda payload, status=200, headers=None: types.SimpleNamespace(
    payload=payload, status=status, headers=headers or {}
)
web.run_app = lambda *a, **kw: None


class FakeApp(dict):
    def __init__(self):
        super().__init__()
        self.on_startup = []
        self.on_shutdown = []
        self.router = types.SimpleNamespace(
            add_get=lambda *a, **kw: None, add_post=lambda *a, **kw: None
        )


web.Application = FakeApp

aio = types.ModuleType("aiohttp")
aio.web = web
aio.WSMsgType = types.SimpleNamespace(TEXT="text", ERROR="error", BINARY="binary")
sys.modules["aiohttp"] = aio
sys.modules["aiohttp.web"] = web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "chat-server"))
import server  # noqa: E402

DEFAULTS = {
    name: getattr(server, name)
    for name in (
        "SEND_TIMEOUT_SECONDS",
        "SEND_QUEUE_SIZE",
        "MESSAGE_BURST",
        "MESSAGE_REFILL_PER_SECOND",
        "JOIN_BURST",
        "JOIN_REFILL_PER_SECOND",
        "MAX_STORED_MESSAGES",
        "MAX_TOTAL_MESSAGES",
        "TOTAL_PRUNE_INTERVAL",
        "MAX_STORED_ROOMS",
        "ROOM_TTL_SECONDS",
        "MAX_CONNECTIONS",
        "MAX_CONNECTIONS_PER_ADDRESS",
    )
}


def reset_constants():
    for name, value in DEFAULTS.items():
        setattr(server, name, value)
    server._inserts_since_total_prune = 0


RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))


def frame(payload):
    return types.SimpleNamespace(
        type=server.WSMsgType.TEXT, data=json.dumps(payload)
    )


def text_frame(raw):
    return types.SimpleNamespace(type=server.WSMsgType.TEXT, data=raw)


def request_for(app, host="127.0.0.1:3000", origin=None, site=None,
                remote="127.0.0.1"):
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if site is not None:
        headers["Sec-Fetch-Site"] = site
    return types.SimpleNamespace(
        headers=headers, host=host, app=app, remote=remote
    )


async def start_app(db_path):
    app = server.create_app(db_path)
    for hook in app.on_startup:
        await hook(app)
    return app


async def open_peer(app, ws, **kwargs):
    PENDING_SOCKETS.append(ws)
    return asyncio.create_task(server.chat(request_for(app, **kwargs)))


async def shutdown(sockets, tasks):
    for ws in sockets:
        await ws.close()
    await asyncio.gather(*tasks, return_exceptions=True)


def sent_of(ws, kind):
    return [item for item in ws.sent if item["type"] == kind]


# ---------------------------------------------------------------------- tests


async def test_storage():
    reset_constants()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "data" / "chat.sqlite"
        app = await start_app(db_path)
        db = app[server.DB_KEY]
        check("database file is 0600", stat.S_IMODE(db_path.stat().st_mode) == 0o600,
              oct(stat.S_IMODE(db_path.stat().st_mode)))
        check("data directory is 0700",
              stat.S_IMODE(db_path.parent.stat().st_mode) == 0o700,
              oct(stat.S_IMODE(db_path.parent.stat().st_mode)))
        columns = {row[1]: row[3] for row in db.execute("PRAGMA table_info(rooms)")}
        check("rooms.room is NOT NULL", columns.get("room") == 1, str(columns))
        db.close()


async def test_migration():
    reset_constants()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "legacy.sqlite"
        legacy = sqlite3.connect(db_path)
        legacy.executescript(
            "CREATE TABLE rooms (room TEXT PRIMARY KEY, created_at TEXT NOT NULL);"
        )
        legacy.execute("INSERT INTO rooms VALUES (NULL, 'old')")
        legacy.execute("INSERT INTO rooms VALUES ('42', 'old')")
        legacy.commit()
        legacy.close()

        app = await start_app(db_path)
        db = app[server.DB_KEY]
        columns = {row[1]: row[3] for row in db.execute("PRAGMA table_info(rooms)")}
        rows = db.execute("SELECT room FROM rooms ORDER BY room").fetchall()
        check("legacy schema migrated to NOT NULL", columns.get("room") == 1,
              str(columns))
        check("legacy NULL rows dropped, real rooms kept", rows == [("42",)],
              str(rows))
        db.close()


async def test_origin_policy():
    reset_constants()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        cases = [
            ("loopback same-origin",
             dict(host="127.0.0.1:3000", origin="http://127.0.0.1:3000"), True),
            ("cross-site origin",
             dict(host="127.0.0.1:3000", origin="http://evil.example"), False),
            ("dns rebinding (evil host, evil origin)",
             dict(host="evil.example:3000", origin="http://evil.example:3000"),
             False),
            ("no origin, loopback host", dict(host="127.0.0.1:3000"), True),
            ("no origin, untrusted host", dict(host="evil.example:3000"), False),
            ("https origin on http host",
             dict(host="127.0.0.1:3000", origin="https://127.0.0.1:3000"), True),
            ("wrong port",
             dict(host="127.0.0.1:3000", origin="http://127.0.0.1:9999"), False),
            ("host alias mismatch",
             dict(host="127.0.0.1:3000", origin="http://localhost:3000"), False),
            ("ipv6 loopback",
             dict(host="[::1]:3000", origin="http://[::1]:3000"), True),
            ("null origin", dict(host="127.0.0.1:3000", origin="null"), False),
            ("cross-site fetch metadata",
             dict(host="127.0.0.1:3000", site="cross-site"), False),
            ("same-site fetch metadata",
             dict(host="127.0.0.1:3000", site="same-site"), False),
            ("same-origin fetch metadata",
             dict(host="127.0.0.1:3000", origin="http://127.0.0.1:3000",
                  site="same-origin"), True),
        ]
        for label, kwargs, expected in cases:
            got = server.origin_allowed(request_for(app, **kwargs))
            check(f"origin: {label}", got == expected, f"got {got}")

        ws = FakeWS()
        PENDING_SOCKETS.append(ws)
        try:
            await server.chat(
                request_for(app, host="evil.example:3000",
                            origin="http://evil.example:3000")
            )
            check("upgrade from rebound host is refused", False, "no exception")
        except HTTPError as error:
            check("upgrade from rebound host is refused", error.status == 403,
                  str(error.status))
        check("refused upgrade never opened a socket", ws.sent == [], str(ws.sent))
        app[server.DB_KEY].close()


async def test_room_endpoint():
    reset_constants()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        cross = request_for(app, origin="http://evil.example")
        try:
            await server.create_room(cross)
            check("POST /rooms refuses cross-origin", False, "no exception")
        except HTTPError as error:
            check("POST /rooms refuses cross-origin", error.status == 403,
                  str(error.status))

        rebound = request_for(app, host="evil.example:3000",
                              origin="http://evil.example:3000")
        try:
            await server.create_room(rebound)
            check("POST /rooms refuses rebound host", False, "no exception")
        except HTTPError as error:
            check("POST /rooms refuses rebound host", error.status == 403,
                  str(error.status))

        good = request_for(app, origin="http://127.0.0.1:3000")
        first = await server.create_room(good)
        check("POST /rooms works same-origin", first.status == 201,
              str(first.status))

        statuses = []
        for _ in range(8):
            try:
                statuses.append((await server.create_room(good)).status)
            except HTTPError as error:
                statuses.append(error.status)
        check("POST /rooms allows 4 more after the first",
              statuses.count(201) == 4, str(statuses))
        check("POST /rooms rate limits after burst",
              statuses.count(429) >= 1, str(statuses))
        app[server.DB_KEY].close()


async def test_public_server_directory():
    original = server.PUBLIC_SERVERS
    server.PUBLIC_SERVERS = [
        {"name": "Main", "url": "https://chat.example.test"}
    ]
    try:
        response = await server.list_public_servers(None)
        check(
            "GET /servers returns the configured public list",
            response.payload == {"servers": server.PUBLIC_SERVERS},
            str(response.payload),
        )
        check(
            "GET /servers is publicly readable and cacheable",
            response.headers.get("Access-Control-Allow-Origin") == "*"
            and response.headers.get("Cache-Control") == "public, max-age=60",
            str(response.headers),
        )
    finally:
        server.PUBLIC_SERVERS = original

    try:
        server.configured_public_servers(
            '[{"name":"bad","url":"javascript:alert(1)"}]'
        )
        check("directory rejects non-HTTP server URLs", False, "accepted URL")
    except ValueError:
        check("directory rejects non-HTTP server URLs", True)


async def test_chat_flow():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        alice = FakeWS()
        bob = FakeWS()
        carol = FakeWS()
        alice.push(frame({"type": "join", "room": "42", "name": "Alice"}))
        bob.push(frame({"type": "join", "room": "42", "name": "Bob"}))
        sockets = [alice, bob]
        tasks = [await open_peer(app, ws) for ws in sockets]
        await asyncio.sleep(0.05)

        check("joiner gets joined then history",
              [m["type"] for m in alice.sent[:3]] == ["hello", "joined", "history"],
              str([m["type"] for m in alice.sent[:4]]))
        rows = app[server.DB_KEY].execute("SELECT room FROM rooms").fetchall()
        check("room registered under its real number",
              rows == [("42",)], str(rows))

        alice.push(frame({"type": "message", "text": "hello"}))
        await asyncio.sleep(0.05)
        delivered = sent_of(bob, "message")
        check("peer receives the broadcast", len(delivered) == 1
              and delivered[0]["text"] == "hello", str(delivered))
        check("broadcast carries the sender's name",
              delivered and delivered[0]["name"] == "Alice", str(delivered))

        carol.push(frame({"type": "join", "room": "00042", "name": "Carol"}))
        sockets.append(carol)
        tasks.append(await open_peer(app, carol))
        await asyncio.sleep(0.05)
        history = sent_of(carol, "history")
        check("history replays on join",
              history and history[0]["messages"][-1]["text"] == "hello",
              str(history))

        early = FakeWS()
        early.push(frame({"type": "message", "text": "before join"}))
        sockets.append(early)
        tasks.append(await open_peer(app, early))

        noisy = FakeWS()
        noisy.push(frame({"type": "join", "room": "43", "name": "Noisy"}))
        noisy.push(text_frame("{not json"))
        noisy.push(frame({"type": "message"}))
        noisy.push(frame({"type": "message", "text": "x" * 600}))
        noisy.push(frame({"type": "wat"}))
        sockets.append(noisy)
        tasks.append(await open_peer(app, noisy))
        await asyncio.sleep(0.05)
        errors = [m["message"] for m in sent_of(noisy, "error")]
        check("validation still rejects bad input",
              errors == ["Invalid JSON", "Message cannot be empty",
                         "Message is too long (500 characters max)",
                         "Unknown request type"], str(errors))
        early_errors = [m["message"] for m in sent_of(early, "error")]
        check("message before join is refused",
              early_errors == ["Join a room first"], str(early_errors))

        await shutdown(sockets, tasks)
        check("all peers cleaned up", app[server.ROOMS_KEY] == {},
              str(app[server.ROOMS_KEY]))
        app[server.DB_KEY].close()


async def test_backpressure():
    reset_constants()
    PENDING_SOCKETS.clear()
    server.SEND_TIMEOUT_SECONDS = 0.05
    server.MESSAGE_BURST = 1000.0
    server.MESSAGE_REFILL_PER_SECOND = 1000.0
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        staller = FakeWS(stall=True)
        healthy = FakeWS()
        sender = FakeWS()
        for ws, who in ((staller, "Stall"), (healthy, "Healthy"),
                        (sender, "Sender")):
            ws.push(frame({"type": "join", "room": "7", "name": who}))
        sockets = [staller, healthy, sender]
        tasks = [await open_peer(app, ws) for ws in sockets]
        await asyncio.sleep(0.05)

        started = time.monotonic()
        sender.push(frame({"type": "message", "text": "one"}))
        deadline = started + 0.02
        while time.monotonic() < deadline and not sent_of(healthy, "message"):
            await asyncio.sleep(0.001)
        deliver_ms = (time.monotonic() - started) * 1000
        check("healthy peer is served without waiting for a stalled one",
              deliver_ms < 20.0, f"{deliver_ms:.1f} ms")

        peer = server.Peer(FakeWS())
        accepted = sum(
            1 for _ in range(server.SEND_QUEUE_SIZE) if peer.send({"t": "m"})
        )
        check("send queue holds exactly SEND_QUEUE_SIZE frames",
              accepted == server.SEND_QUEUE_SIZE, str(accepted))
        check("overflowing peer is marked dead",
              peer.send({"t": "m"}) is False and peer.alive is False)

        await asyncio.sleep(0.15)
        members = app[server.ROOMS_KEY].get("7", set())
        check("stalled peer is dropped from the room",
              len(members) <= 2, f"{len(members)} members left")
        await shutdown(sockets, tasks)
        app[server.DB_KEY].close()


async def test_rate_limit():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        ws = FakeWS()
        ws.push(frame({"type": "join", "room": "9", "name": "Flood"}))
        task = await open_peer(app, ws)
        await asyncio.sleep(0.05)
        for index in range(25):
            ws.push(frame({"type": "message", "text": f"m{index}"}))
        await asyncio.sleep(0.2)
        sent = sent_of(ws, "message")
        refusals = [m for m in sent_of(ws, "error") if "Slow down" in m["message"]]
        check("burst lets about 10 messages through",
              9 <= len(sent) <= 11, f"{len(sent)} delivered")
        check("remaining messages are refused",
              len(refusals) >= 13, f"{len(refusals)} refusals")
        await shutdown([ws], [task])
        app[server.DB_KEY].close()


async def test_caps():
    reset_constants()
    PENDING_SOCKETS.clear()
    server.MAX_STORED_MESSAGES = 20
    server.MAX_TOTAL_MESSAGES = 50
    server.TOTAL_PRUNE_INTERVAL = 5
    server.MESSAGE_BURST = 10000.0
    server.MESSAGE_REFILL_PER_SECOND = 10000.0
    server.JOIN_BURST = 10000.0
    server.JOIN_REFILL_PER_SECOND = 10000.0
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        db = app[server.DB_KEY]
        ws = FakeWS()
        task = await open_peer(app, ws)
        for room in ("1", "2", "3"):
            ws.push(frame({"type": "join", "room": room}))
            for index in range(30):
                ws.push(frame({"type": "message", "text": f"{room}-{index}"}))
        await asyncio.sleep(0.4)
        per_room = db.execute(
            "SELECT room, COUNT(*) FROM messages GROUP BY room ORDER BY room"
        ).fetchall()
        total = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        check("per-room cap holds", all(count <= 20 for _, count in per_room),
              str(per_room))
        check("total cap holds within one prune interval",
              total <= 50 + 5, str(total))

        server.MAX_STORED_ROOMS = 10
        for index in range(40):
            ws.push(frame({"type": "join", "room": str(100 + index)}))
        await asyncio.sleep(0.4)
        rooms = db.execute("SELECT COUNT(*) FROM rooms").fetchone()[0]
        orphaned = db.execute(
            "SELECT COUNT(*) FROM messages "
            "WHERE room NOT IN (SELECT room FROM rooms)"
        ).fetchone()[0]
        check("room table is bounded", rooms <= 10, str(rooms))
        check("evicted rooms leave no orphaned messages", orphaned == 0,
              str(orphaned))
        await shutdown([ws], [task])
        db.close()


async def test_room_ttl():
    reset_constants()
    server.ROOM_TTL_SECONDS = 60.0
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        db = app[server.DB_KEY]
        old = server.iso_at(time.time() - 3600.0)
        fresh = server.iso_at(time.time())
        db.execute("INSERT INTO rooms (room, created_at) VALUES ('old-empty', ?)", (old,))
        db.execute("INSERT INTO rooms (room, created_at) VALUES ('old-used', ?)", (old,))
        db.execute("INSERT INTO rooms (room, created_at) VALUES ('new-empty', ?)", (fresh,))
        db.execute(
            "INSERT INTO messages (room, name, text, created_at) "
            "VALUES ('old-used', 'n', 't', ?)",
            (old,),
        )
        db.commit()

        keeper = FakeWS()
        keeper.push(frame({"type": "join", "room": "900", "name": "Keeper"}))
        sockets = [keeper]
        tasks = [await open_peer(app, keeper)]
        await asyncio.sleep(0.05)

        trigger = FakeWS()
        trigger.push(frame({"type": "join", "room": "901", "name": "Trigger"}))
        sockets.append(trigger)
        tasks.append(await open_peer(app, trigger))
        await asyncio.sleep(0.05)

        rows = {row[0] for row in db.execute("SELECT room FROM rooms")}
        check("old empty room expires", "old-empty" not in rows, str(sorted(rows)))
        check("old room with messages survives", "old-used" in rows,
              str(sorted(rows)))
        check("recent empty room survives", "new-empty" in rows, str(sorted(rows)))

        db.execute("UPDATE rooms SET created_at = ? WHERE room = '900'", (old,))
        db.commit()
        third = FakeWS()
        third.push(frame({"type": "join", "room": "902", "name": "Third"}))
        sockets.append(third)
        tasks.append(await open_peer(app, third))
        await asyncio.sleep(0.05)
        rows = {row[0] for row in db.execute("SELECT room FROM rooms")}
        check("room with a live member is never expired", "900" in rows,
              str(sorted(rows)))

        await shutdown(sockets, tasks)
        db.close()


async def test_connection_cap():
    reset_constants()
    server.MAX_CONNECTIONS = 3
    server.MAX_CONNECTIONS_PER_ADDRESS = 2
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        limiter = app[server.CONNECTIONS_KEY]
        sockets = []
        tasks = []
        for _ in range(2):
            ws = FakeWS()
            sockets.append(ws)
            tasks.append(await open_peer(app, ws))
        await asyncio.sleep(0.03)
        check("two sockets from one address are accepted", limiter.total == 2,
              str(limiter.total))

        try:
            await server.chat(request_for(app))
            check("third socket from same address refused", False, "accepted")
        except HTTPError as error:
            check("third socket from same address refused", error.status == 503,
                  str(error.status))
        check("refused socket took no slot", limiter.total == 2,
              str(limiter.total))

        other = FakeWS()
        sockets.append(other)
        tasks.append(await open_peer(app, other, remote="10.0.0.9"))
        await asyncio.sleep(0.03)
        check("another address may use a free slot", limiter.total == 3,
              str(limiter.total))

        try:
            await server.chat(request_for(app, remote="10.0.0.10"))
            check("total connection cap is enforced", False, "accepted")
        except HTTPError as error:
            check("total connection cap is enforced", error.status == 503,
                  str(error.status))

        await shutdown(sockets, tasks)
        check("slots are released on disconnect", limiter.total == 0,
              str(limiter.total))
        check("per-address counts are cleared", limiter.by_address == {},
              str(limiter.by_address))
        app[server.DB_KEY].close()



async def test_protocol_hello():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        ws = FakeWS()
        task = await open_peer(app, ws)
        await asyncio.sleep(0.05)
        hello = sent_of(ws, "hello")
        check("server greets with a protocol hello",
              len(hello) == 1 and hello[0]["protocol"] == server.PROTOCOL_VERSION,
              str(hello))
        check("hello advertises the protocol features",
              bool(hello) and {"roomkey", "presence", "since"} <= set(hello[0]["features"]),
              str(hello))
        await shutdown([ws], [task])


async def test_room_key():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        created = await server.create_room(request_for(app, origin="http://127.0.0.1:3000"))
        body = created.payload
        check("POST /rooms hands back a key",
              isinstance(body.get("key"), str) and len(body["key"]) >= 8, str(body))
        room, key = body["room"], body["key"]

        no_key, wrong, owner = FakeWS(), FakeWS(), FakeWS()
        no_key.push(frame({"type": "join", "room": room, "name": "NoKey"}))
        wrong.push(frame({"type": "join", "room": room, "name": "Wrong", "key": "nope"}))
        owner.push(frame({"type": "join", "room": room, "name": "Owner", "key": key}))
        sockets = [no_key, wrong, owner]
        tasks = [await open_peer(app, ws) for ws in sockets]
        await asyncio.sleep(0.05)
        check("keyed room refuses a join without a key",
              any("key required" in m["message"].lower() for m in sent_of(no_key, "error")),
              str(sent_of(no_key, "error")))
        check("keyed room refuses the wrong key",
              any("wrong room key" in m["message"].lower() for m in sent_of(wrong, "error")),
              str(sent_of(wrong, "error")))
        check("keyed room admits the right key",
              len(sent_of(owner, "joined")) == 1 and not sent_of(owner, "error"),
              str(sent_of(owner, "error")))

        open_room = FakeWS()
        open_room.push(frame({"type": "join", "room": "4242", "name": "Open"}))
        sockets.append(open_room)
        tasks.append(await open_peer(app, open_room))
        await asyncio.sleep(0.05)
        check("rooms without a key stay open",
              len(sent_of(open_room, "joined")) == 1, str(sent_of(open_room, "error")))
        await shutdown(sockets, tasks)


async def test_presence():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        alice, bob = FakeWS(), FakeWS()
        alice.push(frame({"type": "join", "room": "1234", "name": "Alice"}))
        bob.push(frame({"type": "join", "room": "1234", "name": "Bob"}))
        tasks = [await open_peer(app, alice), await open_peer(app, bob)]
        await asyncio.sleep(0.05)
        check("joining tells the rest of the room",
              any("Bob joined" in n["text"] for n in sent_of(alice, "system")),
              str(sent_of(alice, "system")))

        bob.push(frame({"type": "who"}))
        await asyncio.sleep(0.05)
        roster = sent_of(bob, "roster")
        check("WHO lists everyone in the room",
              bool(roster) and sorted(roster[-1]["members"]) == ["Alice", "Bob"],
              str(roster))

        await bob.close()
        await asyncio.sleep(0.05)
        check("leaving tells the rest of the room",
              any("Bob left" in n["text"] for n in sent_of(alice, "system")),
              str(sent_of(alice, "system")))
        await shutdown([alice], [tasks[0]])


async def test_since():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        writer, reader = FakeWS(), FakeWS()
        writer.push(frame({"type": "join", "room": "55", "name": "Writer"}))
        reader.push(frame({"type": "join", "room": "55", "name": "Reader"}))
        tasks = [await open_peer(app, writer), await open_peer(app, reader)]
        await asyncio.sleep(0.05)
        for text in ("one", "two", "three"):
            writer.push(frame({"type": "message", "text": text}))
        await asyncio.sleep(0.05)
        delivered = sent_of(reader, "message")
        check("three messages arrive in order",
              [m["text"] for m in delivered] == ["one", "two", "three"], str(delivered))

        reader.push(frame({"type": "since", "id": delivered[0]["id"]}))
        await asyncio.sleep(0.05)
        backfills = [m for m in sent_of(reader, "history") if m.get("backfill")]
        check("SINCE replays only the messages that were missed",
              bool(backfills)
              and [m["text"] for m in backfills[-1]["messages"]] == ["two", "three"],
              str(backfills[-1] if backfills else None))

        reader.push(frame({"type": "since", "id": "nope"}))
        await asyncio.sleep(0.05)
        check("SINCE rejects a bad id",
              any("Invalid message id" in m["message"] for m in sent_of(reader, "error")),
              str(sent_of(reader, "error")))
        await shutdown([writer, reader], tasks)


async def test_health():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        ws = FakeWS()
        ws.push(frame({"type": "join", "room": "31337", "name": "Probe"}))
        task = await open_peer(app, ws)
        await asyncio.sleep(0.05)
        result = await server.health(request_for(app))
        body = result.payload
        check("health reports ok and the protocol",
              body["ok"] is True and body["protocol"] == server.PROTOCOL_VERSION,
              str(body))
        check("health counts live rooms and peers",
              body["activeRooms"] == 1 and body["peers"] == 1, str(body))
        check("health exposes drop and store counters",
              set(body) >= {"storedRooms", "storedMessages", "droppedPeers"}, str(body))
        await shutdown([ws], [task])


async def test_batched_commits():
    reset_constants()
    PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "db.sqlite"
        app = await start_app(db_path)
        ws = FakeWS()
        ws.push(frame({"type": "join", "room": "77", "name": "Writer"}))
        task = await open_peer(app, ws)
        await asyncio.sleep(0.05)
        for index in range(5):
            ws.push(frame({"type": "message", "text": "m%d" % index}))
        await asyncio.sleep(0.05)

        other = sqlite3.connect(db_path)
        before = other.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        other.close()
        server.flush_commits(app[server.DB_KEY])
        after_conn = sqlite3.connect(db_path)
        after = after_conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        after_conn.close()
        check("unflushed writes are batched, not one commit per message",
              before < 5, str(before))
        check("flushing makes every message durable", after == 5, str(after))
        await shutdown([ws], [task])


async def main():
    for test in (
        test_storage,
        test_migration,
        test_origin_policy,
        test_room_endpoint,
        test_public_server_directory,
        test_chat_flow,
        test_backpressure,
        test_rate_limit,
        test_caps,
        test_room_ttl,
        test_connection_cap,
        test_protocol_hello,
        test_room_key,
        test_presence,
        test_since,
        test_health,
        test_batched_commits,
    ):
        try:
            await test()
        except Exception as error:  # noqa: BLE001
            check(f"{test.__name__} raised", False,
                  f"{type(error).__name__}: {error}")
        finally:
            reset_constants()

    failed = [item for item in RESULTS if not item[1]]
    for name, ok, detail in RESULTS:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
        if not ok and detail:
            print(f"       -> {detail}")
    print(f"{len(RESULTS) - len(failed)}/{len(RESULTS)} checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
