"""The factory UI's own release checks for the redesign, slices 1-3 (docs/planning/plans/ui-redesign.md):

- every page fits a phone (390 px) with no sideways scroll, in light and dark, and reflows at 320 CSS px;
- no page in Simple uses engineering words (the plain-words test: Home, New product, Bring a repository,
  the product page);
- each of those pages has at most one primary action, and on the product page it is the engine's
  (`GET /api/products/{id}/overview` -> `next`);
- the keyboard-only path at 320 CSS px from Home to a product and its primary action (the scripted part of
  the operating-task rehearsal; the seeded incident is added when practice mode can inject one);
- the "Show engineering details" switch reveals detail in place without changing the URL.

Runs against any factory in practice mode (dry-run). Sign-in off (AUTH_MODE=off), or set
FACTORY_ADMIN_PASSWORD to sign in through the gateway first:

    BASE_URL=http://localhost:8080 uv run --with playwright python web/e2e/ui_redesign.py

CHROMIUM_PATH points at a browser when Playwright's own isn't installed. UI_SHOTS (default
ui-redesign-screenshots) receives a screenshot of each page at 390 px and 1440 px, light and dark.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from http.cookiejar import CookieJar

from playwright.sync_api import Page, expect, sync_playwright

BASE = os.environ.get("BASE_URL", "http://localhost:8080").rstrip("/")
USER = os.environ.get("FACTORY_ADMIN_USER", "admin")
PASSWORD = os.environ.get("FACTORY_ADMIN_PASSWORD")
SHOTS = os.environ.get("UI_SHOTS", "ui-redesign-screenshots")
PRODUCT_TITLE = "Kudos board for a distributed engineering and operations team (UI check)"

# rule 2 of the plan: Simple never shows an ADR number, a station handler, a lane, "Level", "pillar" or a
# raw status key; plus the header's old engineering pills (UI-01)
BANNED = [
    (r"\bADR-?\d+", "an ADR number"),
    (r"\blanes?\b", "lane"),
    (r"\bLevel \d\b", "a readiness Level"),
    (r"\bpillars?\b", "pillar"),
    (r"\bblueprints?\b", "blueprint"),
    (r"\bstack packs?\b", "stack pack"),
    (r"\bdry-run\b", "dry-run"),
    (r"\bmodel no auth\b", "model no auth"),
    (r"\breadiness (ready|degraded|failed|unknown)\b", "a readiness pill"),
    (r"\b(awaiting_feedback|awaiting_approval|awaiting_risk_approval|needs_input|paused_limits)\b", "a raw status key"),
    (r"\b[a-z]+_[a-z]+(_[a-z]+)*\b", "a snake_case key"),
]


class Api:
    """The factory's API, signed in like the browser when sign-in is on."""

    def __init__(self) -> None:
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
        if PASSWORD:
            self.call("POST", "/auth/login", {"username": USER, "password": PASSWORD})

    def call(self, method: str, path: str, body: dict | None = None) -> object:
        req = urllib.request.Request(
            BASE + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"content-type": "application/json", "origin": BASE},
        )
        with self.opener.open(req, timeout=30) as r:
            text = r.read().decode()
            return json.loads(text) if text else None


def seed(api: Api) -> str:
    """A delivered product to look at: the newest one, or a new one in practice mode."""
    products = api.call("GET", "/api/products")
    assert isinstance(products, list)
    mine = next((p for p in products if p["title"] == PRODUCT_TITLE), None)
    if mine is None:
        made = api.call(
            "POST",
            "/api/products",
            {"title": PRODUCT_TITLE, "requirements": "Colleagues thank each other; newest thanks first."},
        )
        assert isinstance(made, dict)
        mine = made["product"]
    pid = mine["id"]
    for _ in range(240):
        p = api.call("GET", f"/api/products/{pid}")
        assert isinstance(p, dict)
        if p["changes"] and p["changes"][-1]["status"] in ("awaiting_feedback", "held", "failed"):
            break
        time.sleep(0.5)
    return pid


def open_page(page: Page, path: str) -> None:
    page.goto(BASE + path)
    page.wait_for_load_state("networkidle")
    page.wait_for_timeout(400)


