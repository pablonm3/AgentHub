"""Spans over OTLP/HTTP as JSON, with the standard library only (OTLP 1.12.0, "JSON Protobuf Encoding").

Knows nothing of state.json: `run_telemetry` turns a run into `Span` records, this module gives them
their ids, writes the ExportTraceServiceRequest and posts it to the collector.

Wire rules followed: keys in lowerCamelCase; trace and span ids as hex strings, not base64; enums as
integers; 64-bit integers (times, `intValue`) as decimal strings; `parentSpanId` left out on a root.
"""

from __future__ import annotations

import hashlib
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field

SCOPE = "agenthub-harness"
SPAN_KIND_INTERNAL = 1
STATUS_OK, STATUS_ERROR = 1, 2
MAX_STRING = 2000  # a longer string value is cut: an outcome line or a setup command can be long


class SendError(Exception):
    """The collector did not take the request: refused, timed out, an HTTP error or rejected spans."""


@dataclass(frozen=True)
class Span:
    key: str  # identity inside the run ("run", "exe:4:1", "gate:7:0", …); the span id is derived from it
    name: str
    start_ns: int  # Unix time in nanoseconds
    end_ns: int
    resource: dict[str, str]
    attrs: dict[str, str | int | float | bool] = field(default_factory=dict)
    parent: str | None = None  # key of the parent span
    error: bool = False
    settled: bool = True  # False: state.json may still change this span, so a live run holds it back


def trace_id(run_id: str, started: str) -> str:
    """32 hex characters, the same for every send of one run."""
    return hashlib.sha256(f"{run_id}|{started}".encode()).hexdigest()[:32]


def span_id(trace: str, key: str) -> str:
    """16 hex characters, the same for every send of one span."""
    return hashlib.sha256(f"{trace}|{key}".encode()).hexdigest()[:16]


def _value(v: str | int | float | bool) -> dict:
    if isinstance(v, bool):  # before int: a bool is an int in Python
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    return {"stringValue": str(v)[:MAX_STRING]}


def _attributes(values: dict) -> list[dict]:
    return [{"key": k, "value": _value(v)} for k, v in values.items() if v is not None]


def _span(trace: str, s: Span) -> dict:
    out = {
        "traceId": trace,
        "spanId": span_id(trace, s.key),
        "name": s.name,
        "kind": SPAN_KIND_INTERNAL,
        "startTimeUnixNano": str(s.start_ns),
        "endTimeUnixNano": str(s.end_ns),
        "attributes": _attributes(s.attrs),
        "status": {"code": STATUS_ERROR if s.error else STATUS_OK},
    }
    if s.parent is not None:
        out["parentSpanId"] = span_id(trace, s.parent)
    return out


def body(trace: str, spans: list[Span]) -> dict:
    """The ExportTraceServiceRequest: one `resourceSpans` entry per span, since spans differ in resource."""
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attributes(s.resource)},
                "scopeSpans": [{"scope": {"name": SCOPE}, "spans": [_span(trace, s)]}],
            }
            for s in spans
        ]
    }


def post(url: str, request_body: dict, timeout: float) -> None:
    """POST the body; returns only when the collector took every span. No retry here."""
    request = urllib.request.Request(
        url, data=json.dumps(request_body).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    # no proxy: the collector is on this machine, and an http_proxy variable must not divert the request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            status, text = response.status, response.read()
    except urllib.error.HTTPError as e:
        raise SendError(f"the collector answered HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        raise SendError(f"the collector did not answer at {url} ({getattr(e, 'reason', e)})") from None
    if status != 200:
        raise SendError(f"the collector answered HTTP {status}")
    try:
        answer = json.loads(text) if text.strip() else {}
    except ValueError:
        answer = {}
    rejected = int((answer.get("partialSuccess") or {}).get("rejectedSpans") or 0) if isinstance(answer, dict) else 0
    if rejected > 0:
        message = (answer.get("partialSuccess") or {}).get("errorMessage") or "no reason given"
        raise SendError(f"the collector rejected {rejected} span(s): {message}")
