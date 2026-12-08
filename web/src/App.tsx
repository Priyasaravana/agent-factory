import { useQuery } from "@tanstack/react-query";
import {
  BellRing, Boxes, ChevronsUpDown, CircleHelp, Command as CommandIcon, Factory, Gauge, Home, KeyRound, LogOut, Menu,
  Monitor, Moon, Plug, Settings2, SlidersHorizontal, Sparkles, Sun, Users, X,
} from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { Navigate, NavLink, Route, Routes, useLocation, useParams, useSearchParams } from "react-router-dom";
import { Toaster } from "sonner";
import { api, unwrap } from "./api/client";
import { useAuth, useIsAdmin, useSignOut } from "./auth";
import CommandPalette, { useCommandPalette } from "./components/CommandPalette";
import ErrorBoundary from "./components/ErrorBoundary";
import { useAttention } from "./components/NeedsYou";
import { Button } from "./components/ui/button";
import {
  DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger,
} from "./components/ui/dropdown-menu";
import { Tip, TooltipProvider } from "./components/ui/tooltip";
import { cn } from "./lib/utils";
import AccountPage, { ChangePassword } from "./pages/AccountPage";
import AdminPage from "./pages/AdminPage";
import HomePage from "./pages/HomePage";
import IntegrationsPage from "./pages/IntegrationsPage";
import LoginPage from "./pages/LoginPage";
import NewProductPage from "./pages/NewProductPage";
import OutcomesPage from "./pages/OutcomesPage";
import SettingsPage from "./pages/SettingsPage";
import ProductPage from "./pages/ProductPage";
import SkillsPage from "./pages/SkillsPage";
import WorkflowEditPage from "./pages/WorkflowEditPage";
import WorkflowPage from "./pages/WorkflowPage";
import WorkflowsPage from "./pages/WorkflowsPage";
import { SimpleProvider, useAdvanced } from "./simple";
import { useTheme, type Theme } from "./theme";

export default function App() {
  const auth = useAuth();
  if (auth.kind === "loading")
    return (
      <div className="grid h-full place-items-center text-muted-foreground">
        <Factory className="size-6 animate-pulse" />
      </div>
    );
  if (auth.kind === "signed-out") return <LoginPage />;
  if (auth.kind === "signed-in" && auth.me.must_change)
    return (
      <div className="grid min-h-full place-items-center p-4">
        <div className="w-full max-w-md">
          <ChangePassword forced />
        </div>
      </div>
    );
  return (
    <SimpleProvider>
      <TooltipProvider>
        <Shell />
        <Toaster theme="system" richColors position="bottom-right" />
      </TooltipProvider>
    </SimpleProvider>
  );
}

type NavItem = { to: string; label: string; icon: ReactNode; end?: boolean };

export function useHealth() {
  return useQuery({ queryKey: ["health"], queryFn: () => unwrap(api.GET("/api/health")), refetchInterval: 10_000 });
}

function NavGroup({ label, items, onNavigate }: { label: string; items: NavItem[]; onNavigate?: () => void }) {
  return (
    <div className="grid gap-0.5" role="group" aria-label={label}>
      <div className="px-2.5 pb-1 pt-3 text-xs font-medium text-muted-foreground">{label}</div>
      {items.map((i) => (
        <NavLink
          key={i.to}
          to={i.to}
          end={i.end}
          onClick={onNavigate}
          className={({ isActive }) =>
            cn(
              "flex items-center gap-2.5 rounded-lg px-2.5 py-2 text-sm font-medium text-muted-foreground no-underline transition hover:bg-muted hover:text-foreground hover:no-underline [&_svg]:size-4",
              isActive && "bg-accent text-accent-foreground",
            )
          }
        >
          {i.icon}
          {i.label}
        </NavLink>
      ))}
    </div>
  );
}

/**
 * Two groups (UI-02): Work for everyone, Factory for admins only (those pages are admin work already,
 * tests/test_access.py). In local mode the single user is the admin.
 */
