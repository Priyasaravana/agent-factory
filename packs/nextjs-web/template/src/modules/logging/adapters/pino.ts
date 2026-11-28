import { trace } from "@opentelemetry/api";
import pino from "pino";

import { redactAttributes, redactText, resourceAttributes, safeServiceName } from "@/lib/redact";
import { redactionFailed } from "@/modules/metrics";

import type { Logger } from "../port";
import { bridgeEnabled, otlpBridge } from "./otlp-bridge";

// Pino's levels on the OpenTelemetry severity scale (the log contract, telemetry/log-record.v1.json)
const SEVERITY: Record<string, [string, number]> = {
  trace: ["TRACE", 1],
  debug: ["DEBUG", 5],
  info: ["INFO", 9],
  warn: ["WARN", 13],
  error: ["ERROR", 17],
  fatal: ["FATAL", 21],
};
const ATTRIBUTES = "__attributes";
export const DROPPED_BODY = "telemetry_redaction_failed";

function resource(): Record<string, string> {
  try {
    return resourceAttributes();
  } catch {
    return { "service.name": safeServiceName() };
  }
}

/** An Error passed as a field becomes the contract's exception attributes. */
function fields(obj: Record<string, unknown>): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) {
    if (v instanceof Error) {
      out["exception.type"] = v.name;
      out["exception.message"] = v.message.slice(0, 2000);
      out["exception.stacktrace"] = (v.stack ?? "").slice(-4000);
    } else {
      out[k] = v;
    }
  }
  return out;
}

/** Structured JSON logs on stdout, one log contract record per line (the OpenTelemetry log data
 * model, with the active span's trace id). Every field and message passes the redaction boundary
 * first; a line it can't vet becomes `telemetry_redaction_failed` with no payload, and is counted.
 * With TELEMETRY_LOGS_INGEST=otlp and an OTLP endpoint, the same records also go out over OTLP. */
export function pinoLogger(
  destination?: pino.DestinationStream,
  bridge: pino.DestinationStream | undefined = bridgeEnabled() ? otlpBridge() : undefined,
): Logger & { bindings(): Record<string, unknown> } {
  const options: pino.LoggerOptions = {
    level: process.env.LOG_LEVEL ?? "info",
    base: { resource: resource() },
    messageKey: "body",
    timestamp: () => `,"timestamp":"${new Date().toISOString()}"`,
    formatters: {
      level(label) {
        const [text, number] = SEVERITY[label] ?? ["INFO", 9];
        return { severity_text: text, severity_number: number };
      },
      log(obj) {
        const out: Record<string, unknown> = { attributes: obj[ATTRIBUTES] ?? {} };
        const ctx = trace.getActiveSpan()?.spanContext();
        if (ctx && trace.isSpanContextValid(ctx)) {
          out.trace_id = ctx.traceId;
          out.span_id = ctx.spanId;
          out.trace_flags = ctx.traceFlags.toString(16).padStart(2, "0");
        }
        return out;
      },
    },
    hooks: {
      logMethod(args, method) {
        const [first, second] = args as unknown[];
        const obj =
          typeof first === "object" && first !== null ? (first as Record<string, unknown>) : {};
        const msg = typeof first === "object" && first !== null ? second : first;
        let attributes: Record<string, unknown>;
        let body: string;
        try {
          attributes = redactAttributes(fields(obj));
          body = redactText(msg === undefined ? "" : String(msg));
        } catch {
          redactionFailed("logs"); // fail closed: nothing of the record is written or sent
          attributes = {};
          body = DROPPED_BODY;
        }
        return method.apply(this, [{ [ATTRIBUTES]: attributes }, body] as Parameters<
          typeof method
        >);
      },
    },
  };
  const out = destination ?? pino.destination(1);
  if (!bridge) return pino(options, out);
  // every level pino lets through goes to both outputs
  return pino(
    options,
    pino.multistream([
      { level: "trace", stream: out },
      { level: "trace", stream: bridge },
    ]),
  );
}
