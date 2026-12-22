"""faketandem's HTTP API (127.0.0.1 only), the few calls the fake Mobi needs.

    GET/POST /api/bluetooth/pairingstate   {"pairingState": NotDiscoverable|DiscoverableOnly|PairStep1|PairStep2}
    GET      /api/state                    the pump: auth.pairing_code, auth.authenticated, connection, ...
    GET/PUT  /api/transport                {"att_mtu": N}: the MTU faketandem cuts its notifications to
    GET      /api/log?since=N              the requests, responses and link changes after sequence N
    PUT      /api/state, POST /api/state/<action>, /api/faults   staging, the pump's own actions, faults

Plain urllib, so the harness needs no HTTP library for it.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

from . import pairing_state


class ApiError(RuntimeError):
    pass


class FaketandemAPI:
    def __init__(self, base: str, timeout: float = 5.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            raise ApiError(f"{method} {path}: HTTP {e.code} {e.read()[:300].decode(errors='replace')}") from e
        except (urllib.error.URLError, OSError) as e:
            raise ApiError(f"{method} {path}: faketandem's API is not answering at {self.base} ({e})") from e
        return json.loads(raw) if raw.strip() else {}

    def up(self) -> bool:
        try:
            self.pairing_state()
            return True
        except ApiError:
            return False

    def pairing_state(self) -> str:
        return self._call("GET", "/api/bluetooth/pairingstate")["pairingState"]

    def set_pairing_state(self, state: str) -> str:
        state = pairing_state(state)
        self._call("POST", "/api/bluetooth/pairingstate", {"pairingState": state})
        return state

    def state(self) -> dict:
        return self._call("GET", "/api/state")

    def radio_on(self) -> bool:
        return bool((self.state().get("connection") or {}).get("radio_enabled", True))

    def log(self, since: int = 0) -> dict:
        """faketandem's request log after `since` (its `last_seq`): each request, response and link change in order,
        a request with its decoded fields. `oldest_seq` above `since` + 1 means records were lost to the ring."""
        return self._call("GET", f"/api/log?since={int(since)}")

    def put_state(self, values: dict) -> dict:
        """Stage values directly: no history record, no event to the app (faketandem's PUT /api/state)."""
        return self._call("PUT", "/api/state", values)

    def act(self, action: str, body: dict | None = None) -> dict:
        """Something a person does on the pump (POST /api/state/<action>), with its events and history."""
        if not re.fullmatch(r"[a-z/]+", action):
            raise ApiError(f"not a pump action: {action!r}")
        return self._call("POST", f"/api/state/{action}", body or {})

    def faults(self) -> dict:
        return self._call("GET", "/api/faults")

    def fault(self, kind: str, **fields) -> dict:
        return self._call("POST", "/api/faults", {"kind": kind, **fields})

    def clear_faults(self) -> dict:
        return self._call("DELETE", "/api/faults")

    def pairing_code(self) -> str:
        return str(self.state().get("auth", {}).get("pairing_code", ""))

    def att_mtu(self) -> int:
        return int(self._call("GET", "/api/transport").get("att_mtu", 23))

    def set_att_mtu(self, mtu: int) -> int:
        return int(self._call("PUT", "/api/transport", {"att_mtu": int(mtu)}).get("att_mtu", mtu))
