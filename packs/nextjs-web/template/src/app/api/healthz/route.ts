import { count, started } from "@/modules/metrics";

export const dynamic = "force-dynamic";

// Liveness: the process answers.
export function GET(): Response {
  const since = started();
  count("/api/healthz", 200, "GET", since);
  return Response.json({ status: "ok" });
}
