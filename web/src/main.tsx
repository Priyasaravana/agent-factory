import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { AuthProvider } from "./auth";
import { ThemeProvider } from "./theme";
import { enterScope, scopedHash } from "./scope";
import "./styles.css";

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: 1, queryKeyHashFn: (k) => scopedHash(k) } } });
// the factory this session is about, from the server; a different one than last time clears every cache
fetch("/api/scope", { credentials: "same-origin" })
  .then((r) => (r.ok ? r.json() : null))
  .then((s: { factory_id?: string } | null) => s?.factory_id && enterScope(queryClient, s.factory_id))
  .catch(() => undefined);

ReactDOM.createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <ThemeProvider>
          <AuthProvider>
            <App />
          </AuthProvider>
        </ThemeProvider>
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
);
