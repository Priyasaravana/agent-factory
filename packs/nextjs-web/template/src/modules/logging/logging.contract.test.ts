import { readFileSync } from "node:fs";
import { createServer, type Server } from "node:http";
import type { AddressInfo } from "node:net";
import { join } from "node:path";
import { Writable } from "node:stream";

import { context } from "@opentelemetry/api";
import { AsyncLocalStorageContextManager } from "@opentelemetry/context-async-hooks";
import { OTLPLogExporter } from "@opentelemetry/exporter-logs-otlp-http";
import { BasicTracerProvider } from "@opentelemetry/sdk-trace-base";
import Ajv2020 from "ajv/dist/2020";
import { afterAll, beforeAll, describe, expect, it } from "vitest";

import { DROPPED_BODY, setSecrets } from "@/lib/redact";
import { createLogger } from "@/modules/logging";

import { bridgeEnabled, ingestMode, otlpBridge } from "./adapters/otlp-bridge";
import { pinoLogger } from "./adapters/pino";
import { silentLogger } from "./adapters/silent";
import type { Logger } from "./port";

// The contract every logging adapter keeps: each level takes fields and a message and never throws.
const ADAPTERS: Record<string, () => Logger> = {
  pino: () => pinoLogger(sink([]), undefined),
  silent: silentLogger,
};

const schema = JSON.parse(
  readFileSync(join(process.cwd(), "telemetry", "log-record.v1.json"), "utf8"),
) as object;
const validate = new Ajv2020({ strict: false }).compile(schema);

// token-shaped values are built at run time, so a secret scan of this repo never matches them
const BEARER = "Bear" + "er plantedbearer0123456789";
const PASSWORD = "planted-" + "password-value";

function sink(lines: string[]): Writable {
  return new Writable({
    write(chunk, _enc, done) {
      lines.push(String(chunk));
      done();
    },
  });
}

function parse(lines: string[]): Record<string, unknown>[] {
  return lines.map((l) => JSON.parse(l) as Record<string, unknown>);
}

const contextManager = new AsyncLocalStorageContextManager();
const tracer = new BasicTracerProvider().getTracer("test");

beforeAll(() => {
  context.setGlobalContextManager(contextManager.enable());
});
afterAll(() => {
  context.disable();
});

describe.each(Object.entries(ADAPTERS))("logging adapter %s", (_name, make) => {
  it("logs at every level without throwing", () => {
    const log = make();
    for (const level of ["debug", "info", "warn", "error"] as const) {
      expect(() => log[level]({ key: "value" }, "message")).not.toThrow();
      expect(() => log[level]({})).not.toThrow();
    }
  });
});

describe("pino adapter", () => {
  it("writes one log contract record per line", () => {
    const lines: string[] = [];
    const log = pinoLogger(sink(lines), undefined);
    log.info({ route: "/x" }, "hello");
    log.warn({});
    log.error({ err: new Error("boom") }, "failed");
    const entries = parse(lines);
    for (const entry of entries)
      expect(validate(entry), JSON.stringify(validate.errors)).toBe(true);
    expect(entries[0]).toMatchObject({
      body: "hello",
      severity_text: "INFO",
      severity_number: 9,
      resource: { "service.name": "app" },
      attributes: { route: "/x" },
    });
    expect(entries[1]).toMatchObject({ body: "", severity_text: "WARN", severity_number: 13 });
    expect(entries[2]?.attributes).toEqual({ "exception.type": "Error" });
  });

  it("puts the active span's trace id on a line written inside it", () => {
    const lines: string[] = [];
    const log = pinoLogger(sink(lines), undefined);
    log.info({}, "outside");
    const ids = tracer.startActiveSpan("request", (span) => {
      log.info({}, "inside");
      span.end();
      return span.spanContext();
    });
    const [outside, inside] = parse(lines);
    expect(outside).not.toHaveProperty("trace_id");
    expect(inside).toMatchObject({ trace_id: ids.traceId, span_id: ids.spanId, trace_flags: "01" });
    expect(validate(inside)).toBe(true);
  });

  it("masks secrets and drops credential fields before writing", () => {
    setSecrets([PASSWORD]);
    const lines: string[] = [];
    pinoLogger(sink(lines), undefined).info(
      {
        [PASSWORD]: "arbitrary key",
        user: "private-user-id",
        password: PASSWORD,
        authorization: BEARER,
        "url.path": "/x?token=abc",
        check: BEARER,
      },
      `signed in with ${PASSWORD}`,
    );
    setSecrets([]);
    const out = lines.join("");
    expect(out).not.toContain(PASSWORD);
    expect(out).not.toContain("plantedbearer0123456789");
    expect(out).not.toContain("token=abc");
    expect(out).not.toContain("private-user-id");
    const [entry] = parse(lines);
    expect(entry?.attributes).toEqual({ check: "***" });
  });

  it("drops a record it can't vet and writes only the failure line", () => {
    const lines: string[] = [];
    pinoLogger(sink(lines), undefined).info({ check: { secret: PASSWORD } }, `has ${PASSWORD}`);
    const [entry] = parse(lines);
    expect(entry).toMatchObject({ body: DROPPED_BODY, attributes: {} });
    expect(lines.join("")).not.toContain(PASSWORD);
    expect(validate(entry)).toBe(true);
  });

  it("writes a literal fallback when the resource cannot be vetted", () => {
    const lines: string[] = [];
    const service = process.env.OTEL_SERVICE_NAME;
    const marker = "p".repeat(8200);
    process.env.OTEL_SERVICE_NAME = marker;
    try {
      pinoLogger(sink(lines)).info({ check: "database" }, "should not retain payload");
    } finally {
      if (service === undefined) delete process.env.OTEL_SERVICE_NAME;
      else process.env.OTEL_SERVICE_NAME = service;
    }
    expect(parse(lines)[0]).toMatchObject({
      resource: { "service.name": "app" },
      body: DROPPED_BODY,
      attributes: {},
    });
    expect(lines.join("")).not.toContain("should not retain payload");
  });

  it("is the default; silent on request", () => {
    expect(createLogger("pino")).toHaveProperty("bindings");
    expect(createLogger("silent")).not.toHaveProperty("bindings");
  });
});

