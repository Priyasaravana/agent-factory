import { useQuery, useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, type ReactNode } from "react";
import { enterScope, leaveScope } from "./scope";

/** The auth gateway's API (its own service at /auth, not the engine). */
export type Me = {
  username: string;
  role: "admin" | "member";
  disabled: boolean;
  must_change: boolean;
  source?: string; // "local", or "sso:<provider>" (ADR-0052)
};
export type AuthState =
  | { kind: "loading" }
  | { kind: "open" } // no gateway in front (local dev): single user, everything allowed
  | { kind: "signed-out" }
  | { kind: "signed-in"; me: Me };

export async function authFetch<T>(
  path: string,
  init?: RequestInit,
): Promise<T> {
  const res = await fetch(path, {
    ...init,
    credentials: "same-origin",
    headers: { "content-type": "application/json", ...(init?.headers ?? {}) },
  });
  const text = await res.text();
  const body = text ? JSON.parse(text) : null;
  if (!res.ok) {
    const detail = body?.detail;
    const err = new Error(
      typeof detail === "string" ? detail : `request failed (${res.status})`,
    );
    (err as Error & { status?: number }).status = res.status;
    throw err;
  }
  return body as T;
}

/** Whether people sign in on this factory, as the engine says (UI-04); null when the engine can't say. */
async function signInOn(): Promise<boolean | null> {
  try {
    const res = await fetch("/api/health", { credentials: "same-origin" });
    if (!res.ok) return null;
    const body = (await res.json()) as { sign_in?: boolean };
    return typeof body.sign_in === "boolean" ? body.sign_in : null;
  } catch {
    return null;
  }
}

async function loadMe(): Promise<AuthState> {
  // local mode (sign-in off): there is no auth service to ask, so don't (no console error on every page)
  if ((await signInOn()) === false) return { kind: "open" };
  try {
    return { kind: "signed-in", me: await authFetch<Me>("/auth/me") };
  } catch (e) {
    const status = (e as { status?: number }).status;
    if (status === 401) return { kind: "signed-out" };
    return { kind: "open" }; // 404/502: no auth gateway (dev without the auth container)
  }
}

async function readScope(signal: AbortSignal): Promise<string> {
  try {
    const response = await fetch("/api/scope", { credentials: "same-origin", signal });
    if (!response.ok) return "";
    const result = (await response.json()) as { factory_id?: string };
    return result.factory_id ?? "";
  } catch {
    return "";
  }
}

const Ctx = createContext<AuthState>({ kind: "loading" });

export function AuthProvider({ children }: { children: ReactNode }) {
  const qc = useQueryClient();
  const q = useQuery({
    queryKey: ["me"],
    queryFn: async ({ signal }) => {
      const auth = await loadMe();
      if (auth.kind === "signed-out" || (auth.kind === "signed-in" && auth.me.must_change)) {
        if (!signal.aborted) leaveScope(qc);
        return { auth, factoryId: "" };
      }
      const factoryId = await readScope(signal);
      if (!signal.aborted) {
        if (factoryId) enterScope(qc, factoryId);
        else leaveScope(qc);
      }
      return { auth, factoryId };
    },
    staleTime: 60_000,
    retry: false,
  });
  useEffect(() => {
    const again = () => qc.invalidateQueries({ queryKey: ["me"] });
    window.addEventListener("factory-auth-changed", again);
    return () => window.removeEventListener("factory-auth-changed", again);
  }, [qc]);
  return (
    <Ctx.Provider key={q.data?.factoryId} value={q.data?.auth ?? { kind: "loading" }}>
      {children}
    </Ctx.Provider>
  );
}

export function useAuth(): AuthState {
  return useContext(Ctx);
}

/** Admin in gateway mode; everyone in open (single-user) mode. */
export function useIsAdmin(): boolean {
  const a = useAuth();
  return a.kind === "open" || (a.kind === "signed-in" && a.me.role === "admin");
}

export function useSignOut() {
  const qc = useQueryClient();
  return async () => {
    await authFetch("/auth/logout", { method: "POST" }).catch(() => undefined);
    await qc.cancelQueries({ queryKey: ["me"] });
    leaveScope(qc);
    qc.setQueryData(["me"], { auth: { kind: "signed-out" }, factoryId: "" });
  };
}
