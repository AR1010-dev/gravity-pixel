# Deploying NBJAT-286

The service is a Flask app with Flask-Sock WebSockets. It serves the canvas
client at `/`, the room endpoint at `POST /rooms`, the chat socket at `/chat`
and a probe at `/healthz`. State lives in one SQLite file.

## 1. Requirements

- Python 3.10 or newer (the code uses `X | None` annotations).
- Flask, Flask-Sock and Gunicorn from `chat-server/pyproject.toml`.
- A reverse proxy that terminates TLS and forwards WebSocket upgrades.

```sh
cd chat-server
python3 -m venv .venv
.venv/bin/pip install .
```

## Render with GitHub Pages

The GitHub Pages client connects to
`https://gravity-pixel-ar1010-dev-chat.onrender.com`. Create a new Blueprint
instance in Render from this repository; [`render.yaml`](./render.yaml)
configures the Flask-Sock backend, health check, and required host/origin
allow-lists. The Pages origin is `https://ar1010-dev.github.io` (the repository
path is not part of an origin).

The Render free plan uses temporary storage and may sleep when idle. Messages
are stored in SQLite, so history may be lost after a restart. For persistent
history, attach a persistent disk and change `CHAT_DATA_DIR` to its mount path.
If Render assigns a different service hostname, update the hostname in
`render.yaml` and the default in `index.html`, then redeploy both services.

## 2. Configuration

Everything is environment variables read at startup:

| Variable | Default | Notes |
| --- | --- | --- |
| `PORT` | `3000` | Listen port for `python server.py`; Gunicorn's bind address is set in its command. |
| `CHAT_HOST` | `0.0.0.0` | Bind address when running `python server.py`; the production example binds Gunicorn to loopback. |
| `CHAT_ALLOWED_HOSTS` | loopback hosts | Comma-separated additional `Host` values. Add the public hostname when deploying behind a proxy. |
| `CHAT_ALLOWED_ORIGINS` | empty | Comma-separated origins for `Origin`/`Sec-Fetch-Site` checks. Set this to the public origin. |
| `CHAT_DATA_DIR` | `chat-server/data` | Directory for `chat.sqlite`; created `0700`, database `0600`. |
| `CHAT_PUBLIC_SERVERS` | empty | JSON array of curated `{ "name", "url" }` entries served from `/servers` (maximum 100). |

To host a public server directory, set `CHAT_PUBLIC_SERVERS` on the directory
host, for example:

```sh
CHAT_PUBLIC_SERVERS='[{"name":"Main","url":"https://chat.example.com"}]' python server.py
```

The `/servers` endpoint is read-only, cached for 60 seconds, and allows
cross-origin reads because its contents are public. The operator maintains the
list; listed hosts are not probed or auto-registered. In the client, use
`DIRECTORY https://directory.example.com` followed by `SERVERS`.

Set `CHAT_ALLOWED_HOSTS` to the backend host and `CHAT_ALLOWED_ORIGINS` to the
frontend origin in production. Cross-site requests are accepted only from an
explicitly configured origin; the room-creation endpoint also returns the
matching CORS header.

## 3. Reverse proxy

The socket needs upgrade headers and a long read timeout (the server sends a
heartbeat every 30 s, but idle proxies still cut connections).

### Caddy

```caddyfile
chat.example.com {
    encode gzip
    reverse_proxy 127.0.0.1:3000
}
```

Caddy handles WebSocket upgrades and certificates automatically.

### nginx

```nginx
server {
    listen 443 ssl http2;
    server_name chat.example.com;

    ssl_certificate     /etc/letsencrypt/live/chat.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/chat.example.com/privkey.pem;

    location / {
        proxy_pass http://127.0.0.1:3000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 120s;
        proxy_send_timeout 120s;
        proxy_buffering off;
    }
}
```

Do not enable `proxy_buffering` for `/chat`: buffered frames turn the socket
into a batch channel and break the backpressure timeouts.

## 4. systemd unit

```ini
[Unit]
Description=NBJAT-286 chat
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=chat
WorkingDirectory=/srv/nbjat/chat-server
Environment=PORT=3000
Environment=CHAT_ALLOWED_HOSTS=chat.example.com
Environment=CHAT_ALLOWED_ORIGINS=https://chat.example.com
Environment=CHAT_DATA_DIR=/var/lib/nbjat
ExecStart=/srv/nbjat/chat-server/.venv/bin/gunicorn --bind 127.0.0.1:3000 --workers 1 --worker-class gthread --threads 300 server:app
Restart=on-failure
RestartSec=2
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/nbjat
# The socket and the room store are the only writable paths.
StateDirectory=nbjat

[Install]
WantedBy=multi-user.target
```

Use one Gunicorn worker: room membership and connection limits are held in
process memory. The threaded worker dedicates one thread to each active
WebSocket, so provision enough threads for the configured connection cap and
ordinary HTTP requests.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now nbjat
```

## 5. Health and operations

```sh
curl -fsS https://chat.example.com/healthz
```

```json
{
  "ok": true,
  "protocol": 1,
  "uptimeSeconds": 812.4,
  "activeRooms": 3,
  "peers": 5,
  "storedRooms": 41,
  "storedMessages": 9134,
  "droppedPeers": 0,
  "pendingWrites": 0
}
```

- `activeRooms` and `peers` are in-memory; they reset on restart.
- `droppedPeers` counts sockets closed for falling behind; a steady climb means
  clients cannot keep up with fanout.
- `pendingWrites` is the number of uncommitted rows. Writes commit in batches
  (32 rows or every 0.25 s), and the queue is flushed on shutdown, so a
  non-zero value right after a burst is normal.

Point your uptime check at `/healthz`; it answers `200` as long as the process
can read the database.

## 6. Backups

```sh
sqlite3 /var/lib/nbjat/chat.sqlite ".backup /var/backups/nbjat-$(date +%F).sqlite"
```

`.backup` is safe while the server is running; copying the file directly is
not. Rooms expire after 30 days of inactivity and messages are pruned to
20 000 total, so the database stays small.

## 7. Upgrading

1. Stop the unit (`systemctl stop nbjat`); the shutdown hook commits any
   pending rows.
2. Replace the files, run `pip install .`.
3. Start the unit and check `/healthz` reports the expected `protocol`.

The server migrates older databases in place on startup (`rooms.key_hash` is
added if missing), so no manual SQL is needed.
