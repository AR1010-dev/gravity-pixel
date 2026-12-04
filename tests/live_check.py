"""Run the Flask-Sock live HTTP and WebSocket integration tests."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "chat-server"))

import test_server  # noqa: E402


if __name__ == "__main__":
    unittest.main(module=test_server, verbosity=2)