function Sidebar({ onNavigate }: { onNavigate?: () => void }) {
  const auth = useAuth();
  const isAdmin = useIsAdmin();
  const work: NavItem[] = [
    { to: "/", label: "Home", icon: <Home />, end: true },
    { to: "/outcomes", label: "Insights", icon: <Gauge /> },
  ];
  const factory: NavItem[] = [
    { to: "/workflows", label: "Workflows", icon: <Boxes /> },
    { to: "/skills", label: "Skills", icon: <Sparkles /> },
    { to: "/integrations", label: "Integrations", icon: <Plug /> },
    { to: "/settings", label: "Settings", icon: <Settings2 /> },
  ];
  // People is the sign-in service's admin page: there is nobody to manage in local mode (UI-03)
  if (auth.kind === "signed-in") factory.push({ to: "/admin", label: "People", icon: <Users /> });
  return (
    <nav className="flex h-full flex-col gap-1 p-3" aria-label="Main">
      <NavLink
        to="/"
        onClick={onNavigate}
        aria-label="Agent Software Factory: home"
        className="mb-1 flex items-center gap-2.5 rounded-lg px-2 py-1 text-foreground no-underline hover:bg-muted/60 hover:no-underline"
        data-testid="home-link"
      >
        <span className="grid size-7 shrink-0 place-items-center rounded-lg bg-primary text-primary-foreground">
          <Factory className="size-4" />
        </span>
        <span className="truncate text-sm font-semibold">Software Factory</span>
      </NavLink>
      <NavGroup label="Work" items={work} onNavigate={onNavigate} />
      {isAdmin && <NavGroup label="Factory" items={factory} onNavigate={onNavigate} />}
      <div className="mt-auto">
        <UserMenu />
      </div>
    </nav>
  );
}

function ThemeItems() {
  const { theme, setTheme } = useTheme();
  const opts: [Theme, string, ReactNode][] = [
    ["system", "Match my device", <Monitor key="s" />],
    ["light", "Light", <Sun key="l" />],
    ["dark", "Dark", <Moon key="d" />],
  ];
  return (
    <>
      <DropdownMenuLabel>Appearance</DropdownMenuLabel>
      {opts.map(([t, label, icon]) => (
        <DropdownMenuItem key={t} onSelect={() => setTheme(t)} className={cn(theme === t && "text-primary")}>
          {icon} {label}
        </DropdownMenuItem>
      ))}
    </>
  );
}

/** The per-person "Show engineering details" switch (rule 4). */
export function AdvancedSwitch({ className }: { className?: string }) {
  const { advanced, setAdvanced } = useAdvanced();
  return (
    <label
      className={cn("flex cursor-pointer items-center gap-2 text-sm font-normal", className)}
      data-testid="advanced-switch"
    >
      <input
        type="checkbox"
        role="switch"
        aria-checked={advanced}
        checked={advanced}
        onChange={(e) => setAdvanced(e.target.checked)}
      />
      Show engineering details
    </label>
  );
}

