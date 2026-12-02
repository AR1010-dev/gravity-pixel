# gravity-pixel

The terminal UI is `index.html`. Chat rooms use unsigned 32-bit decimal numbers.

## Run the chat service

The service in [`chat-server/`](./chat-server) serves the page and WebSocket chat, and stores messages in SQLite.

```sh
cd chat-server
python -m pip install -r requirements.txt
python server.py
```

Open `http://localhost:3000` and use:

- `CREATE` to make and join a room
- `JOIN <number>` to enter a room
- `SAY <message>` to send a message
- `LEAVE` to disconnect
- `NAME <text>` to set the display name
