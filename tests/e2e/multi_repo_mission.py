"""Real end-to-end: pick a project in Forge Chat, run a mission, verify where every agent worked.

Not part of CI (real agents, minutes, subscription quota). Run with the webapp-testing venv:
  multi_repo_mission.py --repo example-org/client-ops --prompt-file prompt.txt --label client-read \
      [--mobile] [--timeout 1500] [--out evidence/multi-repo]
Writes screenshots, the mission detail and a per-job repository check under <out>/<label>/.
Only loopback is contacted; credentials are read from the deployment files and never printed.
"""
import argparse, json, os, re, sqlite3, time, urllib.request
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

BASE, CTL = "http://127.0.0.1:18791", "http://127.0.0.1:18790"
HOME = Path.home() / "forge-agents"
PASSWORD = (HOME / "chat/initial-password.txt").read_text().strip()
ADMIN = (HOME / "admin.token").read_text().strip()
log = lambda *a: print(time.strftime("%H:%M:%S"), *a, flush=True)


def ctl(path):
    req = urllib.request.Request(CTL + path, headers={"Authorization": "Bearer " + ADMIN})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r)


def job_payloads(mission):
    """What the controller really handed to each worker job (read-only database access)."""
    db = sqlite3.connect(f"file:{HOME / 'data/forge.sqlite3'}?mode=ro", uri=True)
    out = []
    for jid, status, kind, payload in db.execute("select id, status, type, payload from jobs order by created"):
        data = json.loads(payload or "{}")
        if data.get("mission_id") == mission:
            out.append({"job": jid, "status": status, "agent": kind, "repository": data.get("repository"),
                        "work_branch": data.get("work_branch")})
    return out


def wait(cond, what, timeout, every=3):
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(every)
    raise AssertionError("timeout: " + what)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--mobile", action="store_true")
    ap.add_argument("--timeout", type=int, default=1500)
    ap.add_argument("--out", default="evidence/multi-repo")
    args = ap.parse_args()
    out = Path(args.out) / args.label
    out.mkdir(parents=True, exist_ok=True)
    prompt = Path(args.prompt_file).read_text().strip()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = (browser.new_context(**p.devices["iPhone 13"]) if args.mobile
               else browser.new_context(viewport={"width": 1440, "height": 900}))
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(BASE)
        page.fill("#password", PASSWORD)
        page.click("#login-form button")
        expect(page.locator("#app")).to_be_visible()
        options = page.locator("#repository option").all_inner_texts()
        log("selector offers:", options)
        assert args.repo in options, options
        page.select_option("#repository", args.repo)
        page.screenshot(path=str(out / "01-selector.png"))
        page.fill("#input", prompt)
        page.click("#send")
        page.wait_for_url(re.compile(r"#/m/chat-"), timeout=30000)
        mission = page.url.split("#/m/")[1]
        log("mission:", mission)
        assert page.locator("#repository").is_disabled(), "repository must be locked after creation"
        assert page.locator("#repository").input_value() == args.repo
        page.screenshot(path=str(out / "02-sent.png"))

        def finished():
            d = ctl("/api/multi-agent/missions/" + mission)
            return d if d["state"] in ("completed", "failed", "interrupted", "halted") else None
        detail = wait(finished, "mission to finish", args.timeout, 5)
        log("final state:", detail["state"], [(j["agent"], j["role"], j["status"]) for j in detail["jobs"]])
        page.wait_for_timeout(3500)
        page.reload()
        expect(page.locator(".msg").first).to_be_visible(timeout=15000)
        assert page.locator("#repository").input_value() == args.repo, "selection must survive a reload"
        if page.locator("#panel").is_hidden() and page.locator("#info").is_visible():
            page.click("#info")
        page.screenshot(path=str(out / "03-final.png"), full_page=False)
        subtitle = page.inner_text("#subtitle")
        payloads = job_payloads(mission)
        report = {"mission": mission, "repository": detail["repository"], "work_branch": detail["work_branch"],
                  "state": detail["state"], "subtitle": subtitle, "jobs": payloads, "artifacts": detail["artifacts"],
                  "page_errors": errors}
        mismatched = [j for j in payloads if j["repository"] != args.repo or j["work_branch"] != detail["work_branch"]]
        report["all_jobs_bound_to_selected_repository"] = bool(payloads) and not mismatched
        (out / "mission-detail.json").write_text(json.dumps(detail, ensure_ascii=False, indent=1))
        (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
        log("report:", json.dumps({k: report[k] for k in ("mission", "repository", "state", "all_jobs_bound_to_selected_repository")}))
        browser.close()
        assert not errors, errors
        assert report["all_jobs_bound_to_selected_repository"], mismatched


if __name__ == "__main__":
    main()
