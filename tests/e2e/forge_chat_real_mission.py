"""Real end-to-end run against the deployed stack (real agents; takes minutes, uses subscription quota).
Not part of CI. Needs Playwright and a running controller + gateway; see docs/FORGE_CHAT.md.
"""
import json, os, re, sys, time, urllib.request
from playwright.sync_api import sync_playwright, expect

BASE = os.environ.get("CHAT_URL", "http://127.0.0.1:18791")
PASSWORD = open(os.path.expanduser("~/forge-agents/chat/initial-password.txt")).read().strip()
ADMIN = open(os.path.expanduser("~/forge-agents/admin.token")).read().strip()   # used ONLY by the test to verify the controller
CTL = "http://127.0.0.1:18790"
SHOTS = "/tmp/e2e/shots"; os.makedirs(SHOTS, exist_ok=True)
PROMPT = ("Construye una landing page, delega la programación a Codex, pide a Grok que revise y entrégame el resultado. "
          "Detalles: página estática de una sola pantalla para «Forge Link» (HTML+CSS en un único index.html, sin dependencias) en el "
          "workspace ~/forge-agents/workspace, en la rama agent-work/landing creada desde origin/main; Codex debe hacer commit y push de "
          "esa rama; Grok debe revisar ese commit y responder APPROVE o REQUEST_CHANGES con motivos; al final dame el resumen con el hash del commit y la rama.")
log = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)

