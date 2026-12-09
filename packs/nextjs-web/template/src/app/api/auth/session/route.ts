import { auth, userFrom } from "@/modules/auth";
import { count, started } from "@/modules/metrics";

export const dynamic = "force-dynamic";

// Who is signed in: {"enabled": false} when the app has no sign-in, else the user or null.
export async function GET(request: Request): Promise<Response> {
  const since = started();
  const body = { enabled: auth().enabled, user: await userFrom(request) };
  count("/api/auth/session", 200, request.method, since);
  return Response.json(body);
}
