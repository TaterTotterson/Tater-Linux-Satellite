"""Exercise the real capture, async handoff and background writer together."""

import asyncio
import struct
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from test_tater_native import _FakeSatellite

from linux_voice_assistant.tater_native import TaterNativeClient
from linux_voice_assistant.wake_audio_stream import HEADER, Recording, Stream


class StreamTests(unittest.TestCase):
    def test_each_sample_sent_once_with_interior_stt_first(self):
        pcm = b"".join(struct.pack("<H", i) for i in range(48640))
        recording = Recording(pcm, 8000, 32000)
        job = Stream(recording, 5, 7, {})
        self.assertIs(job.recording.pcm, pcm)
        restored = bytearray(len(pcm))
        offsets = []
        kinds = []
        while not job.done:
            frame = job.frame(True)
            if frame is None:
                continue
            magic, version, kind, flags, ident, rate, samples, window, offset, size = HEADER.unpack_from(frame)
            self.assertEqual((magic, version, ident, rate, samples, window), (b"TWA3", 3, 5, 16000, 48640, 32000))
            kinds.append(kind)
            if kind == 2:
                body = frame[32:]
                restored[offset * 2 : offset * 2 + len(body)] = body
                offsets.extend(range(offset, offset + len(body) // 2))
        self.assertEqual(bytes(restored), pcm)
        self.assertEqual(offsets[:32000], list(range(8000, 40000)))
        self.assertEqual(len(offsets), len(set(offsets)))
        self.assertEqual(kinds[-1], 3)

    def test_training_waits_and_expiry_cancels(self):
        now = [10.0]
        job = Stream(Recording(b"\x01\x02" * 48000, 32000, 16000), 1, 7, {}, clock=lambda: now[0])
        while job.urgent:
            self.assertIsNotNone(job.frame(False))
        self.assertIsNone(job.frame(False))
        now[0] = 71
        self.assertEqual(HEADER.unpack_from(job.frame(False))[2], 4)
        self.assertTrue(job.done)


class CaptureTests(unittest.IsolatedAsyncioTestCase):
    def client(self, mode="enforce"):
        satellite = _FakeSatellite()
        satellite.state.native_settings = {"wake_verifier_mode": mode, "wake_verifier_window_ms": 1000, "wake_verifier_timeout_ms": 1500, "capture_wake_audio": True, "capture_close_misses": True}
        client = TaterNativeClient(satellite, url="http://test")
        client._connected = True
        client._loop = asyncio.get_running_loop()
        client._wake_stream_version = 3
        self.addAsyncCleanup(client.close)
        return satellite, client

    async def test_async_handoff_uses_frozen_recording_for_stt_and_training(self):
        sat, c = self.client()
        wake = SimpleNamespace(wake_word="Hey Tater")
        sat.handle_audio(b"\x01\x02" * 48000)
        sat.wakeup(wake)
        sat.handle_audio(b"\x03\x04" * 16000)  # callback has not run yet
        await asyncio.sleep(0)
        self.assertEqual(len(c._wake_streams), 1)
        recording = c._wake_streams[0].recording
        self.assertEqual(recording.pcm, b"\x01\x02" * 48000)
        self.assertEqual(recording.verification(), b"\x01\x02" * 16000)
        self.assertTrue(c._outgoing.empty())  # no duplicate TWV1
        c._mark_disconnected(None)
        self.assertFalse(c._wake_streams)
        self.assertEqual(c._wake_stream_version, 0)

    async def test_original_detection_timestamp_survives_agreement(self):
        sat, c = self.client()
        with patch("linux_voice_assistant.tater_native.time.monotonic", return_value=100):
            sat.handle_audio(b"\x01\x02" * 48000)
        with patch("linux_voice_assistant.tater_native.time.monotonic", return_value=101):
            sat.handle_audio(b"\x03\x04" * 16000)
        c.features.wake_detected_at = 100
        sat.wakeup(SimpleNamespace(wake_word="Hey Tater"))
        await asyncio.sleep(0)
        self.assertEqual(c._wake_streams[0].recording.verification(), b"\x01\x02" * 16000)

    async def test_near_miss_retains_event_audio_and_wake_cancels_candidate(self):
        sat, c = self.client("off")
        sat.handle_audio(b"\x01\x02" * 48000)
        c.close_miss("hey tater", 0.6)
        await asyncio.sleep(0)
        sat.handle_audio(b"\x03\x04" * 48000)
        c._flush_close_miss()
        self.assertEqual(c._wake_streams[0].flags, 8)
        self.assertEqual(c._wake_streams[0].recording.pcm, b"\x01\x02" * 48000)
        c._wake_streams.clear()
        c._last_close_miss = 0
        c.close_miss("hey tater", 0.6)
        await asyncio.sleep(0)
        sat.wakeup(SimpleNamespace(wake_word="Hey Tater"))
        await asyncio.sleep(0)
        self.assertIsNone(c._close_miss)
        self.assertEqual(len(c._wake_streams), 1)
        self.assertEqual(c._wake_streams[0].flags, 4)

    async def test_full_queue_uses_legacy_verification_without_duplicate_training(self):
        sat, c = self.client()
        recording = Recording(b"\x01\x02" * 48000, 32000, 16000)
        self.assertTrue(c._queue_recording(recording, 9, 4, "one"))
        self.assertTrue(c._queue_recording(recording, 10, 4, "two"))
        sat.handle_audio(recording.pcm)
        sat.wakeup("hey tater")
        await asyncio.sleep(0)
        self.assertEqual(c._outgoing.get_nowait()[:4], b"TWV1")
        self.assertEqual(len(c._wake_streams), 2)

    async def test_metadata_failure_preserves_legacy_verification(self):
        sat, c = self.client()
        c.device_name = "界" * 128
        sat.handle_audio(b"\x01\x02" * 48000)
        with self.assertLogs("linux_voice_assistant.tater_native", level="WARNING"):
            sat.wakeup(SimpleNamespace(wake_word="界" * 128))
            await asyncio.sleep(0)
        self.assertEqual(c._outgoing.get_nowait()[:4], b"TWV1")
        self.assertFalse(c._wake_streams)
        self.assertGreater(c._wake_verifier_pending_id, 0)

    async def test_delayed_callback_cannot_send_audio_after_reconnect(self):
        sat, c = self.client()
        sat.handle_audio(b"\x01\x02" * 48000)
        recording = c._wake_recording(1000)
        c._mark_disconnected(None)
        c._connected = True
        c._wake_stream_version = 3
        c._queue_wake_verification("old wake", "enforce", recording)
        self.assertFalse(c._wake_streams)
        self.assertTrue(c._outgoing.empty())
        self.assertFalse(c._wake_verifier_gate.is_set())

    async def test_writer_prioritizes_live_audio_and_pauses_training_for_sendspin(self):
        sat, c = self.client("off")
        recording = Recording(b"\x01\x02" * 48000, 32000, 16000)
        c._queue_recording(recording, 5, 4, "hey tater")
        c._wake_idle_since = time.monotonic() - 3
        c.sendspin.status = lambda: {"playing": True}
        c._queue_frame(b"live pcm")
        sent = []

        class Socket:
            async def send(self, frame):
                sent.append(frame)

        task = asyncio.create_task(c._writer(Socket()))
        try:
            await asyncio.sleep(0.05)
            self.assertEqual(sent, [b"live pcm"])
            c.sendspin.status = lambda: {"playing": False}
            c._wake_idle_since = time.monotonic() - 3
            await asyncio.sleep(0.05)
            self.assertEqual(sent[1][:4], b"TWA3")
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
