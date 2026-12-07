import { Registry } from "@prometheus-io/client";
import { describe, expect, it } from "vitest";

import { createMetrics } from "@/modules/metrics";

import { noMetrics } from "./adapters/none";
import { prometheusMetrics } from "./adapters/prometheus";
import type { Metrics } from "./port";

// The contract every metrics adapter keeps: counting never throws, and a scrape answers with
// a text body and its content type.
const ADAPTERS: Record<string, () => Metrics> = {
  prometheus: () => prometheusMetrics(new Registry()),
  none: noMetrics,
};

describe.each(Object.entries(ADAPTERS))("metrics adapter %s", (_name, make) => {
  it("counts and scrapes", async () => {
    const m = make();
    expect(() => m.count("/api/x", 200)).not.toThrow();
    expect(() => m.redactionFailed("logs")).not.toThrow();
    const scrape = await m.scrape();
    expect(typeof scrape.body).toBe("string");
    expect(scrape.contentType).toContain("text/plain");
  });
});

describe("prometheus adapter", () => {
  it("exposes request counts by route and status", async () => {
    const m = prometheusMetrics(new Registry());
    m.count("/api/x", 201);
    m.count("/api/x", 201);
    expect((await m.scrape()).body).toContain('http_requests_total{route="/api/x",status="201"} 2');
  });

  it("records the stable HTTP duration histogram beside the counter", async () => {
    const m = prometheusMetrics(new Registry());
    m.count("/api/x", 201, "POST", 0.02);
    m.count("/api/x", 503, "GET", 0.2);
    const body = (await m.scrape()).body;
    expect(body).toContain(
      'http_server_request_duration_seconds_count{http_request_method="POST",url_scheme="http",http_response_status_code="201",http_route="/api/x",error_type=""} 1',
    );
    expect(body).toContain('error_type="503"');
  });

  it("keeps cardinality bounded: route templates only, odd methods as _OTHER", async () => {
    const m = prometheusMetrics(new Registry());
    for (let i = 0; i < 1000; i++) m.count("/api/items/[id]", 200, "GET", 0.001);
    m.count("/api/items/[id]", 200, "FOO", 0.001);
    const series = (await m.scrape()).body
      .split("\n")
      .filter((l) => l.startsWith("http_server_request_duration_seconds_count{"));
    expect(series).toHaveLength(2);
    expect(series.some((l) => l.includes('http_request_method="_OTHER"'))).toBe(true);
  });

  it("counts dropped telemetry records per signal, from zero", async () => {
    const m = prometheusMetrics(new Registry());
    expect((await m.scrape()).body).toContain(
      'telemetry_redaction_failures_total{signal="traces"} 0',
    );
    m.redactionFailed("logs");
    expect((await m.scrape()).body).toContain(
      'telemetry_redaction_failures_total{signal="logs"} 1',
    );
  });

  it("is the default; none on request", async () => {
    expect((await createMetrics("none").scrape()).body).toBe("");
    expect((await createMetrics("prometheus").scrape()).body).toContain("http_requests_total");
  });
});
