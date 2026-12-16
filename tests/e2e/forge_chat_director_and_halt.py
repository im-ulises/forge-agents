"""Real end-to-end run against the deployed stack (real agents; takes minutes, uses subscription quota).
Not part of CI. Needs Playwright and a running controller + gateway; see docs/FORGE_CHAT.md.
"""
import json, os, re, time, urllib.request
from playwright.sync_api import sync_playwright, expect
BASE = "http://127.0.0.1:18791"; CTL = "http://127.0.0.1:18790"
PASSWORD = open(os.path.expanduser("~/forge-agents/chat/initial-password.txt")).read().strip()
ADMIN = open(os.path.expanduser("~/forge-agents/admin.token")).read().strip()
SHOTS = "/tmp/e2e/shots"
log = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)
def ctl(path, data=None):
    req = urllib.request.Request(CTL + path, json.dumps(data).encode() if data is not None else None, {"Authorization": "Bearer " + ADMIN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r: return json.load(r)
def wait(cond, what, timeout=300, every=2):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v: return v
        time.sleep(every)
    raise AssertionError("timeout: " + what)
with sync_playwright() as p:
    b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1440, "height": 900}); page = ctx.new_page()
    errors = []; page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(BASE); page.fill("#password", "bad-password-xyz"); page.click("#login-form button")
    expect(page.locator("#login-error")).to_have_text("Contraseña incorrecta"); log("wrong password message:", page.inner_text("#login-error"))
    page.fill("#password", PASSWORD); page.click("#login-form button"); expect(page.locator("#app")).to_be_visible()

    # --- change director from the UI (owner authorisation + revision) ---
    rev0 = ctl("/api/multi-agent/director")["revision"]
    if page.locator("#panel").is_hidden(): page.click("#info")
    page.select_option("#director-select", "codex"); page.click("#director-form button")
    expect(page.locator("#confirm")).to_be_visible(); page.screenshot(path=f"{SHOTS}/09-director-confirm.png")
    page.click("#confirm-ok")
    d = wait(lambda: (lambda x: x if x["director"] == "codex" else None)(ctl("/api/multi-agent/director")), "director to change", 20)
    assert d["revision"] == rev0 + 1; log("director changed from the UI:", d)
    expect(page.locator(".route b")).to_have_text("Codex", timeout=15000); log("composer now routes to:", page.inner_text("#route"))
    page.select_option("#director-select", "claude"); page.click("#director-form button"); page.click("#confirm-ok")
    d = wait(lambda: (lambda x: x if x["director"] == "claude" else None)(ctl("/api/multi-agent/director")), "director back", 20)
    log("director restored:", d); assert d["revision"] == rev0 + 2
    # agents cannot change it: the only HTTP route is admin-only; the gateway rejects a stale revision
    r = page.evaluate("""fetch('/api/chat/director',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({director:'codex',expected_revision:0})}).then(r=>r.status)""")
    assert r == 409, r; log("stale revision rejected:", r)

    # --- halt a real running mission ---
    page.click("#new-chat") if page.locator("#new-chat").is_visible() else None
    page.fill("#input", "Pide a Codex que ejecute en su shell exactamente: sleep 240; echo HALT-TEST-FINISHED  y que reporte la salida. No delegues a nadie más."); page.click("#send")
    page.wait_for_url(re.compile(r"#/m/chat-")); mission = page.url.split("#/m/")[1]; log("mission:", mission)
    wait(lambda: (lambda x: x if x["state"] == "working" and x["agent"] == "codex" else None)(ctl("/api/multi-agent/missions/" + mission)), "codex to start working", 180, 2)
    expect(page.locator("#halt")).to_be_visible(); page.screenshot(path=f"{SHOTS}/10-working.png")
    page.click("#halt"); expect(page.locator("#confirm")).to_be_visible(); page.click("#confirm-ok")
    h = wait(lambda: (lambda x: x if x["state"] == "halted" else None)(ctl("/api/multi-agent/missions/" + mission)), "mission halted", 60, 2)
    log("halted. jobs:", [(j["agent"], j["status"]) for j in h["jobs"]])
    assert all(j["status"] in ("cancelled", "succeeded", "interrupted") for j in h["jobs"])
    expect(page.locator("#state-chip")).to_contain_text("Detenida", timeout=15000); expect(page.locator("#retry")).to_be_visible()
    page.screenshot(path=f"{SHOTS}/11-halted.png")
    n_jobs = len(h["jobs"]); time.sleep(20)
    assert len(ctl("/api/multi-agent/missions/" + mission)["jobs"]) == n_jobs, "something new started after the halt"
    log("nothing new started after the halt")
    # --- a new message resumes a stopped conversation ---
    page.fill("#input", "Gracias. Responde solo: ok, sin delegar."); page.click("#send")
    wait(lambda: (lambda x: x if x["state"] == "completed" and not x["halted"] else None)(ctl("/api/multi-agent/missions/" + mission)), "conversation resumed", 240, 3)
    log("conversation resumed and answered after the stop")
    print("ERRORS:", errors); b.close()
