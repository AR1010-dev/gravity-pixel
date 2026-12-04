"""Exercise sustained WebSocket fanout against the threaded Flask server."""

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "chat-server"))

from test_server import RunningServer  # noqa: E402
import server  # noqa: E402

WRITERS = 4
PER_WRITER = int(sys.argv[1]) if len(sys.argv) > 1 else 250


def main() -> int:
    server.MESSAGE_BURST = float(WRITERS * PER_WRITER + 1)
    server.MESSAGE_REFILL_PER_SECOND = float(WRITERS * PER_WRITER + 1)
    server.SEND_QUEUE_SIZE = WRITERS * PER_WRITER + 16
    running = RunningServer()
    try:
        peers = [running.connect() for _ in range(WRITERS + 1)]
        for peer_index, peer in enumerate(peers):
            if json.loads(peer.receive(timeout=2))["type"] != "hello":
                raise RuntimeError("Server did not send its hello frame")
            peer.send(
                json.dumps(
                    {
                        "type": "join",
                        "room": "9001",
                        "name": f"SOAK-{peer_index}",
                    }
                )
            )
            if json.loads(peer.receive(timeout=2))["type"] != "joined":
                raise RuntimeError("Server did not join the soak room")
            if json.loads(peer.receive(timeout=2))["type"] != "history":
                raise RuntimeError("Server did not send room history")

        # Remove join notices queued for peers already in the room.
        for peer in peers[:-1]:
            if peer.receive(timeout=2) is None:
                raise RuntimeError("Expected a room-join notice")

        reader = peers[-1]
        start = time.monotonic()
        for writer_index, peer in enumerate(peers[:WRITERS]):
            for message_index in range(PER_WRITER):
                peer.send(
                    json.dumps(
                        {
                            "type": "message",
                            "text": f"{writer_index}:{message_index}",
                        }
                    )
                )

        received = 0
        expected = WRITERS * PER_WRITER
        while received < expected:
            message = reader.receive(timeout=10)
            if message is None:
                break
            payload = json.loads(message)
            if payload.get("type") == "message":
                received += 1
        elapsed = time.monotonic() - start
        print(
            f"fanout: {received}/{expected} messages in {elapsed:.2f}s "
            f"({received / max(elapsed, 0.001):.0f} messages/s)"
        )
        return 0 if received == expected else 1
    finally:
        running.close()


if __name__ == "__main__":
    raise SystemExit(main())