def ctl(path, data=None):
    req = urllib.request.Request(CTL + path, json.dumps(data).encode() if data is not None else None,
                                 {"Authorization": "Bearer " + ADMIN, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r: return json.load(r)

def wait(cond, what, timeout=900, every=3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        v = cond()
        if v: return v
        time.sleep(every)
    raise AssertionError("timeout waiting for " + what)

observed = []
with sync_playwright() as p:
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

    # 1. open + authenticate
    page.goto(BASE); expect(page.locator("#login")).to_be_visible()
    page.fill("#password", "wrong-password-123"); page.click("#login-form button")
    expect(page.locator("#login-error")).to_be_visible(); log("wrong password rejected:", page.inner_text("#login-error"))
    page.fill("#password", PASSWORD); page.click("#login-form button")
    expect(page.locator("#app")).to_be_visible(); log("logged in")
    expect(page.locator(".welcome")).to_be_visible()
    state = page.evaluate("fetch('/api/chat/state').then(r=>r.json())")
    log("overview:", json.dumps(state)); assert state["director"] == "claude"
    cookies = {c["name"]: c for c in ctx.cookies()}
    assert cookies["forge_chat_session"]["httpOnly"], "session cookie must be HttpOnly"
    assert "token" not in page.content().lower() or ADMIN not in page.content()
    assert ADMIN not in json.dumps(page.evaluate("Object.keys(localStorage).concat(Object.keys(sessionStorage))"))
    page.screenshot(path=f"{SHOTS}/01-welcome.png")

    # 2. create a real mission from the chat
    page.fill("#input", PROMPT); page.click("#send")
    page.wait_for_url(re.compile(r"#/m/chat-"), timeout=30000)
    mission = page.url.split("#/m/")[1]; log("mission:", mission)
    expect(page.locator(".msg.owner").first).to_be_visible()
    page.screenshot(path=f"{SHOTS}/02-sent.png")

    # 3. the controller really has it
    detail = wait(lambda: ctl("/api/multi-agent/missions/" + mission), "controller to hold the mission", 30)
    assert detail["messages"][0]["author"] == "owner" and detail["messages"][0]["to"] == ["claude"], detail["messages"][0]
    log("controller received the owner command for the director:", detail["messages"][0]["to"])

    # 4. observe real activity + a real delegation in the UI
    def snapshot():
        d = ctl("/api/multi-agent/missions/" + mission)
        tag = (d["state"], d.get("agent"))
        if not observed or observed[-1] != tag: observed.append(tag); log("state:", tag)
        return d
    wait(lambda: snapshot()["state"] in ("thinking", "working"), "agents to start", 120, 2)
    expect(page.locator(".typing")).to_be_visible(timeout=20000)
    log("UI shows live activity:", page.inner_text(".typing"))
    page.screenshot(path=f"{SHOTS}/03-thinking.png")
    expect(page.locator(".delegation").first).to_be_visible(timeout=240000)
    log("UI shows a real delegation card:", page.inner_text(".delegation summary").strip())
    page.screenshot(path=f"{SHOTS}/04-delegation.png")

    # 5. reload without losing history
    before = page.locator(".msg").count()
    page.reload(); expect(page.locator("#app")).to_be_visible(); expect(page.locator(".msg").first).to_be_visible(timeout=15000)
    after = page.locator(".msg").count(); log("messages before/after reload:", before, after); assert after >= before
    assert page.url.endswith(mission)
    expect(page.locator(f".mission[aria-current='page']")).to_be_visible()

    # 6. wait for completion and check the result panel
    def done():
        d = snapshot(); return d if d["state"] in ("completed", "failed", "interrupted", "halted") else None
    final = wait(done, "mission to finish", 1500, 5)
    log("final state:", final["state"], "| jobs:", [(j["agent"], j["role"], j["status"]) for j in final["jobs"]])
    assert final["state"] == "completed", final["state"]
    agents_seen = {j["agent"] for j in final["jobs"]}; assert {"claude", "codex", "grok"} <= agents_seen, agents_seen
    page.wait_for_timeout(3500)
    if page.locator("#panel").is_hidden(): page.click("#info")
    expect(page.locator(".final")).to_be_visible(timeout=15000)
    page.screenshot(path=f"{SHOTS}/05-final-desktop.png")
    arts = final["artifacts"]; log("artifacts:", json.dumps(arts)[:600])
    verified_commits = [c for c in arts["commits"] if c["verified"]]
    verified_branches = [b for b in arts["branches"] if b["verified"]]
    assert verified_commits or verified_branches, "no GitHub-verified commit or branch in the result"
    link = page.locator("#results a[href^='https://github.com/']").first
    expect(link).to_be_visible(); log("first result link:", link.get_attribute("href"))
    assert page.locator("#results a[href*='/blob/']").count() >= 1, "record link missing"

    # 7. GitHub record holds the conversation
    rec = final["record"][0]["path"]
    import subprocess
    doc = subprocess.run(["gh", "api", f"repos/example-org/forge-link/contents/{rec}?ref=agent-conversations/vps", "--jq", ".content"],
                         capture_output=True, text=True).stdout
    import base64; text = base64.b64decode(doc).decode()
    assert mission in text and "owner-" in text; log("GitHub record contains the mission")

    # 8. continue the same conversation from a mobile viewport (iPhone Safari UA)
    mobile = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2, is_mobile=True, has_touch=True,
        user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
    m = mobile.new_page(); m.on("pageerror", lambda e: errors.append("mobile:" + str(e)))
    m.goto(BASE); m.fill("#password", PASSWORD); m.click("#login-form button"); expect(m.locator("#app")).to_be_visible()
    m.goto(f"{BASE}/#/m/{mission}"); expect(m.locator(".msg").first).to_be_visible(timeout=15000)
    m.screenshot(path=f"{SHOTS}/06-mobile-thread.png")
    count_before = len(ctl("/api/multi-agent/missions/" + mission)["messages"])
    m.fill("#input", "Resume en dos líneas qué entregó cada agente en esta misión, sin delegar nada más.")
    m.click("#send")
    wait(lambda: len(ctl("/api/multi-agent/missions/" + mission)["messages"]) > count_before, "continuation to be recorded", 60, 2)
    log("follow-up accepted in the same mission (context kept)")
    d2 = wait(lambda: (lambda d: d if d["state"] == "completed" and d["messages"][-1]["author"] == "claude" and d["messages"][-1]["to"] == ["owner"]
                       and len(d["messages"]) > count_before + 1 else None)(snapshot()), "director to answer the follow-up", 300, 4)
    last = d2["messages"][-1]["text"]; log("director follow-up:", last[:240].replace("\n", " "))
    assert re.search(r"codex", last, re.I) and re.search(r"grok", last, re.I), "follow-up answer lost the conversation context"
    m.wait_for_timeout(3500)
    m.screenshot(path=f"{SHOTS}/07-mobile-followup.png")
    m.click("#info"); m.wait_for_timeout(600); m.screenshot(path=f"{SHOTS}/08-mobile-results.png")
    mobile.close()

    print("ERRORS:", errors)
    print("STATES OBSERVED:", observed)
    print("MISSION:", mission)
    browser.close()