def sideways(page: Page) -> tuple[int, int, list[str]]:
    """(page width, viewport width, what sticks out) — the page must never scroll sideways."""
    return page.evaluate(
        """() => {
          const vw = document.documentElement.clientWidth;
          const out = [];
          for (const el of document.querySelectorAll('body *')) {
            const r = el.getBoundingClientRect();
            if (r.width && r.right > vw + 1) {
              let scroller = el.parentElement, clipped = false;
              while (scroller && scroller !== document.body) {
                const o = getComputedStyle(scroller).overflowX;
                if (o === 'auto' || o === 'scroll' || o === 'hidden' || o === 'clip') { clipped = true; break; }
                scroller = scroller.parentElement;
              }
              if (!clipped) out.push(`${el.tagName.toLowerCase()}${el.id ? '#' + el.id : ''}.${String(el.className).slice(0, 60)} (right ${Math.round(r.right)})`);
            }
          }
          return [document.documentElement.scrollWidth, vw, out.slice(0, 5)];
        }"""
    )


def words_in(page: Page) -> list[str]:
    text = page.evaluate("() => document.body.innerText")
    hits = []
    for pattern, what in BANNED:
        for m in re.finditer(pattern, text):
            hits.append(f"{what}: {m.group(0)!r} in “…{text[max(0, m.start() - 40) : m.end() + 40].strip()}…”")
    return hits


def primaries(page: Page) -> list[str]:
    return page.eval_on_selector_all(
        "[data-primary-action]", "els => els.filter(e => e.offsetParent !== null).map(e => e.dataset.primaryAction)"
    )


