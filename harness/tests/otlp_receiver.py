"""A local stand-in for the collector's OTLP/HTTP endpoint, for the tests of what the harness sends.

It keeps every request body and checks it against the OTLP 1.12.0 rules for JSON (ids as hex, 64-bit
integers as decimal strings, integer enums, lowerCamelCase keys, one value per attribute). The check
is written from those rules, not from `harness/otlp.py`, so a mistake in the body fails it: a body
that breaks a rule is answered 400 and its problems are kept in `errors`.
"""

from __future__ import annotations

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEX32 = re.compile(r"[0-9a-f]{32}")
HEX16 = re.compile(r"[0-9a-f]{16}")
DIGITS = re.compile(r"[0-9]+")
INT = re.compile(r"-?[0-9]+")
SPAN_KEYS = {
    "traceId", "spanId", "traceState", "parentSpanId", "flags", "name", "kind", "startTimeUnixNano", "endTimeUnixNano",
    "attributes", "droppedAttributesCount", "events", "droppedEventsCount", "links", "droppedLinksCount", "status",
}
VALUE_KINDS = {"stringValue", "boolValue", "intValue", "doubleValue", "arrayValue", "kvlistValue", "bytesValue"}


def _check_attributes(attributes, where: str) -> list[str]:
    if not isinstance(attributes, list):
        return [f"{where}: attributes is not a list"]
    problems = []
    for a in attributes:
        if not isinstance(a, dict) or set(a) != {"key", "value"} or not isinstance(a.get("key"), str):
            problems.append(f"{where}: attribute {a!r} is not {{key, value}}")
            continue
        value = a["value"]
        if not isinstance(value, dict) or len(value) != 1 or not set(value) <= VALUE_KINDS:
            problems.append(f"{where}: attribute {a['key']} has not exactly one known value kind: {value!r}")
            continue
        kind, v = next(iter(value.items()))
        if kind == "stringValue" and not isinstance(v, str):
            problems.append(f"{where}: {a['key']} stringValue is not a string")
        if kind == "boolValue" and not isinstance(v, bool):
            problems.append(f"{where}: {a['key']} boolValue is not a boolean")
        if kind == "intValue" and not (isinstance(v, str) and INT.fullmatch(v)):
            problems.append(f"{where}: {a['key']} intValue {v!r} is not a decimal string")
        if kind == "doubleValue" and (isinstance(v, bool) or not isinstance(v, (int, float))):
            problems.append(f"{where}: {a['key']} doubleValue {v!r} is not a number")
    return problems


def check(body) -> list[str]:
    """Every rule the body breaks; [] for a valid ExportTraceServiceRequest."""
    if not isinstance(body, dict) or set(body) != {"resourceSpans"} or not isinstance(body["resourceSpans"], list):
        return ["the body is not {resourceSpans: [...]}"]
    problems = []
    for r in body["resourceSpans"]:
        if not set(r) <= {"resource", "scopeSpans", "schemaUrl"}:
            problems.append(f"resourceSpans entry has unknown keys {set(r)}")
        resource = r.get("resource") or {}
        if not set(resource) <= {"attributes", "droppedAttributesCount"}:
            problems.append(f"resource has unknown keys {set(resource)}")
        problems += _check_attributes(resource.get("attributes", []), "resource")
        for scope_spans in r.get("scopeSpans") or []:
            if not set(scope_spans) <= {"scope", "spans", "schemaUrl"}:
                problems.append(f"scopeSpans has unknown keys {set(scope_spans)}")
            for s in scope_spans.get("spans") or []:
                where = f"span {s.get('name')!r}"
                if not set(s) <= SPAN_KEYS:
                    problems.append(f"{where}: unknown keys {set(s) - SPAN_KEYS}")
                if not (isinstance(s.get("traceId"), str) and HEX32.fullmatch(s["traceId"]) and set(s["traceId"]) != {"0"}):
                    problems.append(f"{where}: traceId {s.get('traceId')!r} is not 32 hex characters")
                if not (isinstance(s.get("spanId"), str) and HEX16.fullmatch(s["spanId"]) and set(s["spanId"]) != {"0"}):
                    problems.append(f"{where}: spanId {s.get('spanId')!r} is not 16 hex characters")
                if "parentSpanId" in s and not (isinstance(s["parentSpanId"], str) and HEX16.fullmatch(s["parentSpanId"])):
                    problems.append(f"{where}: parentSpanId {s['parentSpanId']!r} is not 16 hex characters")
                if not isinstance(s.get("name"), str) or not s["name"]:
                    problems.append(f"{where}: no name")
                if not isinstance(s.get("kind"), int) or isinstance(s.get("kind"), bool) or not 0 <= s["kind"] <= 5:
                    problems.append(f"{where}: kind {s.get('kind')!r} is not an integer enum")
                times = [s.get("startTimeUnixNano"), s.get("endTimeUnixNano")]
                if not all(isinstance(t, str) and DIGITS.fullmatch(t) for t in times):
                    problems.append(f"{where}: times {times!r} are not decimal strings")
                elif int(times[1]) < int(times[0]):
                    problems.append(f"{where}: ends before it starts")
                status = s.get("status", {})
                if not set(status) <= {"code", "message"} or not isinstance(status.get("code", 0), int) or not 0 <= status.get("code", 0) <= 2:
                    problems.append(f"{where}: status {status!r} is not {{code: 0..2}}")
                problems += _check_attributes(s.get("attributes", []), where)
    return problems


def _plain(attributes: list[dict]) -> dict:
    out = {}
    for a in attributes:
        kind, v = next(iter(a["value"].items()))
        out[a["key"]] = int(v) if kind == "intValue" else v
    return out


class OtlpReceiver:
    """`with OtlpReceiver() as r:` listens on 127.0.0.1 at `r.port`; set `status` or `reply` to play a failing collector."""

    def __init__(self, status: int = 200, reply: dict | None = None):
        self.status = status
        self.reply = reply or {}
        self.bodies: list[dict] = []
        self.errors: list[str] = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                data = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                problems = []
                if self.path != "/v1/traces":
                    problems.append(f"posted to {self.path}, not /v1/traces")
                if self.headers.get("Content-Type") != "application/json":
                    problems.append(f"Content-Type {self.headers.get('Content-Type')!r}")
                try:
                    body = json.loads(data)
                except ValueError:
                    body, problems = None, problems + ["the body is not JSON"]
                if body is not None:
                    problems += check(body)
                status = 400 if problems else receiver.status
                receiver.errors += problems
                if not problems and status == 200:
                    receiver.bodies.append(body)
                answer = json.dumps(receiver.reply if status == 200 else {"error": problems}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1/traces"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "OtlpReceiver":
        self._thread.start()
        return self

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def __enter__(self) -> "OtlpReceiver":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def spans(self) -> list[tuple[dict, dict]]:
        """(resource attributes, span) of every span taken, attributes as plain values in `span['attrs']`."""
        out = []
        for body in self.bodies:
            for r in body["resourceSpans"]:
                resource = _plain(r.get("resource", {}).get("attributes", []))
                for scope_spans in r["scopeSpans"]:
                    for s in scope_spans["spans"]:
                        out.append((resource, {**s, "attrs": _plain(s.get("attributes", []))}))
        return out
