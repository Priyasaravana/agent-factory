"""End-to-end smoke test of the whole stack in dry-run (no model usage).

Runs in CI after `docker compose up` (see .github/workflows/ci.yml, job `e2e`) and
locally against any running factory:

    BASE_URL=http://localhost:8080 FACTORY_ADMIN_PASSWORD=... \\
      uv run --with playwright python web/e2e/smoke.py

Covers the path every change must keep working: sign-in through the auth gateway,
readiness, creating a product from its own page, the product page's health card, timeline and next
step, the station timeline to delivery, feedback starting a
second iteration, the Outcomes page, archiving, and no errors in the browser console.
"""

from __future__ import annotations

import os
import re
import sys
import time

from playwright.sync_api import expect, sync_playwright

BASE = os.environ.get("BASE_URL", "http://localhost:8080")
USER = os.environ.get("FACTORY_ADMIN_USER", "admin")
PASSWORD = os.environ["FACTORY_ADMIN_PASSWORD"]
SHOTS = os.environ.get("SMOKE_SCREENSHOTS", "smoke-screenshots")
DELIVERED = "delivered · awaiting feedback"


def _cookie_listener() -> dict:
    """A tiny local web server that records the Cookie header of each path it is asked for."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            seen[self.path] = self.headers.get("Cookie") or ""
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<p>stand-in app</p>")

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("0.0.0.0", 0), Handler)  # noqa: S104 - both localhost and 127.0.0.1, this test only
    threading.Thread(target=server.serve_forever, daemon=True).start()
    seen["port"] = server.server_address[1]
    return seen


def main() -> int:
    os.makedirs(SHOTS, exist_ok=True)
    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        # one context for every tab, so the second tab below shares the signed-in session
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.on(
            "console",
            lambda m: m.type == "error" and "401" not in m.text and errors.append(f"console: {m.text}"),
        )
        # the console only says "status of 500"; record which request it was
        page.on(
            "response",
            lambda r: r.status >= 500 and errors.append(f"server {r.status}: {r.request.method} {r.url}"),
        )
        try:
            step("sign in")
            page.goto(BASE + "/")
            page.get_by_label("Username").fill(USER)
            page.get_by_label("Password").fill(PASSWORD)
            page.get_by_role("button", name="Sign in").click()
            # signed in: the shell is up. An empty factory opens on the guided first start (UI-14) and one with
            # products on Home; "Home" alone only matched while the product list was still loading.
            expect(page.get_by_role("navigation", name="Main")).to_be_visible(timeout=20_000)
            first_page = re.compile(r"^(Home|What should the factory build first\?)$")
            expect(page.get_by_role("heading", level=1, name=first_page)).to_be_visible(timeout=20_000)

            step("the session cookie stays on the UI's site (S-04)")
            # A stand-in for a generated app, listening on this machine. Apps are served on 127.0.0.1,
            # the UI on localhost: the same listener is asked both ways, in the signed-in browser.
            seen = _cookie_listener()
            port = seen["port"]
            if "://localhost" in BASE:
                other = context.new_page()
                other.goto(f"http://localhost:{port}/as-the-ui-host")
                other.goto(f"http://127.0.0.1:{port}/as-an-app")
                other.goto(BASE.replace("localhost", "127.0.0.1") + "/products")
                assert other.url.startswith(BASE), f"the UI on 127.0.0.1 is sent to localhost, got {other.url}"
                other.close()
                control, app = seen["/as-the-ui-host"], seen["/as-an-app"]
                assert "factory_session=" in control, "control: a listener on the UI's host does get the cookie"
                assert "factory_session" not in app, f"an app on 127.0.0.1 must get no factory cookie, got {app!r}"
                assert context.cookies(f"http://127.0.0.1:{port}") == [], "no cookie is stored for the apps' host"

            step("readiness")
            page.goto(BASE + "/integrations")
            expect(page.get_by_role("heading", name=re.compile("Readiness"))).to_be_visible()
            page.get_by_role("button", name=re.compile("Check now")).click()
            expect(page.locator("[data-testid^=preflight-]").first).to_contain_text("Free app port")

            step("product → delivered")
            title = f"Smoke {int(time.time())}"
            page.goto(BASE + "/new")
            page.get_by_role("radio", name=re.compile("An API other software calls")).click()
            page.get_by_label("Name").fill(title)
            page.get_by_label("What should it do?").fill("A tiny API with GET /ping returning a counter that increments.")
            expect(page.get_by_test_id("estimate")).to_be_visible()  # the engine's estimate under Create (UI-14)
            page.get_by_role("button", name=re.compile("Create product")).click()
            expect(page.get_by_role("heading", name="Iteration 1")).to_be_visible(timeout=20_000)
            expect(page.get_by_text(DELIVERED).first).to_be_visible(timeout=120_000)
            expect(page.locator(".strip")).to_contain_text("Quality gate")
            # panels start closed (one-line summaries); the activity log shows the readiness decision
            page.locator("#activity [data-panel-toggle]").click()
            expect(page.get_by_test_id("activity-log")).to_contain_text(re.compile(r"agent readiness: Level 3"))
            page.screenshot(path=f"{SHOTS}/delivered.png", full_page=True)

            step("the product page: health, what changed, one next step (ui-redesign slice 3)")
            expect(page.get_by_test_id("health-card")).to_contain_text("Is it healthy?")
            expect(page.get_by_test_id("timeline")).to_contain_text("What changed?")
            expect(page.get_by_test_id("whats-next")).to_be_visible()

            step("evidence: sealed, intact, downloadable (with engineering details on)")
            # Simple keeps what a person acts on and points to the details switch (UX-26, ui-redesign rule 4)
            expect(page.get_by_test_id("more-in-advanced")).to_contain_text("signed record")
            url = page.url
            page.get_by_role("button", name="User menu").click()
            page.get_by_test_id("advanced-menu-item").click()
            page.keyboard.press("Escape")
            assert page.url == url, f"the details switch must not change the URL: {page.url}"
            ev = page.get_by_test_id("evidence")
            expect(ev).to_contain_text("intact", timeout=30_000)
            ev.locator("[data-panel-toggle]").click()
            with page.expect_download() as dl:
                ev.get_by_role("button", name=re.compile("Download bundle")).click()
            assert dl.value.suggested_filename.startswith("evidence-"), dl.value.suggested_filename
            page.get_by_role("button", name="User menu").click()
            page.get_by_test_id("advanced-menu-item").click()
            page.keyboard.press("Escape")
            expect(page.get_by_test_id("evidence")).to_have_count(0)

            step("next iteration card (free text, the engine picks the kind) → iteration 2")
            card = page.get_by_test_id("next-iteration")
            expect(card).to_be_visible(timeout=20_000)  # shown once the product page sees the delivery
            start = card.get_by_test_id("start-next-iteration")
            expect(start).to_be_disabled()  # nothing ticked, nothing described
            card.get_by_role("textbox").fill("Add a reset endpoint")
            expect(card.get_by_test_id("next-kind")).to_contain_text("feature")
            start.click()
            expect(page.get_by_role("tab", name="iteration 2")).to_be_visible(timeout=20_000)
            expect(page.get_by_text(DELIVERED).first).to_be_visible(timeout=120_000)

            step("outcomes")
            page.get_by_role("link", name="Insights").click()
            expect(page.get_by_role("heading", name="Insights")).to_be_visible()
            expect(page.get_by_test_id("headline")).to_contain_text("Time to deliver a change")
            expect(page.get_by_test_id("waiting")).to_contain_text("Nobody is blocking")
            expect(page.get_by_test_id("kpis")).to_have_count(0)
            page.get_by_role("button", name="User menu").click()
            page.get_by_test_id("advanced-menu-item").click()
            page.keyboard.press("Escape")
            kpis = page.get_by_test_id("kpis")
            expect(kpis).to_contain_text("Deliveries")
            # two delivered iterations, no unplanned human help
            expect(kpis.get_by_text("100%").first).to_be_visible()
            quality = page.get_by_test_id("quality")
            expect(quality).to_contain_text("uncovered")  # pillars with no signals are never shown as 100%
            expect(quality.get_by_test_id("quality-by-app")).to_contain_text(title)
            page.screenshot(path=f"{SHOTS}/outcomes.png", full_page=True)
            page.get_by_role("button", name="User menu").click()
            page.get_by_test_id("advanced-menu-item").click()
            page.keyboard.press("Escape")
            page.go_back()

            step("running it (J4): the watch, backups and upkeep panel")
            running = page.get_by_test_id("operations")
            expect(running).to_contain_text("Running it")
            page.screenshot(path=f"{SHOTS}/running-it.png", full_page=True)

            step("retire (J5): a delivered product is retired, not archived")
            page.get_by_test_id("more-menu").click()  # Retire lives under More (UI-22)
            page.get_by_test_id("retire").click()
            page.get_by_role("textbox", name="Why is it being retired?").fill("Replaced by the next version")
            page.get_by_test_id("retire-confirm").fill(title)
            page.get_by_test_id("retire-go").click()
            # dry-run has no database to export: the retirement stops at the export, and is continued
            # without it (a person's explicit choice, which the sealed record states)
            record = page.get_by_test_id("decommission-record")
            without = page.get_by_role("checkbox", name=re.compile("without the final data export"))
            expect(record.or_(without).first).to_be_visible(timeout=60_000)
            if without.is_visible():
                without.check()
                page.get_by_test_id("retire-confirm").fill(title)
                page.get_by_test_id("retire-go").click()
            expect(page.get_by_test_id("retired")).to_contain_text("Retired", timeout=60_000)
            expect(record).to_contain_text("sealed and intact", timeout=30_000)
            toggle = page.locator("#history [data-panel-toggle]")
            if toggle.get_attribute("aria-expanded") != "true":
                toggle.click()
            expect(page.get_by_test_id("history")).to_contain_text("Product decommissioned")
            page.screenshot(path=f"{SHOTS}/retired.png", full_page=True)
        except Exception:
            page.screenshot(path=f"{SHOTS}/failure.png", full_page=True)
            raise
        finally:
            browser.close()
    if errors:
        print("browser errors:\n  " + "\n  ".join(errors))
        return 1
    print("smoke: OK")
    return 0


def step(name: str) -> None:
    print(f"== {name}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