def main() -> int:
    os.makedirs(SHOTS, exist_ok=True)
    api = Api()
    pid = seed(api)
    simple_pages = ["/", "/new", "/new/repository", f"/products/{pid}"]
    pages = [*simple_pages, "/outcomes", "/workflows", "/skills", "/integrations", "/settings"]
    failures: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        # sign in once and share the session: sign-in is rate limited per address (S-10)
        state = None
        if PASSWORD:
            signin = browser.new_context()
            signin.request.post(BASE + "/auth/login", data={"username": USER, "password": PASSWORD})
            state = signin.storage_state()
            signin.close()
        for scheme in ("light", "dark"):
            for width in (390, 320, 1440):
                ctx = browser.new_context(
                    viewport={"width": width, "height": 844}, color_scheme=scheme, storage_state=state  # type: ignore[arg-type]
                )
                ctx.add_init_script(
                    f"try {{ localStorage.setItem('factory-theme', '{scheme}'); localStorage.setItem('factory-advanced', '0'); }} catch (e) {{}}"
                )
                page = ctx.new_page()
                errors: list[str] = []
                page.on("pageerror", lambda e, errors=errors: errors.append(str(e)))
                for path in pages:
                    open_page(page, path)
                    name = path.strip("/").replace("/", "-") or "home"
                    name = "product" if name.startswith("products-") else name
                    if width in (390, 1440):
                        page.screenshot(path=f"{SHOTS}/{name}-{width}-{scheme}.png", full_page=True)
                    if width <= 390:
                        doc, vw, out = sideways(page)
                        if doc > vw + 1:
                            failures.append(f"{path} at {width} px ({scheme}) scrolls sideways: {doc} > {vw}; {out}")
                    if path in simple_pages and width == 390 and scheme == "light":
                        failures += [f"{path} in Simple uses {h}" for h in words_in(page)]
                        got = primaries(page)
                        if len(got) > 1:
                            failures.append(f"{path} has {len(got)} primary actions: {got}")
                        if path.startswith("/products/"):
                            ov = api.call("GET", f"/api/products/{pid}/overview")
                            assert isinstance(ov, dict)
                            want = [ov["next"]["kind"]] if ov.get("next") else []
                            if got != want:
                                failures.append(f"the product page's primary action is {got}, the engine's is {want}")
                failures += [f"{scheme} {width}: page error {e}" for e in errors]
                ctx.close()

        # the keyboard-only path at 320 CSS px, in Simple: Home -> the product -> its primary action
        ctx = browser.new_context(viewport={"width": 320, "height": 700}, storage_state=state)  # type: ignore[arg-type]
        page = ctx.new_page()
        open_page(page, "/")

        def tab_to(selector_js: str, limit: int = 80) -> bool:
            for _ in range(limit):
                page.keyboard.press("Tab")
                if page.evaluate(f"() => {{ const a = document.activeElement; return !!a && ({selector_js}); }}"):
                    return True
            return False

        if not tab_to(f"(a.getAttribute('href') || '') === '/products/{pid}'"):
            failures.append("keyboard: the product can't be reached from Home with Tab")
        else:
            page.keyboard.press("Enter")
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(600)
            if not page.get_by_test_id("health-card").is_visible():
                failures.append("keyboard: the product page has no health card")
            if not tab_to("a.hasAttribute('data-primary-action')"):
                failures.append("keyboard: the product's primary action can't be reached with Tab")
            else:
                data = api.call("GET", f"/api/products/{pid}/overview")
                assert isinstance(data, dict)
                next_step = data["next"]
                if next_step["kind"] not in ("resume", "retire"):
                    page.keyboard.press("Enter")
                    target = page.locator(f"#{next_step['panel']}")
                    expect(target).to_be_visible()
                    toggle = target.locator("[data-panel-toggle]")
                    if toggle.count():
                        expect(target).to_have_attribute("data-open", "true")
                        expect(toggle).to_be_focused()
                    else:
                        expect(target).to_be_focused()

        ctx.close()

        # the engineering-details switch: in place, the URL unchanged
        ctx = browser.new_context(viewport={"width": 1280, "height": 900}, storage_state=state)  # type: ignore[arg-type]
        page = ctx.new_page()
        open_page(page, f"/products/{pid}")
        before = page.url
        if page.get_by_text("Blueprint", exact=True).count():
            failures.append("Simple: the product page shows its blueprint")
        page.get_by_role("button", name="User menu").click()
        page.get_by_test_id("advanced-menu-item").click()
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)
        if page.url != before:
            failures.append(f"the engineering-details switch changed the URL: {before} -> {page.url}")
        if not page.get_by_text("Blueprint", exact=True).first.is_visible():
            failures.append("engineering details on: the product page doesn't show its blueprint")
        ctx.close()
        # A web choice waits for configuration and never falls back to an API stack.
        ctx = browser.new_context(storage_state=state)
        page = ctx.new_page()
        delayed_config = []
        page.route("**/api/config", lambda route: delayed_config.append(route))
        page.goto(BASE + "/new?start=web")
        expect(page.get_by_role("heading", name="New product")).to_be_visible()
        create = page.get_by_role("button", name="Create product")
        expect(create).to_be_disabled()
        expect(page.get_by_text("Checking which stacks are available", exact=False)).to_be_visible()
        assert delayed_config
        load_config = delayed_config.pop()
        response = load_config.fetch()
        config = response.json()
        config["stacks"] = [stack for stack in config["stacks"] if stack["builds"] == "service"]
        assert config["stacks"], "requires a configured API stack"
        load_config.fulfill(response=response, json=config)
        expect(page.get_by_text("There is no installed stack", exact=False)).to_be_visible()
        expect(create).to_be_disabled()
        page.get_by_role("radio", name="An API other software calls", exact=False).click()
        expect(create).to_be_enabled()
        ctx.close()

        # The evidence panel mounts only after both the change and its evidence have loaded.
        data = api.call("GET", f"/api/products/{pid}")
        assert isinstance(data, dict) and data["changes"]
        cid = data["product"]["latest_change_id"]
        ctx = browser.new_context(viewport={"width": 320, "height": 700}, storage_state=state)
        ctx.add_init_script("localStorage.setItem('factory-advanced', '0')")
        page = ctx.new_page()
        delayed_change = []
        page.route(f"**/api/changes/{cid}", lambda route: delayed_change.append(route))

        def show_record(route):
            response = route.fetch()
            overview = response.json()
            overview["timeline"] = [{
                "at": overview["health"].get("released_at") or data["product"]["created_at"],
                "kind": "released", "tone": "ok", "title": "A recorded release",
                "detail": "", "change_id": cid, "evidence": "test-record",
            }]
            route.fulfill(response=response, json=overview)

        page.route(f"**/api/products/{pid}/overview", show_record)
        page.goto(BASE + f"/products/{pid}")
        record = page.get_by_role("button", name="See the signed record")
        expect(record).to_be_visible()
        record.focus()
        page.keyboard.press("Enter")
        page.wait_for_timeout(1200)
        assert delayed_change
        delayed_change.pop().continue_()
        evidence = page.get_by_test_id("evidence")
        expect(evidence).to_have_attribute("data-open", "true")
        expect(evidence.locator("[data-panel-toggle]")).to_be_focused()
        ctx.close()

        browser.close()

    for f in failures:
        print("FAIL", f)
    print(f"{'FAILED' if failures else 'PASSED'}: {len(failures)} problem(s); screenshots in {SHOTS}/")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
