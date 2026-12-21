"""faketandem's virtual GATT link, the central's side: one TCP connection is one BLE connection.

The protocol is faketandem's docs/virtual-gatt-protocol.md (v1): newline-delimited JSON on 127.0.0.1, binary as
lowercase hex. The peripheral sends `hello` (name, manufacturer data, pairing state, the GATT table, `att_mtu`) as
soon as the socket opens, and `disconnect` right after it when it takes no connection (`not_discoverable`, `busy`,
`radio_off`). `attach` makes it a connection (faketandem's connection handler fires); `write`, `read` and
`subscribe` are answered by id; `notify` and `disconnect` come unasked. Closing the socket is a BLE disconnect.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Awaitable, Callable

log = logging.getLogger("fakepump.vgatt")

MAX_LINE = 1 << 20


class LinkClosed(ConnectionError):
    """faketandem closed the link (or refused it); `reason` is its word for why (or "eof")."""

    def __init__(self, reason: str):
        super().__init__(f"faketandem closed the link: {reason}")
        self.reason = reason


class LinkError(RuntimeError):
    """An operation faketandem answered with an error."""


def full_uuid(uuid: str) -> str:
    """faketandem's spelling of a UUID: 128-bit, lowercase (16- and 32-bit ones on the Bluetooth base)."""
    u = uuid.strip().lower().replace("0x", "")
    if len(u) == 4:
        return f"0000{u}-0000-1000-8000-00805f9b34fb"
    if len(u) == 8:
        return f"{u}-0000-1000-8000-00805f9b34fb"
    return u


