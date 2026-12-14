"""
Framing tests: partial reads, glued messages, partial writes, bad frames, timeouts.
Run: python -m unittest tests.test_protocol -v
"""

import asyncio
import socket
import struct
import threading
import time
import unittest

from helpers import ROOT  # noqa: F401  (adds project root to sys.path)
import protocol as P


class FramingTests(unittest.TestCase):
    def setUp(self):
        self.a, self.b = socket.socketpair()

    def tearDown(self):
        self.a.close()
        self.b.close()

    def test_round_trip(self):
        msg = {"type": "SAVE", "seq": 7, "question_id": "Q3", "answer": "héllo ✓"}
        frame = P.encode_message(msg)
        self.assertEqual(struct.unpack("!I", frame[:4])[0], len(frame) - 4)
        self.assertEqual(P.decode_body(frame[4:]), msg)

    def test_partial_reads_one_byte_at_a_time(self):
        """The receiver must rebuild the message even if TCP delivers it byte by byte."""
        msg = {"type": "HEARTBEAT", "token": "abc" * 50}
        frame = P.encode_message(msg)

        def dribble():
            for i in range(len(frame)):
                self.a.send(frame[i:i + 1])
                time.sleep(0.001)
        threading.Thread(target=dribble).start()
        self.assertEqual(P.read_message(self.b, idle_timeout=5, read_timeout=10), msg)

    def test_two_messages_glued_together(self):
        """Two frames in ONE send() must still be read as two separate messages."""
        m1, m2 = {"type": "SAVE", "seq": 1}, {"type": "SAVE", "seq": 2}
        self.a.sendall(P.encode_message(m1) + P.encode_message(m2))
        self.assertEqual(P.read_message(self.b, 5, 5), m1)
        self.assertEqual(P.read_message(self.b, 5, 5), m2)

    def test_partial_writes_large_message(self):
        """A 2 MB message is bigger than the socket buffer, so send() returns partial counts."""
        self.a.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 8192)
        msg = {"type": "PAPER", "padding": "x" * 2_000_000}
        received = {}

        def reader():
            time.sleep(0.2)          # start late so the sender's buffer is full
            received["msg"] = P.read_message(self.b, 10, 10)
        t = threading.Thread(target=reader)
        t.start()
        P.write_message(self.a, msg, write_timeout=10)
        t.join()
        self.assertEqual(received["msg"], msg)

    def test_oversized_length_rejected(self):
        self.a.sendall(struct.pack("!I", P.MAX_MESSAGE_SIZE + 1))
        with self.assertRaises(P.FrameTooLarge):
            P.read_message(self.b, 5, 5)

    def test_encode_oversized_message_rejected(self):
        """encode_message() must also reject payloads larger than MAX_MESSAGE_SIZE."""
        msg = {"type": "PAPER", "padding": "x" * (P.MAX_MESSAGE_SIZE + 1)}
        with self.assertRaises(P.FrameTooLarge):
            P.encode_message(msg)

    def test_invalid_json_rejected(self):
        body = b"{not json"
        self.a.sendall(struct.pack("!I", len(body)) + body)
        with self.assertRaises(P.ProtocolError):
            P.read_message(self.b, 5, 5)

    def test_missing_type_rejected(self):
        body = b'{"seq": 1}'
        self.a.sendall(struct.pack("!I", len(body)) + body)
        with self.assertRaises(P.ProtocolError):
            P.read_message(self.b, 5, 5)

    def test_peer_close_detected(self):
        self.a.close()
        with self.assertRaises(P.ConnectionClosed):
            P.read_message(self.b, 5, 5)

    def test_read_timeout_for_slow_sender(self):
        """Slowloris: only half of the header arrives -> ReadTimeout."""
        self.a.sendall(b"\x00\x00")
        with self.assertRaises(P.ReadTimeout):
            P.read_message(self.b, idle_timeout=5, read_timeout=0.3)

    def test_idle_timeout(self):
        with self.assertRaises(P.IdleTimeout):
            P.read_message(self.b, idle_timeout=0.2, read_timeout=5)


class AsyncFramingTests(unittest.TestCase):
    def test_async_partial_reads(self):
        async def run():
            reader = asyncio.StreamReader()
            msg = {"type": "LOGIN", "student_id": "S0001", "password": "pw0001"}
            frame = P.encode_message(msg) + P.encode_message({"type": "HEARTBEAT"})

            async def feed():
                for i in range(len(frame)):
                    reader.feed_data(frame[i:i + 1])
                    await asyncio.sleep(0)
            asyncio.ensure_future(feed())
            first = await P.read_message_async(reader, 5, 5)
            second = await P.read_message_async(reader, 5, 5)
            return first, second, msg
        first, second, msg = asyncio.run(run())
        self.assertEqual(first, msg)
        self.assertEqual(second, {"type": "HEARTBEAT"})

    def test_async_read_timeout(self):
        async def run():
            reader = asyncio.StreamReader()
            reader.feed_data(b"\x00")
            await P.read_message_async(reader, idle_timeout=5, read_timeout=0.2)
        with self.assertRaises(P.ReadTimeout):
            asyncio.run(run())

    def test_async_eof_mid_message(self):
        async def run():
            reader = asyncio.StreamReader()
            reader.feed_data(b"\x00\x00\x00\x10{\"ty")
            reader.feed_eof()
            await P.read_message_async(reader, 5, 5)
        with self.assertRaises(P.ConnectionClosed):
            asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
