import { dbReady } from "@/lib/db";
import { logger } from "@/modules/logging";
import { count, started } from "@/modules/metrics";

export const dynamic = "force-dynamic";

// Readiness: dependencies (the database, when configured) answer.
export async function GET(): Promise<Response> {
  const since = started();
  const ok = await dbReady();
  const status = ok ? 200 : 503;
  if (!ok) logger.warn({ check: "database" }, "not ready");
  count("/api/readyz", status, "GET", since);
  return Response.json({ status: ok ? "ready" : "not ready" }, { status });
}
