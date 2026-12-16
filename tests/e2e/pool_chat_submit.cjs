"use strict";

const { chromium } = require("playwright-core");
const { readFileSync } = require("node:fs");

(async () => {
  const { url, password, cases } = JSON.parse(readFileSync(0, "utf8"));
  const browser = await chromium.launch({
    headless: true,
    executablePath: process.env.CHROME_BIN,
    args: ["--no-sandbox"],
  });
  try {
    const context = await browser.newContext();
    const page = await context.newPage();
    await page.goto(url);
    await page.locator("#password").fill(password);
    await page.locator("#login-form button").click();
    await page.locator("#app:not([hidden])").waitFor();
    const ids = {};
    for (const [name, repository] of Object.entries(cases)) {
      await page.goto(url);
      await page.locator("#repository").selectOption(repository);
      await page.locator("#input").fill(`POOL_CASE_${name}`);
      const response = page.waitForResponse((reply) =>
        reply.url().endsWith("/api/chat/missions") && reply.request().method() === "POST"
      );
      await page.locator("#send").click();
      const result = await response;
      if (!result.ok()) throw new Error(`Forge Chat refused ${name}: ${result.status()}`);
      ids[name] = (await result.json()).mission_id;
    }
    process.stdout.write(JSON.stringify(ids));
  } finally {
    await browser.close();
  }
})().catch((error) => {
  console.error(error.message);
  process.exitCode = 1;
});
