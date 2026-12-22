"""A stand-in for faketandem in tests: its virtual GATT link and the four API calls the fake Mobi uses.

Written from faketandem's docs/virtual-gatt-protocol.md, not from its code. It answers ApiVersionRequest and
PumpVersionRequest on CurrentStatus with made-up values, cut to the MTU it was given, so the bridge and the probe can
be tested with no faketandem binary and no radio.
"""
from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from harness.fakepump import CURRENT_STATUS, PAIRING_STATES, STEP_BYTE, frames

BASE = "-0000-1000-8000-00805f9b34fb"
SERVICES = [
    {"uuid": "00001800" + BASE, "characteristics": [{"uuid": "00002a00" + BASE, "properties": ["read"]}]},
    {"uuid": "0000fdfb" + BASE, "characteristics": [
        {"uuid": CURRENT_STATUS, "properties": ["write", "write_without_response", "notify", "indicate"]},
        {"uuid": "7b83fff9-9f77-4e5c-8064-aae2c24838b9",
         "properties": ["write", "write_without_response", "notify", "indicate"]}]},
]


class StubPump:
    def __init__(self, state: str = "PairStep2"):
        self.state = state
        self.radio_on = True
        self.att_mtu = 23
        self.mtus: list[int] = []
        self.log: list[tuple] = []                  # (kind, detail) in arrival order
        self.attached = None                        # the attached connection's writer
        self.subs: set[str] = set()
        self.server = None
        self.http = None
        self.writers: set = set()
        self.lock = threading.Lock()

    # ---------- the virtual link ----------
    async def start(self) -> None:
        self.server = await asyncio.start_server(self._conn, "127.0.0.1", 0)
        self.link_port = self.server.sockets[0].getsockname()[1]
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.api_port = self.http.server_address[1]
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    async def stop(self) -> None:
        self.server.close()
        for w in list(self.writers):
            w.close()
        await asyncio.sleep(0)
        self.http.shutdown()
        self.http.server_close()

    def _send(self, w, msg: dict) -> None:
        w.write(json.dumps(msg).encode() + b"\n")

    async def _conn(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        self.writers.add(w)
        self._send(w, {"type": "hello", "protocol_version": 1, "name": "Tandem Mobi 123",
                       "manufacturer_data": bytes([0, 1, STEP_BYTE[self.state]]).hex(), "pairing_state": self.state,
                       "services": SERVICES, "att_mtu": self.att_mtu})
        if self.state == "NotDiscoverable":
            self._send(w, {"type": "disconnect", "reason": "not_discoverable"})
            w.close()
            return
        try:
            while line := await r.readline():
                m = json.loads(line)
                kind, mid = m.get("type"), m.get("id")
                if kind == "attach":
                    if self.attached is not None and self.attached is not w:
                        self._send(w, {"type": "disconnect", "reason": "busy"})
                        break
                    self.attached = w
                    self.subs = set()
                    self.log.append(("attach", None))
                    self._send(w, {"type": "attach_ack", "id": mid})
                elif kind == "subscribe":
                    (self.subs.add if m.get("enabled", True) else self.subs.discard)(m["characteristic"])
                    self.log.append(("subscribe", m["characteristic"][:8], m.get("enabled", True)))
                    self._send(w, {"type": "subscribe_ack", "id": mid})
                elif kind == "read":
                    self.log.append(("read", m["characteristic"][:8]))
                    self._send(w, {"type": "read_result", "id": mid, "value": b"Tandem Mobi 123".hex()})
                elif kind == "write":
                    value = bytes.fromhex(m["value"])
                    self.log.append(("write", m["characteristic"][:8], value.hex()))
                    self._send(w, {"type": "write_ack", "id": mid})
                    self._answer(w, m["characteristic"], value)
                elif kind == "disconnect":
                    self.log.append(("disconnect", None))
                    break
        finally:
            if self.attached is w:
                self.attached = None
                self.log.append(("detached", None))
            self.writers.discard(w)
            w.close()

    def _answer(self, w, uuid: str, fragment: bytes) -> None:
        if uuid != CURRENT_STATUS or uuid not in self.subs or fragment[0] & 0x0F:
            return
        opcode, tx = fragment[2], fragment[1]
        cargo = {frames.API_VERSION_REQUEST: (3).to_bytes(2, "little") + (5).to_bytes(2, "little"),
                 frames.PUMP_VERSION_REQUEST: bytes(range(48))}.get(opcode)
        if cargo is None:
            return
        for f in frames.fragments(frames.encode(opcode + 1, tx, cargo), tx, chunk=self.att_mtu - 5):
            self._send(w, {"type": "notify", "characteristic": uuid, "value": f.hex()})

    def drop(self, reason: str = "peripheral_shutdown") -> None:
        """faketandem ending the link (ShutdownConnection, NotDiscoverable, a fault)."""
        self.radio_on = reason != "radio_off"
        if self.attached is not None:
            self._send(self.attached, {"type": "disconnect", "reason": reason})
            self.attached.close()

    # ---------- the API ----------
    def _handler(self):
        pump = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> dict:
                n = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(n) or b"{}")

            def do_GET(self):
                if self.path == "/api/bluetooth/pairingstate":
                    self._json(200, {"pairingState": pump.state})
                elif self.path == "/api/state":
                    self._json(200, {"auth": {"pairing_code": "123456", "pairing_state": pump.state},
                                     "connection": {"connected": pump.attached is not None,
                                                    "radio_enabled": pump.radio_on}})
                elif self.path == "/api/transport":
                    self._json(200, {"att_mtu": pump.att_mtu})
                else:
                    self._json(404, {})

            def do_POST(self):
                if self.path == "/api/bluetooth/pairingstate":
                    st = self._body().get("pairingState")
                    if st not in PAIRING_STATES:
                        return self._json(400, {"error": "bad state"})
                    pump.state = st
                    self._json(200, {"status": "success", "pairingState": st})
                else:
                    self._json(404, {})

            def do_PUT(self):
                if self.path == "/api/transport":
                    pump.att_mtu = int(self._body().get("att_mtu", pump.att_mtu))
                    pump.mtus.append(pump.att_mtu)
                    self._json(200, {"att_mtu": pump.att_mtu})
                else:
                    self._json(404, {})

        return H
