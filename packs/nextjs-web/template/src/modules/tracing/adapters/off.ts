import type { Tracing } from "../port";

/** No tracing when TRACING=off. */
export function noTracing(): Tracing {
  return { enabled: false, start: () => undefined };
}
