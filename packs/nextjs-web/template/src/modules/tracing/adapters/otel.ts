import { W3CTraceContextPropagator } from "@opentelemetry/core";
import { BatchSpanProcessor, type SpanExporter } from "@opentelemetry/sdk-trace-base";
import { OTLPHttpProtoTraceExporter, registerOTel } from "@vercel/otel";

import { redactionFailed } from "@/modules/metrics";

import type { Tracing } from "../port";
import { RedactingExporter, RedactingProcessor } from "./redacting";

/** The span pipeline: vetted before the batch holds a span, and again before the wire. */
export function redactingProcessor(exporter: SpanExporter): RedactingProcessor {
  const dropped = () => redactionFailed("traces");
  return new RedactingProcessor(
    new BatchSpanProcessor(new RedactingExporter(exporter, dropped)),
    dropped,
  );
}

/** OpenTelemetry: spans go to the collector at OTEL_EXPORTER_OTLP_ENDPOINT, through the
 * redaction boundary (src/lib/redact.ts); only W3C trace context is propagated, never baggage. */
export function otelTracing(register: typeof registerOTel = registerOTel): Tracing {
  return {
    enabled: true,
    start(serviceName) {
      const exportEnabled =
        process.env.OTEL_TRACES_EXPORTER?.toLowerCase() !== "none" &&
        Boolean(
          process.env.OTEL_EXPORTER_OTLP_TRACES_ENDPOINT || process.env.OTEL_EXPORTER_OTLP_ENDPOINT,
        );
      register({
        serviceName,
        spanProcessors: exportEnabled ? [redactingProcessor(new OTLPHttpProtoTraceExporter())] : [],
        propagators: [new W3CTraceContextPropagator()],
      });
    },
  };
}
