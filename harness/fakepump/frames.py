"""Tandem messages and the BLE fragments that carry them, as much as the probe central needs (no signing).

A message is `opcode | txId | len | cargo | crc16`, the CRC (CRC-16/CCITT-FALSE: 0x1021, init 0xFFFF, little-endian
on the wire) over everything before it. Each fragment is one write or notification, `remaining | txId | chunk`,
the counter running down to 0 on the last; a receiver reads only its low four bits. Written from the published
format (pumpX2's Packetize and PacketArrayList, MIT; the same framing pump-tandem's protocol/framing.rs documents),
not copied from any implementation.
"""
from __future__ import annotations

from dataclasses import dataclass

API_VERSION_REQUEST = 0x20                    # CurrentStatus; empty cargo
API_VERSION_RESPONSE = 0x21                   # cargo: major u16 LE, minor u16 LE
PUMP_VERSION_REQUEST = 0x54                   # CurrentStatus; empty cargo
PUMP_VERSION_RESPONSE = 0x55                  # cargo: 48 bytes
DEFAULT_CHUNK = 18                            # what fits an ATT MTU of 23 with the 2-byte fragment header


def crc16(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def encode(opcode: int, tx_id: int, cargo: bytes = b"") -> bytes:
    if len(cargo) > 255:
        raise ValueError("cargo longer than its length byte can count")
    body = bytes([opcode & 0xFF, tx_id & 0xFF, len(cargo)]) + cargo
    return body + crc16(body).to_bytes(2, "little")


def fragments(message: bytes, tx_id: int, chunk: int = DEFAULT_CHUNK) -> list[bytes]:
    parts = [message[i:i + chunk] for i in range(0, len(message), chunk)] or [b""]
    if len(parts) > 16:
        raise ValueError("a message is at most 16 fragments")
    return [bytes([len(parts) - 1 - i, tx_id & 0xFF]) + p for i, p in enumerate(parts)]


@dataclass
class Message:
    opcode: int
    tx_id: int
    cargo: bytes
    crc_ok: bool
    raw: bytes


class Reassembler:
    """Joins notification fragments into messages. `feed` returns a Message when the last fragment arrives."""

    def __init__(self):
        self._buf = bytearray()
        self.fragments = 0

    def feed(self, fragment: bytes) -> Message | None:
        if len(fragment) < 2:
            raise ValueError(f"fragment of {len(fragment)} bytes")
        self.fragments += 1
        self._buf += fragment[2:]
        if fragment[0] & 0x0F:
            return None
        raw = bytes(self._buf)
        self._buf.clear()
        if len(raw) < 5:
            raise ValueError(f"message of {len(raw)} bytes")
        length = raw[2]
        body, crc = raw[:3 + length], raw[3 + length:5 + length]
        ok = len(crc) == 2 and int.from_bytes(crc, "little") == crc16(body)
        return Message(raw[0], raw[1], raw[3:3 + length], ok, raw)


def api_version(cargo: bytes) -> tuple[int, int]:
    if len(cargo) != 4:
        raise ValueError(f"ApiVersionResponse cargo of {len(cargo)} bytes")
    return int.from_bytes(cargo[0:2], "little"), int.from_bytes(cargo[2:4], "little")
