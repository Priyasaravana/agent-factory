import { moduleConfig } from "@/modules/config";

import { noMetrics } from "./adapters/none";
import { prometheusMetrics } from "./adapters/prometheus";
import type { Metrics } from "./port";

export type { Metrics, Scrape, TelemetrySignal } from "./port";

/** The adapter `metrics` names in src/modules/config.ts. */
export function createMetrics(adapter = moduleConfig().metrics): Metrics {
  return adapter === "none" ? noMetrics() : prometheusMetrics();
}

export const metrics: Metrics = createMetrics();

/** When a handler started: pass it to `count` so the request's duration is recorded. */
export function started(): number {
  return performance.now();
}

/**
 * Count one answered request: call it in every route handler with the route template, the status, the
 * request's method and `started()` from the top of the handler.
 */
export function count(route: string, status: number, method = "GET", since?: number): void {
  const seconds = since === undefined ? 0 : (performance.now() - since) / 1000;
  metrics.count(route, status, method, seconds);
}

/** Count a telemetry record the redaction boundary dropped (logs, traces). */
export function redactionFailed(signal: "logs" | "traces"): void {
  metrics.redactionFailed(signal);
}
