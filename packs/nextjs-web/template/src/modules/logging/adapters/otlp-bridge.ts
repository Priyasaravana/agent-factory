import { Writable } from "node:stream";

import { context, trace, TraceFlags } from "@opentelemetry/api";
import { SeverityNumber } from "@opentelemetry/api-logs";
import { OTLPLogExporter } from "@opentelemetry/exporter-logs-otlp-http";
import { resourceFromAttributes } from "@opentelemetry/resources";
import {
  BatchLogRecordProcessor,
  LoggerProvider,
  type LogRecordExporter,
} from "@opentelemetry/sdk-logs";

import { DROPPED_BODY, resourceAttributes } from "@/lib/redact";

type Env = Record<string, string | undefined>;
export const INGEST_MODES = ["cluster-agent", "otlp"] as const;

/** Which path log records reach the backend by: exactly one (the factory's telemetry plan §1).
 * `cluster-agent` (the default): stdout only, the cluster's log agent collects it. `otlp`: the
 * logs bridge sends them too, and nothing is expected to collect stdout. */
export function ingestMode(env: Env = process.env): (typeof INGEST_MODES)[number] {
  const mode = (env.TELEMETRY_LOGS_INGEST || "cluster-agent").trim();
  if (!(INGEST_MODES as readonly string[]).includes(mode)) {
    throw new Error(`TELEMETRY_LOGS_INGEST=${mode} is not one of ${INGEST_MODES.join(", ")}`);
  }
  return mode as (typeof INGEST_MODES)[number];
}

export function bridgeEnabled(env: Env = process.env): boolean {
  if (ingestMode(env) !== "otlp") return false;
  return Boolean(env.OTEL_EXPORTER_OTLP_LOGS_ENDPOINT || env.OTEL_EXPORTER_OTLP_ENDPOINT);
}

export type Bridge = Writable & { flush(): Promise<void>; close(): Promise<void> };

/** The OpenTelemetry logs bridge: each contract line pino writes (already redacted) is emitted
 * through an OTLP log exporter, with its trace context. */
export function otlpBridge(exporter: LogRecordExporter = new OTLPLogExporter()): Bridge {
  const provider = new LoggerProvider({
    resource: resourceFromAttributes(resourceAttributes()),
    processors: [new BatchLogRecordProcessor({ exporter })],
  });
  const otel = provider.getLogger("app");
  const stream = new Writable({
    write(chunk, _enc, done) {
      try {
        const line = JSON.parse(String(chunk)) as Record<string, unknown>;
        if (line.body === DROPPED_BODY) {
          done();
          return;
        }
        let ctx = context.active();
        if (typeof line.trace_id === "string" && typeof line.span_id === "string") {
          ctx = trace.setSpanContext(ctx, {
            traceId: line.trace_id,
            spanId: line.span_id,
            traceFlags: Number.parseInt(String(line.trace_flags ?? "01"), 16) as TraceFlags,
            isRemote: false,
          });
        }
        otel.emit({
          timestamp: new Date(String(line.timestamp)),
          severityText: String(line.severity_text),
          severityNumber: Number(line.severity_number) as SeverityNumber,
          body: String(line.body ?? ""),
          attributes: (line.attributes ?? {}) as Record<string, string>,
          context: ctx,
        });
      } catch {
        // a line that isn't a contract record is never sent
      }
      done();
    },
  }) as Bridge;
  stream.flush = () => provider.forceFlush();
  stream.close = () => provider.shutdown();
  return stream;
}
