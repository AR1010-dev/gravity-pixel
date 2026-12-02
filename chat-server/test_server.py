import asyncio
import tempfile
import unittest
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

import server


class ChatServerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "chat.sqlite"
        self.app = server.create_app(database_path=self.database_path)
        self.client = TestClient(TestServer(self.app))
        await self.client.start_server()

    async def asyncTearDown(self) -> None:
        await self.client.close()
        self.temp_dir.cleanup()

    async def connect_and_join(self, room: str, name: str):
        socket = await self.client.ws_connect("/chat")
        await socket.send_json({"type": "join", "room": room, "name": name})
        self.assertEqual(await socket.receive_json(), {"type": "joined", "room": str(int(room))})
        history = await socket.receive_json()
        self.assertEqual(history["type"], "history")
        return socket

    async def test_matching_numbers_exchange_messages_and_other_rooms_are_isolated(self):
        alice = await self.connect_and_join("00042", "Alice")
        bob = await self.connect_and_join("42", "Bob")
        eve = await self.connect_and_join("43", "Eve")

        await alice.send_json({"type": "message", "text": "hello"})
        alice_message = await alice.receive_json()
        bob_message = await bob.receive_json()
        self.assertEqual(alice_message["type"], "message")
        self.assertEqual(alice_message["name"], "Alice")
        self.assertEqual(alice_message["text"], "hello")
        self.assertEqual(bob_message, alice_message)

        with self.assertRaises(asyncio.TimeoutError):
            await asyncio.wait_for(eve.receive(), timeout=0.05)

        await alice.close()
        await bob.close()
        await eve.close()

    async def test_room_bounds_are_checked_and_messages_persist(self):
        socket = await self.client.ws_connect("/chat")
        await socket.send_json(
            {"type": "join", "room": "4294967296", "name": "Tester"}
        )
        response = await socket.receive_json()
        self.assertEqual(response["type"], "error")

        await socket.send_json({"type": "join", "room": "7", "name": "Tester"})
        await socket.receive_json()
        await socket.receive_json()
        await socket.send_json({"type": "message", "text": "saved"})
        await socket.receive_json()
        await socket.close()

        rejoined = await self.client.ws_connect("/chat")
        await rejoined.send_json({"type": "join", "room": "7", "name": "Reader"})
        await rejoined.receive_json()
        history = await rejoined.receive_json()
        self.assertEqual(history["type"], "history")
        self.assertEqual(history["messages"][0]["text"], "saved")
        await rejoined.close()

    async def test_create_room_allocates_distinct_valid_32_bit_numbers(self):
        first_response = await self.client.post("/rooms")
        second_response = await self.client.post("/rooms")
        self.assertEqual(first_response.status, 201)
        self.assertEqual(second_response.status, 201)
        first_room = (await first_response.json())["room"]
        second_room = (await second_response.json())["room"]
        self.assertNotEqual(first_room, second_room)
        self.assertGreaterEqual(int(first_room), 0)
        self.assertLessEqual(int(first_room), 0xFFFFFFFF)
        self.assertGreaterEqual(int(second_room), 0)
        self.assertLessEqual(int(second_room), 0xFFFFFFFF)


if __name__ == "__main__":
    unittest.main()
