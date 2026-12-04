# gravity-pixel

The pixel-art PC interface is `index.html`. Chat rooms use unsigned 32-bit decimal numbers.

## Run the chat service

The service in [`chat-server/`](./chat-server) serves the page and WebSocket chat, and stores messages in SQLite.

```sh
cd chat-server
python -m pip install -r requirements.txt
python server.py
```

### Configuration

The service binds `127.0.0.1:3000` by default. Environment variables:

- `CHAT_HOST` — interface to bind; set `0.0.0.0` to expose it on the network
- `PORT` — TCP port, default `3000`
- `CHAT_ALLOWED_HOSTS` — comma-separated extra host names accepted in the
  `Host` header. `localhost`, `127.0.0.1` and `::1` are always accepted; add
  your public name here (for example `chat.example.com`) before exposing the
  service beyond loopback.
- `CHAT_ALLOWED_ORIGINS` — comma-separated extra origins allowed to open the
  WebSocket, for use behind a reverse proxy (same-origin is always allowed)
- `CHAT_DATA_DIR` — directory holding `chat.sqlite`, default `chat-server/data`
- `CHAT_PUBLIC_SERVERS` — optional JSON array of public server entries for the
  `/servers` directory endpoint; each entry has a `name` and HTTP(S) `url`

For example, configure the directory host with:

```sh
export CHAT_PUBLIC_SERVERS='[{"name":"Main","url":"https://chat.example.com"}]'
```

`/servers` is a public, read-only endpoint and is cached for 60 seconds. Keep
the list curated by the directory operator; the service does not probe or
automatically register listed servers.

See [`DEPLOY.md`](./DEPLOY.md) for a TLS reverse proxy, a systemd unit and
backup instructions.

Browsers are accepted only when the `Host` is allowed and the `Origin` matches
it, so a rebound DNS name cannot reach the service. Clients that send no
`Origin` (curl, tests) are accepted once the `Host` is allowed.

Storage is bounded: the newest 500 messages per room, at most 20000 messages
and 1000 rooms overall. Rooms with no messages expire after a day, and when the
room cap is reached the oldest empty rooms are dropped first. Writes commit in
batches (32 rows or every 0.25 s) instead of once per message, and the queue is
flushed on shutdown. Up to 256 sockets
are accepted at once, 16 of them from a single address. A connection may send 3
messages a second (burst 10), join 0.5 times a second (burst 5); `POST /rooms`
allows 1 room a minute per address (burst 5).

Open `http://localhost:3000` and use:

- `CREATE` to make and join a room; the server answers with a room number and
  a room key
- `JOIN <number>` to enter an open room, `JOIN <number> <key>` for a keyed one
- `SAY <message>` to send a message
- `LEAVE` to disconnect
- `NAME <text>` to set the display name
- `WHO` to list everyone in the room
- `CLEAR` to clear the local transcript, `SETTINGS` to inspect current settings
- `STATUS` to inspect the room connection, `RECONNECT` to reconnect without
  leaving the room, `VERSION` to check the client and protocol versions
- `DIRECTORY <origin>` to select a public directory, then `SERVERS` to list its
  configured servers; `DIRECTORY RESET` returns to the selected chat server
- `COPY` to copy the visible transcript to the clipboard
- `THEME` to list the 20 colour schemes, `THEME <1-20>` to apply one; the
  choice is remembered in `localStorage`

The client can also be hosted separately from the chat service. Use
`SERVER <HTTP(S) origin>` to set its address, then `JOIN <number> [key]`; the
address is remembered in `localStorage`. The chat service must allow the
client's web origin in `CHAT_ALLOWED_ORIGINS`. Browsers give pages opened as
`file://` an opaque `null` origin, which the service rejects by default; host
the HTML on an HTTP(S) origin instead of allowing `null` for a public service.

Messages show `[HH:MM] NAME: TEXT`. `PageUp` and `PageDown` scroll the history;
typing returns to the bottom. The transcript is mirrored into an off-screen
`role="log"` region (and into a hidden input that mobile keyboards can type
into), so screen readers and clipboard users see the same text as the canvas.

If the socket drops, the client retries with backoff (0.5s doubling to 15s),
rejoins the same room, asks for everything since the last message it rendered
(`since`), and skips messages it has already displayed.

## Protocol

The socket at `/chat` speaks JSON text frames. The server opens every
connection with a handshake:

```json
{"type": "hello", "protocol": 1, "features": ["roomkey", "presence", "since"]}
```

Client frames:

| Frame | Effect |
| --- | --- |
| `{"type":"join","room":"42","name":"Ada","key":"…"}` | Join; the key is required only for keyed rooms. |
| `{"type":"message","text":"hi"}` | Broadcast to the room. |
| `{"type":"who"}` | Ask for the roster. |
| `{"type":"since","id":123}` | Ask for messages newer than `123`. |

Server frames: `hello`, `joined`, `history` (replay, `backfill: true` for
`since`), `message` (`id`, `name`, `text`, `createdAt`), `system` (join/leave
notices), `roster` (`room`, `members`), `error`.

`POST /rooms` returns `{"room": "…", "key": "…"}`; only a SHA-256 of the key
is stored. Rooms created before keys existed have no hash and stay open.

## Health

`GET /healthz` returns `ok`, `protocol`, `uptimeSeconds`, `activeRooms`,
`peers`, `storedRooms`, `storedMessages`, `droppedPeers` and `pendingWrites`.
Point an uptime monitor at it.

## Tests

```sh
bash tests/run.sh          # server protocol, canvas, reconnect, layout
bash tests/run.sh --soak   # adds the fanout throughput and commit-batching soak
python3 tests/live_check.py  # real aiohttp server + real WebSockets
```

`tests/run.sh` needs only `python3` and `node`; it runs the server against a
fake aiohttp layer, extracts the inline script from `index.html` and drives it
in a canvas stub. `tests/live_check.py` needs `aiohttp` installed and is the
only check that opens a real socket.
