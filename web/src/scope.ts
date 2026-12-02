import type { QueryClient, QueryKey } from "@tanstack/react-query";
import { hashKey } from "@tanstack/react-query";

/**
 * Client caches are scoped to one factory (plans/ui-redesign.md, "Factory scope"): the server decides the scope
 * (`GET /api/scope`), every query-cache key is hashed with it, and a change of scope (or signing out) clears the
 * cache, so nothing cached for one factory is ever rendered for another. Browser storage keeps only the id.
 */
const KEY = "af.factory";
let current = "";

/** The cache key's hash, prefixed with the factory id (pure but for the module's current scope). */
export function scopedHash(key: QueryKey, factoryId: string = current): string {
  return hashKey([factoryId, ...key]);
}

/** Set the scope the server answered; clears the cache when it changed (a different factory, or the first load
 * after another factory's session in this browser). Returns whether it cleared. */
export function enterScope(client: QueryClient, factoryId: string): boolean {
  let stored = "";
  try {
    stored = localStorage.getItem(KEY) ?? "";
  } catch {
    /* storage off: per visit only */
  }
  const changed = (current && current !== factoryId) || (stored && stored !== factoryId);
  current = factoryId;
  try {
    localStorage.setItem(KEY, factoryId);
  } catch {
    /* ignore */
  }
  if (changed) client.clear();
  return Boolean(changed);
}

/** Signing out leaves no factory's data behind. */
export function leaveScope(client: QueryClient): void {
  current = "";
  client.clear();
}
