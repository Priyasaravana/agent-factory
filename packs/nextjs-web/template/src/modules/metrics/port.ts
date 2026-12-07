// The metrics port: count each request a route handler answers, and expose the counts for
// scraping at /api/metrics.
export interface Scrape {
  body: string;
  contentType: string;
}

export type TelemetrySignal = "logs" | "traces";

export interface Metrics {
  /**
   * One answered request: `route` is the route template (never the raw path), `method` the HTTP method,
   * `seconds` how long the handler took. Recorded as `http_requests_total` and as the stable OpenTelemetry
   * `http.server.request.duration` histogram (Prometheus `http_server_request_duration_seconds`).
   */
  count(route: string, status: number, method?: string, seconds?: number): void;
  /** A log record or span dropped by the redaction boundary (src/lib/redact.ts). */
  redactionFailed(signal: TelemetrySignal): void;
  scrape(): Promise<Scrape>;
}
