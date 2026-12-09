import { Counter, Histogram, Registry, collectDefaultMetrics } from "@prometheus-io/client";

import type { Metrics } from "../port";

// One registry per server process, kept across hot reloads in development.
const g = globalThis as typeof globalThis & { appMetrics?: Registry };

function processRegistry(): Registry {
  if (!g.appMetrics) {
    g.appMetrics = new Registry();
    collectDefaultMetrics({ register: g.appMetrics });
  }
  return g.appMetrics;
}

// http.server.request.duration (semantic conventions): seconds, the spec's advisory buckets, bounded labels.
export const DURATION_BUCKETS = [
  0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.25, 0.5, 0.75, 1, 2.5, 5, 7.5, 10,
];
const KNOWN_METHODS = new Set([
  "GET",
  "HEAD",
  "POST",
  "PUT",
  "DELETE",
  "CONNECT",
  "OPTIONS",
  "TRACE",
  "PATCH",
]);
type DurationLabel =
  "http_request_method" | "url_scheme" | "http_response_status_code" | "http_route" | "error_type";

/** `http.request.method`: a known method, else `_OTHER`, so an odd method adds no series. */
export function methodAttribute(method: string): string {
  return KNOWN_METHODS.has(method) ? method : "_OTHER";
}

/** Prometheus text format; `registry` is the process's own unless a test passes a fresh one. */
export function prometheusMetrics(registry: Registry = processRegistry()): Metrics {
  const requests =
    (registry.getSingleMetric("http_requests_total") as Counter<"route" | "status"> | undefined) ??
    new Counter({
      name: "http_requests_total",
      help: "HTTP requests handled, by route and status",
      labelNames: ["route", "status"] as const,
      registers: [registry],
    });
  const duration =
    (registry.getSingleMetric("http_server_request_duration_seconds") as
      Histogram<DurationLabel> | undefined) ??
    new Histogram({
      name: "http_server_request_duration_seconds",
      help: "Duration of HTTP server requests",
      labelNames: [
        "http_request_method",
        "url_scheme",
        "http_response_status_code",
        "http_route",
        "error_type",
      ] as const,
      buckets: DURATION_BUCKETS,
      registers: [registry],
    });
  const redactionFailures =
    (registry.getSingleMetric("telemetry_redaction_failures_total") as
      Counter<"signal"> | undefined) ??
    new Counter({
      name: "telemetry_redaction_failures_total",
      help: "Telemetry records dropped because redaction failed or met a value it could not vet",
      labelNames: ["signal"] as const,
      registers: [registry],
    });
  for (const signal of ["logs", "traces"] as const) redactionFailures.inc({ signal }, 0);
  return {
    count(route, status, method = "GET", seconds = 0) {
      requests.inc({ route, status: String(status) });
      duration.observe(
        {
          http_request_method: methodAttribute(method),
          url_scheme: "http",
          http_response_status_code: String(status),
          http_route: route,
          error_type: status >= 500 ? String(status) : "",
        },
        Math.max(0, seconds),
      );
    },
    redactionFailed(signal) {
      redactionFailures.inc({ signal });
    },
    async scrape() {
      return { body: await registry.metrics(), contentType: registry.contentType };
    },
  };
}
