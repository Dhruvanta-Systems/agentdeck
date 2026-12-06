// Developer tool (not part of the package): screenshots of the DEMO server only.
//   python3 -m agentdeck --demo --port 8791 &      # synthetic data, nothing real
//   NODE_PATH=<dir containing playwright-core> node scripts/shoot_demo.js http://127.0.0.1:8791 docs/img
// Needs a Chrome/Chromium binary (CHROME=/path, default /opt/google/chrome/chrome). Never point it at a real session.
const path = require("path");
const fs = require("fs");
const { chromium } = require("playwright-core");

(async () => {
  const base = process.argv[2], out = process.argv[3];
  if (!/^http:\/\/127\.0\.0\.1:\d+$/.test(base || "")) throw new Error("base must be http://127.0.0.1:PORT");
  fs.mkdirSync(out, { recursive: true });
  const browser = await chromium.launch({ executablePath: process.env.CHROME || "/opt/google/chrome/chrome", headless: true,
    args: ["--disable-gpu", "--disable-dev-shm-usage", "--no-sandbox", "--disable-software-rasterizer"] });
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, colorScheme: "dark" });
  const errors = [];
  const outside = [];   // every request the page makes must stay on the demo server: branding never loads from outside
  page.on("request", (r) => { if (!r.url().startsWith(base + "/") && !r.url().startsWith("data:")) outside.push(r.url()); });
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });
  const shots = [["overview", "overview"], ["sessions", "sessions"], ["graph", "graph"], ["messages", "messages"],
                 ["insights", "insights"], ["routing", "routing"], ["usage", "usage"], ["agents", "agents"]];
  const token = process.argv[4];   // optional: the one-time code from the demo's edit address (#code=...), to shoot editing
  await page.goto(base + "/#overview");
  await page.waitForTimeout(1200);
  if (token) {
    await page.goto(base + "/#code=" + token); await page.waitForTimeout(1500);
  }
  for (const [hash, name] of shots) {
    await page.evaluate((h) => { location.hash = "#" + h; }, hash);
    await page.waitForTimeout(1500);
    await page.screenshot({ path: path.join(out, name + ".png") });
    if (name === "graph") {  // a second shot with one agent selected: its details open in the side panel
      await page.click(".gnode >> nth=2").catch(() => {}); await page.waitForTimeout(300);
      await page.screenshot({ path: path.join(out, "graph-selected.png") });
    }
  }
  await page.evaluate(() => { location.hash = "#overview"; });
  await page.waitForTimeout(800);
  await page.click("#bell"); await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(out, "attention.png") });
  await page.keyboard.press("Escape");
  await page.keyboard.press("Control+k"); await page.waitForTimeout(500);
  await page.keyboard.type("review"); await page.waitForTimeout(300);
  await page.screenshot({ path: path.join(out, "palette.png") });
  await page.keyboard.press("Escape");
  await page.click("#aboutbtn"); await page.waitForTimeout(400);
  await page.screenshot({ path: path.join(out, "about.png") });
  await page.keyboard.press("Escape");
  await page.selectOption("#themesel", "light"); await page.waitForTimeout(500);
  await page.screenshot({ path: path.join(out, "overview-light.png") });
  if (token) {
    await page.selectOption("#themesel", "dark");
    await page.evaluate(() => { location.hash = "#edit"; }); await page.waitForTimeout(1500);
    await page.screenshot({ path: path.join(out, "edit-list.png") });
    await page.click("button:has-text('Edit') >> nth=0"); await page.waitForTimeout(1200);
    const ta = page.locator("textarea").first();
    await ta.fill("Turns a feature request into an ordered plan of small steps, each with an acceptance check and an owner.");
    await page.screenshot({ path: path.join(out, "edit-form.png") });
    await page.click("button:has-text('Review changes')"); await page.waitForTimeout(800);
    await page.screenshot({ path: path.join(out, "edit-review.png") });
    await page.click("button:has-text('Back to editing')");
    // put one agent in the trash through the same UI path (review, then save) so the trash page has content
    await page.evaluate(() => window.AD.route()); await page.waitForTimeout(1200);   // back to the list
    await page.click("button:has-text('Edit') >> nth=1"); await page.waitForTimeout(1000);
    await page.click("button:has-text('Move to trash')"); await page.waitForTimeout(700);
    await page.click("button:has-text('Save exactly this')"); await page.waitForTimeout(1200);
    await page.evaluate(() => { location.hash = "#trash"; }); await page.waitForTimeout(1500);
    await page.screenshot({ path: path.join(out, "trash.png") });
    await page.evaluate(() => { location.hash = "#routing"; }); await page.waitForTimeout(1500);
    await page.screenshot({ path: path.join(out, "routing-edit.png") });
  }
  if (outside.length) errors.push("requests outside the demo server: " + outside.join(", "));
  console.log(errors.length ? errors.join("\n") : "no browser errors, no outside requests");
  await browser.close();
})().catch((e) => { console.error(e); process.exit(1); });
