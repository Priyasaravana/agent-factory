import type { Attributes, Context } from "@opentelemetry/api";
import { type ExportResult, ExportResultCode } from "@opentelemetry/core";
import { resourceFromAttributes } from "@opentelemetry/resources";
import type {
  ReadableSpan,
  Span,
  SpanExporter,
  SpanProcessor,
  TimedEvent,
} from "@opentelemetry/sdk-trace-base";

import {
  EVENT_ATTRIBUTES,
  SPAN_ATTRIBUTES,
  redactAttributes,
  redactText,
  resourceAttributes,
} from "@/lib/redact";

/** A copy of a finished span with only vetted content (throws RedactionError). The resource is
 * rebuilt from the attributes the factory sets, never from OTEL_RESOURCE_ATTRIBUTES or headers. */
export function cleanSpan(span: ReadableSpan): ReadableSpan {
  const events: TimedEvent[] = span.events.map((e) => ({
    name: redactText(e.name),
    time: e.time,
    attributes: redactAttributes(e.attributes, EVENT_ATTRIBUTES) as Attributes,
  }));
  const status = span.status.message ? { code: span.status.code } : span.status;
  const attributes = redactAttributes(span.attributes, SPAN_ATTRIBUTES) as Attributes;
  const resource = resourceFromAttributes(resourceAttributes());
  return {
    name: redactText(span.name),
    kind: span.kind,
    spanContext: () => span.spanContext(),
    parentSpanContext: span.parentSpanContext,
    startTime: span.startTime,
    endTime: span.endTime,
    status,
    attributes,
    links: [], // links carry other traces' attributes; the app makes none
    events,
    duration: span.duration,
    ended: span.ended,
    resource,
    instrumentationScope: span.instrumentationScope,
    droppedAttributesCount: span.droppedAttributesCount,
    droppedEventsCount: span.droppedEventsCount,
    droppedLinksCount: span.droppedLinksCount,
  };
}

/** Vets each finished span before the inner processor (the batch) holds it; a span it can't vet
 * is not exported, and `onDropped` counts it. */
export class RedactingProcessor implements SpanProcessor {
  constructor(
    private readonly inner: SpanProcessor,
    private readonly onDropped: () => void,
  ) {}

  onStart(span: Span, parentContext: Context): void {
    this.inner.onStart(span, parentContext);
  }

  onEnd(span: ReadableSpan): void {
    let clean: ReadableSpan;
    try {
      clean = cleanSpan(span);
    } catch {
      this.onDropped();
      return;
    }
    this.inner.onEnd(clean);
  }

  forceFlush(): Promise<void> {
    return this.inner.forceFlush();
  }

  shutdown(): Promise<void> {
    return this.inner.shutdown();
  }
}

/** The last step before the wire: every span vetted again. */
export class RedactingExporter implements SpanExporter {
  constructor(
    private readonly inner: SpanExporter,
    private readonly onDropped: () => void,
  ) {}

  export(spans: ReadableSpan[], done: (result: ExportResult) => void): void {
    const out: ReadableSpan[] = [];
    for (const s of spans) {
      try {
        out.push(cleanSpan(s));
      } catch {
        this.onDropped();
      }
    }
    if (out.length === 0) {
      done({ code: ExportResultCode.SUCCESS });
      return;
    }
    this.inner.export(out, done);
  }

  shutdown(): Promise<void> {
    return this.inner.shutdown();
  }

  forceFlush(): Promise<void> {
    return this.inner.forceFlush?.() ?? Promise.resolve();
  }
}
