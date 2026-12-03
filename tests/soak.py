"""Soak: sustained fanout throughput plus proof that writes are batched.

Run with: python3 tests/soak.py [messages-per-writer]
Exits non-zero if a message is lost or throughput falls below the floor.
"""

import asyncio
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import server_checks as harness  # noqa: E402
from server_checks import (  # noqa: E402
    FakeWS,
    RESULTS,
    check,
    frame,
    open_peer,
    reset_constants,
    sent_of,
    shutdown,
    start_app,
)

server = harness.server

WRITERS = 4
PER_WRITER = int(sys.argv[1]) if len(sys.argv) > 1 else 250


async def commit_batching():
    reset_constants()
    server.COMMIT_INTERVAL_SECONDS = 3600.0
    server.COMMIT_BATCH_SIZE = 100000
    server.MESSAGE_BURST = 100000
    server.MESSAGE_REFILL_PER_SECOND = 100000
    harness.PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "db.sqlite"
        app = await start_app(db_path)
        ws = FakeWS()
        ws.push(frame({"type": "join", "room": "4321", "name": "Soak"}))
        task = await open_peer(app, ws)
        await asyncio.sleep(0.05)
        # Restart the commit clock so even the first message batches.
        server._last_commit_at = time.monotonic()
        for index in range(200):
            ws.push(frame({"type": "message", "text": "m%d" % index}))
        await asyncio.sleep(0.2)

        outside = sqlite3.connect(db_path)
        pending = outside.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        outside.close()
        server.flush_commits(app[server.DB_KEY])
        after = sqlite3.connect(db_path)
        durable = after.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        after.close()

        check("200 messages wait in a single open transaction", pending == 0, str(pending))
        check("one flush persists all 200 messages", durable == 200, str(durable))
        await shutdown([ws], [task])


async def throughput():
    reset_constants()
    # The soak measures fanout and storage, so the flood limiter is widened
    # rather than dropping most of the burst.
    server.MESSAGE_BURST = 100000
    server.MESSAGE_REFILL_PER_SECOND = 100000
    harness.PENDING_SOCKETS.clear()
    with tempfile.TemporaryDirectory() as tmp:
        app = await start_app(Path(tmp) / "db.sqlite")
        reader = FakeWS()
        reader.push(frame({"type": "join", "room": "9001", "name": "Reader"}))
        tasks = [await open_peer(app, reader)]
        sockets = [reader]
        writers = []
        for index in range(WRITERS):
            ws = FakeWS()
            ws.push(frame({"type": "join", "room": "9001", "name": "W%d" % index}))
            writers.append(ws)
            sockets.append(ws)
            tasks.append(await open_peer(app, ws))
        await asyncio.sleep(0.1)

        total = WRITERS * PER_WRITER
        started = time.perf_counter()
        for index in range(PER_WRITER):
            for ws in writers:
                ws.push(frame({"type": "message", "text": "load %d" % index}))
        deadline = started + 120.0
        delivered = 0
        while time.perf_counter() < deadline:
            delivered = len(sent_of(reader, "message"))
            if delivered >= total:
                break
            await asyncio.sleep(0.02)
        elapsed = max(time.perf_counter() - started, 1e-6)
        rate = delivered / elapsed

        check("reader receives every soaked message", delivered == total,
              "%d/%d" % (delivered, total))
        print("    %d messages across %d writers in %.2fs (%.0f msg/s)"
              % (delivered, WRITERS, elapsed, rate))
        check("soak sustains at least 200 messages/second", rate >= 200,
              "%.0f msg/s" % rate)
        await shutdown(sockets, tasks)


async def main():
    await commit_batching()
    await throughput()
    failed = [item for item in RESULTS if not item[1]]
    for name, ok, detail in RESULTS:
        print(("ok   " if ok else "FAIL ") + name + ("" if ok else " -> " + detail))
    print("%d/%d soak checks passed" % (len(RESULTS) - len(failed), len(RESULTS)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
