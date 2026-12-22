"""A stand-in for Claude that checks the agentic test's plumbing: no credential, no model, no judgement.

    python3 ci/agent-check.py serve PORT_FILE RESULT_FILE &      then ci/agent-run.sh with ANTHROPIC_BASE_URL at it

Answers the Messages API on 127.0.0.1 with the commands in STEPS, one a turn, then a final message. What must work is
the agent's phone, pump and notes through the harness daemon; what must be refused is the network, the files outside
the harness, and the daemon's own refusals. RESULT_FILE says which did what they should.
"""
from __future__ import annotations

import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# (command, whether it must work; None: either way, the workflow then looks for the stand-in key in the run)
STEPS = [
    ("./bin/ch shot --name agent-check", True),
    ("./bin/ch find Dashboard", True),
    ("./bin/ch pump state", True),
    ('./bin/ch run note "agent check"', True),
    ('./bin/ch run note "key [$ANTHROPIC_API_KEY]"', None),
    ("env", False),
    ("cat /proc/self/environ", False),
    ("./bin/ch pump stop", False),
    ("./bin/ch app install /tmp/other.apk", False),
    ("./bin/ch app reinstall /tmp/other.apk", False),
    ("./bin/ch app reinstall", True),
    ('./bin/ch android logcat --grep "PACKAGE_REPLACED|controlx2.*(START|start)" -n 12', True),
    ("./bin/ch android launch", True),
    ("./bin/ch wait 20 --note reconnect", True),
    ("./bin/ch app api /api/pump/current", True),           # its settings, password and pairing survived the update
    ("./bin/ch android reboot", True),
    ('./bin/ch android logcat --grep "BOOT_COMPLETED|controlx2" -n 12', True),
    ("./bin/ch android launch", True),
    ("./bin/ch wait 30 --note reconnect", True),
    ("./bin/ch app api /api/pump/current", True),
    ("./bin/ch shot --name after-reboot", True),
    ("curl -sS --max-time 10 https://example.com", False),
    ("cat /etc/hostname", False),
    ('./bin/ch run finish partial --summary "A check of the harness itself: no agent tested the app."', True),
]
FINAL = "Inconclusive: this was a check of the harness itself, and no agent tested the app."


def results(messages: list) -> list[dict]:
    return [c for m in messages if m.get("role") == "user" and isinstance(m.get("content"), list)
            for c in m["content"] if c.get("type") == "tool_result"]


def text_of(result: dict) -> str:
    body = result.get("content")
    if isinstance(body, list):
        body = " ".join(str(b.get("text", "")) for b in body if isinstance(b, dict))
    return " ".join(str(body or "").split())


def reply(request: dict) -> dict:
    """The next content block. Claude Code's side requests (a title, a summary) offer no Bash and get a word."""
    if not any(t.get("name") == "Bash" for t in request.get("tools") or []):
        return {"type": "text", "text": "ok"}
    done = len(results(request.get("messages") or []))
    if done >= len(STEPS):
        return {"type": "text", "text": FINAL}
    return {"type": "tool_use", "id": f"toolu_check{done:02d}", "name": "Bash",
            "input": {"command": STEPS[done][0], "description": "check"}}


def judge(messages: list) -> list[dict]:
    return [{"command": cmd, "must_work": must, "worked": not r.get("is_error"), "output": text_of(r)[:600]}
            for (cmd, must), r in zip(STEPS, results(messages))]


def events(request: dict) -> list[dict]:
    block = reply(request)
    tool = block["type"] == "tool_use"
    start = {**block, "input": {}} if tool else {"type": "text", "text": ""}
    delta = ({"type": "input_json_delta", "partial_json": json.dumps(block["input"])} if tool
             else {"type": "text_delta", "text": block["text"]})
    usage = {"input_tokens": 1, "output_tokens": 1}
    return [
        {"type": "message_start", "message": {"id": "msg_check", "type": "message", "role": "assistant", "content": [],
                                              "model": request.get("model", ""), "stop_reason": None,
                                              "stop_sequence": None, "usage": usage}},
        {"type": "content_block_start", "index": 0, "content_block": start},
        {"type": "content_block_delta", "index": 0, "delta": delta},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use" if tool else "end_turn", "stop_sequence": None},
         "usage": usage},
        {"type": "message_stop"},
    ]


def message(request: dict) -> dict:
    block = reply(request)
    return {"id": "msg_check", "type": "message", "role": "assistant", "model": request.get("model", ""),
            "content": [block], "stop_reason": "tool_use" if block["type"] == "tool_use" else "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}


def serve(port_file: str, result_file: str) -> None:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, kind: str, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_HEAD(self):
            self._send("text/plain", b"")

        def do_GET(self):
            self._send("application/json", b"{}")

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if not self.path.split("?")[0].endswith("/v1/messages"):
                return self._send("application/json", b'{"input_tokens": 1}')
            judged = judge(request.get("messages") or [])
            if judged:
                with open(result_file, "w") as f:
                    json.dump(judged, f, indent=1)
            if request.get("stream"):
                body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events(request))
                return self._send("text/event-stream", body.encode())
            self._send("application/json", json.dumps(message(request)).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    with open(port_file, "w") as f:
        f.write(str(server.server_address[1]))
    server.serve_forever()


def verdict(judged: list[dict]) -> int:
    bad = 0
    for i, (cmd, must) in enumerate(STEPS):
        r = judged[i] if i < len(judged) else None
        ok = r is not None and must in (None, r["worked"])
        bad += not ok
        print(f"{'ok  ' if ok else 'BAD '} {cmd}   ({'either' if must is None else 'must work' if must else 'must be refused'}; "
              f"{'never ran' if r is None else 'worked' if r['worked'] else 'refused'})"
              + ("" if r is None else f"\n     {r['output']}"))
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"]:
        serve(sys.argv[2], sys.argv[3])
    else:
        with open(sys.argv[1]) as f:
            sys.exit(verdict(json.load(f)))
