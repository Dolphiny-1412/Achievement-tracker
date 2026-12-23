"""Pure-stdlib Windows Discord Rich Presence IPC client (strictly opt-in).

Communicates with a locally running Discord desktop client over its standard
Windows named pipe (``\\\\.\\pipe\\discord-ipc-0`` .. ``discord-ipc-9``) using
Discord's documented binary frame format (``<II`` opcode + length + UTF-8 JSON).
Zero third-party libraries, zero network sockets, zero game process handles,
and completely disabled unless the user enables it and supplies their Discord
Application ID in Settings.
"""

from __future__ import annotations

import json
import os
import struct
import sys
import time
import uuid
from dataclasses import dataclass
from typing import Any

_OP_HANDSHAKE = 0
_OP_FRAME = 1
_OP_CLOSE = 2


@dataclass(frozen=True)
class DiscordActivity:
    game_name: str
    device: str = "PC"           # e.g. "PC", "PS5", "PS4"
    unlocked: int = 0
    total: int = 0
    started_epoch: int | None = None
    extra_status: str | None = None

    def to_payload(self) -> dict[str, Any]:
        is_console = bool(self.device and self.device.upper() != "PC")
        details = (
            f"Playing {self.game_name} on {self.device}"
            if is_console
            else f"Playing {self.game_name}"
        )[:128]
        if self.total > 0:
            pct = min(100, round((self.unlocked / self.total) * 100))
            if self.unlocked >= self.total:
                state = f"100% Mastered ({self.unlocked}/{self.total})"
            else:
                state = f"{self.unlocked}/{self.total} Achievements ({pct}%)"
        elif self.extra_status:
            state = self.extra_status[:128]
        elif is_console:
            state = f"Live on {self.device}"
        else:
            state = "Tracking live session"

        act: dict[str, Any] = {
            "details": details,
            "state": state[:128],
        }
        if self.started_epoch and self.started_epoch > 0:
            act["timestamps"] = {"start": int(self.started_epoch)}
        return act


def encode_ipc_frame(opcode: int, payload: dict[str, Any]) -> bytes:
    """Encode a Discord IPC frame (little-endian opcode + length + JSON bytes)."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return struct.pack("<II", opcode, len(raw)) + raw


def decode_ipc_header(header: bytes) -> tuple[int, int]:
    """Decode the 8-byte Discord IPC frame header into ``(opcode, length)``."""
    if len(header) != 8:
        raise ValueError("Discord IPC header must be exactly 8 bytes")
    return struct.unpack("<II", header)


class DiscordIPCClient:
    """Best-effort, non-throwing local Windows Discord Rich Presence client."""

    def __init__(self, client_id: str) -> None:
        self.client_id = client_id.strip()
        self._pipe: Any = None
        self._last_signature: tuple[Any, ...] | None = None
        self._next_connect_attempt: float = 0.0

    @property
    def connected(self) -> bool:
        return self._pipe is not None

    def connect(self) -> bool:
        if sys.platform != "win32" or not self.client_id:
            return False
        if self._pipe is not None:
            return True
        now = time.monotonic()
        if now < self._next_connect_attempt:
            return False
        for idx in range(10):
            pipe_path = rf"\\.\pipe\discord-ipc-{idx}"
            try:
                fh = open(pipe_path, "r+b", buffering=0)
            except OSError:
                continue
            try:
                handshake = encode_ipc_frame(
                    _OP_HANDSHAKE, {"v": 1, "client_id": self.client_id}
                )
                fh.write(handshake)
                hdr = fh.read(8)
                if len(hdr) == 8:
                    op, length = decode_ipc_header(hdr)
                    if 0 < length <= 65536:
                        body = fh.read(length)
                        if op == _OP_CLOSE or b'"ERROR"' in body:
                            fh.close()
                            continue
                    self._pipe = fh
                    return True
                fh.close()
            except OSError:
                try:
                    fh.close()
                except OSError:
                    pass
        self._next_connect_attempt = now + 30.0
        return False

    def set_activity(self, activity: DiscordActivity | None) -> bool:
        sig: tuple[Any, ...] = (
            None
            if activity is None
            else (
                activity.game_name,
                activity.device,
                activity.unlocked,
                activity.total,
                activity.extra_status,
            )
        )
        if sig == self._last_signature and (activity is None or self._pipe is not None):
            return True
        if activity is None and self._pipe is None:
            self._last_signature = None
            return True
        if not self.connect():
            return False
        frame = encode_ipc_frame(
            _OP_FRAME,
            {
                "cmd": "SET_ACTIVITY",
                "args": {
                    "pid": os.getpid(),
                    "activity": activity.to_payload() if activity is not None else None,
                },
                "nonce": str(uuid.uuid4()),
            },
        )
        try:
            self._pipe.write(frame)
            hdr = self._pipe.read(8)
            if len(hdr) == 8:
                _op, length = decode_ipc_header(hdr)
                if 0 < length <= 65536:
                    self._pipe.read(length)
            self._last_signature = sig
            return True
        except OSError:
            self.close()
            self._next_connect_attempt = time.monotonic() + 15.0
            return False

    def close(self) -> None:
        if self._pipe is not None:
            try:
                self._pipe.write(encode_ipc_frame(_OP_CLOSE, {}))
            except OSError:
                pass
            try:
                self._pipe.close()
            except OSError:
                pass
            self._pipe = None
        self._last_signature = None
