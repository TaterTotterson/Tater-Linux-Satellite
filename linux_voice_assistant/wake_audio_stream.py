"""One immutable recording, with STT first and optional idle-only trainer chunks.

TWA3 shares TWA2's 32-byte header. Explicit ranges live in BEGIN metadata;
only controllers negotiating version 3 may receive it. Jobs never survive a
connection, and optional collection never resolves an STT verification request.
"""

from __future__ import annotations

import json
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

HEADER = struct.Struct("<4sBBHIIIIII")
VERIFY, ENFORCE, CAPTURE_WAKE, CAPTURE_CLOSE = 2, 1, 4, 8


@dataclass(frozen=True)
class Recording:
    pcm: bytes
    verification_offset: int
    verification_samples: int
    connection_generation: int = 0
    score: float = 0.0

    def verification(self) -> memoryview:
        start = self.verification_offset * 2
        return memoryview(self.pcm)[start : start + self.verification_samples * 2]


class Stream:
    def __init__(self, recording: Recording, request_id: int, flags: int, metadata: dict[str, Any], clock: Callable[[], float] = time.monotonic) -> None:
        self.recording = recording
        self.request_id, self.flags = request_id, flags
        self.clock, self.created = clock, clock()
        self.window = recording.verification_samples if flags & VERIFY else 0
        self.start = recording.verification_offset if self.window else 0
        self.samples = len(recording.pcm) // 2
        if not 0 < self.samples <= 128000 or not 0 <= self.start <= self.samples - self.window or not 0 <= self.window <= 32000:
            raise ValueError("Invalid wake recording range")
        self.metadata = json.dumps({**metadata, "verification_samples": self.window, "verification_offset": self.start}, separators=(",", ":"), allow_nan=False).encode()
        if len(self.metadata) > 1024:
            raise ValueError("Wake metadata exceeds bound")
        self.begun = self.done = False
        self.position = 0
        self.phase = 0
        self.ranges = [(self.start, self.window), (0, self.start), (self.start + self.window, self.samples - self.start - self.window)]

    @property
    def urgent(self) -> bool:
        return bool(self.window and self.phase == 0 and not self.done)

    def frame(self, idle: bool) -> bytes | None:
        if self.done:
            return None
        if self.clock() - self.created >= 60:
            self.done = True
            return self._packet(4)
        if not self.urgent and not idle:
            return None
        if not self.begun:
            self.begun = True
            return self._packet(1, body=self.metadata, meta_size=len(self.metadata))
        while self.phase < 3 and self.position == self.ranges[self.phase][1]:
            self.phase += 1
            self.position = 0
        if self.phase and not self.flags & (CAPTURE_WAKE | CAPTURE_CLOSE):
            self.done = True
            return None
        if self.phase and not idle:
            return None
        if self.phase >= 3:
            self.done = True
            return self._packet(3)
        start, count = self.ranges[self.phase]
        size = min(512, count - self.position)
        offset = start + self.position
        body = memoryview(self.recording.pcm)[offset * 2 : (offset + size) * 2]
        self.position += size
        # Stop treating the job as urgent immediately after the final STT chunk.
        result = self._packet(2, offset, body)
        if self.phase == 0 and self.position == count:
            self.phase, self.position = 1, 0
        return result

    def _packet(self, kind: int, offset: int = 0, body: bytes | memoryview = b"", meta_size: int = 0) -> bytes:
        return HEADER.pack(b"TWA3", 3, kind, self.flags, self.request_id, 16000, self.samples, self.window, offset, meta_size) + body
