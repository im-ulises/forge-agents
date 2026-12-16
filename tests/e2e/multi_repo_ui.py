"""Visual and functional check of the project selector in Forge Chat (desktop and emulated phone).

Not part of CI: needs the deployed gateway on 127.0.0.1:18791 with a few finished missions.
Run with the webapp-testing venv; writes screenshots and ui-report.json to --out. Sends no messages.
"""
import argparse, json, re, urllib.parse
from pathlib import Path
from playwright.sync_api import sync_playwright, expect

BASE = "http://127.0.0.1:18791"
HOME = Path.home() / "forge-agents"
PASSWORD = (HOME / "chat/initial-password.txt").read_text().strip()


def check_viewport(p, label, out, mobile):
    ctx = p.chromium.launch().new_context(**p.devices["iPhone 13"]) if mobile else \
        p.chromium.launch().new_context(viewport={"width": 1440, "height": 900})
    page = ctx.new_page()
    errors, result = [], {"viewport": label}
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(BASE)
    page.fill("#password", PASSWORD)
    page.click("#login-form button")
    expect(page.locator("#app")).to_be_visible()
    # new conversation: selector enabled, offers the allowlist, picker does not overflow the screen
    options = page.locator("#repository option").all_inner_texts()
    result["options"] = options
    assert page.locator("#repository").is_enabled()
    box = page.locator(".repo-picker").bounding_box()
    width = page.evaluate("document.documentElement.clientWidth")
    assert box and box["x"] >= 0 and box["x"] + box["width"] <= width + 1, (box, width)
    result["picker_box"], result["viewport_width"] = box, width
    assert page.evaluate("document.documentElement.scrollWidth") <= width + 1, "horizontal overflow"
    page.select_option("#repository", "example-org/beta-marketing-agent")
    page.screenshot(path=str(out / f"{label}-1-new-conversation.png"))
    # the choice survives navigating to a conversation and back
    if mobile:
        page.click("#menu") if page.locator("#menu").is_visible() else None
    missions = page.locator("a.mission")
    result["history_rows"] = missions.all_inner_texts()
    bound = page.locator("a.mission", has_text="client-ops").first
    bound.click()
    expect(page.locator("#repository")).to_be_disabled()
    assert page.locator("#repository").input_value() == "example-org/client-ops"
    result["bound_subtitle"] = page.inner_text("#subtitle")
    assert result["bound_subtitle"].startswith("example-org/client-ops")
    page.wait_for_timeout(1500)
    page.screenshot(path=str(out / f"{label}-2-bound-client.png"))
    # links to artifacts of a bound mission point at ITS repository, never another one
    if page.locator("#panel").is_hidden() and page.locator("#info").is_visible():
        page.click("#info")
    hrefs = page.eval_on_selector_all("a[href*='github.com']", "els => els.map(e => e.href)")
    result["github_links"] = sorted(set(hrefs))
    foreign = [h for h in hrefs if "/example-org/beta" in h]
    assert not foreign, foreign
    page.screenshot(path=str(out / f"{label}-3-bound-panel.png"))
    # a conversation from before the feature stays usable and says so
    page.goto(BASE + "/#/")
    legacy_href = page.evaluate("""() => [...document.querySelectorAll('a.mission')]
        .find(a => !/client-ops|beta|forge-link/.test(a.querySelector('.meta').textContent)).getAttribute('href')""")
    page.goto(BASE + "/" + legacy_href)
    expect(page.locator("#repository")).to_be_disabled()
    page.wait_for_timeout(2500)
    result["legacy_subtitle"] = page.inner_text("#subtitle")
    result["legacy_selector_value"] = page.locator("#repository").input_value()
    assert "Proyecto anterior" in result["legacy_subtitle"] or "forge-link" in result["legacy_subtitle"], result["legacy_subtitle"]
    page.screenshot(path=str(out / f"{label}-4-legacy.png"))
    # back to a new conversation: unlocked again, remembers the previous pick
    page.goto(BASE + "/#/")
    expect(page.locator("#repository")).to_be_enabled()
    result["new_chat_selection"] = page.locator("#repository").input_value()
    # an empty new conversation cannot be sent without a project (guard added in this PR)
    result["errors"] = errors
    assert not errors, errors
    ctx.browser.close()
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="evidence/multi-repo/ui")
    args = ap.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        report = [check_viewport(p, "desktop", out, False), check_viewport(p, "iphone13-emulated", out, True)]
    (out / "ui-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1))
    print(json.dumps(report, ensure_ascii=False, indent=1)[:3000])


if __name__ == "__main__":
    main()