function UserMenu() {
  const auth = useAuth();
  const signOut = useSignOut();
  const { advanced, setAdvanced } = useAdvanced();
  const local = auth.kind !== "signed-in";
  const name = auth.kind === "signed-in" ? auth.me.username : "You";
  const role = auth.kind === "signed-in" ? (auth.me.role === "admin" ? "Admin" : "Member") : "This computer";
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <button
          className="mt-2 flex w-full items-center gap-2.5 rounded-lg border bg-card px-2.5 py-2 text-left text-foreground shadow-none hover:bg-muted hover:brightness-100"
          aria-label="User menu"
        >
          <span className="grid size-7 place-items-center rounded-full bg-primary/15 text-xs font-semibold uppercase text-primary">
            {local ? name.slice(0, 1) : name.slice(0, 2)}
          </span>
          <span className="min-w-0 flex-1 leading-tight">
            <span className="block truncate text-sm font-medium">{name}</span>
            <span className="block text-xs text-muted-foreground">{role}</span>
          </span>
          <ChevronsUpDown className="size-4 text-muted-foreground" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent side="top" align="start" className="w-64">
        {!local && (
          <>
            <DropdownMenuItem asChild>
              <NavLink to="/account" className="text-foreground no-underline hover:no-underline">
                <KeyRound /> Account
              </NavLink>
            </DropdownMenuItem>
            <DropdownMenuSeparator />
          </>
        )}
        <DropdownMenuItem
          onSelect={(e) => {
            e.preventDefault();
            setAdvanced(!advanced);
          }}
          data-testid="advanced-menu-item"
        >
          <SlidersHorizontal />
          <span className="flex-1">Show engineering details</span>
          <span className={cn("text-xs", advanced ? "text-primary" : "text-muted-foreground")}>{advanced ? "On" : "Off"}</span>
        </DropdownMenuItem>
        <DropdownMenuSeparator />
        <ThemeItems />
        <DropdownMenuSeparator />
        <DropdownMenuItem asChild>
          <a href="/api/docs" target="_blank" rel="noreferrer" className="text-foreground no-underline hover:no-underline">
            <CircleHelp /> Help: API reference
          </a>
        </DropdownMenuItem>
        {!local && (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuItem onSelect={() => void signOut()}>
              <LogOut /> Sign out
            </DropdownMenuItem>
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** How many things wait on a person, across every live product; opens the first one. */
function AttentionChip() {
  const q = useAttention();
  const items = q.data ?? [];
  if (!items.length) return null;
  const first = items[0];
  return (
    <Tip label={`${first.product_title}: ${first.title}${items.length > 1 ? ` (+${items.length - 1} more)` : ""}`} side="bottom">
      <NavLink to={`/products/${first.product_id}`} className="pill warn clickable no-underline hover:no-underline" data-testid="attention-chip">
        <BellRing />
        {items.length} waiting
      </NavLink>
    </Tip>
  );
}

/** One health dot instead of five status pills (UI-01); the words come from the engine. */
function HealthDot() {
  const h = useHealth().data;
  const isAdmin = useIsAdmin();
  const { advanced } = useAdvanced();
  if (!h)
    return (
      <span className="pill bad" data-testid="health-dot">
        <span className="size-2 rounded-full bg-current" aria-hidden /> The factory isn't answering
      </span>
    );
  const s = h.summary ?? { state: "ready", text: "Ready", problems: [] };
  const tone = s.state === "ready" ? "ok" : s.state === "blocked" ? "bad" : "warn";
  const problems = s.problems ?? [];
  const tip = problems.length ? problems.join(" ") : "Everything a new product needs is ready.";
  const dot = (
    <>
      <span className="size-2 rounded-full bg-current" aria-hidden />
      {s.text}
      {advanced && <span className="text-muted-foreground">· {h.active_changes} running</span>}
    </>
  );
  return (
    <Tip label={tip} side="bottom">
      {isAdmin ? (
        <NavLink to="/integrations" className={cn("pill clickable no-underline hover:no-underline", tone)} data-testid="health-dot">
          {dot}
        </NavLink>
      ) : (
        <span className={cn("pill", tone)} data-testid="health-dot" tabIndex={0}>
          {dot}
        </span>
      )}
    </Tip>
  );
}

/** Practice mode in plain words (UI-01, user-journeys A6): nothing real happens until the factory goes live. */
function PracticeBanner() {
  const h = useHealth().data;
  if (!h || h.mode === "live") return null;
  return (
    <div className="border-b border-info/30 bg-info/10 px-4 py-2 text-sm md:px-8" role="status" data-testid="practice-banner">
      <strong className="font-semibold">Practice mode.</strong>{" "}
      <span className="text-muted-foreground">Agents are simulated: nothing is built, deployed or charged.</span>{" "}
      <a href="https://github.com/Priyasaravana/agent-factory#going-live" target="_blank" rel="noreferrer">
        How to go live
      </a>
    </div>
  );
}

/** `?view=advanced` links from before the switch (the product page's old tabs) turn the switch on once. */
function LegacyViewParam() {
  const [params, setParams] = useSearchParams();
  const { setAdvanced } = useAdvanced();
  useEffect(() => {
    if (params.get("view") === "advanced") {
      setAdvanced(true);
      params.delete("view");
      setParams(params, { replace: true });
    }
  }, [params, setParams, setAdvanced]);
  return null;
}

function Shell() {
  const location = useLocation();
  const palette = useCommandPalette();
  const [mobileNav, setMobileNav] = useState(false);
  return (
    <div className="flex min-h-full">
      <LegacyViewParam />
      <a href="#main" className="sr-only focus:not-sr-only focus:fixed focus:left-2 focus:top-2 focus:z-50 focus:rounded focus:bg-card focus:px-3 focus:py-2">
        Skip to content
      </a>
      <aside className="sticky top-0 hidden h-screen w-56 shrink-0 border-r bg-card/40 backdrop-blur md:block">
        <Sidebar />
      </aside>
      {mobileNav && (
        <div className="fixed inset-0 z-40 md:hidden">
          <div className="absolute inset-0 bg-black/50" onClick={() => setMobileNav(false)} />
          <aside className="absolute inset-y-0 left-0 w-64 max-w-[85vw] border-r bg-card">
            <Button variant="ghost" size="icon" className="absolute right-2 top-2" onClick={() => setMobileNav(false)} aria-label="Close menu">
              <X />
            </Button>
            <Sidebar onNavigate={() => setMobileNav(false)} />
          </aside>
        </div>
      )}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="sticky top-0 z-30 flex h-14 items-center gap-2 border-b bg-background/80 px-3 backdrop-blur-md md:px-6">
          <Button variant="ghost" size="icon" className="md:hidden" onClick={() => setMobileNav(true)} aria-label="Open menu">
            <Menu />
          </Button>
          <button
            onClick={() => palette.setOpen(true)}
            className="flex h-9 min-w-0 max-w-sm flex-1 items-center gap-2 rounded-lg border bg-card px-3 text-left text-sm font-normal text-muted-foreground shadow-none hover:bg-muted hover:brightness-100"
            aria-label="Search or jump to"
          >
            <CommandIcon className="size-4 shrink-0" />
            <span className="truncate">Search or jump to…</span>
            <kbd className="ml-auto hidden rounded border bg-muted px-1.5 font-mono text-xs sm:inline">⌘K</kbd>
          </button>
          <div className="ml-auto flex shrink-0 items-center gap-1.5">
            <AttentionChip />
            <HealthDot />
          </div>
        </header>
        <PracticeBanner />
        <main id="main" className="mx-auto w-full max-w-6xl flex-1 px-4 py-6 md:px-8">
          <ErrorBoundary resetKey={location.pathname}>
            <Routes>
              <Route path="/" element={<HomePage />} />
              <Route path="/new" element={<NewProductPage />} />
              <Route path="/new/repository" element={<NewProductPage repository />} />
              <Route path="/products/:productId" element={<ProductPage />} />
              <Route path="/orders/:productId" element={<LegacyProductLink />} />
              <Route path="/outcomes" element={<OutcomesPage />} />
              <Route path="/workflows" element={<WorkflowsPage />} />
              <Route path="/workflows/:workflowId" element={<WorkflowPage />} />
              <Route path="/workflows/:workflowId/edit" element={<WorkflowEditPage />} />
              <Route path="/skills" element={<SkillsPage />} />
              <Route path="/integrations" element={<IntegrationsPage />} />
              <Route path="/settings" element={<SettingsPage />} />
              <Route path="/account" element={<AccountPage />} />
              <Route path="/admin" element={<AdminPage />} />
              <Route path="/line" element={<Navigate to="/workflows" replace />} />
            </Routes>
          </ErrorBoundary>
        </main>
      </div>
      <CommandPalette open={palette.open} setOpen={palette.setOpen} />
    </div>
  );
}

/** Links from before the rename (ADR-0029): /orders/<id> is now /products/<id>. Kept for v0.1.0 (UI-05, Saravana's call). */
function LegacyProductLink() {
  const { productId = "" } = useParams();
  return <Navigate to={`/products/${productId}`} replace />;
}
