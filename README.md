# gravity-pixel

The pixel-art PC interface is `index.html`. Chat rooms use unsigned 32-bit decimal numbers.

## Run the chat service

The service in [`chat-server/`](./chat-server) serves the page and WebSocket chat, and stores messages in SQLite.

```sh
cd chat-server
python -m pip install .
python server.py
```

For production, run Flask through Gunicorn with its threaded worker; active
WebSocket connections occupy worker threads:

```sh
gunicorn --bind 127.0.0.1:3000 --workers 1 --worker-class gthread --threads 300 server:app
```

Keep one worker process because active rooms and connection limits are held in
process memory.

### Configuration

`python server.py` listens on `0.0.0.0:3000`; the production Gunicorn example
binds to loopback behind a reverse proxy. Environment variables:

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
it or is explicitly listed in `CHAT_ALLOWED_ORIGINS`, so a rebound DNS name
cannot reach the service. Clients that send no `Origin` (curl, tests) are
accepted once the `Host` is allowed.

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
- `CLEAR YES` to clear the local transcript (`CLEAR` asks for confirmation)
- `SEARCH <text>` to find local transcript lines; `EXPORT [JSON]` downloads them
- `SETTINGS` to inspect current settings
- `STATUS` to inspect the room connection, `RECONNECT` to reconnect without
  leaving the room, `VERSION` to check the client and protocol versions
- `DIRECTORY <origin>` to select a public directory, then `SERVERS` to list its
  configured servers; `DIRECTORY RESET` returns to the selected chat server
- `COPY` to copy the visible transcript to the clipboard
- `THEME` to list the 20 colour schemes, `THEME <1-20>` to apply one; the
  choice is remembered in `localStorage`

The client generates and remembers a display name on first use; `NAME RANDOM`
chooses another, while `NAME <text>` sets one. Names are limited to 20
characters, control/format characters are removed client-side, and a room
rejects duplicate names without regard to case. Command history is retained
while the page is open (`Up`/`Down`), `Tab` completes commands, and commands
also accept a leading `/` (for example `/join 42`). On touch devices the
optional controls expose command entry, room actions, and a theme selector.
`HELP` lists topics such as `HELP CHAT`, `HELP IDENTITY`, and `HELP SCREEN`.

The client can also be hosted separately from the chat service. Use
`SERVER <HTTP(S) origin>` to set its address, then `JOIN <number> [key]`; the
address is remembered in `localStorage`. The chat service must allow the
client's web origin in `CHAT_ALLOWED_ORIGINS`. Browsers give pages opened as
`file://` an opaque `null` origin, which the service rejects by default; host
the HTML on an HTTP(S) origin instead of allowing `null` for a public service.

The GitHub Pages site uses the Render backend declared in [`render.yaml`](./render.yaml).
Create a Render Blueprint from this repository to bring the backend online; it
will then be selected automatically by the Pages client. The free Render
service may sleep when idle, and its filesystem is temporary, so stored chat
history can be lost when the service restarts.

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
{"type": "hello", "protocol": 1, "features": ["roomkey", "presence", "since", "rename"]}
```

Client frames:

| Frame | Effect |
| --- | --- |
| `{"type":"join","room":"42","name":"Ada","key":"…"}` | Join; the key is required only for keyed rooms. |
| `{"type":"message","text":"hi"}` | Broadcast to the room. |
| `{"type":"rename","name":"Ada"}` | Change the sender's room display name. |
| `{"type":"who"}` | Ask for the roster. |
| `{"type":"since","id":123}` | Ask for messages newer than `123`. |

Server frames: `hello`, `joined`, `renamed`, `history` (replay,
`backfill: true` for `since`), `message` (`id`, `name`, `text`, `createdAt`),
`system` (join/leave/rename notices), `roster` (`room`, `members`), `error`.

`POST /rooms` returns `{"room": "…", "key": "…"}`; only a SHA-256 of the key
is stored. Rooms created before keys existed have no hash and stay open.

## Health

`GET /healthz` returns `ok`, `protocol`, `uptimeSeconds`, `activeRooms`,
`peers`, `storedRooms`, `storedMessages`, `droppedPeers` and `pendingWrites`.
Point an uptime monitor at it.

## Tests

```sh
bash tests/run.sh          # Flask HTTP/WebSocket integration, canvas, reconnect, layout
bash tests/run.sh --soak   # adds a WebSocket fanout soak
python3 tests/live_check.py  # Flask-Sock WebSocket integration checks
```

`tests/run.sh` needs the dependencies declared in `chat-server/pyproject.toml` and `node`.
It starts a real threaded Flask server for HTTP/WebSocket checks, then extracts
the inline script from `index.html` and drives it in a canvas stub.
