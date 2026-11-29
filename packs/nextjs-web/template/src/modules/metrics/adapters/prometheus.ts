import { Counter, Registry, collectDefaultMetrics } from "@prometheus-io/client";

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
    count(route, status) {
      requests.inc({ route, status: String(status) });
    },
    redactionFailed(signal) {
      redactionFailures.inc({ signal });
    },
    async scrape() {
      return { body: await registry.metrics(), contentType: registry.contentType };
    },
  };
}
