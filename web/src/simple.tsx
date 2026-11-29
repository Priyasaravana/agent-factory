import { createContext, useContext, useState, type ReactNode } from "react";

/**
 * Simple or Advanced (ui-redesign.md, rule 4): one per-person switch, "Show engineering details", kept in
 * the browser for v0.1.0. Simple is the default: plain words, one primary action per page. Advanced
 * reveals the extra panels in place; links and URLs don't change, and nothing a person must act on is
 * ever only in Advanced.
 */
const KEY = "factory-advanced";
const LEGACY = "product-view"; // the product page's own Overview / Advanced tabs before the redesign

function read(): boolean {
  try {
    const v = localStorage.getItem(KEY);
    if (v !== null) return v === "1";
    return localStorage.getItem(LEGACY) === "advanced";
  } catch {
    return false; // storage blocked: Simple, and the switch still works for this visit
  }
}

const Ctx = createContext<{ advanced: boolean; setAdvanced: (v: boolean) => void }>({
  advanced: false,
  setAdvanced: () => {},
});

export function SimpleProvider({ children }: { children: ReactNode }) {
  const [advanced, set] = useState<boolean>(read);
  const setAdvanced = (v: boolean) => {
    set(v);
    try {
      localStorage.setItem(KEY, v ? "1" : "0");
    } catch {
      /* private window: remembered for this visit only */
    }
  };
  return <Ctx.Provider value={{ advanced, setAdvanced }}>{children}</Ctx.Provider>;
}

export const useAdvanced = () => useContext(Ctx);

/** Shown only with engineering details on. */
export function Advanced({ children }: { children: ReactNode }) {
  return useAdvanced().advanced ? <>{children}</> : null;
}