describe("one ingestion path", () => {
  it("defaults to the cluster agent and refuses unknown modes", () => {
    expect(ingestMode({})).toBe("cluster-agent");
    expect(bridgeEnabled({ OTEL_EXPORTER_OTLP_ENDPOINT: "http://c:4318" })).toBe(false);
    expect(
      bridgeEnabled({
        TELEMETRY_LOGS_INGEST: "otlp",
        OTEL_EXPORTER_OTLP_ENDPOINT: "http://c:4318",
      }),
    ).toBe(true);
    expect(() => ingestMode({ TELEMETRY_LOGS_INGEST: "both" })).toThrow("not one of");
  });

  describe("with otlp", () => {
    let server: Server;
    const bodies: string[] = [];
    let url = "";

    beforeAll(async () => {
      server = createServer((req, res) => {
        let body = "";
        req.on("data", (c: Buffer) => (body += c.toString()));
        req.on("end", () => {
          bodies.push(body);
          res.writeHead(200, { "content-type": "application/json" });
          res.end("{}");
        });
      });
      await new Promise<void>((r) => server.listen(0, "127.0.0.1", r));
      url = `http://127.0.0.1:${(server.address() as AddressInfo).port}/v1/logs`;
    });
    afterAll(() => new Promise<void>((r) => server.close(() => r())));

    it("sends each line to the receiver exactly once, with its trace id", async () => {
      const stdout: string[] = [];
      const bridge = otlpBridge(new OTLPLogExporter({ url }));
      const log = pinoLogger(sink(stdout), bridge);
      const traceId = tracer.startActiveSpan("request", (span) => {
        for (let i = 0; i < 3; i++) log.info({ i }, `line ${i}`);
        log.info({ check: { secret: PASSWORD } }, "dropped");
        span.end();
        return span.spanContext().traceId;
      });
      await new Promise((r) => setTimeout(r, 50));
      await bridge.flush();
      await bridge.close();
      const records = bodies.flatMap((b) => {
        const req = JSON.parse(b) as {
          resourceLogs: { scopeLogs: { logRecords: { body: { stringValue: string } }[] }[] }[];
        };
        return req.resourceLogs.flatMap((rl) => rl.scopeLogs.flatMap((sl) => sl.logRecords));
      });
      expect(records.map((r) => r.body.stringValue).sort()).toEqual(["line 0", "line 1", "line 2"]);
      expect(bodies.join("")).toContain(traceId);
      expect(stdout).toHaveLength(4);
    });

    it("with the cluster agent, nothing reaches the receiver and stdout keeps trace ids", async () => {
      const env = { TELEMETRY_LOGS_INGEST: "cluster-agent", OTEL_EXPORTER_OTLP_ENDPOINT: url };
      const before = bodies.length;
      const stdout: string[] = [];
      const log = pinoLogger(sink(stdout), bridgeEnabled(env) ? otlpBridge() : undefined);
      const traceId = tracer.startActiveSpan("request", (span) => {
        log.info({}, "only on stdout");
        span.end();
        return span.spanContext().traceId;
      });
      await new Promise((r) => setTimeout(r, 50));
      expect(bodies.length).toBe(before);
      expect(parse(stdout)[0]).toMatchObject({ body: "only on stdout", trace_id: traceId });
    });
  });
});
