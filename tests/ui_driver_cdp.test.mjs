import assert from "node:assert/strict";
import { EventEmitter } from "node:events";
import test from "node:test";
import { bindDriver, runWithCdp } from "../examples/ui-driver-cdp.mjs";

const target = { baseUrl: "https://example.invalid/proxy", appId: "00000000-0000-0000-0000-000000000001" };
const config = { ...target, cdpPort: 9001, targetId: "A".repeat(32) };
const sheet = key => `${target.baseUrl}/sense/app/${target.appId}/sheet/${key}/state/analysis`;

function fakeCdp(url = sheet("overview"), ids = ["B".repeat(32), config.targetId]) {
  const events = [];
  const pages = ids.map(id => Object.assign(new EventEmitter(), {
    id, location: url,
    url() { return this.location; },
    async goto(next) { events.push(["goto", this.id]); this.location = next; },
    async reload() { events.push(["reload", this.id]); },
    async waitForTimeout(ms) { assert.equal(ms, 150); },
    locator() { return this.id; },
    evaluate() {}, getByRole() {}, getByText() {},
  }));
  const context = {
    pages: () => pages,
    async newCDPSession(page) {
      return {
        async send(method) {
          assert.equal(method, "Target.getTargetInfo");
          return { targetInfo: { targetId: page.id } };
        },
        async detach() { events.push(["detach", page.id]); },
      };
    },
  };
  const chromium = {
    async connectOverCDP(endpoint) {
      assert.equal(endpoint, "http://127.0.0.1:9001");
      return {
        contexts: () => [context],
        async close() { events.push(["disconnect"]); },
      };
    },
  };
  return { chromium, events, pages };
}

test("manifest and explicit local configuration must agree before connecting", () => {
  const bad = [
    { ...config, targetId: "missing" }, { ...config, cdpPort: "9001" },
    { ...config, appId: "other" }, { ...config, baseUrl: "https://other.invalid/proxy" },
  ];
  for (const settings of bad) assert.throws(() => bindDriver(target, settings));
  for (const baseUrl of ["http://example.invalid", "https://example.invalid/proxy/", "https://example.invalid?x=1"]) {
    assert.throws(() => bindDriver({ ...target, baseUrl }, { ...config, baseUrl }));
  }
});

test("the driver observes only the chosen tab and cleans up on failure", async () => {
  const fake = fakeCdp();
  const [unrelated, selected] = fake.pages;
  unrelated.location = "about:blank";
  await assert.rejects(runWithCdp(fake.chromium, config, target, async tab => {
    assert.equal(tab.playwright.locator(), selected.id);
    assert.equal(tab.playwright.goto, undefined);
    await tab.getAXState();
    unrelated.emit("pageerror", new Error("unrelated"));
    assert.deepEqual(await tab.dev.logs(), []);
    selected.emit("console", { type: () => "warning" });
    selected.emit("console", { type: () => "error", text: () => assert.fail("must not read text") });
    for (let i = 0; i < 101; ++i) selected.emit("pageerror", new Error("private"));
    const logs = await tab.dev.logs();
    assert.equal(logs.length, 100);
    assert.ok(logs.every(row => Object.keys(row).join() === "timestamp" && Number.isFinite(Date.parse(row.timestamp))));
    await tab.goto(sheet("other"));
    await tab.reload();
    for (const wrong of [
      sheet("other") + "?selection=other", sheet("other").replace("/proxy/", "/another/"),
      sheet("other").replace(target.appId, "00000000-0000-0000-0000-000000000002"),
    ]) await assert.rejects(tab.goto(wrong), /configured app/);
    selected.location = "https://example.invalid/proxy/hub";
    await assert.rejects(tab.reload(), /configured app/);
    throw new Error("callback failed");
  }), /callback failed/);
  assert.equal(selected.listenerCount("pageerror"), 0);
  assert.equal(selected.listenerCount("console"), 0);
  assert.deepEqual(fake.events, [
    ["detach", selected.id], ["goto", selected.id],
    ["reload", selected.id], ["disconnect"],
  ]);
});

test("wrong starting route and absent or ambiguous tab never run the suite", async () => {
  for (const fake of [fakeCdp("https://example.invalid/proxy/hub"), fakeCdp(sheet("overview"), []),
    fakeCdp(sheet("overview"), [config.targetId, config.targetId])]) {
    await assert.rejects(runWithCdp(fake.chromium, config, target,
      () => assert.fail("must not start the suite")), /configured/);
    assert.deepEqual(fake.events.at(-1), ["disconnect"]);
  }
});
