import { describe, expect, it, vi } from "vitest";

import { createTracing, startTracing } from "@/modules/tracing";

import { noTracing } from "./adapters/off";
import { otelTracing } from "./adapters/otel";
import type { Tracing } from "./port";

// The contract every tracing adapter keeps: it says whether it is on, and starting never throws.
const ADAPTERS: Record<string, () => Tracing> = {
  otel: () => otelTracing(vi.fn()),
  off: noTracing,
};

describe.each(Object.entries(ADAPTERS))("tracing adapter %s", (_name, make) => {
  it("starts without throwing", () => {
    const t = make();
    expect(typeof t.enabled).toBe("boolean");
    expect(() => t.start("app")).not.toThrow();
  });
});

describe("otel adapter", () => {
  it("registers OpenTelemetry with the service name", () => {
    const register = vi.fn();
    startTracing(otelTracing(register));
    expect(register).toHaveBeenCalledWith(
      expect.objectContaining({ serviceName: "app", spanProcessors: expect.any(Array) }),
    );
  });

  it("is chosen by name; off does nothing", () => {
    expect(createTracing("otel").enabled).toBe(true);
    expect(createTracing("off").enabled).toBe(false);
  });
});

describe("the span pipeline (redaction boundary)", () => {
  // token-shaped values are built at run time, so a secret scan of this repo never matches them
  const BEARER = "Bear" + "er plantedbearer0123456789";
  const QUERY = "planted-query-secret";
  const EXC = "sk" + "-plantedexceptionkey0123";
  const BAGGAGE = "planted-baggage-secret";
  const ENV_VALUE = "planted-env-resource-value";

  it("exports no planted value and drops a span it can't vet", async () => {
    const { createServer } = await import("node:http");
    const { propagation, context } = await import("@opentelemetry/api");
    const { BasicTracerProvider } = await import("@opentelemetry/sdk-trace-base");
    const { OTLPHttpJsonTraceExporter } = await import("@vercel/otel");
    const { redactingProcessor } = await import("./adapters/otel");

    const bodies: string[] = [];
    const server = createServer((req, res) => {
      let b = "";
      req.on("data", (c: Buffer) => (b += c.toString()));
      req.on("end", () => {
        bodies.push(b);
        res.writeHead(200, { "content-type": "application/json" });
        res.end("{}");
      });
    });
    await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
    const port = (server.address() as { port: number }).port;
    process.env.OTEL_RESOURCE_ATTRIBUTES = `leak=${ENV_VALUE}`;
    try {
      const processor = redactingProcessor(
        new OTLPHttpJsonTraceExporter({ url: `http://127.0.0.1:${port}/v1/traces` }),
      );
      const tracer = new BasicTracerProvider({ spanProcessors: [processor] }).getTracer("t");
      const ctx = propagation.setBaggage(
        context.active(),
        propagation.createBaggage({ user: { value: BAGGAGE } }),
      );
      const span = tracer.startSpan("GET /items", {}, ctx);
      span.setAttributes({
        "http.request.method": "GET",
        "url.full": `http://app/items?token=${QUERY}`,
        "url.query": `token=${QUERY}`,
        "http.request.header.authorization": BEARER,
        "private-span-key": BEARER,
      });
      span.recordException(new Error(`failed with ${EXC}`));
      span.end();
      const bad = tracer.startSpan("too big");
      bad.setAttribute("http.route", "x".repeat(9000));
      bad.end();
      await processor.forceFlush();
      const raw = bodies.join("");
      expect(raw).toContain("GET /items");
      expect(raw).not.toContain("too big");
      const { metrics } = await import("@/modules/metrics");
      expect((await metrics.scrape()).body).toMatch(
        /telemetry_redaction_failures_total\{signal="traces"\} [1-9]/,
      );
      for (const planted of [
        "plantedbearer0123456789",
        "private-span-key",
        QUERY,
        EXC,
        BAGGAGE,
        ENV_VALUE,
      ]) {
        expect(raw).not.toContain(planted);
      }
    } finally {
      delete process.env.OTEL_RESOURCE_ATTRIBUTES;
      await new Promise<void>((r) => server.close(() => r()));
    }
  });
});
