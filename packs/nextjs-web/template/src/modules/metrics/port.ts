// The metrics port: count each request a route handler answers, and expose the counts for
// scraping at /api/metrics.
export interface Scrape {
  body: string;
  contentType: string;
}

export type TelemetrySignal = "logs" | "traces";

export interface Metrics {
  count(route: string, status: number): void;
  /** A log record or span dropped by the redaction boundary (src/lib/redact.ts). */
  redactionFailed(signal: TelemetrySignal): void;
  scrape(): Promise<Scrape>;
}
