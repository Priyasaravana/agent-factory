// The redaction boundary for every log line and span this app writes or sends (the factory's
// telemetry plan §2). It runs inside the process, before anything is written, batched or exported:
// Authorization and Cookie headers, password-like fields, URL query strings, token patterns and the
// app's own secret values never leave it. A value it can't vet throws RedactionError, and the
// caller drops the whole record (counted on telemetry_redaction_failures_total). Never a fallback
// to the raw value.

export const MAX_VALUE = 8192;
export const MASK = "***";

export class RedactionError extends Error {}

export const LOG_ATTRIBUTES = new Set([
  "check",
  "route",
  "http.route",
  "http.request.method",
  "http.response.status_code",
  "request_id",
  "exception.type",
]);
export const SPAN_ATTRIBUTES = new Set([
  "http.method",
  "http.request.method",
  "http.route",
  "http.scheme",
  "url.scheme",
  "http.status_code",
  "http.response.status_code",
  "next.route",
  "next.span_type",
  "error.type",
]);
export const EVENT_ATTRIBUTES = new Set(["exception.type", "exception.escaped"]);
export const DROPPED_BODY = "telemetry_redaction_failed";
const TOKEN_PATTERNS = [
  /\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}/gi,
  /\bsk-[A-Za-z0-9_-]{8,}/g,
  /\bgh[pousr]_[A-Za-z0-9]{20,}/g,
  /\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}/g,
  /\b(password|passwd|secret|token|api[_-]?key)=[^\s&"']+/gi,
];
const SECRET_ENV = /(password|secret|token|key)/i;

// the only resource attributes: from the environment the factory sets, never OTEL_RESOURCE_ATTRIBUTES
const RESOURCE_ENV: Record<string, string> = {
  "service.name": "OTEL_SERVICE_NAME",
  "service.version": "SERVICE_VERSION",
  "deployment.environment.name": "DEPLOYMENT_ENVIRONMENT",
  "agent_factory.factory.id": "AGENT_FACTORY_FACTORY_ID",
  "agent_factory.product.id": "AGENT_FACTORY_PRODUCT_ID",
};

type Env = Record<string, string | undefined>;

/** The app's own secret values: env vars named like one, and the database URL's password. */
export function secretValues(env: Env = process.env): string[] {
  const out = new Set<string>();
  for (const [k, v] of Object.entries(env)) {
    if (v && v.length >= 6 && SECRET_ENV.test(k)) out.add(v);
  }
  const db = /^[a-z+]+:\/\/[^:/@]+:([^@]+)@/.exec(env.DATABASE_URL ?? "");
  if (db?.[1] && db[1].length >= 6) out.add(db[1]);
  return [...out].sort((a, b) => b.length - a.length);
}

let secrets = secretValues();

/** For tests: the secret values to mask. */
export function setSecrets(values: string[]): void {
  secrets = [...values].sort((a, b) => b.length - a.length);
}

export function redactText(s: string): string {
  if (s.length > MAX_VALUE) throw new RedactionError(`value too long to vet (${s.length})`);
  for (const v of secrets) s = s.split(v).join(MASK);
  for (const p of TOKEN_PATTERNS) s = s.replace(p, MASK);
  return s;
}

export type Scalar = string | number | boolean;
export type Value = Scalar | Scalar[];

export function redactValue(v: unknown, key = ""): Value {
  if (typeof v === "boolean" || typeof v === "number") return v;
  if (typeof v === "string") {
    return redactText(v);
  }
  if (Array.isArray(v)) {
    if (v.length > 64) throw new RedactionError(`${key}: too many items to vet`);
    return v.map((x) => {
      if (typeof x === "object" && x !== null) throw new RedactionError(`${key}: nested values`);
      return redactValue(x, key) as Scalar;
    });
  }
  throw new RedactionError(`${key}: a ${typeof v} value is not vetted`);
}

/** Keep declared keys and vet their values before either output. */
export function redactAttributes(
  attrs: Record<string, unknown> | undefined,
  allowed: ReadonlySet<string>,
): Record<string, Value> {
  const out: Record<string, Value> = {};
  for (const [k, v] of Object.entries(attrs ?? {})) {
    if (v === undefined || v === null || !allowed.has(k)) continue;
    out[k] = redactValue(v, k);
  }
  return out;
}

export function resourceAttributes(env: Env = process.env): Record<string, string> {
  const out: Record<string, string> = {};
  for (const [key, name] of Object.entries(RESOURCE_ENV)) {
    const v = env[name];
    if (v) out[key] = redactText(v).slice(0, 200);
  }
  out["service.name"] ??= "app";
  return out;
}
