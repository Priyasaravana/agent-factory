"""A fake OTLP/HTTP receiver for telemetry tests: it keeps every request body exactly as it arrived,
so a test can look for planted values in the serialized payload at the exporter boundary."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest


class FakeOtlp:
    def __init__(self) -> None:
        self.bodies: list[tuple[str, bytes]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("content-length") or 0)
                owner.bodies.append((self.path, self.rfile.read(n)))
                self.send_response(200)
                self.send_header("content-type", "application/x-protobuf")
                self.end_headers()

            def log_message(self, *_: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> FakeOtlp:
        self.thread.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.server.shutdown()
        self.server.server_close()

    def raw(self) -> bytes:
        return b"".join(body for _, body in self.bodies)

    def log_records(self) -> list[Any]:
        out = []
        for path, body in self.bodies:
            if path.endswith("/v1/logs"):
                req = ExportLogsServiceRequest.FromString(body)
                for rl in req.resource_logs:
                    for sl in rl.scope_logs:
                        out.extend(sl.log_records)
        return out

    def spans(self) -> list[Any]:
        out = []
        for path, body in self.bodies:
            if path.endswith("/v1/traces"):
                req = ExportTraceServiceRequest.FromString(body)
                for rs in req.resource_spans:
                    for ss in rs.scope_spans:
                        out.extend(ss.spans)
        return out

    def resources(self) -> list[dict[str, Any]]:
        out = []
        for path, body in self.bodies:
            if path.endswith("/v1/traces"):
                for rs in ExportTraceServiceRequest.FromString(body).resource_spans:
                    out.append({a.key: a.value.string_value for a in rs.resource.attributes})
        return out