class VirtualLink:
    """One connection to faketandem's virtual GATT link.

    `on_notify(uuid, value)` is awaited for each notification in the order faketandem sent them; `on_close(reason)`
    is called once when the link goes, whichever side ended it.
    """

    def __init__(self, host: str, port: int, *,
                 on_notify: Callable[[str, bytes], Awaitable[None] | None] | None = None,
                 on_close: Callable[[str], None] | None = None):
        self.host, self.port = host, port
        self.on_notify = on_notify
        self.on_close = on_close
        self.hello: dict = {}
        self.attached = False
        self.closed_reason: str | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._next_id = 1
        self._task: asyncio.Task | None = None
        self._refusal: str | None = None
        self._closing: str | None = None

    # ---------- open, attach, close ----------
    async def open(self, timeout: float = 5.0) -> dict:
        """Connect and read `hello`. A refusal that follows it is kept for `attach` to raise."""
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, limit=MAX_LINE), timeout)
        line = await asyncio.wait_for(self._reader.readline(), timeout)
        if not line:
            raise LinkClosed("eof")
        self.hello = json.loads(line)
        if self.hello.get("type") != "hello":
            raise LinkError(f"expected hello, got {self.hello.get('type')!r}")
        self._task = asyncio.create_task(self._read_loop())
        return self.hello

    async def attach(self, timeout: float = 5.0) -> None:
        """Declare a real connection (faketandem fires its connection handler). Raises LinkClosed if it refuses."""
        await asyncio.sleep(0)               # let a refusal that came with hello reach the read loop first
        if self.closed_reason is not None:
            raise LinkClosed(self._refusal or self.closed_reason)
        await self._request({"type": "attach"}, timeout)
        self.attached = True

    async def close(self, *, say_why: bool = True) -> None:
        """End the connection (a BLE disconnect, for faketandem). `say_why=False` only drops the socket, as for a
        link opened to read `hello`."""
        if self._writer is None:
            return
        self._closing = "central_disconnect" if say_why else "hello_only"
        if self.closed_reason is None and say_why:
            try:
                self._send({"type": "disconnect", "id": self._take_id()})
                await asyncio.wait_for(self._writer.drain(), 1.0)
            except (OSError, asyncio.TimeoutError, ConnectionError):
                pass
        self._writer.close()
        try:
            await asyncio.wait_for(self._writer.wait_closed(), 1.0)
        except (OSError, asyncio.TimeoutError, ConnectionError):
            pass
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, 1.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
        self._closed(self._closing)

    # ---------- GATT operations ----------
    async def write(self, uuid: str, value: bytes, *, with_response: bool = True, timeout: float = 5.0) -> None:
        await self._request({"type": "write", "characteristic": full_uuid(uuid), "value": value.hex(),
                             "with_response": with_response}, timeout)

    async def read(self, uuid: str, timeout: float = 5.0) -> bytes:
        reply = await self._request({"type": "read", "characteristic": full_uuid(uuid)}, timeout)
        return bytes.fromhex(reply.get("value", ""))

    async def subscribe(self, uuid: str, enabled: bool = True, timeout: float = 5.0) -> None:
        await self._request({"type": "subscribe", "characteristic": full_uuid(uuid), "enabled": enabled}, timeout)

    def send_write(self, uuid: str, value: bytes, *, with_response: bool = True) -> asyncio.Future:
        """Queue a write now (in call order) and return the future of its ack: writes made one after another
        reach faketandem in that order even when their callers run as separate tasks."""
        return self._start({"type": "write", "characteristic": full_uuid(uuid), "value": value.hex(),
                            "with_response": with_response})

    # ---------- plumbing ----------
    def _take_id(self) -> int:
        i = self._next_id
        self._next_id += 1
        return i

    def _send(self, msg: dict) -> None:
        if self._writer is None or self.closed_reason is not None:
            raise LinkClosed(self.closed_reason or "not open")
        self._writer.write(json.dumps(msg, separators=(",", ":")).encode() + b"\n")

    def _start(self, msg: dict) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        if self.closed_reason is not None:
            fut.set_exception(LinkClosed(self.closed_reason))
            return fut
        msg["id"] = self._take_id()
        self._pending[msg["id"]] = fut
        self._send(msg)
        return fut

    async def _request(self, msg: dict, timeout: float) -> dict:
        fut = self._start(msg)
        try:
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as e:
            raise LinkError(f"no answer to {msg['type']} in {timeout}s") from e

    async def _read_loop(self) -> None:
        reason = "eof"
        try:
            while True:
                line = await self._reader.readline()
                if not line:
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    log.warning("malformed line from faketandem: %r", line[:200])
                    continue
                kind = msg.get("type")
                if kind == "notify":
                    if self.on_notify is not None:
                        r = self.on_notify(full_uuid(msg.get("characteristic", "")),
                                           bytes.fromhex(msg.get("value", "")))
                        if asyncio.iscoroutine(r):
                            await r
                elif kind == "disconnect" and "id" not in msg:
                    reason = msg.get("reason") or "disconnect"
                    self._refusal = reason
                    break
                elif "id" in msg and msg["id"] in self._pending:
                    fut = self._pending.pop(msg["id"])
                    if fut.done():
                        continue
                    if msg.get("error"):
                        fut.set_exception(LinkError(f"{kind}: {msg['error']}"))
                    else:
                        fut.set_result(msg)
                elif kind == "error":
                    log.warning("faketandem error: %s", msg.get("error"))
        except (OSError, ConnectionError) as e:
            reason = f"socket: {e}"
        except asyncio.CancelledError:
            reason = "cancelled"
        if self._closing is None and self._writer is not None:   # faketandem ended it: our socket goes too
            self._writer.close()
        self._closed(self._closing or reason)

    def _closed(self, reason: str) -> None:
        if self.closed_reason is not None:
            return
        self.closed_reason = reason
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(LinkClosed(reason))
        self._pending.clear()
        if self.on_close is not None:
            try:
                self.on_close(reason)
            except Exception:                                   # noqa: BLE001 - a callback never breaks the link
                log.exception("on_close")


async def fetch_hello(host: str, port: int, timeout: float = 5.0) -> dict:
    """faketandem's `hello` without making a connection (the protocol allows opening only to read it)."""
    link = VirtualLink(host, port)
    try:
        return await link.open(timeout)
    finally:
        await link.close(say_why=False)
